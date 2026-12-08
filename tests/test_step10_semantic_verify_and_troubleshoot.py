"""Step 10 tests: local-ROI counter/shop click exemption, Crop-and-Zoom L1/L2, atomic agenda."""

from __future__ import annotations

import json
from collections import deque
from time import perf_counter_ns
from typing import Any

import pytest
from bellis_common import agent_events as ev
from bellis_game.io import RingFrame
from bellis_game.io import protocol as rpc
from bellis_game.loop import (
    FastLoop,
    GoalCompleted,
    SessionNotebook,
    decompose_activity_steps,
)
from bellis_game.perception import EncodedFrame, VlmJsonResult, encode_frame
from bellis_game.skills import (
    ClickProposal,
    ExecutionStatus,
    is_repeatable_target,
    zoom_crop_rect,
)
from test_fast_loop import CONFIG, DONE, PRODUCER, PROFILE, Session
from test_skills import setup_executor


def _patch_frame(
    num: int,
    *,
    width: int = 100,
    height: int = 100,
    bg: int = 80,
    patch_box: tuple[int, int, int, int] | None = None,
    patch_val: int = 230,
) -> RingFrame:
    stride = width * 4
    buf = bytearray([bg]) * (stride * height)
    if patch_box is not None:
        x1, y1, x2, y2 = patch_box
        row_chunk = bytes([patch_val, patch_val // 2, 255 - patch_val, 255]) * (x2 - x1)
        for y in range(y1, y2):
            start = (y * width + x1) * 4
            buf[start : start + len(row_chunk)] = row_chunk
    return RingFrame(num, perf_counter_ns(), 1, width, height, stride, bytes(buf))


async def test_local_roi_verifies_tiny_digit_change_below_global_threshold() -> None:
    # A 5x5 digit change (0.25% of 100x100 screen, < 0.5% min_changed_ratio!) next to a clicked
    # '+' button at (0.80, 0.75) must verify as VERIFIED_CHANGED with local_changed=True.
    before = _patch_frame(1, width=100, height=100, bg=80)
    after = _patch_frame(2, width=100, height=100, bg=80, patch_box=(76, 72, 81, 77), patch_val=240)
    executor, _, _ = setup_executor(before, after)
    out = await executor.execute_input(
        ClickProposal(0.80, 0.75, "增加挑战次数 +"),
        before_frame=before,
        transform=encode_frame(before).transform,
    )
    assert out.diff is not None and out.diff.changed_ratio < 0.005
    assert out.status == ExecutionStatus.VERIFIED_CHANGED
    assert out.change_level == "minor"
    assert out.local_changed is True
    assert out.local_before_sig != out.local_after_sig


class CounterSession(Session):
    """Simulates clicking Calyx '+' or shop '刷新/购买经验' 5 times on the same static screen."""

    def __init__(self, *answers: dict[str, object]) -> None:
        super().__init__(*answers)
        self.frames.frame = _patch_frame(1, width=100, height=100, bg=80)
        self._count = 0

    async def submit_action_block(self, block: rpc.ActionBlock) -> rpc.ActionSubmitResult:
        res = await super().submit_action_block(block)
        self._count += 1
        # Each click shifts the small digit glyph inside the local ROI (L0 -> L1 -> L2 -> L3 -> L4).
        x1 = 73 + (self._count % 4) * 2
        y1 = 71 + (self._count // 2) * 2
        val = min(250, 130 + self._count * 22)
        self.frames.frame = _patch_frame(
            block.seq + 1,
            width=100,
            height=100,
            bg=80,
            patch_box=(x1, y1, x1 + 5, y1 + 5),
            patch_val=val,
        )
        return res


@pytest.mark.parametrize(
    "target", ["增加挑战次数 +", "购买经验", "刷新商店", "unlabeled_counter_btn"]
)
async def test_repeated_counter_and_shop_clicks_never_false_trigger_dead_point(target: str) -> None:
    plus_click: dict[str, object] = {
        "action": "click",
        "x": 780,
        "y": 740,
        "target": target,
        "expected_effect": "counter increments",
    }
    s = CounterSession(plus_click, plus_click, plus_click, plus_click, plus_click, DONE)
    goal = ev.GoalSet("calyx-plus", "连点5次加号然后开始", max_steps=8, timeout_s=20.0)
    outcome = await s.loop.run_goal(goal)
    assert isinstance(outcome, GoalCompleted)
    assert len(s.blocks) == 5
    assert [r.status for r in s.records] == ["verified_changed"] * 5 + ["done"]


def test_repeatable_target_classifier_and_zoom_crop_clamping() -> None:
    for good in ("+", "＋", "增加次数", "购买经验", "刷新商店", "强化等级 +1", "下一页", "Reroll"):
        assert is_repeatable_target(good)
    for normal in ("开始挑战", "星轨航图", "委托", "角色详情"):
        assert not is_repeatable_target(normal)
    assert is_repeatable_target("特殊重抽按钮", extra_keywords=("重抽",))

    corner = zoom_crop_rect(0.95, 0.05, span=0.36)
    assert (corner.left, corner.top, corner.right, corner.bottom) == (0.64, 0.0, 1.0, 0.36)


class HighResZoomVlm:
    def __init__(self) -> None:
        self.calls: list[tuple[EncodedFrame, dict[str, Any]]] = []
        self._answers: deque[dict[str, object]] = deque(
            [
                # Step 1 (full frame): slightly misses dense button at (750, 800)
                {
                    "observation": "dense shop",
                    "action": "click",
                    "x": 750,
                    "y": 800,
                    "target": "刷新",
                },
                # Step 2 (L1 zoom crop): clicks real button at crop (600, 550)
                {
                    "observation": "zoomed btn",
                    "action": "click",
                    "x": 600,
                    "y": 550,
                    "target": "刷新",
                },
                # Step 3: done!
                {"observation": "refreshed", "action": "done", "evidence": "shop updated"},
            ]
        )

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_text: str,
        image: EncodedFrame,
        required_keys: frozenset[str] = frozenset(),
        allowed_keys: frozenset[str] | None = None,
        trace_id: str | None = None,
    ) -> VlmJsonResult:
        _ = system_prompt, required_keys, allowed_keys, trace_id
        payload = json.loads(user_text)
        self.calls.append((image, payload))
        ans = self._answers.popleft()
        return VlmJsonResult(ans, json.dumps(ans), "fast-vlm", "stop", 5.0, None)


async def test_l1_crop_and_zoom_retargets_missed_highres_click_and_l2_probes_after_repeat() -> None:
    s = Session(DONE)
    vlm = HighResZoomVlm()
    s.frames.frame = _patch_frame(1, width=1920, height=1080, bg=70)

    orig_submit = s.submit_action_block

    async def submit(block: rpc.ActionBlock) -> rpc.ActionSubmitResult:
        click = block.steps[0].actions[0]
        assert isinstance(click, rpc.Click)
        # First click at (1440, 864) misses (no visual change); zoomed retarget hits real button!
        s.changes.append(click.x > 1480)
        res = await orig_submit(block)
        if click.x > 1480:
            s.frames.frame = _patch_frame(
                block.seq + 2,
                width=1920,
                height=1080,
                bg=150,
            )
        return res

    s.submit_action_block = submit  # type: ignore[method-assign]
    loop = FastLoop(s, s.frames, vlm, s.executor, PROFILE, PRODUCER, config=CONFIG)
    out = await loop.run_goal(ev.GoalSet("zoom-1", "点击密集刷新按钮", max_steps=5, timeout_s=20.0))
    assert isinstance(out, GoalCompleted)
    assert len(vlm.calls) == 3

    # Step 2 received a native-resolution 0.36x0.36 crop (691x389) with zoom_crop=True and L1 hint!
    zoom_img, zoom_prompt = vlm.calls[1]
    assert zoom_prompt["zoom_crop"] is True
    assert "L1 crop-and-zoom" in zoom_prompt["troubleshoot"]
    assert zoom_img.transform.encoded_width < 800 and zoom_img.transform.encoded_height < 500
    # Red-X dead point at full-frame (750, 800) projects to center (500, 500) of crop.
    assert zoom_prompt["dead_points"][0]["x"] == 500
    assert zoom_prompt["dead_points"][0]["y"] == 500

    # And crop click (600, 550) unprojected back to full-frame (0.57 + 0.6*0.36 = 0.786 -> ~1509px)!
    second_click = s.blocks[1].steps[0].actions[0]
    assert isinstance(second_click, rpc.Click)
    assert 1505 <= second_click.x <= 1512 and 880 <= second_click.y <= 888


def test_compound_agenda_decomposes_into_atomic_sub_milestones_on_activation() -> None:
    assert len(PROFILE.agenda[0].steps) == 3
    goal = ev.GoalSet("auto-hsr", "自主游玩", max_steps=1, continuous=True, autonomous=True)
    nb = SessionNotebook.from_goal(goal, agenda=PROFILE.agenda)
    # Compound daily goal decomposes into 3 atomic sub-milestones on activation.
    assert list(nb.plan) == list(PROFILE.agenda[0].steps)
    assert nb.active_milestone() == PROFILE.agenda[0].steps[0]

    # Fallback clause decomposition works even when explicit steps=() on a long multi-clause goal.
    auto_clauses = decompose_activity_steps(
        "按 f4 打开星际和平指南，查看并安全推进今日每日实训，领取所有已达标的活跃度奖励"
    )
    assert len(auto_clauses) == 3
    # Short single-stage goal stays untouched.
    assert decompose_activity_steps("完成每日实训") == ()

    # Pinned mode state slots never get evicted when regular facts overflow _MAX_FACTS (16)!
    nb.mount_mode_schema("divergent_universe", ("archetype", "equations_need"))
    nb.update_facts({"archetype": "击破流萤队", "equations_need": "毁灭x2 同谐x1"})
    for idx in range(25):
        nb.update_facts({f"temp_{idx}": f"val_{idx}"})
    assert nb.mode_state == {"archetype": "击破流萤队", "equations_need": "毁灭x2 同谐x1"}
    assert nb.all_facts()["archetype"] == "击破流萤队"
