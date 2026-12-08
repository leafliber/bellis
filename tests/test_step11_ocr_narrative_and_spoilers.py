"""Step 11 tests: ONNX Runtime OCR, dialogue fast-path, story journal, 3 anti-spoiler walls."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from time import perf_counter_ns
from typing import Any

import bellis_host as host
import numpy as np
import pytest
from bellis_common import agent_events as ev
from bellis_common.spoilers import (
    SPOILER_MASK_NOTICE,
    is_story_screen,
    looks_like_spoiler_danmaku,
    sanitize_mechanic_search_query,
    scrub_search_snippets,
)
from bellis_game.io import RingFrame
from bellis_game.io import protocol as rpc
from bellis_game.io.protocol import NormRect
from bellis_game.loop import FastLoop, GoalCompleted, GoalSet
from bellis_game.perception import EncodedFrame, SearchHit, SearchResult, VlmJsonResult
from bellis_game.perception.ocr import (
    CHOICE_ROI,
    DIALOGUE_ROI,
    HEADER_ROI,
    TOAST_ROI,
    OcrBox,
    OcrSnapshot,
    OnnxOcrEngine,
    decode_ctc_greedy,
    extract_boxes_from_prob_map,
    extract_dialogue_scene,
    extract_transient_toast,
)
from bellis_game.perception.ocr_models import OcrModelPaths, compute_sha256, verify_ocr_bundle
from bellis_host.game_knowledge import GameKnowledgeService
from bellis_host.narrative import StoryJournalService
from test_fast_loop import CONFIG, DONE, PRODUCER, PROFILE, Session


def _varint(n: int) -> bytes:
    out = bytearray()
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _f_var(num: int, val: int) -> bytes:
    return _varint((num << 3) | 0) + _varint(val)


def _f_bytes(num: int, payload: bytes | str) -> bytes:
    raw = payload.encode("utf-8") if isinstance(payload, str) else payload
    return _varint((num << 3) | 2) + _varint(len(raw)) + raw


def _v_info(name: str, dims: list[int | str]) -> bytes:
    sd = b"".join(_f_bytes(1, _f_bytes(2, d) if isinstance(d, str) else _f_var(1, d)) for d in dims)
    return _f_bytes(1, name) + _f_bytes(2, _f_bytes(1, _f_var(1, 1) + _f_bytes(2, sd)))


def _a_ints(name: str, vals: list[int]) -> bytes:
    return _f_bytes(1, name) + _f_var(20, 7) + b"".join(_f_var(8, v) for v in vals)


def _a_int(name: str, val: int) -> bytes:
    return _f_bytes(1, name) + _f_var(20, 2) + _f_var(3, val)


def _tensor_proto(name: str, arr: np.ndarray[Any, Any]) -> bytes:
    contig = np.ascontiguousarray(arr, dtype=np.float32)
    dims = b"".join(_f_var(1, int(d)) for d in contig.shape)
    return dims + _f_var(2, 1) + _f_bytes(8, name) + _f_bytes(9, contig.tobytes())


def _write_minimal_onnx_ocr_bundle(directory: Path) -> OcrModelPaths:
    """Build real minimal ONNX detector + CTC recognizer models executable by onnxruntime CPU."""
    n1 = (
        _f_bytes(1, "x")
        + _f_bytes(2, "m")
        + _f_bytes(4, "ReduceMax")
        + _f_bytes(5, _a_ints("axes", [1]))
        + _f_bytes(5, _a_int("keepdims", 1))
    )
    n2 = _f_bytes(1, "m") + _f_bytes(2, "r") + _f_bytes(4, "Relu")
    n3 = (
        _f_bytes(1, "r")
        + _f_bytes(1, "cmin")
        + _f_bytes(1, "cmax")
        + _f_bytes(2, "y")
        + _f_bytes(4, "Clip")
    )
    g_det = (
        _f_bytes(1, n1)
        + _f_bytes(1, n2)
        + _f_bytes(1, n3)
        + _f_bytes(2, "det")
        + _f_bytes(5, _tensor_proto("cmin", np.array(0.0)))
        + _f_bytes(5, _tensor_proto("cmax", np.array(0.95)))
        + _f_bytes(11, _v_info("x", ["N", 3, "H", "W"]))
        + _f_bytes(12, _v_info("y", ["N", 1, "H", "W"]))
    )
    det_bytes = _f_var(1, 7) + _f_bytes(7, g_det) + _f_bytes(8, _f_var(2, 11))

    logits = np.full((1, 5, 5), -6.0, dtype=np.float32)
    for t, idx in enumerate([1, 0, 2, 0, 3]):
        logits[0, t, idx] = 9.0
    rn1 = (
        _f_bytes(1, "x")
        + _f_bytes(2, "s")
        + _f_bytes(4, "ReduceMean")
        + _f_bytes(5, _a_ints("axes", [1, 2]))
        + _f_bytes(5, _a_int("keepdims", 1))
    )
    rn1b = (
        _f_bytes(1, "s")
        + _f_bytes(2, "s2")
        + _f_bytes(4, "ReduceMean")
        + _f_bytes(5, _a_ints("axes", [3]))
        + _f_bytes(5, _a_int("keepdims", 0))
    )
    rn2 = _f_bytes(1, "s2") + _f_bytes(1, "zero") + _f_bytes(2, "z") + _f_bytes(4, "Mul")
    rn3 = _f_bytes(1, "z") + _f_bytes(1, "logits") + _f_bytes(2, "y") + _f_bytes(4, "Add")
    g_rec = (
        _f_bytes(1, rn1)
        + _f_bytes(1, rn1b)
        + _f_bytes(1, rn2)
        + _f_bytes(1, rn3)
        + _f_bytes(2, "rec")
        + _f_bytes(5, _tensor_proto("zero", np.array([[[0.0]]])))
        + _f_bytes(5, _tensor_proto("logits", logits))
        + _f_bytes(11, _v_info("x", ["N", 3, 48, "W"]))
        + _f_bytes(12, _v_info("y", ["N", "T", 5]))
    )
    rec_bytes = _f_var(1, 7) + _f_bytes(7, g_rec) + _f_bytes(8, _f_var(2, 11))

    paths = OcrModelPaths(
        det_model=directory / "ch_PP-OCRv4_det_infer.onnx",
        rec_model=directory / "ch_PP-OCRv4_rec_infer.onnx",
        keys_file=directory / "ppocr_keys_v1.txt",
    )
    paths.det_model.write_bytes(det_bytes)
    paths.rec_model.write_bytes(rec_bytes)
    paths.keys_file.write_text("三\n月\n七\n", encoding="utf-8")
    return paths


def _bgra_frame(
    num: int,
    *,
    width: int = 320,
    height: int = 160,
    bg: int = 20,
    white_boxes: tuple[tuple[int, int, int, int], ...] = (),
) -> RingFrame:
    arr = np.full((height, width, 4), bg, dtype=np.uint8)
    arr[:, :, 3] = 255
    for x1, y1, x2, y2 in white_boxes:
        arr[y1:y2, x1:x2, :3] = 250
    return RingFrame(num, perf_counter_ns(), 1, width, height, width * 4, arr.tobytes())


def test_onnx_ocr_engine_executes_real_onnx_sessions_and_verifies_sha256(tmp_path: Path) -> None:
    paths = _write_minimal_onnx_ocr_bundle(tmp_path)
    det_sha = compute_sha256(paths.det_model)
    rec_sha = compute_sha256(paths.rec_model)
    key_sha = compute_sha256(paths.keys_file)
    verified = verify_ocr_bundle(
        tmp_path,
        det_sha256=det_sha,
        rec_sha256=rec_sha,
        keys_sha256=key_sha,
        min_bytes_override=16,
    )
    assert verified == paths

    with pytest.raises(ValueError, match="sha256 mismatch"):
        verify_ocr_bundle(
            tmp_path,
            det_sha256="0" * 64,
            rec_sha256=rec_sha,
            keys_sha256=key_sha,
            min_bytes_override=16,
        )

    engine = OnnxOcrEngine(paths)
    frame = _bgra_frame(1, width=320, height=160, bg=16, white_boxes=((80, 122, 220, 144),))
    full_snap = engine.scan(frame)
    assert len(full_snap.boxes) == 1
    assert full_snap.boxes[0].text == "三月七"
    assert full_snap.full_text == "三月七"
    cx, cy = full_snap.boxes[0].center
    assert 0.35 <= cx <= 0.55 and 0.72 <= cy <= 0.92

    roi_snap = engine.scan(frame, roi=DIALOGUE_ROI)
    assert len(roi_snap.boxes) == 1
    assert roi_snap.boxes[0].text == "三月七"


def test_dbnet_box_extraction_and_ctc_greedy_decoder_edge_cases() -> None:
    prob = np.zeros((64, 128), dtype=np.float32)
    prob[10:18, 12:52] = 0.85
    prob[36:46, 20:90] = 0.91
    boxes = extract_boxes_from_prob_map(prob)
    assert len(boxes) == 2
    assert boxes[0][1] < boxes[1][1]

    vocab = ("", "星", "穹", "列", "车", " ")
    probs = np.array(
        [
            [0.02, 0.92, 0.02, 0.02, 0.01, 0.01],
            [0.02, 0.90, 0.02, 0.02, 0.02, 0.02],  # duplicate collapsed by CTC
            [0.95, 0.01, 0.01, 0.01, 0.01, 0.01],  # blank separator
            [0.01, 0.01, 0.94, 0.02, 0.01, 0.01],
            [0.01, 0.01, 0.01, 0.93, 0.03, 0.01],
            [0.01, 0.01, 0.01, 0.02, 0.94, 0.01],
        ],
        dtype=np.float32,
    )
    text, score = decode_ctc_greedy(probs, vocab)
    assert text == "星穹列车"
    assert score > 0.9


class ScriptedRoiOcr:
    """Deterministic ROI-keyed OCR stub isolated strictly inside tests/."""

    def __init__(self) -> None:
        self.by_frame: dict[int, dict[NormRect, tuple[str, ...]]] = {}

    def set_frame(
        self,
        frame_num: int,
        *,
        header: tuple[str, ...] = (),
        dialogue: tuple[str, ...] = (),
        choices: tuple[str, ...] = (),
        toast: tuple[str, ...] = (),
    ) -> None:
        self.by_frame[frame_num] = {
            HEADER_ROI: header,
            DIALOGUE_ROI: dialogue,
            CHOICE_ROI: choices,
            TOAST_ROI: toast,
        }

    def scan(self, frame: RingFrame, *, roi: NormRect | None = None) -> OcrSnapshot:
        mapping = self.by_frame.get(frame.frame_number, {})
        lines = mapping.get(roi, ()) if roi is not None else ()
        boxes = tuple(
            OcrBox(
                text=line,
                score=0.96,
                left=0.2,
                top=0.75 + idx * 0.05,
                right=0.8,
                bottom=0.79 + idx * 0.05,
            )
            for idx, line in enumerate(lines)
        )
        return OcrSnapshot(boxes, "\n".join(lines))


class ManualVoice:
    def __init__(self, *, busy: bool = False) -> None:
        self.busy = busy
        self._idle = asyncio.Event()
        if not busy:
            self._idle.set()

    def set_busy(self, value: bool) -> None:
        self.busy = value
        if value:
            self._idle.clear()
        else:
            self._idle.set()

    async def wait_not_busy(self, timeout_s: float) -> bool:
        try:
            await asyncio.wait_for(self._idle.wait(), timeout_s)
            return True
        except TimeoutError:
            return not self.busy


class DialogueFastPathSession(Session):
    """Advances frame number and visual content on each Space press, transitioning to choice."""

    def __init__(self, ocr: ScriptedRoiOcr, *answers: dict[str, object]) -> None:
        super().__init__(*answers, config=replace(CONFIG, max_voice_wait_s=0.4))
        self.ocr = ocr
        self.frames.frame = _bgra_frame(1, bg=30, white_boxes=((40, 120, 260, 140),))
        self.ocr.set_frame(1, dialogue=("三月七", "开拓者，前面就是观景车厢啦！"))
        self.ocr.set_frame(2, dialogue=("丹恒", "小心行事，先确认星轨坐标。"))
        self.ocr.set_frame(
            3,
            dialogue=("姬子", "准备好出发了吗？"),
            choices=("我已经准备好了", "再等我整理一下背包"),
        )

    async def submit_action_block(self, block: rpc.ActionBlock) -> rpc.ActionSubmitResult:
        res = await super().submit_action_block(block)
        assert self.frames.frame is not None
        nxt = self.frames.frame.frame_number
        self.frames.frame = _bgra_frame(
            nxt,
            bg=30 + nxt * 35,
            white_boxes=((30 + nxt * 15, 110, 250, 142),),
        )
        return res


async def test_dialogue_fast_path_waits_for_vad_skips_vlm_and_hands_choices_to_vlm() -> None:
    ocr = ScriptedRoiOcr()
    voice = ManualVoice(busy=True)
    # Only 2 VLM calls should occur: frame 3 (branch choice click) and frame 4 (done)!
    choice_click: dict[str, object] = {
        "observation": "出现剧情分支选项",
        "screen_kind": "choice",
        "dialogue_line": "姬子: 准备好出发了吗？",
        "action": "click",
        "nx": 0.75,
        "ny": 0.52,
        "target": "选项：我已经准备好了",
        "expected_effect": "选择剧情分支",
    }
    session = DialogueFastPathSession(ocr, choice_click, DONE)
    observed_events: list[ev.FastEvent] = []

    loop = FastLoop(
        session,
        session.frames,
        session.model,
        session.executor,
        PROFILE,
        PRODUCER,
        config=replace(CONFIG, max_voice_wait_s=0.5),
        voice=voice,
        ocr=ocr,
        on_step=session.records.append,
        on_event=observed_events.append,
    )

    async def release_voice() -> None:
        await asyncio.sleep(0.06)
        voice.set_busy(False)

    release_task = asyncio.create_task(release_voice())
    out = await loop.run_goal(GoalSet("g-story", "推进观景车厢剧情", max_steps=6, timeout_s=5.0))
    await release_task

    assert isinstance(out, GoalCompleted)
    # 2 linear dialogue lines handled by 0-VLM fast-path + 2 VLM calls (choice + done):
    assert len(session.model.prompts) == 2
    assert "我已经准备好了" in session.model.prompts[0]
    assert "开拓者，前面就是观景车厢啦" in session.model.prompts[0]
    assert "小心行事，先确认星轨坐标" in session.model.prompts[0]

    scene_lines = [e.dialogue_line for e in observed_events if isinstance(e, ev.SceneObserved)]
    assert "三月七: 开拓者，前面就是观景车厢啦！" in scene_lines
    assert "丹恒: 小心行事，先确认星轨坐标。" in scene_lines


def test_transient_toast_and_tutorial_detection_via_ocr() -> None:
    ocr = ScriptedRoiOcr()
    frame = _bgra_frame(10)
    ocr.set_frame(10, toast=("开拓力不足，无法开启拟造花萼挑战",))
    assert extract_transient_toast(ocr, frame) == "开拓力不足，无法开启拟造花萼挑战"

    ocr.set_frame(11, header=("玩法说明 1/3",), dialogue=("差分宇宙方程组合规则介绍",))
    f11 = _bgra_frame(11)
    obs = extract_dialogue_scene(ocr, f11)
    assert obs is not None and obs.is_tutorial is True


def test_wall1_search_story_fuse_and_mechanic_spoiler_scrubber() -> None:
    assert is_story_screen("dialogue") is True
    assert is_story_screen("Cutscene") is True
    assert is_story_screen("choice") is True
    assert is_story_screen("menu") is False

    # Hard fuse during story screens:
    assert sanitize_mechanic_search_query("钟表把戏机关怎么解", in_story=True) == ""
    # Pure plot query outside story is rejected:
    assert sanitize_mechanic_search_query("匹诺康尼大结局幕后黑手是谁死了吗", in_story=False) == ""
    # Mechanic query mixed with spoiler keyword strips spoiler keyword and keeps mechanic query:
    cleaned = sanitize_mechanic_search_query("差分宇宙 方程合成 玩法 剧透 真实身份", in_story=False)
    assert "差分宇宙" in cleaned and "剧透" not in cleaned and "真实身份" not in cleaned

    snippets = [
        {
            "title": "匹诺康尼真结局与最终boss是星期日剧透",
            "summary": "大结局中反派背叛了主角。枘凿六合机关需要先将外圈旋转两次再对齐内圈卡槽。",
            "url": "https://example.invalid/guide",
        },
        {
            "title": "剧情人设",
            "summary": "他的真实身份其实是幕后黑手化身。",
            "url": "https://example.invalid/spoiler",
        },
    ]
    scrubbed = scrub_search_snippets(snippets)
    assert len(scrubbed) == 1
    assert scrubbed[0]["title"] == "(机制参考)"
    assert "枘凿六合机关" in scrubbed[0]["summary"]
    assert "背叛" not in scrubbed[0]["summary"]


async def test_fast_loop_hard_blocks_advisor_web_search_during_story_screen() -> None:
    ocr = ScriptedRoiOcr()
    stop_in_story: dict[str, object] = {
        "observation": "剧情选项界面卡住",
        "screen_kind": "choice",
        "dialogue_line": "流萤: 你觉得呢？",
        "action": "stop",
        "reason": "need_story_help",
        "detail": "不确定选哪个对话分支",
    }
    session = Session(stop_in_story, DONE)
    search_calls: list[str] = []

    class SpySearcher:
        @property
        def available(self) -> bool:
            return True

        async def search(
            self,
            query: str,
            *,
            count: int | None = None,
            industry: str = "game",
            trace_id: str | None = None,
        ) -> SearchResult:
            search_calls.append(query)
            return SearchResult(query, (SearchHit("t", "site", "s"),))

    class StoryAdvisor:
        def __init__(self) -> None:
            self.calls = 0

        async def complete_json(
            self,
            *,
            system_prompt: str,
            user_text: str,
            image: EncodedFrame,
            **kwargs: object,
        ) -> VlmJsonResult:
            self.calls += 1
            return VlmJsonResult(
                {
                    "observation": "剧情分支界面",
                    "status": "continue",
                    "plan": ["直接选择可见分支"],
                    "search_query": "流萤真实身份大结局剧情",
                },
                "{}",
                "advisor",
                "stop",
                1,
                None,
            )

    advisor = StoryAdvisor()
    loop = FastLoop(
        session,
        session.frames,
        session.model,
        session.executor,
        PROFILE,
        PRODUCER,
        advisor=advisor,
        searcher=SpySearcher(),
        config=CONFIG,
        ocr=ocr,
        per_milestone_steps=4,
    )
    # Set current screen kind to story ("choice") and run continuous goal for 1 milestone:
    loop._ctx.last_screen_kind = "choice"  # pyright: ignore[reportPrivateUsage]
    out = await loop.run_goal(
        GoalSet("g-cont", "完成当前剧情选择", max_steps=1, timeout_s=5.0, continuous=True)
    )
    assert isinstance(out, GoalCompleted)
    assert advisor.calls >= 1
    # Wall 1 hard-fuse: zero outbound web search calls during story screen!
    assert search_calls == []


def test_wall2_story_journal_and_wall3_danmaku_spoiler_shield(tmp_path: Path) -> None:
    store = host.HostStore(tmp_path / "host.sqlite3")
    try:
        safety = host.SafetyCore(store)
        hub = host.AudienceHub(safety, store)
        memory = host.PublicMemoryService(store)
        knowledge = GameKnowledgeService(store)
        journal = StoryJournalService(store, lines_per_episode=3)

        # Wall 3: spoiler danmaku detection, masking, slot collapsing, and memory block
        assert looks_like_spoiler_danmaku("剧透一下，其实他就是最终boss") is True
        assert looks_like_spoiler_danmaku("后面流萤会死，太刀了") is True
        assert looks_like_spoiler_danmaku("这波祝福选欢愉还是毁灭呀？") is False

        assert hub.ingest("u1", "剧透党A", "剧透一下，其实他就是幕后黑手") is True
        assert hub.ingest("u2", "剧透党B", "后面这一章角色会死") is True
        assert hub.ingest("u3", "正常观众", "贝莉晚上好！差分宇宙冲冲冲") is True

        drained = hub.drain_candidates()
        assert len(drained) == 2
        assert drained[0].spoiler_risk is True
        assert drained[0].text == SPOILER_MASK_NOTICE
        assert drained[0].count == 2
        assert drained[1] == host.DanmakuCandidate(
            "c-2", "正常观众", "贝莉晚上好!差分宇宙冲冲冲", 1
        )

        # Spoiler text and masked notice can NEVER enter public_memories or game_knowledge:
        assert memory.remember("其实他就是最终boss", viewer_name="剧透党A") is None
        assert memory.remember(SPOILER_MASK_NOTICE, viewer_name="剧透党A") is None
        assert knowledge.learn("hsr", "大结局是主角牺牲") is None

        # Wall 2: StoryJournalService strictly records observed lines & flushes episodes
        assert journal.observe_scene("hsr", "dialogue", "三月七: 欢迎来到星穹列车！") is None
        assert journal.observe_scene("hsr", "dialogue", "丹恒: 智库已经整理完毕。") is None
        ep = journal.observe_scene("hsr", "dialogue", "姬子: 咖啡刚煮好，要尝尝吗？")
        assert ep is not None
        assert ep.speakers == ("三月七", "丹恒", "姬子")
        assert ep.line_count == 3

        snap = journal.director_snapshot("hsr")
        assert snap is not None
        assert len(snap["episodes"]) == 1  # type: ignore[arg-type]
        char_names = {c["name"] for c in snap["observed_characters"]}  # type: ignore[index]
        assert {"三月七", "丹恒", "姬子"} <= char_names

        # Wire through GameController + build_messages and check Wall 2 epistemic lock prompt:
        link = host.HostGameLink()
        ctrl = host.GameController(safety, store, link, knowledge=knowledge, story_journal=journal)
        link._hello = ev.AgentHelloParams("hsr", "崩坏：星穹铁道")  # pyright: ignore[reportPrivateUsage]
        for i in range(25):
            ev_msg = ev.SceneObserved("g1", "dialogue", f"三月七: 第{i}句观测台词", i, i)
            link._narrative.append(ev_msg.dialogue_line)  # pyright: ignore[reportPrivateUsage]
            ctrl.on_game_event(ev_msg)
        # Host L0 ring buffer holds > 8 lines (up to 30 lines):
        assert len(link.snapshot().recent_narrative) == 25

        ctx = ctrl.director_context(())
        assert "observed_story" in ctx
        msgs = host.build_messages(
            host.DEFAULT_PERSONA,
            "danmaku",
            (),
            drained,
            None,
            None,
            game=ctx,
        )
        system_text = msgs[0]["content"]
        user_payload = json.loads(
            msgs[1]["content"].removeprefix("<untrusted-data>").removesuffix("</untrusted-data>")
        )
        assert "初见剧情认知时间锁" in system_text
        assert "严禁调用预训练先验知识剧透" in system_text
        assert "spoiler_risk" in system_text
        assert user_payload["candidates"][0]["spoiler_risk"] is True
        assert "spoiler_risk" not in user_payload["candidates"][1]
        assert "observed_story" in user_payload["game"]
    finally:
        store.close()
