"""Scoped 4-state reusable game knowledge and director context merging."""

import re
import sqlite3
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from itertools import islice
from typing import Literal, cast

from bellis_common.agent_events import GoalSet

from .game_objective import (
    AUTONOMOUS_OBJECTIVE_DESC as AUTONOMOUS_OBJECTIVE_DESC,
)
from .game_objective import (
    SessionObjective as SessionObjective,
)
from .game_objective import (
    apply_objective_event as apply_objective_event,
)
from .game_objective import (
    build_objective_goal as build_objective_goal,
)
from .game_objective import (
    parse_game_directive as parse_game_directive,
)
from .memory import (
    check_public_memory_text,
    clean_memory_text,
    is_transient_gameplay_log,
    recall_terms,
)
from .store import HostStore

type KnowledgeKind = Literal["tip", "avoid"]
type KnowledgeStatus = Literal["verified", "promoted", "quarantined"]
_VALID_STATUSES = frozenset({"verified", "promoted", "quarantined"})


_GAME_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_RISKY_ACTION = re.compile(
    r"商城|抽卡|跃迁|充值|氪金|支付|星琼|古老梦华|现金|删除|注销|卸载|解绑|改密码|修改设置"
    r"|系统设置|alt\+f4|关机|重启电脑|top-?up|gacha|warp|real.?money|delete|settings|uninstall"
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
    mode_id: str = ""
    screen_anchor: str = ""
    status: KnowledgeStatus = "promoted"
    pass_count: int = 1
    fail_count: int = 0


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
        keys = row.keys()
        mode_id = clean_memory_text(str(row["mode_id"]), 48) if "mode_id" in keys else ""
        anchor = clean_memory_text(str(row["screen_anchor"]), 64) if "screen_anchor" in keys else ""
        raw_status = str(row["status"]) if "status" in keys else "promoted"
        passes = int(row["pass_count"]) if "pass_count" in keys else 1
        fails = int(row["fail_count"]) if "fail_count" in keys else 0
        if (
            blocked
            or not content
            or not _GAME_ID.fullmatch(game_id)
            or kind not in ("tip", "avoid")
            or raw_status not in _VALID_STATUSES
            or check_public_memory_text(game_id)
            or check_public_memory_text(source)
            or check_public_memory_text(mode_id)
            or check_public_memory_text(anchor)
        ):
            return None
        return GameKnowledge(
            row["id"],
            game_id,
            content,
            kind,
            source,
            row["created_at_ms"],
            row["last_used_at_ms"],
            mode_id=mode_id,
            screen_anchor=anchor,
            status=cast(KnowledgeStatus, raw_status),
            pass_count=max(0, passes),
            fail_count=max(0, fails),
        )

    def learn(
        self,
        game_id: str,
        content: str,
        *,
        kind: KnowledgeKind = "tip",
        source: str = "operator",
        mode_id: str = "",
        screen_anchor: str = "",
    ) -> GameKnowledge | None:
        if not _GAME_ID.fullmatch(game_id):
            raise ValueError("invalid game_id")
        if kind not in ("tip", "avoid"):
            raise ValueError("invalid kind")
        clean, blocked = self._screen_text(content)
        source = clean_memory_text(source, sys.maxsize)
        clean_mode = clean_memory_text(mode_id, 48)
        clean_anchor = clean_memory_text(screen_anchor, 64)
        blocked += (
            check_public_memory_text(source)
            + check_public_memory_text(game_id)
            + check_public_memory_text(clean_mode)
            + check_public_memory_text(clean_anchor)
        )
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
            mode_id=clean_mode,
            screen_anchor=clean_anchor,
            status="promoted",
            pass_count=1,
            fail_count=0,
        )
        return self._screen_row(row)

    def record_lesson_outcome(
        self,
        game_id: str,
        *,
        mode_id: str,
        screen_anchor: str,
        content: str,
        kind: str = "tip",
        verified: bool,
        source: str = "auto_verifier",
    ) -> GameKnowledge | None:
        """Apply Candidate -> Verified -> Promoted -> Quarantined state transitions."""
        if not _GAME_ID.fullmatch(game_id) or kind not in ("tip", "avoid"):
            return None
        clean_mode = clean_memory_text(mode_id, 48)
        clean_anchor = clean_memory_text(screen_anchor, 64)
        if not clean_mode or not clean_anchor:
            self.store.append_event(
                "game_knowledge.blocked", {"categories": ["unscoped_auto_lesson"]}
            )
            return None
        clean, blocked = self._screen_text(content)
        clean_src = clean_memory_text(source, 48) or "auto_verifier"
        blocked += (
            check_public_memory_text(clean_src)
            + check_public_memory_text(clean_mode)
            + check_public_memory_text(clean_anchor)
        )
        if blocked or not clean:
            self.store.append_event(
                "game_knowledge.blocked", {"categories": list(dict.fromkeys(blocked or ("empty",)))}
            )
            return None
        row = self.store.record_scoped_lesson_outcome(
            game_id=game_id,
            mode_id=clean_mode,
            screen_anchor=clean_anchor,
            content=clean,
            kind=kind,
            verified=verified,
            source=clean_src,
            max_entries=self.config.max_entries_per_game,
        )
        return self._screen_row(row) if row is not None else None

    def list_recent(
        self, *, game_id: str | None = None, limit: int = 100
    ) -> tuple[GameKnowledge, ...]:
        rows = self.store.list_game_knowledge(game_id, limit=sys.maxsize)
        screened = (item for row in rows if (item := self._screen_row(row)))
        return tuple(islice(screened, max(0, limit)))

    def recall(
        self,
        game_id: str,
        *,
        query_texts: Sequence[str] = (),
        mode_id: str = "",
        screen_anchor: str = "",
        include_verified: bool = False,
        limit: int | None = None,
    ) -> tuple[GameKnowledge, ...]:
        terms = recall_terms((*query_texts, mode_id, screen_anchor))
        clean_mode = mode_id.strip().casefold()
        clean_anchor = screen_anchor.strip().casefold()

        def eligible(item: GameKnowledge) -> bool:
            if item.status == "quarantined":
                return False
            item_mode = item.mode_id.casefold()
            if item_mode and clean_mode and item_mode != clean_mode:
                return False
            if item_mode and not clean_mode:
                return False
            if item.status == "verified":
                return include_verified or bool(clean_mode and item_mode == clean_mode)
            return True

        def relevance(item: GameKnowledge) -> tuple[int, int, int]:
            item_mode = item.mode_id.casefold()
            item_anchor = item.screen_anchor.casefold()
            scope_rank = 0
            if clean_mode and item_mode == clean_mode:
                scope_rank = 2 if (clean_anchor and item_anchor == clean_anchor) else 1
            status_rank = 1 if item.status == "promoted" else 0
            body = f"{item.content} {item.screen_anchor}".casefold()
            term_hits = sum(term in body for term in terms)
            return scope_rank, status_rank, term_hits

        recent = self.list_recent(game_id=game_id, limit=self.config.max_entries_per_game)
        ranked = sorted((i for i in recent if eligible(i)), key=relevance, reverse=True)
        recalled = tuple(ranked[: self.config.recall_limit if limit is None else max(0, limit)])
        self.store.touch_game_knowledge(tuple(item.id for item in recalled))
        return recalled

    def delete(self, entry_id: int) -> bool:
        if type(entry_id) is not int or entry_id < 1:
            raise ValueError("expected positive integer knowledge id")
        return entry_id <= sys.maxsize and self.store.delete_game_knowledge(entry_id)


def build_director_context(
    *,
    snapshot: dict[str, object],
    permit_armed: bool,
    objective: dict[str, object] | None,
    events: Sequence[dict[str, object]],
    knowledge: Sequence[GameKnowledge],
    operator_hints: Sequence[str],
    last_dispatch: dict[str, object] | None,
    observed_story: dict[str, object] | None = None,
) -> dict[str, object]:
    entries = [{"content": k.content, "kind": k.kind, "source": k.source} for k in knowledge]
    return {
        "snapshot": snapshot,
        "permit_armed": permit_armed,
        "objective": objective,
        "events": list(events),
        **({"knowledge": entries} if entries else {}),
        **({"operator_hints": list(operator_hints)} if operator_hints else {}),
        **({"last_dispatch": last_dispatch} if last_dispatch else {}),
        **({"observed_story": observed_story} if observed_story else {}),
    }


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
