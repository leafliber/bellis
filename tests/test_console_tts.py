"""Console speech registry, operator session, and live PCM fallback contracts."""

import asyncio
import json
import re
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from bellis_common.cred import CredError
from bellis_host import (
    ConsoleConfig,
    ConsoleServer,
    HostApp,
    HostConfig,
    HostTtsManager,
    MinimaxConfig,
    StageConfig,
    TtsConfigStore,
)
from test_console_and_slow_agent import Browser, Model, Rig
from test_console_and_slow_agent import rig as rig
from test_stage_and_speech import page
from test_tts_routing import Blocks

KEY = "write-only-test-secret"
LAN = dict(
    id="cosy",
    name="局域网",
    protocol="openai_pcm",
    endpoint="http://192.168.1.50:5081/v1",
    auth_mode="none",
)
VOICE = dict(provider_id="cosy", model="cosyvoice-v3", voice_id="registered", display_name="本地")
ROWS = [{"id": "registered", "name": "本地"}, {"id": "custom voice", "name": "自定义"}]
MAIN = "minimax/default"


@asynccontextmanager
async def logged_in(server: ConsoleServer) -> AsyncGenerator[Browser]:
    await server.start()
    try:
        browser = Browser(server)
        token = server.issue_login_url().split("#token=")[1]
        assert (await browser.api("/api/login", {"token": token}))[0] == 200
        yield browser
    finally:
        await server.close()


@dataclass
class Console:
    browser: Browser
    manager: HostTtsManager
    store: TtsConfigStore
    secrets: dict[str, str]
    calls: list[httpx2.Request]

    async def call(self, path: str, data: dict[str, Any] | None = None, status: int = 200) -> Any:
        code, body = await self.browser.api("/api/tts/" + path, data)
        assert KEY not in json.dumps(body)
        if self.store.path.exists():
            assert KEY not in self.store.path.read_text("utf-8")
        assert code == status, (path, body)
        return body


@pytest.fixture
async def console(rig: Rig, tmp_path: Path) -> AsyncIterator[Console]:
    calls: list[httpx2.Request] = []
    secrets: dict[str, str] = {}
    store = TtsConfigStore(tmp_path / "tts.json")

    def respond(req: httpx2.Request) -> httpx2.Response:
        calls.append(req)
        if req.url.host == "error.example":
            return httpx2.Response(401, text=KEY)
        if req.url.host == "invalid.example":
            return httpx2.Response(200, json={"voices": KEY})
        if req.method == "GET":
            assert req.url.path == "/v1/voices/custom"
            return httpx2.Response(200, json={"voices": ROWS})
        assert req.url.path == "/v1/audio/speech"
        return httpx2.Response(
            200, headers={"X-Sample-Rate": "22050"}, stream=Blocks((b"12" * 50, b"34" * 50))
        )

    def write(target: str, value: str) -> None:
        if target == "unavailable":
            raise CredError(KEY)
        secrets[target] = value

    manager = HostTtsManager(
        store,
        env={},
        cred_reader=secrets.get,
        cred_writer=write,
        cred_deleter=lambda t: secrets.pop(t, None) is not None,
        transport=httpx2.MockTransport(respond),
    )
    rig.speech.tts = manager.client
    try:
        async with logged_in(
            ConsoleServer(rig.safety, director=rig.director, tts_manager=manager)
        ) as browser:
            yield Console(browser, manager, store, secrets, calls)
    finally:
        await manager.close()


async def test_assets_and_session(console: Console, rig: Rig) -> None:
    api = console.browser.api
    code, html = await api("/")
    assert code == 200
    assert re.findall(r'<button id="(tab-[^"]+)" role="tab"[^>]*>([^<]+)', html) == [
        ("tab-live", "运行总控"),
        ("tab-settings", "LLM 设置"),
        ("tab-tts", "TTS 设置"),
        ("tab-data", "记忆与调试"),
    ]
    assert not re.search(r"\s(?:style|on\w+)\s*=", html, re.I)
    for marker in (
        "语音合成（TTS）主备路由",
        'id="pill-tts"',
        'id="tts-route"',
        'aria-controls="tts-panel"',
        'aria-labelledby="tab-tts"',
        'src="/tts.js"',
        'id="tts-probe-result"',
        'id="tts-provider-form"',
        'id="tts-import-panel"',
        'id="tts-voice-form"',
        'id="tts-voice-list"',
        'id="tts-minimax-fields"',
        'id="game-agenda-box"',
        'id="game-facts-box"',
        'id="data-panel"',
    ):
        assert marker in html
    live, after_tts = html.split('<div id="tts-panel"')
    tts_section, _ = after_tts.split('<div id="data-panel"')
    assert 'id="tts-route"' not in live and 'id="tts-route"' in tts_section
    code, js = await api("/tts.js")  # Browser.raw checks CSP and nosniff on every response.
    assert code == 200 and "innerHTML" not in js and "insertAdjacentHTML" not in js
    for path in (
        "provider/save",
        "provider/test",
        "provider/voices/fetch",
        "provider/delete",
        "voice/save",
        "voice/batch-add",
        "voice/delete",
        "route/save",
        "health/reset",
    ):
        assert path in js
    assert 'field(providerForm, "api_key").value = ""' in js and "onSessionEnded" in js
    base = (await api("/console.js"))[1]
    assert all(key in base for key in ("ArrowLeft", "ArrowRight", "Home", "End", "tts_status"))
    assert (await api("/api/tts/config", Cookie=""))[0] == 401
    for headers in ({"X-Bellis-Csrf": ""}, {"Origin": "http://elsewhere"}, {"Host": "elsewhere"}):
        assert (await api("/api/tts/health/reset", {}, **headers))[0] == 403
    assert (await api("/api/tts/config", Origin="http://elsewhere"))[0] == 403
    await console.call("config", {}, 405)
    await console.call("voice/save", status=405)
    async with logged_in(ConsoleServer(rig.safety)) as browser:
        code, body = await browser.api("/api/tts/config")
        assert (code, body["reason"]) == (503, "tts_unavailable")
        assert (await browser.api("/api/status"))[1]["tts_status"] is None


async def test_providers_keys_and_validation(console: Console) -> None:
    call = console.call
    cfg = await call("config")
    assert set(cfg) >= {"providers", "voices", "route", "protocols", "default_endpoints", "status"}
    assert cfg["protocols"] == ["minimax", "openai_pcm"]
    main = cfg["providers"][0]
    assert not main["has_api_key"] and "api_key" not in main
    await call("provider/save", LAN)
    await call(
        "provider/save",
        {
            "id": "second",
            "name": "第二供应商",
            "protocol": "minimax",
            "endpoint": cfg["default_endpoints"]["minimax"],
            "api_key": KEY,
        },
    )
    await call("provider/save", {"id": "minimax", "cred_target": "custom.bellis", "api_key": KEY})
    cfg = (await call("provider/save", {"id": "minimax", "name": "编辑", "api_key": ""}))["config"]
    assert [p["id"] for p in cfg["providers"]] == ["minimax", "cosy", "second"]
    assert cfg["providers"][0]["cred_targets"] == ["custom.bellis", *main["cred_targets"]]
    assert (
        cfg["providers"][0]["api_key_env"] == main["api_key_env"]
        and cfg["providers"][0]["has_api_key"]
    )
    assert console.secrets == {"custom.bellis": KEY, "tts.second.bellis": KEY}
    rotated = KEY + "-rotated"
    cfg = (await call("provider/save", {"id": "minimax", "api_key": rotated}))["config"]
    assert cfg["providers"][0]["cred_targets"] == ["custom.bellis", *main["cred_targets"]]
    assert console.secrets == {"custom.bellis": rotated, "tts.second.bellis": KEY}
    await call("provider/save", {"id": "cosy", "name": "CosyVoice"})
    cfg = (await call("provider/save", {"id": "minimax", "clear_api_key": True}))["config"]
    assert not cfg["providers"][0]["has_api_key"] and "custom.bellis" not in console.secrets
    for target in ("session.bellis", "obs.bellis"):
        for path, options in (
            ("provider/save", {"api_key": KEY}),
            ("provider/save", {"clear_api_key": True}),
            ("provider/test", {}),
            ("provider/voices/fetch", {}),
        ):
            assert (await call(path, {"id": "cosy", "cred_target": target, **options}, 400))[
                "reason"
            ] == "invalid_tts_config"
    for endpoint in ("http://example.org", "http://169.254.1.2", "https://169.254.1.2"):
        for path in ("provider/save", "provider/test", "provider/voices/fetch"):
            await call(path, {"id": "cosy", "endpoint": endpoint}, 400)
    invalid: list[dict[str, Any]] = [
        {"enabled": 1},
        {"cred_targets": []},
        {"api_key_env": "OTHER"},
        {"clear_api_key": "true"},
        {"auth_mode": "unknown"},
        {"protocol": "invalid"},
        {"api_key": []},
    ]
    for data in invalid:
        await call("provider/save", {"id": "cosy", **data}, 400)
    err = await call(
        "provider/save", {"id": "second", "api_key": KEY, "cred_target": "unavailable"}, 503
    )
    assert err["reason"] == "cred_store_error" and console.store.load() == console.manager.config


async def test_provider_probes(console: Console) -> None:
    call = console.call
    draft = {**LAN, "api_key": KEY, "auth_mode": "cred"}
    for saved in (False, True):
        if saved:
            await call("provider/save", draft)
        data = {"provider_id": "cosy"} if saved else draft
        assert await call("provider/voices/fetch", data) == {"ok": True, "voices": ROWS}
        res = (await call("provider/test", data))["result"]
        assert res["ok"] and res["voices_count"] == 2 and res["latency_ms"] >= 0
        res = (
            await call(
                "provider/test",
                {
                    **data,
                    "model": VOICE["model"],
                    "voice_id": "custom",
                    "sample_rate": 16000,
                    "speed": 1.5,
                },
            )
        )["result"]
        assert (
            res["ok"],
            res["tested_voice"],
            res["protocol"],
            res["sample_rate"],
            res["pcm_bytes"],
        ) == (True, "custom", "openai_pcm", 22050, 100)
        req = console.calls[-1]
        assert req.headers["Authorization"] == "Bearer " + KEY
        assert json.loads(req.content) == dict(
            input="测试", voice="custom", model=VOICE["model"], response_format="pcm", speed=1.5
        )
        if not saved:
            assert [p.id for p in console.manager.config.providers] == [
                "minimax"
            ] and not console.secrets
    await call("voice/save", VOICE)
    res = await call("provider/test", {"provider_id": "cosy", "voice_ref": "cosy/registered"})
    assert res["result"]["tested_voice"] == VOICE["voice_id"] and res["ok"]
    await call("provider/test", {"provider_id": "cosy", "voice_ref": MAIN}, 404)
    assert await call("provider/voices/fetch", {"provider_id": "minimax"}) == {
        "ok": False,
        "code": "unsupported",
        "voices": [],
    }
    for host in ("error.example", "invalid.example"):
        assert not (await call("provider/test", {**draft, "endpoint": "https://" + host}))["ok"]
        result = await call("provider/voices/fetch", {**draft, "endpoint": "https://" + host})
        assert not result["ok"] and result["code"] and not result["voices"]
    for method, path in (
        ("test_provider", "provider/test"),
        ("fetch_voices", "provider/voices/fetch"),
    ):
        with patch.object(console.manager, method, AsyncMock(side_effect=TimeoutError(KEY))):
            result = await call(path, draft)
            assert not result["ok"] and "timeout" in str(result)


async def test_voices_batch_routes_and_cascade(console: Console) -> None:
    call = console.call
    await call("provider/save", LAN)
    cfg = (
        await call("voice/save", {**VOICE, "sample_rate": 16000, "speed": 1.2, "timeout_s": 20})
    )["config"]
    first = cfg["voices"][-1]
    assert first["id"] == "cosy/registered" and first["speed"] == 1.2
    advanced = {
        **cfg["voices"][0],
        "vol": 2,
        "pitch": -2,
        "emotion": "happy",
        "language_boost": "auto",
    }
    assert (await call("voice/save", advanced))["config"]["voices"][0] == advanced
    batch = dict(
        provider_id="cosy",
        model=VOICE["model"],
        voices=[*ROWS, ROWS[1]],
        speed=1.0,
        sample_rate=24000,
    )
    res = await call("voice/batch-add", batch)
    assert (res["added"], res["skipped"]) == (1, 2)
    second = res["config"]["voices"][-1]["id"]
    assert " " not in second
    other = await call("voice/batch-add", {**batch, "model": "different"})
    assert (other["added"], other["skipped"]) == (2, 1)
    assert len({v["id"] for v in other["config"]["voices"]}) == 5
    for bad in ([ROWS[0]] * 51, [{"id": "new"}, False], [{"id": "new", "extra": "bad"}]):
        await call("voice/batch-add", {**batch, "voices": bad}, 400)
    assert len(console.manager.config.voices) == 5
    route = dict(primary=first["id"], fallbacks=[MAIN, second], cooldown_s=42, failure_threshold=4)
    cfg = (await call("route/save", route))["config"]
    assert cfg["route"] == route
    installed = console.manager.client.route
    assert [c.voice.id for c in installed.candidates] == [first["id"], MAIN, second]
    assert (installed.cooldown_s, installed.failure_threshold) == (42, 4)
    for path, data in (
        ("voice/delete", {"voice_id": first["id"]}),
        ("provider/delete", {"provider_id": "cosy"}),
    ):
        assert (await call(path, data, 409))["reason"] == "primary_voice_in_use"
    for entity in ("provider", "voice"):
        assert (await call(entity + "/delete", {entity + "_id": "missing"}, 404))[
            "reason"
        ] == "unknown_" + entity
    await call("route/save", {"primary": "missing"}, 404)
    await call("voice/save", {**VOICE, "provider_id": "missing"}, 404)
    for path, data in (
        ("voice/save", {**VOICE, "extra": 2}),
        ("voice/save", {**VOICE, "speed": True}),
        ("route/save", {"fallbacks": "oops"}),
        ("route/save", {"extra": 1}),
        ("health/reset", {"slot": "all"}),
    ):
        await call(path, data, 400)
    cfg = (await call("voice/delete", {"voice_id": second}))["config"]
    assert cfg["route"]["fallbacks"] == [MAIN]
    await call("route/save", {"primary": MAIN, "fallbacks": [first["id"]]})
    cfg = (await call("provider/delete", {"provider_id": "cosy"}))["config"]
    assert cfg["route"]["fallbacks"] == [] and [v["id"] for v in cfg["voices"]] == [MAIN]
    assert (await call("route/save", {"primary": None}))["config"]["status"][
        "primary_issue"
    ] == "unconfigured"


async def test_live_manual_speech_falls_back_and_resets(console: Console, rig: Rig) -> None:
    call, api = console.call, console.browser.api
    assert (await api("/api/control/live", {}))[0] == 409
    await call("provider/save", LAN)
    await call("voice/save", VOICE)
    await call("route/save", {"primary": MAIN, "fallbacks": ["cosy/registered"]})
    code, report = await api("/api/preflight")
    assert code == 200 and report["live_ok"]
    assert [(i["scope"], i["code"]) for i in report["warnings"]] == [("live", "tts_using_fallback")]
    assert "cosy/registered" in report["warnings"][0]["detail"]
    assert (await api("/api/control/live", {}))[0] == 200
    code, speech = await api("/api/speech/say", {"text": "测试。"})
    assert code == 200 and speech["status"] == "completed" and speech["heard_text"] == "测试。"
    assert rig.player.audio.is_set() and len(console.calls) == 1
    req = console.calls[0]
    assert str(req.url) == LAN["endpoint"] + "/audio/speech" and "Authorization" not in req.headers
    assert json.loads(req.content)["voice"] == VOICE["voice_id"]
    status = (await api("/api/status"))[1]
    assert status["mode"] == "live"
    tts = status["tts_status"]
    assert tts["degraded"] and tts["active_ref"] == "cosy/registered" and tts["cooldowns"][MAIN] > 0
    await call("health/reset", {})
    reset = (await api("/api/status"))[1]["tts_status"]
    assert not reset["degraded"] and not reset["cooldowns"] and reset["active_ref"] is None


async def test_host_app_streams_http_pcm_to_stage() -> None:
    received: list[dict[str, Any]] = []
    pcm = bytes(range(200))

    async def serve_pcm(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).lower()
            assert head.startswith(b"post /v1/audio/speech ") and b"authorization:" not in head
            length = re.search(rb"\r\ncontent-length: (\d+)", head)
            assert length
            received.append(json.loads(await reader.readexactly(int(length[1]))))
            writer.write(
                b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n"
                b"X-Sample-Rate: 22050\r\nConnection: close\r\n\r\n"
            )
            for block in (pcm[:100], pcm[100:]):
                writer.write(b"64\r\n" + block + b"\r\n")
                await writer.drain()
            writer.write(b"0\r\n\r\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    app = HostApp(
        HostConfig(
            db_path=Path(":memory:"),
            stage=StageConfig(),
            console=ConsoleConfig(),
            enable_obs=False,
            enable_watchdog=False,
            tts=MinimaxConfig(api_key_env="", cred_targets=()),
        ),
        llm=Model(),
    )
    try:
        info = await app.start()
        browser = Browser(app.console)
        api = browser.api
        assert (await api("/api/login", {"token": info.console_login_url.split("=")[1]}))[0] == 200
        async with (
            await asyncio.start_server(serve_pcm, "127.0.0.1", 0) as http,
            page(app.stage) as ws,
        ):
            endpoint = f"http://127.0.0.1:{http.sockets[0].getsockname()[1]}/v1"
            assert (await api("/api/tts/provider/save", {**LAN, "endpoint": endpoint}))[0] == 200
            assert (await api("/api/tts/voice/save", VOICE))[0] == 200
            route = {"primary": MAIN, "fallbacks": ["cosy/registered"]}
            assert (await api("/api/tts/route/save", route))[0] == 200
            report = (await api("/api/preflight"))[1]
            assert report["live_ok"] and [w["code"] for w in report["warnings"]] == [
                "tts_using_fallback"
            ]
            assert (await api("/api/control/live", {}))[0] == 200
            async with asyncio.timeout(4), asyncio.TaskGroup() as tasks:
                saying = tasks.create_task(api("/api/speech/say", {"text": "本地测试。"}))
                audio = bytearray()
                while True:
                    frame = await ws.recv()
                    if isinstance(frame, bytes):
                        header_size = int.from_bytes(frame[:2], "big")
                        audio.extend(frame[2 + header_size :])
                        continue
                    message = json.loads(frame)
                    if message["kind"] == "begin":
                        assert message["sampleRate"] == 22050
                    if message["kind"] == "end":
                        await ws.send(
                            json.dumps(
                                dict(
                                    kind="ended",
                                    sentenceId=message["sentenceId"],
                                    played=len(audio) // 2,
                                )
                            )
                        )
                        break
            assert audio == pcm
            code, result = saying.result()
            assert code == 200 and result["heard_text"] == "本地测试。"
            assert len(received) == 1 and received[0]["voice"] == VOICE["voice_id"]
            assert (await api("/api/status"))[1]["tts_status"]["active_ref"] == "cosy/registered"
    finally:
        await app.close()
