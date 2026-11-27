from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from bellis_common import channel, cred
from bellis_common.permit import PermitMethods
from bellis_host import (
    WATCHDOG_ROLE,
    ConsoleConfig,
    HostApp,
    HostConfig,
    HostMode,
    IntentSource,
    IntentState,
    StageConfig,
    StoreError,
)
from test_console_and_slow_agent import Browser
from test_host_app import running as running
from test_host_game_permit import agent_peer, pipe, respond, start_capture
from test_obs_and_watchdog import ObsServer
from test_obs_and_watchdog import obs as obs
from test_stage_and_speech import page


async def blocked(browser: Browser, path: str, scope: str) -> set[str]:
    code, body = await browser.api(path, {})
    assert code == 409 and body["error"] == "Conflict" and body["reason"] == "preflight_failed"
    report = body["preflight"]
    assert report[scope + "_ok"] is False
    assert await browser.api("/api/preflight") == (200, report)
    return {item["code"] for item in report["items"] if item["scope"] == scope and not item["ok"]}


async def test_stage_and_obs_readiness(
    running: tuple[HostApp, Browser], obs: ObsServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, browser = running
    live = "/api/control/live"
    assert await blocked(browser, live, "live") == {"stage_disconnected"}
    async with page(app.stage):
        for field in ("scenes", "inputs"):
            with monkeypatch.context() as patch:
                patch.setattr(obs, field, [])
                assert await blocked(browser, live, "live") == {"obs_preflight_failed"}
        with monkeypatch.context() as patch:
            patch.setattr(obs, "stage_muted", 1)
            assert await blocked(browser, live, "live") == {"obs_preflight_failed"}
        obs.stage_muted = True
        assert await blocked(browser, live, "live") == {"obs_stage_muted"}
        assert obs.stage_muted and app.safety.snapshot().mode == HostMode.SAFE_STOP
        assert await browser.api("/api/obs/unmute-stage", {}) == (200, {"ok": True, "muted": False})
        assert (await browser.api(live, {}))[0] == 200
        assert (await browser.api("/api/control/pause", {}))[0] == 200
        assert app.obs
        await app.obs.close()
        assert await blocked(browser, live, "live") == {"obs_disconnected"}
        assert (await browser.api("/api/obs/unmute-stage", {}))[0] == 502


async def test_credentials_and_watchdog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = HostConfig()
    cfg = replace(
        cfg,
        db_path=tmp_path / "host.db",
        enable_obs=False,
        console=ConsoleConfig(),
        stage=StageConfig(port=0),
        director=replace(cfg.director, api_key_env="TEST_LLM_KEY", cred_targets=()),
        tts=replace(cfg.tts, api_key_env="TEST_TTS_KEY", cred_targets=("test",)),
    )
    monkeypatch.delenv("TEST_LLM_KEY", raising=False)
    monkeypatch.delenv("TEST_TTS_KEY", raising=False)
    monkeypatch.setattr("bellis_host.tts.read_secret_text", Mock(side_effect=cred.CredError()))
    app = HostApp(cfg)
    try:
        info = await app.start()
        browser = Browser(app.console)
        assert (
            await browser.api("/api/login", {"token": info.console_login_url.split("#token=")[1]})
        )[0] == 200
        assert (await browser.api("/api/obs/unmute-stage", {}))[0] == 503
        async with page(app.stage):
            live = "/api/control/live"
            assert await blocked(browser, live, "live") == {
                "watchdog_disconnected",
                "llm_credential_missing",
                "tts_credential_missing",
            }
            wd = app.watchdog
            assert wd
            monkeypatch.setenv("TEST_LLM_KEY", "test-llm")
            monkeypatch.setenv("TEST_TTS_KEY", "test-tts")
            assert await blocked(browser, live, "live") == {"watchdog_disconnected"}
            conn = await channel.connect(wd.credentials.path, WATCHDOG_ROLE, wd.credentials.key)
            peer = channel.RpcPeer(conn, timeout=2)
            try:
                await wd.wait_connected(2)
                for env, code in (
                    ("TEST_LLM_KEY", "llm_credential_missing"),
                    ("TEST_TTS_KEY", "tts_credential_missing"),
                ):
                    with monkeypatch.context() as patch:
                        patch.delenv(env)
                        assert await blocked(browser, live, "live") == {code}
                assert (await browser.api(live, {}))[0] == 200
            finally:
                await peer.close()
    finally:
        await app.close()


async def test_game_gate_is_independent(running: tuple[HostApp, Browser]) -> None:
    app, browser = running
    async with page(app.stage):
        assert (await browser.api("/api/control/live", {}))[0] == 200
        report = await app.preflight.check()
        assert report.live_ok and not report.game_ok
        assert {item.code for item in report.failed("game")} == {
            "game_core_disconnected",
            "game_agent_disconnected",
            "game_not_capturing",
        }
        arm = "/api/game/arm"
        assert (await browser.api(arm, {}))[0] == 503
        async with pipe(app.game_permit) as peer:
            grant = respond(peer, PermitMethods.LEASE_RENEW)
            assert await blocked(browser, arm, "game") == {
                "game_not_capturing",
                "game_agent_disconnected",
            }
            async with agent_peer(app):
                assert await blocked(browser, arm, "game") == {"game_not_capturing"}
            await start_capture(peer, app.game_permit)
            assert await blocked(browser, arm, "game") == {"game_agent_disconnected"}
            grant.assert_not_called()
            async with agent_peer(app):
                code, body = await browser.api(arm, {"wait_for_focus": False})
                assert code == 200 and body == {"ok": True, "token": app.game_permit.active_token}
                assert app.game_permit.armed


async def test_unknown_intents_and_store_failure(
    running: tuple[HostApp, Browser], monkeypatch: pytest.MonkeyPatch
) -> None:
    app, browser = running
    async with page(app.stage), pipe(app.game_permit) as peer, agent_peer(app):
        await start_capture(peer, app.game_permit)
        assert (await browser.api("/api/control/live", {}))[0] == 200
        record, _ = app.store.create_intent(
            "crashed", "game.goal_set", "game.link", {}, IntentSource.OPERATOR, {"game.control"}
        )
        app.store.mark_executing(record.id)
        app.store.finish_intent(record.id, IntentState.UNKNOWN)
        report = await app.preflight.check()
        assert not report.live_ok and not report.game_ok
        assert [item.code for item in report.failed()] == ["unresolved_unknown_intents"]
        code, body = await browser.api("/api/game/arm", {})
        assert code == 409 and body["reason"] == "unresolved_unknown_intents"
        assert (await browser.api("/api/control/pause", {}))[0] == 200
        assert await blocked(browser, "/api/control/live", "live") == {"unresolved_unknown_intents"}
        monkeypatch.setattr(app.safety, "unknown_intents", Mock(side_effect=StoreError("closed")))
        assert await blocked(browser, "/api/control/live", "live") == {"store_unavailable"}
        assert app.safety.snapshot().mode == HostMode.SAFE_STOP
