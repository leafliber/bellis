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

from . import advisor as adv
from . import events, step_runner
from . import guards as loop_guards
from .events import ControlReleased, GoalCompleted, GoalSet, GoalStuck, LoopOutcome

type _ReadyStep = tuple[RingFrame, bytes, vision.FrameTransform, skills.AgentDecision, bool]
type _PendingRescue = tuple[RingFrame, bytes, skills.AgentDecision]
_NON_INPUT = (skills.AskDecisionProposal, skills.DoneProposal, skills.StopProposal)


class FastLoop:
    def __init__(
        self, core: events.LoopCore, frames: skills.FrameReader, vlm: events.VisionModel,
        executor: skills.ActionExecutor, profile: vision.GameProfile, producer: Producer, *,
        advisor: events.VisionModel | None = None, config: events.LoopConfig | None = None,
        searcher: adv.SearchClient | None = None, notebook: adv.SessionNotebook | None = None,
        telemetry: JsonlTelemetry | None = None, voice: events.VoiceMonitor | None = None,
        guards: loop_guards.SessionGuards | None = None,
        on_step: Callable[[events.ActionRecord], None] | None = None,
        on_event: Callable[[events.DecisionEvent], None] | None = None,
        on_progress: Callable[[events.StepProgress], None] | None = None,
        per_milestone_steps: int = 10, max_consecutive_stuck: int = 3,
    ) -> None:  # fmt: skip
        self._core, self._frames, self._vlm, self._advisor = core, frames, vlm, advisor
        self._searcher, self._executor, self._profile = searcher, executor, profile
        self._producer, self._config, self._voice = producer, config or events.LoopConfig(), voice
        self._guards = guards if guards is not None else loop_guards.SessionGuards()
        self._pending: loop_guards.PendingInput | None = None
        self._pending_rescue: _PendingRescue | None = None
        self._on_event, self._on_progress = on_event, on_progress
        self._telemetry, self._on_step = telemetry, on_step
        self._per_milestone_steps = max(4, per_milestone_steps)
        self._max_consecutive_stuck = max(1, max_consecutive_stuck)
        self._notebook: adv.SessionNotebook | None = notebook
        self._heartbeat: asyncio.Task[None] | None = None
        self._work: asyncio.Task[LoopOutcome | None] | None = None
        self._cleanup: asyncio.Task[None] | None = None
        self._model_stop: GoalStuck | None = None
        self._steps: int = 0
        self._last_frame: int | None = None

    @property
    def notebook(self) -> adv.SessionNotebook | None:
        return self._notebook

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

    def _aborted(self, control: events.LoopControl) -> bool:
        return self._executor.control_released or control.cancelled

    def _progress(self, goal: GoalSet, step: int, phase: str, **kw: str) -> None:
        events.emit_progress(self._on_progress, goal, step, phase, **kw)

    def _emit_agenda(self, goal: GoalSet, cont: adv.ContinuousState) -> None:
        s, o = cont.notebook.wire_payload()
        if s or o:
            d = cont.milestones_done
            self._progress(goal, d, "advising", action="agenda", summary=s, observation=o)

    async def run_goal(
        self, goal: GoalSet, *, control: events.LoopControl | None = None,
        next_producer: Callable[[], Producer] | None = None,
    ) -> LoopOutcome:  # fmt: skip
        if self._work is not None or self._cleanup is not None:
            raise RuntimeError("this producer generation has already been used")
        start, self._trace = perf_counter(), goal.trace_id or new_trace_id()
        control = control or events.LoopControl()
        if goal.continuous:
            if self._notebook is None:
                agenda = self._profile.agenda if goal.autonomous else ()
                self._notebook = adv.SessionNotebook.from_goal(goal, agenda=agenda)
            else:
                self._notebook.add_constraints(goal.hints, goal.avoid)
        cancelled = asyncio.create_task(control.cancel_event.wait())
        signal = self._executor.release_signal()
        budget = asyncio.timeout(None if goal.autonomous else goal.timeout_s)
        outcome: LoopOutcome | None = None
        error_name: str | None = None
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
                raw_rel = self._executor.last_release or signal.result()
                rel = await self._executor.wait_release_final(raw_rel)
                outcome = ControlReleased(goal.goal_id, rel.reason, rel.verification, self._steps)
            elif control.cancelled:
                outcome = self._stuck(goal, "cancelled", control.cancel_reason)
            else:
                result = self._work.result() if self._work.done() else None
                outcome = result or self._stuck(goal, "goal_timeout", "goal deadline elapsed")
        except Exception as exc:
            error_name = type(exc).__name__
            raise
        finally:
            cancelled.cancel()
            await self.quiesce()
            await asyncio.gather(cancelled, return_exceptions=True)
            if outcome is None and error_name is not None:
                self._span(
                    "loop.goal", start, False, outcome="Error", steps=self._steps, reason=error_name
                )  # fmt: skip
        assert outcome is not None
        reason = outcome.reason if isinstance(outcome, (GoalStuck, ControlReleased)) else "done"
        self._span(
            "loop.goal", start, isinstance(outcome, GoalCompleted),
            outcome=type(outcome).__name__, steps=outcome.steps_taken,
            reason="model_stop" if outcome is self._model_stop else reason,
        )  # fmt: skip
        return outcome

    @asynccontextmanager
    async def _hold(
        self, control: events.LoopControl, advance: Callable[[], Producer] | None,
        budget: asyncio.Timeout,
    ) -> AsyncGenerator[None]:  # fmt: skip
        clock, deadline = asyncio.get_running_loop().time, budget.when()
        remaining = None if deadline is None else deadline - clock()
        budget.reschedule(None)
        self._executor.begin_pause()
        await self._revoke()
        yield
        while not self._aborted(control) and control.take_pause():
            await control.resumed_event.wait()
        if self._aborted(control):
            return
        old = self._producer
        self._producer = advance() if advance else Producer(old.id, old.generation + 1)
        self._executor.switch_producer(self._producer)
        if remaining is not None:
            budget.reschedule(clock() + remaining)
        self._heartbeat = asyncio.create_task(self._beat())

    async def _sync_pause(
        self, control: events.LoopControl, next_producer: Callable[[], Producer] | None,
        budget: asyncio.Timeout,
    ) -> bool:  # fmt: skip
        if control.take_pause():
            async with self._hold(control, next_producer, budget):
                pass
        return self._aborted(control)

    async def _advise(
        self, goal: GoalSet, cont: adv.ContinuousState, history: deque[events.ActionRecord],
        tracker: loop_guards.StateLoopTracker, control: events.LoopControl, *,
        trigger: str, stuck_reason: str = "",
    ) -> LoopOutcome | None:  # fmt: skip
        self._pending_rescue = None
        if self._advisor is None or self._aborted(control):
            return None
        if (frame := await step_runner.fresh_frame(self._frames, self._config)) is None:
            return None
        self._last_frame, adv_sig = frame.frame_number, vision.frame_signature(frame)
        adv_prog = partial(self._progress, goal, cont.milestones_done, "advising")
        adv_prog(action="advisor", summary=f"会诊（{trigger}）")
        coro = adv.run_advisor_turn(
            self._advisor, self._profile, frame, adv_sig, goal, cont, list(history),
            trigger=trigger, stuck_reason=stuck_reason,
            dead_points=self._guards.prompt_dead_points(adv_sig),
            markers=self._guards.markers_for(adv_sig, self._pending),
            steps=self._steps, trace_id=self._trace, telemetry=self._telemetry,
            on_plan=lambda s, o: adv_prog(action="plan", summary=s, observation=o),
            on_agenda=lambda s, o: adv_prog(action="agenda", summary=s, observation=o),
            searcher=self._searcher,
            on_search=lambda q: adv_prog(action="search", summary=f"搜索：{q[:40]}"),
        )  # fmt: skip
        if (result := await control.until_pause(coro)) is None:
            return None
        out, rescue, replanned = result
        if replanned:
            tracker.clear()
        if rescue is not None and self._guards.find_dead_proposal(adv_sig, rescue.proposal) is None:
            self._pending_rescue = (frame, adv_sig, rescue)
        return out

    async def _acquire_step(
        self, goal: GoalSet, prompt_goal: GoalSet, step: int, prompt_step: int,
        history: deque[events.ActionRecord], system: str, control: events.LoopControl,
    ) -> _ReadyStep | GoalStuck | None:  # fmt: skip
        pending, self._pending_rescue = self._pending_rescue, None
        if (
            pending is not None
            and (live := await step_runner.fresh_frame(self._frames, self._config)) is not None
            and (checked := adv.rescue_frame_transform(pending[0], pending[1], live)) is not None
        ):
            self._steps, self._last_frame = step, live.frame_number
            return live, checked[0], checked[1], pending[2], True
        self._progress(prompt_goal, prompt_step, "thinking")

        def mark_frame(f: RingFrame) -> None:
            self._steps, self._last_frame = step, f.frame_number

        ctx = self._notebook.to_prompt_dict(omit_active=True) if self._notebook else None
        obs_coro = step_runner.observe_step_with_guards(
            self._vlm, self._profile, self._frames, self._config, self._guards, self._pending,
            prompt_goal, step_index=prompt_step, history=list(history), system_prompt=system,
            on_frame=mark_frame, session_context=ctx, trace_id=self._trace,
        )  # fmt: skip
        res = await control.until_pause(obs_coro)
        if control.paused:
            self._steps = step - 1
            return None
        if res is None:
            return self._stuck(goal, "no_fresh_frame", "no fresh capture")
        return (*res, False)

    async def _drive(
        self, goal: GoalSet, control: events.LoopControl,
        next_producer: Callable[[], Producer] | None,
        budget: asyncio.Timeout, goal_start: float,
    ) -> LoopOutcome | None:  # fmt: skip
        cont = (
            adv.ContinuousState(
                self._notebook, self._per_milestone_steps, self._max_consecutive_stuck
            )
            if self._notebook is not None else None
        )  # fmt: skip
        history: deque[events.ActionRecord] = deque(maxlen=self._config.history_limit)
        st = step_runner.LoopCounters()
        tracker = loop_guards.StateLoopTracker(
            same_screen_threshold=self._guards.same_screen_threshold
        )
        gid, scenes = goal.goal_id, events.SceneUpdates(self._on_event)
        system, clock = events.build_system_prompt(self._profile), asyncio.get_running_loop().time

        if cont is not None:
            self._emit_agenda(goal, cont)
            if (
                self._advisor
                and not cont.notebook.plan
                and not (cont.notebook.autonomous and cont.notebook.agenda)
            ):
                if await self._sync_pause(control, next_producer, budget):
                    return None
                if out := await self._advise(
                    goal, cont, history, tracker, control, trigger="start"
                ):
                    return out

        while cont.can_continue(goal) if cont else (self._steps < goal.max_steps):
            if await self._sync_pause(control, next_producer, budget):
                return None
            if (deadline := budget.when()) is not None and clock() >= deadline:
                return None
            terminal: GoalCompleted | GoalStuck | None = None
            is_rescue, number, phase_changed = False, self._last_frame, False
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
                        assert (number := self._last_frame) is not None
                        if cont:
                            cont.milestone_steps += 1
                        status, detail, exceeded = step_runner.handle_step_error(
                            exc, st, step=step, number=number, attrs=attrs, history=history,
                            on_step=self._on_step, progress_fn=self._progress,
                            prompt_goal=prompt_goal, prompt_step=prompt_step,
                            max_vlm_errors=self._config.max_vlm_errors,
                        )  # fmt: skip
                        if not exceeded:
                            continue
                        terminal = self._stuck(goal, status, detail)
                        if cont is None:
                            return terminal
                    else:
                        if acquired is None:
                            status = "paused"
                            continue
                        if isinstance(acquired, GoalStuck):
                            status = acquired.reason
                            return acquired
                        frame, sig, transform, decision, is_rescue = acquired
                        number = frame.frame_number
                        step_runner.on_decision_received(
                            decision, is_rescue=is_rescue, goal_id=gid, step=step,
                            frame_number=number, st=st, guards=self._guards, pending=self._pending,
                            scenes=scenes, attrs=attrs,
                            on_milestone_step=(
                                (lambda: setattr(cont, "milestone_steps", cont.milestone_steps + 1))
                                if cont else None
                            ),
                        )  # fmt: skip
                        if self._aborted(control) or (deadline is not None and clock() >= deadline):
                            return None
                        self._pending, proposal = None, decision.proposal
                        if isinstance(proposal, skills.AskDecisionProposal):
                            action = "decision"
                            if self._on_event is None:
                                status = "decision_unavailable"
                                return self._stuck(goal, status, proposal.question)
                            async with self._hold(control, next_producer, budget):
                                if self._aborted(control):
                                    return None
                                self._progress(
                                    prompt_goal, prompt_step, "decision_wait",
                                    summary=proposal.question,
                                )  # fmt: skip
                                summary = await control.ask_decision(
                                    gid, proposal.question, proposal.options,
                                    proposal.reason, self._on_event,
                                )  # fmt: skip
                            if self._aborted(control):
                                return None
                            st.no_change, status = 0, "resolved"
                        elif non_in := step_runner.resolve_non_input(
                            self._guards, sig, proposal, st, goal_id=gid, step=step,
                            frame_number=number,
                        ):  # fmt: skip
                            action, summary, status, terminal, is_stop = non_in
                            if is_stop and isinstance(terminal, GoalStuck):
                                self._model_stop = terminal
                        else:
                            assert not isinstance(proposal, _NON_INPUT)
                            r = await step_runner.execute_input_step(
                                self._executor, self._guards, tracker, self._frames, st, proposal,
                                frame, sig, transform, goal_id=gid, step=step, is_rescue=is_rescue,
                                continuous=cont is not None, screen_kind=decision.screen_kind,
                                voice=self._voice, control=control, cfg=self._config,
                                deadline=deadline, attrs=attrs,
                                on_progress=partial(self._progress, prompt_goal, prompt_step),
                            )  # fmt: skip
                            if r.kind == "abort":
                                return None
                            if r.kind == "voice_wait":
                                self._steps = step - 1
                                if cont:
                                    cont.milestone_steps -= 1
                                status = r.status
                                continue
                            action, summary, status = r.action, r.summary, r.status
                            if r.kind == "released":
                                assert r.released is not None
                                return r.released
                            self._pending = r.pending
                            if not isinstance(proposal, skills.WaitProposal) and cont:
                                cont.milestone_actions += 1
                            if r.emit_first:
                                self._span(
                                    "game.first_action", goal_start,
                                    status == Status.VERIFIED_CHANGED, goal_id=gid, step=step,
                                    action=action, status=str(status),
                                )  # fmt: skip
                            expected_effect, ratio, change_level, phase_changed = (
                                r.expected_effect, r.ratio, r.change_level, r.phase_changed
                            )  # fmt: skip
                            if r.stuck_info is not None:
                                terminal = self._stuck(goal, *r.stuck_info)
                        if status == "resolved" or change_level == "major":
                            st.dead_blocks = 0
                        step_runner.record_step_entry(
                            history, self._on_step, self._progress, prompt_goal, prompt_step,
                            events.ActionRecord(
                                step, number, decision.observation, action, summary, status, ratio,
                                expected_effect=expected_effect, change_level=change_level,
                                prev_succeeded=decision.prev_succeeded,
                            ),
                        )  # fmt: skip
                finally:
                    dl = budget.when()
                    events.record_step_span(
                        self._telemetry, self._trace, start, step=step, number=number,
                        action=action, status=status, ratio=ratio, attrs=attrs,
                        released=self._executor.control_released,
                        expired=dl is not None and clock() >= dl,
                    )  # fmt: skip

            if out := await self._post_step_advise(
                goal, cont, terminal, phase_changed=phase_changed, is_rescue=is_rescue,
                number=number, st=st, history=history, tracker=tracker, control=control,
            ):  # fmt: skip
                return out
        if cont is not None:
            return GoalCompleted(gid, "milestones completed", self._steps, self._last_frame or 0)
        return self._stuck(goal, "max_steps_exceeded", "step budget exhausted")

    async def _post_step_advise(
        self, goal: GoalSet, cont: adv.ContinuousState | None,
        terminal: GoalCompleted | GoalStuck | None, *, phase_changed: bool, is_rescue: bool,
        number: int | None, st: step_runner.LoopCounters, history: deque[events.ActionRecord],
        tracker: loop_guards.StateLoopTracker, control: events.LoopControl,
    ) -> LoopOutcome | None:  # fmt: skip
        if terminal is None:
            if phase_changed and cont is not None and self._advisor:
                return await self._advise(
                    goal, cont, history, tracker, control, trigger="phase_change"
                )
            return None
        if is_rescue and isinstance(terminal, GoalStuck):
            return None
        if cont is None:
            return terminal
        final, adv_req, reset = cont.resolve_terminal(
            goal, terminal, steps=self._steps, last_frame=number,
            has_advisor=self._advisor is not None,
            on_milestone=lambda n, s: self._progress(
                goal, n, "step_done", action="milestone", status="done", summary=s
            ),
        )  # fmt: skip
        if reset:
            st.reset_for_replan()
        if final is not None or adv_req is None:
            return final
        if adv_req[0] == "next_activity":
            self._emit_agenda(goal, cont)
        return await self._advise(
            goal, cont, history, tracker, control, trigger=adv_req[0], stuck_reason=adv_req[1]
        )
