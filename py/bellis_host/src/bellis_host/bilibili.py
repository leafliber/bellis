"""Supervise one Bilibili game session and its authenticated danmaku stream."""

import asyncio
import json
import logging
import math
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import cast
from urllib.parse import urlsplit

import httpx2
from bellis_common.cred import CredError
from bellis_common.telemetry import JsonlTelemetry
from websockets.asyncio.client import ClientConnection, connect

from . import bilibili_proto as proto

_WS_LOG = logging.Logger("bellis.bilibili.ws")
_WS_LOG.disabled = True


@dataclass(frozen=True)
class BilibiliConfig:
    enabled: bool = False
    endpoint: str = proto.OPEN_LIVE_ENDPOINT
    cred_target: str = proto.DEFAULT_BILIBILI_CRED_TARGET
    credentials_env: str = "BELLIS_BILIBILI_CREDENTIALS"
    app_id: int | None = None
    app_heartbeat_interval_s: float = 20.0
    ws_heartbeat_interval_s: float = 30.0
    ws_heartbeat_timeout_s: float = 45.0
    request_timeout_s: float = 10.0
    reconnect_base_s: float = 2.0
    reconnect_max_s: float = 60.0
    max_reconnect_attempts: int = 10

    def __post_init__(self) -> None:
        proto.checked_url(self.endpoint)
        if type(self.enabled) is not bool:
            raise ValueError("enabled must be boolean")
        if type(self.max_reconnect_attempts) is not int or self.max_reconnect_attempts < 0:
            raise ValueError("max_reconnect_attempts must be a non-negative integer")
        for interval in (
            self.app_heartbeat_interval_s,
            self.ws_heartbeat_interval_s,
            self.ws_heartbeat_timeout_s,
            self.request_timeout_s,
            self.reconnect_base_s,
            self.reconnect_max_s,
        ):
            if type(interval) not in (float, int) or not math.isfinite(interval) or interval <= 0:
                raise ValueError("Bilibili intervals must be finite and positive")


@dataclass(frozen=True)
class BilibiliSnapshot:
    enabled: bool
    connected: bool
    room_id: int | None
    reconnect_attempts: int
    last_error: str


class BilibiliDanmakuClient:
    def __init__(
        self,
        config: BilibiliConfig,
        on_danmaku: Callable[[proto.BilibiliDanmaku], object],
        *,
        on_connection: Callable[[bool], object] | None = None,
        env: Mapping[str, str] | None = None,
        cred_reader: Callable[[str], str | None] | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        telemetry: JsonlTelemetry | None = None,
    ):
        self._cfg, self._env, self._reader = config, env, cred_reader
        self._transport, self._telemetry = transport, telemetry
        self._on_dm, self._on_connection = on_danmaku, on_connection
        self._intake = proto.DanmakuIntake()
        self._task: asyncio.Task[None] | None = None
        self._connected = False
        self._room: int | None = None
        self._attempts, self._error = 0, ""

    def _credentials(self) -> proto.BilibiliCredentials | None:
        return proto.load_bilibili_credentials(
            self._cfg.cred_target,
            env_var=self._cfg.credentials_env,
            app_id_override=self._cfg.app_id,
            env=self._env,
            cred_reader=self._reader,
        )

    def has_credentials(self) -> bool:
        try:
            return self._credentials() is not None
        except (CredError, proto.BilibiliError):
            return False

    @property
    def connected(self) -> bool:
        return self._connected

    def snapshot(self) -> BilibiliSnapshot:
        return BilibiliSnapshot(
            self._cfg.enabled, self.connected, self._room, self._attempts, self._error
        )

    def _connection(self, connected: bool, room: int | None = None) -> None:
        if connected == self.connected:
            return
        self._connected, self._room = connected, room
        if connected:
            self._attempts, self._error = 0, ""
        if self._on_connection:
            self._on_connection(connected)
        if self._telemetry:
            self._telemetry.record("bilibili.connection", attrs={"connected": connected})

    async def start(self) -> None:
        if self._cfg.enabled and (self._task is None or self._task.done()):
            self._attempts, self._error = 0, ""
            self._task = asyncio.create_task(self._supervise())

    async def _supervise(self) -> None:
        try:
            cred = self._credentials()
        except (CredError, proto.BilibiliError):
            cred = None
        if cred is None:
            self._error = "Missing or invalid Bilibili credentials"
            return
        cfg = self._cfg
        api = proto.BilibiliOpenApi(
            cfg.endpoint, cred, transport=self._transport, timeout_s=cfg.request_timeout_s
        )
        delay = cfg.reconnect_base_s
        try:
            while True:
                session = None
                try:
                    session = await api.start(cred.app_id, cred.auth_code)
                    await self._stream(api, session)
                except Exception as exc:
                    secrets = (*cred.secrets(), session.auth_body if session else "")
                    message = "Bilibili connection failed"
                    if isinstance(exc, proto.BilibiliError):
                        message = str(exc)
                    self._error = proto.scrub_secrets(message, secrets)
                finally:
                    if session:
                        end = asyncio.create_task(api.end(cred.app_id, session.game_id))
                        with suppress(Exception):
                            try:
                                await asyncio.shield(end)
                            except asyncio.CancelledError:
                                # Finish the bounded end request even if close races with recovery.
                                with suppress(Exception):
                                    await end
                                raise
                if self._attempts >= cfg.max_reconnect_attempts:
                    return
                if self._attempts == 0:
                    delay = min(cfg.reconnect_base_s, cfg.reconnect_max_s)
                self._attempts += 1
                await asyncio.sleep(delay)
                delay = min(cfg.reconnect_max_s, delay * 2)
        finally:
            await api.close()

    async def _stream(self, api: proto.BilibiliOpenApi, session: proto.BilibiliGameSession) -> None:
        timeout = self._cfg.request_timeout_s
        for url in session.wss_links:
            authenticated = False
            try:
                # Pin the host so websockets rejects cross-origin redirects before authentication.
                async with connect(
                    url,
                    host=urlsplit(url).hostname,
                    proxy=None,
                    logger=_WS_LOG,
                    max_size=proto.MAX_INFLATED_BYTES,
                    ping_interval=None,
                    open_timeout=timeout,
                    close_timeout=timeout,
                ) as ws:
                    async with asyncio.timeout(timeout):
                        await ws.send(proto.encode_packet(proto.OP_AUTH, session.auth_body))
                        packets = await self._read(ws)
                        if not packets or packets[0].operation != proto.OP_AUTH_REPLY:
                            raise proto.BilibiliError("Missing Bilibili auth reply")
                        reply: object = json.loads(packets[0].body)
                        fields = cast(dict[str, object], reply) if isinstance(reply, dict) else {}
                        code = fields.get("code")
                        if type(code) is not int or code != 0:
                            raise proto.BilibiliError("Bilibili WebSocket authentication rejected")
                    authenticated = True
                    try:
                        self._connection(True, session.room_id)
                        self._deliver(packets[1:])
                        await self._run_connected(ws, api, session.game_id)
                    finally:
                        self._connection(False)
            except Exception:
                if authenticated:
                    raise
        raise proto.BilibiliError("Bilibili WebSocket connection or authentication failed")

    async def _read(self, ws: ClientConnection) -> list[proto.BilibiliPacket]:
        frame = await ws.recv()
        if not isinstance(frame, bytes):
            raise proto.BilibiliError("Expected binary Bilibili frame")
        return proto.decode_packets(frame)

    def _deliver(self, packets: list[proto.BilibiliPacket]) -> bool:
        alive = False
        for packet in packets:
            if packet.operation in (proto.OP_HEARTBEAT_REPLY, proto.OP_MESSAGE):
                alive = True
            if packet.operation == proto.OP_MESSAGE and (dm := self._intake.accept(packet.body)):
                self._on_dm(dm)
        return alive

    async def _run_connected(
        self, ws: ClientConnection, api: proto.BilibiliOpenApi, game: str
    ) -> None:
        cfg = self._cfg

        async def receive() -> None:
            async with asyncio.timeout(cfg.ws_heartbeat_timeout_s) as deadline:
                while True:
                    if self._deliver(await self._read(ws)):
                        deadline.reschedule(
                            asyncio.get_running_loop().time() + cfg.ws_heartbeat_timeout_s
                        )

        async def ws_heartbeat() -> None:
            while True:
                await asyncio.sleep(cfg.ws_heartbeat_interval_s)
                await ws.send(proto.encode_packet(proto.OP_HEARTBEAT))

        async def app_heartbeat() -> None:
            while True:
                await asyncio.sleep(cfg.app_heartbeat_interval_s)
                await api.heartbeat(game)

        tasks = [asyncio.create_task(coro) for coro in (receive(), ws_heartbeat(), app_heartbeat())]
        try:
            await asyncio.gather(*tasks)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def close(self) -> None:
        task = self._task
        if task is not None:
            if not task.cancelling():
                task.cancel()
            with suppress(asyncio.CancelledError):
                await task

    quiesce = close
