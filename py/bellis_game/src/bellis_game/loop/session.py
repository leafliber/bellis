"""Run bounded goals across authenticated Host connections."""

import asyncio
from collections.abc import Callable
from contextlib import AsyncExitStack, suppress
from dataclasses import dataclass

from bellis_common import agent_events as ev
from bellis_common import channel as ch
from bellis_common.agent_events import AgentLinkMethods as Methods
from bellis_common.cred import CredError, read_session_info
from bellis_common.llm import LlmConfigError, ResolvedRoute
from bellis_common.permit_messages import Empty, InputReleasedParams, Producer, ReleaseReason
from bellis_common.telemetry import JsonlTelemetry
from bellis_common.wire_codec import ProtocolError

from bellis_game.io import FrameRingTornError, RingFrame
from bellis_game.io.protocol import ActionReceiptParams
from bellis_game.perception import GameProfile, OcrEngine, encode_frame
from bellis_game.skills import ActionExecutor, FrameReader

from .advisor import SearchClient, SessionNotebook
from .agent import FastLoop
from .events import ActionRecord, LoopConfig, LoopControl, LoopCore, VisionModel, VoiceMonitor
from .guards import SessionGuards
from .mode_router import ModeRouter
from .takeover import TakeoverObserver


def _observe[**P](callback: Callable[P, None] | None, *args: P.args, **kwargs: P.kwargs) -> None:
    if callback is not None:
        with suppress(Exception):
            callback(*args, **kwargs)


@dataclass(frozen=True, slots=True)
class GameSessionConfig:
    link_cred_target: str | None = ev.DEFAULT_GAME_LINK_TARGET
    link_credentials: ch.ChannelCredentials | None = None
    rpc_timeout_s: float = 2.0
    producer_id: str = ev.GAME_AGENT_ROLE
    loop_config: LoopConfig = LoopConfig()
    reconnect: bool = False
    reconnect_initial_s: float = 0.25
    reconnect_max_s: float = 5.0
    max_reconnect_attempts: int | None = None

    def __post_init__(self) -> None:
        if type(self.reconnect) is not bool:
            raise ValueError("reconnect must be a boolean")
        if not (
            ev.positive_time(self.reconnect_initial_s)
            and ev.positive_time(self.reconnect_max_s)
            and self.reconnect_initial_s <= self.reconnect_max_s
        ):
            raise ValueError("expected finite positive reconnect delays, initial <= max")
        if self.max_reconnect_attempts is not None and not ev.positive_count(
            self.max_reconnect_attempts
        ):
            raise ValueError("max_reconnect_attempts must be a positive integer")
        if not ev.positive_time(self.rpc_timeout_s):
            raise ValueError("rpc_timeout_s must be finite and positive")
        if type(self.producer_id) is not str or not self.producer_id.strip():
            raise ValueError("producer_id must be non-empty")
        if self.link_credentials is None and not self.link_cred_target:
            raise ValueError("game link credentials or target required")

    def credentials(self) -> ch.ChannelCredentials:
        if self.link_credentials is not None:
            return self.link_credentials
        assert self.link_cred_target is not None
        info = read_session_info(self.link_cred_target)
        if info is None:
            raise ch.ChannelError("connect-failed", "game link credential missing")
        return info.credentials()


class GameSession:
    def __init__(
        self,
        core: LoopCore,
        frames: FrameReader,
        vlm: VisionModel,
        profile: GameProfile,
        config: GameSessionConfig = GameSessionConfig(),
        *,
        advisor: VisionModel | None = None,
        searcher: SearchClient | None = None,
        lock_vlm_route: bool = False,
        telemetry: JsonlTelemetry | None = None,
        voice: VoiceMonitor | None = None,
        ocr: OcrEngine | None = None,
        on_step: Callable[[ActionRecord], None] | None = None,
        on_connected: Callable[[], None] | None = None,
        on_disconnected: Callable[[], None] | None = None,
        on_command: Callable[[ev.SlowCommand, ev.CommandAck], None] | None = None,
        on_event: Callable[[ev.FastEvent], None] | None = None,
    ) -> None:
        self._core, self._frames, self._vlm, self._profile = core, frames, vlm, profile
        self._advisor, self._searcher = advisor, searcher
        self._config, self._telemetry, self._voice = config, telemetry, voice
        self._ocr = ocr
        self._lock_vlm_route = lock_vlm_route
        self._on_step = on_step
        self._on_disconnected = on_disconnected
        self._last_voice: ev.GameVoiceChanged | None = None
        self._on_connected, self._on_command, self._on_event = on_connected, on_command, on_event
        self._generation = 0
        self._guards = SessionGuards()
        self._mode_router = ModeRouter(profile.mode_cards)
        self._takeover = TakeoverObserver(frames, ocr)
        self._saved_notebook: tuple[str, SessionNotebook] | None = None
        self._executor: ActionExecutor | None = None
        self._loop: FastLoop | None = None
        self._control: LoopControl | None = None
        self._active_task: asyncio.Task[None] | None = None
        self._goal_id: str | None = None
        self._peer: ch.RpcPeer | None = None
        self._hello_done = False
        self._paused = self._closed = False
        self._goals: asyncio.TaskGroup | None = None
        self._connecting: asyncio.Task[ch.Connection] | None = None
        self._stop_event = asyncio.Event()
        self._finished = asyncio.Event()
        self._finished.set()

    def _next_producer(self) -> Producer:
        self._generation += 1
        return Producer(self._config.producer_id, self._generation)

    def on_receipt(self, rec: ActionReceiptParams) -> None:
        if self._executor:
            self._executor.on_receipt(rec)

    def on_released(self, rel: InputReleasedParams) -> None:
        if self._executor:
            self._executor.on_released(rel)

    def on_voice_changed(self, state: str, reason: str = "") -> None:
        self._last_voice = ev.GameVoiceChanged(state, reason)
        self._emit_event(self._last_voice)

    async def run(self) -> None:
        if self._closed or not self._finished.is_set():
            raise RuntimeError("game session cannot start")
        self._finished.clear()
        cfg = self._config
        attempts, delay = 0, cfg.reconnect_initial_s
        try:
            while not self._closed:
                try:
                    await self._cycle()
                except (ch.ChannelError, ch.RpcError, CredError, OSError):
                    if not cfg.reconnect and not self._closed:
                        raise
                else:
                    if not self._closed:
                        _observe(self._on_disconnected)
                    attempts, delay = 0, cfg.reconnect_initial_s
                if self._closed or not cfg.reconnect:
                    break
                if (
                    cfg.max_reconnect_attempts is not None
                    and attempts >= cfg.max_reconnect_attempts
                ):
                    break
                attempts += 1
                with suppress(TimeoutError):
                    await asyncio.wait_for(self._stop_event.wait(), delay)
                delay = min(delay * 2, cfg.reconnect_max_s)
        finally:
            self._closed = True
            self._finished.set()

    async def _cycle(self) -> None:
        async with AsyncExitStack() as stack:
            creds = self._config.credentials()
            connecting = self._connecting = asyncio.create_task(
                ch.connect(creds.path, ev.GAME_AGENT_ROLE, creds.key)
            )
            try:
                conn = await connecting
            except asyncio.CancelledError:
                connecting.cancel()
                (result,) = await asyncio.gather(connecting, return_exceptions=True)
                if isinstance(result, ch.Connection):
                    await result.close()  # Cancellation raced with a completed connection.
                if self._closed:
                    return
                raise
            finally:
                self._connecting = None
            peer = ch.RpcPeer(conn, timeout=self._config.rpc_timeout_s)
            stack.push_async_callback(peer.close)
            if self._closed:
                return
            self._peer = peer
            stack.callback(self._guards.clear)
            self._goals = await stack.enter_async_context(asyncio.TaskGroup())
            stack.callback(self._cancel_goal)
            stack.callback(peer.handle(Methods.HOST_COMMAND, self._handle_command))
            stack.callback(peer.handle(Methods.FRAME_SNAPSHOT, self._handle_frame_snapshot))
            stack.callback(peer.handle(Methods.LLM_ROUTE_SET, self._handle_llm_route))
            stack.callback(peer.handle(Methods.LLM_HEALTH_RESET, self._handle_llm_reset))
            if setter := getattr(self._vlm, "set_status_callback", None):
                setter(self._send_llm_status)
                stack.callback(setter, None)
            hello = ev.AgentHelloParams(self._profile.game_id, self._profile.display_name)
            try:
                Empty.from_dict(await peer.request(Methods.AGENT_HELLO, hello.to_dict()))
            except (ch.ChannelError, ch.RpcError) as exc:
                handshake_error = exc
            else:
                if self._closed:
                    return
                self._hello_done = True
                self._report_llm_status()
                if self._last_voice:
                    self._send_event(self._last_voice)
                _observe(self._on_connected)
                await asyncio.shield(peer.closed)
                return
        raise handshake_error

    def _send_llm_status(self, status: dict[str, object]) -> None:
        if self._hello_done and self._peer and self._peer.connection.is_open:
            with suppress(ch.ChannelError):
                self._peer.notify(Methods.LLM_STATUS, status)

    def _report_llm_status(self) -> None:
        if snapshot := getattr(self._vlm, "status_snapshot", None):
            self._send_llm_status(snapshot())

    def _handle_llm_route(self, raw: object) -> dict[str, object]:
        try:
            route = ResolvedRoute.from_dict(raw)
        except LlmConfigError:
            return ev.CommandAck(False, "invalid_route").to_dict()
        if route.slot == "slow_director":
            if not (adv_update := getattr(self._advisor, "update_route", None)):
                return ev.CommandAck(False, "unsupported").to_dict()
            adv_update(route)
            if search_update := getattr(self._searcher, "update_route", None):
                search_update(route)
            return ev.CommandAck(True).to_dict()
        if route.slot != "fast_vlm":
            return ev.CommandAck(False, "invalid_route").to_dict()
        if self._lock_vlm_route:
            return ev.CommandAck(False, "cli_override_locked").to_dict()
        if not (update := getattr(self._vlm, "update_route", None)):
            return ev.CommandAck(False, "unsupported").to_dict()
        update(route)
        if not getattr(self._vlm, "set_status_callback", None):
            self._report_llm_status()
        return ev.CommandAck(True).to_dict()

    def _handle_llm_reset(self, raw: object) -> dict[str, object]:
        if raw != {}:
            return ev.CommandAck(False, "invalid_params").to_dict()
        if not (reset := getattr(self._vlm, "reset_health", None)):
            return ev.CommandAck(False, "unsupported").to_dict()
        reset()
        if adv_reset := getattr(self._advisor, "reset_health", None):
            adv_reset()
        if not getattr(self._vlm, "set_status_callback", None):
            self._report_llm_status()
        return ev.CommandAck(True).to_dict()

    def _cancel_goal(self) -> None:
        self._peer = self._goals = None
        self._hello_done = self._paused = False
        self._saved_notebook = None
        self._mode_router = ModeRouter(self._profile.mode_cards)
        if self._control:
            self._control.cancel("host_disconnected")

    async def _handle_frame_snapshot(self, raw: object) -> dict[str, object]:
        try:
            params = ev.FrameSnapshotParams.from_dict(raw)
        except ProtocolError as exc:
            raise ch.RpcError(ch.RpcErrorCode.INVALID_PARAMS, str(exc)) from exc
        try:
            frame = self._frames.read_latest()
        except FrameRingTornError:
            return ev.FrameSnapshotResult(False, reason="torn_frame").to_dict()
        if frame is None:
            return ev.FrameSnapshotResult(False, reason="no_frame").to_dict()
        # Encode the copied pixels off the heartbeat loop.
        result = await asyncio.to_thread(self._encode_snapshot, frame, params)
        return result.to_dict()

    @staticmethod
    def _encode_snapshot(
        frame: RingFrame, params: ev.FrameSnapshotParams
    ) -> ev.FrameSnapshotResult:
        for edge, quality in (
            (params.max_long_edge, params.jpeg_quality),
            (min(640, params.max_long_edge), 55),
        ):
            image = encode_frame(
                frame,
                max_long_edge=edge,
                image_format="jpeg",
                jpeg_quality=quality,
            )
            if len(image.base64_data) <= ev.MAX_SNAPSHOT_BASE64:
                return ev.FrameSnapshotResult(
                    True,
                    frame.frame_number,
                    image.transform.encoded_width,
                    image.transform.encoded_height,
                    image.media_type,
                    image.base64_data,
                )
        return ev.FrameSnapshotResult(False, reason="oversized")

    async def _handle_command(self, raw: object) -> dict[str, object]:
        try:
            cmd = ev.parse_slow_command(raw)
        except ProtocolError as exc:
            raise ch.RpcError(ch.RpcErrorCode.INVALID_PARAMS, str(exc)) from exc
        ack = await self._apply_command(cmd)
        _observe(self._on_command, cmd, ack)
        return ack.to_dict()

    async def _apply_command(self, cmd: ev.SlowCommand) -> ev.CommandAck:
        goals = self._goals
        if self._closed or goals is None:
            return ev.CommandAck(False, "closed")
        if isinstance(cmd, ev.GoalSet):
            if self._control:
                if not cmd.replace_active or self._control.cancelled:
                    return ev.CommandAck(False, "busy")
                assert self._active_task is not None
                control = self._control
                control.cancel("replaced")
                _, pending = await asyncio.wait((self._active_task,), timeout=1.5)
                if pending or self._control or control.cancel_reason != "replaced":
                    return ev.CommandAck(False, "busy")
                if self._closed or self._goals is not goals:
                    return ev.CommandAck(False, "closed")
            self._control = LoopControl()
            if self._paused:
                self._control.pause()
            self._goal_id = cmd.goal_id
            producer = self._next_producer()
            self._executor = ActionExecutor(self._core, self._frames, self._profile, producer)
            resumed_nb: SessionNotebook | None = None
            if (
                cmd.continuous
                and self._saved_notebook is not None
                and self._saved_notebook[0] == cmd.description.strip()
                and self._saved_notebook[1].autonomous == cmd.autonomous
            ):
                resumed_nb = self._saved_notebook[1]
            self._saved_notebook = None
            if (takeover_summary := await self._takeover.finish()) is not None and cmd.continuous:
                if resumed_nb is None:
                    agenda = self._profile.agenda if cmd.autonomous else ()
                    resumed_nb = SessionNotebook.from_goal(cmd, agenda=agenda)
                TakeoverObserver.apply_to_notebook(takeover_summary, resumed_nb)
            loop = FastLoop(
                self._core,
                self._frames,
                self._vlm,
                self._executor,
                self._profile,
                producer,
                advisor=self._advisor,
                searcher=self._searcher,
                notebook=resumed_nb,
                config=self._config.loop_config,
                telemetry=self._telemetry,
                voice=self._voice,
                ocr=self._ocr,
                guards=self._guards,
                mode_router=self._mode_router,
                on_step=lambda record: _observe(self._on_step, record),
                on_event=self._emit_event,
                on_progress=self._send_event,
            )
            self._loop = loop
            self._active_task = goals.create_task(self._run_goal(cmd, loop, self._control))
        elif isinstance(cmd, ev.HintUpdate):
            if self._loop is None or not self._loop.update_hints(
                cmd.hints,
                cmd.avoid,
                scoped_mode_id=cmd.scoped_mode_id,
                scoped_anchor=cmd.scoped_anchor,
            ):
                return ev.CommandAck(False, "idle")
        elif isinstance(cmd, ev.GoalCancel | ev.DecisionResolved):
            if self._control is None:
                return ev.CommandAck(False, "idle")
            if cmd.goal_id is not None and cmd.goal_id != self._goal_id:
                return ev.CommandAck(False, "goal_mismatch")
            if isinstance(cmd, ev.DecisionResolved):
                error = self._control.resolve_decision(cmd)
                return ev.CommandAck(error is None, error or "")
            self._control.cancel(cmd.reason)
        else:
            self._paused = isinstance(cmd, ev.PacingPause)
            if self._control:
                if self._paused:
                    self._control.pause()
                else:
                    self._control.resume()
        return ev.CommandAck(True)

    async def _run_goal(self, goal: ev.GoalSet, loop: FastLoop, control: LoopControl) -> None:
        try:
            outcome = await loop.run_goal(goal, control=control, next_producer=self._next_producer)
        except Exception as exc:
            outcome = ev.GoalStuck(goal.goal_id, "loop_error", type(exc).__name__, 0, None)
        finally:
            if self._goal_id == goal.goal_id:
                self._loop = self._control = self._executor = None
                self._goal_id = self._active_task = None
        recoverable_release = isinstance(outcome, ev.ControlReleased) and outcome.reason in (
            ReleaseReason.TAKEOVER,
            ReleaseReason.FOCUS_LOST,
            ReleaseReason.FRAME_STALE,
        )
        if isinstance(outcome, ev.ControlReleased) and outcome.reason == ReleaseReason.TAKEOVER:
            nb = loop.notebook
            self._takeover.start(
                loop.last_captured_frame,
                mode_id=self._mode_router.active_mode_id,
                screen_anchor=self._mode_router.screen_anchor,
                stuck_milestone=nb.active_milestone() if nb is not None else goal.description,
            )
        if goal.continuous and recoverable_release and loop.notebook is not None:
            self._saved_notebook = (goal.description.strip(), loop.notebook)
        else:
            self._saved_notebook = None
        self._emit_event(outcome)

    def _send_event(self, event: ev.StepProgress | ev.FastEvent) -> None:
        if self._hello_done and self._peer and self._peer.connection.is_open:
            with suppress(ch.ChannelError):
                self._peer.notify(Methods.GAME_EVENT, event.to_dict())

    def _emit_event(self, event: ev.FastEvent) -> None:
        self._send_event(event)
        _observe(self._on_event, event)

    async def close(self) -> None:
        self._closed = True
        self._stop_event.set()
        await self._takeover.close()
        if self._connecting:
            self._connecting.cancel()
        if self._control:
            self._control.cancel("host_disconnected")
        if self._peer:
            await self._peer.close()
        await self._finished.wait()

    quiesce = close
