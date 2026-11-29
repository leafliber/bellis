import asyncio
import json
import struct
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

import pytest
from bellis_host import LoudnessEnvelope, MouthTracker, StageEvent, VtsClient, VtsConfig
from bellis_host.vts import checked_vts_url
from websockets.asyncio.server import ServerConnection, serve


def test_pcm_windows_and_tail() -> None:
    env = LoudnessEnvelope(100, 20)
    assert env.rms_at(0) == 0
    env.append(struct.pack("<3h", 0, 0, -16384))
    assert env.rms_at(1) == 0 and env.rms_at(2) == 0.5 and env.rms_at(3) == 0
    with pytest.raises(ValueError):
        env.append(b"x")
    env.append(struct.pack("<4h", 0, -32768, -32768, 32767))
    assert env.rms_at(2) == env.rms_at(3) == pytest.approx(0.5 / 2**0.5)
    assert env.rms_at(4) == env.rms_at(5) == 1
    assert env.rms_at(6) == 32767 / 32768
    assert env.rms_at(-1) == env.rms_at(7) == 0
    for rate, window in [(0, 20), (-1, 20), (1, 0)]:
        with pytest.raises(ValueError):
            LoudnessEnvelope(rate, window)


def test_cursor_and_delayed_sentence_boundary() -> None:
    env = LoudnessEnvelope(1000, 1)
    env.append(struct.pack("<5h", 0, 8192, 16384, 24576, 32767))
    tracker = MouthTracker(lambda _: env, rms_floor=0.25, rms_ceiling=0.75, extrapolate_max_ms=2)
    assert not tracker.on_event(StageEvent("started", "a"), 10)
    assert tracker.value(11) == 0
    assert tracker.value(100) == 0.5  # Extrapolation stops at sample two.
    tracker.on_event(StageEvent("cursor", "a", 4), 20)
    assert tracker.value(20, lag_ms=2) == 0.5
    assert tracker.value(20, lag_ms=-2) == 1
    tracker.on_event(StageEvent("ended", "a", 5), 21)
    tracker.on_event(StageEvent("started", "b"), 21)
    assert tracker.value(22, lag_ms=2) == 1
    assert tracker.value(23, lag_ms=2) == 0
    assert tracker.on_event(StageEvent("truncated", "b"), 23)
    assert tracker.value(20) == 0  # Ended a was pruned.


def test_stalls_emergency_and_tracking_limit() -> None:
    env = LoudnessEnvelope(1000)
    env.append(struct.pack("<h", -32768) * 100)
    tracker = MouthTracker(lambda sid: None if sid == "missing" else env)
    for t in range(5):
        tracker.on_event(StageEvent("started", str(t)), t)
    assert tracker.value(0) == 0 and tracker.value(1) == 1
    assert tracker.on_event(StageEvent("underrun", "4", 5), 6)
    for played in (4, 5):
        assert not tracker.on_event(StageEvent("cursor", "4", played), 7)
        assert tracker.value(7) == 0
    tracker.on_event(StageEvent("cursor", "4", 6), 8)
    assert not tracker.on_event(StageEvent("heartbeat-ack"), 9)
    assert tracker.value(9) == 1
    assert tracker.on_event(StageEvent("muted"), 9)
    assert tracker.value(9) == 0
    tracker.on_event(StageEvent("started", "missing"), 10)
    assert tracker.value(10) == 0
    tracker.on_event(StageEvent("started", "next"), 11)
    assert tracker.value(11) == 1
    assert tracker.on_event(StageEvent("truncated", "next"), 11)
    assert tracker.value(11) == 0
    tracker.on_event(StageEvent("started", "last"), 12)
    tracker.force_close()
    assert tracker.value(12) == 0


@pytest.mark.parametrize("url", ["ws://127.0.0.1:8001", "ws://localhost:8001"])
def test_loopback_url(url: str) -> None:
    assert checked_vts_url(url) == VtsConfig(url=url).url


@pytest.mark.parametrize(
    "url",
    [
        "ws://example.org:8001",
        "wss://localhost:8001",
        "ws://localhost:0",
        "ws://localhost:65536",
        "ws://localhost:8001?",
        "ws://localhost:8001#x",
        "ws://u@localhost:1",
        "ws://localhost:1\n",
        "ws://localhost:1/path",
    ],
)
def test_bad_url(url: str) -> None:
    with pytest.raises(ValueError):
        VtsConfig(url=url)


@pytest.mark.parametrize(
    "fields",
    [
        {"enabled": 1},
        {"rate_hz": True},
        {"rate_hz": 61},
        {"rms_floor": 0.2},
        {"rms_ceiling": 1.1},
        {"plugin_name": "ab"},
        {"plugin_developer": " " * 4},
        {"mouth_parameter": ""},
        {"extrapolate_max_ms": -1},
        {"k_mouth_ms": -1},
        {"approval_timeout_s": float("nan")},
        {"request_timeout_s": float("inf")},
        {"reconnect_s": 0},
        {"expressions": (("a", ""),)},
        {"expressions": (("a", "1"), ("a", "2"))},
    ],
)
def test_bad_config(fields: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        VtsConfig(**fields)


type Packet = dict[str, Any]
TOKEN = "test-only-secret"
IDENTITY = {"pluginName": "Bellis", "pluginDeveloper": "Bellis project"}


@asynccontextmanager
async def peer() -> AsyncGenerator[tuple[VtsConfig, asyncio.Queue[ServerConnection]], None]:
    sockets = asyncio.Queue[ServerConnection]()

    async def handle(ws: ServerConnection) -> None:
        assert ws.request and "Sec-WebSocket-Extensions" not in ws.request.headers
        sockets.put_nowait(ws)
        await ws.wait_closed()

    async with serve(handle, "127.0.0.1", 0) as server, asyncio.timeout(5):
        port = server.sockets[0].getsockname()[1]
        yield (
            VtsConfig(
                enabled=True,
                url=f"ws://localhost:{port}",
                request_timeout_s=1,
                reconnect_s=0.02,
                expressions=(("neutral", "hk"),),
                reset_expression="neutral",
            ),
            sockets,
        )


async def request(ws: ServerConnection, kind: str) -> Packet:
    raw = await ws.recv()
    assert isinstance(raw, str)
    msg = json.loads(raw)
    assert msg["apiName"] == "VTubeStudioPublicAPI" and msg["apiVersion"] == "1.0"
    assert msg["requestID"].startswith("bellis-") and msg["messageType"] == kind + "Request"
    return msg


async def reply(ws: ServerConnection, req: Packet, data: Packet, *, error: bool = False) -> None:
    kind = "APIError" if error else req["messageType"].removesuffix("Request") + "Response"
    await ws.send(json.dumps({**req, "messageType": kind, "data": data}))


async def auth(ws: ServerConnection, token: str = TOKEN, *, accept: bool = True) -> None:
    req = await request(ws, "Authentication")
    assert req["data"] == {**IDENTITY, "authenticationToken": token}
    await reply(ws, req, {"authenticated": accept})


async def mouth(ws: ServerConnection, value: float) -> Packet:
    req = await request(ws, "InjectParameterData")
    assert req["data"] == {
        "mode": "set",
        "faceFound": True,
        "parameterValues": [{"id": "MouthOpen", "value": value}],
    }
    return req


async def until(condition: Callable[[], bool]) -> None:
    while not condition():
        await asyncio.sleep(0.001)


@pytest.mark.parametrize("stop", ["muted", "truncated", "underrun"])
async def test_stored_token_cursor_and_out_of_band_close(stop: str) -> None:
    env = LoudnessEnvelope(1000, 1)
    env.append(struct.pack("<3h", 0, 0, -32768) + bytes(20))
    now = 90
    async with peer() as (cfg, sockets):
        client = VtsClient(
            cfg,
            env={},
            cred_reader=lambda _: TOKEN,
            cred_writer=lambda _k, _v: None,
            clock_ms=lambda: now,
            presentation_delay_ms=50,
            envelope_lookup=lambda _: env,
        )
        assert not await client.trigger_expression("neutral")
        await client.start()
        await client.start()
        ws = await sockets.get()
        client.on_stage_event(StageEvent("started", "a"))
        now = 100
        client.on_stage_event(StageEvent("cursor", "a", 12))
        await auth(ws)
        await reply(ws, await mouth(ws, 1), {})
        opening = await mouth(ws, 1)
        assert not await client.trigger_expression("unknown")
        client.on_stage_event(StageEvent(stop, "a", 12))
        zero = await mouth(ws, 0)  # Ticker is still waiting for opening's reply.
        await reply(ws, zero, {})
        await asyncio.to_thread(client.force_close_mouth, reset_expression=True)
        await reply(ws, await mouth(ws, 0), {})
        hotkey = await request(ws, "HotkeyTrigger")
        assert hotkey["data"] == {"hotkeyID": "hk"}
        await reply(ws, hotkey, {})
        for rejected in (True, False):
            expression = asyncio.create_task(client.trigger_expression("neutral"))
            hotkey = await request(ws, "HotkeyTrigger")
            await reply(ws, hotkey, {"errorID": 99} if rejected else {}, error=rejected)
            assert await expression is not rejected
        closing = asyncio.create_task(client.close())
        await reply(ws, await mouth(ws, 0), {})
        await closing
        assert opening["requestID"] != zero["requestID"]
        assert not client.connected and not client.ready and sockets.empty()


@pytest.mark.parametrize("old", [None, "expired-token"])
async def test_approval_persistence_and_reconnect(old: str | None) -> None:
    saved: dict[str, str] = {}
    async with peer() as (cfg, sockets):
        client = VtsClient(
            cfg, env={}, cred_reader=lambda k: saved.get(k, old), cred_writer=saved.__setitem__
        )
        await client.start()
        ws = await sockets.get()
        if old:
            await auth(ws, old, accept=False)
        approval = await request(ws, "AuthenticationToken")
        assert approval["data"] == IDENTITY and client.snapshot().awaiting_approval
        await reply(ws, approval, {"authenticationToken": TOKEN})
        await auth(ws)
        await mouth(ws, 0)
        assert saved == {cfg.cred_target: TOKEN} and TOKEN not in repr(client.snapshot())
        await ws.close(1001, TOKEN)
        ws = await sockets.get()
        await auth(ws)
        await mouth(ws, 0)
        assert client.ready and not client.snapshot().awaiting_approval
        closing = asyncio.create_task(client.quiesce())
        await reply(ws, await mouth(ws, 0), {})
        await closing
        await ws.wait_closed()


@pytest.mark.parametrize("denied", [True, False])
async def test_latched_refusals(denied: bool) -> None:
    async with peer() as (cfg, sockets):
        env = {} if denied else {cfg.token_env: TOKEN}
        client = VtsClient(
            cfg, env=env, cred_reader=lambda _: None, cred_writer=lambda _k, _v: None
        )
        await client.start()
        ws = await sockets.get()
        if denied:
            req = await request(ws, "AuthenticationToken")
            await reply(ws, req, {"errorID": 50, "message": TOKEN}, error=True)
            await ws.wait_closed()
            assert client.snapshot().denied and not client.snapshot().awaiting_approval
            await client.start()
        else:
            await auth(ws)
            await reply(ws, await mouth(ws, 0), {"errorID": 454, "message": TOKEN}, error=True)
            await until(lambda: bool(client.snapshot().halted))
            assert "454" in client.snapshot().halted
            client.force_close_mouth()
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.08)
        assert not client.ready and TOKEN not in repr(client.snapshot())
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(sockets.get(), 0.06)
        await client.close()


async def test_disabled() -> None:
    async with peer() as (cfg, sockets):
        client = VtsClient(replace(cfg, enabled=False), env={}, cred_reader=lambda _: None)
        await client.start()
        await client.close()
        assert not client.connected and sockets.empty()
