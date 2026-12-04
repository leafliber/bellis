import json
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from time import perf_counter_ns
from typing import cast
from unittest.mock import AsyncMock

import pytest
import test_game_agent_session as linked
from bellis_common.telemetry import JsonlTelemetry
from bellis_game.io import RingFrame
from bellis_game.io import protocol as rpc
from bellis_game.loop import ActionRecord, FastLoop, GoalCompleted, GoalStuck, StepProgress
from bellis_game.loop import session as game_session
from bellis_game.loop.guards import SessionGuards, StateLoopTracker, action_fingerprint
from bellis_game.perception import FrameMarker, encode_frame, frame_signature, signature_distance
from bellis_game.skills import (
    ClickProposal,
    ExecutionStatus,
    KeyProposal,
    ProposalError,
    parse_agent_decision,
)
from PIL import Image
from test_fast_loop import CLICK, DONE, GOAL, KEY, PRODUCER, PROFILE, Frames, Model, Session
from test_skills import HOLD, setup_executor
from test_skills import KEY as KEY_PROPOSAL

LABEL = dict(CLICK, target="进行中", expected_effect="The quest panel opens")


def screen(shade: int = 80, *, first_row: int = 80) -> RingFrame:
    pixels = bytes([first_row]) * 400 + bytes([shade]) * 39600
    return RingFrame(1, perf_counter_ns(), 1, 100, 100, 400, pixels)


def test_signatures_and_validation() -> None:
    a = frame_signature(screen(20, first_row=20), grid=4)
    b = frame_signature(screen(220, first_row=220), grid=4)
    assert a == bytes([20]) * 16 and len(frame_signature(screen())) == 256
    assert signature_distance(a, a) == 0
    assert signature_distance(a, b) == signature_distance(b, a) == pytest.approx(200 / 255)
    for grid in (0, -1, True, 2.5):
        with pytest.raises(ValueError):
            frame_signature(screen(), grid=cast(int, grid))
    for first, second in ((b"", b""), (a, b""), (a, b[:1])):
        with pytest.raises(ValueError):
            signature_distance(first, second)
    for field in ({"nx": -0.01}, {"ny": float("nan")}, {"kind": "unknown"}):
        with pytest.raises(ValueError):
            replace(FrameMarker(0, 1, "dead_point"), **field)


def test_markers_on_encoded_pixels() -> None:
    frame = screen()
    plain = encode_frame(frame, image_format="png")
    markers = [FrameMarker(0.25, 0.5, "last_click"), FrameMarker(0.75, 0.5, "dead_point")]
    marked = encode_frame(frame, image_format="png", markers=markers)
    assert plain == encode_frame(frame, image_format="png", markers=())
    assert marked.transform == plain.transform
    with Image.open(BytesIO(marked.data)) as pixels:
        assert pixels.getpixel((25, 50)) == (255, 0, 0)
        assert pixels.getpixel((75, 50)) == (255, 255, 255)
        assert pixels.getpixel((75, 54)) == (255, 69, 0)
    assert encode_frame(frame, max_long_edge=63, markers=markers) == encode_frame(
        frame, max_long_edge=63
    )


@pytest.mark.parametrize(
    ("baseline_row", "shade", "row", "status", "level"),
    [
        (80, 80, 80, "no_visual_change", "none"),
        (120, 80, 120, "no_visual_change", "none"),
        (80, 80, 120, "verified_changed", "minor"),
        (80, 180, 180, "verified_changed", "major"),
        (
            80,
            90,
            90,
            "verified_changed",
            "major",
        ),  # Luma signature alone crosses the major threshold.
    ],
)
async def test_baseline_and_change_level(
    baseline_row: int, shade: int, row: int, status: str, level: str
) -> None:
    before = screen()
    baseline = (
        replace(screen(first_row=baseline_row), frame_number=2) if baseline_row != 80 else before
    )
    after = replace(screen(shade, first_row=row), frame_number=3)
    executor, _, frames = setup_executor(baseline, after)
    outcome = await executor.execute_input(
        KEY_PROPOSAL, before_frame=before, transform=encode_frame(before).transform
    )
    assert (outcome.status, outcome.change_level, frames.reads) == (status, level, 2)
    assert outcome.baseline_ratio == pytest.approx(0.01 if baseline_row != 80 else 0)
    assert outcome.signature_diff == signature_distance(
        frame_signature(before), frame_signature(after)
    )


@pytest.mark.parametrize("hold", [False, True])
@pytest.mark.parametrize(
    ("post_shade", "status"),
    [(83, ExecutionStatus.NO_VISUAL_CHANGE), (84, ExecutionStatus.VERIFIED_CHANGED)],
)
async def test_global_luma_shimmer(hold: bool, post_shade: int, status: ExecutionStatus) -> None:
    before = screen(80)
    baseline = replace(screen(82, first_row=82), frame_number=2)
    after = replace(screen(post_shade, first_row=post_shade), frame_number=3)
    executor, core, frames = setup_executor(baseline, after)
    if hold:
        core.respond = None  # Holds do not emit action receipts.
    outcome = await executor.execute_input(
        HOLD if hold else KEY_PROPOSAL,
        before_frame=before,
        transform=encode_frame(before).transform,
    )
    assert outcome.diff and outcome.diff.changed_ratio == 0
    assert outcome.diff.mean_abs_diff == post_shade - 80
    assert outcome.status == status and frames.reads == 2


@pytest.mark.parametrize("value", [True, False, None, 0, 1, "false", []])
def test_previous_verdict_schema(value: object) -> None:
    raw = dict(DONE, observation="visible", prev_succeeded=value)
    if value is None or type(value) is bool:
        assert parse_agent_decision(raw).prev_succeeded is value
    else:
        with pytest.raises(ProposalError, match="^invalid prev_succeeded$"):
            parse_agent_decision(raw)


def test_history_fields_are_optional_and_bounded() -> None:
    record = ActionRecord(1, 2, "menu", "click", "quest", "verified_changed")
    assert (
        not {"expected_effect", "prev_succeeded", "change_level"} & record.to_prompt_dict().keys()
    )
    data = replace(
        record, expected_effect="a" * 300, prev_succeeded=False, change_level="minor"
    ).to_prompt_dict()
    assert data["expected_effect"] == "a" * 160 and data["prev_succeeded"] is False
    assert data["change_level"] == "minor"


def test_dead_points_match_screen_radius_and_evict_least_recent() -> None:
    guards = SessionGuards(max_dead_points=2)
    a, b = bytes([80]), bytes([200])
    guards.mark_dead(a, 0.2, 0.3, "a", reason="first")
    guards.mark_dead(b, 0.2, 0.3, "b", reason="first")
    refreshed = guards.mark_dead(bytes([81]), 0.21, 0.32, "a", reason="again")
    assert refreshed.failures == 2 and guards.find_dead_click(a, 0.21, 0.32) == refreshed
    assert guards.find_dead_click(a, 0.23, 0.33) is None
    guards.mark_dead(a, 0.7, 0.3, "c", reason="other")
    assert not guards.dead_points_for(b)
    assert [p.target for p in guards.dead_points_for(a)] == ["a", "c"]
    guards.clear()
    assert not guards.markers_for(a, None)


def test_same_screen_progress_skips_waits_and_resets_on_transition() -> None:
    tracker = StateLoopTracker(max_no_progress=2)
    a, b = b"A", b"z"

    def step(before: bytes, after: bytes, action: str, status: str, level: str) -> str | None:
        return tracker.observe_transition(
            before, after, action=action, status=status, change_level=level
        )

    assert step(a, a, "click", "verified_changed", "minor") is None
    assert step(a, a, "wait", "waited", "none") is None
    assert step(a, a, "decision", "resolved", "") is None
    assert tracker.no_progress == 1
    assert step(a, b, "key_press", "verified_changed", "major") is None
    assert tracker.no_progress == 0
    assert step(b, b, "click", "no_visual_change", "none") is None
    assert step(b, b, "key_press", "verified_changed", "minor") == "no_visual_progress"


@pytest.mark.parametrize("period", [2, 3, 4])
def test_state_loop_tracker_detects_periods_2_to_4(period: int) -> None:
    tracker = StateLoopTracker(max_no_progress=5)
    sigs = [bytes([i * 50]) for i in range(period)]
    seq = sigs + sigs
    result: str | None = None
    for before, after in zip(seq, seq[1:], strict=False):
        result = tracker.observe_transition(
            before, after, action="click", status="verified_changed", change_level="major"
        )
    assert result == "state_loop"


def test_action_loop_detects_cycles_under_shifting_3d_backgrounds_without_false_positives() -> None:
    # Shifting 3D signatures (distance > threshold every step) never trigger pixel state_loop,
    # yet action-sequence cycle detection catches esc/f4 (period 2) and click/f4/f4 (period 3).
    t2 = StateLoopTracker()
    out = None
    for i, key in enumerate(["key:esc", "key:f4", "key:esc", "key:f4"]):
        out = t2.observe_transition(
            bytes([i * 30]),
            bytes([i * 30 + 15]),
            action="key_press",
            status="verified_changed",
            change_level="major",
            action_key=key,
        )
    assert out == "action_loop"
    assert t2.last_loop == "key:esc -> key:f4"

    t3 = StateLoopTracker()
    clicks = [
        action_fingerprint(ClickProposal(0.21, 0.775, "go")),
        action_fingerprint(KeyProposal("f4")),
        action_fingerprint(KeyProposal("f4")),
        action_fingerprint(ClickProposal(0.21, 0.77, "go")),
        action_fingerprint(KeyProposal("f4")),
        action_fingerprint(KeyProposal("f4")),
    ]
    out3 = None
    for i, ak in enumerate(clicks):
        out3 = t3.observe_transition(
            bytes([i * 35 % 250]),
            bytes([(i * 35 + 20) % 250]),
            action="click" if isinstance(ak, tuple) else "key_press",
            status="verified_changed",
            change_level="major",
            action_key=ak,
        )
    assert out3 == "action_loop" and t3.last_loop == "click(0.21,0.77) -> key:f4 -> key:f4"

    # Menu-toggle spam (4x f4) triggers action_loop, while dialogue space/movement hold_key do not.
    t_spam = StateLoopTracker()
    results = [
        t_spam.observe_transition(
            bytes([i * 40]),
            bytes([i * 40 + 20]),
            action="key_press",
            status="verified_changed",
            change_level="major",
            action_key="key:f4",
        )
        for i in range(4)
    ]
    assert results == [None, None, None, "action_loop"]

    # Repeated near-identical clicks (3x within 0.04) under 3D backgrounds trigger action_loop.
    t_click = StateLoopTracker()
    click_results = [
        t_click.observe_transition(
            bytes([i * 40]),
            bytes([i * 40 + 20]),
            action="click",
            status="verified_changed",
            change_level="major",
            action_key=action_fingerprint(ClickProposal(0.67 + i * 0.01, 0.83, "slider")),
        )
        for i in range(3)
    ]
    assert click_results == [None, None, "action_loop"]
    assert t_click.last_loop == "click(0.69,0.83) x3"

    t_ok = StateLoopTracker()
    for ak in ("key:space", "hold:w", "scroll:down"):
        t_ok = StateLoopTracker()
        for i in range(5):
            assert (
                t_ok.observe_transition(
                    bytes([i * 40]),
                    bytes([i * 40 + 20]),
                    action="key_press",
                    status="verified_changed",
                    change_level="major",
                    action_key=ak,
                )
                is None
            )


class HoverSession(Session):
    async def submit_action_block(self, block: rpc.ActionBlock) -> rpc.ActionSubmitResult:
        result = await super().submit_action_block(block)
        frame = self.frames.frame
        assert frame is not None
        self.frames.frame = replace(
            frame, pixels=screen(first_row=120 if block.seq % 2 else 80).pixels
        )
        return result


@pytest.mark.parametrize("verdict", [False, None])
async def test_hover_clicks_blocked_before_submission(
    verdict: bool | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    s = HoverSession(LABEL, dict(LABEL, prev_succeeded=verdict), LABEL, LABEL)
    s.frames.frame = screen()
    model = AsyncMock(wraps=s.model.complete_json)
    monkeypatch.setattr(s.model, "complete_json", model)
    outcome = await s.loop.run_goal(GOAL)
    attempts = 1 if verdict is False else 2
    reason = "vlm_prev_failed" if verdict is False else "minor_no_transition"
    assert isinstance(outcome, GoalStuck) and outcome.reason == "dead_point_loop"
    assert len(s.blocks) == attempts
    assert [r.change_level for r in s.records[:attempts]] == ["minor"] * attempts
    assert all(r.diff_ratio == pytest.approx(0.01) for r in s.records[:attempts])
    assert [r.status for r in s.records[attempts:]] == ["dead_point_blocked"] * 2
    assert s.records[-1].summary.endswith(f"[dead:{reason}]")
    prompt = json.loads(s.model.prompts[1])
    assert (
        prompt["last_click"]["expected_effect"]
        == prompt["history"][0]["expected_effect"]
        == LABEL["expected_effect"]
    )
    assert "dead_points" not in prompt
    final = json.loads(s.model.prompts[-1])
    assert final["dead_points"][0]["reason"] == reason and "last_click" not in final
    with Image.open(BytesIO(model.await_args_list[1].kwargs["image"].data)) as ring:
        pixel = ring.convert("RGB").getpixel((50, 50))
        assert isinstance(pixel, tuple)
        red, green, blue = pixel
        assert red > green + 60 and red > blue + 60
    with Image.open(BytesIO(model.await_args_list[-1].kwargs["image"].data)) as cross:
        pixel = cross.convert("RGB").getpixel((50, 50))
        assert isinstance(pixel, tuple) and min(pixel) > 180


async def test_minor_key_inputs_stop_on_no_progress() -> None:
    s = HoverSession(KEY, KEY, KEY)
    s.frames.frame = screen()
    outcome = await s.loop.run_goal(GOAL)
    assert isinstance(outcome, GoalStuck) and outcome.reason == "no_visual_progress"
    assert len(s.blocks) == 3


async def test_major_transition_resets_dead_click_blocks() -> None:
    s = Session(LABEL, LABEL, KEY, LABEL, LABEL, DONE)
    s.changes.extend((False, True, False))
    outcome = await s.loop.run_goal(GOAL)
    assert isinstance(outcome, GoalCompleted)
    assert [record.status for record in s.records] == [
        "no_visual_change",
        "dead_point_blocked",
        "verified_changed",
        "no_visual_change",
        "dead_point_blocked",
        "done",
    ]
    assert s.records[2].change_level == "major" and len(s.blocks) == 3


async def test_ping_pong_stops_on_fourth_screen() -> None:
    s = Session(KEY, KEY, KEY)
    outcome = await s.loop.run_goal(replace(GOAL, max_steps=10))
    assert isinstance(outcome, GoalStuck) and outcome.reason == "state_loop"
    assert len(s.blocks) == 3 and all(r.change_level == "major" for r in s.records)


async def test_proposal_reason_in_telemetry_progress_and_next_prompt(tmp_path: Path) -> None:
    path = tmp_path / "steps.jsonl"
    s = Session(dict(LABEL, nx=2), DONE)
    progress: list[StepProgress] = []
    with JsonlTelemetry(path) as telemetry:
        loop = FastLoop(
            s,
            s.frames,
            s.model,
            s.executor,
            PROFILE,
            PRODUCER,
            telemetry=telemetry,
            on_progress=progress.append,
            on_step=s.records.append,
        )
        assert isinstance(await loop.run_goal(GOAL), GoalCompleted)
    detail = "proposal:expected normalized coordinates in [0, 1]"
    row = json.loads(path.read_text("utf-8").splitlines()[0])
    assert row["span"] == "loop.step" and row["attrs"]["error_detail"] == detail
    assert [p.summary for p in progress if p.status == "proposal_error"] == [detail]
    assert s.records[0].summary == json.loads(s.model.prompts[1])["history"][0]["summary"] == detail


async def test_session_remembers_points_until_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    frames, guards = Frames(), SessionGuards()
    monkeypatch.setattr(linked, "Frames", lambda: frames)
    monkeypatch.setattr(game_session, "SessionGuards", lambda: guards)
    model = Model((LABEL, DONE, LABEL, LABEL))
    submissions: list[rpc.ActionBlock] = []
    async with linked.running(model) as (link, core, events):

        async def click(block: rpc.ActionBlock) -> rpc.ActionSubmitResult:
            submissions.append(block)
            frame = frames.frame
            assert frame is not None
            now = perf_counter_ns()
            frames.frame = replace(frame, frame_number=frame.frame_number + 1, capture_ns=now)
            receipt = rpc.ActionReceiptParams(
                block.producer, block.seq, (rpc.Executed(block.seq, now),)
            )
            core.session.on_receipt(receipt)
            return rpc.Accepted()

        monkeypatch.setattr(core, "submit_action_block", click)
        assert await link.send_command(GOAL) == linked.ACK
        assert isinstance(await events.get(), GoalCompleted)
        assert await link.send_command(replace(GOAL, goal_id="another")) == linked.ACK
        stuck = await events.get()
        assert isinstance(stuck, GoalStuck) and stuck.reason == "dead_point_loop"
        second = json.loads(model.prompts[2])
        assert (
            second["history"] == []
            and second["dead_points"][0]["reason"] == ExecutionStatus.NO_VISUAL_CHANGE
        )
        assert len(submissions) == 1
    assert frames.frame and not guards.dead_points_for(frame_signature(frames.frame))
