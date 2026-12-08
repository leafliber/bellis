"""Deterministic anti-spoiler filters for search queries, web snippets, and live danmaku."""

from __future__ import annotations

import re

SPOILER_MASK_NOTICE = "[疑似剧透弹幕已折叠，切勿复读或确认，仅可温和提醒直播间保持无剧透氛围]"

_STORY_SCREEN_KINDS = frozenset({"dialogue", "cutscene", "choice"})

_SPOILER_DANMAKU_RE = re.compile(
    r"(?:剧透(?:警告|一下)?|微剧透)"
    r"|(?:其实|实际上)[他她它].{0,8}(?:是|就是|根本是|早就)"
    r"|(?:真实身份|真名|本体|幕后黑手|最终boss|大反派|内鬼|叛徒|卧底|真凶|凶手)\s*(?:是|就是)"
    r"|(?:后面|最后|结局|下一章|下个版本).{0,10}(?:会死|死了|领便当|便当了|被刀|刀了|牺牲|背叛|黑化|反转)"
    r"|(?:已经死了|早就死了|其实已死|活不过|马上要刀)"
    r"|(?:大结局|真结局|隐藏结局).{0,8}(?:是|就是)"
    r"|(?:spoiler\s*alert|actually\s+(?:he|she)\s+is\s+the\s+(?:traitor|villain)|dies\s+at\s+the\s+end)",
    re.I,
)

_QUERY_SPOILER_RE = re.compile(
    r"(?:剧情|结局|真结局|剧透|人设分析|真实身份|幕后黑手|凶手|内鬼|叛徒|谁死了|死了吗|刀了|反转|人物关系|身世)",
    re.I,
)

_MECHANIC_ALLOW_RE = re.compile(
    r"(?:模拟宇宙|差分宇宙|不可知域|黄金与机械|寰宇蝗灾|虚构叙事|忘却之庭|末日幻影"
    r"|方程|祝福|奇物|权杖|命途|配队|遗器|光锥|弱点|击破|追击|自走棋|货币战争"
    r"|机关|解谜|魔方|钟表把戏|枘凿六合|罗盘|推箱子|光线|齿轮|副本|花萼|凝滞虚影"
    r"|玩法|机制|规则|合成|商店|刷新|攻略|怎么过|怎么解|怎么玩)",
    re.I,
)

_SNIPPET_SPOILER_SENTENCE_RE = re.compile(
    r"(?:剧透|真实身份|幕后黑手|大结局|真结局|最终boss是|叛徒是|内鬼是|凶手是"
    r"|牺牲了自己|最终死亡|领了便当|其实是.{0,8}化身|背叛了主角|身份反转)",
    re.I,
)

_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？!?；;\n])")


def is_story_screen(screen_kind: str) -> bool:
    return screen_kind.strip().casefold() in _STORY_SCREEN_KINDS


def looks_like_spoiler_danmaku(text: str) -> bool:
    """Detect high-risk plot spoilers or backseating reveals in viewer danmaku."""
    compact = " ".join(text.split())
    if not compact:
        return False
    return _SPOILER_DANMAKU_RE.search(compact) is not None


def sanitize_mechanic_search_query(query: str, *, in_story: bool = False) -> str:
    """Enforce Wall 1 on outbound search queries: hard-block during story, strip plot terms."""
    if in_story:
        return ""
    clean = " ".join(query.split())[:100].strip()
    if not clean:
        return ""
    if _QUERY_SPOILER_RE.search(clean) is not None:
        stripped = _QUERY_SPOILER_RE.sub(" ", clean)
        stripped = " ".join(stripped.split()).strip()
        if not stripped or _MECHANIC_ALLOW_RE.search(stripped) is None:
            return ""
        return stripped
    return clean


def scrub_text_spoilers(text: str) -> str:
    """Remove plot-revealing sentences from untrusted search summaries while keeping mechanics."""
    if not text.strip():
        return ""
    kept: list[str] = []
    for part in _SENTENCE_SPLIT_RE.split(text):
        seg = part.strip()
        if seg and _SNIPPET_SPOILER_SENTENCE_RE.search(seg) is None:
            kept.append(seg)
    return " ".join(kept).strip()


def scrub_search_snippets(snippets: list[dict[str, str]]) -> list[dict[str, str]]:
    """Filter untrusted search hit dicts so plot spoilers never enter agent working memory."""
    cleaned: list[dict[str, str]] = []
    for item in snippets:
        title = item.get("title", "")
        summary = item.get("summary", "")
        if _SNIPPET_SPOILER_SENTENCE_RE.search(title) is not None:
            title = "(机制参考)"
        safe_summary = scrub_text_spoilers(summary)
        if not safe_summary:
            continue
        entry = {**item, "title": title, "summary": safe_summary}
        cleaned.append(entry)
    return cleaned
