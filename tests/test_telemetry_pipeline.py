import asyncio
import json
import multiprocessing
from collections import Counter
from dataclasses import replace
from pathlib import Path
from time import perf_counter_ns

import pytest
from bellis_common import launcher
from bellis_common.agent_events import CommandAck, GoalCompleted, GoalSet
from bellis_common.channel import ChannelCredentials
from bellis_common.telemetry import JsonlTelemetry, current_trace_id
from bellis_game.io import protocol as rpc
from bellis_game.loop import GameSession, GameSessionConfig, LoopConfig
from bellis_host import (
    ConsoleConfig,
    DirectorConfig,
    HostApp,
    HostConfig,
    IntentSource,
    MinimaxConfig,
    MiniMaxTtsClient,
    SpeechRequest,
    StageConfig,
    TtsError,
)
from test_console_and_slow_agent import Model, Player
from test_fast_loop import DONE, KEY, PROFILE, WAIT, Frames
from test_fast_loop import Model as Vision
from test_game_agent_session import Core
from test_host_game_permit import until
from test_stage_and_speech import packet, page
from websockets.asyncio.server import ServerConnection, serve

from tools import telemetry_stats


class ReceiptCore(Core):
    def __init__(self, frames: Frames):
        super().__init__()
        self.frames = frames

    async def submit_action_block(self, block: rpc.ActionBlock) -> rpc.ActionSubmitResult:
        frame = self.frames.frame
        assert frame is not None
        now = perf_counter_ns()
        self.frames.frame = replace(
            frame,
            frame_number=frame.frame_number + 1,
            capture_ns=now,
            pixels=bytes(value ^ 255 for value in frame.pixels),
        )
        self.session.on_receipt(
            rpc.ActionReceiptParams(block.producer, block.seq, (rpc.Executed(block.seq, now),))
        )
        return rpc.Accepted()


def run_agent(credentials: ChannelCredentials, path: Path) -> None:
    frames = Frames()
    core = ReceiptCore(frames)
    config = GameSessionConfig(
        link_credentials=credentials, loop_config=LoopConfig(max_frame_age_s=30)
    )
    with JsonlTelemetry(path) as telemetry:
        core.session = GameSession(
            core, frames, Vision((WAIT, KEY, DONE)), PROFILE, config, telemetry=telemetry
        )
        asyncio.run(core.session.run())


async def test_cross_process_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    host_path, game_path = tmp_path / "host.jsonl", tmp_path / "game.jsonl"
    secret, sentence = "offline-test-credential", "Private speech."
    monkeypatch.setenv("BELLIS_MINIMAX_API_KEY", secret)

    async def provider(ws: ServerConnection) -> None:
        assert ws.request and ws.request.headers["Authorization"] == f"Bearer {secret}"
        await ws.send('{"event":"connected_success"}')
        assert (await packet(ws))["event"] == "task_start"
        await ws.send('{"event":"task_started"}')
        for _ in range(2):
            assert await packet(ws) == {"event": "task_continue", "text": sentence}
            assert (await packet(ws))["event"] == "task_flush"
            for audio in ("", "0000" * 50, "0000" * 50):
                await ws.send(json.dumps(dict(event="task_continued", data={"audio": audio})))
            await ws.send('{"event":"task_flushed"}')
        await ws.wait_closed()

    async with serve(provider, "127.0.0.1", 0) as server:
        cfg = HostConfig(
            db_path=tmp_path / "host.db",
            telemetry_path=host_path,
            enable_obs=False,
            enable_watchdog=False,
            stage=StageConfig(),
            console=ConsoleConfig(),
            director=DirectorConfig(batch_window_s=30),
            tts=MinimaxConfig(endpoint=f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"),
        )
        model = Model()
        model.parts = ["", json.dumps(dict(action="speak", text=sentence * 2))]
        model.release.set()
        app = HostApp(cfg, llm=model)
        await app.start()
        proc = multiprocessing.get_context("spawn").Process(
            target=run_agent, args=(app.game_link.credentials, game_path)
        )
        proc.start()
        try:
            async with page(app.stage) as ws, asyncio.timeout(15):
                playback = asyncio.create_task(Player().play(ws))
                try:
                    await until(lambda: app.game_link.connected, 8)
                    denied = await app.speech.speak(
                        SpeechRequest("early", sentence, trace_id="early")
                    )
                    assert denied.status == "denied" and current_trace_id.get() is None
                    app.safety.start_live()
                    turn = await app.director.run_once()
                    assert turn.action == "speak" and turn.game_ack is None
                    ack = await app.game.dispatch(
                        GoalSet("map", "Open the map"),
                        source=IntentSource.OPERATOR,
                        holder="operator",
                    )
                    assert ack == CommandAck(True)
                    await until(lambda: isinstance(app.game_link.last_event, GoalCompleted), 6)
                finally:
                    playback.cancel()
                    await asyncio.gather(playback, return_exceptions=True)
        finally:
            await app.close()
            await asyncio.to_thread(proc.join, 3)
            if proc.is_alive():
                proc.kill()
                proc.join()
            assert proc.exitcode == 0
            proc.close()

    expected = {
        "director.turn": 1,
        "director.first_token": 1,
        "game.dispatch": 1,
        "speech.first_audio": 1,
        "speech.utterance": 1,
        "tts.first_audio": 2,
        "tts.synthesize": 2,
        "game.first_action": 1,
        "loop.step": 3,
        "loop.goal": 1,
    }
    raw = host_path.read_text("utf-8") + game_path.read_text("utf-8")
    rows = [json.loads(line) for line in raw.splitlines()]
    early = [row for row in rows if row["trace_id"] == "early"]
    assert len(early) == 1 and early[0]["span"] == "speech.utterance" and not early[0]["ok"]
    spans = [row for row in rows if row["span"] in expected and row["trace_id"] != "early"]
    assert Counter(row["span"] for row in spans) == expected
    game_span_names = {"game.dispatch", "game.first_action", "loop.step", "loop.goal"}
    assert len({row["trace_id"] for row in spans if row["span"] in game_span_names}) == 1
    assert len({row["trace_id"] for row in spans if row["span"] not in game_span_names}) == 1
    assert all(row["trace_id"] and row["ok"] and row["dur_ms"] >= 0 for row in spans)
    assert secret not in raw and sentence not in raw
    attrs = {row["span"]: row["attrs"] for row in spans}
    assert attrs["game.first_action"] == dict(
        goal_id="map", step=2, action="key_press", status="verified_changed"
    )
    assert attrs["speech.first_audio"] == dict(priority="chat", source="agent")
    assert attrs["speech.utterance"]["heard_chars"] == len(sentence) * 2
    assert attrs["tts.synthesize"]["samples"] == 100
    assert attrs["game.dispatch"]["goal_id"] == "map"
    assert telemetry_stats.summarize([tmp_path]).cross_process_traces == 1


async def test_tts_rejection_redacts_provider_message(tmp_path: Path) -> None:
    path = tmp_path / "tts.jsonl"
    key, text = "provider-echoed-key", "private-text"

    async def reject(ws: ServerConnection) -> None:
        await ws.send(json.dumps(dict(base_resp=dict(status_code=1004, status_msg=key + text))))

    async with serve(reject, "127.0.0.1", 0) as server:
        cfg = MinimaxConfig(endpoint=f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}")
        with JsonlTelemetry(path) as telemetry:
            async with MiniMaxTtsClient(cfg, api_key=key, telemetry=telemetry) as tts:
                with pytest.raises(TtsError):
                    await anext(tts.synthesize(text))
    raw = path.read_text("utf-8")
    assert key not in raw and text not in raw
    row = json.loads(raw)
    assert row["span"] == "tts.synthesize" and row["trace_id"] and not row["ok"]
    assert row["attrs"] == {"model": cfg.model, "samples": 0}


@pytest.mark.parametrize("mode", ["live", "all", "game"])
def test_launcher_telemetry(tmp_path: Path, mode: str) -> None:
    path = tmp_path / "two words.jsonl"
    argv = [mode, "--telemetry", str(path)]
    if mode == "game":
        argv += ["--goal", "observe"]
    args = launcher.build_parser().parse_args(argv)
    if mode != "game":
        host = launcher._host_live_args(args)  # pyright: ignore[reportPrivateUsage]
        assert host[host.index("--telemetry") + 1] == str(
            path.with_suffix(".host.jsonl") if mode == "all" else path
        )
    if mode != "live":
        game = launcher._game_common_args(args)  # pyright: ignore[reportPrivateUsage]
        assert game[game.index("--telemetry") + 1] == str(
            path.with_suffix(".game.jsonl") if mode == "all" else path
        )


def test_stats_files_and_directory(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    first, second = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    with JsonlTelemetry(first) as log:
        for i in range(1, 101):
            log.record("speech.first_audio", dur_ms=i, trace_id="shared", ok=i > 5)
        log.record("tts.synthesize", trace_id="host-only")
    with JsonlTelemetry(second) as log:
        log.record("game.first_action", trace_id="shared")
        log.record("loop.goal", trace_id="game-only")
    with first.open("ab") as stream:
        stream.write(b"\n{broken\n\xff\n[]\n")
    assert telemetry_stats.main([str(tmp_path), str(first), "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["skipped_lines"] == 4 and report["cross_process_traces"] == 1
    assert report["spans"]["speech.first_audio"] == dict(
        count=100, ok_count=95, ok_rate=0.95, p50_ms=50, p95_ms=95, p99_ms=99, max_ms=100
    )
    assert telemetry_stats.main([str(first), str(second)]) == 0
    table = capsys.readouterr().out
    assert "* speech.first_audio" in table and "* game.first_action" in table
