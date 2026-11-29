import asyncio
import json
import socket
from collections.abc import AsyncGenerator, AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from bellis_common import cred
from bellis_common.agent_events import AgentLinkMethods, HighlightObserved
from bellis_host import HostApp, HostConfig, SpeechRequest, TtsChunk, VtsClient, VtsConfig
from bellis_host.preflight import HostPreflight
from test_bilibili_and_idle import BASE, LIVE, running
from test_console_and_slow_agent import Browser, Model
from test_host_game_permit import agent_peer
from test_stage_and_speech import page
from test_vts import TOKEN, auth, mouth, peer, reply, request, until
from websockets.asyncio.client import ClientConnection
from websockets.asyncio.server import ServerConnection, serve


@pytest.fixture(autouse=True)
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TEST_VTS_TOKEN", TOKEN)
    monkeypatch.setattr(cred, "read_secret_text", Mock(return_value=None))


def test_config(tmp_path: Path) -> None:
    path = tmp_path / "host.toml"
    path.write_text('[vts]\nenabled=true\n[vts.expressions]\ngrin="hk-1"\n', encoding="utf-8")
    assert HostConfig.from_toml(path).vts == VtsConfig(
        enabled=True, expressions=(("grin", "hk-1"),)
    )
    for invalid in ('"true"', "1"):
        path.write_text(f"[vts]\nenabled={invalid}\n", encoding="utf-8")
        with pytest.raises(ValueError, match="bool"):
            HostConfig.from_toml(path)


async def test_disabled() -> None:
    async with running(BASE) as (app, browser, _):
        assert (await browser.api("/api/status"))[1]["vts"] is None
        disabled = VtsClient(VtsConfig())
        for gate in (app.preflight, HostPreflight(app.safety, vts=disabled)):
            report = await gate.check()
            assert report.live_ok
            assert all(i.name != "vts" for i in (*report.items, *report.warnings))


async def test_disconnected() -> None:
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        url = f"ws://127.0.0.1:{reserved.getsockname()[1]}"
        cfg = replace(
            BASE, vts=VtsConfig(enabled=True, url=url, token_env="TEST_VTS_TOKEN", reconnect_s=0.02)
        )
        async with running(cfg) as (_, browser, _):
            report = (await browser.api("/api/preflight"))[1]
            assert report["live_ok"] and all(i["name"] != "vts" for i in report["items"])
            (warning,) = report["warnings"]
            assert warning == dict(
                name="vts", scope="live", ok=True, code="vts_not_ready", detail="VTS 未连接"
            )
            assert (await browser.api(LIVE, {}))[0] == 200
            avatar = Avatar()
            async with serve(avatar.handle, sock=reserved), asyncio.timeout(5):
                await until(lambda: bool(avatar.mouth))
                assert (await browser.api("/api/status"))[1]["vts"]["ready"] is True
                assert not (await browser.api("/api/preflight"))[1]["warnings"]


@pytest.mark.parametrize("denied", [False, True])
async def test_vts_refusals_only_warn(denied: bool) -> None:
    async with peer() as (cfg, sockets):
        cfg = replace(cfg, token_env="TEST_VTS_TOKEN")
        async with running(replace(BASE, vts=cfg)) as (app, browser, _):
            ws = await sockets.get()
            await auth(ws, accept=not denied)
            if denied:
                pending = await request(ws, "AuthenticationToken")
                (warning,) = (await app.preflight.check()).warnings
                assert warning.detail == "VTS 正在等待授权确认"
                await reply(ws, pending, {"errorID": 50, "message": TOKEN}, error=True)
                await ws.wait_closed()
                detail = "VTS 授权被拒绝"
            else:
                await reply(ws, await mouth(ws, 0), {"errorID": 454, "message": TOKEN}, error=True)
                await until(lambda: bool(app.vts and app.vts.snapshot().halted))
                detail = "VTS 口型控制已停止"
            report = (await browser.api("/api/preflight"))[1]
            (warning,) = report["warnings"]
            assert report["live_ok"] and warning["detail"] == detail
            assert warning["code"] == "vts_not_ready" and TOKEN not in repr(report)
            assert (await browser.api(LIVE, {}))[0] == 200


class Voice:
    sample_rate = 1000

    async def synthesize(
        self, text: str, *, cancel: asyncio.Event | None = None
    ) -> AsyncIterator[TtsChunk]:
        yield TtsChunk(bytes(80), self.sample_rate)
        yield TtsChunk(b"\x00\x40" * 60, self.sample_rate)


class Avatar:
    def __init__(self) -> None:
        self.mouth: list[float] = []
        self.hotkeys: list[str] = []
        self.hold_open = self.reject_hotkeys = False

    async def handle(self, ws: ServerConnection) -> None:
        await auth(ws)
        async for raw in ws:
            msg = json.loads(raw)
            if msg["messageType"] == "HotkeyTriggerRequest":
                self.hotkeys.append(msg["data"]["hotkeyID"])
                if self.reject_hotkeys:
                    await reply(ws, msg, {"errorID": 99}, error=True)
                    continue
            else:
                assert msg["messageType"] == "InjectParameterDataRequest"
                (param,) = msg["data"]["parameterValues"]
                assert param["id"] == "MouthOpen"
                self.mouth.append(param["value"])
                if self.hold_open and param["value"] > 0:
                    continue  # Block the periodic ticker. Only an out-of-band request can close.
            await reply(ws, msg, {})


@asynccontextmanager
async def studio(model: Model) -> AsyncGenerator[tuple[HostApp, Browser, ClientConnection, Avatar]]:
    avatar = Avatar()
    async with serve(avatar.handle, "127.0.0.1", 0) as listener, asyncio.timeout(8):
        vts = VtsConfig(
            enabled=True,
            url=f"ws://127.0.0.1:{listener.sockets[0].getsockname()[1]}",
            token_env="TEST_VTS_TOKEN",
            expressions=(("smile", "hk-s"), ("neutral", "hk-n"), ("highlight", "hk-h")),
            reset_expression="neutral",
            request_timeout_s=10,
            extrapolate_max_ms=0,
        )
        config = replace(BASE, vts=vts, stage=replace(BASE.stage, presentation_delay_ms=60))
        app = HostApp(config, llm=model, tts=Voice())
        try:
            info = await app.start()
            browser = Browser(app.console)
            assert (
                await browser.api(
                    "/api/login", {"token": info.console_login_url.split("#token=")[1]}
                )
            )[0] == 200
            async with page(app.stage) as ws:
                await until(lambda: bool(avatar.mouth))
                yield app, browser, ws, avatar
        finally:
            await app.close()


async def send_stage(ws: ClientConnection, kind: str, sid: str, played: int) -> None:
    await ws.send(json.dumps(dict(kind=kind, sentenceId=sid, played=played)))


async def sentence(ws: ClientConnection) -> str:
    async for frame in ws:
        if isinstance(frame, str) and (msg := json.loads(frame))["kind"] == "end":
            return msg["sentenceId"]
    pytest.fail("Stage closed before sentence end")


async def open_mouth(app: HostApp, ws: ClientConnection, avatar: Avatar) -> str:
    sid = await sentence(ws)
    env = app.speech.envelope(sid)
    assert env and env.rms_at(0) == 0 and env.rms_at(80) == 0.5
    avatar.hold_open = True
    await send_stage(ws, "started", sid, 0)
    ticks = len(avatar.mouth)
    await until(lambda: len(avatar.mouth) >= ticks + 2)
    assert not any(avatar.mouth)
    await send_stage(ws, "cursor", sid, 80)
    await until(lambda: avatar.mouth[-1] > 0)
    return sid


@pytest.mark.parametrize("stop", ["muted", "truncated", "revoke"])
async def test_stage_cursor_and_revoke(stop: str) -> None:
    async with studio(Model()) as (app, browser, ws, avatar):
        assert (await browser.api("/api/status"))[1]["vts"]["ready"] is True
        assert not (await app.preflight.check()).warnings
        assert (await browser.api(LIVE, {}))[0] == 200
        speech = asyncio.create_task(app.speech.speak(SpeechRequest("test", "你好。")))
        sid = await open_mouth(app, ws, avatar)
        if stop == "revoke":
            await asyncio.to_thread(app.safety.revoke_lease, "stage.audio", "operator")
        else:
            await send_stage(ws, stop, sid, 80)
        await until(lambda: avatar.mouth[-1] == 0)
        await send_stage(ws, "truncated", sid, 80)
        assert (await speech).status == "interrupted"
        assert not avatar.hotkeys


class BlockedModel(Model):
    async def stream_chat(
        self, messages: Sequence[dict[str, str]], *, cancel: asyncio.Event | None = None
    ) -> AsyncIterator[str]:
        try:
            yield '{"action":"speak","text":"你好。'
            await self.release.wait()
            yield '","emotion":"smile"}'
        finally:
            await self.release.wait()  # Hold the director in stream cleanup across the stop.


@pytest.mark.parametrize("stop", ["emergency", "direct", "pause"])
async def test_control_resets_while_director_is_blocked(stop: str) -> None:
    model = BlockedModel()
    async with studio(model) as (app, browser, ws, avatar):
        assert (await browser.api(LIVE, {}))[0] == 200
        turn = asyncio.create_task(app.director.run_once())
        try:
            sid = await open_mouth(app, ws, avatar)
            if stop == "direct":
                await asyncio.to_thread(app.safety.trigger_emergency, "hotkey")
            else:
                assert (await browser.api("/api/control/" + stop, {}))[0] == 200
            await until(lambda: avatar.hotkeys == ["hk-n"])
            assert avatar.mouth[-1] == 0 and not turn.done()
            await send_stage(ws, "truncated", sid, 80)
        finally:
            model.release.set()
        assert (await turn).action == "interrupted"


async def test_emotions_and_fifo_eviction() -> None:
    model = Model()
    async with studio(model) as (app, browser, ws, avatar):
        assert (await browser.api(LIVE, {}))[0] == 200
        model.parts = ['{"action":"silence","emotion":"smile"}']
        assert (await app.director.run_once()).action == "silence"
        prompt = model.messages[-1][0]["content"]
        assert '"emotion"' in prompt and "highlight、neutral、smile" in prompt
        assert "hk-s" not in prompt and avatar.hotkeys == ["hk-s"]
        ids: list[str] = []
        for emotion, reject in (("smile", False), ("hk-h", False), ("smile", True)):
            avatar.reject_hotkeys = reject
            model.parts = [json.dumps(dict(action="speak", text="一。二。三。", emotion=emotion))]
            turn = asyncio.create_task(app.director.run_once())
            for _ in range(3):
                sid = await sentence(ws)
                ids.append(sid)
                await send_stage(ws, "ended", sid, 100)
            assert (await turn).action == "speak"
        assert avatar.hotkeys == ["hk-s"] * 3
        assert app.speech.envelope(ids[0]) is None
        assert all(app.speech.envelope(sid) for sid in ids[1:])


async def test_highlight_in_live_only() -> None:
    async with studio(Model()) as (app, browser, _, avatar), agent_peer(app) as game:
        for step, live in enumerate((False, True, False)):
            if live:
                assert (await browser.api(LIVE, {}))[0] == 200
            elif step:
                assert (await browser.api("/api/control/pause", {}))[0] == 200
                await until(lambda: "hk-n" in avatar.hotkeys)
            event = HighlightObserved("goal", "亮点", step, step)
            game.notify(AgentLinkMethods.GAME_EVENT, event.to_dict())
            await until(lambda expected=event: app.game_link.last_event == expected)
            if live:
                await until(lambda: "hk-h" in avatar.hotkeys)
            # Wait for another VTS exchange after event delivery before checking ignored hotkeys.
            ticks = len(avatar.mouth)
            await until(lambda start=ticks: len(avatar.mouth) >= start + 2)
            assert avatar.hotkeys.count("hk-h") == int(step > 0)
