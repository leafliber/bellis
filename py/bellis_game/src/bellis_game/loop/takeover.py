"""Read-only frame transition observer during human TAKEOVER (zero keystroke logging)."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import dataclass

import bellis_game.perception as vision
import bellis_game.skills as skills
from bellis_game.io import FrameRingTornError, RingFrame

from .notebook import SessionNotebook


@dataclass(frozen=True, slots=True)
class TakeoverSummary:
    mode_id: str
    from_anchor: str
    to_anchor: str
    anchor_path: tuple[str, ...]
    keyframe_count: int
    screen_changed: bool
    summary_text: str
    candidate_tip: str


def _extract_anchor(ocr: vision.OcrEngine | None, frame: RingFrame) -> str:
    if ocr is None:
        return ""
    headers = vision.extract_header_anchors(ocr, frame)
    if headers:
        return headers[0][:32]
    toast = vision.extract_transient_toast(ocr, frame)
    if toast:
        return toast[:32]
    diag = vision.extract_dialogue_scene(ocr, frame)
    if diag is not None and diag.line:
        return diag.formatted_line[:32]
    return ""


class TakeoverObserver:
    """Sample distinct visual transitions while human operator holds TAKEOVER control."""

    def __init__(
        self,
        frames: skills.FrameReader,
        ocr: vision.OcrEngine | None = None,
        *,
        poll_interval_s: float = 0.25,
        min_sig_dist: float = 0.06,
        max_keyframes: int = 4,
    ) -> None:
        self._frames = frames
        self._ocr = ocr
        self._poll_s = max(0.02, poll_interval_s)
        self._min_dist = min_sig_dist
        self._max_kf = max(1, max_keyframes)
        self._active = False
        self._task: asyncio.Task[None] | None = None
        self._pre_sig: bytes = b""
        self._last_sig: bytes = b""
        self._mode_id = ""
        self._from_anchor = ""
        self._stuck_milestone = ""
        self._anchors: list[str] = []
        self._keyframes = 0

    @property
    def active(self) -> bool:
        return self._active

    def _safe_latest(self) -> RingFrame | None:
        with suppress(FrameRingTornError):
            return self._frames.read_latest()
        return None

    def start(
        self,
        pre_frame: RingFrame | None = None,
        *,
        mode_id: str = "",
        screen_anchor: str = "",
        stuck_milestone: str = "",
    ) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
        frame = pre_frame or self._safe_latest()
        self._pre_sig = vision.frame_signature(frame) if frame is not None else b""
        self._last_sig = self._pre_sig
        self._mode_id = mode_id.strip()[:48]
        self._from_anchor = screen_anchor.strip()[:32]
        self._stuck_milestone = stuck_milestone.strip()[:80]
        self._anchors = [self._from_anchor] if self._from_anchor else []
        self._keyframes = 0
        self._active = True
        self._task = asyncio.create_task(self._sample_loop(frame))

    async def _sample_loop(self, initial_frame: RingFrame | None) -> None:
        if initial_frame is not None and not self._from_anchor and self._ocr is not None:
            anchor = await asyncio.to_thread(_extract_anchor, self._ocr, initial_frame)
            if anchor:
                self._from_anchor = anchor
                if anchor not in self._anchors:
                    self._anchors.append(anchor)
        while self._active and self._keyframes < self._max_kf:
            await asyncio.sleep(self._poll_s)
            if not self._active:
                break
            frame = self._safe_latest()
            if frame is None:
                continue
            sig = vision.frame_signature(frame)
            if (
                not self._last_sig
                or vision.signature_distance(self._last_sig, sig) >= self._min_dist
            ):
                self._last_sig = sig
                self._keyframes += 1
                if self._ocr is not None:
                    anchor = await asyncio.to_thread(_extract_anchor, self._ocr, frame)
                    if anchor and (not self._anchors or self._anchors[-1] != anchor):
                        self._anchors.append(anchor)

    async def finish(self) -> TakeoverSummary | None:
        if not self._active:
            return None
        self._active = False
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

        final = self._safe_latest()
        screen_changed = self._keyframes > 0
        to_anchor = self._anchors[-1] if self._anchors else ""
        if final is not None:
            final_sig = vision.frame_signature(final)
            if (
                self._pre_sig
                and vision.signature_distance(self._pre_sig, final_sig) >= self._min_dist
            ):
                screen_changed = True
                if self._keyframes == 0:
                    self._keyframes = 1
            if self._ocr is not None:
                end_anchor = await asyncio.to_thread(_extract_anchor, self._ocr, final)
                if end_anchor:
                    to_anchor = end_anchor
                    if not self._anchors or self._anchors[-1] != end_anchor:
                        self._anchors.append(end_anchor)

        if not screen_changed and len(self._anchors) <= 1:
            return None

        path = tuple(self._anchors[:6])
        arrow_path = " -> ".join(path) if path else "画面已推进至新界面"
        prefix = f"[{self._mode_id}] " if self._mode_id else ""
        target_desc = f"（原目标：{self._stuck_milestone[:36]}）" if self._stuck_milestone else ""
        summary_text = f"{prefix}真人接管界面跳转：{arrow_path}{target_desc}"[:120]
        from_label = self._from_anchor or "原卡住界面"
        to_label = to_anchor or "后续目标界面"
        candidate_tip = (
            f"在{from_label}推进时，参考真人示范界面路径（{arrow_path}），当前已抵达{to_label}"
        )[:150]
        return TakeoverSummary(
            mode_id=self._mode_id,
            from_anchor=self._from_anchor,
            to_anchor=to_anchor,
            anchor_path=path,
            keyframe_count=self._keyframes,
            screen_changed=screen_changed,
            summary_text=summary_text,
            candidate_tip=candidate_tip,
        )

    @staticmethod
    def apply_to_notebook(summary: TakeoverSummary, notebook: SessionNotebook) -> None:
        notebook.update_facts({"真人接管示范": summary.summary_text})
        notebook.add_constraints(hints=(summary.candidate_tip,))

    async def close(self) -> None:
        self._active = False
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
