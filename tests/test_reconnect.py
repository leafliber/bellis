import asyncio
import json
from dataclasses import replace
from unittest.mock import Mock

import pytest
from bellis_common import agent_events as ev
from bellis_common import channel as ch
from bellis_common import cred
from bellis_game.loop import GameSession, GameSessionConfig, LoopConfig
from bellis_host import GameLinkConfig, HostApp, HostGameLink, HostMode, ObsClient, ObsError
from test_console_and_slow_agent import Browser
from test_fast_loop import DONE, PROFILE, Frames, Model
from test_game_agent_session import ACK, GOAL, Core
from test_host_app import running as running
from test_host_game_permit import agent_peer, pipe, until
from test_obs_and_watchdog import ObsServer, Packet
from test_obs_and_watchdog import obs as obs
from test_stage_and_speech import link, packet, page
from websockets.asyncio.client import ClientConnection


@pytest.mark.parametrize(
    ("initial", "maximum"), [(0, 1), (2, 1), (1, float("inf")), (float("nan"), 1)]
)
def test_backoff_bounds(initial: float, maximum: float) -> None:
    with pytest.raises(ValueError):
        ObsClient(reconnect_initial_s=initial, reconnect_max_s=maximum)
    with pytest.raises(ValueError):
        GameSessionConfig(reconnect_initial_s=initial, reconnect_max_s=maximum)


@pytest.mark.parametrize("limit", [0, -1, True, 1.5])
def test_invalid_retry_limit(limit: int) -> None:
    with pytest.raises(ValueError):
        GameSessionConfig(max_reconnect_attempts=limit)


async def test_obs_reconnect(obs: ObsServer, monkeypatch: pytest.MonkeyPatch) -> None:
    changes: list[bool] = []

    def report(connected: bool) -> None:
        changes.append(connected)
        raise RuntimeError("observer failed")

    client = ObsClient(
        obs.config,
        password="",
        auto_reconnect=True,
        on_connection=report,
        reconnect_initial_s=0.04,
        reconnect_max_s=0.08,
    )
    connect = client.connect
    attempts: list[float] = []

    async def reconnect() -> None:
        attempts.append(asyncio.get_running_loop().time())
        if len(attempts) < 4:
            raise ObsError("temporarily unavailable")
        await connect()

    execute = obs.execute

    async def drop(request: Packet) -> Packet:
        if request["requestType"] == "GetInputMute":
            await obs.connections[-1].close()
        return await execute(request)

    async with client:
        monkeypatch.setattr(client, "connect", reconnect)
        with monkeypatch.context() as patch:
            patch.setattr(obs, "execute", drop)
            with pytest.raises(ObsError, match="disconnected"):
                await client.get_stage_muted()
        assert changes == [True, False] and not client.connected
        for rpc in (
            lambda: client.request("GetSceneList"),
            lambda: client.batch([]),
            client.run_emergency,
            client.get_stage_muted,
        ):
            with pytest.raises(ObsError, match="^OBS is disconnected$"):
                await rpc()
        await until(lambda: client.connected)
        assert len(attempts) == 4
        assert all(b - a >= 0.065 for a, b in zip(attempts, attempts[1:], strict=False))
        await client.preflight()
        assert not await client.get_stage_muted()
    assert changes == [True, False, True, False]
    with pytest.raises(ObsError, match="closed"):
        await connect()
    await asyncio.sleep(0.1)
    assert len(obs.connections) == 2 and len(attempts) == 4


async def test_obs_close_during_backoff(obs: ObsServer) -> None:
    client = ObsClient(
        obs.config, password="", auto_reconnect=True, reconnect_initial_s=1, reconnect_max_s=1
    )
    async with client:
        await obs.connections[0].close()
        await until(lambda: not client.connected)
        await asyncio.wait_for(client.close(), 0.3)
    await asyncio.sleep(1.05)
    assert len(obs.connections) == 1


async def test_obs_close_during_reconnect_handshake(
    obs: ObsServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    changes: list[bool] = []
    client = ObsClient(
        obs.config,
        password="",
        auto_reconnect=True,
        reconnect_initial_s=0.01,
        on_connection=changes.append,
    )
    waiting, cancelled = asyncio.Event(), asyncio.Event()
    recv = ClientConnection.recv

    async def delayed_identified(ws: ClientConnection) -> str | bytes:
        frame = await recv(ws)
        if json.loads(frame)["op"] == 2:
            waiting.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # The final handshake reply was already buffered when close won the race.
                cancelled.set()
        return frame

    async with client:
        monkeypatch.setattr(ClientConnection, "recv", delayed_identified)
        await obs.connections[0].close()
        await asyncio.wait_for(waiting.wait(), 2)
        await asyncio.wait_for(client.close(), 0.5)
        assert cancelled.is_set() and not client.connected
        await asyncio.wait_for(obs.connections[1].wait_closed(), 0.5)
        assert changes == [True, False] and not client.connected


async def test_live_obs_loss(
    running: tuple[HostApp, Browser], obs: ObsServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, browser = running
    live = "/api/control/live"
    async with page(app.stage):
        assert (await browser.api(live, {}))[0] == 200
    async with pipe(app.game_permit), agent_peer(app) as agent:
        command = Mock(return_value=ACK.to_dict())
        agent.handle(ev.AgentLinkMethods.HOST_COMMAND, command)
        assert await app.game_link.send_command(GOAL) == ACK
        assert await app.game_permit.request_arm(wait_for_focus=True) == ("waiting_focus", None)
        assert app.game_permit.snapshot().arm_pending
        for resource in ("stage.audio", "game.input"):
            app.safety.grant_lease(resource, "operator")
        interrupt = Mock(wraps=app.director.interrupt)
        monkeypatch.setattr(app.director, "interrupt", interrupt)
        obs.calls.clear()
        await obs.connections[0].close()
        await until(lambda: app.safety.snapshot().mode == HostMode.SAFE_STOP)
        assert (
            not app.safety.snapshot().active_leases and not app.game_permit.snapshot().arm_pending
        )
        interrupt.assert_called_once_with("obs_disconnected")
        await until(lambda: command.call_count == 2)
        assert command.call_args.args == (ev.GoalCancel(None, "obs_disconnected").to_dict(),)
        assert (await browser.api("/api/status"))[1]["obs_connected"] is False
        assert (await browser.api(live, {}))[0] == 409
        await until(lambda: any(r["requestType"] == "SetInputSettings" for r in obs.calls))
        assert {r["requestType"] for r in obs.calls[:2]} == {"GetSceneList", "GetInputList"}
        url = obs.calls[2]["requestData"]["inputSettings"]["url"]
        assert url != (await app.start()).stage_url
        assert (await browser.api("/api/status"))[1]["obs_connected"] is True
        async with link(app.stage) as ws:
            await ws.send(json.dumps({"kind": "hello", "token": url.split("#t=")[1]}))
            assert (await packet(ws))["kind"] == "welcome"
            assert app.safety.snapshot().mode == HostMode.SAFE_STOP
            assert (await browser.api(live, {}))[0] == 200


async def test_close_drains_obs_recovery(
    running: tuple[HostApp, Browser], obs: ObsServer, monkeypatch: pytest.MonkeyPatch
) -> None:
    app, _ = running
    assert app.obs
    started, finished = asyncio.Event(), asyncio.Event()

    async def preflight() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    monkeypatch.setattr(app.obs, "preflight", preflight)
    await obs.connections[0].close()
    await asyncio.wait_for(started.wait(), 2)
    await asyncio.wait_for(app.close(), 1)
    assert finished.is_set() and not app.obs.connected


async def test_game_reconnect_rotated_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    store: dict[str, cred.SessionInfo] = {}
    read = Mock(side_effect=store.get)
    monkeypatch.setattr("bellis_game.loop.session.read_session_info", read)

    def publish(info: cred.SessionInfo, target: str) -> None:
        store[target] = info

    monkeypatch.setattr(cred, "write_session_info", publish)
    monkeypatch.setattr(cred, "read_session_info", store.get)
    monkeypatch.setattr(cred, "delete_session_info", store.pop)
    first, second = (HostGameLink(GameLinkConfig("test")) for _ in range(2))
    core, model = Core(), Model((DONE,))
    model.gate = asyncio.Event()
    connected, disconnected = Mock(), asyncio.Event()
    cfg = GameSessionConfig(
        link_cred_target="test",
        reconnect=True,
        reconnect_initial_s=0.03,
        loop_config=LoopConfig(max_frame_age_s=30),
    )
    session = core.session = GameSession(
        core,
        Frames(),
        model,
        PROFILE,
        cfg,
        on_connected=connected,
        on_disconnected=disconnected.set,
    )
    run = asyncio.create_task(session.run())
    try:
        async with asyncio.timeout(5):
            await until(lambda: read.call_count >= 2)
            await first.start()
            await until(lambda: connected.call_count == 1)
            session.on_voice_changed("busy", "dialogue")
            await until(lambda: first.voice_busy)
            assert await first.send_command(GOAL) == ACK
            await model.called.wait()
            await first.close()
            await disconnected.wait()
            assert model.cancelled and core.revoked == [1]
            assert not store
            session.on_voice_changed("idle", "silence")
            await second.start()
            assert first.credentials.path != second.credentials.path
            assert first.credentials.key != second.credentials.key
            await until(lambda: second.last_event == ev.GameVoiceChanged("idle", "silence"))
            assert connected.call_count == 2 and second.snapshot().game_id == PROFILE.game_id
            assert not second.snapshot().active_goal_id and core.beats[-1] == 1
            model.gate.set()
            assert await second.send_command(replace(GOAL, goal_id="new")) == ACK
            await until(lambda: isinstance(second.last_event, ev.GoalCompleted))
            assert core.revoked == [1, 2]
    finally:
        await session.close()
        await run
        await first.close()
        await second.close()


async def test_game_close_during_backoff() -> None:
    host = HostGameLink()
    await host.start()
    cfg = GameSessionConfig(
        link_credentials=host.credentials,
        reconnect=True,
        reconnect_initial_s=30,
        reconnect_max_s=30,
    )
    connected, disconnected = asyncio.Event(), asyncio.Event()
    session = GameSession(
        Core(),
        Frames(),
        Model(()),
        PROFILE,
        cfg,
        on_connected=connected.set,
        on_disconnected=disconnected.set,
    )
    run = asyncio.create_task(session.run())
    try:
        await asyncio.wait_for(connected.wait(), 1)
        await host.close()
        await asyncio.wait_for(disconnected.wait(), 1)
        await asyncio.wait_for(session.close(), 0.3)
        assert run.done() and run.result() is None
    finally:
        await session.close()
        await host.close()
        await run


async def test_game_retry_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    read = Mock(side_effect=[cred.CredError(), OSError(), None])
    monkeypatch.setattr("bellis_game.loop.session.read_session_info", read)
    cfg = GameSessionConfig(reconnect=True, reconnect_initial_s=0.01, max_reconnect_attempts=2)
    session = GameSession(Core(), Frames(), Model(()), PROFILE, cfg)
    await asyncio.wait_for(session.run(), 1)
    assert read.call_count == 3  # Initial connection plus two retries.
    read.side_effect = None
    read.return_value = None
    with pytest.raises(ch.ChannelError):
        await GameSession(Core(), Frames(), Model(()), PROFILE).run()
