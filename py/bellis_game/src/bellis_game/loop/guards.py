"""Screen-local click evidence for a session and transition tracking for a single goal."""

from collections import deque
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, field, replace
from math import hypot, isfinite
from time import monotonic

from bellis_game.io import FrameRingTornError
from bellis_game.perception import FrameMarker, frame_signature, signature_distance
from bellis_game.skills import (
    ClickProposal,
    DragProposal,
    ExecutionOutcome,
    ExecutionStatus,
    FrameReader,
    HoldKeyProposal,
    KeyProposal,
    ScrollProposal,
)

_MENU_TOGGLE_KEYS = frozenset({"key:f4", "key:esc", "key:m", "key:j", "key:v"})
type ActionKey = str | tuple[str, float, float] | tuple[str, float, float, float, float]


def action_fingerprint(proposal: object) -> ActionKey:
    """Action key for sequence-loop detection independent of 3D background motion."""
    if isinstance(proposal, ClickProposal):
        return ("click", proposal.nx, proposal.ny)
    if isinstance(proposal, DragProposal):
        return ("drag", proposal.from_nx, proposal.from_ny, proposal.to_nx, proposal.to_ny)
    if isinstance(proposal, KeyProposal):
        return f"key:{proposal.key}"
    if isinstance(proposal, ScrollProposal):
        return f"scroll:{'up' if proposal.notches > 0 else 'down'}"
    if isinstance(proposal, HoldKeyProposal):
        return f"hold:{proposal.key}"
    return ""


def _same_action(a: ActionKey, b: ActionKey) -> bool:
    if isinstance(a, tuple) and isinstance(b, tuple) and a[0] == b[0] and len(a) == len(b):
        if len(a) == 3 and len(b) == 3:
            return hypot(a[1] - b[1], a[2] - b[2]) <= 0.04
        if len(a) == 5 and len(b) == 5:
            return (
                hypot(a[1] - b[1], a[2] - b[2]) <= 0.04 and hypot(a[3] - b[3], a[4] - b[4]) <= 0.04
            )
    return a == b


def _format_action(key: ActionKey) -> str:
    if not isinstance(key, tuple):
        return key
    if len(key) == 5:
        return f"{key[0]}({key[1]:.2f},{key[2]:.2f}->{key[3]:.2f},{key[4]:.2f})"
    return f"{key[0]}({key[1]:.2f},{key[2]:.2f})"


def after_signature(outcome: ExecutionOutcome, frames: FrameReader, before_sig: bytes) -> bytes:
    frame = outcome.after_frame
    if frame is None:
        with suppress(FrameRingTornError):
            frame = frames.read_latest()
    return frame_signature(frame) if frame else before_sig


def _has_cycle[T](items: Sequence[T], same: Callable[[T, T], bool]) -> list[T] | None:
    for period in (2, 3, 4):
        if len(items) < period * 2:
            continue
        first, second = items[-period * 2 : -period], items[-period:]
        if all(same(a, b) for a, b in zip(first, second, strict=True)) and any(
            not same(first[0], x) for x in first[1:]
        ):
            return list(second)
    return None


@dataclass(frozen=True, slots=True)
class DeadPoint:
    signature: bytes
    nx: float
    ny: float
    target: str
    failures: int = 1
    reason: str = ""
    created_at: float = field(default_factory=lambda: monotonic())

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


class SessionGuards:
    def __init__(
        self,
        *,
        same_screen_threshold: float = 0.035,
        dead_radius: float = 0.035,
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

    def _record[T: DeadEntry](
        self, dead: deque[T], minor: deque[T], before_sig: bytes, after_sig: bytes,
        fresh: T, match: Callable[[T], bool], *, status: str, change_level: str,
    ) -> None:  # fmt: skip
        if status == ExecutionStatus.NO_VISUAL_CHANGE:
            self._mark(dead, minor, before_sig, replace(fresh, reason="no_visual_change"), match)
        elif (
            status == ExecutionStatus.VERIFIED_CHANGED
            and change_level == "minor"
            and self._same_screen(before_sig, after_sig)
        ):
            if self._find(minor, before_sig, match):
                self._mark(
                    dead, minor, before_sig, replace(fresh, reason="minor_no_transition"), match
                )
            else:
                minor.append(fresh)

    def _match_click(self, nx: float, ny: float) -> Callable[[DeadPoint], bool]:
        return lambda dp: hypot(nx - dp.nx, ny - dp.ny) <= self.dead_radius

    def _match_drag(self, fx: float, fy: float, tx: float, ty: float) -> Callable[[DeadDrag], bool]:
        rad = max(self.dead_radius, 0.045)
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
            self._dead, self._minor, sig, DeadPoint(sig, nx, ny, target, reason=reason),
            self._match_click(nx, ny),
        )  # fmt: skip

    def mark_dead_drag(
        self, sig: bytes, fx: float, fy: float, tx: float, ty: float, target: str, *, reason: str
    ) -> DeadDrag:
        return self._mark(
            self._dead_drags, self._minor_drags, sig,
            DeadDrag(sig, fx, fy, tx, ty, target, reason=reason),
            self._match_drag(fx, fy, tx, ty),
        )  # fmt: skip

    def record_click_attempt(
        self, before_sig: bytes, after_sig: bytes, nx: float, ny: float, target: str, *,
        status: str, change_level: str, expected_effect: str = "",
    ) -> PendingClick | None:  # fmt: skip
        self._record(
            self._dead, self._minor, before_sig, after_sig, DeadPoint(before_sig, nx, ny, target),
            self._match_click(nx, ny), status=status, change_level=change_level,
        )  # fmt: skip
        if change_level != "major":
            return PendingClick(before_sig, nx, ny, target, expected_effect, change_level)
        return None

    def record_drag_attempt(
        self, before_sig: bytes, after_sig: bytes, fx: float, fy: float, tx: float, ty: float,
        target: str, *, status: str, change_level: str, expected_effect: str = "",
    ) -> PendingDrag | None:  # fmt: skip
        self._record(
            self._dead_drags, self._minor_drags, before_sig, after_sig,
            DeadDrag(before_sig, fx, fy, tx, ty, target), self._match_drag(fx, fy, tx, ty),
            status=status, change_level=change_level,
        )  # fmt: skip
        if change_level != "major":
            return PendingDrag(before_sig, fx, fy, tx, ty, target, expected_effect, change_level)
        return None

    def review_click(self, pending: PendingInput | None, succeeded: bool | None) -> None:
        if pending is None or succeeded is not False:
            return
        if isinstance(pending, PendingDrag):
            self.mark_dead_drag(
                pending.signature, pending.from_nx, pending.from_ny,
                pending.to_nx, pending.to_ny, pending.target, reason="vlm_prev_failed",
            )  # fmt: skip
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


class StateLoopTracker:
    def __init__(self, *, same_screen_threshold: float = 0.035, max_no_progress: int = 3) -> None:
        self.same_screen_threshold = same_screen_threshold
        self.max_no_progress = max_no_progress
        self.no_progress = 0
        self._states: deque[bytes] = deque(maxlen=12)
        self._actions: deque[ActionKey] = deque(maxlen=12)
        self.last_loop = ""

    def clear(self) -> None:
        self.no_progress = 0
        self._states.clear()
        self._actions.clear()
        self.last_loop = ""

    def _detect_action_loop(self, action_key: ActionKey) -> bool:
        if not action_key:
            return False
        self._actions.append(action_key)
        actions = list(self._actions)
        if (
            len(actions) >= 4
            and isinstance(actions[-1], str)
            and actions[-1] in _MENU_TOGGLE_KEYS
            and all(item == actions[-1] for item in actions[-4:])
        ):
            self.last_loop = f"{actions[-1]} x4"
            return True
        if (
            len(actions) >= 3
            and isinstance(actions[-1], tuple)
            and all(_same_action(item, actions[-1]) for item in actions[-3:])
        ):
            self.last_loop = f"{_format_action(actions[-1])} x3"
            return True
        if cycle := _has_cycle(actions, _same_action):
            self.last_loop = " -> ".join(_format_action(item) for item in cycle)
            return True
        return False

    def observe_transition(
        self,
        before_sig: bytes,
        after_sig: bytes,
        *,
        action: str,
        status: str,
        change_level: str,
        action_key: ActionKey = "",
    ) -> str | None:
        self.last_loop = ""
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
        if _has_cycle(list(self._states), lambda a, b: signature_distance(a, b) <= threshold):
            return "state_loop"
        if self._detect_action_loop(action_key):
            return "action_loop"
        return None
