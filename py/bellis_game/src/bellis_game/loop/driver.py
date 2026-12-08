"""Per-step acquisition, OCR dialogue fast-path, rescue execution, and telemetry spans."""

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
from .mode_router import ModeRouter
from .troubleshooter import Troubleshooter

type ReadyStep = tuple[RingFrame, bytes, vision.FrameTransform, skills.AgentDecision, bool, bool]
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
        ocr: vision.OcrEngine | None,
        telemetry: JsonlTelemetry | None,
        on_step: Callable[[events.ActionRecord], None] | None,
        on_event: Callable[[events.DecisionEvent], None] | None,
        on_progress: Callable[[events.StepProgress], None] | None,
        mode_router: ModeRouter | None = None,
    ) -> None:
        self.vlm = vlm
        self.profile = profile
        self.frames = frames
        self.executor = executor
        self.config = config
        self.guards = guards
        self.troubleshooter = troubleshooter
        self.voice = voice
        self.ocr = ocr
        self.telemetry = telemetry
        self.on_step = on_step
        self.on_event = on_event
        self.on_progress = on_progress
        self.mode_router = (
            mode_router if mode_router is not None else ModeRouter(profile.mode_cards)
        )
        self.pending: loop_guards.PendingInput | None = None
        self.pending_rescue: PendingRescue | None = None
        self.story_buffer: deque[str] = deque(maxlen=30)
        self.last_screen_kind = ""
        self.fast_diag_line = ""
        self.fast_diag_repeats = 0
        self.steps = 0
        self.last_frame: int | None = None
        self.last_frame_obj: RingFrame | None = None
        self.trace_id = ""

    def emit_mode_if_changed(self, goal_id: str, changed: bool) -> None:
        if changed and self.on_event is not None:
            self.on_event(
                events.ModeChanged(
                    goal_id,
                    self.mode_router.active_mode_id,
                    self.mode_router.active_mode_title,
                    self.mode_router.screen_anchor,
                )
            )

    def progress(self, goal: GoalSet, step: int, phase: str, **kw: str) -> None:
        events.emit_progress(self.on_progress, goal, step, phase, **kw)

    def stuck(self, goal: GoalSet, reason: str, detail: str) -> GoalStuck:
        return GoalStuck(goal.goal_id, reason, detail, self.steps, self.last_frame)

    def aborted(self, control: events.LoopControl) -> bool:
        return self.executor.control_released or control.cancelled


async def _scan_dialogue(
    ctx: StepContext, frame: RingFrame
) -> tuple[vision.DialogueObservation | None, dict[str, object] | None]:
    if ctx.ocr is None:
        return None, None
    t0 = perf_counter()
    diag = await asyncio.to_thread(vision.extract_dialogue_scene, ctx.ocr, frame)
    if ctx.telemetry is not None:
        ctx.telemetry.record_elapsed(
            "perception.ocr", t0, ctx.trace_id, ok=True, kind="dialogue", hit=diag is not None
        )
    if diag is None or diag.is_tutorial:
        return diag, None
    line = diag.formatted_line
    if line and (not ctx.story_buffer or ctx.story_buffer[-1] != line):
        ctx.story_buffer.append(line)
    if diag.choices:
        return diag, {
            "recent_dialogue": list(ctx.story_buffer)[-15:],
            "dialogue_choices": list(diag.choices),
        }
    return diag, None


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
        return live, checked[0], checked[1], pending[2], True, False

    pre_frame: RingFrame | None = None
    extra_story_ctx: dict[str, object] | None = None
    if ctx.ocr is not None:
        pre_frame = await control.until_pause(step_runner.stable_frame(ctx.frames, ctx.config))
        if control.paused:
            ctx.steps = step - 1
            return None
        if pre_frame is None:
            return ctx.stuck(goal, "no_fresh_frame", "no fresh capture")
        ctx.last_frame_obj = pre_frame
        headers = await asyncio.to_thread(vision.extract_header_anchors, ctx.ocr, pre_frame)
        if headers:
            h_changed = ctx.mode_router.observe_texts(headers, notebook)
            ctx.emit_mode_if_changed(goal.goal_id, h_changed)
        diag, extra_story_ctx = await _scan_dialogue(ctx, pre_frame)
        if diag is not None and diag.is_tutorial:
            t_changed, tut_dec = await asyncio.to_thread(
                ctx.mode_router.harvest_tutorial_frame,
                ctx.ocr,
                pre_frame,
                notebook,
                allow_esc="esc" in ctx.profile.key_scan_codes,
            )
            ctx.emit_mode_if_changed(goal.goal_id, t_changed)
            if tut_dec is not None:
                ctx.steps, ctx.last_frame = step, pre_frame.frame_number
                return (
                    pre_frame,
                    vision.frame_signature(pre_frame),
                    vision.FrameTransform.full_frame(pre_frame),
                    tut_dec,
                    False,
                    True,
                )
        elif (
            diag is not None
            and not diag.choices
            and diag.line
            and "space" in ctx.profile.key_scan_codes
        ):
            line = diag.formatted_line
            if line == ctx.fast_diag_line:
                ctx.fast_diag_repeats += 1
            else:
                ctx.fast_diag_line = line
                ctx.fast_diag_repeats = 0
            if ctx.fast_diag_repeats < 2:
                ctx.steps, ctx.last_frame = step, pre_frame.frame_number
                sig = vision.frame_signature(pre_frame)
                fast_decision = skills.AgentDecision(
                    observation=f"对话字幕: {line[:100]}",
                    proposal=skills.KeyProposal("space", "dialogue_fast_path", "推进下一句台词"),
                    screen_kind="dialogue",
                    dialogue_line=line,
                )
                return (
                    pre_frame,
                    sig,
                    vision.FrameTransform.full_frame(pre_frame),
                    fast_decision,
                    False,
                    True,
                )

    ctx.progress(prompt_goal, prompt_step, "thinking")

    def mark_frame(f: RingFrame) -> None:
        ctx.steps, ctx.last_frame, ctx.last_frame_obj = step, f.frame_number, f

    eff_system = (
        events.build_system_prompt(ctx.profile, mode_prompt=mp)
        if (mp := ctx.mode_router.mode_prompt)
        else system
    )
    session_ctx = notebook.to_prompt_dict(omit_active=True) if notebook else None
    if extra_story_ctx is not None:
        session_ctx = {**(session_ctx or {}), **extra_story_ctx}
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
        system_prompt=eff_system,
        on_frame=mark_frame,
        session_context=session_ctx,
        trace_id=ctx.trace_id,
        troubleshooter=ctx.troubleshooter,
        pre_frame=pre_frame,
    )
    res = await control.until_pause(obs_coro)
    if control.paused:
        ctx.steps = step - 1
        return None
    if res is None:
        return ctx.stuck(goal, "no_fresh_frame", "no fresh capture")
    return (*res, False, False)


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
    is_rescue = is_fast_path = phase_changed = is_model_stop = False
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

        frame, sig, transform, decision, is_rescue, is_fast_path = acquired
        ctx.last_frame_obj = frame
        number = frame.frame_number
        if not is_fast_path and decision.observation:
            obs_changed = ctx.mode_router.observe_texts((decision.observation,), notebook)
            ctx.emit_mode_if_changed(gid, obs_changed)
        if decision.screen_kind:
            ctx.last_screen_kind = decision.screen_kind
        if decision.dialogue_line and (
            not ctx.story_buffer or ctx.story_buffer[-1] != decision.dialogue_line
        ):
            ctx.story_buffer.append(decision.dialogue_line)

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
                if (cont and not is_fast_path)
                else None
            ),
        )
        if is_fast_path and ctx.telemetry is not None:
            ctx.telemetry.record_elapsed(
                "loop.fast_path", start, ctx.trace_id, ok=True, kind="dialogue", step=step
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
                repeatable_keywords=repeatable_keywords or ctx.mode_router.repeatable_keywords,
                ocr=ctx.ocr,
            )
            if r.kind == "abort":
                return StepTurnOutcome("abort")
            if r.kind == "voice_wait":
                ctx.steps = step - 1
                if cont and not is_fast_path:
                    cont.milestone_steps -= 1
                if is_fast_path:
                    ctx.fast_diag_repeats = max(0, ctx.fast_diag_repeats - 1)
                status = r.status
                return StepTurnOutcome("retry", frame_number=number)
            action, summary, status = r.action, r.summary, r.status
            if r.kind == "released":
                assert isinstance(r.released, ControlReleased)
                return StepTurnOutcome("terminal", outcome=r.released)
            ctx.pending = r.pending
            local_progressed, after_sig = r.local_progressed, r.after_sig or sig
            if r.transient_toast:
                ctx.troubleshooter.set_transient_toast(r.transient_toast)
                if notebook is not None:
                    notebook.update_facts({"瞬态提示": r.transient_toast})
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
