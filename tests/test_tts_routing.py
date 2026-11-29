import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import aclosing
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import httpx2
import pytest
from bellis_common import cred, launcher
from bellis_common.llm import SlotReadiness
from bellis_common.telemetry import JsonlTelemetry
from bellis_host import (
    ConsoleConfig,
    CustomVoice,
    HostApp,
    HostConfig,
    HostPreflight,
    HostTtsManager,
    MinimaxConfig,
    OpenAiPcmTtsClient,
    RoutedTtsClient,
    SpeechArbiter,
    SpeechRequest,
    StageConfig,
    TtsChunk,
    TtsConfigError,
    TtsConfigStore,
    TtsError,
    TtsHealthTracker,
    TtsProvider,
    TtsRegistryConfig,
    TtsRoute,
    TtsVoiceProfile,
    checked_tts_endpoint,
    default_tts_cred_target,
    evaluate_tts_readiness,
    fetch_custom_voices,
    resolve_tts_provider_key,
    seed_tts_config,
    tts_provider_has_key,
)
from bellis_host import test_tts_provider as probe
from test_stage_and_speech import Host, packet, page
from test_stage_and_speech import host as host
from websockets.asyncio.server import ServerConnection, serve

LAN = "http://192.168.1.50:5081"
HTTP = TtsProvider("cosy", "CosyVoice", "openai_pcm", LAN + "/v1", auth_mode="none")
VOICE = TtsVoiceProfile("cosy/test", HTTP.id, "cosyvoice-v3", "registered")
ALT = replace(VOICE, id="second", voice_id="backup", display_name="备用")
ROUTE = TtsRoute(VOICE.id, (ALT.id,), cooldown_s=5)
REGISTRY = TtsRegistryConfig(1, (HTTP,), (VOICE, ALT), ROUTE)


def test_endpoint_and_registry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for url in (LAN, LAN + "/v1", "https://speech.example/v1"):
        assert checked_tts_endpoint("openai_pcm", url) == url
    for url in ("ws://127.0.0.1:90", "ws://192.168.1.2/speech", "wss://speech.example"):
        assert checked_tts_endpoint("minimax", url) == url
    for hostpart in (
        "8.8.8.8",
        "169.254.1.2",
        "[fe80::1]",
        "user@localhost",
        "localhost/#",
        "localhost?token=x",
    ):
        for protocol in ("minimax", "openai_pcm"):
            with pytest.raises(TtsConfigError):
                checked_tts_endpoint(
                    protocol, ("ws://" if protocol == "minimax" else "http://") + hostpart
                )
    for target in ("session.bellis", "OBS.BELLIS", " Core.Bellis "):
        with pytest.raises(TtsConfigError):
            replace(HTTP, cred_targets=(target,))
    store = TtsConfigStore(tmp_path / "speech.json")
    assert store.load() == seed_tts_config()
    store.save(REGISTRY)
    assert json.loads(store.path.read_bytes()) == REGISTRY.to_dict()
    assert b"\r" not in store.path.read_bytes() and store.load() == REGISTRY
    with monkeypatch.context() as patch:
        patch.setattr("os.replace", Mock(side_effect=PermissionError))
        with pytest.raises(PermissionError):
            store.save(seed_tts_config())
    assert list(tmp_path.iterdir()) == [store.path] and store.load() == REGISTRY
    for invalid in (
        {"providers": [dict(REGISTRY.to_dict()["providers"][0], api_key="secret")]},
        {"voices": [dict(REGISTRY.to_dict()["voices"][0], sample_rate=True)]},
        {"route": {"fallbacks": ["unknown"]}},
        {"version": True},
        {"providers": "text"},
        {"providers": REGISTRY.to_dict()["providers"] * 2},
        {"route": {"primary": 1}},
    ):
        with pytest.raises(TtsConfigError):
            TtsRegistryConfig.from_dict({**REGISTRY.to_dict(), **invalid})


def test_seed_credentials_readiness() -> None:
    legacy = MinimaxConfig(
        model="custom",
        voice_id="voice",
        sample_rate=32000,
        speed=1.2,
        pitch=-2,
        vol=2,
        cred_targets=("one", "two"),
        api_key_env="TTS_KEY",
    )
    cfg = seed_tts_config(legacy)
    p, v = cfg.providers[0], cfg.voices[0]
    assert (v.model, v.voice_id, v.display_name, v.sample_rate, v.speed, v.pitch, v.vol) == (
        "custom",
        "voice",
        "voice",
        32000,
        1.2,
        -2,
        2,
    )
    assert (p.cred_targets, p.api_key_env, cfg.route.primary) == (("one", "two"), "TTS_KEY", v.id)
    read = Mock(side_effect=[cred.CredError(), " stored "])
    assert resolve_tts_provider_key(p, " explicit ", {"TTS_KEY": "env"}, read) == "explicit"
    assert resolve_tts_provider_key(p, env={"TTS_KEY": "env"}, cred_reader=read) == "env"
    assert resolve_tts_provider_key(HTTP, "explicit", {}, read) == ""
    read.assert_not_called()
    assert resolve_tts_provider_key(p, env={}, cred_reader=read) == "stored"
    assert tts_provider_has_key(HTTP)
    read = Mock(return_value=None)
    assert evaluate_tts_readiness(cfg, env={}, cred_reader=read) == SlotReadiness(
        False, "missing_credentials", None, False
    )
    combined = TtsRegistryConfig(1, (p, HTTP), (v, VOICE), TtsRoute(v.id, (VOICE.id,)))
    assert evaluate_tts_readiness(combined, env={}, cred_reader=read) == SlotReadiness(
        True, "missing_credentials", VOICE.id, True
    )
    assert evaluate_tts_readiness(
        combined, env={"TTS_KEY": "ok"}, cooldowns={v.id: 1}
    ) == SlotReadiness(True, "cooldown", VOICE.id, True)
    assert (
        replace(combined, providers=(replace(p, enabled=False), HTTP)).resolve_route().primary_issue
        == "provider_disabled"
    )
    assert (
        replace(combined, voices=(replace(v, enabled=False), VOICE)).resolve_route().primary_issue
        == "voice_disabled"
    )
    assert TtsRegistryConfig().resolve_route().primary_issue == "unconfigured"


class Blocks(httpx2.AsyncByteStream):
    def __init__(self, parts: tuple[bytes, ...] = (), *, stall: bool = False, fail: bool = False):
        self.parts, self.stall, self.fail = parts, stall, fail
        self.waiting, self.release, self.closed = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for part in self.parts:
            yield part
        if self.stall:
            self.waiting.set()
            await self.release.wait()
        if self.fail:
            raise httpx2.ReadError("sensitive transport details")

    async def aclose(self) -> None:
        self.closed.set()


@pytest.mark.parametrize("credential", [False, True])
async def test_http_stream(credential: bool, tmp_path: Path) -> None:
    p = replace(
        HTTP,
        endpoint=LAN if credential else LAN + "/v1/",
        auth_mode="cred" if credential else "none",
    )
    body = Blocks((b"1", b"23", b"45", b"6"), stall=True)

    def handle(req: httpx2.Request) -> httpx2.Response:
        assert req.method == "POST" and req.url.path == "/v1/audio/speech"
        assert req.headers.get("Authorization") == ("Bearer private-key" if credential else None)
        assert json.loads(req.content) == dict(
            model=VOICE.model,
            voice=VOICE.voice_id,
            speed=1.0,
            input="private text",
            response_format="pcm",
        )
        return httpx2.Response(200, headers={"X-Sample-Rate": "22050"}, stream=body)

    with JsonlTelemetry(tmp_path / "tts.jsonl") as tel:
        client = OpenAiPcmTtsClient(
            p,
            VOICE,
            explicit_key="private-key",
            transport=httpx2.MockTransport(handle),
            telemetry=tel,
        )
        try:
            async with asyncio.timeout(2), aclosing(client.synthesize("private text")) as stream:
                for part in (b"12", b"34", b"56"):
                    assert await anext(stream) == TtsChunk(part, 22050)
                body.release.set()
                assert [part async for part in stream] == []
            assert body.closed.is_set()
        finally:
            await client.close()
    raw = (tmp_path / "tts.jsonl").read_text("utf-8")
    assert "private" not in raw
    assert [json.loads(line)["span"] for line in raw.splitlines()] == [
        "tts.first_audio",
        "tts.synthesize",
    ]


@pytest.mark.parametrize("first", [False, True])
async def test_cancel_closes_stalled_stream(first: bool) -> None:
    body = Blocks((b"12",) if first else (), stall=True)
    client = OpenAiPcmTtsClient(
        HTTP, VOICE, transport=httpx2.MockTransport(lambda req: httpx2.Response(200, stream=body))
    )
    cancel = asyncio.Event()
    try:
        async with asyncio.timeout(2), aclosing(client.synthesize("wait", cancel=cancel)) as stream:
            read = asyncio.create_task(anext(stream, None))
            await body.waiting.wait()
            if first:
                assert await read == TtsChunk(b"12", VOICE.sample_rate)
            cancel.set()
            await body.closed.wait()
            assert (await anext(stream, None) if first else await read) is None
    finally:
        await client.close()


@pytest.mark.parametrize("status", [302, 401, 403, 429, 503])
async def test_http_status_redaction(status: int) -> None:
    calls: list[httpx2.Request] = []

    def handle(req: httpx2.Request) -> httpx2.Response:
        calls.append(req)
        return httpx2.Response(
            status,
            content=b"private phrase and secret",
            headers={"Location": "https://example.com/secret"},
        )

    transport = httpx2.MockTransport(handle)
    client = OpenAiPcmTtsClient(HTTP, VOICE, transport=transport)
    try:
        with pytest.raises(TtsError) as error:
            await anext(client.synthesize("private phrase"))
        assert str(error.value) == f"HTTP {status}" and len(calls) == 1
        assert (error.value.auth, error.value.rate_limited) == (status in (401, 403), status == 429)
        result = await probe(HTTP, voice=VOICE, transport=transport)
        assert not result.ok and result.detail == f"HTTP {status}"
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("body", "rate"),
    [(b"", None), (b"123", None), (b"12", "7999"), (b"12", "96001"), (b"12", "oops")],
)
async def test_invalid_pcm(body: bytes, rate: str | None) -> None:
    client = OpenAiPcmTtsClient(
        HTTP,
        VOICE,
        transport=httpx2.MockTransport(
            lambda req: httpx2.Response(
                200, headers={"X-Sample-Rate": rate} if rate else {}, content=body
            )
        ),
    )
    try:
        with pytest.raises(TtsError):
            _ = [chunk async for chunk in client.synthesize("bad")]
    finally:
        await client.close()


async def test_discovery_and_probes() -> None:
    body = Blocks((b"12",), stall=True)

    def handle(req: httpx2.Request) -> httpx2.Response:
        if req.method == "GET":
            assert req.url.path == "/v1/voices/custom"
            return httpx2.Response(
                200, json={"voices": [{"id": "b", "name": "B"}, {"id": "a"}, {"id": "b"}]}
            )
        assert req.url.path == "/v1/audio/speech" and json.loads(req.content)["input"] == "测试"
        return httpx2.Response(200, stream=body)

    mgr = HostTtsManager(seed=REGISTRY, transport=httpx2.MockTransport(handle))
    try:
        assert await mgr.fetch_voices(HTTP.id) == [CustomVoice("b", "B"), CustomVoice("a", "a")]
        result = await mgr.test_provider(draft=HTTP)
        assert result.ok and result.voices_count == 2 and result.latency_ms >= 0
        result = await mgr.test_provider(HTTP.id, voice=VOICE)
        assert result.ok and (result.sample_rate, result.pcm_bytes) == (24000, 2)
        assert body.closed.is_set()
        with pytest.raises(TtsError, match="does not support"):
            await fetch_custom_voices(seed_tts_config().providers[0])
    finally:
        await mgr.close()


async def test_minimax_probe() -> None:
    closed = asyncio.Event()

    async def server(ws: ServerConnection) -> None:
        assert ws.request and ws.request.headers["Authorization"] == "Bearer probe"
        await ws.send('{"event":"connected_success"}')
        task = await packet(ws)
        assert task["voice_setting"]["voice_id"] == "female-tianmei"
        await ws.send('{"event":"task_started"}')
        assert (await packet(ws))["text"] == "测试"
        assert (await packet(ws))["event"] == "task_flush"
        await ws.send('{"event":"task_continued","data":{"audio":"aabb"}}')
        assert (await packet(ws))["event"] == "task_cancel"
        await ws.send('{"event":"task_canceled"}')
        await ws.send('{"event":"task_flushed"}')
        await ws.wait_closed()
        closed.set()

    async with serve(server, "127.0.0.1", 0) as endpoint, asyncio.timeout(4):
        p = replace(
            seed_tts_config().providers[0],
            endpoint=f"ws://127.0.0.1:{endpoint.sockets[0].getsockname()[1]}",
        )
        result = await probe(p, explicit_key="probe")
        assert result.ok and result.sample_rate == 24000 and result.pcm_bytes == 2
        await closed.wait()


async def test_stage_fallback_and_preflight(host: Host) -> None:
    store, safety, stage = host
    primary = seed_tts_config()
    v = primary.voices[0]
    cfg = TtsRegistryConfig(1, (*primary.providers, HTTP), (v, VOICE), TtsRoute(v.id, (VOICE.id,)))
    mgr = HostTtsManager(
        seed=cfg,
        env={},
        cred_reader=lambda t: None,
        transport=httpx2.MockTransport(
            lambda req: httpx2.Response(200, headers={"X-Sample-Rate": "22050"}, content=b"1234")
        ),
    )
    gate = HostPreflight(safety, tts_manager=mgr)
    arbiter = SpeechArbiter(safety, store, stage, mgr.client)
    try:
        async with page(stage) as ws, asyncio.timeout(3):
            safety.start_live()
            task = asyncio.create_task(arbiter.speak(SpeechRequest("route", "一句。")))
            frames: list[str] = []
            while True:
                raw = await ws.recv()
                if isinstance(raw, bytes):
                    frames.append("pcm")
                    assert raw.endswith(b"1234")
                    continue
                m = json.loads(raw)
                if m["kind"] in ("begin", "timing", "end"):
                    frames.append(m["kind"])
                if m["kind"] == "begin":
                    assert m["sampleRate"] == 22050
                if m["kind"] == "end":
                    await ws.send(
                        json.dumps(dict(kind="ended", sentenceId=m["sentenceId"], played=2))
                    )
                    break
            assert frames == ["begin", "timing", "pcm", "timing", "end"]
            assert (await task).status == "completed" and mgr.status_summary()[
                "active_ref"
            ] == VOICE.id
        for disabled in (False, True):
            await mgr.save_provider(replace(primary.providers[0], enabled=not disabled))
            report = await gate.check()
            assert report.live_ok and not report.failed()
            assert [(w.code, w.detail) for w in report.warnings] == [
                ("tts_using_fallback", f"将使用备用语音 {VOICE.display_name}（{VOICE.id}）")
            ]
        await mgr.save_provider(replace(HTTP, auth_mode="cred"))
        report = await gate.check()
        assert not report.live_ok and [i.code for i in report.failed()] == [
            "tts_credential_missing"
        ]
    finally:
        await arbiter.close()
        await mgr.close()


@pytest.mark.parametrize("failure", ["limit", "network", "server"])
async def test_cooldown_reprobe_reset(failure: str) -> None:
    now = 100.0
    calls: list[str] = []
    healthy = False

    def handle(req: httpx2.Request) -> httpx2.Response:
        voice = json.loads(req.content)["voice"]
        calls.append(voice)
        if voice == VOICE.voice_id and not healthy:
            if failure == "network":
                raise httpx2.ConnectError("private details")
            return httpx2.Response(429 if failure == "limit" else 503)
        return httpx2.Response(200, content=b"00")

    router = RoutedTtsClient(
        REGISTRY.resolve_route(),
        health=TtsHealthTracker(clock=lambda: now),
        transport=httpx2.MockTransport(handle),
    )

    async def speak() -> None:
        assert [c.pcm async for c in router.synthesize("hello")] == [b"00"]

    try:
        await speak()
        if failure == "server":
            assert not router.status_snapshot()["cooldowns"]
            await speak()
        assert router.status_snapshot()["cooldowns"] == {VOICE.id: 5.0}
        calls.clear()
        await speak()
        assert calls == [ALT.voice_id]
        healthy = True
        now += 5
        await speak()
        assert calls[-1] == VOICE.voice_id and not router.status_snapshot()["degraded"]
        healthy = False
        await speak()
        router.reset_health()
        healthy = True
        await speak()
        assert calls[-1] == VOICE.voice_id and not router.status_snapshot()["cooldowns"]
    finally:
        await router.close()


@pytest.mark.parametrize("mode", ["midstream", "cancel", "already_canceled", "update"])
async def test_inflight_boundaries(mode: str) -> None:
    body = Blocks(
        (b"00",) if mode in ("midstream", "update") else (), stall=True, fail=mode == "midstream"
    )
    calls: list[str] = []

    def handle(req: httpx2.Request) -> httpx2.Response:
        calls.append(json.loads(req.content)["voice"])
        return httpx2.Response(200, stream=body)

    mgr = HostTtsManager(seed=REGISTRY, transport=httpx2.MockTransport(handle))
    stop = asyncio.Event()
    try:
        async with (
            asyncio.timeout(2),
            aclosing(mgr.client.synthesize("test", cancel=stop)) as stream,
        ):
            if mode == "already_canceled":
                stop.set()
                assert await anext(stream, None) is None and not calls
                return
            read = asyncio.create_task(anext(stream, None))
            await body.waiting.wait()
            if mode == "cancel":
                stop.set()
                assert await read is None and not mgr.status_summary()["cooldowns"]
            else:
                assert await read == TtsChunk(b"00", 24000)
                if mode == "update":
                    await mgr.save_voice(replace(VOICE, voice_id="new"))
                    assert not body.closed.is_set()
                body.release.set()
                if mode == "midstream":
                    with pytest.raises(TtsError, match="connection failed"):
                        await anext(stream)
                    assert VOICE.id in mgr.status_summary()["cooldowns"]
                else:
                    assert await anext(stream, None) is None
                    assert mgr.status_summary()["active_ref"] is None
            assert calls == [VOICE.voice_id] and body.closed.is_set()
    finally:
        await mgr.close()


async def test_manager_mutations(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    secrets: dict[str, str] = {}
    store = TtsConfigStore(tmp_path / "tts.json")
    mgr = HostTtsManager(
        store,
        seed=REGISTRY,
        env={},
        cred_reader=secrets.get,
        cred_writer=secrets.__setitem__,
        cred_deleter=lambda t: secrets.pop(t, None) is not None,
    )
    p = TtsProvider("extra", "Extra", "openai_pcm", LAN)
    target = default_tts_cred_target(p.id)
    try:
        await mgr.save_provider(p, api_key="saved-secret")
        assert secrets == {target: "saved-secret"}
        assert "saved-secret" not in json.dumps(mgr.console_snapshot()) + store.path.read_text(
            "utf-8"
        )
        assert mgr.console_snapshot()["providers"][1]["has_api_key"]
        with monkeypatch.context() as patch:
            patch.setattr(store, "save", Mock(side_effect=OSError))
            for clear in (False, True):
                with pytest.raises(OSError):
                    await mgr.save_provider(
                        p, api_key=None if clear else "new-key", clear_api_key=clear
                    )
                assert secrets == {target: "saved-secret"} and mgr.config == store.load()
        for target in ("obs.bellis", "session.bellis"):
            with pytest.raises(TtsConfigError):
                await mgr.save_provider(p, api_key="invalid", cred_target=target)
        await mgr.save_provider(p, clear_api_key=True)
        assert not secrets
        v = replace(ALT, provider_id=p.id, id="extra/v")
        await mgr.add_voices((v,))
        await mgr.save_voice(replace(VOICE, display_name="renamed"))
        assert [v.id for v in mgr.config.voices] == [VOICE.id, ALT.id, "extra/v"]
        await mgr.save_route(replace(ROUTE, fallbacks=(ALT.id, v.id)))
        for op in (mgr.delete_voice(VOICE.id), mgr.delete_provider(HTTP.id)):
            with pytest.raises(TtsConfigError, match="primary voice is in use"):
                await op
        await mgr.delete_provider(p.id)
        assert mgr.config.route == ROUTE and mgr.config.providers == (HTTP,)
        await mgr.delete_voice(ALT.id)
        assert not mgr.config.route.fallbacks and store.load() == mgr.config
    finally:
        await mgr.close()


async def test_host_config_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "profile"))
    toml = tmp_path / "host.toml"
    toml.write_text('tts_config_path="alternate.json"\n[tts]\nvoice_id="legacy"', encoding="utf-8")
    cfg = HostConfig.from_toml(toml)
    assert cfg.tts_config_path == tmp_path / "alternate.json"
    cfg = replace(
        cfg, enable_watchdog=False, enable_obs=False, console=ConsoleConfig(), stage=StageConfig()
    )
    for db, explicit in (
        (Path(":memory:"), None),
        (tmp_path / "host.db", None),
        (tmp_path / "host.db", cfg.tts_config_path),
    ):
        app = HostApp(replace(cfg, db_path=db, tts_config_path=explicit))
        try:
            await app.start()
            assert (
                app.speech.tts is app.tts_manager.client
                and app.tts_manager.config.voices[0].voice_id == "legacy"
            )
            await app.tts_manager.save_route(TtsRoute())
        finally:
            await app.close()
        if str(db) != ":memory:":
            assert (
                TtsConfigStore(explicit or tmp_path / "tts_config.json").load().route == TtsRoute()
            )
        assert not TtsConfigStore().exists()
    for mode in ("live", "all"):
        args = launcher.build_parser().parse_args([mode, "--tts-config", str(toml)])
        argv = launcher._host_live_args(args)  # pyright: ignore[reportPrivateUsage]
        assert argv[argv.index("--tts-config") + 1] == str(toml)


async def test_all_cooling_retries_earliest_and_gates_live(host: Host) -> None:
    _, safety, _ = host
    calls: list[str] = []
    healthy = False
    now = 100.0

    def handle(req: httpx2.Request) -> httpx2.Response:
        nonlocal now
        now += 1
        calls.append(json.loads(req.content)["voice"])
        return httpx2.Response(200 if healthy else 429, content=b"12")

    mgr = HostTtsManager(seed=REGISTRY, transport=httpx2.MockTransport(handle))
    mgr.client.health.clock = lambda: now
    gate = HostPreflight(safety, tts_manager=mgr)
    try:
        # Fail the backup first so its cooldown expires before the primary's.
        await mgr.save_route(TtsRoute(ALT.id, (VOICE.id,)))
        with pytest.raises(TtsError):
            await anext(mgr.client.synthesize("first"))
        await mgr.save_route(ROUTE)
        assert calls == [ALT.voice_id, VOICE.voice_id]
        ready = mgr.readiness()
        assert ready == SlotReadiness(True, "cooldown", ALT.id, True)
        report = await gate.check()
        assert report.live_ok and [item.code for item in report.warnings] == ["tts_using_fallback"]
        healthy = True
        assert [chunk.pcm async for chunk in mgr.client.synthesize("retry")] == [b"12"]
        assert calls[-1] == ALT.voice_id
        await mgr.reset_health()
        assert not (await gate.check()).warnings
        await mgr.save_provider(replace(HTTP, auth_mode="cred"))
        report = await gate.check()
        assert not report.live_ok and not report.warnings
        assert [i.detail for i in report.failed()] == ["缺少可用的语音合成凭据"]
    finally:
        await mgr.close()


async def test_emergency_before_first_audio(host: Host) -> None:
    store, safety, stage = host
    stalled = Blocks(stall=True)
    calls: list[str] = []

    def handle(req: httpx2.Request) -> httpx2.Response:
        calls.append(json.loads(req.content)["voice"])
        return httpx2.Response(200, stream=stalled)

    manager = HostTtsManager(seed=REGISTRY, transport=httpx2.MockTransport(handle))
    arbiter = SpeechArbiter(safety, store, stage, manager.client)
    try:
        async with page(stage), asyncio.timeout(3):
            safety.start_live()
            speaking = asyncio.create_task(arbiter.speak(SpeechRequest("estop", "请停。")))
            await stalled.waiting.wait()
            safety.trigger_emergency("hotkey")
            assert (await speaking).status == "interrupted"
            assert stalled.closed.is_set() and calls == [VOICE.voice_id]
            assert not manager.status_summary()["consecutive_failures"]
    finally:
        await arbiter.close()
        await manager.close()


async def test_cooling_fallback_with_missing_primary_key() -> None:
    primary = seed_tts_config()
    main = primary.voices[0]
    cfg = TtsRegistryConfig(1, (*primary.providers, HTTP), (main, VOICE), TtsRoute(VOICE.id))
    statuses = iter((429, 200))
    mgr = HostTtsManager(
        seed=cfg,
        env={},
        cred_reader=lambda t: None,
        transport=httpx2.MockTransport(lambda req: httpx2.Response(next(statuses), content=b"12")),
    )
    try:
        with pytest.raises(TtsError):
            await anext(mgr.client.synthesize("cold"))
        await mgr.save_route(TtsRoute(main.id, (VOICE.id,)))
        assert mgr.readiness() == SlotReadiness(True, "missing_credentials", VOICE.id, True)
        assert [c.pcm async for c in mgr.client.synthesize("retry")] == [b"12"]
    finally:
        await mgr.close()


async def test_minimax_timing_only_failure_keeps_fallback_rate() -> None:
    handshake: list[dict[str, object]] = []

    async def reject(ws: ServerConnection) -> None:
        await ws.send('{"event":"connected_success"}')
        handshake.append(await packet(ws))
        await ws.send('{"event":"task_started"}')
        await packet(ws)
        await packet(ws)
        await ws.send('{"event":"task_continued","data":{"subtitle":{"text":"测试"}}}')
        await ws.send('{"event":"task_failed","base_resp":{"status_code":1004}}')
        await ws.wait_closed()

    async with serve(reject, "127.0.0.1", 0) as server:
        cfg = MinimaxConfig(
            endpoint=f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}",
            subtitle_type="word",
            sample_rate=16000,
        )
        registry = seed_tts_config(cfg)
        mgr = HostTtsManager(
            seed=registry,
            minimax=cfg,
            env={cfg.api_key_env: "key"},
            transport=httpx2.MockTransport(
                lambda req: httpx2.Response(200, headers={"X-Sample-Rate": "22050"}, content=b"12")
            ),
        )
        try:
            await mgr.save_provider(HTTP)
            await mgr.save_voice(VOICE)
            await mgr.save_route(replace(registry.route, fallbacks=(VOICE.id,)))
            assert [c async for c in mgr.client.synthesize("测试")] == [TtsChunk(b"12", 22050)]
            assert len(handshake) == 1 and handshake[0]["subtitle_type"] == "word"
            assert registry.route.primary in mgr.status_summary()["cooldowns"]
        finally:
            await mgr.close()
