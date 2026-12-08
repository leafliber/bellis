"""Screen-local click/drag evidence and narrow dead-zone guards with local-ROI exemption."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from math import hypot, isfinite
from time import monotonic

from bellis_game.perception import FrameMarker, signature_distance
from bellis_game.skills import ClickProposal, DragProposal, ExecutionStatus

from .loop_tracker import (
    ActionKey as ActionKey,
)
from .loop_tracker import (
    StateLoopTracker as StateLoopTracker,
)
from .loop_tracker import (
    action_fingerprint as action_fingerprint,
)
from .loop_tracker import (
    after_signature as after_signature,
)


@dataclass(frozen=True, slots=True)
class DeadPoint:
    signature: bytes
    nx: float
    ny: float
    target: str
    failures: int = 1
    reason: str = ""
    created_at: float = field(default_factory=lambda: monotonic())
    local_before_sig: bytes = b""
    local_after_sig: bytes = b""

    def to_marker(self) -> FrameMarker:
        return FrameMarker(self.nx, self.ny, "dead_point", self.target)

    def to_prompt_dict(self) -> dict[str, object]:
        return {
            "x": round(self.nx * 1000),
            "y": round(self.ny * 1000),
            "target": self.target[:160],
            "failures": self.failures,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class DeadDrag:
    signature: bytes
    from_nx: float
    from_ny: float
    to_nx: float
    to_ny: float
    target: str
    failures: int = 1
    reason: str = ""
    created_at: float = field(default_factory=lambda: monotonic())

    def to_marker(self) -> FrameMarker:
        return FrameMarker(
            self.from_nx, self.from_ny, "dead_drag", self.target, to_nx=self.to_nx, to_ny=self.to_ny
        )

    def to_prompt_dict(self) -> dict[str, object]:
        return {
            "kind": "drag",
            "from_x": round(self.from_nx * 1000),
            "from_y": round(self.from_ny * 1000),
            "to_x": round(self.to_nx * 1000),
            "to_y": round(self.to_ny * 1000),
            "target": self.target[:160],
            "failures": self.failures,
            "reason": self.reason,
        }


@dataclass(frozen=True, slots=True)
class PendingClick:
    signature: bytes
    nx: float
    ny: float
    target: str
    expected_effect: str
    change_level: str
    local_progressed: bool = False

    def to_marker(self) -> FrameMarker:
        return FrameMarker(self.nx, self.ny, "last_click", self.target)

    def to_prompt_dict(self) -> dict[str, object]:
        return {
            "x": round(self.nx * 1000),
            "y": round(self.ny * 1000),
            "target": self.target[:160],
            "expected_effect": self.expected_effect[:160],
            "change_level": self.change_level,
        }


@dataclass(frozen=True, slots=True)
class PendingDrag:
    signature: bytes
    from_nx: float
    from_ny: float
    to_nx: float
    to_ny: float
    target: str
    expected_effect: str
    change_level: str

    def to_marker(self) -> FrameMarker:
        return FrameMarker(
            self.from_nx, self.from_ny, "last_drag", self.target, to_nx=self.to_nx, to_ny=self.to_ny
        )

    def to_prompt_dict(self) -> dict[str, object]:
        return {
            "from_x": round(self.from_nx * 1000),
            "from_y": round(self.from_ny * 1000),
            "to_x": round(self.to_nx * 1000),
            "to_y": round(self.to_ny * 1000),
            "target": self.target[:160],
            "expected_effect": self.expected_effect[:160],
            "change_level": self.change_level,
        }


type PendingInput = PendingClick | PendingDrag
type DeadEntry = DeadPoint | DeadDrag


def _local_patch_advanced(prev: DeadPoint, local_after: bytes) -> bool:
    """Return True when local ROI moved to a novel 3rd state (L0 -> L1 -> L2), not hover bounce."""
    if not (prev.local_before_sig and prev.local_after_sig and local_after):
        return False
    if len(local_after) != len(prev.local_after_sig):
        return False
    return (
        signature_distance(prev.local_before_sig, local_after) > 0.004
        and signature_distance(prev.local_after_sig, local_after) > 0.004
    )


class SessionGuards:
    def __init__(
        self,
        *,
        same_screen_threshold: float = 0.035,
        dead_radius: float = 0.015,
        max_dead_points: int = 32,
        dead_ttl_s: float = 180.0,
    ) -> None:
        if not (0 <= same_screen_threshold <= 1 and isfinite(dead_radius) and dead_radius >= 0):
            raise ValueError("invalid screen threshold or dead radius")
        if type(max_dead_points) is not int or max_dead_points <= 0:
            raise ValueError("max_dead_points must be a positive integer")
        self.same_screen_threshold = same_screen_threshold
        self.dead_radius = dead_radius
        self.dead_ttl_s = dead_ttl_s
        self._dead: deque[DeadPoint] = deque(maxlen=max_dead_points)
        self._minor: deque[DeadPoint] = deque(maxlen=max_dead_points)
        self._dead_drags: deque[DeadDrag] = deque(maxlen=max_dead_points)
        self._minor_drags: deque[DeadDrag] = deque(maxlen=max_dead_points)

    def _prune(self) -> None:
        if self.dead_ttl_s <= 0:
            return
        cutoff = monotonic() - self.dead_ttl_s
        for bucket in (self._dead, self._minor, self._dead_drags, self._minor_drags):
            while bucket and bucket[0].created_at < cutoff:
                bucket.popleft()

    def _same_screen(self, a: bytes, b: bytes) -> bool:
        return signature_distance(a, b) <= self.same_screen_threshold

    def _find[T: DeadEntry](
        self, bucket: deque[T], sig: bytes, match: Callable[[T], bool]
    ) -> T | None:
        self._prune()
        return next(
            (e for e in reversed(bucket) if self._same_screen(e.signature, sig) and match(e)), None
        )

    def _mark[T: DeadEntry](
        self, dead: deque[T], minor: deque[T], sig: bytes, fresh: T, match: Callable[[T], bool]
    ) -> T:
        if prev_minor := self._find(minor, sig, match):
            minor.remove(prev_minor)
        if prev := self._find(dead, sig, match):
            dead.remove(prev)
            entry = replace(
                prev, failures=prev.failures + 1, reason=fresh.reason, created_at=monotonic()
            )
        else:
            entry = fresh
        dead.append(entry)
        return entry

    def _match_click(self, nx: float, ny: float) -> Callable[[DeadPoint], bool]:
        return lambda dp: hypot(nx - dp.nx, ny - dp.ny) <= self.dead_radius

    def _match_drag(self, fx: float, fy: float, tx: float, ty: float) -> Callable[[DeadDrag], bool]:
        rad = max(self.dead_radius, 0.022)
        return lambda dd: (
            hypot(fx - dd.from_nx, fy - dd.from_ny) <= rad
            and hypot(tx - dd.to_nx, ty - dd.to_ny) <= rad
        )

    def dead_points_for(self, sig: bytes) -> tuple[DeadPoint, ...]:
        self._prune()
        return tuple(p for p in self._dead if self._same_screen(p.signature, sig))

    def dead_drags_for(self, sig: bytes) -> tuple[DeadDrag, ...]:
        self._prune()
        return tuple(d for d in self._dead_drags if self._same_screen(d.signature, sig))

    def find_dead_click(self, sig: bytes, nx: float, ny: float) -> DeadPoint | None:
        return self._find(self._dead, sig, self._match_click(nx, ny))

    def find_dead_drag(
        self, sig: bytes, fx: float, fy: float, tx: float, ty: float
    ) -> DeadDrag | None:
        return self._find(self._dead_drags, sig, self._match_drag(fx, fy, tx, ty))

    def find_dead_proposal(self, sig: bytes, proposal: object) -> DeadEntry | None:
        if isinstance(proposal, ClickProposal):
            return self.find_dead_click(sig, proposal.nx, proposal.ny)
        if isinstance(proposal, DragProposal):
            return self.find_dead_drag(
                sig, proposal.from_nx, proposal.from_ny, proposal.to_nx, proposal.to_ny
            )
        return None

    def mark_dead(self, sig: bytes, nx: float, ny: float, target: str, *, reason: str) -> DeadPoint:
        return self._mark(
            self._dead,
            self._minor,
            sig,
            DeadPoint(sig, nx, ny, target, reason=reason),
            self._match_click(nx, ny),
        )

    def mark_dead_drag(
        self, sig: bytes, fx: float, fy: float, tx: float, ty: float, target: str, *, reason: str
    ) -> DeadDrag:
        return self._mark(
            self._dead_drags,
            self._minor_drags,
            sig,
            DeadDrag(sig, fx, fy, tx, ty, target, reason=reason),
            self._match_drag(fx, fy, tx, ty),
        )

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
        local_changed: bool = False,
        local_before_sig: bytes = b"",
        local_after_sig: bytes = b"",
        repeatable: bool = False,
    ) -> PendingClick | None:
        match = self._match_click(nx, ny)
        fresh = DeadPoint(
            before_sig,
            nx,
            ny,
            target,
            local_before_sig=local_before_sig,
            local_after_sig=local_after_sig,
        )
        progressed = False
        if status == ExecutionStatus.NO_VISUAL_CHANGE:
            self._mark(
                self._dead,
                self._minor,
                before_sig,
                replace(fresh, reason="no_visual_change"),
                match,
            )
        elif (
            status == ExecutionStatus.VERIFIED_CHANGED
            and change_level == "minor"
            and self._same_screen(before_sig, after_sig)
        ):
            prev_minor = self._find(self._minor, before_sig, match)
            if repeatable and local_changed:
                progressed = True
                if prev_minor is not None:
                    self._minor.remove(prev_minor)
                self._minor.append(fresh)
            elif prev_minor is not None:
                if local_changed and _local_patch_advanced(prev_minor, local_after_sig):
                    progressed = True
                    self._minor.remove(prev_minor)
                    self._minor.append(replace(fresh, local_before_sig=prev_minor.local_before_sig))
                else:
                    self._mark(
                        self._dead,
                        self._minor,
                        before_sig,
                        replace(fresh, reason="minor_no_transition"),
                        match,
                    )
            else:
                self._minor.append(fresh)
        if change_level != "major":
            return PendingClick(
                before_sig, nx, ny, target, expected_effect, change_level, progressed
            )
        return None

    def record_drag_attempt(
        self,
        before_sig: bytes,
        after_sig: bytes,
        fx: float,
        fy: float,
        tx: float,
        ty: float,
        target: str,
        *,
        status: str,
        change_level: str,
        expected_effect: str = "",
    ) -> PendingDrag | None:
        match = self._match_drag(fx, fy, tx, ty)
        fresh = DeadDrag(before_sig, fx, fy, tx, ty, target)
        if status == ExecutionStatus.NO_VISUAL_CHANGE:
            self._mark(
                self._dead_drags,
                self._minor_drags,
                before_sig,
                replace(fresh, reason="no_visual_change"),
                match,
            )
        elif (
            status == ExecutionStatus.VERIFIED_CHANGED
            and change_level == "minor"
            and self._same_screen(before_sig, after_sig)
        ):
            if self._find(self._minor_drags, before_sig, match):
                self._mark(
                    self._dead_drags,
                    self._minor_drags,
                    before_sig,
                    replace(fresh, reason="minor_no_transition"),
                    match,
                )
            else:
                self._minor_drags.append(fresh)
        if change_level != "major":
            return PendingDrag(before_sig, fx, fy, tx, ty, target, expected_effect, change_level)
        return None

    def review_click(self, pending: PendingInput | None, succeeded: bool | None) -> None:
        if pending is None or succeeded is not False:
            return
        if isinstance(pending, PendingDrag):
            self.mark_dead_drag(
                pending.signature,
                pending.from_nx,
                pending.from_ny,
                pending.to_nx,
                pending.to_ny,
                pending.target,
                reason="vlm_prev_failed",
            )
        else:
            self.mark_dead(
                pending.signature, pending.nx, pending.ny, pending.target, reason="vlm_prev_failed"
            )

    def markers_for(self, sig: bytes, last_input: PendingInput | None) -> list[FrameMarker]:
        markers = [last_input.to_marker()] if last_input is not None else []
        markers.extend(p.to_marker() for p in self.dead_points_for(sig))
        markers.extend(d.to_marker() for d in self.dead_drags_for(sig))
        return markers

    def prompt_dead_points(self, sig: bytes) -> list[dict[str, object]]:
        return [
            *(p.to_prompt_dict() for p in self.dead_points_for(sig)),
            *(d.to_prompt_dict() for d in self.dead_drags_for(sig)),
        ]

    def clear(self) -> None:
        for bucket in (self._dead, self._minor, self._dead_drags, self._minor_drags):
            bucket.clear()
