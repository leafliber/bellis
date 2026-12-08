"""Single-step proposal observation, guard evaluation, and input execution."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from bellis_game.io import RingFrame
from bellis_game.perception import (
    FrameTransform,
    GameProfile,
    OcrEngine,
    extract_transient_toast,
)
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
    StopProposal,
    WaitProposal,
    describe_input,
    is_repeatable_target,
)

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
from .phase_tracker import (
    FrameTiming as FrameTiming,
)
from .phase_tracker import (
    LoopCounters as LoopCounters,
)
from .phase_tracker import (
    PhaseTracker as PhaseTracker,
)
from .phase_tracker import (
    fresh_frame as fresh_frame,
)
from .phase_tracker import (
    handle_step_error as handle_step_error,
)
from .phase_tracker import (
    record_step_entry as record_step_entry,
)
from .phase_tracker import (
    stable_frame as stable_frame,
)
from .troubleshooter import Troubleshooter

_EXECUTED = (
    ExecutionStatus.VERIFIED_CHANGED,
    ExecutionStatus.NO_VISUAL_CHANGE,
    ExecutionStatus.NO_NEW_FRAME,
)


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
    local_progressed: bool = False
    after_sig: bytes = b""
    transient_toast: str = ""


def resolve_non_input(
    guards: SessionGuards,
    sig: bytes,
    proposal: object,
    st: LoopCounters,
    *,
    goal_id: str,
    step: int,
    frame_number: int,
) -> tuple[str, str, str, events.GoalCompleted | events.GoalStuck | None, bool] | None:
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
    decision: AgentDecision,
    *,
    is_rescue: bool,
    goal_id: str,
    step: int,
    frame_number: int,
    st: LoopCounters,
    guards: SessionGuards,
    pending: PendingInput | None,
    scenes: events.SceneUpdates,
    attrs: dict[str, object],
    on_milestone_step: Callable[[], None] | None = None,
) -> None:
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
    guards: SessionGuards,
    tracker: StateLoopTracker,
    frames: FrameReader,
    before_sig: bytes,
    proposal: object,
    execution: ExecutionOutcome,
    *,
    action: str,
    expected_effect: str,
    repeatable_keywords: Sequence[str] = (),
) -> tuple[PendingInput | None, str | None, bool, bytes]:
    after_sig = after_signature(execution, frames, before_sig)
    pending: PendingInput | None = None
    local_progressed = False
    if isinstance(proposal, ClickProposal):
        repeatable = is_repeatable_target(proposal.target, repeatable_keywords)
        pending = guards.record_click_attempt(
            before_sig,
            after_sig,
            proposal.nx,
            proposal.ny,
            proposal.target,
            status=execution.status,
            change_level=execution.change_level,
            expected_effect=expected_effect,
            local_changed=execution.local_changed,
            local_before_sig=execution.local_before_sig,
            local_after_sig=execution.local_after_sig,
            repeatable=repeatable,
        )
        local_progressed = pending.local_progressed if pending is not None else False
    elif isinstance(proposal, DragProposal):
        pending = guards.record_drag_attempt(
            before_sig,
            after_sig,
            proposal.from_nx,
            proposal.from_ny,
            proposal.to_nx,
            proposal.to_ny,
            proposal.target,
            status=execution.status,
            change_level=execution.change_level,
            expected_effect=expected_effect,
        )
    reason = tracker.observe_transition(
        before_sig,
        after_sig,
        action=action,
        status=execution.status,
        change_level=execution.change_level,
        action_key=action_fingerprint(proposal),
        local_progressed=local_progressed,
    )
    return pending, reason, local_progressed, after_sig


async def execute_input_step(
    executor: ActionExecutor,
    guards: SessionGuards,
    tracker: StateLoopTracker,
    frames: FrameReader,
    st: LoopCounters,
    proposal: InputProposal | WaitProposal,
    frame: RingFrame,
    sig: bytes,
    transform: FrameTransform,
    *,
    goal_id: str,
    step: int,
    is_rescue: bool,
    continuous: bool,
    screen_kind: str,
    voice: events.VoiceMonitor | None,
    control: events.LoopControl,
    cfg: events.LoopConfig,
    deadline: float | None,
    attrs: dict[str, object],
    on_progress: Callable[..., None],
    repeatable_keywords: Sequence[str] = (),
    ocr: OcrEngine | None = None,
) -> InputStepResult:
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
            attrs["nx"] = round(proposal.nx, 3)
            attrs["ny"] = round(proposal.ny, 3)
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
    local_progressed = False
    after_sig = sig
    transient_toast = ""
    status = execution.status
    executed = status in _EXECUTED
    if executed:
        attrs["change_level"] = execution.change_level
        pending, loop_reason, local_progressed, after_sig = _record_guards(
            guards,
            tracker,
            frames,
            sig,
            proposal,
            execution,
            action=action,
            expected_effect=expected,
            repeatable_keywords=repeatable_keywords,
        )
        if (
            ocr is not None
            and not is_wait
            and (
                status == ExecutionStatus.NO_VISUAL_CHANGE
                or (execution.change_level == "minor" and not local_progressed)
            )
        ):
            toast_frame = execution.after_frame or frame
            transient_toast = await asyncio.to_thread(extract_transient_toast, ocr, toast_frame)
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
        "ok",
        action,
        summary,
        expected,
        status,
        ratio,
        change_level,
        pending,
        phase_changed,
        stuck,
        None,
        emit_first,
        local_progressed,
        after_sig,
        transient_toast,
    )


async def observe_step_with_guards(
    vlm: events.VisionModel,
    profile: GameProfile,
    frames: FrameReader,
    cfg: FrameTiming,
    guards: SessionGuards,
    pending: PendingInput | None,
    prompt_goal: events.GoalSet,
    *,
    step_index: int,
    history: Sequence[events.ActionRecord],
    system_prompt: str,
    on_frame: Callable[[RingFrame], None],
    session_context: dict[str, object] | None,
    trace_id: str,
    troubleshooter: Troubleshooter | None = None,
    pre_frame: RingFrame | None = None,
) -> tuple[RingFrame, bytes, FrameTransform, AgentDecision] | None:
    last_click = pending.to_prompt_dict() if isinstance(pending, PendingClick) else None
    last_drag = pending.to_prompt_dict() if isinstance(pending, PendingDrag) else None

    async def _get_frame() -> RingFrame | None:
        return pre_frame if pre_frame is not None else await stable_frame(frames, cfg)

    return await events.observe_stable_step(
        vlm,
        profile,
        _get_frame(),
        prompt_goal,
        step_index=step_index,
        history=history,
        system_prompt=system_prompt,
        on_frame=on_frame,
        markers_for=lambda sig: guards.markers_for(sig, pending),
        dead_points_for=guards.prompt_dead_points,
        last_click=last_click,
        last_drag=last_drag,
        session_context=session_context,
        trace_id=trace_id,
        plan_for_frame=troubleshooter.plan_for_frame if troubleshooter is not None else None,
    )
