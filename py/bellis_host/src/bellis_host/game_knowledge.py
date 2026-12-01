"""Objective-scoped working state and per-game, reusable UI knowledge."""

import re
import sqlite3
import sys
from collections import deque
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from itertools import islice
from typing import Literal, cast
from uuid import uuid4

from bellis_common import agent_events as ev
from bellis_common.agent_events import (
    ControlReleased,
    FastEvent,
    GoalCompleted,
    GoalSet,
    GoalStuck,
    StepProgress,
)
from bellis_common.permit import ReleaseReason

from .memory import (
    check_public_memory_text,
    clean_memory_text,
    is_transient_gameplay_log,
    recall_terms,
)
from .store import HostStore

type KnowledgeKind = Literal["tip", "avoid"]
AUTONOMOUS_OBJECTIVE_DESC = "自主观察当前游戏画面，自行规划并持续推进安全可玩的日常、任务或探索内容"
MAX_CONSECUTIVE_STUCK = 3


@dataclass(frozen=True, slots=True)
class SessionObjective:
    description: str
    auto_continue: bool = True
    completed_steps: int = 0
    max_auto_steps: int = 12
    autonomous: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.description, str) or not self.description.strip():  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ValueError("objective description must be non-empty")
        self.description.encode("utf-8")
        if type(self.auto_continue) is not bool or type(self.autonomous) is not bool:
            raise ValueError("auto_continue must be a boolean")
        if type(self.max_auto_steps) is not int or not 1 <= self.max_auto_steps <= 30:
            raise ValueError("max_auto_steps must be an integer in [1, 30]")
        if type(self.completed_steps) is not int or self.completed_steps < 0:
            raise ValueError("completed_steps must be non-negative")


def build_objective_goal(objective: SessionObjective) -> GoalSet:
    remaining = max(1, objective.max_auto_steps - objective.completed_steps)
    return GoalSet(
        uuid4().hex,
        objective.description,
        max_steps=remaining,
        timeout_s=1800.0,
        continuous=True,
    )


def apply_objective_event(
    obj: SessionObjective,
    event: FastEvent,
    *,
    was_continuous: bool,
    replaced: bool,
    fatal: bool,
    paused_for_takeover: bool,
    consecutive_stuck: int,
) -> tuple[SessionObjective, bool, int]:
    if isinstance(event, StepProgress) and event.action == "milestone" and event.status == "done":
        completed = min(obj.max_auto_steps, obj.completed_steps + 1)
        return replace(obj, completed_steps=completed), paused_for_takeover, 0
    if isinstance(event, GoalCompleted):
        completed = (
            obj.completed_steps
            if was_continuous and obj.completed_steps > 0
            else min(obj.max_auto_steps, obj.completed_steps + 1)
        )
        auto = False if was_continuous else obj.auto_continue and completed < obj.max_auto_steps
        return replace(obj, completed_steps=completed, auto_continue=auto), False, 0
    if isinstance(event, ControlReleased):
        recoverable = (
            event.reason in (ReleaseReason.TAKEOVER, ReleaseReason.FOCUS_LOST)
            and not fatal
            and obj.auto_continue
        )
        return replace(obj, auto_continue=False), recoverable, consecutive_stuck
    if isinstance(event, GoalStuck) and not replaced:
        if was_continuous or event.reason == "cancelled":
            return replace(obj, auto_continue=False), False, consecutive_stuck
        stuck = consecutive_stuck + 1
        auto = obj.auto_continue and stuck < MAX_CONSECUTIVE_STUCK
        return replace(obj, auto_continue=auto), False, stuck
    return obj, paused_for_takeover, consecutive_stuck


def parse_game_directive(
    raw: object, *, pending_decision: ev.DecisionNeeded | None = None
) -> ev.SlowCommand:
    if not isinstance(raw, dict):
        raise ValueError("expected game directive object")
    if not all(isinstance(key, str) for key in cast(dict[object, object], raw)):
        raise ValueError("expected string keys")
    fields = cast(dict[str, object], raw).copy()
    command = fields.pop("command", None)
    if "type" in fields:
        raise ValueError("invalid directive field")
    for value in fields.values():
        if isinstance(value, str):
            value.encode("utf-8")
    if command in ("set_goal", "replace_goal"):
        if "replace_active" in fields:
            raise ValueError("use replace_goal to replace an active goal")
        fields["replace_active"] = command == "replace_goal"
        for key in ("hints", "avoid"):
            items = fields.get(key, [])
            if not isinstance(items, list):
                raise ValueError(f"{key} must be an array of strings")
            cleaned: list[str] = []
            for item in cast(list[object], items):
                if not isinstance(item, str):
                    raise ValueError(f"{key} must contain strings")
                item.encode("utf-8")
                if text := item.strip()[:160].rstrip():
                    cleaned.append(text)
            fields[key] = cleaned[:8]
        timeout = fields.get("timeout_s", 90.0)
        if not isinstance(timeout, int | float) or not 5 <= timeout <= 180:
            raise ValueError("timeout_s must be between 5 and 180")
        fields.setdefault("goal_id", uuid4().hex)
        fields.setdefault("max_steps", 8)
        fields.setdefault("trace_id", None)
        fields.setdefault("continuous", False)
        goal = ev.GoalSet.from_dict({"type": ev.GoalSet.TAG, "timeout_s": timeout, **fields})
        if goal.max_steps > 20:
            raise ValueError("max_steps must be between 1 and 20")
        return goal
    if command == "resolve_decision":
        fields.setdefault("reason", "")
        if pending_decision is not None:
            index = fields.get("chosen_index")
            if fields.setdefault("goal_id", pending_decision.goal_id) != pending_decision.goal_id:
                raise ValueError("goal_mismatch")
            if (
                fields.setdefault("decision_id", pending_decision.decision_id)
                != pending_decision.decision_id
            ):
                raise ValueError("decision_mismatch")
            if type(index) is not int or not 0 <= index < len(pending_decision.options):
                raise ValueError("chosen_index out of range")
            option = pending_decision.options[index]
            if fields.setdefault("chosen_option", option) != option:
                raise ValueError("option_mismatch")
        return ev.DecisionResolved.from_dict({"type": ev.DecisionResolved.TAG, **fields})
    if command == "cancel_goal":
        defaults = ev.GoalCancel().to_dict()
    elif command == "pause_pacing":
        defaults = ev.PacingPause().to_dict()
    elif command == "resume_pacing":
        defaults = ev.PacingResume().to_dict()
    else:
        raise ValueError("unknown game command")
    return ev.parse_slow_command({**defaults, **fields})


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


def select_grounded_game_id(
    *,
    connected: bool,
    game_id: str | None,
    trigger: str,
    events: Sequence[FastEvent],
    has_viewers: bool,
    playing: bool,
) -> str | None:
    if trigger == "idle" or not connected:
        return None
    if (
        trigger == "operator_hint"
        or (has_viewers and playing)
        or any(isinstance(event, GoalCompleted | GoalStuck) for event in events)
    ):
        return game_id
    return None


def build_director_context(
    *,
    snapshot: dict[str, object],
    permit_armed: bool,
    objective: dict[str, object] | None,
    events: Sequence[dict[str, object]],
    working_state: dict[str, object] | None,
    knowledge: Sequence[GameKnowledge],
    operator_hints: Sequence[str],
    last_dispatch: dict[str, object] | None,
) -> dict[str, object]:
    entries = [{"content": k.content, "kind": k.kind, "source": k.source} for k in knowledge]
    return {
        "snapshot": snapshot,
        "permit_armed": permit_armed,
        "objective": objective,
        "events": list(events),
        **({"working_state": working_state} if working_state else {}),
        **({"knowledge": entries} if entries else {}),
        **({"operator_hints": list(operator_hints)} if operator_hints else {}),
        **({"last_dispatch": last_dispatch} if last_dispatch else {}),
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
            # Moving past a completed step retires failed attempts from the prior obstacle.
            self.failed_approaches.clear()
        elif isinstance(event, GoalStuck):
            if event.reason == "cancelled" and event.detail == "replaced":
                return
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
