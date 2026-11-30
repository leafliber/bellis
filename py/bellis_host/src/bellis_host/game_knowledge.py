"""Objective-scoped working state and per-game, reusable UI knowledge."""

import re
import sqlite3
import sys
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from itertools import islice
from typing import Literal

from bellis_common.agent_events import FastEvent, GoalCompleted, GoalSet, GoalStuck

from .memory import (
    check_public_memory_text,
    clean_memory_text,
    is_transient_gameplay_log,
    recall_terms,
)
from .store import HostStore

type KnowledgeKind = Literal["tip", "avoid"]
_GAME_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_RISKY_ACTION = re.compile(
    r"商城|抽卡|跃迁|充值|氪金|购买|支付|消费|删除|注销|卸载|解绑|改密码|修改设置|系统设置"
    r"|alt\+f4|关机|重启电脑|top-?up|gacha|warp|purchase|delete|settings|uninstall"
)


@dataclass(frozen=True)
class GameKnowledgeConfig:
    max_entries_per_game: int = 100
    max_chars: int = 120
    recall_limit: int = 6

    def __post_init__(self) -> None:
        for value in (self.max_entries_per_game, self.max_chars, self.recall_limit):
            if type(value) is not int or not 0 < value <= sys.maxsize:
                raise ValueError("expected positive integer game knowledge limits")


@dataclass(frozen=True)
class GameKnowledge:
    id: int
    game_id: str
    content: str
    kind: KnowledgeKind
    source: str
    created_at_ms: int
    last_used_at_ms: int


def check_game_knowledge_text(text: str) -> tuple[str, ...]:
    categories = list(check_public_memory_text(text))
    compact = "".join(clean_memory_text(text, sys.maxsize).casefold().split())
    if _RISKY_ACTION.search(compact):
        categories.append("risky_action")
    if is_transient_gameplay_log(text):
        categories.append("transient_state")
    return tuple(categories)


_DEFAULT_CONFIG = GameKnowledgeConfig()


class GameKnowledgeService:
    def __init__(self, store: HostStore, config: GameKnowledgeConfig = _DEFAULT_CONFIG) -> None:
        self.store, self.config = store, config

    def _screen_text(self, content: str) -> tuple[str, tuple[str, ...]]:
        clean = clean_memory_text(content, self.config.max_chars)
        blocked = check_game_knowledge_text(content)
        if clean != content:
            blocked = tuple(dict.fromkeys((*blocked, *check_game_knowledge_text(clean))))
        return clean, blocked

    def _screen_row(self, row: sqlite3.Row) -> GameKnowledge | None:
        content, blocked = self._screen_text(row["content"])
        game_id, kind = row["game_id"], row["kind"]
        source = clean_memory_text(row["source"], sys.maxsize)
        if (
            blocked
            or not content
            or not _GAME_ID.fullmatch(game_id)
            or kind not in ("tip", "avoid")
            or check_public_memory_text(game_id)
            or check_public_memory_text(source)
        ):
            return None
        return GameKnowledge(
            row["id"], game_id, content, kind, source, row["created_at_ms"], row["last_used_at_ms"]
        )

    def learn(
        self, game_id: str, content: str, *, kind: KnowledgeKind = "tip", source: str = "director"
    ) -> GameKnowledge | None:
        if not _GAME_ID.fullmatch(game_id):
            raise ValueError("invalid game_id")
        if kind not in ("tip", "avoid"):
            raise ValueError("invalid kind")
        clean, blocked = self._screen_text(content)
        source = clean_memory_text(source, sys.maxsize)
        blocked += check_public_memory_text(source) + check_public_memory_text(game_id)
        if blocked or not clean:
            self.store.append_event(
                "game_knowledge.blocked", {"categories": list(dict.fromkeys(blocked or ("empty",)))}
            )
            return None
        row = self.store.upsert_game_knowledge(
            game_id=game_id,
            content=clean,
            kind=kind,
            source=source,
            max_entries=self.config.max_entries_per_game,
        )
        return self._screen_row(row)

    def list_recent(
        self, *, game_id: str | None = None, limit: int = 100
    ) -> tuple[GameKnowledge, ...]:
        rows = self.store.list_game_knowledge(game_id, limit=sys.maxsize)
        screened = (item for row in rows if (item := self._screen_row(row)))
        return tuple(islice(screened, max(0, limit)))

    def recall(
        self, game_id: str, *, query_texts: Sequence[str] = (), limit: int | None = None
    ) -> tuple[GameKnowledge, ...]:
        terms = recall_terms(query_texts)

        def relevance(item: GameKnowledge) -> int:
            body = item.content.casefold()
            return sum(term in body for term in terms)

        recent = self.list_recent(game_id=game_id, limit=self.config.max_entries_per_game)
        ranked = sorted(recent, key=relevance, reverse=True)
        recalled = tuple(ranked[: self.config.recall_limit if limit is None else max(0, limit)])
        self.store.touch_game_knowledge(tuple(item.id for item in recalled))
        return recalled

    def delete(self, entry_id: int) -> bool:
        if type(entry_id) is not int or entry_id < 1:
            raise ValueError("expected positive integer knowledge id")
        return entry_id <= sys.maxsize and self.store.delete_game_knowledge(entry_id)


def merge_goal_knowledge(
    goal: GoalSet, operator_hints: Iterable[str], entries: Sequence[GameKnowledge]
) -> GoalSet:
    def constraints(*groups: Iterable[str]) -> tuple[str, ...]:
        # Keep the first spelling, including the operator's original punctuation.
        by_key: dict[str, str] = {}
        for group in groups:
            for text in group:
                key = clean_memory_text(text, sys.maxsize).casefold().replace(" ", "")
                by_key.setdefault(key, text)
                if len(by_key) == 8:
                    return tuple(by_key.values())
        return tuple(by_key.values())

    # A service may have a larger text budget than the GoalSet wire contract.
    tips = (k.content for k in entries if k.kind == "tip" and len(k.content) <= 160)
    avoid = (k.content for k in entries if k.kind == "avoid" and len(k.content) <= 160)
    return replace(
        goal,
        hints=constraints(operator_hints, goal.hints, tips),
        avoid=constraints(goal.avoid, avoid),
    )


class WorkingBlackboard:
    def __init__(self) -> None:
        self.latest_progress = ""
        self.last_stuck = ""
        self.failed_approaches: deque[str] = deque(maxlen=4)
        self._goal_desc = ""

    def clear(self) -> None:
        self.latest_progress = self.last_stuck = self._goal_desc = ""
        self.failed_approaches.clear()

    def on_goal_dispatched(self, desc: str) -> None:
        self._goal_desc = clean_memory_text(desc, 120)

    def on_event(self, event: FastEvent, active_desc: str | None) -> None:
        if isinstance(event, GoalCompleted):
            self.latest_progress = event.evidence
            self.last_stuck = ""
        elif isinstance(event, GoalStuck):
            self.last_stuck = f"{event.reason}: {event.detail}"
            desc = active_desc or self._goal_desc
            failure = clean_memory_text(self.last_stuck, 120)
            approach = f"{desc[:120]} — {failure}" if desc else failure
            if approach in self.failed_approaches:
                self.failed_approaches.remove(approach)
            self.failed_approaches.append(approach)

    def snapshot(self) -> dict[str, object] | None:
        if not (self.latest_progress or self.last_stuck or self.failed_approaches):
            return None
        return {
            "latest_progress": self.latest_progress,
            "last_stuck": self.last_stuck,
            "failed_approaches": list(self.failed_approaches),
        }
