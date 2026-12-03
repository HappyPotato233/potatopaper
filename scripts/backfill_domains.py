# 一次性回填脚本：
#   ① 补 arXiv 分类标签（primary_category / categories）到 papers.raw_meta
#   ② 写入主题层种子领域，并计算存量论文的 top3 领域到 paper_domains
# 用法（项目根目录）：D:\Anaconda\envs\shixi\python.exe scripts\backfill_domains.py
import json
import re
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx
from sqlalchemy import select, update

from ai import domain_score
from app.models import Base, Paper
from app.session import SessionLocal, engine

ARXIV_API = "https://export.arxiv.org/api/query"
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom",
           "arxiv": "http://arxiv.org/schemas/atom"}
BATCH = 100          # arXiv id_list 单批上限
DELAY = 3.0          # 批间间隔，遵守 arXiv 限速


def _as_dict(raw) -> dict:
    """raw_meta 兼容 JSON 字符串"""
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {}
    return dict(raw or {})


def _fetch_categories(arxiv_ids: list[str]) -> dict[str, dict]:
    """按 id_list 批量拉取分类：返回 {arxiv_id: {primary_category, categories}}"""
    params = {"id_list": ",".join(arxiv_ids), "max_results": str(len(arxiv_ids))}
    resp = httpx.get(ARXIV_API, params=params, timeout=60,
                     headers={"User-Agent": "LiteratureRadar/2.0"})
    resp.raise_for_status()
    root = ET.fromstring(resp.text)

    out: dict[str, dict] = {}
    for entry in root.findall("atom:entry", ATOM_NS):
        entry_id = entry.findtext("atom:id", "", ATOM_NS)
        m = re.search(r"abs/([^v]+)", entry_id)
        if not m:
            continue
        primary = entry.find("arxiv:primary_category", ATOM_NS)
        cats = [c.get("term") for c in entry.findall("atom:category", ATOM_NS) if c.get("term")]
        out[m.group(1)] = {
            "primary_category": primary.get("term") if primary is not None else "",
            "categories": cats,
        }
    return out


def backfill_arxiv(session) -> int:
    """仅处理缺 primary_category 的 arXiv 论文，返回补全篇数"""
    rows = session.execute(
        select(Paper.id, Paper.external_id, Paper.raw_meta)
        .where(Paper.source == "arXiv")).all()
    todo = []
    for r in rows:
        meta = _as_dict(r.raw_meta)
        if meta.get("primary_category"):
            continue
        arxiv_id = (r.external_id or "").split(":", 1)[-1]
        if arxiv_id:
            todo.append((int(r.id), arxiv_id, meta))
    if not todo:
        print("[backfill] arXiv 分类已齐全，跳过")
        return 0

    fixed = 0
    for i in range(0, len(todo), BATCH):
        batch = todo[i:i + BATCH]
        try:
            data = _fetch_categories([aid for _, aid, _ in batch])
        except Exception as e:
            print(f"[backfill] 批次 {i // BATCH + 1} 拉取失败，已跳过: {e}")
            continue
        for pid, arxiv_id, meta in batch:
            info = data.get(arxiv_id)
            if not info:
                continue
            new_meta = {**meta, "api": meta.get("api", "arxiv"),
                        "primary_category": info["primary_category"],
                        "categories": info["categories"]}
            session.execute(update(Paper).where(Paper.id == pid)
                            .values(raw_meta=new_meta))
            fixed += 1
        session.commit()
        print(f"[backfill] 分类批次 {i // BATCH + 1} 完成，累计 {fixed} 篇")
        time.sleep(DELAY)
    return fixed


def main() -> None:
    # 只建缺失的新表（对存量库安全）
    Base.metadata.create_all(engine)

    with SessionLocal() as session:
        fixed = backfill_arxiv(session)
        domain_score.ensure_seed_domains(session)
        session.commit()
        written = domain_score.score_papers(session)
        session.commit()
        print(f"[backfill] 完成：补分类 {fixed} 篇，写入论文-领域关系 {written} 行")


if __name__ == "__main__":
    main()
