"""Frame waiting, single-step proposal execution, phase tracking, and history coalescing."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from bellis_game.io import FrameRingTornError, RingFrame, frame_age_ns
from bellis_game.perception import FrameTransform, GameProfile, VlmError, detect_transition
from bellis_game.skills import (
    ActionExecutor,
    AgentDecision,
    ClickProposal,
    DoneProposal,
    DragProposal,
    ExecutionOutcome,
    ExecutionStatus,
    FrameReader,
    HoldKeyProposal,
    InputProposal,
    KeyProposal,
    ProposalError,
    StopProposal,
    WaitProposal,
)
from bellis_game.skills.actions import describe_input

from . import events
from .guards import (
    PendingClick,
    PendingDrag,
    PendingInput,
    SessionGuards,
    StateLoopTracker,
    action_fingerprint,
    after_signature,
)

_EXECUTED = (
    ExecutionStatus.VERIFIED_CHANGED,
    ExecutionStatus.NO_VISUAL_CHANGE,
    ExecutionStatus.NO_NEW_FRAME,
)


class FrameTiming(Protocol):
    @property
    def max_frame_age_s(self) -> float: ...
    @property
    def frame_wait_timeout_s(self) -> float: ...
    @property
    def frame_poll_interval_s(self) -> float: ...
    @property
    def max_transition_wait_s(self) -> float: ...


async def fresh_frame(frames: FrameReader, cfg: FrameTiming) -> RingFrame | None:
    max_age = cfg.max_frame_age_s * 1e9
    with suppress(TimeoutError):
        async with asyncio.timeout(cfg.frame_wait_timeout_s):
            while True:
                with suppress(FrameRingTornError):
                    frame = frames.read_latest()
                    if frame and frame_age_ns(frame.capture_ns) <= max_age:
                        return frame
                await asyncio.sleep(cfg.frame_poll_interval_s)
    return None


async def stable_frame(frames: FrameReader, cfg: FrameTiming) -> RingFrame | None:
    frame = await fresh_frame(frames, cfg)
    if frame is None or detect_transition(frame) is None:
        return frame
    clock = asyncio.get_running_loop().time
    deadline, prev = clock() + cfg.max_transition_wait_s, frame
    while clock() < deadline:
        await asyncio.sleep(min(0.15, max(0.0, deadline - clock())))
        nxt = await fresh_frame(frames, cfg)
        if nxt is None:
            return None
        if detect_transition(nxt, prev) is None:
            return nxt
        prev = nxt
    return prev


@dataclass
class PhaseTracker:
    """Detect major phase transitions after prolonged waits or combat (e.g. battle -> prep)."""

    waits: int = 0
    had_long_wait: bool = False
    saw_combat: bool = False

    def observe_screen(self, screen_kind: str) -> None:
        if screen_kind == "combat":
            self.saw_combat = True

    def reset_waits(self) -> None:
        self.waits = 0

    def record_wait(self, *, continuous: bool) -> tuple[str, str] | None:
        self.waits += 1
        if self.waits >= 3:
            self.had_long_wait = True
        if continuous and self.waits >= 12:
            return ("wait_limit", "extended wait without completion")
        return None

    def consume_phase_change(
        self, *, status: str, change_level: str, screen_kind: str, prior_waits: int
    ) -> bool:
        if status != ExecutionStatus.VERIFIED_CHANGED or change_level != "major":
            return False
        combat_end = (
            self.saw_combat and prior_waits >= 2 and screen_kind in ("menu", "choice", "unknown")
        )
        if not (self.had_long_wait or combat_end):
            return False
        self.had_long_wait = self.saw_combat = False
        return True


@dataclass
class LoopCounters:
    """Mutable per-goal counters grouped out of FastLoop._drive."""

    errors: int = 0
    no_change: int = 0
    dead_blocks: int = 0
    voice_waited: bool = False
    first_input: bool = True
    phase: PhaseTracker = field(default_factory=PhaseTracker)

    def reset_for_replan(self) -> None:
        self.errors = self.no_change = self.dead_blocks = 0
        self.phase.reset_waits()


@dataclass(frozen=True, slots=True)
class InputStepResult:
    kind: str  # "ok" | "voice_wait" | "abort" | "released"
    action: str = "none"
    summary: str = ""
    expected_effect: str = ""
    status: str = "interrupted"
    ratio: float | None = None
    change_level: str = ""
    pending: PendingInput | None = None
    phase_changed: bool = False
    stuck_info: tuple[str, str] | None = None
    released: events.ControlReleased | None = None
    emit_first: bool = False


def resolve_non_input(
    guards: SessionGuards, sig: bytes, proposal: object, st: LoopCounters, *,
    goal_id: str, step: int, frame_number: int,
) -> tuple[str, str, str, events.GoalCompleted | events.GoalStuck | None, bool] | None:  # fmt: skip
    """Handle done/stop/dead-blocked proposals; return (action, summary, status, terminal, stop)."""
    if isinstance(proposal, DoneProposal):
        ev_text = proposal.evidence
        return (
            "done",
            ev_text,
            "done",
            events.GoalCompleted(goal_id, ev_text, step, frame_number),
            False,
        )
    if isinstance(proposal, StopProposal):
        stuck = events.GoalStuck(goal_id, proposal.reason, proposal.detail, step, frame_number)
        return "stop", proposal.reason, "stop", stuck, True
    if not isinstance(proposal, ClickProposal | DragProposal):
        return None
    if (blocked := guards.find_dead_proposal(sig, proposal)) is None:
        return None
    is_drag = isinstance(proposal, DragProposal)
    action, summary = describe_input(proposal)
    summary = f"{summary} [dead:{blocked.reason}]"
    status = "dead_drag_blocked" if is_drag else "dead_point_blocked"
    st.dead_blocks += 1
    term: events.GoalStuck | None = None
    if st.dead_blocks >= 2:
        kind = "failed drag" if is_drag else "click on non-interactive"
        term = events.GoalStuck(
            goal_id, "dead_point_loop", f"repeated {kind} {blocked.target}", step, frame_number
        )
    return action, summary, status, term, False


def on_decision_received(
    decision: AgentDecision, *, is_rescue: bool, goal_id: str, step: int, frame_number: int,
    st: LoopCounters, guards: SessionGuards, pending: PendingInput | None,
    scenes: events.SceneUpdates, attrs: dict[str, object],
    on_milestone_step: Callable[[], None] | None = None,
) -> None:  # fmt: skip
    st.phase.observe_screen(decision.screen_kind)
    if is_rescue:
        attrs["advisor_rescue"] = True
        return
    st.errors = 0
    if on_milestone_step is not None and not isinstance(decision.proposal, WaitProposal):
        on_milestone_step()
    if decision.ignored_keys:
        attrs["ignored_keys"] = list(decision.ignored_keys)
    scenes.observe(goal_id, decision, step, frame_number)
    guards.review_click(pending, decision.prev_succeeded)


def _record_guards(
    guards: SessionGuards, tracker: StateLoopTracker, frames: FrameReader, before_sig: bytes,
    proposal: object, execution: ExecutionOutcome, *, action: str, expected_effect: str,
) -> tuple[PendingInput | None, str | None]:  # fmt: skip
    after_sig = after_signature(execution, frames, before_sig)
    pending: PendingInput | None = None
    kw = dict(
        status=execution.status, change_level=execution.change_level,
        expected_effect=expected_effect,
    )  # fmt: skip
    if isinstance(proposal, ClickProposal):
        pending = guards.record_click_attempt(
            before_sig, after_sig, proposal.nx, proposal.ny, proposal.target, **kw
        )
    elif isinstance(proposal, DragProposal):
        pending = guards.record_drag_attempt(
            before_sig, after_sig, proposal.from_nx, proposal.from_ny,
            proposal.to_nx, proposal.to_ny, proposal.target, **kw,
        )  # fmt: skip
    reason = tracker.observe_transition(
        before_sig, after_sig, action=action, status=execution.status,
        change_level=execution.change_level, action_key=action_fingerprint(proposal),
    )  # fmt: skip
    return pending, reason


async def execute_input_step(
    executor: ActionExecutor, guards: SessionGuards, tracker: StateLoopTracker,
    frames: FrameReader, st: LoopCounters, proposal: InputProposal | WaitProposal,
    frame: RingFrame, sig: bytes, transform: FrameTransform, *, goal_id: str, step: int,
    is_rescue: bool, continuous: bool, screen_kind: str, voice: events.VoiceMonitor | None,
    control: events.LoopControl, cfg: events.LoopConfig, deadline: float | None,
    attrs: dict[str, object], on_progress: Callable[..., None],
) -> InputStepResult:  # fmt: skip
    is_wait = isinstance(proposal, WaitProposal)
    if not is_rescue and not is_wait and not st.voice_waited and voice is not None and voice.busy:
        on_progress("voice_wait")
        clock = asyncio.get_running_loop().time
        rem = (
            cfg.max_voice_wait_s
            if deadline is None
            else min(cfg.max_voice_wait_s, deadline - clock())
        )
        await control.wait_voice(voice, rem, executor.release_signal())
        st.voice_waited = True
        if (
            executor.control_released
            or control.cancelled
            or (deadline is not None and clock() >= deadline)
        ):
            return InputStepResult("abort")
        return InputStepResult("voice_wait", status="paused" if control.paused else "voice_wait")
    prior_waits = st.phase.waits
    if not is_wait:
        st.voice_waited = False
        st.phase.reset_waits()
    if isinstance(proposal, WaitProposal):
        action, summary, expected = "wait", f"{proposal.duration_ms} ms", ""
        execution = await executor.execute_wait(proposal, before_frame=frame)
    else:
        action, summary = describe_input(proposal)
        if isinstance(proposal, ClickProposal):
            attrs["nx"], attrs["ny"] = round(proposal.nx, 3), round(proposal.ny, 3)
        elif isinstance(proposal, DragProposal):
            attrs["drag"] = [
                round(v, 3)
                for v in (proposal.from_nx, proposal.from_ny, proposal.to_nx, proposal.to_ny)
            ]
        elif isinstance(proposal, KeyProposal | HoldKeyProposal):
            attrs["key"] = proposal.key
        expected = proposal.expected_effect
        on_progress("acting", action=action, summary=summary)
        execution = await executor.execute_input(proposal, before_frame=frame, transform=transform)
        if execution.status == ExecutionStatus.VERIFIED_CHANGED:
            await executor.wait_for_settle()
            if (release := executor.last_release) is not None:
                execution = execution.with_release(release)
    if execution.status == ExecutionStatus.CONTROL_RELEASED:
        assert (rel := execution.release or executor.last_release)
        released = events.ControlReleased(goal_id, rel.reason, rel.verification, step)
        return InputStepResult(
            "released", action=action, summary=summary, status=execution.status, released=released
        )
    pending: PendingInput | None = None
    loop_reason: str | None = None
    status = execution.status
    executed = status in _EXECUTED
    if executed:
        attrs["change_level"] = execution.change_level
        pending, loop_reason = _record_guards(
            guards, tracker, frames, sig, proposal, execution,
            action=action, expected_effect=expected,
        )  # fmt: skip
    stuck: tuple[str, str] | None = None
    if status == ExecutionStatus.VERIFIED_CHANGED:
        st.no_change = 0
    elif status in (ExecutionStatus.NO_NEW_FRAME, ExecutionStatus.NO_VISUAL_CHANGE):
        st.no_change += 1
        if st.no_change >= cfg.max_no_change:
            stuck = (status.value, execution.detail)
    elif status != ExecutionStatus.WAITED:
        stuck = (status.value, execution.detail)
    if loop_reason and stuck is None:
        stuck = (loop_reason, tracker.last_loop or summary)
    ratio = execution.diff.changed_ratio if execution.diff else None
    change_level = execution.change_level if executed else ""
    emit_first = st.first_input and not is_wait and executed
    if emit_first:
        st.first_input = False
    phase_changed = False
    if is_wait:
        stuck = stuck or st.phase.record_wait(continuous=continuous)
    elif continuous and stuck is None:
        phase_changed = st.phase.consume_phase_change(
            status=status,
            change_level=change_level,
            screen_kind=screen_kind,
            prior_waits=prior_waits,
        )
    return InputStepResult(
        "ok", action, summary, expected, status, ratio, change_level,
        pending, phase_changed, stuck, None, emit_first,
    )  # fmt: skip


async def observe_step_with_guards(
    vlm: events.VisionModel, profile: GameProfile, frames: FrameReader, cfg: FrameTiming,
    guards: SessionGuards, pending: PendingInput | None, prompt_goal: events.GoalSet, *,
    step_index: int, history: Sequence[events.ActionRecord], system_prompt: str,
    on_frame: Callable[[RingFrame], None], session_context: dict[str, object] | None,
    trace_id: str,
) -> tuple[RingFrame, bytes, FrameTransform, AgentDecision] | None:  # fmt: skip
    last_click = pending.to_prompt_dict() if isinstance(pending, PendingClick) else None
    last_drag = pending.to_prompt_dict() if isinstance(pending, PendingDrag) else None
    return await events.observe_stable_step(
        vlm, profile, stable_frame(frames, cfg), prompt_goal,
        step_index=step_index, history=history, system_prompt=system_prompt,
        on_frame=on_frame,
        markers_for=lambda sig: guards.markers_for(sig, pending),
        dead_points_for=guards.prompt_dead_points,
        last_click=last_click, last_drag=last_drag,
        session_context=session_context, trace_id=trace_id,
    )  # fmt: skip


def handle_step_error(
    exc: VlmError | ProposalError, st: LoopCounters, *, step: int, number: int,
    attrs: dict[str, object], history: Any, on_step: Callable[[Any], None] | None,
    progress_fn: Callable[..., None], prompt_goal: Any, prompt_step: int, max_vlm_errors: int,
) -> tuple[str, str, bool]:  # fmt: skip
    st.errors += 1
    status, detail, record_hist = events.format_step_error(exc)
    if status == "proposal_error":
        attrs["error_detail"] = detail
    rec = events.ActionRecord(step, number, "", "none", detail, status)
    record_step_entry(
        history, on_step, progress_fn, prompt_goal, prompt_step, rec, append=record_hist
    )
    return status, detail, st.errors >= max_vlm_errors


def _parse_wait_ms(summary: str) -> tuple[int, int]:
    head, _, rest = summary.partition(" ms")
    try:
        base_ms = int(head.strip())
    except ValueError:
        return 1, 0
    if rest.startswith(" (x") and ", total " in rest and rest.endswith(" ms)"):
        cnt_s, _, tot_s = rest[3:-4].partition(", total ")
        try:
            return int(cnt_s), int(tot_s)
        except ValueError:
            pass
    return 1, base_ms


def record_step_entry(
    history: Any, on_step: Callable[[Any], None] | None, progress_fn: Callable[..., None],
    goal: Any, step: int, rec: Any, *, append: bool = True,
) -> None:  # fmt: skip
    if append:
        if (
            rec.action == "wait"
            and rec.status == "waited"
            and history
            and history[-1].action == "wait"
            and history[-1].status == "waited"
        ):
            prev_n, prev_ms = _parse_wait_ms(history[-1].summary)
            cur_n, cur_ms = _parse_wait_ms(rec.summary)
            total_n, total_ms = prev_n + cur_n, prev_ms + cur_ms
            history[-1] = replace(rec, summary=f"{cur_ms} ms (x{total_n}, total {total_ms} ms)")
        else:
            history.append(rec)
    if on_step is not None:
        on_step(rec)
    progress_fn(
        goal, step, "step_done", action=rec.action, summary=rec.summary,
        status=str(rec.status), observation=rec.observation,
    )  # fmt: skip
