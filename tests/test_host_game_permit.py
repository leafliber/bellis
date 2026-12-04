import asyncio
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import cast
from unittest.mock import AsyncMock, Mock

import pytest
from bellis_common import agent_events, channel, permit
from bellis_common.cred import SessionInfo
from bellis_common.permit import (
    InputReleasedParams,
    PermitMethods,
    ReleaseReason,
    ReleaseVerification,
)
from bellis_game import console
from bellis_game.io import protocol
from bellis_host import HostApp, HostGamePermit, HostMode, IntentSource, IntentState, SafetyError
from bellis_host import app as launcher
from test_console_and_slow_agent import Browser
from test_host_app import running as running
from test_obs_and_watchdog import ObsServer, assert_batch
from test_obs_and_watchdog import obs as obs
from test_realtime_interop import released


async def until(predicate: Callable[[], bool], timeout: float = 3) -> None:
    async with asyncio.timeout(timeout):
        while not predicate():
            await asyncio.sleep(0)


@asynccontextmanager
async def pipe(server: permit.PermitServer | HostGamePermit) -> AsyncGenerator[channel.RpcPeer]:
    cred = server.credentials
    peer = channel.RpcPeer(
        await channel.connect(cred.path, permit.PERMIT_ROLE, cred.key), timeout=2
    )
    try:
        await until(lambda: server.connected, 2)
        yield peer
    finally:
        await peer.close()


def respond(peer: channel.RpcPeer, method: str, **result: object) -> Mock:
    handler = Mock(return_value=result)
    peer.handle(method, handler)
    return handler


@asynccontextmanager
async def agent_peer(app: HostApp) -> AsyncGenerator[channel.RpcPeer]:
    creds = app.game_link.credentials
    conn = await channel.connect(creds.path, agent_events.GAME_AGENT_ROLE, creds.key)
    peer = channel.RpcPeer(conn, timeout=2)
    try:
        hello = agent_events.AgentHelloParams("hsr", "HSR")
        await peer.request(agent_events.AgentLinkMethods.AGENT_HELLO, hello.to_dict())
        yield peer
    finally:
        await peer.close()


async def start_capture(peer: channel.RpcPeer, game: HostGamePermit) -> None:
    health = permit.HealthParams(
        1,
        permit.CaptureState.CAPTURING,
        permit.CaptureState.IDLE,
        False,
        None,
        None,
        None,
        permit.LeaseStatus.REVOKED,
        0,
    )
    peer.notify(PermitMethods.HEALTH, health.to_dict())
    await until(lambda: game.snapshot().capture == "capturing")


async def test_shared_permit_and_final_verification() -> None:
    assert console.PermitServer is permit.PermitServer
    assert protocol.InputReleasedParams is InputReleasedParams
    releases: list[InputReleasedParams] = []
    server = permit.PermitServer(
        cred_target=None, renew_interval_s=0.01, on_released=releases.append
    )
    await server.start()
    try:
        async with pipe(server) as peer:
            renew = respond(peer, PermitMethods.LEASE_RENEW)
            stop = respond(peer, PermitMethods.INPUT_STOP, release_id=8)
            veto = Mock(return_value=None)
            assert await server.grant_token(12, on_renew=veto) == 12
            for invalid in (0, True, 11, 12):
                with pytest.raises(ValueError):
                    await server.grant_token(invalid)
            await until(lambda: server.active_token is None)
            veto.assert_called_once_with(12)
            assert renew.call_count == 1 and renew.call_args.args[0]["token"] == 12
            early = released(peer, ReleaseReason.INPUT_STOP)
            await until(lambda: early in releases)
            assert await server.stop_and_wait(12) == early
            stop.assert_called_once_with({"through_token": 12})
            stop.return_value = {"release_id": 9}
            wait = asyncio.create_task(server.stop_and_wait())
            await until(lambda: stop.call_count == 2)
            reason = ReleaseReason.INPUT_STOP
            preliminary = released(peer, reason, ReleaseVerification.UNVERIFIED, release_id=9)
            await until(lambda: preliminary in releases)
            assert not wait.done()
            final = released(peer, reason, release_id=9)
            assert await wait == final
            stop.return_value = {"release_id": 10}
            wait = asyncio.create_task(server.stop_and_wait(timeout_s=30))
            await until(lambda: stop.call_count == 3)
        assert await asyncio.wait_for(wait, 1) is None
    finally:
        await server.close()


async def test_grant_start_advances_after_timeout() -> None:
    server = permit.PermitServer(cred_target=None, rpc_timeout_s=0.25)
    tokens: list[int] = []

    async def renew(raw: dict[str, object]) -> object:
        token = permit.LeaseRenewParams.from_dict(raw).token
        tokens.append(token)
        if token == 1:
            await asyncio.Event().wait()  # The peer receives the grant but never acknowledges it.
        return {}

    await server.start()
    try:
        async with pipe(server) as peer:
            peer.handle(PermitMethods.LEASE_RENEW, renew)
            with pytest.raises(channel.ChannelError) as failure:
                await server.grant_start()
            assert failure.value.code == "timeout" and server.active_token is None
            assert await server.grant_start() == 2
            assert tokens == [1, 2]
    finally:
        await server.close()


async def test_cancelled_close_disconnects_permit_peer(running: tuple[HostApp, Browser]) -> None:
    app, _ = running
    game = app.game_permit
    app.safety.start_live()
    async with pipe(game) as peer:
        respond(peer, PermitMethods.LEASE_RENEW)
        stop = respond(peer, PermitMethods.INPUT_STOP, release_id=8)
        await game.arm_input()
        closing = asyncio.create_task(game.close())
        await until(lambda: stop.called)
        released(peer, ReleaseReason.INPUT_STOP, ReleaseVerification.UNVERIFIED, release_id=8)
        await until(lambda: game.snapshot().last_release_id == 8)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        assert not game.connected


async def test_operator_routes_and_downward_sync(running: tuple[HostApp, Browser]) -> None:
    app, browser = running
    game = app.game_permit
    assert (await browser.api("/api/game/arm", {}))[0] == 503
    assert not (await browser.api("/api/status"))[1]["game_permit"]["connected"]
    async with pipe(game) as peer, agent_peer(app) as agent_p:
        agent_p.handle(
            agent_events.AgentLinkMethods.HOST_COMMAND,
            lambda _: agent_events.CommandAck(True).to_dict(),
        )
        await start_capture(peer, game)
        renew = respond(peer, PermitMethods.LEASE_RENEW)
        revoke = respond(peer, PermitMethods.LEASE_REVOKE)
        stop = respond(peer, PermitMethods.INPUT_STOP, release_id=8)
        assert (await browser.api("/api/game/arm", {}))[0] == 409
        app.safety.start_live()
        for actor in (None, "", "  "):
            with pytest.raises(ValueError, match="actor must be non-empty"):
                await game.arm_input(actor=cast(str, actor))
        renew.assert_not_called()
        token = app.store.next_lease_token("game.input") + 1
        assert await browser.api("/api/game/arm", {}) == (200, {"ok": True, "token": token})
        assert await game.arm_input() == token
        original = app.safety.snapshot().active_leases[0]
        await until(lambda: renew.call_count >= 2)
        renewal = app.safety.snapshot().active_leases[0]
        assert (
            renewal.holder == "host"
            and renewal.token == token
            and renewal.expires_at > original.expires_at
        )
        capture, audio = permit.CaptureState.CAPTURING, permit.CaptureState.IDLE
        lease = permit.LeaseStatus.VALID
        health = permit.HealthParams(42, capture, audio, True, None, None, None, lease, 0)
        peer.notify(PermitMethods.HEALTH, health.to_dict())
        await until(lambda: game.snapshot().inputs_held)
        status = (await browser.api("/api/status"))[1]["game_permit"]
        assert status["armed"] and status["capture"] == "capturing" and status["lease"] == "valid"
        assert await browser.api("/api/game/disarm", {}) == (200, {"ok": True, "token": token})
        revoke.assert_called_once_with({"token": token})
        assert app.store.current_lease_token("game.input") == token + 1
        newer = await game.arm_input()
        await asyncio.to_thread(app.safety.pause_live)
        await until(lambda: revoke.call_count == 2)
        assert not game.armed and revoke.call_args.args == ({"token": newer},)
        app.safety.start_live()
        await game.arm_input()
        await asyncio.to_thread(app.safety.trigger_emergency, "manual")
        await until(lambda: stop.called)
        closing = asyncio.create_task(game.close())
        await asyncio.sleep(0)
        assert not closing.done()
        released(peer, ReleaseReason.INPUT_STOP)
        await closing
        stop.assert_called_once_with({"through_token": None})
        assert revoke.call_count == 2


async def test_failed_and_interrupted_grants(running: tuple[HostApp, Browser]) -> None:
    app, _ = running
    app.safety.start_live()
    game = app.game_permit
    async with pipe(game) as peer:
        with pytest.raises(channel.RpcError):
            await game.arm_input()  # Missing remote method rejects the grant.
        assert not app.safety.snapshot().active_leases and not game.armed
        entered, reply = asyncio.Event(), asyncio.Event()

        async def grant(_: object) -> object:
            entered.set()
            await reply.wait()
            return {}

        peer.handle(PermitMethods.LEASE_RENEW, grant)
        respond(peer, PermitMethods.LEASE_REVOKE)
        respond(peer, PermitMethods.INPUT_STOP, release_id=None)
        arm = asyncio.create_task(game.arm_input())
        await asyncio.wait_for(entered.wait(), 1)
        await asyncio.wait_for(game.emergency_stop(), 1)
        reply.set()
        with pytest.raises((channel.ChannelError, SafetyError)):
            await arm
        assert not app.safety.snapshot().active_leases and game.active_token is None
        reply.clear()
        entered.clear()
        arm = asyncio.create_task(game.arm_input())
        await asyncio.wait_for(entered.wait(), 1)
        arm.cancel()
        with pytest.raises(asyncio.CancelledError):
            await arm
        assert not app.safety.snapshot().active_leases and not game.armed


async def test_game_only_releases_and_disconnect(running: tuple[HostApp, Browser]) -> None:
    app, _ = running
    game = app.game_permit
    app.safety.start_live()
    other = app.safety.grant_lease("obs.control", "host")
    async with pipe(game) as peer:
        respond(peer, PermitMethods.LEASE_RENEW)
        revoke = respond(peer, PermitMethods.LEASE_REVOKE)
        token = await game.arm_input()
        released(peer, ReleaseReason.CORE_START, ReleaseVerification.UNAVAILABLE)
        await until(lambda: game.snapshot().last_release_reason == "core_start")
        assert game.armed
        for reason in (ReleaseReason.TAKEOVER, ReleaseReason.FOCUS_LOST):
            released(peer, reason, ReleaseVerification.VERIFIED, token)
            await until(
                lambda expected=reason.value: game.snapshot().last_release_reason == expected
            )
            assert game.active_token is None
            assert not app.safety.is_lease_valid("game.input", token)
            if reason == ReleaseReason.FOCUS_LOST:
                await until(lambda: revoke.called)
                revoke.assert_called_once_with({"token": token})
            token = await game.arm_input()
    await until(lambda: not app.safety.is_lease_valid("game.input", token))
    assert app.safety.snapshot().active_leases == (other,)
    assert app.safety.snapshot().mode == HostMode.LIVE


async def test_post_revocation_generation_cleanup_preserves_release_cause(
    running: tuple[HostApp, Browser],
) -> None:
    app, _ = running
    game = app.game_permit
    app.safety.start_live()
    async with pipe(game) as peer:
        respond(peer, PermitMethods.LEASE_RENEW)
        token = await game.arm_input()
        released(peer, ReleaseReason.TAKEOVER, ReleaseVerification.UNVERIFIED, token, release_id=20)
        await until(lambda: game.snapshot().last_release_id == 20)
        released(peer, ReleaseReason.TAKEOVER, ReleaseVerification.VERIFIED, token, release_id=20)
        await until(lambda: game.snapshot().last_release_verification == "verified")
        # FastLoop quiesce revokes producer after verification; must not hide takeover.
        released(
            peer,
            ReleaseReason.GENERATION_REVOKED,
            ReleaseVerification.UNVERIFIED,
            None,
            release_id=21,
        )
        released(
            peer,
            ReleaseReason.GENERATION_REVOKED,
            ReleaseVerification.VERIFIED,
            None,
            release_id=21,
        )
        await until(
            lambda: (
                game._server.last_released is not None  # pyright: ignore[reportPrivateUsage]
                and game._server.last_released.release_id == 21  # pyright: ignore[reportPrivateUsage]
            )
        )
        snap = game.snapshot()
        assert (snap.last_release_reason, snap.last_release_verification, snap.last_release_id) == (
            "takeover",
            "verified",
            20,
        )
        # Re-arming clears the latched cause so routine releases update normally.
        token = await game.arm_input()
        released(
            peer,
            ReleaseReason.GENERATION_REVOKED,
            ReleaseVerification.VERIFIED,
            token,
            release_id=22,
        )
        await until(lambda: game.snapshot().last_release_id == 22)
        assert game.snapshot().last_release_reason == "generation_revoked"
        # A fatal cleanup release still overrides and triggers emergency stop.
        released(peer, ReleaseReason.TAKEOVER, ReleaseVerification.VERIFIED, token, release_id=23)
        await until(lambda: game.snapshot().last_release_id == 23)
        released(
            peer,
            ReleaseReason.GENERATION_REVOKED,
            ReleaseVerification.RESIDUAL,
            None,
            release_id=24,
        )
        await until(lambda: app.safety.snapshot().mode == HostMode.EMERGENCY_STOP)
        assert (game.snapshot().last_release_reason, game.snapshot().last_release_verification) == (
            "generation_revoked",
            "residual",
        )


async def test_auto_resume_after_takeover_requires_focus_and_idle(
    running: tuple[HostApp, Browser],
) -> None:
    app, browser = running
    game = app.game_permit
    app.safety.start_live()
    async with pipe(game) as peer:
        renew = respond(peer, PermitMethods.LEASE_RENEW)
        revoke = respond(peer, PermitMethods.LEASE_REVOKE)
        token = await game.arm_input()
        code, body = await browser.api("/api/game/auto-resume", {"enabled": True, "idle_s": 5})
        assert code == 200 and body == {"ok": True, "auto_resume": True, "auto_resume_idle_s": 5.0}

        # Takeover revokes lease, but keeps auto_resume enabled & eligible.
        released(peer, ReleaseReason.TAKEOVER, ReleaseVerification.VERIFIED, token, release_id=30)
        await until(lambda: not game.armed)
        assert game.snapshot().auto_resume is True

        cap, aud = permit.CaptureState.CAPTURING, permit.CaptureState.IDLE
        lease = permit.LeaseStatus.REVOKED
        # Not focused -> stays disarmed even if idle >= 5s
        peer.notify(
            PermitMethods.HEALTH,
            permit.HealthParams(
                1, cap, aud, False, None, None, None, lease, 0, False, 6000
            ).to_dict(),
        )
        await asyncio.sleep(0.05)
        assert not game.armed

        # Focused, but idle < 5s -> stays disarmed
        peer.notify(
            PermitMethods.HEALTH,
            permit.HealthParams(
                2, cap, aud, False, None, None, None, lease, 0, True, 4500
            ).to_dict(),
        )
        await asyncio.sleep(0.05)
        assert not game.armed

        # Focused + idle >= 5s + capturing -> automatically re-arms!
        peer.notify(
            PermitMethods.HEALTH,
            permit.HealthParams(
                3, cap, aud, False, None, None, None, lease, 0, True, 5100
            ).to_dict(),
        )
        await until(lambda: game.armed)
        assert renew.call_count >= 2 and game.snapshot().target_focused is True

        # Manual disarm permanently disables auto_resume (must never fight operator!)
        await game.disarm_input()
        assert revoke.called and not game.armed and game.snapshot().auto_resume is False
        peer.notify(
            PermitMethods.HEALTH,
            permit.HealthParams(
                4, cap, aud, False, None, None, None, lease, 0, True, 9000
            ).to_dict(),
        )
        await asyncio.sleep(0.05)
        assert not game.armed


async def test_wait_for_focus_arm_activates_on_focus_and_clears_on_pause(
    running: tuple[HostApp, Browser],
) -> None:
    app, browser = running
    game = app.game_permit
    app.safety.start_live()
    async with pipe(game) as peer, agent_peer(app) as agent_p:
        agent_p.handle(
            agent_events.AgentLinkMethods.HOST_COMMAND,
            lambda _: agent_events.CommandAck(True).to_dict(),
        )
        await start_capture(peer, game)
        respond(peer, PermitMethods.LEASE_RENEW)
        respond(peer, PermitMethods.LEASE_REVOKE)
        cap, aud = permit.CaptureState.CAPTURING, permit.CaptureState.IDLE
        lease = permit.LeaseStatus.REVOKED

        code, body = await browser.api("/api/game/arm", {"wait_for_focus": True, "settle_s": 2})
        assert code == 200 and body == {"ok": True, "status": "waiting_focus", "token": None}
        assert game.snapshot().arm_pending is True and not game.armed

        # Unfocused or insufficiently settled stays pending.
        peer.notify(
            PermitMethods.HEALTH,
            permit.HealthParams(
                1, cap, aud, False, None, None, None, lease, 0, False, 4000
            ).to_dict(),
        )
        peer.notify(
            PermitMethods.HEALTH,
            permit.HealthParams(
                2, cap, aud, False, None, None, None, lease, 0, True, 1200
            ).to_dict(),
        )
        await asyncio.sleep(0.05)
        assert not game.armed and game.snapshot().arm_pending is True

        # Focused + idle >= settle_s activates cleanly and clears arm_pending.
        peer.notify(
            PermitMethods.HEALTH,
            permit.HealthParams(
                3, cap, aud, False, None, None, None, lease, 0, True, 2100
            ).to_dict(),
        )
        await until(lambda: game.armed)
        assert game.snapshot().arm_pending is False

        # Dual-monitor fast path: when already focused & idle >= settle_s, arms immediately.
        await game.disarm_input()
        code, fast = await browser.api("/api/game/arm", {"wait_for_focus": True})
        assert code == 200 and fast["status"] == "armed" and game.armed

        # Pausing live while waiting for focus cancels pending arm (Fail-Closed).
        await game.disarm_input()
        peer.notify(
            PermitMethods.HEALTH,
            permit.HealthParams(4, cap, aud, False, None, None, None, lease, 0, False, 0).to_dict(),
        )
        await until(lambda: not game.snapshot().target_focused)
        code, body = await browser.api("/api/game/arm", {"wait_for_focus": True})
        assert code == 200 and body["status"] == "waiting_focus"
        assert (await browser.api("/api/control/pause", {}))[0] == 200
        assert game.snapshot().arm_pending is False


@pytest.mark.parametrize(
    ("reason", "verification"),
    [
        (ReleaseReason.EMERGENCY_STOP, ReleaseVerification.VERIFIED),
        (ReleaseReason.HOOK_LOST, ReleaseVerification.VERIFIED),
        (ReleaseReason.INJECTION_BLOCKED, ReleaseVerification.VERIFIED),
        (ReleaseReason.FRAME_STALE, ReleaseVerification.UP_FAILED),
        (ReleaseReason.FRAME_STALE, ReleaseVerification.RESIDUAL),
        (ReleaseReason.FRAME_STALE, ReleaseVerification.UNAVAILABLE),
    ],
)
async def test_core_emergency_reaches_obs(
    running: tuple[HostApp, Browser],
    obs: ObsServer,
    reason: ReleaseReason,
    verification: ReleaseVerification,
) -> None:
    app, _ = running
    app.safety.start_live()
    async with pipe(app.game_permit) as peer:
        stop = respond(peer, PermitMethods.INPUT_STOP, release_id=None)
        respond(peer, PermitMethods.LEASE_RENEW)
        token = await app.game_permit.arm_input()
        released(peer, reason, verification, token)
        await asyncio.wait_for(obs.batch_seen.wait(), 2)
        assert_batch(obs)
        assert app.safety.snapshot().mode == HostMode.EMERGENCY_STOP
        assert not app.game_permit.armed
        stop.assert_not_called()


async def test_console_stops_input_despite_obs_failure(
    running: tuple[HostApp, Browser], monkeypatch: pytest.MonkeyPatch
) -> None:
    app, browser = running
    assert app.obs
    monkeypatch.setattr(app.obs, "run_emergency", AsyncMock(side_effect=OSError("offline")))
    async with pipe(app.game_permit) as peer:
        stop = respond(peer, PermitMethods.INPUT_STOP, release_id=8)
        request = asyncio.create_task(browser.api("/api/control/emergency", {}))
        await until(lambda: stop.called)
        released(peer, ReleaseReason.INPUT_STOP)
        assert (await request)[0] == 502
        stop.assert_called_once_with({"through_token": None})


def test_host_credential_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    server = permit.PermitServer(cred_target=None)
    info = SessionInfo.create(server.credentials, server.session_id, launcher_pid=42)
    sessions = [None, replace(info, launcher_pid=43), info]
    delete = Mock()
    monkeypatch.setattr(launcher, "read_session_info", Mock(side_effect=sessions))
    monkeypatch.setattr(launcher, "delete_session_info", delete)
    cleanup = launcher._cleanup_host_cred  # pyright: ignore[reportPrivateUsage]
    cleanup("target", 42)
    cleanup("target", 42)
    delete.assert_not_called()
    cleanup("target", 42)
    delete.assert_called_once_with("target")


async def test_unknown_intent_blocks_permit_arm_and_focus_wait(
    running: tuple[HostApp, Browser],
) -> None:
    app, browser = running
    app.safety.start_live()
    record, _ = app.store.create_intent(
        "inflight-goal",
        "game.goal_set",
        "game.link",
        {"goal": "daily"},
        IntentSource.OPERATOR,
        {"game.control"},
    )
    app.store.mark_executing(record.id)
    app.store.finish_intent(record.id, IntentState.UNKNOWN, error="ChannelError")
    async with pipe(app.game_permit) as peer:
        respond(peer, PermitMethods.LEASE_RENEW)
        with pytest.raises(SafetyError, match="unresolved_unknown_intents"):
            await app.game_permit.arm_input()
        with pytest.raises(SafetyError, match="unresolved_unknown_intents"):
            await app.game_permit.request_arm(wait_for_focus=True)
        code, body = await browser.api("/api/game/arm", {"wait_for_focus": True})
        assert code == 409 and body["reason"] == "unresolved_unknown_intents"
        assert not app.game_permit.snapshot().arm_pending
        app.safety.resolve_unknown_intent(record.id, IntentState.FAILED, note="stopped")
        token = await app.game_permit.arm_input()
        assert token >= 1 and app.game_permit.armed


async def test_latched_hook_lost_and_pending_arm_failure_prevent_retry_storm(
    running: tuple[HostApp, Browser],
) -> None:
    app, browser = running
    game = app.game_permit
    app.safety.start_live()
    cap, aud = permit.CaptureState.CAPTURING, permit.CaptureState.IDLE
    lease = permit.LeaseStatus.REVOKED
    async with pipe(game) as peer, agent_peer(app):
        await start_capture(peer, game)
        renew = respond(peer, PermitMethods.LEASE_RENEW)
        respond(peer, PermitMethods.LEASE_REVOKE)
        respond(peer, PermitMethods.INPUT_STOP, release_id=None)
        token = await game.arm_input()
        released(peer, ReleaseReason.HOOK_LOST, ReleaseVerification.VERIFIED, token, release_id=5)
        await until(lambda: app.safety.snapshot().mode == HostMode.EMERGENCY_STOP)
        app.safety.clear_emergency()
        app.safety.start_live()
        renew.reset_mock()

        with pytest.raises(SafetyError, match="realtime_core_fault_restart_required"):
            await game.arm_input()
        with pytest.raises(SafetyError, match="realtime_core_fault_restart_required"):
            await game.request_arm(wait_for_focus=True)
        code, body = await browser.api("/api/game/arm", {"wait_for_focus": True})
        assert code == 409 and body["reason"] == "realtime_core_fault_restart_required"
        assert not game.snapshot().arm_pending and renew.call_count == 0

    # Reconnect clears latched fault; if pending focus-arm is refused by core, arm_pending clears
    # immediately so subsequent health ticks do not loop on permit_grant_failed.
    async with pipe(game) as peer:
        calls = 0

        def refuse(_: object) -> object:
            nonlocal calls
            calls += 1
            raise channel.RpcError(-32001, "lease refused")

        peer.handle(PermitMethods.LEASE_RENEW, refuse)
        respond(peer, PermitMethods.LEASE_REVOKE)
        await start_capture(peer, game)
        status, _ = await game.request_arm(wait_for_focus=True, settle_s=2.0)
        assert status == "waiting_focus" and game.snapshot().arm_pending
        for seq in (10, 11, 12):
            peer.notify(
                PermitMethods.HEALTH,
                permit.HealthParams(
                    seq, cap, aud, False, None, None, None, lease, 0, True, 3000
                ).to_dict(),
            )
            await asyncio.sleep(0.05)
        assert calls == 1 and not game.snapshot().arm_pending
