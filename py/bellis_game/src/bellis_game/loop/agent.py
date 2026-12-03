"""Run a bounded goal across explicitly authorized producer generations."""

import asyncio
from collections import deque
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from time import perf_counter
from typing import Protocol
from uuid import uuid4

from bellis_common.channel import ChannelError, RpcError
from bellis_common.telemetry import JsonlTelemetry, new_trace_id

import bellis_game.perception as vision
import bellis_game.skills as skills
from bellis_game.io import FrameRingTornError, RingFrame, frame_age_ns
from bellis_game.io.protocol import Producer, ProducerRevokeResult
from bellis_game.skills import ExecutionStatus as Status
from bellis_game.skills.actions import describe_input

from . import events
from . import guards as loop_guards
from .events import (
    ActionRecord,
    ControlReleased,
    GoalCompleted,
    GoalSet,
    GoalStuck,
    LoopOutcome,
)
from .events import LoopConfig as LoopConfig
from .events import LoopControl as LoopControl
from .events import VoiceMonitor as VoiceMonitor
from .events import build_system_prompt as build_system_prompt
from .events import build_user_prompt as build_user_prompt

_EXECUTED = (Status.VERIFIED_CHANGED, Status.NO_VISUAL_CHANGE, Status.NO_NEW_FRAME)
type _Observed = tuple[RingFrame, bytes, vision.EncodedFrame, vision.VlmJsonResult]


class LoopCore(skills.ActionCore, Protocol):
    def send_heartbeat(self, producer: Producer, seq: int) -> None: ...
    async def revoke_producer(self, generation: int) -> ProducerRevokeResult: ...


class VisionModel(Protocol):
    async def complete_json(
        self, *, system_prompt: str, user_text: str, image: vision.EncodedFrame,
        required_keys: frozenset[str] = ..., allowed_keys: frozenset[str] | None = ...,
        trace_id: str | None = ...,
    ) -> vision.VlmJsonResult: ...  # fmt: skip


class FastLoop:
    def __init__(
        self, core: LoopCore, frames: skills.FrameReader, vlm: VisionModel,
        executor: skills.ActionExecutor, profile: vision.GameProfile, producer: Producer, *,
        config: LoopConfig | None = None, telemetry: JsonlTelemetry | None = None,
        voice: VoiceMonitor | None = None, guards: loop_guards.SessionGuards | None = None,
        on_step: Callable[[ActionRecord], None] | None = None,
        on_event: Callable[[events.DecisionEvent], None] | None = None,
        on_progress: Callable[[events.StepProgress], None] | None = None,
    ) -> None:  # fmt: skip
        self._core, self._frames, self._vlm = core, frames, vlm
        self._executor, self._profile, self._producer = executor, profile, producer
        self._config, self._voice = config or LoopConfig(), voice
        self._guards = guards if guards is not None else loop_guards.SessionGuards()
        self._pending: loop_guards.PendingClick | None = None
        self._on_event, self._on_progress = on_event, on_progress
        self._telemetry, self._on_step = telemetry, on_step
        self._heartbeat: asyncio.Task[None] | None = None
        self._work: asyncio.Task[LoopOutcome | None] | None = None
        self._cleanup: asyncio.Task[None] | None = None
        self._model_stop: GoalStuck | None = None
        self._steps = 0
        self._last_frame: int | None = None

    async def _beat(self) -> None:
        seq = 0
        while True:
            seq += 1
            with suppress(ChannelError):
                self._core.send_heartbeat(self._producer, seq)
            await asyncio.sleep(self._config.heartbeat_interval_s)

    def _cancel_active(self) -> None:
        if self._work:
            self._work.cancel()
        if self._heartbeat:
            self._heartbeat.cancel()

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

    async def close(self) -> None:
        await self.quiesce()

    def _span(self, name: str, start: float, ok: bool, **attrs: object) -> None:
        if self._telemetry is not None:
            self._telemetry.record_elapsed(name, start, self._trace, ok=ok, **attrs)

    def _stuck(self, goal: GoalSet, reason: str, detail: str) -> GoalStuck:
        return GoalStuck(goal.goal_id, reason, detail, self._steps, self._last_frame)

    def _progress(
        self, goal: GoalSet, step: int, phase: str,
        *, action: str = "", summary: str = "", status: str = "", observation: str = "",
    ) -> None:  # fmt: skip
        if self._on_progress is not None:
            ev = events.StepProgress(
                goal.goal_id, step, goal.max_steps, phase,
                action, summary[:120], status, observation[:140],
            )  # fmt: skip
            with suppress(Exception):
                self._on_progress(ev)

    async def run_goal(
        self, goal: GoalSet, *, control: LoopControl | None = None,
        next_producer: Callable[[], Producer] | None = None,
        shared_history: deque[ActionRecord] | None = None,
        session_context: dict[str, object] | None = None,
    ) -> LoopOutcome:  # fmt: skip
        if self._work is not None or self._cleanup is not None:
            raise RuntimeError("this producer generation has already been used")
        start, self._trace = perf_counter(), goal.trace_id or new_trace_id()
        control = control or LoopControl()
        cancelled = asyncio.create_task(control.cancel_event.wait())
        signal, budget = self._executor.release_signal(), asyncio.timeout(goal.timeout_s)
        try:
            if not (control.paused or control.cancelled or signal.done()):
                self._heartbeat = asyncio.create_task(self._beat())
            self._work = asyncio.create_task(
                self._drive(
                    goal, control, next_producer, budget, start, shared_history, session_context
                )
            )
            with suppress(TimeoutError):
                async with budget:
                    await asyncio.wait(
                        (self._work, signal, cancelled), return_when=asyncio.FIRST_COMPLETED
                    )
            if signal.done():
                self._cancel_active()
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
        attrs = dict(
            outcome=type(outcome).__name__, steps=outcome.steps_taken,
            reason="model_stop" if outcome is self._model_stop else reason,
        )  # fmt: skip
        self._span("loop.goal", start, isinstance(outcome, GoalCompleted), **attrs)
        return outcome

    async def _fresh_frame(self) -> RingFrame | None:
        max_age = self._config.max_frame_age_s * 1e9
        with suppress(TimeoutError):
            async with asyncio.timeout(self._config.frame_wait_timeout_s):
                while True:
                    with suppress(FrameRingTornError):
                        frame = self._frames.read_latest()
                        if frame and frame_age_ns(frame.capture_ns) <= max_age:
                            return frame
                    await asyncio.sleep(self._config.frame_poll_interval_s)
        return None

    @asynccontextmanager
    async def _hold(
        self, control: LoopControl, advance: Callable[[], Producer] | None, budget: asyncio.Timeout
    ) -> AsyncGenerator[None]:
        clock = asyncio.get_running_loop().time
        deadline = budget.when()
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
        producer = advance() if advance else Producer(old.id, old.generation + 1)
        self._executor.switch_producer(producer)
        self._producer = producer
        budget.reschedule(clock() + remaining)
        self._heartbeat = asyncio.create_task(self._beat())

    async def _stable_frame(self) -> RingFrame | None:
        frame = await self._fresh_frame()
        if frame is None or vision.detect_transition(frame) is None:
            return frame
        clock = asyncio.get_running_loop().time
        deadline = clock() + self._config.max_transition_wait_s
        prev = frame
        while clock() < deadline:
            await asyncio.sleep(min(0.15, max(0.0, deadline - clock())))
            nxt = await self._fresh_frame()
            if nxt is None:
                return None
            if vision.detect_transition(nxt, prev) is None:
                return nxt
            prev = nxt
        return prev

    async def _observe(
        self, goal: GoalSet, step: int, history: deque[ActionRecord], system: str,
        session_context: dict[str, object] | None = None,
    ) -> _Observed | GoalStuck:  # fmt: skip
        frame = await self._stable_frame()
        if frame is None:
            return self._stuck(goal, "no_fresh_frame", "no fresh capture")
        self._steps, self._last_frame = step, frame.frame_number
        cfg = self._profile.vlm
        sig = vision.frame_signature(frame)
        image = await asyncio.to_thread(
            vision.encode_frame, frame, max_long_edge=cfg.max_long_edge,
            image_format=cfg.image_format, jpeg_quality=cfg.jpeg_quality,
            overlay_grid=self._config.overlay_grid,
            markers=self._guards.markers_for(sig, self._pending),
        )  # fmt: skip
        thousand = not self._config.overlay_grid
        prompt = build_user_prompt(
            goal, frame_width=frame.width, frame_height=frame.height,
            step_index=step, history=list(history),
            dead_points=self._guards.prompt_dead_points(sig, thousand_scale=thousand),
            last_click=self._pending.to_prompt_dict(thousand_scale=thousand)
            if self._pending
            else None,
            session_context=session_context,
        )  # fmt: skip
        result = await self._vlm.complete_json(
            system_prompt=system, user_text=prompt, image=image, trace_id=self._trace,
            required_keys=skills.DECISION_REQUIRED_KEYS, allowed_keys=None,
        )  # fmt: skip
        return frame, sig, image, result

    async def _drive(
        self, goal: GoalSet, control: LoopControl, next_producer: Callable[[], Producer] | None,
        budget: asyncio.Timeout, goal_start: float,
        shared_history: deque[ActionRecord] | None = None,
        session_context: dict[str, object] | None = None,
    ) -> LoopOutcome | None:  # fmt: skip
        history: deque[ActionRecord] = (
            shared_history if shared_history is not None
            else deque(maxlen=self._config.history_limit)
        )  # fmt: skip
        errors = no_change = dead_blocks = 0
        thresh = self._guards.same_screen_threshold
        tracker = loop_guards.StateLoopTracker(same_screen_threshold=thresh)
        voice_waited, first_input = False, True
        scenes = events.SceneUpdates(self._on_event)
        system = build_system_prompt(self._profile, overlay_grid=self._config.overlay_grid)
        clock = asyncio.get_running_loop().time
        while self._steps < goal.max_steps:
            if control.take_pause():
                async with self._hold(control, next_producer, budget):
                    pass
            if self._executor.control_released or control.cancelled:
                return None
            deadline = budget.when()
            assert deadline is not None
            if clock() >= deadline:
                return None
            step, start = self._steps + 1, perf_counter()
            action, status = "none", "interrupted"
            ratio = number = None
            attrs: dict[str, object] = {}
            change_level = expected_effect = summary = ""
            try:
                self._progress(goal, step, "thinking")
                try:
                    observed = await control.until_pause(
                        self._observe(goal, step, history, system, session_context)
                    )
                    if observed is None or control.paused:
                        self._steps = step - 1
                        status = "paused"
                        continue
                    if isinstance(observed, GoalStuck):
                        status = observed.reason
                        return observed
                    frame, sig, image, result = observed
                    number = frame.frame_number
                    decision = skills.parse_agent_decision(result.data)
                except (vision.VlmError, skills.ProposalError) as exc:
                    number = self._last_frame
                    assert number is not None
                    errors += 1
                    status = "vlm_error" if isinstance(exc, vision.VlmError) else "proposal_error"
                    if isinstance(exc, vision.VlmError):
                        detail = f"vlm:{exc.code}"
                        if exc.schema_issue is not None:
                            detail += f":{exc.schema_issue}"
                        if exc.status_code is not None:
                            detail += f" (status={exc.status_code})"
                    else:
                        detail = f"proposal:{str(exc)[:80]}"
                        attrs["error_detail"] = detail
                    record = ActionRecord(step, number, "", "none", detail, status)
                    if (
                        isinstance(exc, skills.ProposalError)
                        or exc.code in ("schema_error", "invalid_json", "truncated")
                    ):  # fmt: skip
                        history.append(record)
                    if self._on_step:
                        self._on_step(record)
                    self._progress(
                        goal, step, "step_done", action="none", summary=detail, status=status
                    )
                    if errors >= self._config.max_vlm_errors:
                        return self._stuck(goal, status, detail)
                    continue
                errors = 0
                if decision.ignored_keys:
                    attrs["ignored_keys"] = list(decision.ignored_keys)
                if self._executor.control_released or control.cancelled or clock() >= deadline:
                    return None
                scenes.observe(goal.goal_id, decision, step, number)
                self._guards.review_click(self._pending, decision.prev_succeeded)
                self._pending = None
                proposal = decision.proposal
                terminal: GoalCompleted | GoalStuck | None = None
                if isinstance(proposal, skills.AskDecisionProposal):
                    action = "decision"
                    if self._on_event is None:
                        status = "decision_unavailable"
                        return self._stuck(goal, status, proposal.question)
                    async with self._hold(control, next_producer, budget):
                        if self._executor.control_released or control.cancelled:
                            return None
                        needed = events.DecisionNeeded(
                            goal.goal_id,
                            uuid4().hex,
                            proposal.question,
                            proposal.options,
                            proposal.reason,
                        )
                        control.begin_decision(needed)
                        self._progress(goal, step, "decision_wait", summary=proposal.question)
                        self._on_event(needed)
                        resolved = await control.wait_decision()
                    if self._executor.control_released or control.cancelled:
                        return None
                    no_change = 0
                    summary, status = f"{needed.question} -> {resolved.chosen_option}", "resolved"
                elif isinstance(proposal, skills.DoneProposal):
                    action = status = "done"
                    summary = proposal.evidence
                    terminal = GoalCompleted(goal.goal_id, summary, step, number)
                elif isinstance(proposal, skills.StopProposal):
                    action = status = "stop"
                    summary = proposal.reason
                    terminal = self._stuck(goal, summary, proposal.detail)
                    self._model_stop = terminal
                elif isinstance(proposal, skills.ClickProposal) and (
                    blocked := self._guards.find_dead_click(sig, proposal.nx, proposal.ny)
                ):
                    action, summary = describe_input(proposal)
                    summary += f" [dead:{blocked.reason}]"
                    status = "dead_point_blocked"
                    dead_blocks += 1
                    if dead_blocks >= 2:
                        terminal = self._stuck(
                            goal,
                            "dead_point_loop",
                            f"repeated click on non-interactive {blocked.target}",
                        )
                else:
                    if isinstance(proposal, skills.WaitProposal):
                        action, summary = "wait", f"{proposal.duration_ms} ms"
                        execution = await self._executor.execute_wait(proposal, before_frame=frame)
                    else:
                        if not voice_waited and self._voice is not None and self._voice.busy:
                            self._progress(goal, step, "voice_wait")
                            remaining = min(self._config.max_voice_wait_s, deadline - clock())
                            await control.wait_voice(
                                self._voice, remaining, self._executor.release_signal()
                            )
                            voice_waited = True
                            if (
                                self._executor.control_released or control.cancelled
                                or clock() >= deadline
                            ):  # fmt: skip
                                return None
                            self._steps = step - 1
                            status = "paused" if control.paused else "voice_wait"
                            continue
                        voice_waited = False
                        action, summary = describe_input(proposal)
                        if isinstance(proposal, skills.ClickProposal):
                            attrs["nx"], attrs["ny"] = round(proposal.nx, 3), round(proposal.ny, 3)
                        elif isinstance(proposal, skills.KeyProposal | skills.HoldKeyProposal):
                            attrs["key"] = proposal.key
                        expected_effect = proposal.expected_effect
                        self._progress(goal, step, "acting", action=action, summary=summary)
                        execution = await self._executor.execute_input(
                            proposal, before_frame=frame, transform=image.transform
                        )
                        status = execution.status
                        if first_input and status in _EXECUTED:
                            self._span(
                                "game.first_action", goal_start, status == Status.VERIFIED_CHANGED,
                                goal_id=goal.goal_id, step=step, action=action, status=str(status),
                            )  # fmt: skip
                            first_input = False
                        if execution.status == Status.VERIFIED_CHANGED:
                            await self._executor.wait_for_settle()
                            if (release := self._executor.last_release) is not None:
                                execution = execution.with_release(release)
                    status = execution.status
                    ratio = execution.diff.changed_ratio if execution.diff else None
                    if status == Status.CONTROL_RELEASED:
                        rel = execution.release or self._executor.last_release
                        assert rel is not None
                        return ControlReleased(goal.goal_id, rel.reason, rel.verification, step)
                    if status == Status.VERIFIED_CHANGED:
                        no_change = 0
                    elif status in (Status.NO_NEW_FRAME, Status.NO_VISUAL_CHANGE):
                        no_change += 1
                        if no_change >= self._config.max_no_change:
                            terminal = self._stuck(goal, status.value, execution.detail)
                    elif status != Status.WAITED:
                        terminal = self._stuck(goal, status.value, execution.detail)
                    if status in _EXECUTED:
                        change_level = execution.change_level
                        attrs["change_level"] = change_level
                        after_sig = loop_guards.after_signature(execution, self._frames, sig)
                        if isinstance(proposal, skills.ClickProposal):
                            self._pending = self._guards.record_click_attempt(
                                sig, after_sig, proposal.nx, proposal.ny, proposal.target,
                                status=status, change_level=change_level,
                                expected_effect=expected_effect,
                            )  # fmt: skip
                        reason = tracker.observe_transition(
                            sig, after_sig, action=action, status=status,
                            change_level=change_level,
                            action_key=loop_guards.action_fingerprint(proposal),
                        )  # fmt: skip
                        if reason and terminal is None:
                            terminal = self._stuck(goal, reason, tracker.last_loop or summary)
                if status == "resolved" or change_level == "major":
                    dead_blocks = 0
                record = ActionRecord(
                    step, number, decision.observation, action, summary, status, ratio,
                    expected_effect=expected_effect, change_level=change_level,
                    prev_succeeded=decision.prev_succeeded,
                )  # fmt: skip
                history.append(record)
                if self._on_step:
                    self._on_step(record)
                self._progress(
                    goal, step, "step_done", action=action, summary=summary,
                    status=str(status), observation=decision.observation,
                )  # fmt: skip
                if terminal is not None:
                    return terminal
            finally:
                if self._executor.control_released:
                    status = Status.CONTROL_RELEASED
                elif (deadline := budget.when()) is not None and clock() >= deadline:
                    status = "goal_timeout"
                attrs.update(
                    step=step, frame_number=number, action=action, status=status, diff_ratio=ratio
                )
                ok = status in ("done", "resolved", Status.VERIFIED_CHANGED, Status.WAITED)
                self._span("loop.step", start, ok, **attrs)
        return self._stuck(goal, "max_steps_exceeded", "step budget exhausted")
