"""Authorize and journal game directives from the director and operator."""

import asyncio
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import asdict, replace
from time import perf_counter
from typing import cast
from uuid import uuid4

from bellis_common import agent_events as ev
from bellis_common import channel as ch
from bellis_common.permit import FATAL_VERIFICATIONS, ReleaseReason
from bellis_common.telemetry import JsonlTelemetry, current_trace_id, new_trace_id
from bellis_common.wire_codec import ProtocolError

from .game_knowledge import (
    GameKnowledge,
    GameKnowledgeService,
    build_director_context,
    merge_goal_knowledge,
)
from .game_link import GameLinkSnapshot, HostGameLink
from .game_objective import (
    ObjectiveTracker,
    build_objective_goal,
)
from .game_objective import (
    SessionObjective as SessionObjective,
)
from .game_objective import (
    parse_game_directive as parse_game_directive,
)
from .narrative import StoryJournalService
from .safety import EmergencySummary, HostMode, IntentRequest, SafetyCore, SafetyError
from .store import HostStore, IntentSource, IntentState, StoreError

_DIRECTOR_READ_ONLY_DENIED = frozenset({"set_goal", "replace_goal", "cancel_goal"})


class GameController:
    def __init__(
        self,
        safety: SafetyCore,
        store: HostStore,
        link: HostGameLink,
        *,
        permit_armed: Callable[[], bool] | None = None,
        telemetry: JsonlTelemetry | None = None,
        knowledge: GameKnowledgeService | None = None,
        story_journal: StoryJournalService | None = None,
    ):
        self._telemetry = telemetry
        self._safety, self._store, self.link = safety, store, link
        self._permit_armed = permit_armed
        self._off: Callable[[], None] | None = None
        self._stops: set[asyncio.Task[None]] = set()
        self._cancel_task: asyncio.Task[None] | None = None
        self._admission = asyncio.Lock()
        self._obj = ObjectiveTracker()
        self._knowledge = knowledge
        self._story_journal = story_journal
        self._last_dispatch: dict[str, object] | None = None
        self._active_continuous = False
        self._queued_tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    def start(self) -> None:
        if self._off or self._closed:
            return
        loop = asyncio.get_running_loop()

        def stop() -> None:
            task = asyncio.create_task(self.cancel_for_stop("emergency"))
            self._stops.add(task)
            task.add_done_callback(self._stops.discard)

        def emergency(_: EmergencySummary) -> None:
            loop.call_soon_threadsafe(stop)

        self._off = self._safety.on_emergency(emergency)

    async def dispatch(
        self,
        command: ev.SlowCommand,
        *,
        source: IntentSource = IntentSource.AGENT,
        holder: str = "director",
    ) -> ev.CommandAck:
        start = perf_counter()
        tid = command.trace_id if isinstance(command, ev.GoalSet) else None
        tid = tid or current_trace_id.get() or new_trace_id()
        if isinstance(command, ev.GoalSet) and command.trace_id is None:
            command = replace(command, trace_id=tid)
        accepted, reason = False, ""
        try:
            ack = await self._dispatch(command, source, holder)
            accepted, reason = ack.accepted, ack.reason
            return ack
        except (Exception, asyncio.CancelledError) as exc:
            reason = str(exc) if isinstance(exc, SafetyError) else type(exc).__name__
            raise
        finally:
            self._last_dispatch = {
                "command": command.TAG,
                "accepted": accepted,
                "reason": reason,
            }
            goal_id = getattr(command, "goal_id", None)
            if goal_id is not None:
                self._last_dispatch["goal_id"] = goal_id
            if self._telemetry:
                self._telemetry.record_elapsed(
                    "game.dispatch",
                    start,
                    tid,
                    ok=accepted,
                    source=source.value,
                    **self._last_dispatch,
                )

    async def _dispatch(
        self, command: ev.SlowCommand, source: IntentSource, holder: str
    ) -> ev.CommandAck:
        async with self._admission:
            if not self.link.connected:
                raise ch.ChannelError("closed", "game-agent is not connected")
            if self._closed:
                raise SafetyError("closed")
            if isinstance(command, ev.GoalSet):
                entries = self._recall(self.link.snapshot(), [command.description, *command.hints])
                command = merge_goal_knowledge(command, self._obj.operator_hints, entries)
            stopping = isinstance(command, ev.GoalCancel | ev.PacingPause)
            caps = frozenset({"game.stop" if stopping else "game.control"})
            request = IntentRequest(
                holder,
                f"game:{command.TAG}:{uuid4().hex}",
                f"game.{command.TAG}",
                "game.link",
                command.to_dict(),
                source,
                caps,
                time_sensitive=True,
            )
            decision = self._safety.authorize_intent(request)
            if not decision.allowed or decision.intent is None:
                raise SafetyError(decision.reason)
            intent_id = decision.intent.id
            self._store.mark_executing(intent_id)
            try:
                ack = await self.link.send_command(command)
            except (ch.ChannelError, ch.RpcError, ProtocolError, asyncio.CancelledError) as exc:
                self._store.finish_intent(intent_id, IntentState.UNKNOWN, error=type(exc).__name__)
                raise
            self._store.finish_intent(
                intent_id,
                IntentState.SUCCEEDED if ack.accepted else IntentState.FAILED,
                result=ack.to_dict(),
                error=None if ack.accepted else ack.reason,
            )
            if ack.accepted and isinstance(command, ev.GoalSet):
                self._active_continuous = command.continuous
            if isinstance(command, ev.GoalCancel) and source == IntentSource.OPERATOR:
                self._obj.queued_goal = None
                self._obj.paused_for_takeover = False
                if command.reason != "operator_hint":
                    self.halt_auto_continue()
            return ack

    async def dispatch_directive(
        self, raw_game: object, observed: ev.DecisionNeeded | None
    ) -> ev.CommandAck | None:
        if raw_game is None:
            return None
        if not isinstance(raw_game, dict):
            return ev.CommandAck(False, "invalid_game_directive")
        fields = cast(dict[str, object], raw_game)
        if fields.get("command") in _DIRECTOR_READ_ONLY_DENIED:
            return ev.CommandAck(False, "director_read_only")
        try:
            if fields.get("command") == "resolve_decision":
                pending = self.link.pending_decision
                if pending is None:
                    return ev.CommandAck(False, "no_pending_decision")
                if pending != observed:
                    return ev.CommandAck(False, "decision_mismatch")
            command = parse_game_directive(fields, pending_decision=observed)
        except ValueError:
            return ev.CommandAck(False, "invalid_game_directive")
        try:
            return await self.dispatch(command, source=IntentSource.AGENT, holder="director")
        except (SafetyError, ch.ChannelError, ch.RpcError, ProtocolError) as exc:
            return ev.CommandAck(False, str(exc) or type(exc).__name__)

    async def resolve_decision(
        self,
        chosen_index: int,
        *,
        decision_id: str | None = None,
        reason: str = "",
        source: IntentSource = IntentSource.AGENT,
        holder: str = "director",
    ) -> ev.CommandAck:
        if not self.link.connected:
            raise ch.ChannelError("closed", "game-agent is not connected")
        if self._closed:
            raise SafetyError("closed")
        if type(chosen_index) is not int or not 0 <= chosen_index <= 3:
            raise ValueError("chosen_index out of range")
        pending = self.link.pending_decision
        if pending is None:
            return ev.CommandAck(False, "no_pending_decision")
        if decision_id is not None and decision_id != pending.decision_id:
            return ev.CommandAck(False, "decision_mismatch")
        if chosen_index >= len(pending.options):
            raise ValueError("chosen_index out of range")
        command = ev.DecisionResolved(
            pending.goal_id,
            pending.decision_id,
            chosen_index,
            pending.options[chosen_index],
            reason,
        )
        return await self.dispatch(command, source=source, holder=holder)

    def set_objective(
        self,
        description: str,
        *,
        auto_continue: bool = True,
        max_auto_steps: int = 12,
        autonomous: bool = False,
    ) -> SessionObjective:
        return self._obj.set_objective(
            description,
            auto_continue=auto_continue,
            max_auto_steps=max_auto_steps,
            autonomous=autonomous,
        )

    def clear_objective(self) -> None:
        self._obj.clear()

    def add_operator_hint(self, text: str) -> tuple[str, ...]:
        return self._obj.add_hint(text)

    def set_auto_play_on_arm(self, enabled: bool) -> None:
        self._obj.auto_play_on_arm = enabled
        if enabled:
            self._obj.emergency_halted = False

    def clear_operator_hints(self) -> None:
        self._obj.operator_hints.clear()

    def operator_hints(self) -> tuple[str, ...]:
        return tuple(self._obj.operator_hints)

    def queue_goal(self, goal: ev.GoalSet) -> ev.GoalSet:
        if not self.link.connected:
            raise ch.ChannelError("closed", "game-agent is not connected")
        if self._closed or self._safety.snapshot().mode != HostMode.LIVE:
            raise SafetyError("queueing goal requires LIVE")
        self._obj.queued_goal = goal
        return goal

    def clear_queued_goal(self) -> None:
        self._obj.queued_goal = None

    def take_queued_goal(self) -> ev.GoalSet | None:
        goal, self._obj.queued_goal = self._obj.queued_goal, None
        return goal

    def queued_goal_snapshot(self) -> dict[str, object] | None:
        return None if self._obj.queued_goal is None else asdict(self._obj.queued_goal)

    def dispatch_queued(self, goal: ev.GoalSet) -> None:
        async def run() -> None:
            with suppress(SafetyError, ch.ChannelError, ch.RpcError, ProtocolError):
                await self.dispatch(goal, source=IntentSource.OPERATOR, holder="operator")

        task = asyncio.create_task(run())
        self._queued_tasks.add(task)
        task.add_done_callback(self._queued_tasks.discard)

    def halt_auto_continue(self) -> None:
        self._obj.halt_auto_continue()

    def objective_snapshot(self) -> dict[str, object] | None:
        return self._obj.snapshot()

    def resume_objective_after_takeover(self) -> bool:
        return self._obj.resume_after_takeover(active_goal_id=self.link.snapshot().active_goal_id)

    def activate_on_arm(self, *, allow_autonomous: bool | None = None) -> bool:
        snap = self.link.snapshot()
        return self._obj.activate_on_arm(
            allow_autonomous=allow_autonomous,
            connected=self.link.connected,
            active_goal_id=snap.active_goal_id,
        )

    def is_autonomous_active(self) -> bool:
        obj = self._obj.objective
        return obj is not None and (obj.auto_continue or self._obj.paused_for_takeover)

    def has_active_continuous_goal(self) -> bool:
        return self._active_continuous and self.link.snapshot().active_goal_id is not None

    def dispatch_objective_queued(self) -> bool:
        obj = self._obj.objective
        if (
            obj is None
            or not obj.auto_continue
            or (not obj.autonomous and obj.completed_steps >= obj.max_auto_steps)
        ):
            return False
        snap = self.link.snapshot()
        if not snap.connected or snap.active_goal_id is not None:
            return False
        self.dispatch_queued(build_objective_goal(obj))
        return True

    async def push_hint_if_active(
        self,
        hints: tuple[str, ...] = (),
        avoid: tuple[str, ...] = (),
        *,
        scoped_mode_id: str = "",
        scoped_anchor: str = "",
        source: IntentSource = IntentSource.OPERATOR,
        holder: str = "operator",
    ) -> bool:
        if not (self.has_active_continuous_goal() and self.link.connected and (hints or avoid)):
            return False
        with suppress(SafetyError, ch.ChannelError, ch.RpcError, ProtocolError):
            cmd = ev.HintUpdate(hints, avoid, scoped_mode_id, scoped_anchor)
            ack = await self.dispatch(cmd, source=source, holder=holder)
            return ack.accepted
        return False

    def _schedule_mode_recall(self, game_id: str, mode_id: str, anchor: str) -> None:
        if not (self._knowledge and mode_id and self.has_active_continuous_goal()):
            return
        entries: tuple[GameKnowledge, ...] = ()
        with suppress(StoreError):
            entries = self._knowledge.recall(game_id, mode_id=mode_id, screen_anchor=anchor)
        tips = tuple(k.content for k in entries if k.kind == "tip" and len(k.content) <= 160)[:8]
        avoids = tuple(k.content for k in entries if k.kind == "avoid" and len(k.content) <= 160)[
            :8
        ]
        if tips or avoids:
            eff_anchor = anchor or (entries[0].screen_anchor if entries else "")

            async def _push() -> None:
                await self.push_hint_if_active(
                    tips,
                    avoids,
                    scoped_mode_id=mode_id,
                    scoped_anchor=eff_anchor,
                    source=IntentSource.SYSTEM,
                    holder="operator",
                )

            task = asyncio.create_task(_push())
            self._queued_tasks.add(task)
            task.add_done_callback(self._queued_tasks.discard)

    def on_game_event(self, event: ev.FastEvent) -> None:
        replaced = (
            isinstance(event, ev.GoalStuck)
            and event.reason == "cancelled"
            and event.detail in ("replaced", "operator_hint")
        )
        fatal = isinstance(event, ev.ControlReleased) and (
            event.reason == ReleaseReason.EMERGENCY_STOP
            or event.verification in FATAL_VERIFICATIONS
        )
        gid = self.link.snapshot().game_id
        if self._knowledge is not None and gid:
            if isinstance(event, ev.LessonOutcome):
                with suppress(StoreError):
                    self._knowledge.record_lesson_outcome(
                        gid,
                        mode_id=event.mode_id,
                        screen_anchor=event.screen_anchor,
                        content=event.content,
                        kind=event.kind,
                        verified=event.verified,
                    )
            elif isinstance(event, ev.ModeChanged) and event.mode_id:
                self._schedule_mode_recall(gid, event.mode_id, event.screen_anchor)
        if self._story_journal is not None and gid:
            if isinstance(event, ev.SceneObserved):
                self._story_journal.observe_scene(gid, event.screen_kind, event.dialogue_line)
            elif (
                isinstance(event, ev.GoalCompleted | ev.GoalStuck | ev.ControlReleased)
                and not replaced
            ):
                self._story_journal.flush(gid)
        if isinstance(event, ev.GoalCompleted | ev.GoalStuck | ev.ControlReleased) and not replaced:
            self._active_continuous = False
        self._obj.on_event(event, replaced=replaced, fatal=fatal)

    async def cancel_for_stop(self, reason: str = "host_stopped") -> None:
        self._obj.paused_for_takeover = False
        self._obj.queued_goal = None
        self.halt_auto_continue()
        if self.link.connected and self.link.snapshot().active_goal_id is not None:
            if self._cancel_task is None or self._cancel_task.done():
                self._cancel_task = asyncio.create_task(self._cancel_goal(reason))
            await asyncio.shield(self._cancel_task)

    async def _cancel_goal(self, reason: str) -> None:
        with suppress(ch.ChannelError, ch.RpcError, ProtocolError):
            await self.link.send_command(ev.GoalCancel(None, reason))

    @property
    def voice_busy(self) -> bool:
        return self.link.voice_busy

    def _recall(self, snap: GameLinkSnapshot, texts: Sequence[str]) -> tuple[GameKnowledge, ...]:
        if self._knowledge and snap.game_id:
            obj = self._obj.objective
            queries = [
                obj.description if obj else "",
                snap.active_goal_description or "",
                *texts,
                *snap.recent_narrative,
            ]
            with suppress(StoreError):
                return self._knowledge.recall(
                    snap.game_id, query_texts=queries, mode_id=snap.active_mode
                )
        return ()

    def story_snapshot(self, game_id: str | None = None) -> dict[str, object] | None:
        if self._story_journal is None:
            return None
        gid = game_id or self.link.snapshot().game_id
        return self._story_journal.director_snapshot(gid)

    def director_context(self, events: Sequence[ev.FastEvent]) -> dict[str, object]:
        snap = self.link.snapshot()
        obs = [event.to_dict() for event in events]
        texts = [v for event in obs for v in event.values() if isinstance(v, str)]
        return build_director_context(
            snapshot=asdict(snap),
            permit_armed=bool(self._permit_armed and self._permit_armed()),
            objective=self.objective_snapshot(),
            events=obs,
            knowledge=self._recall(snap, texts),
            operator_hints=self.operator_hints(),
            last_dispatch=self._last_dispatch,
            observed_story=self.story_snapshot(snap.game_id),
        )

    async def close(self) -> None:
        self._closed = True
        self._obj.queued_goal = None
        if self._off:
            self._off()
            self._off = None
        await asyncio.sleep(0)
        await asyncio.gather(*self._stops, *self._queued_tasks, return_exceptions=True)
        if self._cancel_task:
            await asyncio.gather(self._cancel_task, return_exceptions=True)
