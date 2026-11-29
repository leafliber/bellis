import asyncio
import json
import zlib
from dataclasses import replace

import httpx2
import pytest
from bellis_host import BilibiliConfig, BilibiliDanmaku, BilibiliDanmakuClient
from bellis_host import bilibili_proto as p
from websockets.asyncio.server import ServerConnection, serve

CRED = p.BilibiliCredentials("access-id", "access-secret", 17, "auth-code")
ENV = {"BELLIS_BILIBILI_CREDENTIALS": json.dumps(vars(CRED))}
CONFIG = BilibiliConfig(
    enabled=True,
    app_heartbeat_interval_s=0.02,
    ws_heartbeat_interval_s=0.02,
    ws_heartbeat_timeout_s=1,
    reconnect_base_s=0.01,
    max_reconnect_attempts=2,
)


def test_signature_and_redaction():
    headers = p.signed_headers("{}", "ak", "sk", timestamp_s=42, nonce="n")
    digest = "0153b20ad99653c3f5db3f5d3035494512da930c0e2b82e1ced7caee616e0781"
    assert headers["Authorization"] == digest
    assert headers["x-bili-content-md5"] == "99914b932bd37a50b983c5e7c90ae93b"
    assert headers["Accept"] == headers["Content-Type"] == "application/json"
    secrets = [CRED.access_key_id, CRED.access_key_secret, CRED.auth_code, "auth-body"]
    assert all(s not in p.scrub_secrets(" ".join(secrets), secrets) for s in secrets)


def test_credentials():
    assert p.load_bilibili_credentials("target", env=ENV, cred_reader=lambda _: "bad") == CRED
    raw = (
        '{"accessKeyId":"access-id","accessKeySecret":"access-secret",'
        '"appId":17,"authCode":"auth-code"}'
    )
    assert p.load_bilibili_credentials("target", env={}, cred_reader=lambda _: raw) == CRED
    assert p.load_bilibili_credentials("target", env={}, cred_reader=lambda _: None) is None
    for bad in ("", "[]", "{", raw.replace("17", "true"), raw.replace("17", "0")):
        with pytest.raises(p.BilibiliError):
            p.load_bilibili_credentials("target", env={}, cred_reader=lambda _, value=bad: value)


def compressed(data: bytes) -> bytes:
    return p.encode_packet(p.OP_MESSAGE, zlib.compress(data), version=p.VER_ZLIB)


def test_packet_batches_and_limits():
    frame = p.encode_packet(5, "hello", version=p.VER_RAW, sequence=4)
    expected = p.BilibiliPacket(0, 5, 4, b"hello")
    assert p.decode_packets(frame + compressed(frame + frame)) == [expected] * 3
    nested = frame
    for _ in range(p.MAX_DECODE_DEPTH + 1):
        nested = compressed(nested)
    for bad in (
        frame[:8],
        frame[:-1],
        nested,
        compressed(bytes(p.MAX_INFLATED_BYTES + 1)),
        p.encode_packet(5, b"bad", version=2),
        p.encode_packet(5, version=3),
    ):
        with pytest.raises(p.BilibiliError):
            p.decode_packets(bad)


def payload(msg_id: str, *, cmd: str = "LIVE_OPEN_PLATFORM_DM", **fields: object) -> bytes:
    data = {"msg_id": msg_id, "open_id": "viewer", "uname": "name", "msg": "hello", **fields}
    return json.dumps({"cmd": cmd, "data": data}).encode()


def test_intake():
    intake = p.DanmakuIntake(capacity=1)
    for bad in (
        b"[]",
        b"{",
        b"\xff",
        payload("a", dm_type=1),
        payload("a", msg=1),
        payload("a", cmd="LIVE_OPEN_PLATFORM_SEND_GIFT"),
        payload("a", cmd="LIVE_OPEN_PLATFORM_SUPER_CHAT"),
    ):
        assert intake.accept(bad) is None
    assert intake.accept(payload("a")) == BilibiliDanmaku("a", "viewer", "name", "hello")
    assert intake.accept(payload("a")) is None
    assert intake.accept(payload("b")) and intake.accept(payload("a"))


@pytest.mark.parametrize("failure", ["none", "disconnect", "expired", "silent"])
async def test_session_lifecycle(failure: str):
    actions: list[str] = []
    connections: list[bool] = []
    delivered: list[str] = []
    ws_beat = asyncio.Event()
    http_beat = asyncio.Event()
    ready = asyncio.Event()
    round_no = 0

    async def server(ws: ServerConnection):
        nonlocal round_no
        frame = await ws.recv()
        assert isinstance(frame, bytes)
        assert p.decode_packets(frame) == [p.BilibiliPacket(1, 7, 1, b"auth-body")]
        if ws.request and ws.request.path == "/reject":
            await ws.send(p.encode_packet(8, '{"code":-1}'))
            return
        round_no += 1
        raw = p.encode_packet(5, payload("a"), version=0)
        await ws.send(p.encode_packet(8, '{"code":0}') + raw)
        if round_no == 1 and failure == "disconnect":
            return
        if failure == "none" or round_no > 1:
            await ws.send(compressed(p.encode_packet(5, payload("b"))))
        async for frame in ws:
            assert isinstance(frame, bytes) and p.decode_packets(frame)[0].operation == 2
            if failure != "silent" or round_no > 1:
                await ws.send(p.encode_packet(3))
                ws_beat.set()

    async with serve(server, "127.0.0.1", 0) as listener:
        url = f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}"

        def http(req: httpx2.Request) -> httpx2.Response:
            action = req.url.path.removeprefix("/v2/app/")
            actions.append(action)
            game = str(actions.count("start"))
            data = json.loads(req.content)
            if action == "start":
                assert data == {"app_id": 17, "code": CRED.auth_code}
                session = {
                    "game_info": {"game_id": game},
                    "anchor_info": {"room_id": 7},
                    "websocket_info": {
                        "auth_body": "auth-body",
                        "wss_link": [url + "/reject", url],
                    },
                }
                return httpx2.Response(200, json={"code": 0, "data": session})
            if action == "heartbeat":
                assert data == {"game_id": game}
                http_beat.set()
                return httpx2.Response(
                    200, json={"code": 7003 if failure == "expired" and game == "1" else 0}
                )
            assert action == "end" and data == {"app_id": 17, "game_id": game}
            return httpx2.Response(200, json={"code": 7000})

        def accept(dm: BilibiliDanmaku):
            delivered.append(dm.msg_id)
            if dm.msg_id == "b":
                ready.set()

        cfg = replace(CONFIG, ws_heartbeat_timeout_s=0.15) if failure == "silent" else CONFIG
        transport = httpx2.MockTransport(http)
        client = BilibiliDanmakuClient(
            cfg, accept, on_connection=connections.append, env=ENV, transport=transport
        )
        assert client.has_credentials()
        await client.start()
        await client.start()
        try:
            async with asyncio.timeout(4):
                await asyncio.gather(ready.wait(), ws_beat.wait(), http_beat.wait())
            assert client.connected and client.snapshot().room_id == 7
        finally:
            await client.close()
        assert not client.connected and client.snapshot().reconnect_attempts == 0
        assert connections == [True, False] * (1 if failure == "none" else 2)
        assert [a for a in actions if a != "heartbeat"] == ["start", "end"] * round_no
        assert delivered == ["a", "b"]


async def test_retry_limit():
    calls = 0
    stopped = asyncio.Event()

    async def fail(_: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(200, json={"code": 7002, "message": str(vars(CRED))})

    class Transport(httpx2.MockTransport):
        async def aclose(self):
            stopped.set()

    client = BilibiliDanmakuClient(CONFIG, lambda _: None, env=ENV, transport=Transport(fail))
    await client.start()
    try:
        await asyncio.wait_for(stopped.wait(), 2)
        snap = client.snapshot()
        assert calls == 3 and snap.reconnect_attempts == 2 and not snap.connected
        assert snap.last_error == "Bilibili start error 7002"
    finally:
        await client.quiesce()
