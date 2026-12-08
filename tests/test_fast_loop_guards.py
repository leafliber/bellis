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
    refreshed = guards.mark_dead(bytes([81]), 0.208, 0.31, "a", reason="again")
    assert refreshed.failures == 2 and guards.find_dead_click(a, 0.208, 0.31) == refreshed
    # Adjacent buttons >= 0.022 away (~42px on 1080p) must not be collateral-banned.
    assert guards.find_dead_click(a, 0.21, 0.32) is None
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


async def test_3d_background_baseline_noise_and_dead_point_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A 14% animated 3D background drift before the click must NOT turn a dead click into "major".
    before = screen(80, first_row=80)
    # Change 14 rows out of 100 (14% pixel change) to simulate 3D background sway.
    sway1 = bytes([160]) * (14 * 400) + bytes([80]) * (86 * 400)
    sway2 = bytes([165]) * (14 * 400) + bytes([80]) * (86 * 400)
    mid = replace(before, frame_number=2, capture_ns=before.capture_ns + 10_000_000, pixels=sway1)
    after = replace(before, frame_number=3, capture_ns=before.capture_ns + 20_000_000, pixels=sway2)
    executor, _, _ = setup_executor(mid, after)
    from bellis_game.perception import FrameTransform, PixelRect

    transform = FrameTransform(
        before.frame_number,
        before.capture_ns,
        before.transform_version,
        before.width,
        before.height,
        PixelRect(0, 0, before.width, before.height),
        before.width,
        before.height,
    )
    out = await executor.execute_input(
        ClickProposal(0.5, 0.5, "btn"), before_frame=before, transform=transform
    )
    assert out.baseline_ratio == pytest.approx(0.14)
    assert out.change_level != "major"

    # DeadPoint auto-expires after dead_ttl_s so a point isn't banned forever in long sessions.
    now = 1000.0
    monkeypatch.setattr("bellis_game.loop.guards.monotonic", lambda: now)
    g = SessionGuards(dead_ttl_s=60.0)
    sig = frame_signature(before)
    g.mark_dead(sig, 0.5, 0.5, "old", reason="no_visual_change")
    assert g.find_dead_click(sig, 0.5, 0.5) is not None
    now = 1061.0
    assert g.find_dead_click(sig, 0.5, 0.5) is None


async def test_rebased_heavy_3d_drift_does_not_mark_noop_drag_major() -> None:
    from bellis_game.skills import DragProposal

    before = screen(80, first_row=80)
    # 20% animated background drift before injection, and another 18% drift after injection.
    mid_px = bytes([200]) * (20 * 400) + bytes([80]) * (80 * 400)
    after_px = bytes([80]) * (2 * 400) + bytes([200]) * (20 * 400) + bytes([80]) * (78 * 400)
    mid = replace(before, frame_number=2, capture_ns=before.capture_ns + 10_000_000, pixels=mid_px)
    after = replace(
        before, frame_number=3, capture_ns=before.capture_ns + 20_000_000, pixels=after_px
    )
    executor, _, _ = setup_executor(mid, after)
    out = await executor.execute_input(
        DragProposal(0.2, 0.8, 0.5, 0.4, 500, "card->slot"),
        before_frame=before,
        transform=encode_frame(before).transform,
    )
    assert out.baseline_ratio == pytest.approx(0.20)
    assert out.status == ExecutionStatus.NO_VISUAL_CHANGE
    assert out.change_level == "none"


async def test_drag_local_roi_promotes_small_card_placement_to_major() -> None:
    from bellis_game.skills import DragProposal

    before = screen(80, first_row=80)
    # Change only an 8x8 patch (0.64% of 100x100 frame) at drop target (0.5, 0.4).
    after_buf = bytearray(before.pixels)
    for y in range(36, 44):
        for x in range(46, 54):
            off = (y * 100 + x) * 4
            after_buf[off : off + 4] = bytes([240, 220, 180, 255])
    mid = replace(before, frame_number=2, capture_ns=before.capture_ns + 10_000_000)
    after = replace(
        before, frame_number=3, capture_ns=before.capture_ns + 20_000_000, pixels=bytes(after_buf)
    )
    executor, _, _ = setup_executor(mid, after)
    out = await executor.execute_input(
        DragProposal(0.2, 0.8, 0.5, 0.4, 500, "card->slot"),
        before_frame=before,
        transform=encode_frame(before).transform,
    )
    assert out.diff is not None and out.diff.changed_ratio < 0.02
    assert out.status == ExecutionStatus.VERIFIED_CHANGED
    assert out.change_level == "major"


async def test_drag_dead_guard_markers_and_wait_history_compaction() -> None:
    from bellis_game.loop.guards import PendingDrag
    from bellis_game.loop.step_runner import record_step_entry
    from bellis_game.skills import DragProposal

    frame = screen(80, first_row=80)
    sig = frame_signature(frame)
    guards = SessionGuards()
    pending = guards.record_drag_attempt(
        sig,
        sig,
        0.13,
        0.86,
        0.44,
        0.36,
        "wrong card",
        status=ExecutionStatus.NO_VISUAL_CHANGE,
        change_level="none",
        expected_effect="deploy unit",
    )
    assert isinstance(pending, PendingDrag)
    assert guards.find_dead_drag(sig, 0.14, 0.85, 0.45, 0.37) is not None
    markers = guards.markers_for(sig, pending)
    assert {m.kind for m in markers} == {"last_drag", "dead_drag"}
    encoded = encode_frame(frame, image_format="png", markers=markers)
    assert encoded.data
    dead_prompt = guards.prompt_dead_points(sig)
    assert dead_prompt[0]["kind"] == "drag" and dead_prompt[0]["from_x"] == 130

    # End-to-end FastLoop blocks repeated dead drags and escalates to dead_point_loop.
    bad_drag: dict[str, object] = {
        "action": "drag",
        "from_x": 130,
        "from_y": 860,
        "to_x": 440,
        "to_y": 360,
        "target": "buy_xp_by_mistake",
        "expected_effect": "deploy",
    }
    s = Session(bad_drag, bad_drag, bad_drag)
    s.changes.append(False)
    outcome = await s.loop.run_goal(GOAL)
    assert isinstance(outcome, GoalStuck) and outcome.reason == "dead_point_loop"
    assert [r.status for r in s.records] == [
        "no_visual_change",
        "dead_drag_blocked",
        "dead_drag_blocked",
    ]
    assert len(s.blocks) == 1
    assert "last_drag" in json.loads(s.model.prompts[1])
    assert isinstance(DragProposal(0.2, 0.8, 0.5, 0.4, 500, "ok"), DragProposal)

    # Consecutive waits coalesce in prompt history while preserving individual on_step records.
    hist: list[ActionRecord] = []
    emitted: list[ActionRecord] = []
    for i in range(1, 5):
        rec = ActionRecord(i, i, "combat", "wait", "3000 ms", "waited", 0.9)
        record_step_entry(hist, emitted.append, lambda *a, **kw: None, GOAL, i, rec)
    assert len(emitted) == 4 and len(hist) == 1
    assert hist[0].summary == "3000 ms (x4, total 12000 ms)"
