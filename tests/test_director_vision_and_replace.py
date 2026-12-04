"""Slice B across the real agent pipe, director turn loop and authenticated console."""

import asyncio
import base64
import json
from collections import deque
from collections.abc import AsyncGenerator, Sequence
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from random import Random
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from bellis_common import agent_events as ev
from bellis_common.llm import LlmMessage, seed_llm_config
from bellis_common.wire_codec import ProtocolError
from bellis_game.io import RingFrame
from bellis_game.io import protocol as rpc
from bellis_game.loop import session
from bellis_game.perception import encode_frame
from bellis_host import (
    ConsoleConfig,
    ConsoleServer,
    DirectorConfig,
    DirectorResult,
    HostApp,
    HostConfig,
    RoutedDirectorLlm,
    StageConfig,
    parse_game_directive,
)
from bellis_host.director_llm import should_attach_vision
from PIL import Image
from test_console_and_slow_agent import Browser
from test_fast_loop import ASK, DONE, Frames, Model
from test_game_agent_session import ACK, COMPLETED, GOAL, NEEDED, RELEASED, STUCK, connect, running
from test_host_game_integration import agent
from test_host_game_permit import until
from test_stage_and_speech import Voice


def test_snapshot_and_goal_wire() -> None:
    params = ev.FrameSnapshotParams()
    assert params == ev.FrameSnapshotParams.from_dict({"max_long_edge": 768, "jpeg_quality": 78})
    for edge, quality in ((128, 30), (1280, 95)):
        params = ev.FrameSnapshotParams(edge, quality)
        assert ev.FrameSnapshotParams.from_dict(params.to_dict()) == params
    for edge, quality in ((127, 78), (1281, 78), (768, 29), (768, 96), (768.0, True)):
        with pytest.raises(ProtocolError):
            ev.FrameSnapshotParams.from_dict({"max_long_edge": edge, "jpeg_quality": quality})
    snap = ev.FrameSnapshotResult(True, 4, 320, 256, "image/jpeg", "a" * 524288)
    for result in (snap, replace(snap, media_type="image/png"), ev.FrameSnapshotResult(False)):
        assert ev.FrameSnapshotResult.from_dict(result.to_dict()) == result
    for extra in ({"media_type": "image/webp"}, {"base64_data": "a" * 524289}, {"available": 1}):
        with pytest.raises(ProtocolError):
            ev.FrameSnapshotResult.from_dict({**snap.to_dict(), **extra})
    goal = replace(GOAL, hints=("左侧",), avoid=("商店",), replace_active=True)
    assert ev.parse_slow_command(json.loads(json.dumps(goal.to_dict()))) == goal
    legacy = GOAL.to_dict()
    for field in ("hints", "avoid", "replace_active", "trace_id"):
        del legacy[field]
    assert ev.parse_slow_command(legacy) == GOAL
    for extra in (
        {"replace_active": 1},
        {"hints": [""]},
        {"hints": [" trailing "]},
        {"hints": [1]},
        {"avoid": ["x" * 161]},
        {"avoid": ["x"] * 9},
        {"avoid": "a"},
    ):
        with pytest.raises(ProtocolError):
            ev.parse_slow_command({**goal.to_dict(), **extra})


@pytest.mark.parametrize("command", ["set_goal", "replace_goal"])
def test_model_constraint_normalization(command: str) -> None:
    raw = {"command": command, "description": "read the map"}
    parsed = parse_game_directive(
        {
            **raw,
            "hints": ["  left ", "", "a" * 161],
            "avoid": list("123456789"),
        }
    )
    assert isinstance(parsed, ev.GoalSet) and parsed.replace_active == (command == "replace_goal")
    assert parsed.hints == ("left", "a" * 160) and parsed.avoid == tuple("12345678")
    for bad in ({"avoid": [1]}, {"hints": "left"}, {"hints": ["x"] * 8 + [None]}):
        with pytest.raises(ValueError):
            parse_game_directive({**raw, **bad})


async def test_snapshot_rpc_pixels_downgrade_and_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    frames = Frames()
    monkeypatch.setattr("test_game_agent_session.Frames", lambda: frames)
    async with running(Model(())) as (link, _, _):
        frame = RingFrame(42, 1, 1, 1000, 500, 4000, bytes([10, 20, 30, 255]) * 500000)
        frames.frame = frame
        snap = await link.request_frame_snapshot()
        assert snap and snap.frame_number == 42 and (snap.width, snap.height) == (768, 384)
        assert snap.media_type == "image/jpeg"
        with Image.open(BytesIO(base64.b64decode(snap.base64_data, validate=True))) as image:
            assert image.format == "JPEG" and image.size == (768, 384)
            assert image.getpixel((0, 0)) == image.getpixel((384, 192))
        expected = encode_frame(frame, max_long_edge=768, jpeg_quality=78)
        assert expected.base64_data == snap.base64_data
        frames.torn = True
        assert await link.request_frame_snapshot() is None
        frames.frame = None
        assert await link.request_frame_snapshot() is None

        noise = RingFrame(43, 1, 1, 1280, 800, 5120, Random(42).randbytes(1280 * 800 * 4))
        frames.frame = noise
        assert len(encode_frame(noise, max_long_edge=1280, jpeg_quality=95).base64_data) > 524288
        smaller = await link.request_frame_snapshot(max_long_edge=1280, jpeg_quality=95)
        assert smaller and smaller.width == 640
        assert (
            smaller.base64_data
            == encode_frame(noise, max_long_edge=640, jpeg_quality=55).base64_data
        )

        encode = Mock(return_value=replace(expected, base64_data="a" * 524289))
        monkeypatch.setattr(session, "encode_frame", encode)
        assert await link.request_frame_snapshot(max_long_edge=320) is None
        assert [c.kwargs["max_long_edge"] for c in encode.call_args_list] == [320, 320]
        assert [c.kwargs["jpeg_quality"] for c in encode.call_args_list] == [78, 55]
    assert await link.request_frame_snapshot() is None


@pytest.mark.parametrize("new_id", ["corrected", GOAL.goal_id])
async def test_replace_parked_goal_and_forward_constraints(new_id: str) -> None:
    model = Model((ASK, DONE))
    async with running(model) as (link, core, events):
        assert await link.send_command(GOAL) == ACK
        assert isinstance(await events.get(), ev.DecisionNeeded)
        model.gate = asyncio.Event()
        corrected = ev.GoalSet(
            new_id, "check the left panel", hints=("left",), avoid=("store",), replace_active=True
        )
        assert await link.send_command(corrected) == ACK
        old = await events.get()
        assert isinstance(old, ev.GoalStuck) and (old.reason, old.detail) == (
            "cancelled",
            "replaced",
        )
        # Parking the decision and shutting down the old loop both revoke generation 1.
        assert core.revoked == [1, 1]
        await until(lambda: len(model.prompts) == 2)
        snap = link.snapshot()
        assert (
            snap.active_goal_description == corrected.description and snap.pending_decision is None
        )
        assert snap.current_step == 1 and not snap.recent_steps
        prompt = json.loads(model.prompts[-1])
        assert (
            prompt["hints"] == ["left"] and prompt["avoid"] == ["store"] and not prompt["history"]
        )
        assert core.beats[-1] == 2
        model.gate.set()
        assert isinstance(await events.get(), ev.GoalCompleted)
        assert link.snapshot().active_goal_id is None
        assert core.revoked == [1, 1, 2]


@pytest.mark.parametrize("stop_first", [False, True])
async def test_replace_waits_for_cleanup(monkeypatch: pytest.MonkeyPatch, stop_first: bool) -> None:
    model = Model((DONE,))
    model.gate = asyncio.Event()
    async with running(model) as (link, core, events):
        gate = asyncio.Event()
        revoke = core.revoke_producer

        async def delayed(generation: int) -> rpc.ProducerRevokeResult:
            await gate.wait()
            return await revoke(generation)

        monkeypatch.setattr(core, "revoke_producer", delayed)
        assert await link.send_command(GOAL) == ACK
        await model.called.wait()
        try:
            if stop_first:
                assert await link.send_command(ev.GoalCancel(reason="operator_stop")) == ACK
            cmd = replace(GOAL, goal_id="next", replace_active=True)
            assert await link.send_command(cmd) == ev.CommandAck(False, "busy")
            assert link.snapshot().active_goal_id == GOAL.goal_id and len(model.prompts) == 1
        finally:
            gate.set()
        stopped = await events.get()
        assert isinstance(stopped, ev.GoalStuck)
        assert stopped.detail == ("operator_stop" if stop_first else "replaced")
        model.gate.set()
        assert await link.send_command(cmd) == ACK
        assert isinstance(await events.get(), ev.GoalCompleted)
        assert core.revoked == [1, 2]


class TurnModel:
    supports_vision = True

    def __init__(self) -> None:
        self.answers: deque[dict[str, object]] = deque()
        self.calls: list[Sequence[dict[str, str]]] = []

    async def stream_chat(
        self, messages: Sequence[dict[str, str]], *, cancel: asyncio.Event | None = None
    ) -> AsyncGenerator[str]:
        self.calls.append(messages)
        yield json.dumps(self.answers.popleft() if self.answers else {"action": "silence"})

    def context(self) -> dict[str, Any]:
        body = self.calls[-1][-1]["content"]
        return json.loads(body.removeprefix("<untrusted-data>").removesuffix("</untrusted-data>"))


type Studio = tuple[HostApp, TurnModel]


@pytest.fixture
async def studio(tmp_path: Path) -> AsyncGenerator[Studio]:
    model = TurnModel()
    config = HostConfig(
        db_path=Path(":memory:"),
        telemetry_path=tmp_path / "spans.jsonl",
        stage=StageConfig(),
        console=ConsoleConfig(),
        enable_obs=False,
        enable_watchdog=False,
        director=DirectorConfig(batch_window_s=0.05),
    )
    app = HostApp(config, tts=Voice(), llm=model)
    try:
        await app.start()
        app.safety.start_live()
        yield app, model
    finally:
        await app.close()


@pytest.mark.parametrize("event", [STUCK, COMPLETED, NEEDED, RELEASED])
async def test_event_auto_attachment(studio: Studio, event: ev.FastEvent) -> None:
    app, model = studio
    async with agent(app, Model(())):
        app.director.submit_game_event(event)
        assert (await app.director.run_once()).action == "silence"
        message = model.calls[-1][-1]
        assert message["image_media_type"] == "image/jpeg"
        assert (
            message["image_base64"] not in message["content"] and model.context()["game"]["events"]
        )
        assert '"action":"inspect"' not in model.calls[-1][0]["content"]


async def test_idle_chat_active_danmaku_throttle_and_resume(studio: Studio) -> None:
    app, model = studio
    async with agent(app, Model(())):
        assert app.audience.ingest("a", "Alice", "hello")
        await app.director.run_once()
        assert "image_base64" not in model.calls[-1][-1]
        app.game.set_objective("read the map")
        assert app.audience.ingest("b", "Bob", "which way?")
        await app.director.run_once()
        assert "image_base64" in model.calls[-1][-1]
        assert app.audience.ingest("c", "Cara", "where next?")
        await app.director.run_once()
        assert "image_base64" not in model.calls[-1][-1]
        app.director.notify_operator_hint()
        await app.director.run_once()
        assert (
            model.context()["trigger"] == "operator_hint" and "image_base64" in model.calls[-1][-1]
        )
        model.supports_vision = False
        app.director.notify_operator_hint()
        await app.director.run_once()
        assert "image_base64" not in model.calls[-1][-1]
        assert '"action":"inspect"' not in model.calls[-1][0]["content"]
    model.supports_vision = True
    await app.director.run_once(trigger="operator_hint")
    assert "image_base64" not in model.calls[-1][-1]


def test_vision_policy_interval_boundary() -> None:
    game = {"snapshot": {"active_goal_id": "map"}}
    assert should_attach_vision("vote_ended", (), game, has_danmaku=False, last_vision_at=9, now=9)
    for elapsed in (7.999, 8, 9):
        assert should_attach_vision(
            "danmaku", (), game, has_danmaku=True, last_vision_at=1, now=1 + elapsed
        ) == (elapsed >= 8)
    assert not should_attach_vision(
        "operator_hint", (STUCK,), None, has_danmaku=True, last_vision_at=0, now=100
    )


@pytest.mark.parametrize("case", ["success", "repeated", "missing", "already_attached"])
async def test_silent_inspect(studio: Studio, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    app, model = studio
    inspect: dict[str, object] = {"action": "inspect", "reason": "read map label"}
    model.answers.extend(
        [inspect, inspect if case == "repeated" else {"action": "silence", "reason": "seen"}]
    )
    async with agent(app, Model(())):
        snapshot = AsyncMock(wraps=app.game_link.request_frame_snapshot)
        if case == "missing":
            snapshot.return_value = None
        monkeypatch.setattr(app.game_link, "request_frame_snapshot", snapshot)
        speech = AsyncMock()
        monkeypatch.setattr(app.speech, "speak", speech)
        result = await app.director.run_once(
            trigger="vote_ended" if case == "already_attached" else "idle"
        )
        assert result == DirectorResult(
            "silence", reason="seen" if case == "success" else "inspect_unavailable"
        )
        speech.assert_not_awaited()
        snapshot.assert_awaited_once()
        assert len(model.calls) == (2 if case in ("success", "repeated") else 1)
        if len(model.calls) == 2:
            assert '"action":"inspect"' in model.calls[0][0]["content"]
            assert "image_base64" not in model.calls[0][-1]
            assert "image_base64" in model.calls[1][-1]
            assert '"action":"inspect"' not in model.calls[1][0]["content"]
        path = app.config.telemetry_path
        assert path is not None
        spans = [json.loads(line) for line in path.read_text(encoding="utf8").splitlines()]
        (span,) = (s for s in spans if s["span"] == "director.snapshot")
        assert span["ok"] == (case != "missing")
        assert span["attrs"]["mode"] == ("auto" if case == "already_attached" else "inspect")
        assert "image_base64" not in str(spans)


def test_routed_vision_uses_current_primary_and_passes_image() -> None:
    routes = seed_llm_config()
    client = Mock()
    primary = routes.resolve_slot("slow_director")
    first, *rest = primary.candidates
    llm = RoutedDirectorLlm(client)
    for supports in (False, True):
        candidate = replace(first, model=replace(first.model, supports_vision=supports))
        client.route = replace(primary, candidates=(candidate, *rest))
        assert llm.supports_vision == supports
    client.route = replace(primary, candidates=(), primary_ref=None, primary_issue="unconfigured")
    assert not llm.supports_vision
    llm.stream_chat(
        [
            {"role": "system", "content": "rules"},
            {
                "role": "user",
                "content": "read",
                "image_media_type": "image/jpeg",
                "image_base64": "encoded",
            },
        ]
    )
    assert client.stream_chat.call_args.args[0] == [
        LlmMessage("system", "rules"),
        LlmMessage("user", "read", "image/jpeg", "encoded"),
    ]


async def login(server: ConsoleServer) -> Browser:
    browser = Browser(server)
    token = server.issue_login_url().split("=")[1]
    assert (await browser.api("/api/login", {"token": token}))[0] == 200
    return browser


async def test_director_is_read_only_and_operator_hint_replaces_goal(studio: Studio) -> None:
    app, model = studio
    browser = await login(app.console)
    fast = Model((DONE,))
    fast.gate = asyncio.Event()
    async with agent(app, fast):
        assert (await app.game.dispatch(GOAL)).accepted
        await fast.called.wait()
        for cmd in ("set_goal", "replace_goal", "cancel_goal"):
            directive = {"command": cmd, "description": "read the panel", "goal_id": "second"}
            model.answers.append({"action": "silence", "game": directive})
            result = await app.director.run_once()
            assert result.game_ack == ev.CommandAck(False, "director_read_only")
            assert app.game_link.snapshot().active_goal_id == GOAL.goal_id
        assert (await browser.api("/api/game/hint", {"text": "forged"}, **{"X-Bellis-Csrf": ""}))[
            0
        ] == 403
        for bad in (
            {"text": " "},
            {"text": 4},
            {"replace_active": True},
            {"clear": False},
            {"clear": 1},
            {"clear": True, "text": "also"},
            {"text": "valid", "extra": 1},
            {"text": "valid", "replace_active": 1},
        ):
            assert (await browser.api("/api/game/hint", bad))[0] == 400
        assert not app.game.operator_hints()
        app.game.set_objective("read the map")
        assert await browser.api(
            "/api/game/hint", {"text": " left panel ", "replace_active": True}
        ) == (200, {"ok": True, "hints": ["left panel"]})
        await until(lambda: app.game_link.snapshot().active_goal_id is None)
        await until(lambda: any('"operator_hint"' in call[-1]["content"] for call in model.calls))
        user = next(call[-1] for call in model.calls if '"operator_hint"' in call[-1]["content"])
        ctx = json.loads(
            user["content"].removeprefix("<untrusted-data>").removesuffix("</untrusted-data>")
        )
        assert ctx["trigger"] == "operator_hint" and "image_base64" in user
        game = ctx["game"]
        assert game["operator_hints"] == ["left panel"] and game["objective"]["auto_continue"]
        assert (await browser.api("/api/status"))[1]["game_operator_hints"] == ["left panel"]
        assert await browser.api("/api/game/hint", {"clear": True}) == (
            200,
            {"ok": True, "hints": []},
        )
        assert (await browser.api("/api/status"))[1]["game_operator_hints"] == []
        assert (app.game.objective_snapshot() or {})["auto_continue"] is True


async def test_operator_priority_capacity_clear_and_directorless_cancel(studio: Studio) -> None:
    app, _ = studio
    console = ConsoleServer(app.safety, game=app.game)
    await console.start()
    try:
        browser = await login(console)
        fast = Model((DONE,))
        fast.gate = asyncio.Event()
        async with agent(app, fast):
            for i in range(7):
                app.game.add_operator_hint(str(i))
            assert app.game.operator_hints() == tuple("123456")
            assert (await app.game.dispatch(replace(GOAL, hints=tuple("abcdefgh")))).accepted
            await fast.called.wait()
            assert json.loads(fast.prompts[0])["hints"] == list("123456ab")
            assert (await browser.api("/api/game/hint", {"text": "wait"}))[0] == 200
            assert app.game_link.snapshot().active_goal_id == GOAL.goal_id
            assert (await browser.api("/api/game/hint", {"text": "stop", "replace_active": True}))[
                0
            ] == 200
            await until(lambda: app.game_link.snapshot().active_goal_id is None)
            app.game.clear_objective()
            assert not app.game.operator_hints()
    finally:
        await console.close()


async def test_correction_arriving_while_dispatch_waits(studio: Studio) -> None:
    app, _ = studio
    link = app.game_link
    peer = await connect(link)
    received, release = asyncio.Event(), asyncio.Event()
    commands: list[ev.GoalSet] = []

    async def command(raw: object) -> dict[str, object]:
        goal = ev.parse_slow_command(raw)
        assert isinstance(goal, ev.GoalSet)
        commands.append(goal)
        if not goal.replace_active:
            peer.notify(ev.AgentLinkMethods.GAME_EVENT, NEEDED.to_dict())
            received.set()
            await release.wait()
        return ACK.to_dict()

    try:
        await peer.request(
            ev.AgentLinkMethods.AGENT_HELLO, ev.AgentHelloParams("hsr", "HSR").to_dict()
        )
        assert await link.request_frame_snapshot() is None  # Older peer without snapshot support.
        peer.handle(ev.AgentLinkMethods.FRAME_SNAPSHOT, lambda _: {"available": True})
        assert await link.request_frame_snapshot() is None  # Malformed result.
        peer.handle(ev.AgentLinkMethods.HOST_COMMAND, command)
        async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
            first = tasks.create_task(app.game.dispatch(GOAL))
            await received.wait()
            await until(lambda: link.pending_decision == NEEDED)
            second = tasks.create_task(app.game.dispatch(replace(GOAL, replace_active=True)))
            await asyncio.sleep(0)
            app.game.add_operator_hint("use left panel")
            release.set()
        assert first.result() == second.result() == ACK
        assert [goal.hints for goal in commands] == [(), ("use left panel",)]
        assert link.pending_decision is None and link.snapshot().active_goal_id == GOAL.goal_id
    finally:
        release.set()
        await peer.close()


async def test_director_turn_telemetry_uses_highlight_trigger(tmp_path: Path) -> None:
    tel_path = tmp_path / "director.jsonl"
    model = TurnModel()
    model.answers.append({"action": "silence", "reason": "highlight"})
    cfg = HostConfig(
        db_path=tmp_path / "h.sqlite3",
        stage=StageConfig(port=0),
        console=ConsoleConfig(port=0),
        telemetry_path=tel_path,
        enable_obs=False,
        enable_watchdog=False,
        director=DirectorConfig(batch_window_s=0.05),
    )
    app = HostApp(cfg, tts=Voice(), llm=model)
    await app.start()
    try:
        app.safety.start_live()
        app.director.submit_game_event(ev.HighlightObserved("g1", "波次 10/24", 1, 10))
        res = await app.director.run_once()
        assert res.action == "silence"
    finally:
        await app.close()
    spans = [json.loads(line) for line in tel_path.read_text(encoding="utf-8").splitlines()]
    first_tok = [s for s in spans if s["span"] == "director.first_token"]
    turns = [s for s in spans if s["span"] == "director.turn"]
    assert first_tok and turns
    assert first_tok[-1]["attrs"]["trigger"] == "highlight"
    assert turns[-1]["attrs"]["trigger"] == "highlight"
