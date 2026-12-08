"""Run single-shot or continuous goals across explicitly authorized producer generations."""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from functools import partial
from time import perf_counter

from bellis_common.channel import ChannelError, RpcError
from bellis_common.spoilers import (
    is_story_screen,
    sanitize_mechanic_search_query,
    scrub_search_snippets,
)
from bellis_common.telemetry import JsonlTelemetry, new_trace_id

import bellis_game.perception as vision
import bellis_game.skills as skills
from bellis_game.io import RingFrame
from bellis_game.io.protocol import Producer

from . import advisor as adv
from . import driver, events, step_runner
from . import guards as loop_guards
from .events import ControlReleased, GoalCompleted, GoalSet, GoalStuck, LoopOutcome
from .mode_router import ModeRouter
from .troubleshooter import Troubleshooter


class FastLoop:
    def __init__(
        self,
        core: events.LoopCore,
        frames: skills.FrameReader,
        vlm: events.VisionModel,
        executor: skills.ActionExecutor,
        profile: vision.GameProfile,
        producer: Producer,
        *,
        advisor: events.VisionModel | None = None,
        config: events.LoopConfig | None = None,
        searcher: adv.SearchClient | None = None,
        notebook: adv.SessionNotebook | None = None,
        telemetry: JsonlTelemetry | None = None,
        voice: events.VoiceMonitor | None = None,
        ocr: vision.OcrEngine | None = None,
        guards: loop_guards.SessionGuards | None = None,
        troubleshooter: Troubleshooter | None = None,
        mode_router: ModeRouter | None = None,
        on_step: Callable[[events.ActionRecord], None] | None = None,
        on_event: Callable[[events.DecisionEvent], None] | None = None,
        on_progress: Callable[[events.StepProgress], None] | None = None,
        per_milestone_steps: int = 10,
        max_consecutive_stuck: int = 3,
    ) -> None:
        self._core = core
        self._advisor = advisor
        self._searcher = searcher
        self._profile = profile
        self._producer = producer
        cfg = config or events.LoopConfig()
        self._config = cfg
        g = guards if guards is not None else loop_guards.SessionGuards()
        ts = troubleshooter or Troubleshooter(same_screen_threshold=g.same_screen_threshold)
        self._ctx = driver.StepContext(
            vlm=vlm,
            profile=profile,
            frames=frames,
            executor=executor,
            config=cfg,
            guards=g,
            troubleshooter=ts,
            voice=voice,
            ocr=ocr,
            telemetry=telemetry,
            on_step=on_step,
            on_event=on_event,
            on_progress=on_progress,
            mode_router=mode_router,
        )
        self._per_milestone_steps = max(4, per_milestone_steps)
        self._max_consecutive_stuck = max(1, max_consecutive_stuck)
        self._notebook = notebook
        self._heartbeat: asyncio.Task[None] | None = None
        self._work: asyncio.Task[LoopOutcome | None] | None = None
        self._cleanup: asyncio.Task[None] | None = None
        self._model_stop: GoalStuck | None = None

    @property
    def notebook(self) -> adv.SessionNotebook | None:
        return self._notebook

    @property
    def mode_router(self) -> ModeRouter:
        return self._ctx.mode_router

    @property
    def last_captured_frame(self) -> RingFrame | None:
        return self._ctx.last_frame_obj

    def update_hints(
        self,
        hints: Sequence[str] = (),
        avoid: Sequence[str] = (),
        *,
        scoped_mode_id: str = "",
        scoped_anchor: str = "",
    ) -> bool:
        if self._notebook is None:
            return False
        self._notebook.add_constraints(hints, avoid)
        if scoped_mode_id and scoped_anchor:
            self._ctx.mode_router.record_scoped_hints(scoped_mode_id, scoped_anchor, hints, avoid)
        return True

    async def _beat(self) -> None:
        seq = 0
        while True:
            seq += 1
            with suppress(ChannelError):
                self._core.send_heartbeat(self._producer, seq)
            await asyncio.sleep(self._ctx.config.heartbeat_interval_s)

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
        if self._ctx.telemetry is not None:
            self._ctx.telemetry.record_elapsed(name, start, self._ctx.trace_id, ok=ok, **attrs)

    def _emit_agenda(self, goal: GoalSet, cont: adv.ContinuousState) -> None:
        s, o = cont.notebook.wire_payload()
        if s or o:
            self._ctx.progress(
                goal, cont.milestones_done, "advising", action="agenda", summary=s, observation=o
            )

    async def run_goal(
        self,
        goal: GoalSet,
        *,
        control: events.LoopControl | None = None,
        next_producer: Callable[[], Producer] | None = None,
    ) -> LoopOutcome:
        if self._work is not None or self._cleanup is not None:
            raise RuntimeError("this producer generation has already been used")
        start = perf_counter()
        self._ctx.trace_id = goal.trace_id or new_trace_id()
        control = control or events.LoopControl()
        if goal.continuous:
            if self._notebook is None:
                agenda = self._profile.agenda if goal.autonomous else ()
                self._notebook = adv.SessionNotebook.from_goal(goal, agenda=agenda)
            else:
                self._notebook.add_constraints(goal.hints, goal.avoid)
        cancelled = asyncio.create_task(control.cancel_event.wait())
        signal = self._ctx.executor.release_signal()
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
                raw_rel = self._ctx.executor.last_release or signal.result()
                rel = await self._ctx.executor.wait_release_final(raw_rel)
                outcome = ControlReleased(
                    goal.goal_id, rel.reason, rel.verification, self._ctx.steps
                )
            elif control.cancelled:
                outcome = self._ctx.stuck(goal, "cancelled", control.cancel_reason)
            else:
                result = self._work.result() if self._work.done() else None
                outcome = result or self._ctx.stuck(goal, "goal_timeout", "goal deadline elapsed")
        except Exception as exc:
            error_name = type(exc).__name__
            raise
        finally:
            cancelled.cancel()
            await self.quiesce()
            await asyncio.gather(cancelled, return_exceptions=True)
            if outcome is None and error_name is not None:
                self._span(
                    "loop.goal",
                    start,
                    False,
                    outcome="Error",
                    steps=self._ctx.steps,
                    reason=error_name,
                )
        assert outcome is not None
        reason = outcome.reason if isinstance(outcome, (GoalStuck, ControlReleased)) else "done"
        self._span(
            "loop.goal",
            start,
            isinstance(outcome, GoalCompleted),
            outcome=type(outcome).__name__,
            steps=outcome.steps_taken,
            reason="model_stop" if outcome is self._model_stop else reason,
        )
        return outcome

    @asynccontextmanager
    async def _hold(
        self,
        control: events.LoopControl,
        advance: Callable[[], Producer] | None,
        budget: asyncio.Timeout,
    ) -> AsyncGenerator[None]:
        clock, deadline = asyncio.get_running_loop().time, budget.when()
        remaining = None if deadline is None else deadline - clock()
        budget.reschedule(None)
        self._ctx.executor.begin_pause()
        await self._revoke()
        yield
        while not self._ctx.aborted(control) and control.take_pause():
            await control.resumed_event.wait()
        if self._ctx.aborted(control):
            return
        old = self._producer
        self._producer = advance() if advance else Producer(old.id, old.generation + 1)
        self._ctx.executor.switch_producer(self._producer)
        if remaining is not None:
            budget.reschedule(clock() + remaining)
        self._heartbeat = asyncio.create_task(self._beat())

    async def _sync_pause(
        self,
        control: events.LoopControl,
        next_producer: Callable[[], Producer] | None,
        budget: asyncio.Timeout,
    ) -> bool:
        if control.take_pause():
            async with self._hold(control, next_producer, budget):
                pass
        return self._ctx.aborted(control)

    async def _advise(
        self,
        goal: GoalSet,
        cont: adv.ContinuousState,
        history: deque[events.ActionRecord],
        tracker: loop_guards.StateLoopTracker,
        control: events.LoopControl,
        *,
        trigger: str,
        stuck_reason: str = "",
    ) -> LoopOutcome | None:
        self._ctx.pending_rescue = None
        if self._advisor is None or self._ctx.aborted(control):
            return None
        if (frame := await step_runner.fresh_frame(self._ctx.frames, self._ctx.config)) is None:
            return None
        self._ctx.last_frame_obj = frame
        self._ctx.last_frame, adv_sig = frame.frame_number, vision.frame_signature(frame)
        if self._ctx.ocr is not None:
            headers = await asyncio.to_thread(vision.extract_header_anchors, self._ctx.ocr, frame)
            if headers:
                m_changed = self._ctx.mode_router.observe_texts(headers, cont.notebook)
                self._ctx.emit_mode_if_changed(goal.goal_id, m_changed)
        adv_prog = partial(self._ctx.progress, goal, cont.milestones_done, "advising")
        adv_prog(action="advisor", summary=f"会诊（{trigger}）")
        in_story = is_story_screen(self._ctx.last_screen_kind)
        if not in_story and self._ctx.ocr is not None:
            diag = await asyncio.to_thread(vision.extract_dialogue_scene, self._ctx.ocr, frame)
            if diag is not None and not diag.is_tutorial:
                in_story = True
        coro = adv.run_advisor_turn(
            self._advisor,
            self._profile,
            frame,
            adv_sig,
            goal,
            cont,
            list(history),
            trigger=trigger,
            stuck_reason=stuck_reason,
            dead_points=self._ctx.guards.prompt_dead_points(adv_sig),
            markers=self._ctx.guards.markers_for(adv_sig, self._ctx.pending),
            steps=self._ctx.steps,
            trace_id=self._ctx.trace_id,
            telemetry=self._ctx.telemetry,
            on_plan=lambda s, o: adv_prog(action="plan", summary=s, observation=o),
            on_agenda=lambda s, o: adv_prog(action="agenda", summary=s, observation=o),
            searcher=self._searcher,
            on_search=lambda q: adv_prog(action="search", summary=f"搜索：{q[:40]}"),
            search_allowed=not in_story,
            query_sanitizer=lambda q: sanitize_mechanic_search_query(q, in_story=in_story),
            snippet_scrubber=scrub_search_snippets,
            mode_prompt=self._ctx.mode_router.mode_prompt,
            on_hypothesis=(
                self._ctx.mode_router.record_hypothesis
                if trigger in ("stuck", "need_advisor")
                else None
            ),
        )
        if (result := await control.until_pause(coro)) is None:
            return None
        out, rescue, replanned = result
        if replanned:
            tracker.clear()
            self._ctx.troubleshooter.clear()
        if (
            rescue is not None
            and self._ctx.guards.find_dead_proposal(adv_sig, rescue.proposal) is None
        ):
            self._ctx.pending_rescue = (frame, adv_sig, rescue)
        return out

    async def _drive(
        self,
        goal: GoalSet,
        control: events.LoopControl,
        next_producer: Callable[[], Producer] | None,
        budget: asyncio.Timeout,
        goal_start: float,
    ) -> LoopOutcome | None:
        cont = (
            adv.ContinuousState(
                self._notebook, self._per_milestone_steps, self._max_consecutive_stuck
            )
            if self._notebook is not None
            else None
        )
        history: deque[events.ActionRecord] = deque(maxlen=self._ctx.config.history_limit)
        st = step_runner.LoopCounters()
        tracker = loop_guards.StateLoopTracker(
            same_screen_threshold=self._ctx.guards.same_screen_threshold
        )
        gid, scenes = goal.goal_id, events.SceneUpdates(self._ctx.on_event)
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

        while cont.can_continue(goal) if cont else (self._ctx.steps < goal.max_steps):
            if await self._sync_pause(control, next_producer, budget):
                return None
            if (deadline := budget.when()) is not None and clock() >= deadline:
                return None
            terminal: GoalCompleted | GoalStuck | None = None
            is_rescue, number, phase_changed = False, self._ctx.last_frame, False
            if (
                cont
                and self._ctx.pending_rescue is None
                and cont.milestone_steps >= cont.per_milestone_steps
            ):
                terminal = self._ctx.stuck(goal, "max_steps_exceeded", "milestone steps exhausted")
            else:
                turn = await driver.run_single_step(
                    self._ctx,
                    goal=goal,
                    cont=cont,
                    notebook=self._notebook,
                    history=history,
                    st=st,
                    tracker=tracker,
                    scenes=scenes,
                    system=system,
                    control=control,
                    hold_fn=lambda: self._hold(control, next_producer, budget),
                    budget=budget,
                    deadline=deadline,
                    clock=clock,
                    goal_start=goal_start,
                )
                if turn.kind == "abort":
                    return None
                if turn.kind == "terminal":
                    return turn.outcome
                if turn.kind == "retry":
                    continue
                terminal = turn.terminal
                is_rescue = turn.is_rescue
                number = turn.frame_number
                phase_changed = turn.phase_changed
                if turn.is_model_stop and isinstance(terminal, GoalStuck):
                    self._model_stop = terminal

            if out := await self._post_step_advise(
                goal,
                cont,
                terminal,
                phase_changed=phase_changed,
                is_rescue=is_rescue,
                number=number,
                st=st,
                history=history,
                tracker=tracker,
                control=control,
            ):
                return out
        if cont is not None:
            return GoalCompleted(
                gid, "milestones completed", self._ctx.steps, self._ctx.last_frame or 0
            )
        return self._ctx.stuck(goal, "max_steps_exceeded", "step budget exhausted")

    async def _post_step_advise(
        self,
        goal: GoalSet,
        cont: adv.ContinuousState | None,
        terminal: GoalCompleted | GoalStuck | None,
        *,
        phase_changed: bool,
        is_rescue: bool,
        number: int | None,
        st: step_runner.LoopCounters,
        history: deque[events.ActionRecord],
        tracker: loop_guards.StateLoopTracker,
        control: events.LoopControl,
    ) -> LoopOutcome | None:
        if terminal is None:
            if phase_changed and cont is not None and self._advisor:
                return await self._advise(
                    goal, cont, history, tracker, control, trigger="phase_change"
                )
            return None
        if is_rescue and isinstance(terminal, GoalStuck):
            return None
        if isinstance(terminal, GoalCompleted):
            if (cont is None and self._ctx.steps > 0) or (cont and cont.milestone_actions > 0):
                self._ctx.settle_lessons(goal.goal_id, verified=True)
        elif terminal.reason != "cancelled":
            self._ctx.settle_lessons(goal.goal_id, verified=False)
        if cont is None:
            return terminal
        final, adv_req, reset = cont.resolve_terminal(
            goal,
            terminal,
            steps=self._ctx.steps,
            last_frame=number,
            has_advisor=self._advisor is not None,
            on_milestone=lambda n, s: self._ctx.progress(
                goal, n, "step_done", action="milestone", status="done", summary=s
            ),
        )
        if reset:
            st.reset_for_replan()
        if final is not None or adv_req is None:
            return final
        if adv_req[0] == "next_activity":
            self._emit_agenda(goal, cont)
        return await self._advise(
            goal, cont, history, tracker, control, trigger=adv_req[0], stuck_reason=adv_req[1]
        )
