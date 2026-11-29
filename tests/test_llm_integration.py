"""Exercise routed vision, streamed speech, Host admission and the authenticated game pipe."""

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import httpx2
import pytest
from bellis_common import agent_events as ev
from bellis_common import channel as ch
from bellis_common.llm import (
    ALL_PROTOCOLS,
    LlmConfigError,
    LlmConfigStore,
    LlmMessage,
    LlmProvider,
    LlmRegistryConfig,
    LlmRoutes,
    ProtocolKind,
    RoutedLlmClient,
    SlotRoute,
    default_provider_cred_target,
)
from bellis_common.telemetry import JsonlTelemetry
from bellis_game.loop import GameSession, GameSessionConfig, LoopConfig, cli
from bellis_game.perception import VlmClient, encode_frame
from bellis_host import (
    ConsoleConfig,
    DirectorConfig,
    HostApp,
    HostConfig,
    HostGameLink,
    HostLlmManager,
    HostPreflight,
    RoutedDirectorLlm,
    StageConfig,
)
from test_console_and_slow_agent import Rig
from test_console_and_slow_agent import rig as rig
from test_fast_loop import PROFILE, Frames
from test_game_agent_session import Core
from test_host_game_permit import until
from test_llm_core import KEY, SSE, candidate, delta, frame, route_for, terminator
from test_perception import solid


def registry(protocol: ProtocolKind = "openai_chat") -> LlmRegistryConfig:
    main, backup = candidate(protocol), candidate(protocol, "backup")
    route = SlotRoute("main", ("backup",), cooldown_s=10, failure_threshold=1)
    return LlmRegistryConfig(
        1, (main.provider, backup.provider), (main.model, backup.model), LlmRoutes(route, route)
    )


def completion(protocol: ProtocolKind, text: str) -> httpx2.Response:
    body: dict[str, Any]
    if protocol == "openai_chat":
        body = {"choices": [{"message": {"content": text}, "finish_reason": "stop"}]}
    elif protocol == "openai_responses":
        body = {"output_text": text}
    elif protocol == "anthropic":
        body = {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}
    else:
        body = {"candidates": [{"content": {"parts": [{"text": text}]}, "finishReason": "STOP"}]}
    return httpx2.Response(200, json=body)


@pytest.mark.parametrize("protocol", ALL_PROTOCOLS)
@pytest.mark.parametrize("fault", ["http", "bad_json", "schema"])
async def test_routed_vision(protocol: ProtocolKind, fault: str, tmp_path: Path) -> None:
    route = registry(protocol).resolve_slot("fast_vlm")
    main, backup = route.candidates
    main = replace(main, provider=replace(main.provider, base_url="http://192.168.4.10:8000"))
    route = replace(route, candidates=(main, backup))
    calls: list[str] = []
    image = encode_frame(solid(2, 2))
    states: list[dict[str, Any]] = []

    def changed(snapshot: dict[str, object]) -> None:
        states.append(snapshot)
        raise RuntimeError("observer")

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert image.base64_data in request.content.decode()
        assert "stream" not in json.loads(request.content)
        primary = request.url.host == "192.168.4.10"
        calls.append("main" if primary else "backup")
        if primary and len(calls) == 1:
            if fault == "http":
                return httpx2.Response(503, text="private diagnostic")
            return completion(protocol, "private diagnostic" if fault == "bad_json" else "{}")
        return completion(protocol, '{"ok":true}')

    path = tmp_path / "telemetry"
    with JsonlTelemetry(path) as log:
        async with VlmClient(
            route,
            api_key=KEY,
            telemetry=log,
            on_status_change=changed,
            transport=httpx2.MockTransport(respond),
        ) as client:

            async def observe() -> None:
                result = await client.complete_json(
                    system_prompt="private system",
                    user_text="private user",
                    image=image,
                    required_keys=frozenset({"ok"}),
                )
                assert result.data == {"ok": True}

            await observe()
            assert states[0]["candidates"][0]["in_cooldown"] and states[1]["degraded"]
            assert states[0]["cooldown_s"] == 10 and states[0]["failure_threshold"] == 1
            await observe()
            client.reset_health()
            assert not states[-1]["candidates"][0]["in_cooldown"]
            await observe()
            client.update_route(route_for(backup))
            assert states[-1]["primary_ref"] == "backup"
            await observe()
    assert calls == ["main", "backup", "backup", "main", "backup"]
    raw = path.read_text()
    assert all(t not in raw + json.dumps(states) for t in (KEY, "private", image.base64_data))
    error, success, *_ = [json.loads(line)["attrs"] for line in raw.splitlines()]
    assert ("status_code" in error) == (fault == "http")
    assert ("schema_issue" in error) == (fault == "schema")
    assert success["fallback_from"] == "main" and success["model_ref"] == "backup"
    assert success["attempt"] == 2 and success["protocol"] == protocol and success["is_fallback"]
    assert success["provider_id"] == "backup"


@pytest.mark.parametrize("protocol", ALL_PROTOCOLS)
async def test_routed_speech_incremental_and_429(protocol: ProtocolKind, rig: Rig) -> None:
    release = asyncio.Event()
    calls = 0

    class SpeechStream(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield frame(delta(protocol, '{"action":"speak","text":"第一句。'))
            await release.wait()
            yield frame(delta(protocol, '结束。"}'))
            yield terminator(protocol)

    def respond(_: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx2.Response(429)
        return httpx2.Response(200, headers=SSE, stream=SpeechStream())

    client = RoutedLlmClient(
        registry(protocol).resolve_slot("slow_director"),
        explicit_key=KEY,
        transport=httpx2.MockTransport(respond),
    )
    rig.director.llm = RoutedDirectorLlm(client)
    rig.safety.start_live()
    try:
        async with asyncio.timeout(4):
            turn = asyncio.create_task(rig.director.run_once())
            await rig.player.audio.wait()
            assert not turn.done()
            release.set()
            result = await turn
        assert result.text == "第一句。结束。" and result.action == "speak"
        assert calls == 2 and client.status_snapshot()["active_ref"] == "backup"
    finally:
        release.set()
        await client.close()


@pytest.mark.parametrize("ending", ["failure", "interrupt", "emergency"])
async def test_spoken_prefix_never_retried(ending: str, rig: Rig) -> None:
    fail, closed = asyncio.Event(), asyncio.Event()
    calls = 0

    class Prefix(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield frame(delta("openai_chat", '{"action":"speak","text":"第一句。'))
            await fail.wait()
            raise httpx2.ReadError("interrupted")

        async def aclose(self) -> None:
            closed.set()

    def respond(_: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(200, headers=SSE, stream=Prefix())

    client = RoutedLlmClient(
        registry().resolve_slot("slow_director"),
        explicit_key=KEY,
        transport=httpx2.MockTransport(respond),
    )
    rig.director.llm = RoutedDirectorLlm(client)
    rig.safety.start_live()
    rig.player.hold = True
    try:
        async with asyncio.timeout(4):
            turn = asyncio.create_task(rig.director.run_once())
            await rig.player.audio.wait()
            if ending == "failure":
                fail.set()
            elif ending == "interrupt":
                rig.director.interrupt()
            else:
                await asyncio.to_thread(rig.safety.trigger_emergency, "hotkey")
            assert (await turn).action == ("error" if ending == "failure" else "interrupted")
            await closed.wait()
        assert calls == 1
    finally:
        await client.close()


async def test_registry_crud_and_draft_probes(tmp_path: Path) -> None:
    secrets: dict[str, str] = {}
    calls: list[tuple[str, str]] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        assert request.headers["Authorization"] == "Bearer " + KEY
        calls.append((request.url.host, request.url.path))
        if request.method == "GET":
            return httpx2.Response(200, json={"data": [{"id": "available"}]})
        return completion("openai_chat", "ok")

    store = LlmConfigStore(tmp_path / "registry")
    manager = HostLlmManager(
        store,
        seed=registry(),
        env={},
        cred_reader=secrets.get,
        cred_writer=secrets.__setitem__,
        cred_deleter=lambda t: secrets.pop(t, None) is not None,
        transport=httpx2.MockTransport(respond),
    )
    try:
        p = LlmProvider("extra", "Extra", "openai_chat", "http://192.168.3.4")
        for target in (
            "session.bellis",
            "core.bellis",
            "game-link.bellis",
            "obs.bellis",
            "OBS.BELLIS",
        ):
            with pytest.raises(LlmConfigError):
                await manager.save_provider(p, api_key=KEY, cred_target=target)
            with pytest.raises(LlmConfigError):
                await manager.save_provider(p, clear_api_key=True, cred_target=target)
            with pytest.raises(LlmConfigError):
                replace(p, cred_targets=(target,))
        assert not store.exists() and not secrets
        await manager.save_provider(p, api_key=KEY)
        assert secrets == {default_provider_cred_target(p.id): KEY}
        await manager.save_provider(replace(p, name="Renamed"))
        assert manager.console_snapshot()["providers"][-1]["has_api_key"]
        draft = replace(p, base_url="https://draft.example", cred_targets=("draft-target",))
        assert await manager.fetch_models(p.id, draft=draft) == ["available"]
        assert (await manager.test_provider(p.id, draft=draft, model="probe")).ok
        assert await manager.fetch_models(p.id) == ["available"]
        assert calls == [
            ("draft.example", "/models"),
            ("draft.example", "/chat/completions"),
            ("192.168.3.4", "/models"),
        ]
        model = replace(manager.config.models[0], id="new", provider_id=p.id)
        await manager.save_model(model)
        await manager.save_model(replace(model, display_name="New"))
        route = SlotRoute("main", ("new", "backup"), 15, 3)
        await manager.save_routes(slow_director=route, fast_vlm=route)
        assert manager.slow_client.route == manager.resolve_slot("slow_director")
        for remove in (manager.delete_model, manager.delete_provider):
            with pytest.raises(LlmConfigError, match="primary"):
                await remove("main")
        snap = manager.console_snapshot()
        assert snap["providers"][-1]["has_api_key"] and snap["models"][-1]["display_name"] == "New"
        assert snap["protocols"] == list(ALL_PROTOCOLS)
        assert KEY not in json.dumps(snap) + store.path.read_text()
        await manager.delete_model("new")
        assert manager.config.routes.slow_director.fallbacks == ("backup",)
        await manager.save_model(model)
        await manager.save_routes(fast_vlm=route)
        await manager.save_provider(replace(p, name="Edited"), clear_api_key=True)
        assert not secrets and not manager.console_snapshot()["providers"][-1]["has_api_key"]
        await manager.delete_provider(p.id)
        assert manager.config.routes.fast_vlm.fallbacks == ("backup",)
        assert model.id not in {m.id for m in manager.config.models}
        assert manager.config == store.load()
    finally:
        await manager.close()


async def test_preflight_block_warn_and_recover(rig: Rig) -> None:
    cfg = registry()
    main, backup = cfg.providers
    env: dict[str, str] = {}
    cfg = replace(cfg, providers=(main, replace(backup, api_key_env="BACKUP_KEY")))

    def respond(req: httpx2.Request) -> httpx2.Response:
        if json.loads(req.content)["model"] == "main":
            return httpx2.Response(429)
        return completion("openai_chat", "{}")

    manager = HostLlmManager(seed=cfg, env=env, transport=httpx2.MockTransport(respond))
    permit = Mock(connected=True)
    permit.snapshot.return_value.capture = "capturing"
    preflight = HostPreflight(rig.safety, llm_manager=manager, game_permit=permit)
    try:
        blocked = await preflight.check()
        assert not blocked.live_ok and not blocked.game_ok
        assert {i.code for i in blocked.failed()} == {
            "llm_credential_missing",
            "vlm_credential_missing",
        }
        env["BACKUP_KEY"] = KEY

        async def expect_warnings() -> None:
            report = await preflight.check()
            assert report.live_ok and report.game_ok and not report.failed()
            assert {w.code for w in report.warnings} == {"llm_using_fallback", "vlm_using_fallback"}
            assert all("backup" in w.detail for w in report.warnings)
            assert report.to_dict()["warnings"]

        await expect_warnings()
        await manager.save_provider(replace(main, enabled=False))
        await expect_warnings()
        await manager.save_provider(main)
        env[main.api_key_env] = KEY
        assert not (await preflight.check()).warnings
        await manager.slow_client.complete([LlmMessage("user", "ready")])
        async with VlmClient(
            manager.resolve_slot("fast_vlm"),
            env=env,
            on_status_change=manager.on_llm_status,
            transport=httpx2.MockTransport(respond),
        ) as vlm:
            await vlm.complete_json(system_prompt="", user_text="", image=encode_frame(solid(2, 2)))
            await expect_warnings()
            vlm.reset_health()
        await manager.reset_health("slow_director")
        assert not (await preflight.check()).warnings
    finally:
        await manager.close()


async def _game_process() -> None:
    params = json.loads(sys.stdin.readline())
    credentials = ch.ChannelCredentials(
        params["path"], ch.decode_session_key(params["channel_key"])
    )
    args = cli.build_serve_parser().parse_args(params["argv"])
    route = cli.vlm_route(PROFILE, args)

    def respond(req: httpx2.Request) -> httpx2.Response:
        model = json.loads(req.content)["model"]
        if model == "main":
            return httpx2.Response(429)
        return completion(
            "openai_chat", json.dumps({"action": "done", "observation": "ready", "evidence": model})
        )

    send = ch.Connection.send

    def checked_send(conn: ch.Connection, message: object) -> None:
        assert KEY not in json.dumps(message)
        send(conn, message)

    async with VlmClient(
        route,
        env={"TEST_KEY": KEY, "BELLIS_VLM_API_KEY": KEY},
        transport=httpx2.MockTransport(respond),
    ) as vlm:
        config = GameSessionConfig(
            link_credentials=credentials, loop_config=LoopConfig(max_frame_age_s=30)
        )
        core = Core()
        core.session = GameSession(
            core,
            Frames(),
            vlm,
            PROFILE,
            config,
            lock_vlm_route=args.base_url is not None or args.model is not None,
        )
        with patch.object(ch.Connection, "send", checked_send):
            await core.session.run()


@pytest.mark.parametrize("locked", [False, True])
async def test_pipe_sync_in_game_process(
    locked: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = HostLlmManager(seed=registry(), env={"TEST_KEY": KEY})
    events: asyncio.Queue[ev.FastEvent] = asyncio.Queue()
    link = HostGameLink(
        fast_route_provider=lambda: manager.resolve_slot("fast_vlm"),
        on_llm_status=manager.on_llm_status,
        on_event=events.put_nowait,
    )
    manager.game_link = link
    sent: list[str] = []
    send = ch.Connection.send

    def checked_send(conn: ch.Connection, message: object) -> None:
        encoded = json.dumps(message)
        assert KEY not in encoded
        sent.append(encoded)
        send(conn, message)

    monkeypatch.setattr(ch.Connection, "send", checked_send)
    async with AsyncExitStack() as stack:
        stack.push_async_callback(manager.close)
        await link.start()
        stack.push_async_callback(link.close)
        proc = await asyncio.create_subprocess_exec(
            sys.executable, __file__, stdin=asyncio.subprocess.PIPE
        )

        async def stop() -> None:
            await link.close()
            try:
                assert await asyncio.wait_for(proc.wait(), 5) == 0
            except TimeoutError:
                proc.kill()
                await proc.wait()
                raise

        stack.push_async_callback(stop)
        argv = ["--llm-config", str(tmp_path / "absent.json")]
        if locked:
            argv.extend(["--model", "cli-model"])
        assert proc.stdin
        proc.stdin.write(
            (
                json.dumps(
                    dict(
                        path=link.credentials.path,
                        channel_key=link.credentials.encoded_key,
                        argv=argv,
                    )
                )
                + "\n"
            ).encode()
        )
        await proc.stdin.drain()
        proc.stdin.close()
        await until(lambda: link.llm_status is not None, 8)
        fast = manager.resolve_slot("fast_vlm")
        if locked:
            ack = await link.push_llm_route(fast)
            assert ack == ev.CommandAck(False, "cli_override_locked")
            assert not manager.status_summary()["fast_vlm"]["synced"]
        else:
            await until(lambda: link.synced_route == fast)
            assert manager.status_summary()["fast_vlm"]["synced"]
        assert (await link.send_command(ev.GoalSet("first", "observe"))).accepted

        async def outcome() -> ev.GoalCompleted:
            async with asyncio.timeout(3):
                while True:
                    event = await events.get()
                    if isinstance(event, ev.GoalCompleted):
                        return event
                    assert not isinstance(event, ev.GoalStuck), event

        assert (await outcome()).evidence == ("cli-model" if locked else "backup")
        if not locked:
            summary = manager.status_summary()["fast_vlm"]
            assert (
                summary["degraded"]
                and summary["active_ref"] == "backup"
                and summary["cooldown_remaining_s"] > 0
            )
            await manager.reset_health("all")
            assert manager.status_summary()["fast_vlm"]["cooldown_remaining_s"] == 0
            await manager.save_routes(fast_vlm=SlotRoute("backup", ("main",)))
            await manager.save_model(replace(manager.config.models[1], model="edited"))
            assert (await link.send_command(ev.GoalSet("second", "observe"))).accepted
            assert (await outcome()).evidence == "edited"
            assert manager.status_summary()["fast_vlm"]["active_ref"] == "backup"
        assert any(ev.AgentLinkMethods.LLM_ROUTE_SET in packet for packet in sent)
    assert link.llm_status is None and not manager.status_summary()["fast_vlm"]["synced"]
    assert (
        manager.status_summary()["fast_vlm"]["primary_ref"]
        == manager.config.routes.fast_vlm.primary
    )


def test_cli_overrides_only_primary(tmp_path: Path) -> None:
    store = LlmConfigStore(tmp_path / "router.json")
    store.save(registry("anthropic"))
    args = cli.build_serve_parser().parse_args(
        ["--llm-config", str(store.path), "--base-url", "http://192.168.1.10", "--model", "local"]
    )
    route = cli.vlm_route(PROFILE, args)
    assert route.candidates[0].provider.base_url == "http://192.168.1.10"
    assert (
        route.candidates[0].provider.protocol == "anthropic"
        and route.candidates[0].model.model == "local"
    )
    assert route.candidates[1] == store.load().resolve_slot("fast_vlm").candidates[1]


@pytest.mark.parametrize("location", ["db", "toml", "memory"])
async def test_app_owns_config_and_inherits_legacy_settings(
    tmp_path: Path, location: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "system"))
    default_file = tmp_path / "llm_config.json"
    explicit_file = tmp_path / "custom.json"
    cfg = HostConfig(db_path=tmp_path / "host.db")
    if location == "toml":
        path = tmp_path / "host.toml"
        path.write_text('llm_config_path="custom.json"\ndb_path="host.db"\n')
        cfg = HostConfig.from_toml(path)
        LlmConfigStore(explicit_file).save(registry("anthropic"))
    if location == "memory":
        cfg = replace(cfg, db_path=Path(":memory:"))
    cfg = replace(
        cfg,
        enable_obs=False,
        enable_watchdog=False,
        console=ConsoleConfig(),
        stage=StageConfig(port=0),
        director=DirectorConfig(
            base_url="http://127.0.0.1:8888",
            model="custom",
            max_tokens=42,
            temperature=0.2,
            reasoning_effort="none",
            timeout_s=12.0,
            api_key_env="TEST_LLM_KEY",
            cred_targets=(),
        ),
    )
    app = HostApp(cfg)
    try:
        await app.start()
        manager = app.llm_manager
        assert app.director.llm is manager.slow_streamer
        assert app.preflight.llm_manager is manager and app.preflight.check_llm
        primary = manager.resolve_slot("slow_director").candidates[0]
        if location == "toml":
            assert primary.provider.protocol == "anthropic"
        else:
            assert (
                primary.provider.base_url == cfg.director.base_url
                and primary.provider.cred_targets == ()
            )
            assert primary.provider.api_key_env == "TEST_LLM_KEY"
            assert (
                primary.model.model,
                primary.model.max_tokens,
                primary.model.temperature,
                primary.model.reasoning_effort,
                primary.model.timeout_s,
            ) == ("custom", 42, 0.2, "none", 12)
        await manager.save_model(replace(primary.model, display_name="edited"))
        assert default_file.exists() == (location == "db")
        assert explicit_file.exists() == (location == "toml")
        assert not LlmConfigStore().exists()
    finally:
        await app.close()


if __name__ == "__main__":
    asyncio.run(_game_process())
