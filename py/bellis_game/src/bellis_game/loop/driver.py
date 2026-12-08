"""Per-step acquisition, rescue execution, guard recording, and telemetry span emission."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from functools import partial
from time import perf_counter

from bellis_common.telemetry import JsonlTelemetry

import bellis_game.perception as vision
import bellis_game.skills as skills
from bellis_game.io import RingFrame
from bellis_game.skills import ExecutionStatus as Status

from . import advisor as adv
from . import events, step_runner
from . import guards as loop_guards
from .events import ControlReleased, GoalCompleted, GoalSet, GoalStuck, LoopOutcome
from .troubleshooter import Troubleshooter

type ReadyStep = tuple[RingFrame, bytes, vision.FrameTransform, skills.AgentDecision, bool]
type PendingRescue = tuple[RingFrame, bytes, skills.AgentDecision]
type HoldContext = Callable[[], AbstractAsyncContextManager[None] | AsyncGenerator[None]]
_NON_INPUT = (skills.AskDecisionProposal, skills.DoneProposal, skills.StopProposal)


@dataclass
class StepTurnOutcome:
    kind: str  # "stepped" | "retry" | "abort" | "terminal"
    outcome: LoopOutcome | None = None
    terminal: GoalCompleted | GoalStuck | None = None
    is_rescue: bool = False
    frame_number: int | None = None
    phase_changed: bool = False
    is_model_stop: bool = False


class StepContext:
    """Shared mutable state for executing individual steps inside FastLoop."""

    def __init__(
        self,
        *,
        vlm: events.VisionModel,
        profile: vision.GameProfile,
        frames: skills.FrameReader,
        executor: skills.ActionExecutor,
        config: events.LoopConfig,
        guards: loop_guards.SessionGuards,
        troubleshooter: Troubleshooter,
        voice: events.VoiceMonitor | None,
        telemetry: JsonlTelemetry | None,
        on_step: Callable[[events.ActionRecord], None] | None,
        on_event: Callable[[events.DecisionEvent], None] | None,
        on_progress: Callable[[events.StepProgress], None] | None,
    ) -> None:
        self.vlm = vlm
        self.profile = profile
        self.frames = frames
        self.executor = executor
        self.config = config
        self.guards = guards
        self.troubleshooter = troubleshooter
        self.voice = voice
        self.telemetry = telemetry
        self.on_step = on_step
        self.on_event = on_event
        self.on_progress = on_progress
        self.pending: loop_guards.PendingInput | None = None
        self.pending_rescue: PendingRescue | None = None
        self.steps = 0
        self.last_frame: int | None = None
        self.trace_id = ""

    def progress(self, goal: GoalSet, step: int, phase: str, **kw: str) -> None:
        events.emit_progress(self.on_progress, goal, step, phase, **kw)

    def stuck(self, goal: GoalSet, reason: str, detail: str) -> GoalStuck:
        return GoalStuck(goal.goal_id, reason, detail, self.steps, self.last_frame)

    def aborted(self, control: events.LoopControl) -> bool:
        return self.executor.control_released or control.cancelled


async def acquire_step(
    ctx: StepContext,
    notebook: adv.SessionNotebook | None,
    goal: GoalSet,
    prompt_goal: GoalSet,
    step: int,
    prompt_step: int,
    history: deque[events.ActionRecord],
    system: str,
    control: events.LoopControl,
) -> ReadyStep | GoalStuck | None:
    pending, ctx.pending_rescue = ctx.pending_rescue, None
    if (
        pending is not None
        and (live := await step_runner.fresh_frame(ctx.frames, ctx.config)) is not None
        and (checked := adv.rescue_frame_transform(pending[0], pending[1], live)) is not None
    ):
        ctx.steps, ctx.last_frame = step, live.frame_number
        return live, checked[0], checked[1], pending[2], True
    ctx.progress(prompt_goal, prompt_step, "thinking")

    def mark_frame(f: RingFrame) -> None:
        ctx.steps, ctx.last_frame = step, f.frame_number

    session_ctx = notebook.to_prompt_dict(omit_active=True) if notebook else None
    obs_coro = step_runner.observe_step_with_guards(
        ctx.vlm,
        ctx.profile,
        ctx.frames,
        ctx.config,
        ctx.guards,
        ctx.pending,
        prompt_goal,
        step_index=prompt_step,
        history=list(history),
        system_prompt=system,
        on_frame=mark_frame,
        session_context=session_ctx,
        trace_id=ctx.trace_id,
        troubleshooter=ctx.troubleshooter,
    )
    res = await control.until_pause(obs_coro)
    if control.paused:
        ctx.steps = step - 1
        return None
    if res is None:
        return ctx.stuck(goal, "no_fresh_frame", "no fresh capture")
    return (*res, False)


async def run_single_step(
    ctx: StepContext,
    *,
    goal: GoalSet,
    cont: adv.ContinuousState | None,
    notebook: adv.SessionNotebook | None,
    history: deque[events.ActionRecord],
    st: step_runner.LoopCounters,
    tracker: loop_guards.StateLoopTracker,
    scenes: events.SceneUpdates,
    system: str,
    control: events.LoopControl,
    hold_fn: Callable[[], AbstractAsyncContextManager[None]],
    budget: asyncio.Timeout,
    deadline: float | None,
    clock: Callable[[], float],
    goal_start: float,
    repeatable_keywords: tuple[str, ...] = (),
) -> StepTurnOutcome:
    gid = goal.goal_id
    step, start = ctx.steps + 1, perf_counter()
    prompt_step = cont.milestone_steps + 1 if cont else step
    prompt_goal = cont.prompt_goal(goal) if cont else goal
    action, status, ratio, number = "none", "interrupted", None, None
    attrs: dict[str, object] = {}
    change_level = expected_effect = summary = ""
    terminal: GoalCompleted | GoalStuck | None = None
    is_rescue = phase_changed = is_model_stop = False
    try:
        try:
            acquired = await acquire_step(
                ctx, notebook, goal, prompt_goal, step, prompt_step, history, system, control
            )
        except (vision.VlmError, skills.ProposalError) as exc:
            assert (number := ctx.last_frame) is not None
            if cont:
                cont.milestone_steps += 1
            status, detail, exceeded = step_runner.handle_step_error(
                exc,
                st,
                step=step,
                number=number,
                attrs=attrs,
                history=history,
                on_step=ctx.on_step,
                progress_fn=ctx.progress,
                prompt_goal=prompt_goal,
                prompt_step=prompt_step,
                max_vlm_errors=ctx.config.max_vlm_errors,
            )
            if not exceeded:
                return StepTurnOutcome("retry", frame_number=number)
            terminal = ctx.stuck(goal, status, detail)
            if cont is None:
                return StepTurnOutcome("terminal", outcome=terminal)
            return StepTurnOutcome("stepped", terminal=terminal, frame_number=number)

        if acquired is None:
            status = "paused"
            return StepTurnOutcome("retry", frame_number=number)
        if isinstance(acquired, GoalStuck):
            status = acquired.reason
            return StepTurnOutcome("terminal", outcome=acquired)

        frame, sig, transform, decision, is_rescue = acquired
        number = frame.frame_number
        step_runner.on_decision_received(
            decision,
            is_rescue=is_rescue,
            goal_id=gid,
            step=step,
            frame_number=number,
            st=st,
            guards=ctx.guards,
            pending=ctx.pending,
            scenes=scenes,
            attrs=attrs,
            on_milestone_step=(
                (lambda: setattr(cont, "milestone_steps", cont.milestone_steps + 1))
                if cont
                else None
            ),
        )
        if ctx.aborted(control) or (deadline is not None and clock() >= deadline):
            return StepTurnOutcome("abort")

        ctx.pending, proposal = None, decision.proposal
        local_progressed, after_sig = False, sig
        if isinstance(proposal, skills.AskDecisionProposal):
            action = "decision"
            if ctx.on_event is None:
                status = "decision_unavailable"
                return StepTurnOutcome(
                    "terminal", outcome=ctx.stuck(goal, status, proposal.question)
                )
            async with hold_fn():
                if ctx.aborted(control):
                    return StepTurnOutcome("abort")
                ctx.progress(prompt_goal, prompt_step, "decision_wait", summary=proposal.question)
                summary = await control.ask_decision(
                    gid, proposal.question, proposal.options, proposal.reason, ctx.on_event
                )
            if ctx.aborted(control):
                return StepTurnOutcome("abort")
            st.no_change, status = 0, "resolved"
        elif non_in := step_runner.resolve_non_input(
            ctx.guards, sig, proposal, st, goal_id=gid, step=step, frame_number=number
        ):
            action, summary, status, terminal, is_stop = non_in
            is_model_stop = bool(is_stop and isinstance(terminal, GoalStuck))
        else:
            assert not isinstance(proposal, _NON_INPUT)
            r = await step_runner.execute_input_step(
                ctx.executor,
                ctx.guards,
                tracker,
                ctx.frames,
                st,
                proposal,
                frame,
                sig,
                transform,
                goal_id=gid,
                step=step,
                is_rescue=is_rescue,
                continuous=cont is not None,
                screen_kind=decision.screen_kind,
                voice=ctx.voice,
                control=control,
                cfg=ctx.config,
                deadline=deadline,
                attrs=attrs,
                on_progress=partial(ctx.progress, prompt_goal, prompt_step),
                repeatable_keywords=repeatable_keywords,
            )
            if r.kind == "abort":
                return StepTurnOutcome("abort")
            if r.kind == "voice_wait":
                ctx.steps = step - 1
                if cont:
                    cont.milestone_steps -= 1
                status = r.status
                return StepTurnOutcome("retry", frame_number=number)
            action, summary, status = r.action, r.summary, r.status
            if r.kind == "released":
                assert isinstance(r.released, ControlReleased)
                return StepTurnOutcome("terminal", outcome=r.released)
            ctx.pending = r.pending
            local_progressed, after_sig = r.local_progressed, r.after_sig or sig
            if not isinstance(proposal, skills.WaitProposal) and cont:
                cont.milestone_actions += 1
            if r.emit_first and ctx.telemetry is not None:
                ctx.telemetry.record_elapsed(
                    "game.first_action",
                    goal_start,
                    ctx.trace_id,
                    ok=status == Status.VERIFIED_CHANGED,
                    goal_id=gid,
                    step=step,
                    action=action,
                    status=str(status),
                )
            expected_effect, ratio = r.expected_effect, r.ratio
            change_level, phase_changed = r.change_level, r.phase_changed
            if r.stuck_info is not None:
                terminal = ctx.stuck(goal, *r.stuck_info)

        ctx.troubleshooter.record_step(
            sig,
            after_sig,
            proposal,
            status=str(status),
            change_level=change_level,
            local_progressed=local_progressed,
        )
        if status == "resolved" or change_level == "major" or local_progressed:
            st.dead_blocks = 0
        step_runner.record_step_entry(
            history,
            ctx.on_step,
            ctx.progress,
            prompt_goal,
            prompt_step,
            events.ActionRecord(
                step,
                number,
                decision.observation,
                action,
                summary,
                status,
                ratio,
                expected_effect=expected_effect,
                change_level=change_level,
                prev_succeeded=decision.prev_succeeded,
            ),
        )
        return StepTurnOutcome(
            "stepped",
            terminal=terminal,
            is_rescue=is_rescue,
            frame_number=number,
            phase_changed=phase_changed,
            is_model_stop=is_model_stop,
        )
    finally:
        dl = budget.when()
        events.record_step_span(
            ctx.telemetry,
            ctx.trace_id,
            start,
            step=step,
            number=number,
            action=action,
            status=status,
            ratio=ratio,
            attrs=attrs,
            released=ctx.executor.control_released,
            expired=dl is not None and clock() >= dl,
        )
