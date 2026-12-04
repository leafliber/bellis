"""Operator HTTP contract, credential redaction and live route delivery."""

import asyncio
import json
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx2
import pytest
from bellis_common import cred
from bellis_common.llm import ALL_PROTOCOLS, DEFAULT_BASE_URLS, LlmConfigStore, LlmMessage
from bellis_game.loop import GameSession, GameSessionConfig
from bellis_game.perception import VlmClient, encode_frame
from bellis_host import ConsoleServer, HostGameLink, HostLlmManager
from test_console_and_slow_agent import Browser, Rig
from test_console_and_slow_agent import rig as rig
from test_fast_loop import PROFILE, Frames
from test_game_agent_session import Core
from test_host_game_permit import until
from test_llm_core import KEY
from test_llm_integration import completion, registry
from test_perception import solid


@dataclass
class Console:
    manager: HostLlmManager
    browser: Browser
    secrets: dict[str, str]
    calls: list[httpx2.Request]
    store: LlmConfigStore

    async def request(
        self, path: str, data: dict[str, Any] | None = None, status: int = 200
    ) -> Any:
        code, result = await self.browser.api("/api/llm/" + path, data)
        assert KEY not in json.dumps(result) and "private diagnostic" not in json.dumps(result)
        assert code == status, (path, result)
        return result


@pytest.fixture
async def console(rig: Rig, tmp_path: Path) -> AsyncIterator[Console]:
    secrets: dict[str, str] = {}
    calls: list[httpx2.Request] = []

    def respond(request: httpx2.Request) -> httpx2.Response:
        calls.append(request)
        if request.url.host == "error.example":
            return httpx2.Response(401, text="private diagnostic " + KEY)
        if request.url.host == "slow.example":
            raise httpx2.ReadTimeout("private diagnostic " + KEY)
        if request.method == "GET":
            return httpx2.Response(200, json={"data": [{"id": "alpha"}, {"id": "beta"}]})
        return completion("openai_chat", "{}")

    def write(target: str, value: str) -> None:
        if target == "unavailable":
            raise cred.CredError("private diagnostic " + KEY)
        secrets[target] = value

    store = LlmConfigStore(tmp_path / "registry.json")
    manager = HostLlmManager(
        store,
        seed=registry(),
        env={},
        cred_reader=secrets.get,
        cred_writer=write,
        cred_deleter=lambda target: secrets.pop(target, None) is not None,
        transport=httpx2.MockTransport(respond),
    )
    rig.director.llm = manager.slow_streamer
    server = ConsoleServer(rig.safety, director=rig.director, llm_manager=manager)
    try:
        await server.start()
        browser = Browser(server)
        token = server.issue_login_url().split("=")[1]
        assert (await browser.api("/api/login", {"token": token}))[0] == 200
        yield Console(manager, browser, secrets, calls, store)
    finally:
        await server.close()
        await manager.close()


async def test_console_assets_and_auth(console: Console, rig: Rig) -> None:
    api = console.browser.api
    code, html = await api("/")
    assert code == 200 and 'role="tablist"' in html and html.count('role="tabpanel"') == 4
    for text in (
        "运行总控",
        "LLM 设置",
        "LLM 模型槽位与备用路由",
        "preflight-warnings",
        "route-template",
        "provider-form",
        "model-form",
        'type="password"',
        "清除已存密钥",
        'src="/llm.js"',
    ):
        assert text in html
    live, rest = html.split('<div id="settings-panel"')
    settings, _ = rest.split('<div id="tts-panel"')
    assert 'id="pill-llm-slow"' in live and 'id="pill-llm-fast"' in live
    assert 'id="llm-routes"' not in live and 'id="provider-form"' not in live
    assert 'id="llm-routes"' in settings and 'id="provider-form"' in settings
    ids = re.findall(r'\bid="([^"]+)"', html)
    assert len(ids) == len(set(ids)) and "style=" not in html and not re.search(r"\son\w+=", html)
    for asset in ("game.js", "llm.js", "console.js"):
        code, js = await api("/" + asset)  # Browser.raw also verifies CSP and nosniff.
        assert code == 200 and "innerHTML" not in js and "insertAdjacentHTML" not in js
        assert "window.BellisConsole" in js
        if asset == "llm.js":
            for path in (
                "provider/save",
                "provider/test",
                "provider/models/fetch",
                "provider/delete",
                "model/save",
                "model/batch-add",
                "model/delete",
                "routes/save",
                "health/reset",
            ):
                assert path in js
        elif asset == "console.js":
            assert "通过（备用）" in js and "button, input, textarea, select" in js
    assert (await api("/api/llm/config", Cookie=""))[0] == 401
    for headers in ({"X-Bellis-Csrf": ""}, {"Origin": "http://elsewhere"}, {"Host": "elsewhere"}):
        assert (await api("/api/llm/health/reset", {"slot": "all"}, **headers))[0] == 403
    assert (await api("/api/llm/config", Origin="http://elsewhere"))[0] == 403
    await console.request("config", {}, 405)
    await console.request("model/save", status=405)
    isolated = ConsoleServer(rig.safety)
    try:
        await isolated.start()
        other = Browser(isolated)
        await other.api("/api/login", {"token": isolated.issue_login_url().split("=")[1]})
        assert (await other.api("/api/llm/config"))[0] == 503
        assert (await other.api("/api/status"))[1]["llm_status"] is None
    finally:
        await isolated.close()


async def test_providers_and_credentials(console: Console) -> None:
    call = console.request
    cfg = await call("config")
    assert cfg["protocols"] == list(ALL_PROTOCOLS) and cfg["default_base_urls"] == DEFAULT_BASE_URLS
    assert {"providers", "models", "routes", "health", "status"} <= cfg.keys()
    assert all(not p["has_api_key"] and "api_key" not in p for p in cfg["providers"])
    for protocol in ALL_PROTOCOLS:
        row = dict(id=protocol, name=protocol, protocol=protocol, base_url="http://192.168.1.7/v1")
        result = await call("provider/save", {**row, "api_key": KEY})
        assert result["config"]["providers"][-1]["has_api_key"]
    for protocol in ALL_PROTOCOLS:
        await call("provider/save", {"id": protocol, "name": "edited", "api_key": ""})
    await call("provider/save", {"id": "main", "cred_target": "ark.bellis", "api_key": KEY})
    cfg = (await call("provider/save", {"id": "main", "name": "new name"}))["config"]
    assert [p["id"] for p in cfg["providers"]] == ["main", "backup", *ALL_PROTOCOLS]
    assert cfg["providers"][0]["api_key_env"] == "TEST_KEY"
    assert cfg["providers"][0]["cred_targets"] == ["ark.bellis"]
    assert console.secrets["ark.bellis"] == KEY and KEY not in console.store.path.read_text()
    cfg = (await call("provider/save", {"id": "main", "clear_api_key": True}))["config"]
    assert not cfg["providers"][0]["has_api_key"] and "ark.bellis" not in console.secrets
    for target in ("obs.bellis", "session.bellis"):
        for op in ({"api_key": KEY}, {"clear_api_key": True}):
            await call("provider/save", {"id": "main", "cred_target": target, **op}, 400)
        await call("provider/test", {"id": "main", "cred_target": target}, 400)
    for url in ("http://example.org", "http://169.254.169.254", "https://169.254.169.254"):
        for path in ("provider/save", "provider/test", "provider/models/fetch"):
            await call(path, {"id": "main", "base_url": url}, 400)
    error = await call(
        "provider/save", {"id": "main", "cred_target": "unavailable", "api_key": KEY}, 503
    )
    assert error["reason"] == "cred_store_error"
    for data in (
        {"api_key_env": "PATH"},
        {"cred_targets": ["injected"]},
        {"enabled": 1},
        {"clear_api_key": "yes"},
        {"api_key": True},
        {"cred_target": None},
    ):
        await call("provider/save", {"id": "main", **data}, 400)
    assert console.manager.config == console.store.load()


async def test_saved_and_draft_probes(console: Console) -> None:
    call = console.request
    await call("provider/save", {"id": "main", "api_key": KEY})
    draft = dict(
        id="draft",
        name="Draft",
        protocol="openai_chat",
        base_url="https://draft.example",
        api_key=KEY,
    )
    for data in (
        {"provider_id": "main"},
        draft,
        {"id": "main", "base_url": "https://edited.example"},
    ):
        assert (await call("provider/models/fetch", data))["models"] == ["alpha", "beta"]
        result = (await call("provider/test", data))["result"]
        assert result["ok"] and result["latency_ms"] >= 0 and result["models_count"] == 2
        result = (await call("provider/test", {**data, "model": "specific"}))["result"]
        assert result["protocol"] == "openai_chat" and result["tested_model"] == "specific"
        assert json.loads(console.calls[-1].content)["model"] == "specific"
        assert console.calls[-1].headers["Authorization"] == "Bearer " + KEY
    assert console.calls[-1].url.host == "edited.example"
    assert [p.id for p in console.manager.config.providers] == ["main", "backup"]
    for data, code, status in (
        ({"provider_id": "backup"}, "missing_credentials", None),
        ({**draft, "base_url": "https://error.example"}, "http_error", 401),
        ({**draft, "base_url": "https://slow.example"}, "timeout", None),
    ):
        assert await call("provider/models/fetch", data) == dict(
            ok=False, code=code, status_code=status, models=[]
        )
        result = await call("provider/test", data)
        assert not result["ok"] and result["result"]["detail"] == code
    for method, path in (
        ("test_provider", "provider/test"),
        ("fetch_models", "provider/models/fetch"),
    ):
        with patch.object(console.manager, method, AsyncMock(side_effect=TimeoutError(KEY))):
            result = await call(path, draft)
            assert not result["ok"] and "timeout" in str(result)


async def test_models_routes_and_cascade(console: Console) -> None:
    call = console.request
    profile = dict(
        provider_id="backup",
        model="A/B",
        display_name="Vision",
        enabled=True,
        supports_vision=True,
        response_format_json=False,
        reasoning_effort="high",
        max_tokens=4000,
        temperature=None,
        timeout_s=12.5,
    )
    cfg = (await call("model/save", profile))["config"]
    assert cfg["models"][-1] == {**profile, "id": "backup/A/B"}
    await call("model/save", {**profile, "id": "main", "provider_id": "main", "model": "main"})
    batch = dict(
        provider_id="backup",
        models=["A/B", "new model", "new model"],
        supports_vision=False,
        response_format_json=True,
    )
    result = await call("model/batch-add", batch)
    assert (result["added"], result["skipped"]) == (1, 2)
    rows = result["config"]["models"]
    assert [m["id"] for m in rows[:3]] == ["main", "backup", "backup/A/B"]
    assert rows[2]["supports_vision"] and rows[2]["reasoning_effort"] == "high"
    assert not rows[3]["supports_vision"] and rows[3]["response_format_json"]
    await call("model/batch-add", {**batch, "models": ["x"] * 51}, 400)
    await call("model/batch-add", {**batch, "models": ["valid", False]}, 400)
    assert len(console.manager.config.models) == 4
    route = dict(
        primary="main",
        fallbacks=["backup", rows[2]["id"], rows[3]["id"]],
        cooldown_s=41,
        failure_threshold=5,
    )
    cfg = (await call("routes/save", {"slow_director": route, "fast_vlm": route}))["config"]
    assert cfg["routes"]["slow_director"] == route
    for entity in ("model", "provider"):
        assert (await call(entity + "/delete", {entity + "_id": "main"}, 409))[
            "reason"
        ] == "primary_model_in_use"
        await call(entity + "/delete", {entity + "_id": "unknown"}, 404)
    cfg = (await call("model/delete", {"model_id": rows[2]["id"]}))["config"]
    assert cfg["routes"]["fast_vlm"]["fallbacks"] == ["backup", rows[3]["id"]]
    cfg = (await call("provider/delete", {"provider_id": "backup"}))["config"]
    assert all(not r["fallbacks"] for r in cfg["routes"].values())
    assert [m["id"] for m in cfg["models"]] == ["main"]
    for path, data in (
        ("model/save", {**profile, "provider_id": "main", "extra": 1}),
        ("model/save", {**profile, "provider_id": "main", "temperature": False}),
        ("routes/save", {"unknown": {"primary": "main"}}),
        ("routes/save", {"fast_vlm": {"extra": 1}}),
        ("routes/save", {"slow_director": {"fallbacks": "main"}}),
        ("health/reset", {"slot": "typo"}),
    ):
        await call(path, data, 400)
    await call("routes/save", {"slow_director": {"primary": None}})
    assert console.manager.config.routes.fast_vlm.primary == "main"


async def test_http_live_with_fallback_and_reset(console: Console) -> None:
    call = console.request
    api = console.browser.api
    assert (await api("/api/control/live", {}))[0] == 409
    await call("provider/save", {"id": "backup", "auth_mode": "none"})
    code, report = await api("/api/preflight")
    assert code == 200 and report["live_ok"]
    assert [(i["scope"], i["code"]) for i in report["warnings"]] == [("live", "llm_using_fallback")]
    assert "backup" in report["warnings"][0]["detail"]
    assert (await api("/api/control/live", {}))[0] == 200
    await console.manager.slow_client.complete([LlmMessage("user", "check")])
    status = (await api("/api/status"))[1]
    assert status["mode"] == "live"
    state = status["llm_status"]["slow_director"]
    assert state["degraded"] and state["active_ref"] == "backup" and state["cooldowns"]["main"] > 0
    cfg = (await call("health/reset", {"slot": "slow_director"}))["config"]
    assert cfg["status"]["slow_director"]["cooldown_remaining_s"] == 0
    assert not cfg["status"]["slow_director"]["degraded"]


async def test_http_routes_reach_both_agents(
    console: Console, rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = console.manager
    link = HostGameLink(
        fast_route_provider=lambda: manager.resolve_slot("fast_vlm"),
        on_llm_status=manager.on_llm_status,
    )
    manager.game_link = link
    session_creds: dict[str, cred.SessionInfo] = {}

    def write_session(info: cred.SessionInfo, target: str) -> None:
        session_creds[target] = info

    monkeypatch.setattr(cred, "write_session_info", write_session)
    monkeypatch.setattr(cred, "read_session_info", session_creds.get)
    monkeypatch.setattr(cred, "delete_session_info", session_creds.pop)
    await link.start()
    try:
        transport = httpx2.MockTransport(lambda _: completion("openai_chat", "{}"))
        async with VlmClient(
            manager.resolve_slot("fast_vlm"),
            env={},
            cred_reader=lambda _: None,
            transport=transport,
        ) as vision:
            core = Core()
            core.session = GameSession(
                core,
                Frames(),
                vision,
                PROFILE,
                GameSessionConfig(link_credentials=link.credentials),
            )
            running = asyncio.create_task(core.session.run())
            try:
                await until(lambda: link.synced_route is not None)
                await console.request("provider/save", {"id": "main", "auth_mode": "none"})
                route = dict(
                    primary="backup", fallbacks=["main"], cooldown_s=45, failure_threshold=3
                )
                result = await console.request(
                    "routes/save", {"slow_director": route, "fast_vlm": route}
                )
                assert result["config"]["status"]["fast_vlm"]["synced"]
                assert rig.director.llm is manager.slow_streamer
                installed = manager.slow_streamer.client.route
                assert (
                    installed.primary_ref,
                    installed.cooldown_s,
                    installed.failure_threshold,
                ) == ("backup", 45, 3)
                assert vision.status_snapshot()["primary_ref"] == "backup"
                await vision.complete_json(
                    system_prompt="", user_text="check", image=encode_frame(solid(2, 2))
                )
                await until(lambda: manager.status_summary()["fast_vlm"]["degraded"])
                state = (await console.browser.api("/api/status"))[1]["llm_status"]["fast_vlm"]
                assert state["active_ref"] == "main" and state["cooldown_remaining_s"] > 0
                await console.request("health/reset", {"slot": "all"})
                assert not vision.status_snapshot()["degraded"]
                assert manager.status_summary()["fast_vlm"]["cooldown_remaining_s"] == 0
            finally:
                await core.session.close()
                await running
    finally:
        await link.close()
