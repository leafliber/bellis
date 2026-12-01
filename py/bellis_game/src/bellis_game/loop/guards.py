"""Screen-local click evidence for a session and transition tracking for a single goal."""

from collections import deque
from contextlib import suppress
from dataclasses import dataclass, replace
from math import hypot, isfinite

from bellis_game.io import FrameRingTornError
from bellis_game.perception import FrameMarker, frame_signature, signature_distance
from bellis_game.skills import ExecutionOutcome, ExecutionStatus, FrameReader


def after_signature(outcome: ExecutionOutcome, frames: FrameReader, before_sig: bytes) -> bytes:
    frame = outcome.after_frame
    if frame is None:
        with suppress(FrameRingTornError):
            frame = frames.read_latest()
    return frame_signature(frame) if frame else before_sig


@dataclass(frozen=True, slots=True)
class DeadPoint:
    signature: bytes
    nx: float
    ny: float
    target: str
    failures: int = 1
    reason: str = ""


@dataclass(frozen=True, slots=True)
class PendingClick:
    signature: bytes
    nx: float
    ny: float
    target: str
    expected_effect: str
    change_level: str

    def to_prompt_dict(self, *, thousand_scale: bool = False) -> dict[str, object]:
        coords: dict[str, object] = (
            {"x": round(self.nx * 1000), "y": round(self.ny * 1000)}
            if thousand_scale
            else {"nx": self.nx, "ny": self.ny}
        )
        return {
            **coords,
            "target": self.target[:160],
            "expected_effect": self.expected_effect[:160],
            "change_level": self.change_level,
        }


class SessionGuards:
    def __init__(
        self,
        *,
        same_screen_threshold: float = 0.035,
        dead_radius: float = 0.035,
        max_dead_points: int = 32,
    ) -> None:
        if not (0 <= same_screen_threshold <= 1 and isfinite(dead_radius) and dead_radius >= 0):
            raise ValueError("invalid screen threshold or dead radius")
        if type(max_dead_points) is not int or max_dead_points <= 0:
            raise ValueError("max_dead_points must be a positive integer")
        self.same_screen_threshold = same_screen_threshold
        self.dead_radius = dead_radius
        self._dead: deque[DeadPoint] = deque(maxlen=max_dead_points)
        self._minor: deque[DeadPoint] = deque(maxlen=max_dead_points)

    def dead_points_for(self, sig: bytes) -> tuple[DeadPoint, ...]:
        return tuple(
            dp
            for dp in self._dead
            if signature_distance(dp.signature, sig) <= self.same_screen_threshold
        )

    def _find(self, points: deque[DeadPoint], sig: bytes, nx: float, ny: float) -> DeadPoint | None:
        for dp in reversed(points):
            if (
                hypot(nx - dp.nx, ny - dp.ny) <= self.dead_radius
                and signature_distance(dp.signature, sig) <= self.same_screen_threshold
            ):
                return dp
        return None

    def find_dead_click(self, sig: bytes, nx: float, ny: float) -> DeadPoint | None:
        return self._find(self._dead, sig, nx, ny)

    def mark_dead(self, sig: bytes, nx: float, ny: float, target: str, *, reason: str) -> DeadPoint:
        if minor := self._find(self._minor, sig, nx, ny):
            self._minor.remove(minor)
        previous = self.find_dead_click(sig, nx, ny)
        if previous is None:
            point = DeadPoint(sig, nx, ny, target, reason=reason)
        else:
            self._dead.remove(previous)
            point = replace(previous, failures=previous.failures + 1, reason=reason)
        self._dead.append(point)
        return point

    def record_click_attempt(
        self,
        before_sig: bytes,
        after_sig: bytes,
        nx: float,
        ny: float,
        target: str,
        *,
        status: str,
        change_level: str,
        expected_effect: str = "",
    ) -> PendingClick | None:
        if status == ExecutionStatus.NO_VISUAL_CHANGE:
            self.mark_dead(before_sig, nx, ny, target, reason="no_visual_change")
        elif (
            status == ExecutionStatus.VERIFIED_CHANGED
            and change_level == "minor"
            and signature_distance(before_sig, after_sig) <= self.same_screen_threshold
        ):
            if self._find(self._minor, before_sig, nx, ny):
                self.mark_dead(before_sig, nx, ny, target, reason="minor_no_transition")
            else:
                self._minor.append(DeadPoint(before_sig, nx, ny, target))
        if change_level != "major":
            return PendingClick(before_sig, nx, ny, target, expected_effect, change_level)
        return None

    def review_click(self, pending: PendingClick | None, succeeded: bool | None) -> None:
        if pending and succeeded is False:
            self.mark_dead(
                pending.signature, pending.nx, pending.ny, pending.target, reason="vlm_prev_failed"
            )

    def markers_for(self, sig: bytes, last_click: PendingClick | None) -> list[FrameMarker]:
        markers: list[FrameMarker] = []
        if last_click is not None:
            markers.append(
                FrameMarker(last_click.nx, last_click.ny, "last_click", last_click.target)
            )
        markers.extend(
            FrameMarker(p.nx, p.ny, "dead_point", p.target) for p in self.dead_points_for(sig)
        )
        return markers

    def prompt_dead_points(
        self, sig: bytes, *, thousand_scale: bool = False
    ) -> list[dict[str, object]]:
        return [
            {
                **(
                    {"x": round(p.nx * 1000), "y": round(p.ny * 1000)}
                    if thousand_scale
                    else {"nx": p.nx, "ny": p.ny}
                ),
                "target": p.target[:160],
                "failures": p.failures,
                "reason": p.reason,
            }
            for p in self.dead_points_for(sig)
        ]

    def clear(self) -> None:
        self._dead.clear()
        self._minor.clear()


class StateLoopTracker:
    def __init__(self, *, same_screen_threshold: float = 0.035, max_no_progress: int = 3) -> None:
        self.same_screen_threshold = same_screen_threshold
        self.max_no_progress = max_no_progress
        self.no_progress = 0
        self._states: deque[bytes] = deque(maxlen=12)

    def observe_transition(
        self, before_sig: bytes, after_sig: bytes, *, action: str, status: str, change_level: str
    ) -> str | None:
        if action in ("wait", "resolved") or status == "resolved":
            return None
        threshold = self.same_screen_threshold
        if change_level != "major" and signature_distance(before_sig, after_sig) <= threshold:
            self.no_progress += 1
            if self.no_progress >= self.max_no_progress:
                return "no_visual_progress"
            return None

        self.no_progress = 0
        if not self._states or signature_distance(self._states[-1], before_sig) > threshold:
            # A screen changed independently between actions. Start a new transition sequence.
            self._states.clear()
            self._states.append(before_sig)
        self._states.append(after_sig)
        states = list(self._states)
        for period in (2, 3, 4):
            if len(states) < period * 2:
                continue
            first = states[-period * 2 : -period]
            second = states[-period:]
            if all(
                signature_distance(a, b) <= threshold for a, b in zip(first, second, strict=True)
            ) and any(signature_distance(first[0], s) > threshold for s in first[1:]):
                return "state_loop"
        return None
