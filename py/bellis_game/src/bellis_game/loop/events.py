"""Discrete goal events, loop configuration, and pacing control."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from contextlib import suppress
from dataclasses import asdict, dataclass
from typing import Any, Protocol
from uuid import uuid4

from bellis_common.agent_events import (
    ControlReleased,
    DecisionNeeded,
    DecisionResolved,
    FastEvent,
    GameVoiceChanged,
    GoalCompleted,
    GoalSet,
    GoalStuck,
    HighlightObserved,
    LessonOutcome,
    LoopOutcome,
    ModeChanged,
    SceneObserved,
    StepProgress,
    positive_count,
    positive_time,
)
from bellis_common.telemetry import JsonlTelemetry

from bellis_game.io.protocol import Producer, ProducerRevokeResult
from bellis_game.perception import VlmError
from bellis_game.skills import ActionCore, AgentDecision, ExecutionStatus, ProposalError

from .prompts import (
    VisionModel as VisionModel,
)
from .prompts import (
    build_system_prompt as build_system_prompt,
)
from .prompts import (
    build_user_prompt as build_user_prompt,
)
from .prompts import (
    observe_stable_step as observe_stable_step,
)
from .prompts import (
    observe_vlm_frame as observe_vlm_frame,
)

__all__ = [
    "ActionRecord",
    "ControlReleased",
    "DecisionEvent",
    "DecisionNeeded",
    "DecisionResolved",
    "FastEvent",
    "GameVoiceChanged",
    "GoalCompleted",
    "GoalSet",
    "GoalStuck",
    "HighlightObserved",
    "LessonOutcome",
    "LoopConfig",
    "LoopControl",
    "LoopCore",
    "LoopOutcome",
    "ModeChanged",
    "SceneObserved",
    "SceneUpdates",
    "StepProgress",
    "VisionModel",
    "VoiceMonitor",
    "build_system_prompt",
    "build_user_prompt",
    "emit_progress",
    "format_step_error",
    "observe_stable_step",
    "observe_vlm_frame",
    "positive_count",
    "positive_time",
    "record_step_span",
]


@dataclass(frozen=True, slots=True)
class LoopConfig:
    heartbeat_interval_s: float = 0.1
    max_frame_age_s: float = 0.5
    frame_wait_timeout_s: float = 3.0
    frame_poll_interval_s: float = 0.02
    max_voice_wait_s: float = 12.0
    max_transition_wait_s: float = 4.0
    max_no_change: int = 3
    max_vlm_errors: int = 3
    history_limit: int = 8

    def __post_init__(self) -> None:
        times = (
            self.heartbeat_interval_s,
            self.frame_poll_interval_s,
            self.max_frame_age_s,
            self.frame_wait_timeout_s,
            self.max_voice_wait_s,
            self.max_transition_wait_s,
        )
        if not all(map(positive_time, times)):
            raise ValueError("loop timeouts and intervals must be finite and positive")
        counts = (self.max_no_change, self.max_vlm_errors, self.history_limit)
        if not all(map(positive_count, counts)):
            raise ValueError("loop limits must be positive integers")


class VoiceMonitor(Protocol):
    @property
    def busy(self) -> bool: ...
    async def wait_not_busy(self, timeout_s: float) -> bool: ...


class LoopCore(ActionCore, Protocol):
    def send_heartbeat(self, producer: Producer, seq: int) -> None: ...
    async def revoke_producer(self, generation: int) -> ProducerRevokeResult: ...


class LoopControl:
    def __init__(self) -> None:
        self.cancel_event = asyncio.Event()
        self.paused_event = asyncio.Event()
        self.resumed_event = asyncio.Event()
        self.resumed_event.set()
        self.pending_decision: DecisionNeeded | None = None
        self._decision_ready = asyncio.Event()
        self._resolved: DecisionResolved | None = None
        self.cancel_reason = "cancelled"
        self._pause_requested = False

    @property
    def cancelled(self) -> bool:
        return self.cancel_event.is_set()

    @property
    def paused(self) -> bool:
        return self.paused_event.is_set()

    def cancel(self, reason: str = "cancelled") -> None:
        self.pending_decision = None
        self.cancel_reason = reason
        self.cancel_event.set()

    def begin_decision(self, decision: DecisionNeeded) -> None:
        self.pending_decision = decision
        self._resolved = None
        self._decision_ready.clear()

    def resolve_decision(self, cmd: DecisionResolved) -> str | None:
        pending = self.pending_decision
        if pending is None:
            return "no_pending_decision"
        if cmd.goal_id != pending.goal_id:
            return "goal_mismatch"
        if cmd.decision_id != pending.decision_id:
            return "decision_mismatch"
        if not 0 <= cmd.chosen_index < len(pending.options) or (
            cmd.chosen_option != pending.options[cmd.chosen_index]
        ):
            return "invalid_option"
        self._resolved = cmd
        self.pending_decision = None
        self._decision_ready.set()
        return None

    async def wait_decision(self) -> DecisionResolved:
        try:
            await self._decision_ready.wait()
        finally:
            self.pending_decision = None
        assert self._resolved is not None
        return self._resolved

    async def ask_decision(
        self,
        goal_id: str,
        question: str,
        options: tuple[str, ...],
        reason: str,
        emit: Callable[[DecisionNeeded], None],
    ) -> str:
        needed = DecisionNeeded(goal_id, uuid4().hex, question, options, reason)
        self.begin_decision(needed)
        emit(needed)
        resolved = await self.wait_decision()
        return f"{needed.question} -> {resolved.chosen_option}"

    def pause(self) -> None:
        self._pause_requested = True
        self.resumed_event.clear()
        self.paused_event.set()

    def resume(self) -> None:
        self.paused_event.clear()
        self.resumed_event.set()

    def take_pause(self) -> bool:
        requested = self._pause_requested or self.paused
        self._pause_requested = False
        return requested

    async def until_pause[T](self, inference: Coroutine[Any, Any, T]) -> T | None:
        work = asyncio.create_task(inference)
        paused = asyncio.create_task(self.paused_event.wait())
        try:
            await asyncio.wait((work, paused), return_when=asyncio.FIRST_COMPLETED)
        finally:
            work.cancel()
            paused.cancel()
            await asyncio.gather(work, paused, return_exceptions=True)
        return None if self._pause_requested or self.paused else work.result()

    async def wait_voice[T](
        self,
        voice: VoiceMonitor,
        timeout_s: float,
        release: asyncio.Future[T],
    ) -> None:
        if timeout_s <= 0 or not voice.busy:
            return
        idle = asyncio.create_task(voice.wait_not_busy(timeout_s))
        paused = asyncio.create_task(self.paused_event.wait())
        cancelled = asyncio.create_task(self.cancel_event.wait())
        try:
            await asyncio.wait(
                (idle, paused, cancelled, release), return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for task in (idle, paused, cancelled):
                task.cancel()
            await asyncio.gather(idle, paused, cancelled, return_exceptions=True)


type DecisionEvent = (
    DecisionNeeded | HighlightObserved | SceneObserved | ModeChanged | LessonOutcome
)


class SceneUpdates:
    """Publish changed scene descriptions and throttle adjacent highlights within a goal."""

    def __init__(self, emit: Callable[[DecisionEvent], None] | None) -> None:
        self._emit = emit
        self._scene: tuple[str, str] | None = None
        self._highlight = ""
        self._highlight_step = -1

    def observe(self, goal_id: str, decision: AgentDecision, step: int, number: int) -> None:
        if self._emit is None:
            return
        scene = (decision.screen_kind or "unknown", decision.dialogue_line)
        if (decision.screen_kind or decision.dialogue_line) and scene != self._scene:
            with suppress(Exception):
                self._emit(SceneObserved(goal_id, *scene, step, number))
                self._scene = scene
        highlight = decision.highlight[:160]
        if highlight and highlight != self._highlight and step - self._highlight_step >= 2:
            with suppress(Exception):
                self._emit(HighlightObserved(goal_id, highlight, step, number))
                self._highlight = highlight
                self._highlight_step = step


@dataclass(frozen=True, slots=True)
class ActionRecord:
    step: int
    frame_number: int
    observation: str
    action: str
    summary: str
    status: str
    diff_ratio: float | None = None
    expected_effect: str = ""
    change_level: str = ""
    prev_succeeded: bool | None = None

    def to_prompt_dict(self) -> dict[str, object]:
        data = asdict(self)
        data.update(
            observation=self.observation[:256],
            summary=self.summary[:256],
            expected_effect=self.expected_effect[:160],
        )
        for key in ("diff_ratio", "expected_effect", "change_level", "prev_succeeded"):
            if data[key] is None or data[key] == "":
                del data[key]
        return data


def format_step_error(exc: VlmError | ProposalError) -> tuple[str, str, bool]:
    if isinstance(exc, VlmError):
        detail = f"vlm:{exc.code}"
        if exc.schema_issue is not None:
            detail += f":{exc.schema_issue}"
        if exc.status_code is not None:
            detail += f" (status={exc.status_code})"
        return "vlm_error", detail, exc.code in ("schema_error", "invalid_json", "truncated")
    return "proposal_error", f"proposal:{str(exc)[:80]}", True


def emit_progress(
    on_progress: Callable[[StepProgress], None] | None,
    goal: GoalSet,
    step: int,
    phase: str,
    *,
    action: str = "",
    summary: str = "",
    status: str = "",
    observation: str = "",
) -> None:
    if on_progress is not None:
        s_lim, o_lim = (4096, 2048) if action == "agenda" else (120, 140)
        ev = StepProgress(
            goal.goal_id,
            step,
            goal.max_steps,
            phase,
            action,
            summary[:s_lim],
            status,
            observation[:o_lim],
        )
        with suppress(Exception):
            on_progress(ev)


def record_step_span(
    telemetry: JsonlTelemetry | None,
    trace_id: str,
    start: float,
    *,
    step: int,
    number: int | None,
    action: str,
    status: str,
    ratio: float | None,
    attrs: dict[str, object],
    released: bool,
    expired: bool,
) -> None:
    if released:
        status = ExecutionStatus.CONTROL_RELEASED
    elif expired:
        status = "goal_timeout"
    attrs.update(step=step, frame_number=number, action=action, status=status, diff_ratio=ratio)
    ok = status in ("done", "resolved", ExecutionStatus.VERIFIED_CHANGED, ExecutionStatus.WAITED)
    if telemetry is not None:
        telemetry.record_elapsed("loop.step", start, trace_id, ok=ok, **attrs)
