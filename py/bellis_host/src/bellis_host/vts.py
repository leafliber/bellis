"""Loopback VTube Studio authentication, mouth injection and whitelisted hotkeys."""

import asyncio
import json
import logging
import math
import os
import re
import time
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from threading import Lock
from typing import Any, cast

from bellis_common.cred import read_secret_text, write_secret_text
from bellis_common.telemetry import JsonlTelemetry
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from .stage import StageEvent
from .vts_mouth import LoudnessEnvelope, MouthTracker, check_mouth_timing

VTS_API_NAME = "VTubeStudioPublicAPI"
VTS_API_VERSION = "1.0"
DEFAULT_VTS_URL = "ws://127.0.0.1:8001"
DEFAULT_VTS_CRED_TARGET = "vts.bellis"
ERR_UNAUTHENTICATED = 8
ERR_TOKEN_DENIED = 50
ERR_PARAM_OCCUPIED = 454
_WS_LOG = logging.Logger("bellis.vts.ws")
_WS_LOG.disabled = True
type Packet = dict[str, Any]


class VtsError(RuntimeError):
    """VTS transport or protocol failure."""


def checked_vts_url(url: str) -> str:
    match = type(url) is str and re.fullmatch(r"ws://(?:127\.0\.0\.1|localhost):([0-9]{1,5})", url)
    if not match or not 1 <= int(match[1]) <= 65535:
        raise ValueError("expected a loopback VTS WebSocket URL with a valid port")
    return url


@dataclass(frozen=True)
class VtsConfig:
    enabled: bool = False
    url: str = DEFAULT_VTS_URL
    cred_target: str = DEFAULT_VTS_CRED_TARGET
    token_env: str = "BELLIS_VTS_TOKEN"
    plugin_name: str = "Bellis"
    plugin_developer: str = "Bellis project"
    mouth_parameter: str = "MouthOpen"
    rate_hz: int = 30
    rms_floor: float = 0.01
    rms_ceiling: float = 0.2
    extrapolate_max_ms: int = 200
    k_mouth_ms: int = 40
    reconnect_s: float = 3.0
    request_timeout_s: float = 2.0
    approval_timeout_s: float = 300.0
    expressions: tuple[tuple[str, str], ...] = ()
    reset_expression: str = ""

    def __post_init__(self) -> None:
        checked_vts_url(self.url)
        check_mouth_timing(self.rms_floor, self.rms_ceiling, self.extrapolate_max_ms)
        if type(self.enabled) is not bool:
            raise ValueError("enabled must be boolean")
        if type(self.rate_hz) is not int or not 1 <= self.rate_hz <= 60:
            raise ValueError("expected integer rate_hz in [1, 60]")
        if type(self.k_mouth_ms) is not int or self.k_mouth_ms < 0:
            raise ValueError("expected nonnegative mouth offset")
        for n in (self.reconnect_s, self.request_timeout_s, self.approval_timeout_s):
            if type(n) not in (int, float) or not 0 < n < math.inf:
                raise ValueError("expected positive finite VTS timeout")
        for name in (self.plugin_name, self.plugin_developer):
            if type(name) is not str or not name.strip() or not 3 <= len(name) <= 32:
                raise ValueError("expected 3 to 32 characters for VTS plugin identity")
        for field in (self.cred_target, self.token_env, self.mouth_parameter):
            if type(field) is not str or not field.strip():
                raise ValueError("expected nonempty VTS configuration string")
        if type(self.expressions) is not tuple or any(
            type(pair) is not tuple
            or len(pair) != 2
            or any(type(s) is not str or not s.strip() for s in pair)
            for pair in self.expressions
        ):
            raise ValueError("expected expression name and hotkey ID pairs")
        if len(self.expressions_dict()) != len(self.expressions):
            raise ValueError("duplicate VTS expression name")
        if type(self.reset_expression) is not str:
            raise ValueError("invalid VTS reset expression")

    def expressions_dict(self) -> dict[str, str]:
        return dict(self.expressions)


@dataclass(frozen=True)
class VtsSnapshot:
    enabled: bool
    connected: bool
    ready: bool
    awaiting_approval: bool
    denied: bool
    halted: str
    last_error: str


@dataclass(frozen=True)
class _Reply:
    data: Packet
    ok: bool
    error_id: int = 0
    message: str = ""


class VtsClient:
    def __init__(
        self,
        config: VtsConfig,
        *,
        envelope_lookup: Callable[[str], LoudnessEnvelope | None] | None = None,
        presentation_delay_ms: int = 0,
        env: Mapping[str, str] | None = None,
        cred_reader: Callable[[str], str | None] | None = None,
        cred_writer: Callable[[str, str], None] | None = None,
        clock_ms: Callable[[], float] | None = None,
        telemetry: JsonlTelemetry | None = None,
    ):
        self._cfg, self._telemetry = config, telemetry
        self._env = os.environ if env is None else env
        self._read_token = cred_reader or read_secret_text
        self._save = cred_writer or write_secret_text
        self._clock = clock_ms or (lambda: time.monotonic() * 1000)
        self._lag = max(0, presentation_delay_ms - config.k_mouth_ms)
        self._tracker = MouthTracker(
            envelope_lookup or (lambda _: None),
            rms_floor=config.rms_floor,
            rms_ceiling=config.rms_ceiling,
            extrapolate_max_ms=config.extrapolate_max_ms,
        )
        self._lock = Lock()
        self._hotkeys = config.expressions_dict()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._task: asyncio.Task[None] | None = None
        self._tasks: asyncio.TaskGroup | None = None
        self._ws: ClientConnection | None = None
        self._pending: dict[str, asyncio.Future[Packet]] = {}
        self._seq = 0
        self._authenticated = self._awaiting = self._denied = self._closed = False
        self._halted = self._error = ""

    @property
    def expressions(self) -> tuple[str, ...]:
        return tuple(sorted(self._hotkeys))

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._closed

    @property
    def ready(self) -> bool:
        return self.connected and self._authenticated and not self._halted

    def snapshot(self) -> VtsSnapshot:
        return VtsSnapshot(
            self._cfg.enabled,
            self.connected,
            self.ready,
            self._awaiting,
            self._denied,
            self._halted,
            self._error,
        )

    async def start(self) -> None:
        if self._cfg.enabled and self._task is None and not self._closed:
            self._loop = asyncio.get_running_loop()
            self._task = self._loop.create_task(self._supervise())

    async def _supervise(self) -> None:
        cfg = self._cfg
        while not self._closed and not self._denied:
            try:
                async with connect(
                    cfg.url,
                    host="127.0.0.1",
                    compression=None,
                    proxy=None,
                    logger=_WS_LOG,
                    open_timeout=cfg.request_timeout_s,
                    close_timeout=cfg.request_timeout_s,
                ) as ws:
                    await self._session(ws)
            except Exception:
                # Peer close reasons, API messages and credential errors may contain secrets.
                self._error = "VTS approval denied" if self._denied else "VTS session failed"
            if not self._denied and not self._closed:
                await asyncio.sleep(cfg.reconnect_s)

    async def _session(self, ws: ClientConnection) -> None:
        self._ws = ws
        async with asyncio.TaskGroup() as tasks:
            self._tasks = tasks
            reader = tasks.create_task(self._read(ws))
            try:
                await self._authenticate()
                self._authenticated, self._error = True, ""
                if self._telemetry:
                    self._telemetry.record("vts.authenticated")
                loop = asyncio.get_running_loop()
                while self.ready:
                    due = loop.time() + 1 / self._cfg.rate_hz
                    with self._lock:
                        value = self._tracker.value(self._clock(), lag_ms=self._lag)
                    await self._inject(value)
                    await asyncio.wait((reader,), timeout=max(0, due - loop.time()))
                await reader
            finally:
                self._tasks = None
                if self._closed and self._ws and self._authenticated and not self._halted:
                    with suppress(VtsError):
                        await self._inject(0.0)
                self._authenticated = False
                reader.cancel()
                self._ws = None

    async def _read(self, ws: ClientConnection) -> None:
        try:
            async for raw in ws:
                packet: Packet = json.loads(raw)
                future = self._pending.get(packet.get("requestID", ""))
                if future is not None and not future.done():
                    future.set_result(packet)
        finally:
            self._ws = None
            for future in self._pending.values():
                if not future.done():
                    future.set_result({})  # Invalid reply wakes callers immediately on disconnect.

    async def _rpc(self, kind: str, data: Packet, timeout: float | None = None) -> _Reply:
        ws = self._ws
        if ws is None:
            raise VtsError("VTS disconnected")
        self._seq += 1
        rid = f"bellis-{self._seq}"
        packet = dict(
            apiName=VTS_API_NAME,
            apiVersion=VTS_API_VERSION,
            requestID=rid,
            messageType=kind + "Request",
            data=data,
        )
        future = self._pending[rid] = asyncio.get_running_loop().create_future()
        try:
            async with asyncio.timeout(timeout or self._cfg.request_timeout_s):
                await ws.send(json.dumps(packet))
                response = await future
        except (WebSocketException, OSError):
            raise VtsError("VTS request failed") from None
        finally:
            self._pending.pop(rid, None)
        result = response.get("data", {})
        if isinstance(result, dict):
            fields = cast(Packet, result)
            if response.get("messageType") == kind + "Response":
                return _Reply(fields, True)
            if response.get("messageType") == "APIError":
                code = fields.get("errorID")
                return _Reply({}, False, code if type(code) is int else -1, f"VTS refused {kind}")
        raise VtsError("Invalid VTS reply")

    async def _authenticate(self) -> None:
        cfg = self._cfg
        identity = {"pluginName": cfg.plugin_name, "pluginDeveloper": cfg.plugin_developer}

        async def accepted(token: str) -> bool:
            reply = await self._rpc("Authentication", {**identity, "authenticationToken": token})
            return reply.ok and reply.data.get("authenticated") is True

        token = self._env.get(cfg.token_env) or self._read_token(cfg.cred_target)
        if token and await accepted(token):
            return
        self._awaiting = True
        try:
            reply = await self._rpc("AuthenticationToken", identity, cfg.approval_timeout_s)
        finally:
            self._awaiting = False
        if not reply.ok:
            self._denied = reply.error_id == ERR_TOKEN_DENIED
            raise VtsError(reply.message)
        token = reply.data.get("authenticationToken")
        if not isinstance(token, str) or not token.strip() or len(token) > 1024:
            raise VtsError("Invalid VTS approval token")
        self._save(cfg.cred_target, token)
        if not await accepted(token):
            raise VtsError("VTS authentication rejected")

    async def _inject(self, value: float) -> None:
        values = [{"id": self._cfg.mouth_parameter, "value": value}]
        data = {"faceFound": True, "mode": "set", "parameterValues": values}
        reply = await self._rpc("InjectParameterData", data)
        if reply.error_id == ERR_UNAUTHENTICATED and self._ws:
            await self._ws.close()
        elif not reply.ok:
            occupied = reply.error_id == ERR_PARAM_OCCUPIED
            self._halted = "Mouth parameter occupied (454)" if occupied else reply.message

    def on_stage_event(self, event: StageEvent) -> None:
        with self._lock:
            close = self._tracker.on_event(event, self._clock())
        if close:
            self._schedule_close(False)

    def force_close_mouth(self, *, reset_expression: bool = False) -> None:
        with self._lock:
            self._tracker.force_close()
        self._schedule_close(reset_expression)

    def _schedule_close(self, reset: bool) -> None:
        ws = self._ws

        def schedule() -> None:
            if self._tasks and self._ws is ws and self.ready:
                self._tasks.create_task(self._close_mouth(reset))

        if self._loop and self.ready:
            self._loop.call_soon_threadsafe(schedule)

    async def _close_mouth(self, reset: bool) -> None:
        if self.ready:
            with suppress(VtsError):
                await self._inject(0.0)
            if reset:
                await self.trigger_expression(self._cfg.reset_expression)

    async def trigger_expression(self, name: str) -> bool:
        hotkey = self._hotkeys.get(name)
        if hotkey and self.ready:
            with suppress(VtsError):
                return (await self._rpc("HotkeyTrigger", {"hotkeyID": hotkey})).ok
        return False

    async def close(self) -> None:
        if not self._closed:
            self._closed = True
            self.force_close_mouth()
            if self._task:
                self._task.cancel()
        if self._task:
            await asyncio.gather(self._task, return_exceptions=True)

    quiesce = close
