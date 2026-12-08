"""Four-tier deterministic troubleshooting ladder (L1 zoom, L2 modal/cursor probe, L3 toast)."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from math import hypot

from bellis_game.io import RingFrame
from bellis_game.io.protocol import NormRect
from bellis_game.perception import signature_distance
from bellis_game.skills import ClickProposal, ExecutionStatus, zoom_crop_rect


@dataclass(frozen=True, slots=True)
class TroubleshootPlan:
    level: str
    crop: NormRect | None = None
    hint: str = ""
    target: str = ""


class Troubleshooter:
    """Track per-screen interaction failures and escalate deterministic recovery aids."""

    def __init__(
        self,
        *,
        same_screen_threshold: float = 0.035,
        min_zoom_dim: int = 400,
        zoom_span: float = 0.36,
    ) -> None:
        self.same_screen_threshold = same_screen_threshold
        self.min_zoom_dim = min_zoom_dim
        self.zoom_span = zoom_span
        self._missed_click: tuple[bytes, float, float, str] | None = None
        self._zoomed: deque[tuple[bytes, float, float]] = deque(maxlen=16)
        self._last_sig: bytes | None = None
        self._screen_failures = 0
        self._toast_hint = ""

    def clear(self) -> None:
        self._missed_click = None
        self._zoomed.clear()
        self._last_sig = None
        self._screen_failures = 0
        self._toast_hint = ""

    def set_transient_toast(self, toast: str) -> None:
        clean = " ".join(toast.split())[:140].strip()
        if clean:
            self._toast_hint = clean

    def _same(self, a: bytes, b: bytes) -> bool:
        return len(a) == len(b) and signature_distance(a, b) <= self.same_screen_threshold

    def _already_zoomed(self, sig: bytes, nx: float, ny: float) -> bool:
        return any(
            self._same(z_sig, sig) and hypot(z_nx - nx, z_ny - ny) <= 0.03
            for z_sig, z_nx, z_ny in self._zoomed
        )

    def plan_for_frame(self, frame: RingFrame, sig: bytes) -> TroubleshootPlan | None:
        if self._toast_hint:
            toast, self._toast_hint = self._toast_hint, ""
            self._missed_click = None
            return TroubleshootPlan(
                level="L3_toast",
                hint=(
                    f"L3 precondition toast observed: '{toast}'. Satisfy or adjust this "
                    "precondition instead of repeating the blocked click."
                ),
            )

        missed = self._missed_click
        if missed is not None:
            self._missed_click = None
            m_sig, nx, ny, target = missed
            if (
                self._same(m_sig, sig)
                and min(frame.width, frame.height) >= self.min_zoom_dim
                and not self._already_zoomed(sig, nx, ny)
            ):
                self._zoomed.append((sig, nx, ny))
                crop = zoom_crop_rect(nx, ny, span=self.zoom_span)
                return TroubleshootPlan(
                    level="L1_zoom",
                    crop=crop,
                    target=target,
                    hint=(
                        f"L1 crop-and-zoom around missed target '{target[:60]}': red-X marks the "
                        "missed spot; click the true control center in 0-1000 crop coordinates, "
                        "or use key_press/stop if occluded."
                    ),
                )

        if (
            self._last_sig is not None
            and self._same(self._last_sig, sig)
            and self._screen_failures >= 2
        ):
            return TroubleshootPlan(
                level="L2_modal_probe",
                hint=(
                    "L2 modal/cursor probe: repeated pointer inputs failed on this screen. "
                    "Check if 3D camera locks the cursor (use key_press hotkeys f4/esc/j/m/v), "
                    "dismiss floating modal overlays, or press esc to return to a baseline screen."
                ),
            )
        return None

    def record_step(
        self,
        before_sig: bytes,
        after_sig: bytes,
        proposal: object,
        *,
        status: str,
        change_level: str,
        local_progressed: bool = False,
    ) -> None:
        transitioned = not self._same(before_sig, after_sig) or change_level == "major"
        if transitioned or local_progressed:
            self._screen_failures = 0
            self._missed_click = None
            self._last_sig = after_sig
            return

        if self._last_sig is None or not self._same(self._last_sig, after_sig):
            self._screen_failures = 0
        self._last_sig = after_sig

        if status in (
            ExecutionStatus.NO_VISUAL_CHANGE,
            "dead_point_blocked",
            "dead_drag_blocked",
        ):
            self._screen_failures += 1
            if isinstance(proposal, ClickProposal) and status == ExecutionStatus.NO_VISUAL_CHANGE:
                self._missed_click = (before_sig, proposal.nx, proposal.ny, proposal.target)
            else:
                self._missed_click = None
        else:
            self._missed_click = None
