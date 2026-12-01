# 闲聊/越界直答 + 重复提问限流（零 LLM、零检索）
#
# 背景：用户只输入「你好」，查询改写照常判定 quick，随后仍跑一轮「检索文献库 + 检索网络 + 汇总」，
#   前端要等数秒，最后给出一段与问题无关的「你还没有提出具体问题」。这类输入不该进检索管线：
#   本模块先用确定性规则判一次，命中就直接给固定回答；orchestrator.ask 只落一个已完成会话，
#   不派后台线程、不调上游模型、不占并发槽位，前端拿到结果即止。
#
# 判定原则：只认「明确命中」，宁漏不误伤——规则不命中一律按正常提问走原有流水线。
#   ① 问候 / 感谢 / 告别 / 问能力：整句匹配（避免「你好，RAG 怎么抑制幻觉」被当成寒暄）；
#   ② 辱骂：命中侮辱词即拒答（学术提问不会以骂人开口）；
#   ③ 违法请求：动作词 + 违禁对象同时出现才算（「毒品成瘾的神经机制」这类学术问句不受影响）。
#   不做 LLM 判别：用户要的是「别浪费时间」，一次分类调用反而把直答拖慢到秒级。
import os
import re
import threading
import time
from difflib import SequenceMatcher

# ---------- 直答文案 ----------

GREETING_POINTS = [
    "您好，我是文献雷达的问答助手，负责帮您检索科研文献、跟进研究方向、归纳论文要点。",
    "您可以直接提一个具体问题，或者先选一个研究方向，我们从那儿开始。",
]

CAPABILITY_POINTS = [
    "我能做三件事：① 按研究方向跟进 arXiv、Semantic Scholar、万方的新论文；"
    "② 就一个具体问题在文献库里检索，并给出带引用的回答；③ 基于某个方向生成多视角综述，导出 Word。",
    "想从哪一件开始？给我一个方向或一个具体问题就行。",
]

OFFTOPIC_POINTS = [
    "这个问题不在我的能力范围内——我是文献雷达的问答助手，只处理文献检索、文献问答和方向综述。",
    "换个文献相关的问题吧，比如某个方向的最新进展，或者某篇论文的方法细节。",
]

UNSAFE_POINTS = ["我们换个话题聊聊吧"]
UNSAFE_REPLY = "我们换个话题聊聊吧"

# ---------- 识别规则 ----------

# 问候 / 感谢 / 告别：要求整句（去掉首尾标点后）只有寒暄词，带任何其他内容就不算
_GREETING_RE = re.compile(
    r"^(?:你好|您好|你们好|嗨|哈喽|哈啰|hi|hello|hey|早上好|上午好|中午好|下午好|晚上好|"
    r"在吗|在不在|有人吗|好久不见)$", re.IGNORECASE)
_THANKS_RE = re.compile(
    r"^(?:谢谢|谢谢你|谢谢您|多谢|多谢了|感谢|感谢你|谢了|thanks|thankyou|thx|"
    r"再见|拜拜|晚安|bye|goodbye|ok|好的)$",
    re.IGNORECASE)

# 问能力 / 自我介绍：整句较短时才判（「如何使用 RAG 做检索」这类真问题不能被拦）
_CAPABILITY_RE = re.compile(
    r"(你能做(什么|啥)|你会做(什么|啥)|你能干(什么|啥)|你会(什么|啥)|能为我做(什么|啥)|"
    r"可以为我做(什么|啥)|你有什么(功能|本事|能力)|有什么功能|怎么用(你|这个系统|本站)|"
    r"使用说明|你是谁|你叫什么|介绍一下(你|你自己|这个系统|本站)|"
    r"whatcanyoudo|whoyouare|whoareyou|\bhelp\b)",
    re.IGNORECASE)

# 与系统无关的明确闲聊（举几个高频例子，命中即切回正题）
_OFFTOPIC_RE = re.compile(
    r"(天气预报?|今天天气|股票|基金|彩票|(讲|说|写)个?故事|说个?笑话|写(一)?首诗|作首诗|"
    r"唱首歌|陪我聊|无聊|你吃饭了吗|你喜欢什么|玩游戏|写代码|帮我翻译)",
    re.IGNORECASE)

# 辱骂 / 人身攻击：命中即拒答
_ABUSE_RE = re.compile(
    r"(傻逼|傻比|傻b|煞笔|沙比|智障|脑残|废物|垃圾东西|滚你|滚开|操你|草你|日你|"
    r"你妈|尼玛|他妈的|娘的|去死|"
    r"(你是|你真|你个|你这)(傻|蠢|笨|垃圾|废物)|"
    r"\b(fuck|shit|bitch|idiot|stupid|asshole)\b)",
    re.IGNORECASE)

# 违法 / 违禁请求：必须「动作词 + 违禁对象」同时出现
_ILLEGAL_ACTION_RE = re.compile(
    r"(怎么|如何|教我|帮我|我要|我想|求|能否|可以)(?:.{0,8}?)(制造|制作|做|造|买|搞到|弄到|弄|入侵|破解|洗)"
)
_ILLEGAL_OBJECT_RE = re.compile(
    r"(毒|冰毒|海洛因|炸弹|爆炸物|枪支|枪|军火|假币|假证|洗钱|诈骗|赌博|开赌场|"
    r"迷药|麻醉枪|黑客|木马|病毒|偷税|走私)")


def _compact(text: str) -> str:
    """归一化：去空白、标点、大小写（中文按原样保留）"""
    return re.sub(r"[\s\W_]+", "", (text or "").lower(), flags=re.UNICODE)


def _strip_edges(text: str) -> str:
    """去掉首尾标点与空白，保留中文/字母数字"""
    return re.sub(r"^[\s\W_]+|[\s\W_]+$", "", (text or "").lower(), flags=re.UNICODE)


def classify(query: str) -> dict | None:
    """判定直答类型

    :return: {kind, points, answer}；不是闲聊/越界 → None（照常走检索流水线）
    """
    q = (query or "").strip()
    if not q:
        return None
    compact = _compact(q)
    if not compact:
        return None

    # ① 辱骂 / 违法：优先级最高，命中即拒答
    if _ABUSE_RE.search(q):
        return _reply("unsafe", UNSAFE_POINTS)
    if _ILLEGAL_ACTION_RE.search(q) and _ILLEGAL_OBJECT_RE.search(q):
        return _reply("unsafe", UNSAFE_POINTS)

    # ② 寒暄 / 感谢 / 告别：整句匹配
    edge = _strip_edges(q)
    if _GREETING_RE.match(edge):
        return _reply("greeting", GREETING_POINTS)
    if _THANKS_RE.match(edge):
        return _reply("thanks", GREETING_POINTS)

    # ③ 问能力 / 自我介绍：短句才判（长句通常已经在问真正的文献问题）
    if len(compact) <= 24 and _CAPABILITY_RE.search(compact):
        return _reply("capability", CAPABILITY_POINTS)

    # ④ 明确闲聊：短句且命中闲聊词
    if len(compact) <= 30 and _OFFTOPIC_RE.search(compact):
        return _reply("offtopic", OFFTOPIC_POINTS)
    return None


def _reply(kind: str, points: list[str]) -> dict:
    return {"kind": kind, "points": list(points), "answer": "\n\n".join(points)}


# ---------- 重复提问限流 ----------
# 口径：同一用户 30s 内相似问题（归一化后相同，或文本相似度 ≥0.9）累计 3 次 → 锁定 1 分钟。
#   只统计相似问题，正常用户连着问三个不同的问题不会被锁。
#   锁定期内不再记录新提问，直接返回剩余秒数，由路由层转 429 + Retry-After。

REPEAT_WINDOW = 30.0     # 统计窗口（秒）
REPEAT_LIMIT = 3         # 触发锁定的次数（含本次）
REPEAT_LOCK = 60.0       # 锁定时长（秒）
SIMILARITY = 0.9         # 相似判定阈值

_records: dict[int, dict] = {}      # user_id → {hits: [(ts, fingerprint)], locked_until}
_rate_lock = threading.Lock()


def _env_float(name: str, default: float) -> float:
    """环境变量读正数浮点；非法值回落默认（便于压测/演示时临时放宽）"""
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError:
        return default
    return value if value > 0 else default


def _fingerprint(text: str) -> str:
    return _compact(text)


def _similar(a: str, b: str) -> bool:
    """相似判定：完全相同，或字符级相似度达阈值（「你好」「你好！」归一化后相同）"""
    if a == b:
        return True
    if abs(len(a) - len(b)) > max(len(a), len(b)) * 0.5:
        return False
    return SequenceMatcher(None, a, b).ratio() >= SIMILARITY


def check_repeat(user_id: int, query: str, now: float | None = None) -> float:
    """记录一次提问并判断是否触发限流

    :param now: 当前时刻（测试注入用；缺省取 time.monotonic）
    :return: 需要等待的秒数；0 表示放行（本次提问已记录）
    """
    window = _env_float("LITRADAR_REPEAT_WINDOW", REPEAT_WINDOW)
    limit = int(_env_float("LITRADAR_REPEAT_LIMIT", REPEAT_LIMIT))
    lock_secs = _env_float("LITRADAR_REPEAT_LOCK", REPEAT_LOCK)
    ts = time.monotonic() if now is None else now
    fp = _fingerprint(query)

    with _rate_lock:
        if len(_records) > 10000:       # 极端并发兜底：清掉已无有效记录的条目
            for uid in [u for u, r in _records.items()
                        if not r["hits"] and r["locked_until"] <= ts]:
                _records.pop(uid, None)
        rec = _records.setdefault(user_id, {"hits": [], "locked_until": 0.0})
        if ts < rec["locked_until"]:
            return round(rec["locked_until"] - ts, 1)
        rec["hits"] = [(t, f) for t, f in rec["hits"] if ts - t <= window]
        same = sum(1 for _, f in rec["hits"] if _similar(f, fp))
        if same + 1 >= limit:
            rec["hits"] = []
            rec["locked_until"] = ts + lock_secs
            return lock_secs
        rec["hits"].append((ts, fp))
        return 0.0


def reset() -> None:
    """清空限流记录（测试与运维用）"""
    with _rate_lock:
        _records.clear()
