# 用例：检索层召回缺陷修复（P1 放宽回退链 / P3c LIKE 全文条件 / 双路召回 RRF 融合）
# 纯单元测试：monkeypatch 检索原语、rerank 与向量路，不依赖数据库
import pytest

from ai import retriever


def _row(pid, title="t", abstract="a"):
    return {"id": pid, "title": title, "abstract": abstract}


def _mock_lexical(monkeypatch, rows):
    """词法路桩：FULLTEXT 直接命中，跳过 LIKE 与精排"""
    monkeypatch.setattr(retriever, "_library_size",
                        lambda user_id=None: retriever.FULLTEXT_MIN_DOCS + 1)
    monkeypatch.setattr(retriever, "_fulltext_search", lambda *a, **k: list(rows))
    monkeypatch.setattr(retriever, "_like_search", lambda *a, **k: [])
    monkeypatch.setattr(retriever.rerank_mod, "rerank", lambda text, r: r)
    monkeypatch.setattr(retriever, "enhance_meta", lambda r: r)


def _mock_vector(monkeypatch, available, scope_rows, ranked_ids):
    """向量路桩：available/候选范围/向量名次全为可注入"""
    monkeypatch.setattr(retriever.vector_mod, "available", lambda: available)
    monkeypatch.setattr(retriever, "_scope_rows", scope_rows)
    monkeypatch.setattr(retriever.vector_mod, "rank",
                        lambda query, rows: [r for pid in ranked_ids
                                             for r in rows if str(r["id"]) == pid])


def test_library_search_relax_year_then_sources(monkeypatch):
    """P1：原 filters 零命中 → 去年份 → 再去来源逐级放宽；user_id 永不放宽"""
    monkeypatch.setenv("LITRADAR_VECTOR_RECALL", "0")   # 本用例只验词法放宽链，关掉向量路避免触库
    seen = []

    def fake_fulltext(text, keywords, filters, limit, user_id=None):
        seen.append((dict(filters), user_id))
        # 仅当去年份且去来源时命中（复现「年份过滤在 2026 语料上等于自杀」）
        if not filters.get("year_from") and not filters.get("year_to") \
                and not filters.get("sources"):
            return [_row(33)]
        return []

    monkeypatch.setattr(retriever, "_library_size",
                        lambda user_id=None: retriever.FULLTEXT_MIN_DOCS + 1)
    monkeypatch.setattr(retriever, "_fulltext_search", fake_fulltext)
    monkeypatch.setattr(retriever, "_like_search", lambda *a, **k: [])
    monkeypatch.setattr(retriever.rerank_mod, "rerank", lambda text, rows: rows)
    monkeypatch.setattr(retriever, "enhance_meta", lambda rows: rows)

    out = retriever.search_library(
        {"query": "GraphRAG", "keywords": ["GraphRAG"],
         "filters": {"year_from": "2023", "year_to": "2025", "sources": ["arxiv"]}},
        user_id=1)

    # 三次 FULLTEXT 尝试：原 filters → 去年份 → 去年份 + 去来源
    assert [f["year_from"] for f, _ in seen] == ["2023", "", ""]
    assert [f["sources"] for f, _ in seen] == [["arxiv"], ["arxiv"], []]
    # user_id 权限隔离永不放宽：每次调用都带 user_id=1
    assert [uid for _, uid in seen] == [1, 1, 1]
    # 末级放宽后命中 #33
    assert [e["id"] for e in out] == ["33"]


class _Res:
    def mappings(self):
        return self

    def all(self):
        return []


class _Conn:
    def __init__(self, sqls):
        self._sqls = sqls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def exec_driver_sql(self, sql, params):
        self._sqls.append((sql, list(params)))
        return _Res()


class _Engine:
    def __init__(self, sqls):
        self._sqls = sqls

    def connect(self):
        return _Conn(self._sqls)


def test_like_search_matches_title_or_abstract(monkeypatch):
    """P3c：LIKE 兜底条件须同时覆盖 title 与 abstract（原实现只落 title）"""
    sqls = []
    monkeypatch.setattr(retriever, "engine", _Engine(sqls))

    retriever._like_search("rag", ["rag"], {}, limit=5, user_id=None)

    sql, params = sqls[0]
    assert "title LIKE %s OR abstract LIKE %s" in sql
    assert sql.count("LIKE %s") == 2          # 标题 + 摘要各一个占位符
    assert params.count("%rag%") == 2


def test_lexical_route_switches_by_library_size(monkeypatch):
    """库内篇数 ≤500 → LIKE 优先；>500 → FULLTEXT 优先（另一路仅在零命中时兜底）"""
    calls = []

    def fake_fulltext(*a, **k):
        calls.append("fulltext")
        return [_row(1)]

    def fake_like(*a, **k):
        calls.append("like")
        return [_row(2)]

    monkeypatch.setenv("LITRADAR_VECTOR_RECALL", "0")
    monkeypatch.setattr(retriever, "_fulltext_search", fake_fulltext)
    monkeypatch.setattr(retriever, "_like_search", fake_like)
    monkeypatch.setattr(retriever.rerank_mod, "rerank", lambda text, rows: rows)
    monkeypatch.setattr(retriever, "enhance_meta", lambda rows: rows)

    monkeypatch.setattr(retriever, "_library_size", lambda user_id=None: 102)
    out = retriever.search_library({"keywords": ["rag"]}, top_k=2, user_id=1)
    assert [e["id"] for e in out] == ["2"] and calls == ["like"]

    calls.clear()
    monkeypatch.setattr(retriever, "_library_size", lambda user_id=None: 501)
    out = retriever.search_library({"keywords": ["rag"]}, top_k=2, user_id=1)
    assert [e["id"] for e in out] == ["1"] and calls == ["fulltext"]


# ---------- 双路召回 + RRF 融合 ----------
def test_library_search_dual_recall_rrf(monkeypatch):
    """双路召回：只被向量路排到首位的文献能进 top_k（纯词法单路的 top_k 里没有它）"""
    monkeypatch.setenv("LITRADAR_VECTOR_RECALL", "1")
    _mock_lexical(monkeypatch, [_row(i) for i in (1, 2, 3, 4, 5)])
    _mock_vector(monkeypatch, True, lambda filters, user_id: [_row(1), _row(2), _row(9)],
                 ["9", "1", "2"])

    out = retriever.search_library({"query": "graphrag", "keywords": ["graphrag"]},
                                   top_k=3, user_id=1)

    ids = [e["id"] for e in out]
    assert ids[:2] == ["1", "2"]   # 两路都靠前的仍居首
    assert "9" in ids              # 仅向量路命中的文献被融合捞回


def test_library_search_forwards_vector_weight(monkeypatch):
    """§42：vector_weight 透传到 RRF（quick 传 5.0；不传保持等权 1.0）"""
    seen: list[list[float]] = []

    def fake_fuse(lists, k=60, weights=None):
        seen.append(weights)
        return list(lists[0])

    monkeypatch.setenv("LITRADAR_VECTOR_RECALL", "1")
    _mock_lexical(monkeypatch, [_row(1), _row(2)])
    _mock_vector(monkeypatch, True, lambda filters, user_id: [_row(2), _row(1)], ["2", "1"])
    monkeypatch.setattr(retriever.rerank_mod, "rrf_fuse", fake_fuse)

    retriever.search_library({"keywords": ["rag"]}, top_k=2, user_id=1)
    retriever.search_library({"keywords": ["rag"]}, top_k=12, user_id=1,
                             vector_weight=5.0)

    assert seen == [[1.0, 1.0], [1.0, 5.0]]   # 缺省等权 → quick 放大向量路


def test_library_search_falls_back_to_lexical_when_vector_unavailable(monkeypatch):
    """向量路不可用（模型缺失 / 加载失败）→ 结果与单路词法一致，且不触达向量候选范围"""
    monkeypatch.setenv("LITRADAR_VECTOR_RECALL", "1")
    _mock_lexical(monkeypatch, [_row(1), _row(2), _row(3)])
    _mock_vector(monkeypatch, False,
                 lambda filters, user_id: pytest.fail("不可用时不查向量候选"), ["9"])

    out = retriever.search_library({"query": "graphrag", "keywords": ["graphrag"]},
                                   top_k=2, user_id=1)

    assert [e["id"] for e in out] == ["1", "2"]


def test_library_search_vector_switch_off(monkeypatch):
    """开关置 0（评测对照用）→ 纯单路词法，不查向量候选"""
    monkeypatch.setenv("LITRADAR_VECTOR_RECALL", "0")
    _mock_lexical(monkeypatch, [_row(1), _row(2)])
    _mock_vector(monkeypatch, True,
                 lambda filters, user_id: pytest.fail("开关关闭时不查向量候选"), ["9"])

    out = retriever.search_library({"keywords": ["graphrag"]}, top_k=2, user_id=1)

    assert [e["id"] for e in out] == ["1", "2"]


def test_scope_query_applies_filters_and_user_isolation(monkeypatch):
    """向量路候选 SQL：年份过滤 + 用户隔离子查询都在，且不含关键词命中条件"""
    sqls = []
    monkeypatch.setattr(retriever, "engine", _Engine(sqls))

    retriever._scope_query({"year_from": "2023"}, user_id=7, limit=50)

    sql, params = sqls[0]
    assert "s.user_id = %s" in sql and "subscriptions" in sql
    assert "YEAR(published_at) >= %s" in sql
    assert params == [7, 2023]
    assert "MATCH" not in sql and "LIKE" not in sql   # 候选范围不参与关键词打分


def test_dense_query_prefers_english_keywords():
    """英文语料 + bge-large-en：向量路查询优先取英文检索词"""
    assert retriever._dense_query({"query": "什么是 GraphRAG 方法？",
                                   "keywords": ["GraphRAG", "方法"]}) == "GraphRAG"


def test_dense_query_falls_back_to_raw_question():
    """关键词全为中文碎片（quick 正则产物）→ 退回会话原始问句"""
    assert retriever._dense_query({"query": "什么是 GraphRAG 方法？",
                                   "keywords": ["什么是", "方法"]}) == "什么是 GraphRAG 方法？"


def test_dense_query_uses_full_question_for_multilingual(monkeypatch):
    """多语模型（bge-m3）→ 向量路直接编码用户整句，而非关键词串"""
    monkeypatch.setattr(retriever.vector_mod, "MULTILINGUAL", True)

    out = retriever._dense_query({"raw_query": "什么是 GraphRAG 方法？",
                                  "query": "GraphRAG Graph RAG",
                                  "keywords": ["GraphRAG", "graph indexing"]})

    assert out == "什么是 GraphRAG 方法？"


def test_dense_query_keywords_when_model_is_english_only(monkeypatch):
    """英文专用模型（bge-en）→ 仍取英文关键词串，不编码中文整句"""
    monkeypatch.setattr(retriever.vector_mod, "MULTILINGUAL", False)

    out = retriever._dense_query({"raw_query": "什么是 GraphRAG 方法？",
                                  "keywords": ["GraphRAG", "方法"]})

    assert out == "GraphRAG"


# ---------- web 关键词清洗（§37：Planner 长串 → 短英文术语，救活 arXiv 精确短语匹配） ----------

def test_sanitize_web_keywords_strips_noise_and_years():
    """Q10 形态：剔掉 arXiv / 纯年份 / 期刊类型词，且单词条 ≤3 词"""
    raw = ["arXiv RAG evaluation synthetic queries real queries data scale "
           "task difficulty reliability 2025 2026 journal preprint"]
    out = retriever.sanitize_web_keywords(raw)

    assert out                                          # 保底非空
    assert len(out) <= retriever.WEB_KEYWORD_MAX
    joined = " ".join(out).lower()
    for noise in ("arxiv", "2025", "2026", "journal", "preprint"):
        assert noise not in joined
    assert all(len(t.split()) <= retriever.WEB_KEYWORD_MAX_WORDS for t in out)


# ---------- 跨子查询库证据融合（查询分解方案 §2.3–2.5） ----------

def _pool(ids):
    return {str(i): {"id": str(i), "title": f"论文{i}"} for i in ids}


def test_fuse_library_evidence_orders_by_rrf():
    """多组子查询名次 → RRF 累加：两组都靠前的优先，仅单组出现的排后"""
    out = retriever.fuse_library_evidence(
        [["1", "2", "3"], ["3", "2", "4"]], _pool([1, 2, 3, 4]), limit=4)

    assert [e["id"] for e in out] == ["3", "2", "1", "4"]


def test_fuse_library_evidence_truncates_to_limit():
    """融合后按档位统一截断（deep=12 / normal=8），不把全部候选塞给 LLM"""
    ids = list(range(1, 21))
    out = retriever.fuse_library_evidence([[str(i) for i in ids]], _pool(ids), limit=12)

    assert len(out) == 12
    assert retriever.evidence_limit("normal") == 8
    assert retriever.evidence_limit("deep") == 12
    assert retriever.evidence_limit("quick") == 8


def test_fuse_library_evidence_dedupes_by_normalized_title():
    """同一论文多路重复命中 → 按标题归一化只保留首条"""
    pool = {"1": {"id": "1", "title": "Graph RAG: A Survey"},
            "2": {"id": "2", "title": "graph rag - a survey "}}
    out = retriever.fuse_library_evidence([["1"], ["2"]], pool, limit=8)

    assert [e["id"] for e in out] == ["1"]


def test_fuse_library_evidence_prioritizes_gap_seed():
    """§2.6：缺口补检的 top2 优先占位，其余名额再按全局 RRF 填充"""
    main = ["1", "2", "3", "4", "5"]
    gap = ["9", "8"]
    out = retriever.fuse_library_evidence(
        [main, gap], _pool([1, 2, 3, 4, 5, 8, 9]), limit=4,
        seed_lists=[gap], seed_per_list=2)

    assert [e["id"] for e in out[:2]] == ["9", "8"]
    assert len(out) == 4


def test_sanitize_web_keywords_splits_long_phrase_to_bigrams():
    """Q9 形态：>3 词长短语拆成相邻二元组（真实搭配才有命中可能）"""
    out = retriever.sanitize_web_keywords(["membership inference attack defense"])

    assert out == ["membership inference", "inference attack", "attack defense"]


def test_sanitize_web_keywords_keeps_clean_terms_verbatim():
    """干净短语（§36.2 直调对照用的形态）输入即输出，零回归"""
    assert retriever.sanitize_web_keywords(
        ["GraphRAG", "retrieval-augmented generation"]
    ) == ["GraphRAG", "retrieval-augmented generation"]


def test_sanitize_web_keywords_dedupes_and_caps():
    """大小写不敏感去重（保留首次出现形态）+ 条数上限"""
    raw = ["GraphRAG", "graphrag", "RAG", "RAG", "LLM", "agent", "memory", "review"]
    out = retriever.sanitize_web_keywords(raw)

    assert out == ["GraphRAG", "RAG", "LLM", "agent", "memory", "review"]


def test_sanitize_web_keywords_drops_non_ascii():
    """纯中文关键词对英文语料无效 → 清洗掉（不再拼成 0 命中长串）"""
    assert retriever.sanitize_web_keywords(["对抗攻击防御", "引用操纵"]) == []


def test_search_web_skips_adapters_when_keywords_empty(monkeypatch):
    """清洗后关键词为空 → 直接返回空，不触达任何数据源"""
    monkeypatch.setattr(retriever, "resolve_source", lambda label: pytest.fail("不应触达数据源"))

    assert retriever.search_web({"keywords": ["对抗攻击"], "query": "对抗攻击是什么"}) == []


def test_search_web_passes_sanitized_keywords_to_adapter(monkeypatch):
    """端到端挂钩：送进适配器的是清洗后关键词（长串已拆短、噪声已剔除）"""
    seen: list[list[str]] = []

    class _Adapter:
        def fetch(self, keywords, since, max_results=50):
            seen.append(list(keywords))
            return []

    monkeypatch.setattr(retriever, "resolve_source",
                        lambda label: _Adapter() if label == "arXiv" else None)

    assert retriever.search_web({"keywords": ["membership inference attack defense arXiv"]}) == []
    assert seen == [["membership inference", "inference attack", "attack defense"]]


# ---------- 扩展词库内存活性校验（噪声词剔除） ----------

def test_drop_unknown_derived_removes_absent_terms(monkeypatch):
    """库里零命中的扩展词被剔除；模型原词始终保留"""
    monkeypatch.setattr(retriever, "_terms_in_library", lambda terms, user_id=None: {"rag"})

    out = retriever._drop_unknown_derived(
        ["Graph Retrieval-Augmented Generation", "GRAG", "Graph RAG", "RAG"],
        ["GRAG", "Graph RAG", "RAG"], user_id=None)

    assert out == ["Graph Retrieval-Augmented Generation", "RAG"]


def test_rank_keywords_drops_unknown_derived_before_lexical(monkeypatch):
    """过滤后的词再进 BM25：零命中派生词不出现在检索文本里"""
    seen: list[str] = []
    monkeypatch.setattr(retriever, "_terms_in_library", lambda terms, user_id=None: set())
    monkeypatch.setattr(retriever, "_search_relaxed",
                        lambda text, kws, f, top_k, user_id=None: seen.append(text) or [])
    monkeypatch.setattr(retriever.rerank_mod, "rerank", lambda text, rows: rows)
    monkeypatch.setattr(retriever, "_fuse_vector", lambda *a, **k: [])

    retriever._rank_keywords({"keywords": ["RAG", "GRAG"], "derived_keywords": ["GRAG"]},
                             2, None)

    assert seen == ["RAG"]


def test_lexical_path_prefers_tool_keywords(monkeypatch):
    """normal/deep 带工具入参 → 词法路用工具词，改写关键词原样保留"""
    seen: list[tuple[str, list[str]]] = []
    monkeypatch.setattr(retriever, "_search_relaxed",
                        lambda text, kws, f, top_k, user_id=None:
                        seen.append((text, list(kws))) or [])
    monkeypatch.setattr(retriever.rerank_mod, "rerank", lambda text, rows: rows)
    monkeypatch.setattr(retriever, "_fuse_vector", lambda *a, **k: [])

    retriever._rank_keywords({"keywords": ["rewrite word"],
                              "tool_keywords": ["tool", "word"]}, 2, None)

    assert seen == [("tool word", ["tool", "word"])]


def test_lexical_keywords_policy_switch(monkeypatch):
    """评测开关：tool（缺省）/ rewrite / union 三种词法取词策略"""
    struct = {"keywords": ["rewrite word"], "tool_keywords": ["tool", "word"]}

    monkeypatch.delenv("LITRADAR_LEX_KEYWORDS", raising=False)
    assert retriever._lexical_keywords(struct) == ["tool", "word"]

    monkeypatch.setenv("LITRADAR_LEX_KEYWORDS", "rewrite")
    assert retriever._lexical_keywords(struct) == ["rewrite word"]

    monkeypatch.setenv("LITRADAR_LEX_KEYWORDS", "union")
    assert retriever._lexical_keywords(struct) == ["tool", "word", "rewrite word"]


def test_dense_query_switches_on_question_type(monkeypatch):
    """「有哪些/因素」类问句用关键词串做向量查询，其余用整句"""
    monkeypatch.setattr(retriever.vector_mod, "MULTILINGUAL", True)
    component = {"raw_query": "检索增强生成有哪些核心组件？",
                 "keywords": ["Retrieval-Augmented Generation", "retriever"]}
    definition = {"raw_query": "什么是 GraphRAG 方法？", "keywords": ["GraphRAG"]}

    assert retriever._dense_query(component) == "Retrieval-Augmented Generation retriever"
    assert retriever._dense_query(definition) == "什么是 GraphRAG 方法？"


def test_apply_filters_scopes_to_subscription():
    """方向限定：subscription_id 下推为关联表子查询，且保留用户隔离"""
    where: list[str] = []
    params: list = []

    retriever._apply_filters(where, params, {"subscription_id": 2}, user_id=1)

    sql = " AND ".join(where)
    assert "s.user_id = %s" in sql
    assert "sp.subscription_id = %s" in sql
    assert params == [1, 2, 1]


# ---------- 来源白名单：非法来源值丢弃，不生成零命中的 IN (...) ----------

def test_normalize_library_sources_whitelist():
    """大小写/别名归一化，未知值（journal/preprint）丢弃并去重"""
    assert retriever.normalize_library_sources(["arxiv", "SemanticScholar"]) == \
        ["arXiv", "Semantic Scholar"]
    assert retriever.normalize_library_sources(["journal", "preprint", "会议"]) == []
    assert retriever.normalize_library_sources(["arXiv", "arxiv", "S2"]) == \
        ["arXiv", "Semantic Scholar"]
    assert retriever.normalize_library_sources(None) == []


def test_apply_filters_drops_unknown_sources():
    """非法来源不生成 source IN 条件（等价于不限来源），合法来源仍下推"""
    where: list[str] = []
    params: list = []
    retriever._apply_filters(where, params, {"sources": ["journal", "preprint"]}, user_id=1)
    assert not any("source IN" in w for w in where)

    where, params = [], []
    retriever._apply_filters(where, params, {"sources": ["arxiv"]}, user_id=1)
    assert any("source IN (%s)" in w for w in where)
    assert "arXiv" in params


# ---------- PRF 查询扩展：默认关闭，开启后头部文档抽词二次召回 ----------

def test_prf_terms_filters_and_ranks():
    """扩展词：剔除已有词与停用词，只在 ≥2 篇文档出现的词入选"""
    docs = [
        {"title": "Context compression for RAG", "abstract": "latency cost compression"},
        {"title": "Compression and latency", "abstract": "cost reduction on retrieval"},
        {"title": "Unrelated survey", "abstract": "graph retrieval"},
    ]

    terms = retriever.prf_terms(docs, ["compression"], limit=3)

    assert "compression" not in terms           # 查询已有词不再扩展
    assert "the" not in terms and "and" not in terms
    assert "latency" in terms and "cost" in terms


def test_prf_terms_requires_two_docs():
    """只在单篇出现的词不作扩展（避免偶然词导致漂移）"""
    docs = [{"title": "alpha beta", "abstract": ""}, {"title": "gamma", "abstract": ""}]

    assert retriever.prf_terms(docs, []) == []


def test_prf_enabled_env_switch(monkeypatch):
    """开关语义：缺省关闭，LITRADAR_PRF=1 开启"""
    monkeypatch.delenv("LITRADAR_PRF", raising=False)
    assert retriever._prf_enabled() is False
    monkeypatch.setenv("LITRADAR_PRF", "1")
    assert retriever._prf_enabled() is True


def test_search_library_prf_fuses_second_pass(monkeypatch):
    """开启 PRF：同一查询检索两次，融合后两路都命中的文献排最前"""
    monkeypatch.setenv("LITRADAR_PRF", "1")
    calls: list[list[str]] = []

    def fake_rank(struct, top_k, user_id=None, vector_weight=1.0):
        calls.append(list(struct.get("keywords") or []))
        if len(calls) == 1:
            return [{"id": i, "title": f"t{i}", "abstract": "latency cost"} for i in (1, 2, 3)]
        return [{"id": 3, "title": "t3", "abstract": ""}, {"id": 4, "title": "t4", "abstract": ""}]

    monkeypatch.setattr(retriever, "_rank_keywords", fake_rank)
    monkeypatch.setattr(retriever, "enhance_meta", lambda rows: rows)
    monkeypatch.setattr(retriever, "_to_evidence",
                        lambda r, origin="library": {"id": r["id"], "title": r["title"]})

    ev = retriever.search_library({"keywords": ["compression"], "filters": {}},
                                  top_k=5, user_id=1)

    assert len(calls) == 2
    assert "latency" in calls[1] or "cost" in calls[1]   # 二轮带上了扩展词
    assert ev[0]["id"] == 3                              # 两路都命中的排最前


# ---------- 记忆召回：引用过的库内论文要能还原成可引用证据 ----------

def test_search_memory_expands_cited_papers():
    """记忆里引用过的论文还原为 origin=library 证据；英文工具词不挡中文记忆召回"""
    records = [{
        "session_id": "s1",
        "query": "投毒攻击有哪些代表性工作",
        "answer": "ToxicRAG 研究了投毒攻击。",
        "points": ["投毒攻击"],
        "paper_ids": [41],
        "papers": [{"id": "41", "title": "ToxicRAG", "abstract": "poisoning",
                    "source": "arXiv", "url": "", "published_at": "2024-01-01",
                    "authors": []}],
    }]

    ev = retriever.search_memory(records, "上文提到的投毒攻击", keywords=["poisoning"])

    assert any(e["id"] == "41" and e["origin"] == "library" for e in ev)
    assert any(e["origin"] == "memory" for e in ev)
