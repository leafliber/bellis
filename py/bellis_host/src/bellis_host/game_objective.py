"""Continuous session objective state machine, arming activation, and game directive parser."""

from __future__ import annotations

from collections import deque
from dataclasses import asdict, dataclass, replace
from typing import cast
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

AUTONOMOUS_OBJECTIVE_DESC = "自主观察当前游戏画面，自行规划并持续推进安全可玩的日常、任务或探索内容"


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
        autonomous=objective.autonomous,
    )


def apply_objective_event(
    obj: SessionObjective,
    event: FastEvent,
    *,
    replaced: bool,
    fatal: bool,
    paused_for_takeover: bool,
) -> tuple[SessionObjective, bool]:
    if isinstance(event, StepProgress) and event.action == "milestone" and event.status == "done":
        completed = (
            obj.completed_steps + 1
            if obj.autonomous
            else min(obj.max_auto_steps, obj.completed_steps + 1)
        )
        return replace(obj, completed_steps=completed), paused_for_takeover
    if isinstance(event, GoalCompleted):
        completed = (
            obj.completed_steps
            if obj.completed_steps > 0
            else min(obj.max_auto_steps, obj.completed_steps + 1)
        )
        return replace(obj, completed_steps=completed, auto_continue=False), False
    if isinstance(event, ControlReleased):
        recoverable = (
            event.reason in (ReleaseReason.TAKEOVER, ReleaseReason.FOCUS_LOST)
            and not fatal
            and obj.auto_continue
        )
        return replace(obj, auto_continue=False), recoverable
    if isinstance(event, GoalStuck) and not replaced:
        return replace(obj, auto_continue=False), False
    return obj, paused_for_takeover


class ObjectiveTracker:
    """Mutable session objective, operator hints, and takeover pause/resume state."""

    def __init__(self) -> None:
        self.objective: SessionObjective | None = None
        self.operator_hints: deque[str] = deque(maxlen=6)
        self.paused_for_takeover = False
        self.auto_play_on_arm = False
        self.emergency_halted = False
        self.queued_goal: ev.GoalSet | None = None

    def set_objective(
        self,
        description: str,
        *,
        auto_continue: bool = True,
        max_auto_steps: int = 12,
        autonomous: bool = False,
    ) -> SessionObjective:
        self.paused_for_takeover = False
        self.auto_play_on_arm = False
        self.emergency_halted = False
        self.objective = SessionObjective(
            description.strip(),
            auto_continue=auto_continue,
            max_auto_steps=max_auto_steps,
            autonomous=autonomous,
        )
        return self.objective

    def clear(self) -> None:
        self.operator_hints.clear()
        self.paused_for_takeover = False
        self.auto_play_on_arm = False
        self.emergency_halted = False
        self.objective = None
        self.queued_goal = None

    def add_hint(self, text: str) -> tuple[str, ...]:
        hint = text.strip()[:160].rstrip()
        if not hint:
            raise ValueError("operator hint must be non-empty")
        hint.encode("utf-8")
        self.operator_hints.append(hint)
        obj = self.objective
        if (
            obj is not None
            and not obj.auto_continue
            and not self.paused_for_takeover
            and not self.emergency_halted
            and (obj.autonomous or obj.completed_steps < obj.max_auto_steps)
        ):
            self.objective = replace(obj, auto_continue=True)
        return tuple(self.operator_hints)

    def halt_auto_continue(self) -> None:
        if self.objective is not None and self.objective.auto_continue:
            self.objective = replace(self.objective, auto_continue=False)

    def snapshot(self) -> dict[str, object] | None:
        if self.objective is None:
            return None
        return {**asdict(self.objective), "paused_for_takeover": self.paused_for_takeover}

    def resume_after_takeover(self, *, active_goal_id: str | None) -> bool:
        obj = self.objective
        if obj is None or (not obj.autonomous and obj.completed_steps >= obj.max_auto_steps):
            self.paused_for_takeover = False
            return False
        if self.paused_for_takeover:
            self.paused_for_takeover = False
            self.objective = replace(obj, auto_continue=True)
            return True
        return obj.auto_continue and active_goal_id is None

    def activate_on_arm(
        self,
        *,
        allow_autonomous: bool | None,
        connected: bool,
        active_goal_id: str | None,
    ) -> bool:
        want_auto = self.auto_play_on_arm if allow_autonomous is None else allow_autonomous
        self.auto_play_on_arm = False
        if allow_autonomous is True:
            self.emergency_halted = False
        obj = self.objective
        if obj is not None:
            if obj.autonomous and not self.emergency_halted and not obj.auto_continue:
                completed = 0 if obj.completed_steps >= obj.max_auto_steps else obj.completed_steps
                self.paused_for_takeover = False
                self.objective = replace(obj, completed_steps=completed, auto_continue=True)
                return active_goal_id is None
            return self.resume_after_takeover(active_goal_id=active_goal_id)
        if want_auto and not self.emergency_halted and connected and active_goal_id is None:
            self.paused_for_takeover = False
            self.objective = SessionObjective(
                AUTONOMOUS_OBJECTIVE_DESC,
                auto_continue=True,
                max_auto_steps=30,
                autonomous=True,
            )
            return True
        return False

    def on_event(self, event: FastEvent, *, replaced: bool, fatal: bool) -> None:
        if fatal:
            self.emergency_halted = True
            self.auto_play_on_arm = False
        if self.objective is not None:
            self.objective, self.paused_for_takeover = apply_objective_event(
                self.objective,
                event,
                replaced=replaced,
                fatal=fatal,
                paused_for_takeover=self.paused_for_takeover,
            )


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
        fields.setdefault("autonomous", False)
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
