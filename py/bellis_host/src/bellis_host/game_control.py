"""Authorize and journal game directives from the director and operator."""

import asyncio
from collections import deque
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
    AUTONOMOUS_OBJECTIVE_DESC,
    MAX_CONSECUTIVE_STUCK,
    GameKnowledge,
    GameKnowledgeService,
    apply_objective_event,
    build_director_context,
    build_objective_goal,
    merge_goal_knowledge,
    select_grounded_game_id,
)
from .game_knowledge import SessionObjective as SessionObjective
from .game_knowledge import parse_game_directive as parse_game_directive
from .game_link import GameLinkSnapshot, HostGameLink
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
    ):
        self._telemetry = telemetry
        self._safety, self._store, self.link = safety, store, link
        self._permit_armed = permit_armed
        self._off: Callable[[], None] | None = None
        self._stops: set[asyncio.Task[None]] = set()
        self._cancel_task: asyncio.Task[None] | None = None
        self._admission = asyncio.Lock()
        self._objective: SessionObjective | None = None
        self._knowledge = knowledge
        self._working_game_id: str | None = None
        self._has_recent_stuck = False
        self._operator_hints: deque[str] = deque(maxlen=6)
        self._last_dispatch: dict[str, object] | None = None
        self._paused_for_takeover = False
        self._consecutive_stuck = 0
        self._auto_play_on_arm = False
        self._emergency_halted = False
        self._active_continuous = False
        self._queued_goal: ev.GoalSet | None = None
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
                entries = self._recall(self._game_snapshot(), [command.description, *command.hints])
                command = merge_goal_knowledge(command, self._operator_hints, entries)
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
                self._queued_goal = None
                self._paused_for_takeover = False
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
        self, description: str, *, auto_continue: bool = True, max_auto_steps: int = 12
    ) -> SessionObjective:
        self._paused_for_takeover = False
        self._consecutive_stuck = 0
        self._auto_play_on_arm = False
        self._emergency_halted = False
        self._has_recent_stuck = False
        self._objective = SessionObjective(
            description.strip(), auto_continue=auto_continue, max_auto_steps=max_auto_steps
        )
        return self._objective

    def clear_objective(self) -> None:
        self.clear_operator_hints()
        self._paused_for_takeover = False
        self._consecutive_stuck = 0
        self._auto_play_on_arm = False
        self._emergency_halted = False
        self._has_recent_stuck = False
        self._objective = None
        self._queued_goal = None

    def add_operator_hint(self, text: str) -> tuple[str, ...]:
        hint = text.strip()[:160].rstrip()
        if not hint:
            raise ValueError("operator hint must be non-empty")
        hint.encode("utf-8")
        self._operator_hints.append(hint)
        self._consecutive_stuck = 0
        obj = self._objective
        if (
            obj is not None
            and not obj.auto_continue
            and not self._paused_for_takeover
            and not self._emergency_halted
            and obj.completed_steps < obj.max_auto_steps
        ):
            self._objective = replace(obj, auto_continue=True)
        return self.operator_hints()

    def set_auto_play_on_arm(self, enabled: bool) -> None:
        self._auto_play_on_arm = enabled
        if enabled:
            self._emergency_halted = False

    def clear_operator_hints(self) -> None:
        self._operator_hints.clear()

    def operator_hints(self) -> tuple[str, ...]:
        return tuple(self._operator_hints)

    def queue_goal(self, goal: ev.GoalSet) -> ev.GoalSet:
        if not self.link.connected:
            raise ch.ChannelError("closed", "game-agent is not connected")
        if self._closed or self._safety.snapshot().mode != HostMode.LIVE:
            raise SafetyError("queueing goal requires LIVE")
        self._queued_goal = goal
        return goal

    def clear_queued_goal(self) -> None:
        self._queued_goal = None

    def take_queued_goal(self) -> ev.GoalSet | None:
        goal, self._queued_goal = self._queued_goal, None
        return goal

    def queued_goal_snapshot(self) -> dict[str, object] | None:
        return None if self._queued_goal is None else asdict(self._queued_goal)

    def dispatch_queued(self, goal: ev.GoalSet) -> None:
        async def run() -> None:
            with suppress(SafetyError, ch.ChannelError, ch.RpcError, ProtocolError):
                await self.dispatch(goal, source=IntentSource.OPERATOR, holder="operator")

        task = asyncio.create_task(run())
        self._queued_tasks.add(task)
        task.add_done_callback(self._queued_tasks.discard)

    def halt_auto_continue(self) -> None:
        if self._objective is not None and self._objective.auto_continue:
            self._objective = replace(self._objective, auto_continue=False)

    def objective_snapshot(self) -> dict[str, object] | None:
        if self._objective is None:
            return None
        return {
            **asdict(self._objective),
            "paused_for_takeover": self._paused_for_takeover,
            "consecutive_stuck": self._consecutive_stuck,
            "max_consecutive_stuck": MAX_CONSECUTIVE_STUCK,
        }

    def resume_objective_after_takeover(self) -> bool:
        obj = self._objective
        if obj is None or obj.completed_steps >= obj.max_auto_steps:
            self._paused_for_takeover = False
            return False
        if self._paused_for_takeover:
            self._paused_for_takeover = False
            self._consecutive_stuck = 0
            self._objective = replace(obj, auto_continue=True)
            return True
        return obj.auto_continue and self.link.snapshot().active_goal_id is None

    def activate_on_arm(self, *, allow_autonomous: bool | None = None) -> bool:
        want_auto = self._auto_play_on_arm if allow_autonomous is None else allow_autonomous
        self._auto_play_on_arm = False
        if allow_autonomous is True:
            self._emergency_halted = False
        obj = self._objective
        if obj is not None:
            if obj.autonomous and not self._emergency_halted and not obj.auto_continue:
                completed = 0 if obj.completed_steps >= obj.max_auto_steps else obj.completed_steps
                self._paused_for_takeover = False
                self._consecutive_stuck = 0
                self._objective = replace(obj, completed_steps=completed, auto_continue=True)
                return self.link.snapshot().active_goal_id is None
            return self.resume_objective_after_takeover()
        if (
            want_auto
            and not self._emergency_halted
            and self.link.connected
            and self.link.snapshot().active_goal_id is None
        ):
            self._paused_for_takeover = False
            self._consecutive_stuck = 0
            self._has_recent_stuck = False
            self._objective = SessionObjective(
                AUTONOMOUS_OBJECTIVE_DESC,
                auto_continue=True,
                max_auto_steps=30,
                autonomous=True,
            )
            return True
        return False

    def is_autonomous_active(self) -> bool:
        obj = self._objective
        return obj is not None and (obj.auto_continue or self._paused_for_takeover)

    def has_active_continuous_goal(self) -> bool:
        return self._active_continuous and self.link.snapshot().active_goal_id is not None

    def dispatch_objective_queued(self) -> bool:
        obj = self._objective
        if obj is None or not obj.auto_continue or obj.completed_steps >= obj.max_auto_steps:
            return False
        snap = self.link.snapshot()
        if not snap.connected or snap.active_goal_id is not None:
            return False
        self.dispatch_queued(build_objective_goal(obj))
        return True

    async def push_hint_if_active(self, hints: tuple[str, ...]) -> bool:
        if not (self.has_active_continuous_goal() and self.link.connected):
            return False
        with suppress(SafetyError, ch.ChannelError, ch.RpcError, ProtocolError):
            ack = await self.dispatch(
                ev.HintUpdate(hints=hints), source=IntentSource.OPERATOR, holder="operator"
            )
            return ack.accepted
        return False

    def on_game_event(self, event: ev.FastEvent) -> None:
        if isinstance(event, ev.LessonLearned):
            snap = self._game_snapshot()
            if self._knowledge and snap.connected and snap.game_id:
                kind = "avoid" if event.kind == "avoid" else "tip"
                with suppress(StoreError, ValueError):
                    self._knowledge.learn(snap.game_id, event.content, kind=kind, source="advisor")
            return
        replaced = (
            isinstance(event, ev.GoalStuck)
            and event.reason == "cancelled"
            and event.detail in ("replaced", "operator_hint")
        )
        if isinstance(event, ev.GoalCompleted):
            self._has_recent_stuck = False
        elif isinstance(event, ev.GoalStuck) and not replaced:
            self._game_snapshot()
            self._has_recent_stuck = True
        fatal = isinstance(event, ev.ControlReleased) and (
            event.reason == ReleaseReason.EMERGENCY_STOP
            or event.verification in FATAL_VERIFICATIONS
        )
        if fatal:
            self._emergency_halted = True
            self._auto_play_on_arm = False
        was_continuous = self._active_continuous
        if isinstance(event, ev.GoalCompleted | ev.GoalStuck | ev.ControlReleased) and not replaced:
            self._active_continuous = False
        if self._objective is not None:
            self._objective, self._paused_for_takeover, self._consecutive_stuck = (
                apply_objective_event(
                    self._objective, event, was_continuous=was_continuous, replaced=replaced,
                    fatal=fatal, paused_for_takeover=self._paused_for_takeover,
                    consecutive_stuck=self._consecutive_stuck,
                )
            )  # fmt: skip

    async def cancel_for_stop(self, reason: str = "host_stopped") -> None:
        self._paused_for_takeover = False
        self._queued_goal = None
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

    def _game_snapshot(self) -> GameLinkSnapshot:
        snap = self.link.snapshot()
        if snap.game_id and snap.game_id != self._working_game_id:
            if self._working_game_id is not None:
                self._has_recent_stuck = False
            self._working_game_id = snap.game_id
        return snap

    def _recall(self, snap: GameLinkSnapshot, texts: Sequence[str]) -> tuple[GameKnowledge, ...]:
        if self._knowledge and snap.game_id:
            queries = [
                self._objective.description if self._objective else "",
                snap.active_goal_description or "",
                *texts,
                *snap.recent_narrative,
            ]
            with suppress(StoreError):
                return self._knowledge.recall(snap.game_id, query_texts=queries)
        return ()

    def grounded_game_id(
        self, trigger: str, events: Sequence[ev.FastEvent], has_viewers: bool
    ) -> str | None:
        snap = self._game_snapshot()
        playing = bool(self._objective or snap.active_goal_id or self._has_recent_stuck)
        return select_grounded_game_id(
            connected=snap.connected, game_id=snap.game_id, trigger=trigger,
            events=events, has_viewers=has_viewers, playing=playing,
        )  # fmt: skip

    def director_context(self, events: Sequence[ev.FastEvent]) -> dict[str, object]:
        snap = self._game_snapshot()
        obs = [event.to_dict() for event in events]
        texts = [v for event in obs for v in event.values() if isinstance(v, str)]
        return build_director_context(
            snapshot=asdict(snap),
            permit_armed=bool(self._permit_armed and self._permit_armed()),
            objective=self.objective_snapshot(),
            events=obs,
            knowledge=self._recall(snap, texts),
            operator_hints=tuple(self._operator_hints),
            last_dispatch=self._last_dispatch,
        )

    async def close(self) -> None:
        self._closed = True
        self._queued_goal = None
        if self._off:
            self._off()
            self._off = None
        await asyncio.sleep(0)  # Admit queued emergency callbacks before closing the pipe.
        await asyncio.gather(*self._stops, *self._queued_tasks, return_exceptions=True)
        if self._cancel_task:
            await asyncio.gather(self._cancel_task, return_exceptions=True)
