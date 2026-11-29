"""Bilibili Live Open Platform wire protocol."""

import asyncio
import hashlib
import hmac
import json
import os
import struct
import time
import uuid
import zlib
from collections.abc import Callable, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, cast
from urllib.parse import urlsplit

import httpx2
from bellis_common.cred import read_secret_text

OPEN_LIVE_ENDPOINT = "https://live-open.biliapi.com"
DEFAULT_BILIBILI_CRED_TARGET = "bilibili.bellis"
HEADER_LENGTH = 16
MAX_INFLATED_BYTES = 8 * 1024 * 1024
MAX_DECODE_DEPTH = 4
OP_HEARTBEAT, OP_HEARTBEAT_REPLY, OP_MESSAGE, OP_AUTH, OP_AUTH_REPLY = 2, 3, 5, 7, 8
VER_RAW, VER_CLIENT, VER_ZLIB = 0, 1, 2
ERR_NOT_IN_GAME, ERR_SETTLING, ERR_OCCUPIED, ERR_GAME_EXPIRED = 7000, 7001, 7002, 7003


class BilibiliError(RuntimeError):
    def __init__(self, message: str, code: int | None = None, request_id: str | None = None):
        super().__init__(message)
        self.code, self.request_id = code, request_id


def scrub_secrets(text: str, secrets: Iterable[str]) -> str:
    for secret in sorted(filter(None, secrets), key=len, reverse=True):
        text = text.replace(secret, "[redacted]")
    return text


def _object(value: object) -> dict[str, Any]:
    return cast(dict[str, Any], value) if isinstance(value, dict) else {}


def _string(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BilibiliError("Missing or invalid string field")
    return value


@dataclass(frozen=True, repr=False)
class BilibiliCredentials:
    access_key_id: str
    access_key_secret: str
    app_id: int
    auth_code: str

    def secrets(self) -> tuple[str, ...]:
        return self.access_key_id, self.access_key_secret, self.auth_code


def load_bilibili_credentials(
    cred_target: str,
    *,
    env_var: str = "BELLIS_BILIBILI_CREDENTIALS",
    app_id_override: int | None = None,
    env: Mapping[str, str] | None = None,
    cred_reader: Callable[[str], str | None] | None = None,
) -> BilibiliCredentials | None:
    source = os.environ if env is None else env
    raw = source.get(env_var) or (cred_reader or read_secret_text)(cred_target)
    if raw is None:
        return None
    try:
        obj = _object(json.loads(raw))
    except (ValueError, RecursionError):
        raise BilibiliError("Invalid Bilibili credential JSON") from None
    app_id = app_id_override if app_id_override is not None else obj.get("app_id", obj.get("appId"))
    if type(app_id) is not int or app_id <= 0:
        raise BilibiliError("Invalid Bilibili app ID")
    return BilibiliCredentials(
        _string(obj.get("access_key_id", obj.get("accessKeyId"))),
        _string(obj.get("access_key_secret", obj.get("accessKeySecret"))),
        app_id,
        _string(obj.get("auth_code", obj.get("authCode"))),
    )


def signed_headers(
    body: str, access_key_id: str, access_key_secret: str, *, timestamp_s: int, nonce: str
) -> dict[str, str]:
    headers = {
        "x-bili-accesskeyid": access_key_id,
        "x-bili-content-md5": hashlib.md5(body.encode(), usedforsecurity=False).hexdigest(),
        "x-bili-signature-method": "HMAC-SHA256",
        "x-bili-signature-nonce": nonce,
        "x-bili-signature-version": "1.0",
        "x-bili-timestamp": str(int(timestamp_s)),
    }
    canonical = "\n".join(f"{k}:{v}" for k, v in sorted(headers.items()))
    signature = hmac.digest(access_key_secret.encode(), canonical.encode(), "sha256").hex()
    headers.update(Authorization=signature, Accept="application/json")
    headers["Content-Type"] = "application/json"
    return headers


def checked_url(url: str, *, websocket: bool = False) -> str:
    scheme = "ws" if websocket else "http"
    try:
        parts = urlsplit(url)
        if (
            parts.hostname
            and parts.username is None
            and not parts.fragment
            and (websocket or not parts.query)
            and "\\" not in url
            and not any(c.isspace() or ord(c) < 32 for c in url)
            and parts.port != 0
            and (
                parts.scheme == scheme + "s"
                or (parts.scheme == scheme and parts.hostname in ("localhost", "127.0.0.1"))
            )
        ):
            return url
    except ValueError:
        pass
    raise BilibiliError("Invalid Bilibili endpoint")


@dataclass(frozen=True)
class BilibiliGameSession:
    game_id: str
    auth_body: str = field(repr=False)
    wss_links: tuple[str, ...] = field(repr=False)
    room_id: int | None


class BilibiliOpenApi:
    def __init__(
        self,
        endpoint: str,
        credentials: BilibiliCredentials,
        *,
        timeout_s: float = 10,
        transport: httpx2.AsyncBaseTransport | None = None,
    ):
        self._endpoint = checked_url(endpoint).rstrip("/")
        self._credentials, self._timeout = credentials, timeout_s
        self._http = httpx2.AsyncClient(
            follow_redirects=False, transport=transport, timeout=timeout_s
        )

    async def _post(self, action: str, payload: dict[str, object]) -> dict[str, Any]:
        body = json.dumps(payload, separators=(",", ":"))
        cred = self._credentials
        headers = signed_headers(
            body,
            cred.access_key_id,
            cred.access_key_secret,
            timestamp_s=int(time.time()),
            nonce=uuid.uuid4().hex,
        )
        headers["Accept-Encoding"] = "identity"
        url = f"{self._endpoint}/v2/app/{action}"
        try:
            async with (
                asyncio.timeout(self._timeout),
                self._http.stream("POST", url, content=body.encode(), headers=headers) as response,
            ):
                if not response.is_success:
                    raise BilibiliError(f"Bilibili HTTP status {response.status_code}")
                if response.headers.get("Content-Encoding", "identity") != "identity":
                    raise BilibiliError("Unexpected HTTP content encoding")
                raw = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(raw) + len(chunk) > 1024 * 1024:
                        raise BilibiliError("Oversized Bilibili response")
                    raw.extend(chunk)
            obj = _object(json.loads(raw))
        except (httpx2.HTTPError, TimeoutError, ValueError, RecursionError):
            raise BilibiliError(f"Bilibili {action} request failed") from None
        code = obj.get("code")
        if type(code) is not int:
            raise BilibiliError("Invalid Bilibili API response")
        if code:
            rid = obj.get("request_id")
            request_id = scrub_secrets(rid, cred.secrets()) if isinstance(rid, str) else None
            raise BilibiliError(f"Bilibili {action} error {code}", code, request_id)
        return _object(obj.get("data"))

    async def start(self, app_id: int, auth_code: str) -> BilibiliGameSession:
        data = await self._post("start", {"code": auth_code, "app_id": app_id})
        game = _string(_object(data.get("game_info")).get("game_id"))
        ws = _object(data.get("websocket_info"))
        room = _object(data.get("anchor_info")).get("room_id")
        try:
            links = ws.get("wss_link")
            if not isinstance(links, list) or not links:
                raise BilibiliError("Missing Bilibili WebSocket links")
            urls = tuple(checked_url(_string(x), websocket=True) for x in cast(list[object], links))
            return BilibiliGameSession(
                game, _string(ws.get("auth_body")), urls, room if type(room) is int else None
            )
        except BilibiliError:
            with suppress(BilibiliError):
                await self.end(app_id, game)
            raise

    async def heartbeat(self, game_id: str) -> None:
        await self._post("heartbeat", {"game_id": game_id})

    async def end(self, app_id: int, game_id: str) -> None:
        try:
            await self._post("end", {"app_id": app_id, "game_id": game_id})
        except BilibiliError as exc:
            if exc.code not in (ERR_NOT_IN_GAME, ERR_GAME_EXPIRED):
                raise

    async def close(self) -> None:
        await self._http.aclose()


@dataclass(frozen=True)
class BilibiliPacket:
    version: int
    operation: int
    sequence: int
    body: bytes = field(repr=False)


def encode_packet(
    operation: int, body: bytes | str = b"", *, version: int = VER_CLIENT, sequence: int = 1
) -> bytes:
    payload = body.encode() if isinstance(body, str) else body
    size = HEADER_LENGTH + len(payload)
    return struct.pack("!IHHII", size, HEADER_LENGTH, version, operation, sequence) + payload


def decode_packets(data: bytes, *, depth: int = 0) -> list[BilibiliPacket]:
    packets: list[BilibiliPacket] = []
    remaining = MAX_INFLATED_BYTES

    def decode(batch: bytes, level: int) -> None:
        nonlocal remaining
        if level > MAX_DECODE_DEPTH:
            raise BilibiliError("Excessive Bilibili packet nesting")
        offset = 0
        while offset < len(batch):
            if len(batch) - offset < HEADER_LENGTH:
                raise BilibiliError("Truncated Bilibili header")
            size, header, version, op, seq = struct.unpack_from("!IHHII", batch, offset)
            if not HEADER_LENGTH <= header <= size <= len(batch) - offset:
                raise BilibiliError("Invalid Bilibili packet length")
            body = batch[offset + header : offset + size]
            offset += size
            if version == VER_ZLIB:
                inflater = zlib.decompressobj()
                try:
                    inner = inflater.decompress(body, remaining + 1)
                except zlib.error:
                    raise BilibiliError("Invalid zlib packet") from None
                remaining -= len(inner)
                if remaining < 0 or not inflater.eof or inflater.unused_data:
                    raise BilibiliError("Invalid or oversized zlib packet")
                decode(inner, level + 1)
            elif version in (VER_RAW, VER_CLIENT):
                packets.append(BilibiliPacket(version, op, seq, body))
            else:
                raise BilibiliError("Unsupported Bilibili packet version")

    decode(data, depth)
    return packets


@dataclass(frozen=True)
class BilibiliDanmaku:
    msg_id: str
    viewer_id: str
    viewer_name: str
    text: str
    timestamp: int | None = None


class DanmakuIntake:
    def __init__(self, capacity: int = 1024):
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self._capacity = capacity
        self._seen: dict[str, None] = {}

    def accept(self, payload: bytes) -> BilibiliDanmaku | None:
        try:
            obj = _object(json.loads(payload.decode("utf-8")))
            data = _object(obj.get("data"))
            if obj.get("cmd") != "LIVE_OPEN_PLATFORM_DM" or data.get("dm_type") not in (None, 0):
                return None
            msg_id, viewer, msg = (_string(data.get(k)) for k in ("msg_id", "open_id", "msg"))
        except (ValueError, RecursionError, BilibiliError):
            return None
        if msg_id in self._seen:
            return None
        if len(self._seen) == self._capacity:
            del self._seen[next(iter(self._seen))]
        self._seen[msg_id] = None
        name, stamp = data.get("uname"), data.get("timestamp")
        viewer_name = name if isinstance(name, str) else ""
        timestamp = stamp if type(stamp) is int else None
        return BilibiliDanmaku(msg_id, viewer, viewer_name, msg, timestamp)
