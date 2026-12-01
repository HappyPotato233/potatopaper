# 用例：LLM 关键词提取的「复读护栏」（§39：提示词示例被 8B 模型逐字复读 → 重试一次）
#   护栏条件：输出词全部落在旧示例集合（≥2 个）且问句本身未提到 rag / graphrag 等词
import pytest

from ai import rewrite as rewrite_mod


@pytest.fixture(autouse=True)
def _clear_cache():
    """每例前后清空模块级关键词缓存，避免跨例污染"""
    rewrite_mod._KEYWORD_CACHE.clear()
    yield
    rewrite_mod._KEYWORD_CACHE.clear()


def _patcher(monkeypatch, outputs: list):
    """按顺序回放 keywords 列表；记录每次收到的提示词"""
    seen: list[str] = []
    queue = list(outputs)

    def fake_chat_json(agent_key, prompt, **kw):
        seen.append(prompt)
        kws = queue.pop(0) if queue else []
        return {"keywords": kws, "year_from": "", "year_to": "", "sources": [], "cats": []}

    monkeypatch.setattr(rewrite_mod, "chat_json", fake_chat_json)
    return seen


_ECHO = ["Retrieval-Augmented Generation", "Large Language Models", "GraphRAG", "Knowledge Graph"]
_Q2 = "论文中检索增强生成有哪些核心组件？"


def test_echo_triggers_one_retry_then_uses_retry_keywords(monkeypatch):
    """首次复读示例 → 带纠偏提示重试一次，采用重试结果"""
    seen = _patcher(monkeypatch, [_ECHO, ["Retriever", "Vector Database", "Generator"]])

    out = rewrite_mod.extract_keywords_llm(_Q2)

    assert out == {"keywords": ["Retriever", "Vector Database", "Generator"], "rewritten": True}
    assert len(seen) == 2
    # 重试提示词 = 首次已格式化提示词 + 纠偏附加段（占位符已替换，故与首次前缀比对）
    assert "上一次输出" in seen[1] and seen[1].startswith(seen[0])


def test_echo_twice_returns_none_and_skips_cache(monkeypatch):
    """重试后仍复读 → 返回 None（交调用方回退正则关键词），且不写缓存"""
    seen = _patcher(monkeypatch, [_ECHO, _ECHO])

    assert rewrite_mod.extract_keywords_llm(_Q2) is None
    assert len(seen) == 2
    assert _Q2 not in rewrite_mod._KEYWORD_CACHE


def test_query_mentioning_graphrag_is_exempt(monkeypatch):
    """问句本身提到 GraphRAG（Q3 型）→ 不判复读，只调一次；输出按 §43 规则扩展"""
    seen = _patcher(monkeypatch, [_ECHO])

    out = rewrite_mod.extract_keywords_llm("什么是 GraphRAG 方法？")

    # 扩展：Retrieval-Augmented Generation→RAG、Large Language Models→LLM、GraphRAG→Graph RAG
    assert out == {"keywords": _ECHO + ["RAG", "LLM", "Graph RAG"], "rewritten": True,
                   "derived_keywords": ["RAG", "LLM", "Graph RAG"]}
    assert len(seen) == 1


def test_normal_keywords_do_not_trigger_retry(monkeypatch):
    """正常输出（不含示例集）→ 只调一次；全称补一条缩写词 RAG（§43）"""
    kws = ["Retrieval-Augmented Generation", "Retriever", "Generator"]
    seen = _patcher(monkeypatch, [kws])

    out = rewrite_mod.extract_keywords_llm(_Q2)

    assert out == {"keywords": kws + ["RAG"], "rewritten": True,
                   "derived_keywords": ["RAG"]}
    assert len(seen) == 1


def test_keyword_prompt_carries_no_domain_example_terms():
    """提示词形态守卫：不得再出现可被复读的具体领域术语"""
    for term in ("GraphRAG", "Retrieval-Augmented", "Knowledge Graph", "Large Language Models"):
        assert term not in rewrite_mod.KEYWORD_PROMPT
    assert "禁止把本提示词中的任何字句当作关键词" in rewrite_mod.KEYWORD_PROMPT


def test_parse_failure_retries_once(monkeypatch):
    """§43：返回了内容但解析不出 keywords → 同一提示词再试一次"""
    calls: list[str] = []

    def fake_chat_json(agent_key, prompt, **kw):
        calls.append(prompt)
        return None if len(calls) == 1 else {"keywords": ["retriever", "taxonomy"]}

    monkeypatch.setattr(rewrite_mod, "chat_json", fake_chat_json)

    out = rewrite_mod.extract_keywords_llm(_Q2)

    assert len(calls) == 2 and calls[0] == calls[1]
    assert out == {"keywords": ["retriever", "taxonomy"], "rewritten": True}


def test_parse_failure_twice_returns_none(monkeypatch):
    """连续两次解析失败 → 返回 None 交调用方回退正则关键词，且不写缓存"""
    calls: list = []

    def fake_chat_json(agent_key, prompt, **kw):
        calls.append(prompt)
        return None

    monkeypatch.setattr(rewrite_mod, "chat_json", fake_chat_json)

    assert rewrite_mod.extract_keywords_llm(_Q2) is None
    assert len(calls) == 2
    assert _Q2 not in rewrite_mod._KEYWORD_CACHE


def test_llm_unavailable_does_not_retry(monkeypatch):
    """模型不可用（抛异常）不重试：重试也只会再失败一次，白等一轮超时"""
    calls: list = []

    def fake_chat_json(*a, **kw):
        calls.append(1)
        raise RuntimeError("upstream down")

    monkeypatch.setattr(rewrite_mod, "chat_json", fake_chat_json)

    assert rewrite_mod.extract_keywords_llm(_Q2) is None
    assert len(calls) == 1


def test_keyword_extraction_uses_temperature_zero(monkeypatch):
    """温度固定 0（§40）：正常调用与复读重试都必须显式传 temperature=0

    关键词提取是确定映射；不传温度时同一问句会换词，Q1 因此在 0/2~2/2 之间抖。
    """
    calls: list[dict] = []

    def fake_chat_json(agent_key, prompt, **kw):
        calls.append(kw)
        return {"keywords": list(_ECHO)}

    monkeypatch.setattr(rewrite_mod, "chat_json", fake_chat_json)

    # 复读 → 会重试一次，两次调用都要带 temperature=0
    assert rewrite_mod.extract_keywords_llm(_Q2) is None
    assert len(calls) == 2
    assert all(kw.get("temperature") == 0 for kw in calls)


# ---------- phrase 模式：关键词统一走 LLM ----------

def test_phrase_mode_extracts_keywords_with_llm(monkeypatch):
    """phrase 不再只用正则抽词：一次 LLM 取词，结果直接作为检索关键词"""
    seen = _patcher(monkeypatch, [["Retriever", "Vector Database", "Generator"]])

    out = rewrite_mod.rewrite_query(_Q2, mode="phrase")

    assert out["rewritten"] is True
    assert out["keywords"] == ["Retriever", "Vector Database", "Generator"]
    assert out["query"] == "Retriever Vector Database Generator"
    assert len(seen) == 1


def test_phrase_mode_falls_back_to_rule_keywords(monkeypatch):
    """LLM 不可用 → 回退正则关键词，链路不中断"""
    monkeypatch.setattr(rewrite_mod, "chat_json", lambda *a, **kw: None)

    out = rewrite_mod.rewrite_query("RAG 架构", mode="phrase")

    assert out["rewritten"] is False
    assert out["keywords"] == rewrite_mod.extract_keywords("RAG 架构")


def test_phrase_mode_disabled_skips_llm(monkeypatch):
    """显式关闭改写（enabled=False）→ 不调 LLM，仍用正则关键词"""
    calls: list[int] = []
    monkeypatch.setattr(rewrite_mod, "chat_json", lambda *a, **kw: calls.append(1))

    out = rewrite_mod.rewrite_query("RAG 架构", mode="phrase", enabled=False)

    assert calls == [] and out["rewritten"] is False


def test_phrase_mode_caches_by_query(monkeypatch):
    """同一问句只调一次 LLM（模块级缓存命中）"""
    calls: list[str] = []

    def fake_chat_json(agent_key, prompt, **kw):
        calls.append(agent_key)
        return {"keywords": ["cached kw"]}

    monkeypatch.setattr(rewrite_mod, "chat_json", fake_chat_json)

    first = rewrite_mod.rewrite_query(_Q2, mode="phrase")
    second = rewrite_mod.rewrite_query(_Q2, mode="phrase")

    assert calls == ["qa_router"]
    assert first["keywords"] == second["keywords"] == ["cached kw"]


def test_phrase_struct_carries_derived_keywords(monkeypatch):
    """phrase 结构带上派生词清单，供检索层做库内存在性校验"""
    monkeypatch.setattr(rewrite_mod, "chat_json", lambda *a, **kw: {
        "keywords": ["Retrieval-Augmented Generation", "retriever"]})

    out = rewrite_mod.rewrite_query("RAG 是什么？", mode="phrase")

    assert out["keywords"] == ["Retrieval-Augmented Generation", "retriever", "RAG"]
    assert out["derived_keywords"] == ["RAG"]
    assert out["raw_query"] == "RAG 是什么？"   # 原问句留给向量路（多语模型整句编码）


# ---------- 方向归属判断（问句 → 用户的研究方向） ----------

_DIRS = [{"id": 1, "name": "检索增强生成", "keywords": ["RAG"]},
         {"id": 2, "name": "多agent协作", "keywords": ["multi-agent"]}]


def test_match_direction_single_direction_skips_llm(monkeypatch):
    """只有一个方向时直接命中，不调 LLM"""
    def boom(*a, **kw):
        raise AssertionError("不应调用 LLM")

    monkeypatch.setattr(rewrite_mod, "chat_json", boom)

    assert rewrite_mod.match_direction("任意问句", [_DIRS[0]]) == 1
    assert rewrite_mod.direction_routing_enabled() is True


def test_match_direction_parses_name_to_id(monkeypatch):
    """LLM 输出方向名 → 映射回 subscription id，提示词带上候选名单"""
    seen: list[str] = []

    def fake_chat_json(agent_key, prompt, **kw):
        seen.append(prompt)
        return {"direction": "多agent协作"}

    monkeypatch.setattr(rewrite_mod, "chat_json", fake_chat_json)

    assert rewrite_mod.match_direction("多智能体之间怎么协作？", _DIRS) == 2
    assert "检索增强生成" in seen[0] and "多agent协作" in seen[0]


def test_match_direction_empty_or_unknown_returns_none(monkeypatch):
    """空串（多方向/无法判断）或自拟方向名 → 不过滤"""
    monkeypatch.setattr(rewrite_mod, "chat_json", lambda *a, **kw: {"direction": ""})
    assert rewrite_mod.match_direction("RAG 和多智能体有什么关系？", _DIRS) is None

    monkeypatch.setattr(rewrite_mod, "chat_json", lambda *a, **kw: {"direction": "自拟方向"})
    assert rewrite_mod.match_direction("另一个问句", _DIRS) is None


def test_match_direction_tolerates_parenthetical_name(monkeypatch):
    """模型常输出「方向名（RAG）」这类带括号补充的写法，按主体匹配"""
    monkeypatch.setattr(rewrite_mod, "chat_json",
                        lambda *a, **kw: {"direction": "检索增强生成（RAG）"})
    assert rewrite_mod.match_direction("GraphRAG 与标准 RAG 的区别？", _DIRS) == 1


def test_match_direction_llm_failure_returns_none(monkeypatch):
    """上游失败 → 返回 None，检索按全方向进行"""
    def boom(*a, **kw):
        raise RuntimeError("upstream down")

    monkeypatch.setattr(rewrite_mod, "chat_json", boom)

    assert rewrite_mod.match_direction("问句", _DIRS) is None
