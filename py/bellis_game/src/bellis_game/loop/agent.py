"""Run single-shot or continuous goals across explicitly authorized producer generations."""

import asyncio
from collections import deque
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from functools import partial
from time import perf_counter

from bellis_common.channel import ChannelError, RpcError
from bellis_common.telemetry import JsonlTelemetry, new_trace_id

import bellis_game.perception as vision
import bellis_game.skills as skills
from bellis_game.io import RingFrame
from bellis_game.io.protocol import Producer
from bellis_game.skills import ExecutionStatus as Status
from bellis_game.skills.actions import describe_input

from . import events
from . import guards as loop_guards
from .advisor import ContinuousState, SessionNotebook, rescue_frame_transform, run_advisor_turn
from .events import ControlReleased, GoalCompleted, GoalSet, GoalStuck, LoopOutcome
from .events import LoopConfig as LoopConfig
from .events import LoopControl as LoopControl
from .events import LoopCore as LoopCore
from .events import VisionModel as VisionModel
from .events import VoiceMonitor as VoiceMonitor
from .events import build_system_prompt as build_system_prompt
from .events import build_user_prompt as build_user_prompt

_EXECUTED = (Status.VERIFIED_CHANGED, Status.NO_VISUAL_CHANGE, Status.NO_NEW_FRAME)
type _ReadyStep = tuple[RingFrame, bytes, vision.FrameTransform, skills.AgentDecision, bool]
type _PendingRescue = tuple[RingFrame, bytes, skills.AgentDecision]


class FastLoop:
    def __init__(
        self, core: LoopCore, frames: skills.FrameReader, vlm: VisionModel,
        executor: skills.ActionExecutor, profile: vision.GameProfile, producer: Producer, *,
        advisor: VisionModel | None = None, config: LoopConfig | None = None,
        telemetry: JsonlTelemetry | None = None, voice: VoiceMonitor | None = None,
        guards: loop_guards.SessionGuards | None = None,
        on_step: Callable[[events.ActionRecord], None] | None = None,
        on_event: Callable[[events.DecisionEvent], None] | None = None,
        on_progress: Callable[[events.StepProgress], None] | None = None,
        per_milestone_steps: int = 10, max_consecutive_stuck: int = 3,
    ) -> None:  # fmt: skip
        self._core, self._frames, self._vlm, self._advisor = core, frames, vlm, advisor
        self._executor, self._profile, self._producer = executor, profile, producer
        self._config, self._voice = config or LoopConfig(), voice
        self._guards = guards if guards is not None else loop_guards.SessionGuards()
        self._pending: loop_guards.PendingClick | None = None
        self._pending_rescue: _PendingRescue | None = None
        self._on_event, self._on_progress = on_event, on_progress
        self._telemetry, self._on_step = telemetry, on_step
        self._per_milestone_steps, self._max_consecutive_stuck = (
            max(4, per_milestone_steps), max(1, max_consecutive_stuck),
        )  # fmt: skip
        self._notebook: SessionNotebook | None = None
        self._heartbeat: asyncio.Task[None] | None = None
        self._work: asyncio.Task[LoopOutcome | None] | None = None
        self._cleanup: asyncio.Task[None] | None = None
        self._model_stop: GoalStuck | None = None
        self._steps: int = 0
        self._last_frame: int | None = None

    def update_hints(self, hints: Sequence[str] = (), avoid: Sequence[str] = ()) -> bool:
        if self._notebook is None:
            return False
        self._notebook.add_constraints(hints, avoid)
        return True

    async def _beat(self) -> None:
        seq = 0
        while True:
            seq += 1
            with suppress(ChannelError):
                self._core.send_heartbeat(self._producer, seq)
            await asyncio.sleep(self._config.heartbeat_interval_s)

    async def _revoke(self) -> None:
        if self._heartbeat:
            self._heartbeat.cancel()
        try:
            await self._core.revoke_producer(self._producer.generation)
        finally:
            if self._heartbeat:
                await asyncio.gather(self._heartbeat, return_exceptions=True)

    async def _shutdown(self) -> None:
        if self._work:
            self._work.cancel()
        try:
            with suppress(ChannelError, RpcError):
                await self._revoke()
        finally:
            if self._work:
                await asyncio.gather(self._work, return_exceptions=True)

    async def quiesce(self) -> None:
        if self._cleanup is None:
            self._cleanup = asyncio.create_task(self._shutdown())
        await asyncio.shield(self._cleanup)

    close = quiesce

    def _span(self, name: str, start: float, ok: bool, **attrs: object) -> None:
        if self._telemetry is not None:
            self._telemetry.record_elapsed(name, start, self._trace, ok=ok, **attrs)

    def _stuck(self, goal: GoalSet, reason: str, detail: str) -> GoalStuck:
        return GoalStuck(goal.goal_id, reason, detail, self._steps, self._last_frame)

    def _progress(self, goal: GoalSet, step: int, phase: str, **kw: str) -> None:
        events.emit_progress(self._on_progress, goal, step, phase, **kw)

    async def run_goal(
        self, goal: GoalSet, *, control: LoopControl | None = None,
        next_producer: Callable[[], Producer] | None = None,
    ) -> LoopOutcome:  # fmt: skip
        if self._work is not None or self._cleanup is not None:
            raise RuntimeError("this producer generation has already been used")
        start, self._trace = perf_counter(), goal.trace_id or new_trace_id()
        control = control or LoopControl()
        if goal.continuous:
            self._notebook = SessionNotebook.from_goal(goal)
        cancelled = asyncio.create_task(control.cancel_event.wait())
        signal, budget = self._executor.release_signal(), asyncio.timeout(goal.timeout_s)
        try:
            if not (control.paused or control.cancelled or signal.done()):
                self._heartbeat = asyncio.create_task(self._beat())
            self._work = asyncio.create_task(
                self._drive(goal, control, next_producer, budget, start)
            )
            with suppress(TimeoutError):
                async with budget:
                    await asyncio.wait(
                        (self._work, signal, cancelled), return_when=asyncio.FIRST_COMPLETED
                    )
            if signal.done():
                for task in (self._work, self._heartbeat):
                    if task:
                        task.cancel()
                rel = await self._executor.wait_release_final(
                    self._executor.last_release or signal.result()
                )
                outcome = ControlReleased(goal.goal_id, rel.reason, rel.verification, self._steps)
            elif control.cancelled:
                outcome = self._stuck(goal, "cancelled", control.cancel_reason)
            else:
                result = self._work.result() if self._work.done() else None
                outcome = result or self._stuck(goal, "goal_timeout", "goal deadline elapsed")
        finally:
            cancelled.cancel()
            await self.quiesce()
            await asyncio.gather(cancelled, return_exceptions=True)
        reason = outcome.reason if isinstance(outcome, (GoalStuck, ControlReleased)) else "done"
        self._span(
            "loop.goal", start, isinstance(outcome, GoalCompleted),
            outcome=type(outcome).__name__, steps=outcome.steps_taken,
            reason="model_stop" if outcome is self._model_stop else reason,
        )  # fmt: skip
        return outcome

    @asynccontextmanager
    async def _hold(
        self, control: LoopControl, advance: Callable[[], Producer] | None, budget: asyncio.Timeout
    ) -> AsyncGenerator[None]:
        clock, deadline = asyncio.get_running_loop().time, budget.when()
        assert deadline is not None
        remaining = deadline - clock()
        budget.reschedule(None)
        self._executor.begin_pause()
        await self._revoke()
        yield
        while not (self._executor.control_released or control.cancelled) and control.take_pause():
            await control.resumed_event.wait()
        if self._executor.control_released or control.cancelled:
            return
        old = self._producer
        self._producer = advance() if advance else Producer(old.id, old.generation + 1)
        self._executor.switch_producer(self._producer)
        budget.reschedule(clock() + remaining)
        self._heartbeat = asyncio.create_task(self._beat())

    async def _sync_pause(
        self, control: LoopControl, next_producer: Callable[[], Producer] | None,
        budget: asyncio.Timeout,
    ) -> bool:  # fmt: skip
        if control.take_pause():
            async with self._hold(control, next_producer, budget):
                pass
        return self._executor.control_released or control.cancelled

    async def _advise(
        self, goal: GoalSet, cont: ContinuousState, history: deque[events.ActionRecord],
        tracker: loop_guards.StateLoopTracker, control: LoopControl, *,
        trigger: str, stuck_reason: str = "",
    ) -> LoopOutcome | None:  # fmt: skip
        self._pending_rescue = None
        if self._advisor is None or control.cancelled or self._executor.control_released:
            return None
        if (frame := await loop_guards.fresh_frame(self._frames, self._config)) is None:
            return None
        self._last_frame, adv_sig = frame.frame_number, vision.frame_signature(frame)
        self._progress(
            goal, cont.milestones_done, "advising", action="advisor", summary=f"会诊（{trigger}）"
        )  # fmt: skip
        on_plan = partial(self._progress, goal, cont.milestones_done, "advising", action="plan")
        coro = run_advisor_turn(
            self._advisor, self._profile, frame, adv_sig, goal, cont, list(history),
            trigger=trigger, stuck_reason=stuck_reason,
            dead_points=self._guards.prompt_dead_points(adv_sig), steps=self._steps,
            trace_id=self._trace, telemetry=self._telemetry, on_lesson=self._on_event,
            on_plan=lambda s, obs: on_plan(summary=s, observation=obs),
        )  # fmt: skip
        if (result := await control.until_pause(coro)) is None:
            return None
        out, rescue, replanned = result
        if replanned:
            tracker.clear()
        if rescue is not None:
            self._pending_rescue = (frame, adv_sig, rescue)
        return out

    async def _acquire_step(
        self, goal: GoalSet, prompt_goal: GoalSet, step: int, prompt_step: int,
        history: deque[events.ActionRecord], system: str, control: LoopControl,
    ) -> _ReadyStep | GoalStuck | None:  # fmt: skip
        pending, self._pending_rescue = self._pending_rescue, None
        if (
            pending is not None
            and (live := await loop_guards.fresh_frame(self._frames, self._config)) is not None
            and (checked := rescue_frame_transform(pending[0], pending[1], live)) is not None
        ):
            self._steps, self._last_frame = step, live.frame_number
            return live, checked[0], checked[1], pending[2], True
        self._progress(prompt_goal, prompt_step, "thinking")

        def mark_frame(f: RingFrame) -> None:
            self._steps, self._last_frame = step, f.frame_number

        ctx = self._notebook.to_prompt_dict(omit_active=True) if self._notebook else None
        obs_coro = events.observe_stable_step(
            self._vlm, self._profile, loop_guards.stable_frame(self._frames, self._config),
            prompt_goal, step_index=prompt_step, history=list(history), system_prompt=system,
            on_frame=mark_frame,
            markers_for=lambda sig: self._guards.markers_for(sig, self._pending),
            dead_points_for=self._guards.prompt_dead_points,
            last_click=self._pending.to_prompt_dict() if self._pending else None,
            session_context=ctx, trace_id=self._trace,
        )  # fmt: skip
        res = await control.until_pause(obs_coro)
        if control.paused:
            self._steps = step - 1
            return None
        if res is None:
            return self._stuck(goal, "no_fresh_frame", "no fresh capture")
        return (*res, False)

    def _emit_milestone(self, goal: GoalSet, count: int, summary: str) -> None:
        self._progress(goal, count, "step_done", action="milestone", status="done", summary=summary)

    async def _drive(
        self, goal: GoalSet, control: LoopControl, next_producer: Callable[[], Producer] | None,
        budget: asyncio.Timeout, goal_start: float,
    ) -> LoopOutcome | None:  # fmt: skip
        cont = (
            ContinuousState(self._notebook, self._per_milestone_steps, self._max_consecutive_stuck)
            if self._notebook is not None else None
        )  # fmt: skip
        history: deque[events.ActionRecord] = deque(maxlen=self._config.history_limit)
        errors = no_change = dead_blocks = waits = 0
        tracker = loop_guards.StateLoopTracker(
            same_screen_threshold=self._guards.same_screen_threshold
        )
        voice_waited, first_input = False, True
        scenes = events.SceneUpdates(self._on_event)
        system, clock = build_system_prompt(self._profile), asyncio.get_running_loop().time
        on_milestone = partial(self._emit_milestone, goal)
        if cont is not None and self._advisor is not None:
            if await self._sync_pause(control, next_producer, budget):
                return None
            if out := await self._advise(goal, cont, history, tracker, control, trigger="start"):
                return out

        while (cont.milestones_done < goal.max_steps) if cont else (self._steps < goal.max_steps):
            if await self._sync_pause(control, next_producer, budget):
                return None
            deadline = budget.when()
            assert deadline is not None
            if clock() >= deadline:
                return None
            terminal: GoalCompleted | GoalStuck | None = None
            is_rescue, number = False, self._last_frame
            if (
                cont and self._pending_rescue is None
                and cont.milestone_steps >= cont.per_milestone_steps
            ):  # fmt: skip
                terminal = self._stuck(goal, "max_steps_exceeded", "milestone steps exhausted")
            else:
                step, start = self._steps + 1, perf_counter()
                prompt_step = cont.milestone_steps + 1 if cont else step
                prompt_goal = cont.prompt_goal(goal) if cont else goal
                action, status, ratio, number = "none", "interrupted", None, None
                attrs: dict[str, object] = {}
                change_level = expected_effect = summary = ""
                try:
                    try:
                        acquired = await self._acquire_step(
                            goal, prompt_goal, step, prompt_step, history, system, control
                        )
                    except (vision.VlmError, skills.ProposalError) as exc:
                        number = self._last_frame
                        assert number is not None
                        errors += 1
                        if cont:
                            cont.milestone_steps += 1
                        status, detail, record_hist = events.format_step_error(exc)
                        if status == "proposal_error":
                            attrs["error_detail"] = detail
                        rec = events.ActionRecord(step, number, "", "none", detail, status)
                        loop_guards.record_step_entry(
                            history, self._on_step, self._progress, prompt_goal, prompt_step,
                            rec, append=record_hist,
                        )  # fmt: skip
                        if errors >= self._config.max_vlm_errors:
                            terminal = self._stuck(goal, status, detail)
                            if cont is None:
                                return terminal
                        else:
                            continue
                    else:
                        if acquired is None:
                            status = "paused"
                            continue
                        if isinstance(acquired, GoalStuck):
                            status = acquired.reason
                            return acquired
                        frame, sig, transform, decision, is_rescue = acquired
                        number = frame.frame_number
                        if is_rescue:
                            attrs["advisor_rescue"] = True
                        else:
                            errors = 0
                            if cont and not isinstance(decision.proposal, skills.WaitProposal):
                                cont.milestone_steps += 1
                            if decision.ignored_keys:
                                attrs["ignored_keys"] = list(decision.ignored_keys)
                            scenes.observe(goal.goal_id, decision, step, number)
                            self._guards.review_click(self._pending, decision.prev_succeeded)
                        if (
                            self._executor.control_released
                            or control.cancelled
                            or clock() >= deadline
                        ):
                            return None
                        self._pending, proposal = None, decision.proposal
                        if isinstance(proposal, skills.AskDecisionProposal):
                            action = "decision"
                            if self._on_event is None:
                                status = "decision_unavailable"
                                return self._stuck(goal, status, proposal.question)
                            async with self._hold(control, next_producer, budget):
                                if self._executor.control_released or control.cancelled:
                                    return None
                                self._progress(
                                    prompt_goal, prompt_step, "decision_wait",
                                    summary=proposal.question,
                                )  # fmt: skip
                                summary = await control.ask_decision(
                                    goal.goal_id, proposal.question, proposal.options,
                                    proposal.reason, self._on_event,
                                )  # fmt: skip
                            if self._executor.control_released or control.cancelled:
                                return None
                            no_change, status = 0, "resolved"
                        elif isinstance(proposal, skills.DoneProposal):
                            action, status, summary = "done", "done", proposal.evidence
                            terminal = GoalCompleted(goal.goal_id, summary, step, number)
                        elif isinstance(proposal, skills.StopProposal):
                            action, status, summary = "stop", "stop", proposal.reason
                            terminal = self._model_stop = self._stuck(
                                goal, summary, proposal.detail
                            )
                        elif isinstance(proposal, skills.ClickProposal) and (
                            blocked := self._guards.find_dead_click(sig, proposal.nx, proposal.ny)
                        ):
                            action, summary = describe_input(proposal)
                            summary, status = (
                                f"{summary} [dead:{blocked.reason}]",
                                "dead_point_blocked",
                            )
                            dead_blocks += 1
                            if dead_blocks >= 2:
                                terminal = self._stuck(
                                    goal, "dead_point_loop",
                                    f"repeated click on non-interactive {blocked.target}",
                                )  # fmt: skip
                        else:
                            is_wait = isinstance(proposal, skills.WaitProposal)
                            if (
                                not is_rescue and not is_wait and not voice_waited
                                and self._voice is not None and self._voice.busy
                            ):  # fmt: skip
                                on_wait = partial(
                                    self._progress, prompt_goal, prompt_step, "voice_wait"
                                )
                                rel_sig = self._executor.release_signal()
                                expired = await loop_guards.wait_voice_turn(
                                    control.wait_voice, self._voice, rel_sig,
                                    max_wait_s=self._config.max_voice_wait_s,
                                    deadline=deadline, on_wait=on_wait,
                                )  # fmt: skip
                                voice_waited = True
                                if self._executor.control_released or control.cancelled or expired:
                                    return None
                                self._steps = step - 1
                                if cont:
                                    cont.milestone_steps -= 1
                                status = "paused" if control.paused else "voice_wait"
                                continue
                            if not is_wait:
                                voice_waited, waits = False, 0
                            on_act = partial(self._progress, prompt_goal, prompt_step, "acting")
                            res_step = await loop_guards.run_proposal_step(
                                self._executor, self._guards, tracker, self._frames, sig, proposal,
                                frame, transform, attrs=attrs, on_acting=on_act,
                                no_change=no_change, max_no_change=self._config.max_no_change,
                            )  # fmt: skip
                            action, summary, expected_effect, execution = res_step[:4]
                            self._pending, no_change, stuck_info = res_step[4:]
                            status = execution.status
                            ratio = execution.diff.changed_ratio if execution.diff else None
                            change_level = execution.change_level if status in _EXECUTED else ""
                            if first_input and not is_wait and status in _EXECUTED:
                                self._span(
                                    "game.first_action", goal_start,
                                    status == Status.VERIFIED_CHANGED, goal_id=goal.goal_id,
                                    step=step, action=action, status=str(status),
                                )  # fmt: skip
                                first_input = False
                            if status == Status.CONTROL_RELEASED:
                                assert (rel := execution.release or self._executor.last_release)
                                return ControlReleased(
                                    goal.goal_id, rel.reason, rel.verification, step
                                )
                            if is_wait:
                                waits += 1
                                if cont and waits >= 12 and stuck_info is None:
                                    stuck_info = ("wait_limit", "extended wait without completion")
                            elif cont:
                                cont.milestone_actions += 1
                            if stuck_info is not None:
                                terminal = self._stuck(goal, *stuck_info)
                        if status == "resolved" or change_level == "major":
                            dead_blocks = 0
                        rec = events.ActionRecord(
                            step, number, decision.observation, action, summary, status, ratio,
                            expected_effect=expected_effect, change_level=change_level,
                            prev_succeeded=decision.prev_succeeded,
                        )  # fmt: skip
                        loop_guards.record_step_entry(
                            history, self._on_step, self._progress, prompt_goal, prompt_step, rec
                        )
                finally:
                    dl = budget.when()
                    events.record_step_span(
                        self._telemetry, self._trace, start, step=step, number=number,
                        action=action, status=status, ratio=ratio, attrs=attrs,
                        released=self._executor.control_released,
                        expired=dl is not None and clock() >= dl,
                    )  # fmt: skip

            if terminal is not None and not (is_rescue and isinstance(terminal, GoalStuck)):
                if cont is None:
                    return terminal
                final, adv_req, reset = cont.resolve_terminal(
                    goal, terminal, steps=self._steps, last_frame=number,
                    has_advisor=self._advisor is not None, on_milestone=on_milestone,
                )  # fmt: skip
                if reset:
                    errors = no_change = dead_blocks = waits = 0
                if final is not None:
                    return final
                if adv_req is not None and (
                    out := await self._advise(
                        goal, cont, history, tracker, control,
                        trigger=adv_req[0], stuck_reason=adv_req[1],
                    )
                ):  # fmt: skip
                    return out
        if cont is not None:
            return GoalCompleted(
                goal.goal_id, "milestones completed", self._steps, self._last_frame or 0
            )
        return self._stuck(goal, "max_steps_exceeded", "step budget exhausted")
