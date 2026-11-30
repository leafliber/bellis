"""Authorize and journal game directives from the director and operator."""

import asyncio
from collections import deque
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import asdict, dataclass, replace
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
    WorkingBlackboard,
    merge_goal_knowledge,
)
from .game_link import GameLinkSnapshot, HostGameLink
from .safety import EmergencySummary, HostMode, IntentRequest, SafetyCore, SafetyError
from .store import HostStore, IntentSource, IntentState, StoreError


@dataclass(frozen=True, slots=True)
class SessionObjective:
    description: str
    auto_continue: bool = True
    completed_steps: int = 0
    max_auto_steps: int = 12

    def __post_init__(self) -> None:
        if not isinstance(self.description, str) or not self.description.strip():  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ValueError("objective description must be non-empty")
        self.description.encode("utf-8")
        if type(self.auto_continue) is not bool:
            raise ValueError("auto_continue must be a boolean")
        if type(self.max_auto_steps) is not int or not 1 <= self.max_auto_steps <= 30:
            raise ValueError("max_auto_steps must be an integer in [1, 30]")
        if type(self.completed_steps) is not int or self.completed_steps < 0:
            raise ValueError("completed_steps must be non-negative")


def parse_game_directive(
    raw: object, *, pending_decision: ev.DecisionNeeded | None = None
) -> ev.SlowCommand:
    if not isinstance(raw, dict):
        raise ValueError("expected game directive object")
    if not all(isinstance(key, str) for key in cast(dict[object, object], raw)):
        raise ValueError("expected string keys")
    fields = cast(dict[str, object], raw).copy()
    command = fields.pop("command", None)
    if "type" in fields:
        raise ValueError("invalid directive field")
    for value in fields.values():
        if isinstance(value, str):
            value.encode("utf-8")
    if command in ("set_goal", "replace_goal"):
        if "replace_active" in fields:
            raise ValueError("use replace_goal to replace an active goal")
        fields["replace_active"] = command == "replace_goal"
        for key in ("hints", "avoid"):
            items = fields.get(key, [])
            if not isinstance(items, list):
                raise ValueError(f"{key} must be an array of strings")
            cleaned: list[str] = []
            for item in cast(list[object], items):
                if not isinstance(item, str):
                    raise ValueError(f"{key} must contain strings")
                item.encode("utf-8")
                if text := item.strip()[:160].rstrip():
                    cleaned.append(text)
            fields[key] = cleaned[:8]
        timeout = fields.get("timeout_s", 90.0)
        if not isinstance(timeout, int | float) or not 5 <= timeout <= 180:
            raise ValueError("timeout_s must be between 5 and 180")
        fields.setdefault("goal_id", uuid4().hex)
        fields.setdefault("max_steps", 8)
        fields.setdefault("trace_id", None)
        goal = ev.GoalSet.from_dict({"type": ev.GoalSet.TAG, "timeout_s": timeout, **fields})
        if goal.max_steps > 20:
            raise ValueError("max_steps must be between 1 and 20")
        return goal
    if command == "resolve_decision":
        fields.setdefault("reason", "")
        if pending_decision is not None:
            index = fields.get("chosen_index")
            if fields.setdefault("goal_id", pending_decision.goal_id) != pending_decision.goal_id:
                raise ValueError("goal_mismatch")
            if (
                fields.setdefault("decision_id", pending_decision.decision_id)
                != pending_decision.decision_id
            ):
                raise ValueError("decision_mismatch")
            if type(index) is not int or not 0 <= index < len(pending_decision.options):
                raise ValueError("chosen_index out of range")
            option = pending_decision.options[index]
            if fields.setdefault("chosen_option", option) != option:
                raise ValueError("option_mismatch")
        return ev.DecisionResolved.from_dict({"type": ev.DecisionResolved.TAG, **fields})
    if command == "cancel_goal":
        defaults = ev.GoalCancel().to_dict()
    elif command == "pause_pacing":
        defaults = ev.PacingPause().to_dict()
    elif command == "resume_pacing":
        defaults = ev.PacingResume().to_dict()
    else:
        raise ValueError("unknown game command")
    return ev.parse_slow_command({**defaults, **fields})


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
        self._blackboard = WorkingBlackboard()
        self._working_game_id: str | None = None
        self._operator_hints: deque[str] = deque(maxlen=6)
        self._last_dispatch: dict[str, object] | None = None
        self._paused_for_takeover = False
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
                self._blackboard.on_goal_dispatched(command.description)
            if isinstance(command, ev.GoalCancel) and source == IntentSource.OPERATOR:
                self._queued_goal = None
                self._paused_for_takeover = False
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
        self._objective = SessionObjective(
            description.strip(), auto_continue=auto_continue, max_auto_steps=max_auto_steps
        )
        self._blackboard.clear()
        return self._objective

    def clear_objective(self) -> None:
        self._blackboard.clear()
        self.clear_operator_hints()
        self._paused_for_takeover = False
        self._objective = None
        self._queued_goal = None

    def add_operator_hint(self, text: str) -> tuple[str, ...]:
        hint = text.strip()[:160].rstrip()
        if not hint:
            raise ValueError("operator hint must be non-empty")
        hint.encode("utf-8")
        self._operator_hints.append(hint)
        return self.operator_hints()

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
        return {**asdict(self._objective), "paused_for_takeover": self._paused_for_takeover}

    def resume_objective_after_takeover(self) -> bool:
        obj = self._objective
        if obj is None or obj.completed_steps >= obj.max_auto_steps:
            self._paused_for_takeover = False
            return False
        if self._paused_for_takeover:
            self._paused_for_takeover = False
            self._objective = replace(obj, auto_continue=True)
            return True
        return obj.auto_continue and self.link.snapshot().active_goal_id is None

    def on_game_event(self, event: ev.FastEvent) -> None:
        if isinstance(event, ev.GoalCompleted | ev.GoalStuck):
            snap = self._game_snapshot()
            desc = snap.active_goal_description if snap.active_goal_id == event.goal_id else None
            self._blackboard.on_event(event, desc)
        obj = self._objective
        if obj is None:
            return
        if isinstance(event, ev.GoalCompleted):
            self._paused_for_takeover = False
            completed = obj.completed_steps + 1
            self._objective = replace(
                obj,
                completed_steps=completed,
                auto_continue=obj.auto_continue and completed < obj.max_auto_steps,
            )
        elif isinstance(event, ev.ControlReleased):
            recoverable = (
                event.reason in (ReleaseReason.TAKEOVER, ReleaseReason.FOCUS_LOST)
                and event.verification not in FATAL_VERIFICATIONS
                and obj.auto_continue
            )
            self._paused_for_takeover = recoverable
            self.halt_auto_continue()
        elif isinstance(event, ev.GoalStuck):
            if event.reason == "cancelled" and event.detail == "replaced":
                return
            self._paused_for_takeover = False
            self.halt_auto_continue()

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
            self._working_game_id = snap.game_id
            self._blackboard.clear()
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
        if trigger == "idle" or not snap.connected:
            return None
        playing = self._objective or snap.active_goal_id or self._blackboard.last_stuck
        if (
            trigger == "operator_hint"
            or (has_viewers and playing)
            or any(isinstance(event, ev.GoalCompleted | ev.GoalStuck) for event in events)
        ):
            return snap.game_id
        return None

    def director_context(self, events: Sequence[ev.FastEvent]) -> dict[str, object]:
        snap = self._game_snapshot()
        observations = [event.to_dict() for event in events]
        texts = [v for event in observations for v in event.values() if isinstance(v, str)]
        knowledge = [
            {"content": k.content, "kind": k.kind, "source": k.source}
            for k in self._recall(snap, texts)
        ]
        return {
            "snapshot": asdict(snap),
            "permit_armed": bool(self._permit_armed and self._permit_armed()),
            "objective": self.objective_snapshot(),
            "events": observations,
            **({"working_state": bb} if (bb := self._blackboard.snapshot()) else {}),
            **({"knowledge": knowledge} if knowledge else {}),
            **({"operator_hints": list(self._operator_hints)} if self._operator_hints else {}),
            **({"last_dispatch": self._last_dispatch} if self._last_dispatch else {}),
        }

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
