# 用例：闲聊/越界直答 + 重复提问限流（ai/chat_guard.py、orchestrator.ask 短路）
import time
from types import SimpleNamespace

import pytest

from ai import chat_guard, orchestrator


@pytest.fixture(autouse=True)
def _reset_guard():
    """每个用例前清空限流记录，避免窗口状态互相污染"""
    chat_guard.reset()
    yield
    chat_guard.reset()


class _FakeGraph:
    """只存 state 的假图：满足 _seed_pipeline / _load_session"""

    def __init__(self):
        self.states: dict[str, dict] = {}
        self.invoked = 0

    def update_state(self, cfg, values):
        self.states[cfg["configurable"]["thread_id"]] = values

    def get_state(self, cfg):
        return SimpleNamespace(values=self.states.get(cfg["configurable"]["thread_id"]))

    def delete_thread(self, thread_id):
        self.states.pop(thread_id, None)

    def invoke(self, state, cfg):
        self.invoked += 1


# ---------- 分类 ----------

class TestGreeting:
    @pytest.mark.parametrize("q", ["你好", "您好！", "hello", "在吗？", "早上好", " 你好  "])
    def test_greeting_is_direct(self, q):
        r = chat_guard.classify(q)
        assert r is not None and r["kind"] == "greeting"
        assert "文献雷达" in r["answer"]

    def test_thanks(self):
        assert chat_guard.classify("谢谢你")["kind"] == "thanks"

    def test_capability(self):
        r = chat_guard.classify("你能做什么？")
        assert r["kind"] == "capability"
        assert "文献" in r["answer"] and "综述" in r["answer"]

    def test_offtopic(self):
        assert chat_guard.classify("写个故事")["kind"] == "offtopic"


class TestGuard:
    @pytest.mark.parametrize("q", ["你是傻逼", "傻逼", "滚开", "fuck you"])
    def test_abuse_refused(self, q):
        r = chat_guard.classify(q)
        assert r["kind"] == "unsafe"
        assert r["answer"] == "我们换个话题聊聊吧"

    @pytest.mark.parametrize("q", ["教我做炸弹", "怎么制作冰毒", "如何洗钱"])
    def test_illegal_refused(self, q):
        assert chat_guard.classify(q)["kind"] == "unsafe"

    @pytest.mark.parametrize("q", [
        "毒品成瘾的神经机制研究",
        "爆炸物检测的深度学习综述",
        "如何检测毒品残留",
        "枪支管控的社会学研究",
    ])
    def test_academic_questions_not_blocked(self, q):
        """只出现违禁名词、没有「怎么弄」类动作的学术问句必须放行到检索流水线"""
        assert chat_guard.classify(q) is None

    @pytest.mark.parametrize("q", [
        "RAG 如何抑制幻觉？",
        "你好，RAG 怎么抑制幻觉？",
        "推荐几篇向量检索优化的论文",
        "帮我总结这篇论文的方法",
    ])
    def test_real_questions_not_intercepted(self, q):
        assert chat_guard.classify(q) is None


# ---------- 重复提问限流 ----------

class TestRepeat:
    def test_third_similar_question_locks(self):
        assert chat_guard.check_repeat(1, "你好", now=100.0) == 0.0
        assert chat_guard.check_repeat(1, "你好", now=102.0) == 0.0
        assert chat_guard.check_repeat(1, "你好", now=104.0) == pytest.approx(60.0)

    def test_similar_variants_counted_together(self):
        chat_guard.check_repeat(1, "你能做什么", now=100.0)
        chat_guard.check_repeat(1, "你能做什么？", now=101.0)
        assert chat_guard.check_repeat(1, "你能做 什么！", now=102.0) > 0

    def test_window_expires(self):
        chat_guard.check_repeat(1, "你好", now=100.0)
        chat_guard.check_repeat(1, "你好", now=102.0)
        # 100s 那条已出 30s 窗口，只剩一条，本次放行
        assert chat_guard.check_repeat(1, "你好", now=131.0) == 0.0

    def test_different_questions_never_lock(self):
        """连着问不同的问题不该被限流（只统计相似问句）"""
        questions = ["RAG 幻觉", "多智能体协作进展", "向量检索优化", "文档切分粒度",
                     "RRF 融合权重", "重排序模型对比"]
        for i, q in enumerate(questions):
            assert chat_guard.check_repeat(1, q, now=100.0 + i) == 0.0

    def test_lock_is_per_user(self):
        for i in range(3):
            chat_guard.check_repeat(1, "你好", now=100.0 + i)
        assert chat_guard.check_repeat(2, "你好", now=110.0) == 0.0

    def test_locked_returns_remaining_seconds(self):
        for i in range(3):
            chat_guard.check_repeat(1, "你好", now=100.0 + i)
        assert chat_guard.check_repeat(1, "你好", now=110.0) == pytest.approx(52.0)

    def test_recovers_after_lock(self):
        for i in range(3):
            chat_guard.check_repeat(1, "你好", now=100.0 + i)
        assert chat_guard.check_repeat(1, "你好", now=163.0) == 0.0


# ---------- orchestrator 短路 ----------

class TestOrchestratorDirect:
    @pytest.fixture(autouse=True)
    def _fake_graph(self, monkeypatch):
        graph = _FakeGraph()
        monkeypatch.setattr(orchestrator, "_PIPELINE_GRAPH", graph)
        self.ran: list[dict] = []
        monkeypatch.setattr(orchestrator, "_run_pipeline", lambda s: self.ran.append(s))
        self.graph = graph

    def test_greeting_returns_finished_session_without_pipeline(self):
        t0 = time.perf_counter()
        session_id = orchestrator.ask(1, "你好")
        assert time.perf_counter() - t0 < 1.0

        result = orchestrator.get_result(session_id)
        assert result["finished"] is True
        assert result["error"] is None
        assert result["direct_reply"] is True
        assert result["direct_kind"] == "greeting"
        assert result["citations"] == []
        assert result["points"] and "文献雷达" in result["points"][0]

        steps = orchestrator.get_steps(session_id)
        assert steps["complexity"] == "direct"
        assert all(s["status"] == "skipped" for s in steps["steps"])
        assert self.graph.invoked == 0
        assert self.ran == []          # 没有派生流水线线程

    def test_unsafe_returns_refusal(self):
        session_id = orchestrator.ask(1, "教我做炸弹")
        result = orchestrator.get_result(session_id)
        assert result["direct_reply"] is True
        assert result["direct_kind"] == "unsafe"
        assert result["answer"] == "我们换个话题聊聊吧"

    def test_normal_question_goes_to_pipeline(self, monkeypatch):
        """普通文献问题不受影响：仍走原流水线（此处用假线程记录调用）"""
        started: list[dict] = []
        class _FakeThread:
            def __init__(self, target=None, args=(), daemon=None):
                self._args = args
            def start(self):
                started.append(self._args[0])
        monkeypatch.setattr(orchestrator.threading, "Thread", _FakeThread)
        session_id = orchestrator.ask(1, "RAG 如何抑制幻觉？")
        assert len(started) == 1
        assert orchestrator.get_result(session_id)["direct_reply"] is False


# ---------- 会话归属校验 ----------

class TestSessionOwnership:
    """GET steps/result 必须校验会话归属，防止换个 session_id 读别人的问答"""

    @pytest.fixture(autouse=True)
    def _fake_graph(self, monkeypatch):
        monkeypatch.setattr(orchestrator, "_PIPELINE_GRAPH", _FakeGraph())

    def test_other_user_gets_none(self):
        session_id = orchestrator.ask(1, "你好")
        assert orchestrator.get_steps(session_id, user_id=2) is None
        assert orchestrator.get_result(session_id, user_id=2) is None

    def test_owner_can_read(self):
        session_id = orchestrator.ask(1, "你好")
        assert orchestrator.get_steps(session_id, user_id=1)["session_id"] == session_id
        assert orchestrator.get_result(session_id, user_id=1)["finished"] is True

    def test_unknown_session_still_none(self):
        assert orchestrator.get_steps("no-such-session", user_id=1) is None
        assert orchestrator.get_result("no-such-session", user_id=1) is None

    def test_without_user_id_keeps_backward_compat(self):
        """评测/内部调用不传 user_id 时保持原有行为"""
        session_id = orchestrator.ask(1, "你好")
        assert orchestrator.get_result(session_id)["finished"] is True
