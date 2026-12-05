"""Host endpoint for goals, pacing commands and game outcomes."""

import asyncio
import json
import os
import secrets
from collections import deque
from collections.abc import Callable
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass
from typing import cast

from bellis_common import agent_events as ev
from bellis_common import channel as ch
from bellis_common import cred
from bellis_common.agent_events import AgentLinkMethods as Methods
from bellis_common.llm import ResolvedRoute
from bellis_common.permit_messages import Empty
from bellis_common.wire_codec import ProtocolError


@dataclass(frozen=True, slots=True)
class GameLinkConfig:
    cred_target: str | None = None
    rpc_timeout_s: float = 2.0
    session_id: str | None = None

    def __post_init__(self) -> None:
        if not ev.positive_time(self.rpc_timeout_s):
            raise ValueError("rpc_timeout_s must be finite and positive")
        target = self.cred_target
        if target is not None and (type(target) is not str or not target.strip() or "\0" in target):
            raise ValueError("invalid game link credential target")


_AGENDA_STATUSES = frozenset({"pending", "active", "done", "skipped"})


def _parse_agenda(raw: str) -> tuple[dict[str, str], ...]:
    if not raw or len(raw) > 4096:
        return ()
    out: list[dict[str, str]] = []
    with suppress(ValueError):
        if isinstance(items := json.loads(raw), list):
            for entry in cast(list[object], items)[:12]:
                if not isinstance(entry, dict):
                    continue
                d = cast(dict[object, object], entry)
                aid, title = d.get("id"), d.get("title")
                st, note = d.get("status"), d.get("note", "")
                if (
                    isinstance(aid, str) and isinstance(title, str)
                    and isinstance(st, str) and st in _AGENDA_STATUSES and isinstance(note, str)
                ):  # fmt: skip
                    out.append(
                        {"id": aid[:32], "title": title[:48], "status": st, "note": note[:60]}
                    )
    return tuple(out)


def _parse_facts(raw: str) -> tuple[dict[str, str], ...]:
    if not raw or len(raw) > 2048:
        return ()
    with suppress(ValueError):
        if isinstance(obj := json.loads(raw), dict):
            return tuple(
                {"key": k[:32], "value": v[:80]}
                for k, v in list(cast(dict[object, object], obj).items())[:8]
                if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
            )
    return ()


@dataclass(frozen=True, slots=True)
class GameLinkSnapshot:
    connected: bool
    game_id: str | None
    display_name: str | None
    active_goal_id: str | None
    active_goal_description: str | None
    paused: bool
    last_outcome: str | None
    last_outcome_detail: str | None
    pending_decision: ev.DecisionNeeded | None
    last_highlight: str | None
    voice_state: str = "unknown"
    screen_kind: str = "unknown"
    recent_narrative: tuple[str, ...] = ()
    phase: str = "idle"
    current_step: int = 0
    max_steps: int = 0
    recent_steps: tuple[dict[str, object], ...] = ()
    current_plan: str = ""
    recent_milestones: tuple[str, ...] = ()
    agenda: tuple[dict[str, str], ...] = ()
    session_facts: tuple[dict[str, str], ...] = ()


class HostGameLink:
    def __init__(
        self,
        config: GameLinkConfig = GameLinkConfig(),
        *,
        on_event: Callable[[ev.FastEvent], None] | None = None,
        on_llm_status: Callable[[dict[str, object] | None], None] | None = None,
        fast_route_provider: Callable[[], ResolvedRoute] | None = None,
        advisor_route_provider: Callable[[], ResolvedRoute] | None = None,
        on_connection: Callable[[bool], None] | None = None,
    ) -> None:
        self._config = config
        self._on_event, self._on_connection = on_event, on_connection
        sid = config.session_id or secrets.token_hex(6)
        self.credentials = ch.ChannelCredentials(
            ch.create_channel_path(sid), ch.create_session_key()
        )
        self._info = cred.SessionInfo.create(self.credentials, sid, launcher_pid=os.getpid())
        self.session_info: cred.SessionInfo | None = None
        self._resources = AsyncExitStack()
        self._peer: ch.RpcPeer | None = None
        self._hello: ev.AgentHelloParams | None = None
        self._goal: ev.GoalSet | None = None
        self._pending_goal: ev.GoalSet | None = None
        self._pending_decision: ev.DecisionNeeded | None = None
        self._last_highlight: str | None = None
        self._last_outcome: ev.LoopOutcome | None = None
        self._voice_state = "unknown"
        self._screen_kind = "unknown"
        self._narrative: deque[str] = deque(maxlen=8)
        self._phase = "idle"
        self._current_step = 0
        self._max_steps = 0
        self._recent_steps: deque[dict[str, object]] = deque(maxlen=8)
        self._current_plan = ""
        self._recent_milestones: deque[str] = deque(maxlen=6)
        self._agenda: tuple[dict[str, str], ...] = ()
        self._session_facts: tuple[dict[str, str], ...] = ()
        self._progress_goal: ev.GoalSet | None = None
        self.last_event: ev.FastEvent | None = None
        self._paused = self._closed = False
        self._on_llm_status = on_llm_status
        self._fast_route_provider = fast_route_provider
        self._advisor_route_provider = advisor_route_provider
        self.llm_status: dict[str, object] | None = None
        self.synced_route: ResolvedRoute | None = None
        self._llm_lock = asyncio.Lock()
        self._hello_tasks: set[asyncio.Task[None]] = set()
        self._commands = asyncio.Lock()
        self._lifecycle = asyncio.Lock()

    @property
    def connected(self) -> bool:
        return self._hello is not None and self._peer is not None and self._peer.connection.is_open

    @property
    def pending_decision(self) -> ev.DecisionNeeded | None:
        return self._pending_decision

    @property
    def voice_busy(self) -> bool:
        return self._voice_state == "busy"

    async def start(self) -> cred.SessionInfo:
        async with self._lifecycle:
            if self._closed or self.session_info is not None:
                raise RuntimeError("game link cannot start")
            async with AsyncExitStack() as opening:
                server = await ch.listen(
                    self.credentials.path,
                    self.credentials.key,
                    on_connection=self._accept,
                    on_rejected=lambda _: None,
                    on_error=lambda _: None,
                )
                opening.push_async_callback(server.close)
                if (target := self._config.cred_target) is not None:
                    cred.write_session_info(self._info, target)
                    opening.callback(self._unpublish, target)
                self._resources = opening.pop_all()
            self.session_info = self._info
            return self._info

    def _accept(self, conn: ch.Connection) -> None:
        if self._closed or conn.role != ev.GAME_AGENT_ROLE or self._peer is not None:
            conn.abort()
            return
        peer = self._peer = ch.RpcPeer(conn, timeout=self._config.rpc_timeout_s)
        peer.handle(Methods.AGENT_HELLO, self._receive_hello)
        peer.on_notification(Methods.LLM_STATUS, self._receive_llm_status)
        peer.on_notification(Methods.GAME_EVENT, self._receive_event)
        peer.closed.add_done_callback(lambda _: self._disconnect(peer))

    def _receive_hello(self, raw: object) -> dict[str, object]:
        if self._closed or self._hello is not None:
            raise ch.RpcError(ch.RpcErrorCode.INVALID_REQUEST, "unexpected agent hello")
        try:
            self._hello = ev.AgentHelloParams.from_dict(raw)
        except ProtocolError as exc:
            raise ch.RpcError(ch.RpcErrorCode.INVALID_PARAMS, str(exc)) from exc
        if self._on_connection:
            self._on_connection(True)
        if self._fast_route_provider or self._advisor_route_provider:
            task = asyncio.create_task(self._push_initial_routes(self._peer))
            self._hello_tasks.add(task)
            task.add_done_callback(self._hello_tasks.discard)
        return Empty().to_dict()

    async def _push_initial_routes(self, peer: ch.RpcPeer | None) -> None:
        if self.connected and peer is self._peer:
            if self._fast_route_provider:
                await self.push_llm_route(self._fast_route_provider())
            if self._advisor_route_provider and self.connected and peer is self._peer:
                await self.push_llm_route(self._advisor_route_provider())

    def _receive_llm_status(self, status: dict[str, object]) -> None:
        if not self.connected or status.get("slot") != "fast_vlm":
            return
        # Only expose health fields on the console, even if the peer sends extra metadata.
        rows = status.get("candidates")
        if not isinstance(rows, list) or type(status.get("degraded")) is not bool:
            return
        fields = (
            "model_ref", "model", "provider_id", "provider_name", "display_name", "protocol",
            "is_primary", "in_cooldown", "cooldown_remaining_s", "consecutive_failures",
            "cooldown_until", "last_error_code", "last_status_code", "last_success_at",
        )  # fmt: skip
        candidates: list[dict[str, object]] = []
        for raw in cast(list[object], rows):
            if not isinstance(raw, dict):
                return
            row = cast(dict[str, object], raw)
            if any(isinstance(row.get(k), (dict, list)) for k in fields):
                return
            remaining = row.get("cooldown_remaining_s")
            if (
                not isinstance(row.get("model_ref"), str)
                or type(row.get("is_primary")) is not bool
                or not isinstance(remaining, (float, int))
                or not 0 <= remaining <= 600
            ):
                return
            candidates.append({k: row.get(k) for k in fields})
        safe = {
            k: status.get(k)
            for k in (
                "slot",
                "primary_ref",
                "primary_issue",
                "active_ref",
                "cooldown_s",
                "failure_threshold",
                "degraded",
            )  # fmt: skip
        }
        if any(isinstance(v, (dict, list)) for v in safe.values()):
            return
        safe["candidates"] = candidates
        self.llm_status = safe
        if self._on_llm_status:
            self._on_llm_status(safe)

    async def _llm_request(self, method: str, params: dict[str, object]) -> ev.CommandAck:
        peer = self._peer
        if not peer or not self.connected:
            return ev.CommandAck(False, "disconnected")
        try:
            return ev.CommandAck.from_dict(await peer.request(method, params))
        except ch.ChannelError:
            return ev.CommandAck(False, "unavailable")
        except ch.RpcError as exc:
            missing = exc.code == ch.RpcErrorCode.METHOD_NOT_FOUND
            return ev.CommandAck(False, "unsupported" if missing else "rpc_error")
        except ProtocolError:
            return ev.CommandAck(False, "invalid_ack")

    async def push_llm_route(self, route: ResolvedRoute) -> ev.CommandAck:
        peer = self._peer
        async with self._llm_lock:
            if peer is not self._peer:
                return ev.CommandAck(False, "disconnected")
            ack = await self._llm_request(Methods.LLM_ROUTE_SET, route.to_dict())
            if peer is self._peer and route.slot == "fast_vlm":
                self.synced_route = route if ack.accepted else None
            return ack

    async def reset_game_llm_health(self) -> ev.CommandAck:
        async with self._llm_lock:
            return await self._llm_request(Methods.LLM_HEALTH_RESET, {})

    async def request_frame_snapshot(
        self, *, max_long_edge: int = 768, jpeg_quality: int = 78
    ) -> ev.FrameSnapshotResult | None:
        peer = self._peer
        if peer is None or not self.connected:
            return None
        try:
            params = ev.FrameSnapshotParams(max_long_edge, jpeg_quality)
            raw = await peer.request(Methods.FRAME_SNAPSHOT, params.to_dict())
            result = ev.FrameSnapshotResult.from_dict(raw)
            return result if result.available and self._peer is peer else None
        except (ch.ChannelError, ch.RpcError, ProtocolError, TimeoutError):
            return None

    def _start_progress(self, goal: ev.GoalSet) -> None:
        if self._progress_goal is not goal:
            self._progress_goal = goal
            self._phase = "starting"
            self._current_step = 0
            self._max_steps = goal.max_steps
            self._recent_steps.clear()
            self._current_plan = ""
            self._recent_milestones.clear()
            self._agenda = ()
            self._session_facts = ()

    def _receive_event(self, raw: object) -> None:
        if not self.connected:
            return
        try:
            event = ev.parse_fast_event(raw)
        except ProtocolError:
            return
        if isinstance(event, ev.StepProgress):
            for goal in (self._goal, self._pending_goal):
                if goal is None or goal.goal_id != event.goal_id:
                    continue
                self._start_progress(goal)
                self._phase = event.phase
                self._current_step = event.step
                self._max_steps = event.max_steps
                if event.action == "plan" and event.summary:
                    self._current_plan = event.summary[:120]
                if event.action == "agenda":
                    self._agenda = _parse_agenda(event.summary)
                    self._session_facts = _parse_facts(event.observation)
                if event.phase == "step_done":
                    self._recent_steps.append(
                        {
                            "step": event.step,
                            "action": event.action,
                            "summary": event.summary[:120],
                            "status": event.status,
                            "observation": event.observation[:140],
                        }
                    )
                if event.action == "milestone" and event.status == "done":
                    if event.summary:
                        self._recent_milestones.append(event.summary[:120])
                    if self._on_event:
                        self._on_event(event)
                elif event.phase == "advising" and event.action == "advisor" and self._on_event:
                    self._on_event(event)
                break
            return
        self.last_event = event
        if isinstance(event, ev.GameVoiceChanged):
            self._voice_state = event.state
            if self._on_event:
                self._on_event(event)
            return
        active = self._goal and self._goal.goal_id == event.goal_id
        starting = self._pending_goal and self._pending_goal.goal_id == event.goal_id
        if isinstance(event, ev.GoalCompleted | ev.GoalStuck | ev.ControlReleased):
            self._last_outcome = event
            if active or starting:
                self._phase = "idle"
                self._progress_goal = None
            if active:
                self._goal = None
            if starting and not (
                active and self._pending_goal and self._pending_goal.replace_active
            ):
                self._pending_goal = None
            if self._pending_decision and self._pending_decision.goal_id == event.goal_id:
                self._pending_decision = None
        elif active or starting:
            if isinstance(event, ev.DecisionNeeded):
                if starting and self._pending_goal and not active:
                    self._start_progress(self._pending_goal)
                self._pending_decision = event
                self._phase = "decision_wait"
            elif isinstance(event, ev.SceneObserved):
                self._screen_kind = event.screen_kind
                line = event.dialogue_line.strip()[:200]
                if line and (not self._narrative or self._narrative[-1] != line):
                    self._narrative.append(line)
            else:
                self._last_highlight = event.summary
        if self._on_event:
            self._on_event(event)

    def _disconnect(self, peer: ch.RpcPeer) -> None:
        if self._peer is not peer:
            return
        had_hello = self._hello is not None
        self._peer = self._hello = self._goal = self._pending_goal = None
        self._pending_decision = self._last_highlight = None
        self._voice_state = self._screen_kind = "unknown"
        self._narrative.clear()
        self._phase = "idle"
        self._current_step = self._max_steps = 0
        self._recent_steps.clear()
        self._current_plan = ""
        self._recent_milestones.clear()
        self._agenda = ()
        self._session_facts = ()
        self._progress_goal = None
        self._paused = False
        self.llm_status = self.synced_route = None
        if self._on_llm_status:
            self._on_llm_status(None)
        if had_hello and self._on_connection:
            self._on_connection(False)

    async def send_command(self, command: ev.SlowCommand) -> ev.CommandAck:
        async with self._commands:
            peer = self._peer
            if peer is None or not self.connected:
                raise ch.ChannelError("closed", "game-agent is not connected")
            self._pending_goal = command if isinstance(command, ev.GoalSet) else None
            if self._pending_goal and self._goal is None:
                self._pending_decision = None
            previous_decision = self._pending_decision
            try:
                reply = await peer.request(Methods.HOST_COMMAND, command.to_dict())
                ack = ev.CommandAck.from_dict(reply)
                if peer is not self._peer:
                    return ack
                pending = self._pending_decision
                if isinstance(command, ev.GoalCancel) and (ack.accepted or ack.reason == "idle"):
                    if ack.reason == "idle":
                        self._goal = None
                    if pending and command.goal_id in (None, pending.goal_id):
                        self._pending_decision = None
                if isinstance(command, ev.DecisionResolved) and (
                    ack.reason in {"idle", "no_pending_decision"}
                    or (ack.accepted and pending and pending.decision_id == command.decision_id)
                ):
                    self._pending_decision = None
                if ack.accepted:
                    if self._pending_goal:
                        self._goal = self._pending_goal
                        self._start_progress(self._goal)
                        if pending and (
                            pending.goal_id != self._goal.goal_id
                            or (self._goal.replace_active and pending is previous_decision)
                        ):
                            self._pending_decision = None
                    elif isinstance(command, (ev.PacingPause, ev.PacingResume)):
                        self._paused = isinstance(command, ev.PacingPause)
                return ack
            except (asyncio.CancelledError, ch.ChannelError, ProtocolError):
                # An unacknowledged goal may already be running on the peer.
                if peer is self._peer and self._pending_goal and self._goal is None:
                    self._goal = self._pending_goal
                raise
            finally:
                self._pending_goal = None

    def snapshot(self) -> GameLinkSnapshot:
        hello, goal, event = self._hello, self._goal or self._pending_goal, self._last_outcome
        detail = None
        if isinstance(event, ev.GoalCompleted):
            detail = event.evidence
        elif isinstance(event, ev.GoalStuck):
            detail = f"{event.reason}: {event.detail}"
        elif isinstance(event, ev.ControlReleased):
            detail = f"{event.reason.value} ({event.verification.value})"
        return GameLinkSnapshot(
            self.connected, hello and hello.game_id, hello and hello.display_name,
            goal and goal.goal_id, goal and goal.description, self._paused,
            event and event.TAG, detail, self._pending_decision, self._last_highlight,
            self._voice_state, self._screen_kind, tuple(self._narrative),
            self._phase, self._current_step, self._max_steps, tuple(self._recent_steps),
            self._current_plan, tuple(self._recent_milestones),
            self._agenda, self._session_facts,
        )  # fmt: skip

    def _unpublish(self, target: str) -> None:
        with suppress(cred.CredError):
            if cred.read_session_info(target) == self._info:
                cred.delete_session_info(target)

    async def close(self) -> None:
        async with self._lifecycle:
            self._closed = True
            try:
                if self._peer:
                    await self._peer.close()
            finally:
                for task in self._hello_tasks:
                    task.cancel()
                await asyncio.gather(*self._hello_tasks, return_exceptions=True)
                await self._resources.aclose()
