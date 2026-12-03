# 检索 Agent（retriever）：三路检索 + 证据汇总（对齐 AI 方案 §2.4 / §3.1）
#   library：双路召回（词法 FULLTEXT/LIKE + 向量 bge-m3）→ RRF 融合 → 元数据增强
#   web：外部数据源适配器实时拉取（限速/退避）
#   memory：历史会话记忆（关键词重叠打分）
# 定位：确定性检索无 LLM；证据保留原文引用、不加料
import json
import os
import re
import sys
from datetime import datetime, timedelta

from ai import rerank as rerank_mod
from ai import vector_recall as vector_mod
from ai.meta_enhance import enhance_meta
from ai.rewrite import extract_keywords
from app.session import engine
from sources import resolve_source
from sources.base import normalize_title

# 各路证据上限（token 边界控制，AI 方案 §2.3）
LIBRARY_TOP_K = 8
WEB_TOP_K = 6
MEMORY_TOP_K = 8                   # 记忆证据条数：引用论文还原后需容纳多篇 + 摘要
# 跨子查询 RRF 口径（查询分解方案 §2.3–2.5）：
#   normal/deep 单次 library_search 的候选深度放到 20（只扩召回池，不是最终证据数）；
#   多组子查询结果 RRF 融合后，按档位统一截断（quick/normal 8、deep 12）。
LIBRARY_DEPTH = 20
EVIDENCE_LIMIT = {"quick": LIBRARY_TOP_K, "normal": LIBRARY_TOP_K, "deep": 12}
# 问「有哪些/包含/组成/因素」的问句：向量路改用关键词串（整句语义偏泛，实测更差）
_KEYWORD_DENSE_MARKERS = ("有哪些", "哪些", "包含", "组成", "因素")
ABSTRACT_SNIPPET = 400  # 证据切片摘要截断长度
# 召回候选池：与 top_k 解耦（大池召回 → 各路排名 → RRF 融合 → top_k）
# 只截候选池上限、不按 FULLTEXT 名次预截断，避免中段相关文献在融合前就被丢掉
LIBRARY_CANDIDATES = 500
VECTOR_CANDIDATES = 500  # 向量路候选范围上限（同一放宽链 + 同一用户隔离）
# 库内来源白名单：papers.source 实际只有这两个值（万方已挂起）。
# Planner 常把期刊类型词（journal / preprint / conference / 期刊）当来源填参，
# 直接下推 source IN (...) 必然 0 条并触发空转；此处统一归一化，非白名单值静默丢弃。
LIBRARY_SOURCES = ("arXiv", "Semantic Scholar")
_SOURCE_ALIASES = {s.lower(): s for s in LIBRARY_SOURCES}
_SOURCE_ALIASES.update({"semanticscholar": "Semantic Scholar", "s2": "Semantic Scholar"})


def normalize_library_sources(raw) -> list[str]:
    """来源值归一化到库内白名单（大小写/别名兼容，未知值丢弃、去重）

    丢弃后为空表示「不限来源」，检索层不会生成 source IN (...) 条件。
    """
    out: list[str] = []
    for item in raw or []:
        if not isinstance(item, str):
            continue
        key = " ".join(item.strip().lower().split())
        src = _SOURCE_ALIASES.get(key)
        if src and src not in out:
            out.append(src)
    return out


# PRF（伪相关反馈）查询扩展：默认关闭（LITRADAR_PRF=1 开启）。
# 假设首轮前 N 篇“大概率相关”，从标题/摘要抽高区分度词再召回一次，两路按 RRF 加权融合。
# 纯本地统计、不调 LLM，只多一次库检索，符合「提精度、少 token」的目标。
PRF_DOCS = 5          # 伪相关文档数
PRF_MIN_DOCS = 3      # 首轮命中少于此数不扩展（信号不足，易漂移）
PRF_TERMS = 3         # 扩展词数
PRF_MIN_DF = 2        # 扩展词至少要出现在 2 篇伪相关文档里
PRF_WEIGHT = 0.5      # 扩展路在 RRF 里的权重（低于原始路，防止反客为主）
_PRF_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9\-]{2,}")
_PRF_STOPWORDS = {
    "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
    "have", "has", "had", "not", "but", "can", "could", "may", "might", "our",
    "their", "its", "these", "those", "such", "than", "into", "using", "used",
    "use", "based", "also", "however", "which", "while", "when", "where", "how",
    "what", "all", "any", "both", "each", "more", "most", "other", "some", "only",
    "results", "approach", "method", "methods", "paper", "study", "propose",
}


def _prf_enabled() -> bool:
    """PRF 开关（默认关闭，评测用 LITRADAR_PRF=1 打开做对照）"""
    return os.getenv("LITRADAR_PRF", "0") == "1"


def prf_terms(docs: list[dict], keywords: list[str], limit: int = PRF_TERMS) -> list[str]:
    """从伪相关文档抽扩展词（纯本地统计，无 LLM）

    只保留在 ≥2 篇伪相关文档出现的英文术语，剔除停用词 / 来源与年份噪声词 /
    查询里已有的词；按文档频次降序取前 limit 个。返回小写词形。
    """
    existing: set[str] = set()
    for kw in keywords or []:
        existing.update(w.lower() for w in _PRF_TOKEN_RE.findall(str(kw)))
    noise = set(_WEB_NOISE_WORDS) | _PRF_STOPWORDS
    df: dict[str, int] = {}
    for doc in (docs or [])[:PRF_DOCS]:
        text = f"{doc.get('title') or ''} {doc.get('abstract') or ''}"
        seen = {w.lower() for w in _PRF_TOKEN_RE.findall(text)}
        for term in seen:
            if term in existing or term in noise or _WEB_YEAR_RE.match(term):
                continue
            df[term] = df.get(term, 0) + 1
    cands = [(t, n) for t, n in df.items() if n >= PRF_MIN_DF]
    cands.sort(key=lambda item: (-item[1], item[0]))
    return [t for t, _ in cands[:limit]]


# 词法路选路阈值：库内篇数 ≤500 走 LIKE（子串命中更宽、无分词最小词长限制），
# 超过 500 走 FULLTEXT（倒排索引，避免 LIKE 全表扫描）
FULLTEXT_MIN_DOCS = 500


# 双路召回开关与 RRF 参数（评测归因用环境变量，缺省开启）
def _vector_recall_enabled() -> bool:
    """向量路开关：置 0 可退回单路词法召回做对照"""
    return os.getenv("LITRADAR_VECTOR_RECALL", "1") != "0"


def _domain_boost() -> float:
    """方向领域软加权的 RRF 权重（默认 0=关闭，LITRADAR_DOMAIN_BOOST 可开启实验）

    默认关闭的原因：方向路由已把候选缩到同一订阅，领域表在候选内覆盖率 95%+，
    加成近似「人人有份」；受控 A/B 显示权重 0.3 下 top-k 命中集合完全不变，
    权重 ≥1 时反而把领域分高但与问句无关的文献顶到前面。领域表保留作数据资产，
    检索不再叠加这路无增益的加权。
    """
    try:
        return float(os.getenv("LITRADAR_DOMAIN_BOOST", "0"))
    except ValueError:
        return 0.0


def _rrf_k() -> int:
    """RRF 平滑常数 k（越大越弱化头部名次差异）

    缺省 10：本语料实测对照 k=60 → 15/23、k=10 → 16/23（多补回 Q10 期望文献 #4），
    故取 10；可用 LITRADAR_RRF_K 覆盖
    """
    try:
        return int(os.getenv("LITRADAR_RRF_K", "10"))
    except ValueError:
        return 10


# ---------- ① 文献库检索（双路召回 → RRF 融合 → 元数据增强） ----------

def search_library(query_struct: dict, top_k: int = LIBRARY_TOP_K,
                   user_id: int | None = None,
                   vector_weight: float = 1.0) -> list[dict]:
    """库内检索：词法路（FULLTEXT/LIKE）+ 向量路（本地 bge）双路召回 → RRF 融合

    :param user_id: 传入则按用户订阅做隔离（工具层 library_search 权限校验，编排方案 v4 §3）
    :param vector_weight: 向量路在 RRF 里的权重（词法路固定 1）；缺省 1.0 即等权
    """
    ranked = _rank_keywords(query_struct, top_k, user_id, vector_weight)
    # 第二组关键词（quick 通道施事名词派生词集）再召回一次 → 两组名次 RRF 融合（§39 续）
    alt = [k for k in (query_struct.get("alt_keywords") or []) if len(k) >= 2]
    if alt:
        # 第二组词是独立召回集，不再套用第一组的派生词校验（避免重复查库）
        alt_struct = {**query_struct, "keywords": alt, "tool_keywords": [],
                      "derived_keywords": []}
        ranked = _fuse_keyword_sets(ranked, _rank_keywords(alt_struct, top_k, user_id,
                                                           vector_weight))

    # PRF 二次召回（默认关闭）：首轮头部文档抽扩展词 → 再召回一次 → 加权 RRF
    if _prf_enabled() and len(ranked) >= PRF_MIN_DOCS:
        try:
            ranked = _apply_prf(query_struct, ranked, top_k, user_id, vector_weight)
        except Exception as e:
            print(f"[retriever] PRF 扩展失败，沿用首轮结果: {e}", file=sys.stderr)

    # 元数据增强（零 LLM）→ 统一证据结构
    ranked = enhance_meta(ranked[:top_k])
    return [_to_evidence(r, origin="library") for r in ranked]


def _apply_prf(query_struct: dict, ranked: list[dict], top_k: int,
               user_id: int | None, vector_weight: float) -> list[dict]:
    """PRF：用首轮头部文档的扩展词再检索一次，与首轮按名次加权融合

    扩展路权重固定 PRF_WEIGHT（<1），保证原查询的排序不被反馈词反客为主。
    扩展词为空或二轮零命中时原样返回首轮结果。
    """
    keywords = _lexical_keywords(query_struct)
    extra = prf_terms(ranked, keywords)
    if not extra:
        return ranked
    prf_struct = {**query_struct,
                  "keywords": list(dict.fromkeys([*keywords, *extra])),
                  "tool_keywords": [], "derived_keywords": [], "alt_keywords": []}
    ranked_prf = _rank_keywords(prf_struct, top_k, user_id, vector_weight)
    if not ranked_prf:
        return ranked
    pool: dict[str, dict] = {}
    for row in [*ranked, *ranked_prf]:
        pool.setdefault(str(row["id"]), row)
    fused = rerank_mod.rrf_fuse([[str(r["id"]) for r in ranked],
                                 [str(r["id"]) for r in ranked_prf]],
                                k=_rrf_k(), weights=[1.0, PRF_WEIGHT])
    return [pool[i] for i in fused if i in pool]


def _terms_in_library(terms: list[str], user_id: int | None = None) -> set[str]:
    """库内存在性校验：返回在 title/abstract 有字面命中的词（小写）

    词形扩展会产出库里不存在的写法（长全称机械拼出的缩写等），这类词只贡献噪声，
    检索前剔除。查询失败按「全部存在」处理，避免误删。
    """
    found: set[str] = set()
    for t in terms:
        where, params = ["(title LIKE %s OR abstract LIKE %s)"], [f"%{t}%", f"%{t}%"]
        _apply_filters(where, params, {}, user_id=user_id)
        sql = f"SELECT 1 AS hit FROM papers WHERE {' AND '.join(where)} LIMIT 1"
        try:
            with engine.connect() as conn:
                hit = conn.exec_driver_sql(sql, tuple(params)).first()
        except Exception:
            return {x.lower() for x in terms}
        if hit:
            found.add(t.lower())
    return found


def _drop_unknown_derived(keywords: list[str], derived: list[str],
                          user_id: int | None = None) -> list[str]:
    """剔除库里零命中的扩展词；模型原词不受影响（全被剔除时保底留第一个词）"""
    if not derived:
        return keywords
    known = _terms_in_library(derived, user_id=user_id)
    drop = {d.lower() for d in derived if d.lower() not in known}
    kept = [k for k in keywords if k.lower() not in drop]
    return kept or keywords[:1]


def _lexical_keywords(query_struct: dict) -> list[str]:
    """词法路检索词：默认工具入参（planner 子问题词）优先，缺省用改写关键词

    LITRADAR_LEX_KEYWORDS 用于评测切换：tool（缺省）/ rewrite / union
    """
    policy = os.getenv("LITRADAR_LEX_KEYWORDS", "tool")
    rewrite = list(query_struct.get("keywords") or [])
    tool = list(query_struct.get("tool_keywords") or [])
    if policy == "rewrite":
        kws = rewrite or tool
    elif policy == "union":
        kws = list(dict.fromkeys(tool + rewrite)) or rewrite
    else:                                   # tool：当前基线
        kws = tool or rewrite
    return [k for k in kws if len(k) >= 2]


def _rank_keywords(query_struct: dict, top_k: int, user_id: int | None,
                   vector_weight: float = 1.0) -> list[dict]:
    """单组关键词的双路召回 + 融合（原 search_library 主体，按关键词集可重复调用）"""
    keywords = _lexical_keywords(query_struct)
    # 扩展词先过库内存活性校验：库里没有的写法（如机械拼出的缩写）只加噪声不加召回
    keywords = _drop_unknown_derived(keywords, query_struct.get("derived_keywords") or [],
                                     user_id=user_id)
    # 词法路查询优先取本轮关键词：会话级 query（phrase 模式下即原始中文问句）与全英文语料几乎无交集，
    # 直接用于 BM25 会让排序与检索词无关、top_k 退化为固定集合，把已召回的期望文献挤出
    text = " ".join(keywords) or query_struct.get("query") or ""
    filters = query_struct.get("filters") or {}

    # 路1 词法：零命中逐级放宽过滤（原 filters → 去年份 → 再去来源），user_id 权限隔离永不放宽
    rows_lex = _search_relaxed(text, keywords, filters, top_k, user_id=user_id)
    ranked_lex = rerank_mod.rerank(text, rows_lex)     # 词法路名次（BM25）

    # 路2 向量 + RRF 融合（模型不可用/零候选/异常 → 直接回落词法路）
    return _fuse_vector(query_struct, filters, ranked_lex, top_k, user_id=user_id,
                        vector_weight=vector_weight)


def _fuse_keyword_sets(ranked_a: list[dict], ranked_b: list[dict]) -> list[dict]:
    """多关键词集 RRF 融合：同一问句两组改写词各召回一次，按名次融合（§39 续）

    只做名次融合、不再加权：两组词分别覆盖「对象/分类」与「具体部件」两种表述，
    融合后两边的头部文献都能保留（单组关键词各自会丢掉对方命中的期望文献）。
    """
    pool: dict[str, dict] = {}
    for row in [*ranked_a, *ranked_b]:
        pool.setdefault(str(row["id"]), row)
    fused = rerank_mod.rrf_fuse([[str(r["id"]) for r in ranked_a],
                                 [str(r["id"]) for r in ranked_b]], k=_rrf_k())
    return [pool[i] for i in fused if i in pool]


def _domain_rank_list(row_lists: list[list[dict]], filters: dict) -> list[str]:
    """方向领域软加权的第三路名次：按 filters.subscription_id 命中的领域排序候选文献"""
    sub_id = (filters or {}).get("subscription_id")
    if not sub_id:
        return []
    try:
        ids = list(dict.fromkeys(str(r["id"]) for rows in row_lists for r in rows))
        from ai.domain_score import direction_paper_ranking
        return [str(x) for x in direction_paper_ranking(int(sub_id), [int(i) for i in ids])]
    except Exception:
        return []


def _fuse_vector(query_struct: dict, filters: dict, ranked_lex: list[dict], top_k: int,
                 user_id: int | None, vector_weight: float = 1.0) -> list[dict]:
    """向量路召回 + RRF 融合：两路名次融合后返回；vector_weight 放大向量路名次贡献

    命中方向时叠加第三路（领域相关度）小幅软加权，不改变候选集合。
    """
    if not _vector_recall_enabled() or not vector_mod.available():
        return ranked_lex[:top_k]
    rows_dense = _scope_rows(filters, user_id=user_id)
    ranked_dense = vector_mod.rank(_dense_query(query_struct), rows_dense)
    if not ranked_dense:
        return ranked_lex[:top_k]
    pool: dict[str, dict] = {}
    for row in [*ranked_lex, *rows_dense]:
        pool.setdefault(str(row["id"]), row)
    lists = [[str(r["id"]) for r in ranked_lex], [str(r["id"]) for r in ranked_dense]]
    weights = [1.0, float(vector_weight)]
    boost = _domain_boost()
    if boost > 0:
        domain_rank = _domain_rank_list([ranked_lex, ranked_dense], filters)
        if domain_rank:
            lists.append(domain_rank)
            weights.append(boost)
    fused = rerank_mod.rrf_fuse(lists, k=_rrf_k(), weights=weights)
    return [pool[i] for i in fused if i in pool]


def _dense_query(query_struct: dict) -> str:
    """向量路查询文本：多语模型直接用原始问句；英文模型优先英文检索词

    bge-m3 支持跨语检索，中文整句比关键词串更能表达意图（10 题实测期望文献
    平均名次 72.6 → 27.0）；bge-en 系列编码中文明显退化，只能用关键词串。
    """
    raw = (query_struct.get("raw_query") or "").strip()
    kws = [k for k in (query_struct.get("keywords") or []) if len(k) >= 2]
    ascii_kws = [k for k in kws if k.isascii() and any(c.isalpha() for c in k)]
    if raw and vector_mod.MULTILINGUAL:
        # 「有哪些/因素/组成」类问句要的是具体部件名，关键词串的向量名次更准
        # （Q2 核心组件、Q6 影响因素实测：关键词路 2/2、整句路 0/2）
        if any(m in raw for m in _KEYWORD_DENSE_MARKERS):
            return " ".join(ascii_kws) or raw
        return raw
    return " ".join(ascii_kws) or raw or (query_struct.get("query") or "")


def _filter_chain(filters: dict) -> list[dict]:
    """逐级放宽的过滤链：原 filters → 去年份 → 再去来源

    user_id 由调用方固定传入，不在此链中放宽（权限隔离硬约束）
    """
    chain = [dict(filters)]
    cur = chain[-1]
    if cur.get("year_from") or cur.get("year_to"):
        cur = {**cur, "year_from": "", "year_to": ""}
        chain.append(cur)
    if cur.get("sources"):
        chain.append({**cur, "sources": []})
    return chain


def _library_size(user_id: int | None = None) -> int:
    """库内可检索篇数（按用户隔离）；查询失败按大库处理，保持 FULLTEXT 主路

    只数用户可见范围的篇数，不带年份/来源过滤：选路看的是库规模，
    不是单次查询的过滤条件（放宽链逐级重试时不应反复换路）。
    """
    where, params = ["1=1"], []
    _apply_filters(where, params, {}, user_id=user_id)
    sql = f"SELECT COUNT(*) AS n FROM papers WHERE {' AND '.join(where)}"
    try:
        with engine.connect() as conn:
            row = conn.exec_driver_sql(sql, tuple(params)).mappings().first()
        return int((row or {}).get("n") or 0)
    except Exception:
        return FULLTEXT_MIN_DOCS + 1


def _search_relaxed(text: str, keywords: list[str], filters: dict, top_k: int,
                    user_id: int | None) -> list[dict]:
    """按放宽链逐级召回：每级先走主路，零命中再换另一路；任一级有结果即返回

    主路按库规模选：篇数 ≤ FULLTEXT_MIN_DOCS 用 LIKE，超过则用 FULLTEXT。
    """
    limit = max(LIBRARY_CANDIDATES, top_k * 3)
    fulltext_first = _library_size(user_id) > FULLTEXT_MIN_DOCS
    for f in _filter_chain(filters):
        if fulltext_first:
            rows = _fulltext_search(text, keywords, f, limit=limit, user_id=user_id)
            if not rows:
                rows = _like_search(text, keywords, f, limit=limit, user_id=user_id)
        else:
            rows = _like_search(text, keywords, f, limit=limit, user_id=user_id)
            if not rows:
                rows = _fulltext_search(text, keywords, f, limit=limit, user_id=user_id)
        if rows:
            return rows
    return []


def _scope_rows(filters: dict, user_id: int | None) -> list[dict]:
    """向量路候选范围：与词法路同一放宽链、同一用户隔离，仅去掉关键词命中条件"""
    for f in _filter_chain(filters):
        rows = _scope_query(f, user_id=user_id)
        if rows:
            return rows
    return []


def _scope_query(filters: dict, user_id: int | None,
                 limit: int = VECTOR_CANDIDATES) -> list[dict]:
    """按元数据过滤取候选行（不参与关键词打分）：向量路候选池的确定性来源"""
    where, params = ["1=1"], []
    _apply_filters(where, params, filters, user_id=user_id)
    # 与 FULLTEXT/LIKE 一致保留原生 SQL，仅换执行通道
    sql = f"SELECT * FROM papers WHERE {' AND '.join(where)} ORDER BY id LIMIT {int(limit)}"
    with engine.connect() as conn:
        result = conn.exec_driver_sql(sql, tuple(params))
        return [dict(r) for r in result.mappings().all()]


def _fulltext_search(text: str, keywords: list[str], filters: dict, limit: int,
                     user_id: int | None = None) -> list[dict]:
    """FULLTEXT 自然语言模式召回（类 BM25 打分，负责召回层）"""
    against = " ".join(keywords) if keywords else text
    if not against.strip():
        return []
    where, params = ["MATCH(title, abstract) AGAINST (%s IN NATURAL LANGUAGE MODE)"], [against]
    _apply_filters(where, params, filters, user_id=user_id)
    # 全文检索保留原生 SQL（spec §6.4 允许），仅把执行通道换成 SQLAlchemy 连接
    sql = f"""SELECT * FROM papers WHERE {' AND '.join(where)}
              ORDER BY MATCH(title, abstract) AGAINST (%s IN NATURAL LANGUAGE MODE) DESC
              LIMIT {int(limit)}"""
    with engine.connect() as conn:
        result = conn.exec_driver_sql(sql, tuple(params + [against]))
        return [dict(r) for r in result.mappings().all()]


def _like_search(text: str, keywords: list[str], filters: dict, limit: int,
                 user_id: int | None = None) -> list[dict]:
    """LIKE 模糊兜底：任一关键词命中 title 或 abstract"""
    kws = keywords or extract_keywords(text)
    if not kws:
        return []
    conds = " OR ".join(["title LIKE %s OR abstract LIKE %s"] * len(kws))
    params = [p for k in kws for p in (f"%{k}%", f"%{k}%")]
    where = [f"({conds})"]
    _apply_filters(where, params, filters, user_id=user_id)
    # LIKE 兜底同样保留原生 SQL，仅换执行通道
    sql = f"""SELECT * FROM papers WHERE {' AND '.join(where)}
              ORDER BY published_at DESC LIMIT {int(limit)}"""
    with engine.connect() as conn:
        result = conn.exec_driver_sql(sql, tuple(params))
        return [dict(r) for r in result.mappings().all()]


def list_directions(user_id: int) -> list[dict]:
    """用户的启用方向（方向归属判断用）：[{id, name, keywords}]，按 id 升序"""
    with engine.connect() as conn:
        rows = conn.exec_driver_sql(
            "SELECT id, name, keywords FROM subscriptions"
            " WHERE user_id = %s AND active = 1 ORDER BY id", (user_id,)).mappings().all()
    out = []
    for r in rows:
        kws = r["keywords"]
        if isinstance(kws, str):
            try:
                kws = json.loads(kws)
            except json.JSONDecodeError:
                kws = []
        out.append({"id": int(r["id"]), "name": r["name"],
                    "keywords": [str(k) for k in (kws or [])]})
    return out


def _apply_filters(where: list[str], params: list, filters: dict,
                   user_id: int | None = None) -> None:
    """元数据过滤（层1，确定性）：年份 / 来源 / 分类 / 用户隔离（对齐 AI 方案 §3.1）

    :param user_id: 传入则限定在该用户订阅关联的文献范围内（v4 工具层权限隔离）
    """
    if user_id:
        where.append(
            "id IN (SELECT sp.paper_id FROM subscription_papers sp"
            " JOIN subscriptions s ON s.id = sp.subscription_id WHERE s.user_id = %s)")
        params.append(user_id)
    if filters.get("subscription_id"):
        # 方向限定：只在该订阅关联的文献内检索（方向归属由 rewrite.match_direction 判定）
        sub_id = int(filters["subscription_id"])
        if user_id:
            where.append(
                "id IN (SELECT sp.paper_id FROM subscription_papers sp"
                " JOIN subscriptions s ON s.id = sp.subscription_id"
                " WHERE sp.subscription_id = %s AND s.user_id = %s)")
            params.extend([sub_id, user_id])
        else:
            where.append(
                "id IN (SELECT paper_id FROM subscription_papers WHERE subscription_id = %s)")
            params.append(sub_id)
    if filters.get("year_from"):
        where.append("YEAR(published_at) >= %s")
        params.append(int(filters["year_from"]))
    if filters.get("year_to"):
        where.append("YEAR(published_at) <= %s")
        params.append(int(filters["year_to"]))
    srcs = normalize_library_sources(filters.get("sources"))
    if srcs:
        where.append("source IN (%s)" % ",".join(["%s"] * len(srcs)))
        params.extend(srcs)


# ---------- ② 实时网络检索（外部数据源实时拉取） ----------

# web 关键词形态护栏（§37）：适配器以 all:"<关键词>" 精确短语匹配，长中英混排串 /
# 携带来源与年份噪声的短语必然 0 命中，故送入适配器前统一压成短英文术语
WEB_KEYWORD_MAX_WORDS = 3   # 单词条词数上限，超出即拆成相邻二元组
WEB_KEYWORD_MAX = 6         # 清洗后关键词条数上限（约束检索式长度）
_WEB_WORD_RE = re.compile(r"[A-Za-z][A-Za-z0-9_\-]*")   # 只取英文词（连字符保持整词）
_WEB_YEAR_RE = re.compile(r"^(19|20)\d{2}$")
_WEB_NOISE_WORDS = {"arxiv", "semantic", "scholar", "wanfang", "journal", "preprint",
                    "conference", "proceedings", "paper", "papers", "article",
                    "publication", "venue"}


def sanitize_web_keywords(keywords: list[str]) -> list[str]:
    """网络检索关键词清洗：剔噪 + 长短语拆二元组 + 去重 + 截断（纯确定性，无 LLM）

    Planner 送来的关键词常为长中英混排短语且含 "arXiv" / 年份 / 期刊类型词，
    直接进 arXiv 检索式会因精确短语匹配而恒 0 命中；此处按「短英文术语」降形。
    """
    out, seen = [], set()
    for kw in keywords or []:
        if not isinstance(kw, str):
            continue
        for term in _web_terms(_web_content_words(kw)):
            key = term.lower()
            if key in seen:
                continue
            seen.add(key)
            out.append(term)
            if len(out) >= WEB_KEYWORD_MAX:
                return out
    return out


def _web_content_words(kw: str) -> list[str]:
    """切词并剔噪：丢掉来源 / 期刊类型词、纯年份与无 ASCII 字母的 token（中文对英文语料无效）"""
    return [w for w in _WEB_WORD_RE.findall(kw)
            if w.lower() not in _WEB_NOISE_WORDS and not _WEB_YEAR_RE.match(w)]


def _web_terms(words: list[str]) -> list[str]:
    """降形：≤3 词原样保留；>3 词拆成相邻二元组（真实搭配才有命中可能）"""
    if len(words) <= WEB_KEYWORD_MAX_WORDS:
        return [" ".join(words)] if words else []
    return [" ".join(words[i:i + 2]) for i in range(len(words) - 1)]


def search_web(query_struct: dict, top_k: int = WEB_TOP_K) -> list[dict]:
    """实时拉取外部数据源（arXiv / Semantic Scholar；万方无 API 优雅降级跳过）"""
    keywords = sanitize_web_keywords(
        query_struct.get("keywords") or extract_keywords(query_struct.get("query", "")))
    if not keywords:
        return []
    since = datetime.now() - timedelta(days=365)  # 实时路默认 1 年窗口
    evidence: list[dict] = []
    per_source = max(2, top_k // 2)
    for label in ("arXiv", "Semantic Scholar"):
        adapter = resolve_source(label)
        if adapter is None:
            continue
        try:
            records = adapter.fetch(keywords, since, max_results=per_source)
            evidence.extend(_to_evidence({
                "id": r.external_id, "external_id": r.external_id, "source": r.source,
                "title": r.title, "authors": json.dumps(r.authors, ensure_ascii=False),
                "abstract": r.abstract, "journal": r.journal,
                "published_at": r.published_at, "url": r.url,
                "raw_meta": json.dumps(r.raw_meta, ensure_ascii=False),
            }, origin="web") for r in records)
        except Exception as e:
            # 走 stderr：本模块也会在 MCP stdio 子进程里执行，stdout 是 JSON-RPC 通道，
            # 往 stdout 打印会把协议报文冲掉（客户端解析失败 → 无谓降级回进程内实现）
            print(f"[retriever] 实时检索 {label} 失败: {e}", file=sys.stderr)
    return evidence[:top_k]


# ---------- ③ 记忆检索（历史会话上下文） ----------

def search_memory(memory_records: list[dict], query: str,
                  keywords: list[str] | None = None, top_k: int = MEMORY_TOP_K) -> list[dict]:
    """从历史会话召回相关问答：关键词重叠打分，并把引用过的库内论文还原成真实证据

    - 关键词取「改写词 ∪ 原问句规则词」：改写词可能是英文、历史记忆是中文，
      只用改写词会零重叠漏召回。
    - 每条记忆先输出其引用过的库内论文（origin=library，可被引用统计），
      再附一条记忆摘要供 LLM 理解上下文。
    """
    if not memory_records:
        return []
    kws = {str(k).lower() for k in (keywords or []) if str(k).strip()}
    kws |= {str(k).lower() for k in extract_keywords(query)}
    if not kws:
        return []
    scored = []
    for rec in memory_records:
        text = (f"{rec.get('query', '')} {' '.join(rec.get('points') or [])} "
                f"{rec.get('answer', '')}").lower()
        hits = sum(1 for k in kws if k in text)
        if hits > 0:
            scored.append((hits, rec))
    scored.sort(key=lambda x: -x[0])

    out: list[dict] = []
    seen_papers: set[str] = set()
    for hits, rec in scored:
        score = hits / max(len(kws), 1)
        for paper in rec.get("papers") or []:
            pid = str(paper.get("id", ""))
            if not pid or pid in seen_papers:
                continue
            seen_papers.add(pid)
            ev = dict(paper)
            ev.update({"origin": "library", "via": "memory", "score": score})
            out.append(ev)
        out.append({
            "id": f"memory-{rec.get('session_id', '')}",
            "title": rec.get("query", "")[:80],
            "abstract": (rec.get("answer") or "")[:ABSTRACT_SNIPPET],
            "source": "会话记忆", "url": "", "published_at": "",
            "authors": [], "origin": "memory", "score": score,
        })
        if len(out) >= top_k:
            break
    return out[:top_k]


# ---------- 证据汇总（去重 + 排序，对齐 §2.4「三路证据汇总」） ----------

def merge_evidence(*evidence_lists: list[dict]) -> list[dict]:
    """跨路去重（标题归一化）+ 保序合并：library → web → memory"""
    seen: set[str] = set()
    merged: list[dict] = []
    for lst in evidence_lists:
        for ev in lst:
            key = normalize_title(ev.get("title", ""))
            if not key or key in seen:
                continue
            seen.add(key)
            merged.append(ev)
    return merged


def evidence_limit(complexity: str | None) -> int:
    """档位 → 库内证据最终上限（quick/normal 8、deep 12；未知档位回落 normal）"""
    return EVIDENCE_LIMIT.get(complexity or "", LIBRARY_TOP_K)


def fuse_library_evidence(rank_lists: list[list[str]], pool: dict[str, dict],
                          limit: int, seed_lists: list[list[str]] | None = None,
                          seed_per_list: int = 3) -> list[dict]:
    """跨子查询库证据融合（查询分解方案 §2.3–2.5，缺口补检见 §2.6）

    多次 library_search 各自的有序 id 列表 → RRF 名次融合 → 标题归一化去重 → 按档位截断。
    只作用于库检索；网络/记忆证据不入本候选池。

    缺口/概念组（seed_lists）按名次轮转优先占位（每组第 1 名 → 每组第 2 名 ……
    最多 seed_per_list 轮）：补检只针对缺失概念，若仍按全局 RRF 稀释，
    补到的证据会被通用文献挤出（方案 1.4 的已知局限），补检即失去意义。

    :param rank_lists: 每次检索的命中 id 有序列表（名次从 1 起）
    :param pool: id → 证据 dict（多次检索结果池，同 id 后者覆盖前者）
    :param limit: 最终库证据条数上限
    :param seed_lists: 缺口/facet 组的命中 id 有序列表（按名次轮转优先占位）
    :param seed_per_list: 每组参与轮转占位的最大名次深度
    """
    if limit <= 0 or not rank_lists:
        return []
    seen: set[str] = set()
    out: list[dict] = []

    def take(pid) -> bool:
        ev = pool.get(str(pid))
        if not ev:
            return False
        key = normalize_title(ev.get("title", ""))
        if not key or key in seen:
            return False
        seen.add(key)
        out.append(ev)
        return True

    # ① facet 组按名次轮转占位：先每组第 1 名，再每组第 2 名……
    # 这样每个概念都能拿到保底名额，不会因某一组头部更多而挤掉其它组。
    for rank in range(seed_per_list):
        for lst in seed_lists or []:
            if len(out) >= limit:
                break
            if rank < len(lst):
                take(lst[rank])
        if len(out) >= limit:
            break

    # ② 其余名额按全局 RRF 顺序填充
    if len(out) < limit:
        fused = rerank_mod.rrf_fuse(
            [[str(pid) for pid in lst] for lst in rank_lists], k=_rrf_k())
        for pid in fused:
            if len(out) >= limit:
                break
            take(pid)
    return out


# ---------- 工具 ----------

def _to_evidence(row: dict, origin: str) -> dict:
    """papers 行 / 适配器记录 → 统一证据结构（保留原文引用，切片截断控制 token）"""
    authors = row.get("authors")
    if isinstance(authors, str):
        try:
            authors = json.loads(authors)
        except json.JSONDecodeError:
            authors = []
    abstract = row.get("abstract") or ""
    published = row.get("published_at")
    if isinstance(published, datetime):
        published = published.strftime("%Y-%m-%d")
    return {
        "id": str(row.get("id") or row.get("external_id") or ""),
        "external_id": row.get("external_id") or "",
        "title": row.get("title") or "",
        "abstract": abstract[:ABSTRACT_SNIPPET],
        "journal": row.get("journal") or "",
        "source": row.get("source") or "",
        "url": row.get("url") or "",
        "published_at": str(published or ""),
        "authors": authors if isinstance(authors, list) else [],
        "origin": origin,
        "journal_level": row.get("journal_level", ""),
        "ccf": row.get("ccf", ""),
        "cas_zone": row.get("cas_zone", ""),
    }
