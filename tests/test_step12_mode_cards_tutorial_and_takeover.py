"""Step 12 tests: ModeCard dynamic mounting, pinned mode_state, tutorial harvester, takeover."""

from __future__ import annotations

import asyncio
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
    ModeChanged,
    ModeRouter,
    SessionNotebook,
    TakeoverObserver,
)
from bellis_game.perception import (
    EncodedFrame,
    ModeCardError,
    ProfileError,
    VlmJsonResult,
    load_game_profile,
    parse_mode_card,
)
from bellis_game.perception.ocr import (
    DIALOGUE_ROI,
    HEADER_ROI,
    OcrBox,
    OcrSnapshot,
)
from bellis_game.skills import find_help_button_box, inspect_tutorial_modal
from test_fast_loop import CONFIG, DONE, PRODUCER, PROFILE, Session


def _frame(num: int, *, fill: int = 30, stripe_y: int = 20) -> RingFrame:
    arr = np.full((160, 320, 4), fill, dtype=np.uint8)
    arr[:, :, 3] = 255
    y2 = min(158, stripe_y + 24)
    arr[stripe_y:y2, 40:280, :3] = 240
    return RingFrame(num, perf_counter_ns(), 1, 320, 160, 320 * 4, arr.tobytes())


def test_hsr_profile_loads_all_declarative_mode_cards_and_validates_schema(tmp_path: Path) -> None:
    mode_ids = {card.mode_id for card in PROFILE.mode_cards}
    assert mode_ids == {
        "calyx_stamina",
        "daily_guide",
        "divergent_universe",
        "strategy_minigame",
    }
    du = next(c for c in PROFILE.mode_cards if c.mode_id == "divergent_universe")
    assert "待展开方程" in du.state_schema
    assert "宇宙碎片" in du.state_schema
    assert any("确认" in aff for aff in du.ui_affordances)

    with pytest.raises(ModeCardError, match="invalid mode_id"):
        parse_mode_card({"mode_id": "BAD ID!", "title": "x", "anchors": ["a"]})

    # Verify load_game_profile wraps ModeCardError into ProfileError
    hsr_src = (Path(__file__).resolve().parents[1] / "games" / "hsr.toml").read_text("utf-8")
    (tmp_path / "hsr.toml").write_text(hsr_src, encoding="utf-8")
    bad_dir = tmp_path / "hsr" / "modes"
    bad_dir.mkdir(parents=True)
    (bad_dir / "broken.toml").write_text('mode_id = "ok"\ntitle = "t"\n', encoding="utf-8")
    with pytest.raises(ProfileError, match="missing required list 'anchors'"):
        load_game_profile(tmp_path / "hsr.toml")


def test_mode_router_mounts_unmounts_and_protects_pinned_mode_state_from_fifo() -> None:
    router = ModeRouter(PROFILE.mode_cards)
    nb = SessionNotebook(objective="通关差分宇宙当前层", autonomous=True)

    # Mount Divergent Universe via screen text
    assert router.observe_texts(("差分宇宙 · 选择方程", "宇宙碎片 320"), nb) is True
    assert router.active_mode_id == "divergent_universe"
    assert nb.active_mode_id == "divergent_universe"
    assert "差分宇宙与模拟宇宙" in router.mode_prompt
    assert "待展开方程" in router.mode_prompt

    # Write pinned mode_state keys + 24 ordinary facts (exceeding _MAX_FACTS = 16)
    nb.update_facts(
        {
            "队伍流派": "流萤超击破",
            "待展开方程": "步离人（毁灭2/3，繁育2/2）",
            "宇宙碎片": "320",
            "当前区域": "第4区域·事件",
        }
    )
    for idx in range(24):
        nb.update_facts({f"临时观察_{idx}": f"普通动态事实_{idx}"})

    # All 4 pinned mode_state slots survive intact while ordinary facts cap at 16!
    assert nb.mode_state == {
        "队伍流派": "流萤超击破",
        "待展开方程": "步离人（毁灭2/3，繁育2/2）",
        "宇宙碎片": "320",
        "当前区域": "第4区域·事件",
    }
    assert len(nb.facts) == 16
    prompt_dict = nb.to_prompt_dict()
    assert prompt_dict["mode_state"] == nb.mode_state

    # Exiting back to Astral Express unmounts ModeCard and clears pinned mode_state
    assert router.observe_texts(("星穹列车 · 观景车厢",), nb) is True
    assert router.active_mode_id == ""
    assert nb.active_mode_id == ""
    assert nb.mode_state == {}


def test_mode_changed_wire_roundtrip_and_host_game_link_tracking() -> None:
    msg = ModeChanged("g-1", "divergent_universe", "差分宇宙与模拟宇宙", "选择方程")
    decoded = ev.parse_fast_event(msg.to_dict())
    assert isinstance(decoded, ModeChanged) and decoded == msg

    link = host.HostGameLink()
    link._hello = ev.AgentHelloParams("hsr", "崩坏：星穹铁道")  # pyright: ignore[reportPrivateUsage]
    link._goal = ev.GoalSet("g-1", "打差分宇宙")  # pyright: ignore[reportPrivateUsage]
    # Simulate active connection check for _receive_event
    assert link.snapshot().active_mode == ""
    link._active_mode = decoded.mode_id  # pyright: ignore[reportPrivateUsage]
    assert link.snapshot().active_mode == "divergent_universe"


class TutorialModalOcr:
    """Multi-page tutorial OCR fixture across frames 1 -> 2 -> 3 -> 4."""

    def scan(self, frame: RingFrame, *, roi: NormRect | None = None) -> OcrSnapshot:
        n = frame.frame_number
        if n == 1:
            header = (OcrBox("差分宇宙 · 玩法说明 1/3", 0.98, 0.12, 0.05, 0.48, 0.10),)
            body = (
                *header,
                OcrBox("方程需要凑齐对应命途的祝福数量后自动展开。", 0.96, 0.2, 0.40, 0.8, 0.46),
                OcrBox("下一页", 0.97, 0.72, 0.82, 0.84, 0.88),
            )
        elif n == 2:
            header = (OcrBox("差分宇宙 · 玩法说明 2/3", 0.98, 0.12, 0.05, 0.48, 0.10),)
            body = (
                *header,
                OcrBox("造物调试台可消耗宇宙碎片覆写不匹配的祝福。", 0.96, 0.2, 0.40, 0.8, 0.46),
                OcrBox("下一页", 0.97, 0.72, 0.82, 0.84, 0.88),
            )
        elif n == 3:
            header = (OcrBox("差分宇宙 · 玩法说明 3/3", 0.98, 0.12, 0.05, 0.48, 0.10),)
            body = (
                *header,
                OcrBox("过量转化可在首领战根据溢出伤害额外获得奖励。", 0.96, 0.2, 0.40, 0.8, 0.46),
                OcrBox("知道了", 0.97, 0.44, 0.82, 0.56, 0.88),
            )
        else:
            header = (OcrBox("差分宇宙 · 选择方程", 0.98, 0.06, 0.04, 0.32, 0.09),)
            body = header

        if roi == HEADER_ROI:
            return OcrSnapshot(header, "\n".join(b.text for b in header))
        if roi == DIALOGUE_ROI:
            return OcrSnapshot((), "")
        return OcrSnapshot(body, "\n".join(b.text for b in body))


class FlexibleVlmModel:
    """Accepts dynamically mounted ModeCard system prompts and records received prompts."""

    def __init__(self, *answers: dict[str, object]) -> None:
        self.answers = list(answers)
        self.system_prompts: list[str] = []
        self.user_prompts: list[str] = []

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_text: str,
        image: EncodedFrame,
        **kwargs: object,
    ) -> VlmJsonResult:
        self.system_prompts.append(system_prompt)
        self.user_prompts.append(user_text)
        ans = self.answers.pop(0)
        return VlmJsonResult({"observation": "方程选择完毕", **ans}, "{}", "vlm", "stop", 1, None)


class TutorialSession(Session):
    def __init__(self) -> None:
        super().__init__(DONE)
        self.frames.frame = _frame(1, fill=25, stripe_y=20)

    async def submit_action_block(self, block: rpc.ActionBlock) -> rpc.ActionSubmitResult:
        res = await super().submit_action_block(block)
        assert self.frames.frame is not None
        n = self.frames.frame.frame_number
        self.frames.frame = _frame(n, fill=25 + n * 35, stripe_y=20 + n * 25)
        return res


async def test_tutorial_harvester_reads_all_pages_before_closing_and_injects_rules() -> None:
    help_snap = OcrSnapshot(
        (
            OcrBox("差分宇宙", 0.98, 0.05, 0.04, 0.20, 0.09),
            OcrBox("?", 0.95, 0.22, 0.04, 0.25, 0.09),
        ),
        "差分宇宙\n?",
    )
    help_btn = find_help_button_box(help_snap)
    assert help_btn is not None and help_btn.text == "?"
    assert inspect_tutorial_modal(help_snap) is None

    session = TutorialSession()
    vlm = FlexibleVlmModel(DONE)
    ocr = TutorialModalOcr()
    events_seen: list[ev.FastEvent] = []
    notebook = SessionNotebook(objective="学习并开始差分宇宙", autonomous=False)

    loop = FastLoop(
        session,
        session.frames,
        vlm,
        session.executor,
        PROFILE,
        PRODUCER,
        notebook=notebook,
        config=CONFIG,
        ocr=ocr,
        on_step=session.records.append,
        on_event=events_seen.append,
    )
    out = await loop.run_goal(
        GoalSet(
            "g-tut",
            "阅读差分宇宙教学并进入选择方程",
            max_steps=1,
            timeout_s=5.0,
            continuous=True,
        )
    )
    assert isinstance(out, GoalCompleted)

    # Pages 1-3 turned & closed deterministically by harvester; VLM ran ONCE on frame 4!
    assert len(vlm.system_prompts) == 1
    sys_prompt = vlm.system_prompts[0]
    assert "[Active ModeCard: 差分宇宙与模拟宇宙 (divergent_universe)]" in sys_prompt
    assert "方程需要凑齐对应命途的祝福数量后自动展开" in sys_prompt
    assert "造物调试台可消耗宇宙碎片覆写不匹配的祝福" in sys_prompt
    assert "过量转化可在首领战根据溢出伤害额外获得奖励" in sys_prompt

    # Notebook facts also persisted all 3 tutorial pages:
    facts_blob = " ".join(f"{k}={v}" for k, v in notebook.all_facts().items())
    assert "1/3" in facts_blob and "2/3" in facts_blob and "3/3" in facts_blob

    # ModeChanged event was emitted when Divergent Universe anchor was mounted:
    mode_events = [e for e in events_seen if isinstance(e, ModeChanged)]
    assert len(mode_events) == 1
    assert mode_events[0].mode_id == "divergent_universe"


class TakeoverOcr:
    def __init__(self) -> None:
        self.headers: dict[int, str] = {
            1: "造物调试台",
            2: "选择覆写方程",
            3: "确认覆写完成",
        }

    def scan(self, frame: RingFrame, *, roi: NormRect | None = None) -> OcrSnapshot:
        title = self.headers.get(frame.frame_number, "")
        if roi == HEADER_ROI and title:
            box = OcrBox(title, 0.97, 0.06, 0.04, 0.30, 0.09)
            return OcrSnapshot((box,), title)
        return OcrSnapshot((), "")


async def test_takeover_observer_records_readonly_frame_transitions_without_keylogging() -> None:
    session = TutorialSession()
    ocr = TakeoverOcr()
    observer = TakeoverObserver(session.frames, ocr, poll_interval_s=0.02, min_sig_dist=0.04)

    pre = _frame(1, fill=20, stripe_y=15)
    session.frames.frame = pre
    observer.start(
        pre,
        mode_id="divergent_universe",
        screen_anchor="造物调试台",
        stuck_milestone="完成方程覆写",
    )
    assert observer.active is True

    await asyncio.sleep(0.035)
    session.frames.frame = _frame(2, fill=100, stripe_y=65)
    await asyncio.sleep(0.045)
    session.frames.frame = _frame(3, fill=190, stripe_y=115)
    await asyncio.sleep(0.045)

    summary = await observer.finish()
    assert observer.active is False
    assert summary is not None
    assert summary.mode_id == "divergent_universe"
    assert summary.screen_changed is True
    assert summary.anchor_path == ("造物调试台", "选择覆写方程", "确认覆写完成")
    assert summary.to_anchor == "确认覆写完成"

    nb = SessionNotebook(objective="继续差分宇宙", autonomous=True)
    TakeoverObserver.apply_to_notebook(summary, nb)
    assert "造物调试台 -> 选择覆写方程 -> 确认覆写完成" in nb.all_facts()["真人接管示范"]
    assert any("确认覆写完成" in h for h in nb.hints)
