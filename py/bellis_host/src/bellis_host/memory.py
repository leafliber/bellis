"""Public stream memories. Screen all text on both sides of the SQLite boundary."""

import re
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import asdict, dataclass

from bellis_common.spoilers import SPOILER_MASK_NOTICE, looks_like_spoiler_danmaku

from .audience import looks_like_injection, sanitize_text
from .console_http import Data, HttpError
from .store import HostStore


@dataclass(frozen=True)
class MemoryConfig:
    max_entries: int = 200
    max_chars: int = 80
    recall_limit: int = 5

    def __post_init__(self) -> None:
        for value in (self.max_entries, self.max_chars, self.recall_limit):
            if type(value) is not int or not 0 < value <= sys.maxsize:
                raise ValueError("expected positive integer memory limits")


@dataclass(frozen=True)
class PublicMemory:
    id: int
    content: str
    viewer_id: str
    viewer_name: str
    topic: str
    source: str
    created_at_ms: int
    last_used_at_ms: int


def clean_memory_text(text: str, max_chars: int) -> str:
    return sanitize_text(text, max_chars)


_TRANSIENT = re.compile(
    r"按钮.{0,8}(?:无响应|没反应|点不动)|(?:正在|还在)(?:加载|转圈)"
    r"|操作(?:权限)?(?:开放|恢复|未开放)"
    r"|(?:准备|打算|待会儿).{0,10}(?:点击|退出|重设|下发|改走|改从|去打|推进|查看|去星轨航图)"
    r"|改(?:走|从).{0,12}(?:副本|航图|任务)|(?:目前|进度)\d+/\d+"
    r"|已取消当前目标|暂回主界面|战斗已开始|传送加载完成|战斗结算完成"
)


def is_transient_gameplay_log(text: str) -> bool:
    compact = "".join(clean_memory_text(text, sys.maxsize).split())
    return _TRANSIENT.search(compact) is not None


def recall_terms(texts: Sequence[str]) -> set[str]:
    # Word tokens for Latin text, adjacent pairs for unsegmented Chinese narrative.
    queries = [clean_memory_text(text, sys.maxsize).casefold() for text in texts]
    terms = {word for query in queries for word in re.findall(r"\w+", query)}
    terms.update(pair for query in queries for pair in re.findall(r"(?=([一-鿿]{2}))", query))
    return terms


_PATTERNS = {
    "location": re.compile(
        r"老家|家乡|坐标|现居|住址|地址|家住|住在|住的地方|定位在|我的学校|我的城市|就读于|我家在"
        r"|我(?:的?家)?[在是].{0,32}(?:省|市|区|县|镇|乡|村|街|路|小区|大学|学院|中学|小学|高中|初中)"
        r"|my(?:address|homeaddress|hometown|schoolis|cityis)|ilivein"
    ),
    "health": re.compile(
        r"生病|患病|得病|病史|疾病|患有|确诊|诊断|医院|住院|手术|看病|就诊|治疗|服药|用药|吃药"
        r"|怀孕|孕期|流产|妊娠|心理健康|精神健康|抑郁|焦虑症|心理疾病|精神病|双相|自闭症|糖尿病|高血压|癌症"
        r"|hospital|diagnos|medication|pregnan|depression"
    ),
    "family": re.compile(
        r"[我俺咱]们?的?(?:爸|妈|父亲|母亲|父母|爷爷|奶奶|外公|外婆|老公|老婆|丈夫|妻子"
        r"|媳妇|儿子|女儿|孩子|哥|姐|弟|妹|家人|家里人|对象|[男女]朋友)"
    ),
    "contact": re.compile(
        r"(?<!\d)1[3-9]\d{9}(?!\d)|[\w.+%-]@[\w.-]+\.[a-z]{2,}"
        r"|(?:微信|微讯|威信|wechat|qq|扣扣|企鹅号|[vw]x)(?:号|id)?[=:是为]*[a-z0-9_-]+"
        r"|微信号|qq号"
    ),
    "identity": re.compile(
        r"(?<!\d)\d{17}[\dx](?!\d)|身份证|银行卡|卡号|真名|真实姓名|本名|学号|工号"
        r"|我(?:今年?)?\d{1,2}岁"
    ),
    "secret": re.compile(
        r"bearer[a-z0-9._~+/=-]|sk-|aiza|ghp_|akia|xox[baprs]-"
        r"|(?:api[_-]?key|password|secret|token)[\"']?[:=]|[\w-]\.bellis"
    ),
}


def check_public_memory_text(text: str) -> tuple[str, ...]:
    visible = clean_memory_text(text, sys.maxsize)
    compact = "".join(visible.lower().split())
    cats = [name for name, pattern in _PATTERNS.items() if pattern.search(compact)]
    if looks_like_injection(visible) or looks_like_injection(compact):
        cats.append("injection")
    if SPOILER_MASK_NOTICE in visible or looks_like_spoiler_danmaku(visible):
        cats.append("spoiler")
    return tuple(cats)


_TEXT_FIELDS = ("content", "viewer_id", "viewer_name", "topic", "source")


def _screen_fields(fields: dict[str, str], max_chars: int) -> tuple[dict[str, str], list[str]]:
    public: dict[str, str] = {}
    categories: list[str] = []
    for name, raw in fields.items():
        clean = clean_memory_text(raw, max_chars if name == "content" else sys.maxsize)
        # Screen the whole value, including any suffix beyond the display limit.
        blocked = check_public_memory_text(raw)
        if not blocked and raw != clean:
            blocked = check_public_memory_text(clean)
        categories.extend(blocked)
        public[name] = "" if blocked else clean
    return public, list(dict.fromkeys(categories))


class PublicMemoryService:
    def __init__(self, store: HostStore, config: MemoryConfig = MemoryConfig()):
        self.store, self.config = store, config

    def _screen(self, row: sqlite3.Row) -> PublicMemory | None:
        public, blocked = _screen_fields({k: row[k] for k in _TEXT_FIELDS}, self.config.max_chars)
        if blocked or not public["content"]:
            return None
        return PublicMemory(
            id=row["id"],
            created_at_ms=row["created_at_ms"],
            last_used_at_ms=row["last_used_at_ms"],
            **public,
        )

    def remember(
        self,
        content: str,
        *,
        viewer_id: str = "",
        viewer_name: str = "",
        topic: str = "",
        source: str = "director",
    ) -> PublicMemory | None:
        fields = dict(
            content=content,
            viewer_id=viewer_id,
            viewer_name=viewer_name,
            topic=topic,
            source=source,
        )
        public, blocked = _screen_fields(fields, self.config.max_chars)
        if public["source"] == "director" and (
            is_transient_gameplay_log(content) or is_transient_gameplay_log(public["content"])
        ):
            blocked.append("transient_state")
        if blocked:
            self.store.append_event(
                "memory.blocked", {"categories": blocked, "source": public["source"]}
            )
            return None
        if not public["content"]:
            return None
        row = self.store.upsert_public_memory(**public, max_entries=self.config.max_entries)
        return self._screen(row)

    def list_recent(self, limit: int = 50) -> tuple[PublicMemory, ...]:
        rows = self.store.list_public_memories(self.config.max_entries)
        return tuple(item for row in rows if (item := self._screen(row)))[: max(0, limit)]

    def recall(
        self,
        *,
        viewer_names: Sequence[str] = (),
        query_texts: Sequence[str] = (),
        limit: int | None = None,
    ) -> tuple[PublicMemory, ...]:
        names = {clean_memory_text(name, sys.maxsize).casefold() for name in viewer_names}
        terms = recall_terms(query_texts)

        def relevance(item: PublicMemory) -> tuple[bool, int]:
            body = (item.content + " " + item.topic).casefold()
            return bool(item.viewer_name and item.viewer_name.casefold() in names), sum(
                term in body for term in terms
            )

        recent = self.list_recent(self.config.max_entries)
        # Keep legacy director logs available for operator cleanup, out of future prompts.
        eligible = (
            item
            for item in recent
            if item.source != "director" or not is_transient_gameplay_log(item.content)
        )
        ranked = sorted(eligible, key=relevance, reverse=True)  # Stable recency tie-break.
        recalled = tuple(ranked[: self.config.recall_limit if limit is None else max(0, limit)])
        self.store.touch_public_memories(tuple(item.id for item in recalled))
        return recalled

    def delete(self, memory_id: int) -> bool:
        if type(memory_id) is not int or memory_id < 1:
            raise ValueError("expected positive integer memory id")
        return memory_id <= sys.maxsize and self.store.delete_public_memory(memory_id)


def handle_memory_api(
    memory: PublicMemoryService | None, method: str, path: str, data: Data
) -> Data:
    if memory is None:
        raise HttpError(503, "memory_unavailable")
    if path == "/api/memories" and method == "GET":
        return {
            "memories": [
                asdict(item) for item in memory.list_recent(memory.store.count_public_memories())
            ]
        }
    if path == "/api/memories/delete" and method == "POST":
        memory_id = data.get("id")
        if data.keys() != {"id"} or type(memory_id) is not int or memory_id < 1:
            raise HttpError(400)
        if not memory.delete(memory_id):
            raise HttpError(404)
        return {"ok": True, "deleted": True}
    raise HttpError(405)
