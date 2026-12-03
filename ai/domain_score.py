# 文献-领域相关性打分：领域词向量 × 论文向量 余弦 → softmax → top3 落库（零 LLM）
#   两层领域：field=arXiv 学科分类（采集端直标），topic=自建研究方向（本模块打分为主）
#   用途：检索时按命中方向做小幅软加权；不做硬过滤
import json
import os

import numpy as np
from sqlalchemy import delete, select

from app.models import Domain, Paper, PaperDomain

# 主题层种子领域（词表按库内实际用词整理，可通过 ensure_seed_domains 幂等写入）
SEED_DOMAINS = [
    {
        "name": "检索增强生成",
        "keywords": ["RAG", "retrieval-augmented generation", "retrieval augmented",
                     "检索增强", "知识库问答", "向量检索", "dense retrieval",
                     "hybrid retrieval", "rerank", "重排"],
        "description": "检索增强生成：外部知识检索与生成模型结合，涵盖向量检索、混合检索、"
                       "重排与知识库问答。",
    },
    {
        "name": "图增强检索",
        "keywords": ["GraphRAG", "graph retrieval", "knowledge graph", "知识图谱",
                     "graph neural", "实体关系", "graph-based"],
        "description": "图增强检索：以知识图谱/图结构组织上下文，支持多跳推理与全局摘要。",
    },
    {
        "name": "上下文压缩",
        "keywords": ["context compression", "上下文压缩", "evidence compression",
                     "证据压缩", "long context", "长上下文", "token pruning",
                     "prompt compression", "信息压缩"],
        "description": "上下文/证据压缩：在有限窗口内保留关键信息，含长上下文处理与裁剪。",
    },
    {
        "name": "多智能体协作",
        "keywords": ["multi-agent", "multi agent", "多智能体", "多agent", "agent collaboration",
                     "智能体协作", "role playing", "agentic workflow", "协作框架"],
        "description": "多智能体协作：多个 LLM 智能体分工、协商与编排完成复杂任务。",
    },
    {
        "name": "评测与基准",
        "keywords": ["benchmark", "evaluation", "评测", "基准", "测评", "metrics",
                     "leaderboard", "评估框架", "自动评估"],
        "description": "评测与基准：面向检索/生成/智能体系统的数据集、指标与评测框架。",
    },
    {
        "name": "安全与投毒",
        "keywords": ["security", "安全", "poisoning", "投毒", "adversarial", "对抗",
                     "jailbreak", "越狱", "prompt injection", "提示注入", "backdoor", "后门"],
        "description": "安全与投毒：检索语料投毒、提示注入、越狱与后门等攻击与防御。",
    },
]

TOP_N = 3                      # 每篇最多保留的主题领域数
METHOD_VERSION = "bge_m3_softmax_v1"
FIELD_METHOD_VERSION = "arxiv_category"


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except ValueError:
        return default


def _temperature() -> float:
    """softmax 温度：越小分布越尖锐（默认 0.08，实测语料较稳）"""
    return max(_env_float("LITRADAR_DOMAIN_TEMP", 0.08), 1e-6)


def _threshold() -> float:
    """单领域入榜最低概率（默认 15%，低于此不列入）"""
    return _env_float("LITRADAR_DOMAIN_THRESHOLD", 0.15)


# ---------- 领域种子 ----------

def ensure_seed_domains(session) -> dict[str, Domain]:
    """幂等写入主题层种子领域（按 name 复用，更新词表/描述），返回 name→Domain"""
    existing = {d.name: d for d in session.scalars(select(Domain)).all()}
    for seed in SEED_DOMAINS:
        d = existing.get(seed["name"])
        if d is None:
            d = Domain(name=seed["name"], level="topic", keywords=seed["keywords"],
                       description=seed["description"], active=True)
            session.add(d)
            existing[seed["name"]] = d
        else:
            d.level = "topic"
            d.keywords = seed["keywords"]
            d.description = seed["description"]
    session.flush()
    return existing


def _domain_text(d: Domain) -> str:
    """领域参与编码的文本：名称 + 关键词 + 描述"""
    kws = d.keywords if isinstance(d.keywords, list) else []
    return " ".join([d.name, *[str(k) for k in kws], d.description or ""]).strip()


# ---------- 学科层直标 ----------

def _primary_category(raw_meta) -> str:
    """从 raw_meta 读 arXiv 主分类（兼容 JSON 字符串）"""
    if isinstance(raw_meta, str):
        try:
            raw_meta = json.loads(raw_meta)
        except json.JSONDecodeError:
            return ""
    if isinstance(raw_meta, dict):
        return str(raw_meta.get("primary_category") or "")
    return ""


def _ensure_field_domain(session, cat: str) -> Domain:
    """按 arXiv 分类名取/建学科层领域（name 即分类码，如 cs.CL）"""
    d = session.scalar(select(Domain).where(Domain.name == cat))
    if d is not None:
        return d
    from ai.meta_enhance import _load_meta
    label = _load_meta().get("arxiv_cats", {}).get(cat, "")
    d = Domain(name=cat, level="field", keywords=[cat], description=label, active=True)
    session.add(d)
    session.flush()
    return d


# ---------- 主题层打分 ----------

def _softmax(sims: np.ndarray, temperature: float) -> np.ndarray:
    """按行 softmax（数值稳定版）：每篇论文各领域可能性之和为 1"""
    logits = np.asarray(sims, dtype=np.float32) / temperature
    logits = logits - logits.max(axis=1, keepdims=True)
    exp = np.exp(logits)
    return exp / exp.sum(axis=1, keepdims=True)


def score_papers(session, paper_ids: list[int] | None = None) -> int:
    """计算论文 top3 主题领域 + arXiv 学科直标，写入 paper_domains，返回写入行数

    :param paper_ids: 限定论文范围（缺省=全量）；论文向量走 bge-m3 缓存，增量极快
    """
    domains = list(session.scalars(
        select(Domain).where(Domain.level == "topic", Domain.active.is_(True))
        .order_by(Domain.id)).all())
    if not domains:
        print("[domain_score] 无主题领域，先执行 ensure_seed_domains")
        return 0

    q = select(Paper.id, Paper.title, Paper.abstract, Paper.raw_meta).order_by(Paper.id)
    if paper_ids:
        q = q.where(Paper.id.in_(list(paper_ids)))
    rows = session.execute(q).mappings().all()
    if not rows:
        return 0

    from ai import vector_recall
    if not vector_recall.available():
        print("[domain_score] 向量模型不可用，跳过主题层打分")
        return 0
    model = vector_recall._get_model()
    if model is None:
        return 0

    with vector_recall._lock:
        dom_vecs = model.encode([_domain_text(d) for d in domains],
                               normalize_embeddings=True, convert_to_numpy=True)
        paper_vecs = vector_recall._ensure_vectors(model, rows)
    sims = np.asarray(paper_vecs, dtype=np.float32) @ np.asarray(dom_vecs, dtype=np.float32).T
    probs = _softmax(sims, _temperature())

    records: list[PaperDomain] = []
    for i, row in enumerate(rows):
        pid = int(row["id"])
        cat = _primary_category(row["raw_meta"])
        if cat:
            field_domain = _ensure_field_domain(session, cat)
            records.append(PaperDomain(
                paper_id=pid, domain_id=field_domain.id, score=1.0, rank=0,
                method_version=FIELD_METHOD_VERSION))
        for rank, j in enumerate(np.argsort(-probs[i])[:TOP_N], start=1):
            prob = float(probs[i][j])
            if prob < _threshold():
                continue
            records.append(PaperDomain(
                paper_id=pid, domain_id=domains[int(j)].id, score=round(prob, 6),
                rank=rank, method_version=METHOD_VERSION))

    ids = [int(r["id"]) for r in rows]
    session.execute(delete(PaperDomain).where(PaperDomain.paper_id.in_(ids)))
    session.flush()
    session.add_all(records)
    session.flush()
    return len(records)


# ---------- 检索软加权：订阅方向 → 领域 ----------

def _norm_keywords(value) -> list[str]:
    """关键词字段兼容 JSON 字符串 / 列表"""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            value = [value]
    return [str(k) for k in (value or [])]


def _pick_domain_id(sub_name: str, sub_keywords, domains: list[dict]) -> int | None:
    """按订阅名称/关键词与领域名称/词表的重叠度选出目标领域；无命中返回 None"""
    text = (sub_name + " " + " ".join(_norm_keywords(sub_keywords))).lower()
    best_id, best_score = None, 0
    for d in domains:
        name = str(d.get("name") or "").lower()
        kws = [k.lower() for k in _norm_keywords(d.get("keywords"))]
        score = 0
        if name and name in text:
            score += 3
        score += sum(1 for k in kws if k and k in text)
        if score > best_score:
            best_id, best_score = int(d["id"]), score
    return best_id


def direction_paper_ranking(sub_id: int, paper_ids: list[int]) -> list[int]:
    """候选论文在订阅方向对应领域下按相关度降序的 id 列表（供 RRF 第三路软加权）

    任何异常/无匹配领域均返回 []，调用方按无加成处理。
    """
    ids = [int(p) for p in paper_ids]
    if not ids:
        return []
    try:
        from app.session import engine
        with engine.connect() as conn:
            sub = conn.exec_driver_sql(
                "SELECT name, keywords FROM subscriptions WHERE id = %s",
                (sub_id,)).mappings().first()
            if not sub:
                return []
            domains = [dict(r) for r in conn.exec_driver_sql(
                "SELECT id, name, keywords FROM domains"
                " WHERE level = 'topic' AND active = 1").mappings().all()]
        domain_id = _pick_domain_id(sub["name"], sub["keywords"], domains)
        if not domain_id:
            return []
        placeholders = ",".join(["%s"] * len(ids))
        with engine.connect() as conn:
            rows = conn.exec_driver_sql(
                f"SELECT paper_id FROM paper_domains"
                f" WHERE domain_id = %s AND paper_id IN ({placeholders})"
                " ORDER BY score DESC", (domain_id, *ids)).all()
        return [int(r[0]) for r in rows]
    except Exception as e:
        print(f"[domain_score] 方向领域软加权跳过: {e}")
        return []
