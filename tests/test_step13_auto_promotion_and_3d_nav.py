"""Step 13 tests: 4-state scoped knowledge auto-promotion, CameraTurn, AltClick, minimap 3D nav."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from time import perf_counter_ns

import bellis_host as host
import numpy as np
import pytest
from bellis_common import agent_events as ev
from bellis_game.io import RingFrame
from bellis_game.io import protocol as rpc
from bellis_game.io.protocol import NormRect
from bellis_game.loop import (
    FastLoop,
    GoalCompleted,
    GoalSet,
    LessonOutcome,
    ModeChanged,
)
from bellis_game.perception import (
    MINIMAP_ROI,
    EncodedFrame,
    VlmJsonResult,
    encode_frame,
    extract_minimap_reading,
    norm_rect_to_pixels,
)
from bellis_game.perception.ocr import HEADER_ROI, OcrBox, OcrSnapshot
from bellis_game.skills import (
    ActionPolicyError,
    AltClickProposal,
    CameraTurnProposal,
    ExecutionStatus,
    HoldKeyProposal,
    ProposalError,
    parse_agent_decision,
    plan_minimap_navigation,
)
from bellis_game.skills.actions import build_action_block
from bellis_host.game_knowledge import GameKnowledgeService
from test_fast_loop import CONFIG, DONE, PRODUCER, PROFILE, RELEASE, Session
from test_skills import setup_executor


def _hud_frame(
    num: int,
    *,
    width: int = 320,
    height: int = 180,
    beacon_offset: tuple[int, int] | None = None,
    heading_offset: tuple[int, int] | None = None,
    bg: int = 32,
) -> RingFrame:
    """Create a BGRA8 frame with optional top-left minimap golden quest beacon & cyan cone."""
    arr = np.full((height, width, 4), bg, dtype=np.uint8)
    arr[:, :, 3] = 255
    px = norm_rect_to_pixels(MINIMAP_ROI, width, height)
    cx = (px.left + px.right) // 2
    cy = (px.top + px.bottom) // 2
    if heading_offset is not None:
        hx, hy = cx + heading_offset[0], cy + heading_offset[1]
        # BGRA: B=245, G=215, R=40 -> bright cyan arrow/cone
        arr[hy - 1 : hy + 2, hx - 1 : hx + 2, 0] = 245
        arr[hy - 1 : hy + 2, hx - 1 : hx + 2, 1] = 215
        arr[hy - 1 : hy + 2, hx - 1 : hx + 2, 2] = 40
    if beacon_offset is not None:
        bx, by = cx + beacon_offset[0], cy + beacon_offset[1]
        # BGRA: B=35, G=195, R=248 -> golden quest diamond beacon
        arr[by - 2 : by + 2, bx - 2 : bx + 2, 0] = 35
        arr[by - 2 : by + 2, bx - 2 : bx + 2, 1] = 195
        arr[by - 2 : by + 2, bx - 2 : bx + 2, 2] = 248
    return RingFrame(num, perf_counter_ns(), 1, width, height, width * 4, arr.tobytes())


def test_four_state_scoped_knowledge_auto_promotion_and_anti_poisoning(tmp_path: Path) -> None:
    store = host.HostStore(tmp_path / "host.sqlite3")
    try:
        svc = GameKnowledgeService(store)

        # 1. Anti-poisoning: unscoped, risky monetization, and spoiler auto-lessons are blocked
        assert (
            svc.record_lesson_outcome(
                "hsr",
                mode_id="",
                screen_anchor="选择祝福",
                content="单击卡牌后需点右下角确认",
                verified=True,
            )
            is None
        )
        assert (
            svc.record_lesson_outcome(
                "hsr",
                mode_id="divergent_universe",
                screen_anchor="",
                content="单击卡牌后需点右下角确认",
                verified=True,
            )
            is None
        )
        assert (
            svc.record_lesson_outcome(
                "hsr",
                mode_id="divergent_universe",
                screen_anchor="选择祝福",
                content="点击商城充值星琼购买礼包",
                verified=True,
            )
            is None
        )
        assert (
            svc.record_lesson_outcome(
                "hsr",
                mode_id="divergent_universe",
                screen_anchor="选择祝福",
                content="剧透一下其实最终boss是幕后黑手",
                verified=True,
            )
            is None
        )

        # 2. Candidate -> Verified on first deterministic pass
        tip = "单击祝福卡牌仅预览词条,必须再点右下角确认才生效"
        v1 = svc.record_lesson_outcome(
            "hsr",
            mode_id="divergent_universe",
            screen_anchor="选择祝福",
            content=tip,
            kind="tip",
            verified=True,
        )
        assert v1 is not None
        assert v1.status == "verified"
        assert v1.pass_count == 1 and v1.fail_count == 0
        assert (v1.mode_id, v1.screen_anchor) == ("divergent_universe", "选择祝福")

        # Cross-mode isolation: never leaks into unrelated modes or unscoped global recall
        assert svc.recall("hsr", mode_id="strategy_minigame") == ()
        assert svc.recall("hsr") == ()
        # Recalled within its matching mode so it can be re-verified on Run 2:
        recalled_v1 = svc.recall("hsr", mode_id="divergent_universe", screen_anchor="选择祝福")
        assert [r.content for r in recalled_v1] == [tip]

        # 3. Verified -> Promoted full-auto promotion on 2nd cross-run pass (pass_count >= 2)
        p2 = svc.record_lesson_outcome(
            "hsr",
            mode_id="divergent_universe",
            screen_anchor="选择祝福",
            content=tip,
            kind="tip",
            verified=True,
        )
        assert p2 is not None
        assert p2.status == "promoted"
        assert p2.pass_count == 2 and p2.fail_count == 0

        # 4. Promoted -> Quarantined after 2 consecutive failures
        f1 = svc.record_lesson_outcome(
            "hsr",
            mode_id="divergent_universe",
            screen_anchor="选择祝福",
            content=tip,
            kind="tip",
            verified=False,
        )
        assert f1 is not None and f1.status == "promoted" and f1.fail_count == 1

        q2 = svc.record_lesson_outcome(
            "hsr",
            mode_id="divergent_universe",
            screen_anchor="选择祝福",
            content=tip,
            kind="tip",
            verified=False,
        )
        assert q2 is not None and q2.status == "quarantined" and q2.fail_count == 2
        # Quarantined lesson is excluded from recall so it stops poisoning future runs!
        assert svc.recall("hsr", mode_id="divergent_universe", screen_anchor="选择祝福") == ()

        # 5. Verified (1-pass) failure immediately discards flaky entry
        flaky = svc.record_lesson_outcome(
            "hsr",
            mode_id="calyx_stamina",
            screen_anchor="拟造花萼",
            content="点击右侧加号可增加单轮次数",
            verified=True,
        )
        assert flaky is not None and flaky.status == "verified"
        discarded = svc.record_lesson_outcome(
            "hsr",
            mode_id="calyx_stamina",
            screen_anchor="拟造花萼",
            content="点击右侧加号可增加单轮次数",
            verified=False,
        )
        assert discarded is None
        assert svc.list_recent(game_id="hsr") == (q2,)
    finally:
        store.close()


class DivergentHeaderOcr:
    def scan(self, frame: RingFrame, *, roi: NormRect | None = None) -> OcrSnapshot:
        if roi == HEADER_ROI:
            box = OcrBox("差分宇宙 · 选择方程", 0.98, 0.05, 0.04, 0.34, 0.09)
            return OcrSnapshot((box,), box.text)
        return OcrSnapshot((), "")


class FlexibleVlm:
    def __init__(self, *answers: dict[str, object]) -> None:
        self.answers = list(answers)

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_text: str,
        image: EncodedFrame,
        **kwargs: object,
    ) -> VlmJsonResult:
        ans = self.answers.pop(0)
        return VlmJsonResult(
            {"observation": "差分宇宙选择方程界面", **ans}, "{}", "vlm", "stop", 1, None
        )


class HypothesisAdvisor:
    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_text: str,
        image: EncodedFrame,
        **kwargs: object,
    ) -> VlmJsonResult:
        return VlmJsonResult(
            {
                "observation": "方程卡牌已高亮但未点击右下角确认",
                "status": "continue",
                "plan": ["点击右下角确认按钮提交所选方程"],
                "hypothesis": {
                    "screen_anchor": "选择方程",
                    "content": "选择方程界面单击卡牌仅预览,必须点击右下角确认按钮才完成领取",
                    "kind": "tip",
                },
            },
            "{}",
            "advisor",
            "stop",
            1,
            None,
        )


class AdvancingSession(Session):
    def __init__(self) -> None:
        super().__init__(DONE)
        self.frames.frame = _hud_frame(1, bg=30)

    async def submit_action_block(self, block: rpc.ActionBlock) -> rpc.ActionSubmitResult:
        res = await super().submit_action_block(block)
        assert self.frames.frame is not None
        n = self.frames.frame.frame_number
        self.frames.frame = _hud_frame(n, bg=30 + n * 40)
        return res


async def test_fast_loop_emits_verified_lesson_outcome_and_host_auto_promotes(
    tmp_path: Path,
) -> None:
    store = host.HostStore(tmp_path / "host.sqlite3")
    ctrl: host.GameController | None = None
    try:
        safety = host.SafetyCore(store)
        knowledge = GameKnowledgeService(store)
        link = host.HostGameLink()
        link._hello = ev.AgentHelloParams("hsr", "崩坏：星穹铁道")  # pyright: ignore[reportPrivateUsage]
        ctrl = host.GameController(safety, store, link, knowledge=knowledge)

        # Simulate 2 separate runs encountering the same Divergent Universe blocker:
        for run_idx in (1, 2):
            session = AdvancingSession()
            vlm = FlexibleVlm(
                {"action": "stop", "reason": "need_advisor", "detail": "点卡牌没跳转"},
                {
                    "action": "click",
                    "nx": 0.86,
                    "ny": 0.90,
                    "target": "右下角确认",
                    "expected_effect": "提交方程选择",
                },
                DONE,
            )
            emitted: list[ev.FastEvent] = []
            loop = FastLoop(
                session,
                session.frames,
                vlm,
                session.executor,
                PROFILE,
                PRODUCER,
                advisor=HypothesisAdvisor(),
                config=CONFIG,
                ocr=DivergentHeaderOcr(),
                on_event=emitted.append,
            )
            out = await loop.run_goal(
                GoalSet(
                    f"g-du-{run_idx}",
                    "完成当前方程选择",
                    max_steps=1,
                    timeout_s=5.0,
                    continuous=True,
                )
            )
            assert isinstance(out, GoalCompleted)
            lessons = [e for e in emitted if isinstance(e, LessonOutcome)]
            assert len(lessons) == 1
            assert lessons[0].verified is True
            assert lessons[0].mode_id == "divergent_universe"
            assert lessons[0].screen_anchor == "选择方程"
            assert ev.parse_fast_event(lessons[0].to_dict()) == lessons[0]

            for event in emitted:
                if isinstance(event, ModeChanged | LessonOutcome):
                    ctrl.on_game_event(event)

            entries = knowledge.list_recent(game_id="hsr")
            assert len(entries) == 1
            expected_status = "verified" if run_idx == 1 else "promoted"
            assert entries[0].status == expected_status
            assert entries[0].pass_count == run_idx
    finally:
        if ctrl is not None:
            await ctrl.close()
        store.close()


async def test_camera_turn_and_alt_click_compile_execute_and_fail_closed_on_release() -> None:
    # 1. Decision JSON parsing & bounds checks
    turn_dec = parse_agent_decision(
        {
            "observation": "追踪黄标在右侧",
            "action": "camera_turn",
            "dx": 260,
            "dy": -15,
            "reason": "对齐任务指引",
        }
    )
    assert isinstance(turn_dec.proposal, CameraTurnProposal)
    assert (turn_dec.proposal.dx, turn_dec.proposal.dy) == (260, -15)

    with pytest.raises(ProposalError):
        parse_agent_decision({"observation": "x", "action": "camera_turn", "dx": 0, "dy": 0})

    alt_dec = parse_agent_decision(
        {
            "observation": "3D视角下点击右上角活动图标",
            "action": "alt_click",
            "bbox_2d": [820, 60, 860, 100],
            "target": "活动快捷图标",
        }
    )
    assert isinstance(alt_dec.proposal, AltClickProposal)
    assert (alt_dec.proposal.nx, alt_dec.proposal.ny) == (0.84, 0.08)

    # 2. Policy enforcement & ActionBlock compilation (Alt scan_code=56 in HeldLedger!)
    f1 = _hud_frame(1, bg=40)
    f2 = _hud_frame(2, bg=160)
    tf = encode_frame(f1).transform

    with pytest.raises(ActionPolicyError, match="camera_turn_too_large"):
        build_action_block(CameraTurnProposal(1200, 0), PROFILE, PRODUCER, 1, f1, tf, 1.0)

    turn_blk = build_action_block(turn_dec.proposal, PROFILE, PRODUCER, 1, f1, tf, 1.0)
    assert len(turn_blk.steps) == 1
    assert turn_blk.steps[0].actions == (rpc.MouseMove(1, 260, -15),)

    alt_blk = build_action_block(alt_dec.proposal, PROFILE, PRODUCER, 2, f1, tf, 1.0)
    assert len(alt_blk.steps) == 3
    # Step 0 holds Alt (56); Step 1 clicks while still holding Alt (56); Step 2 releases Alt!
    assert alt_blk.steps[0].held == (rpc.HeldKey(56),)
    assert alt_blk.steps[1].held == (rpc.HeldKey(56),)
    assert len(alt_blk.steps[1].actions) == 1
    assert isinstance(alt_blk.steps[1].actions[0], rpc.Click)
    assert alt_blk.steps[2].held == ()

    # 3. Verified execution and mid-flight Fail-Closed release handling
    f3 = _hud_frame(3, bg=235)
    tf2 = encode_frame(f2).transform
    executor, _, _ = setup_executor(f1, f2, f2, f3)
    out_turn = await executor.execute_input(turn_dec.proposal, before_frame=f1, transform=tf)
    assert out_turn.status == ExecutionStatus.VERIFIED_CHANGED

    out_alt = await executor.execute_input(alt_dec.proposal, before_frame=f2, transform=tf2)
    assert out_alt.status == ExecutionStatus.VERIFIED_CHANGED

    # Immediate focus-lost / takeover release returns CONTROL_RELEASED cleanly
    executor.on_released(
        replace(
            RELEASE,
            reason=rpc.ReleaseReason.FOCUS_LOST,
            verification=rpc.ReleaseVerification.VERIFIED,
        )
    )
    released_out = await executor.execute_input(alt_dec.proposal, before_frame=f1, transform=tf)
    assert released_out.status == ExecutionStatus.CONTROL_RELEASED


def test_minimap_beacon_geometry_extraction_and_3d_navigation_micro_skill() -> None:
    # 1. Quest beacon off to the right (+63 deg): micro-skill plans smooth right CameraTurnProposal
    right_frame = _hud_frame(1, beacon_offset=(12, -6), heading_offset=(0, -5))
    reading_right = extract_minimap_reading(right_frame)
    assert reading_right.beacon_detected is True
    assert 45.0 <= reading_right.turn_angle_deg <= 75.0

    nav_turn = plan_minimap_navigation(reading_right)
    assert isinstance(nav_turn, CameraTurnProposal)
    assert nav_turn.dx > 0 and nav_turn.dy == 0

    # 2. Quest beacon off to the left (-90 deg): micro-skill plans smooth left CameraTurnProposal
    left_frame = _hud_frame(2, beacon_offset=(-14, 0))
    reading_left = extract_minimap_reading(left_frame)
    assert reading_left.beacon_detected is True
    assert -105.0 <= reading_left.turn_angle_deg <= -75.0
    nav_left = plan_minimap_navigation(reading_left)
    assert isinstance(nav_left, CameraTurnProposal) and nav_left.dx < 0

    # 3. Quest beacon aligned straight ahead (~0 deg): micro-skill plans HoldKeyProposal("w")
    ahead_frame = _hud_frame(3, beacon_offset=(0, -14), heading_offset=(0, -5))
    reading_ahead = extract_minimap_reading(ahead_frame)
    assert reading_ahead.beacon_detected is True
    assert abs(reading_ahead.turn_angle_deg) <= 8.0
    nav_move = plan_minimap_navigation(reading_ahead)
    assert isinstance(nav_move, HoldKeyProposal) and nav_move.key == "w"

    # 4. Empty minimap without beacon returns None
    empty_reading = extract_minimap_reading(_hud_frame(4))
    assert empty_reading.beacon_detected is False
    assert plan_minimap_navigation(empty_reading) is None
