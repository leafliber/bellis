"""Screen-transition and action-sequence cycle detection independent of 3D background motion."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
from contextlib import suppress
from math import hypot

from bellis_game.io import FrameRingTornError
from bellis_game.perception import frame_signature, signature_distance
from bellis_game.skills import (
    AltClickProposal,
    CameraTurnProposal,
    ClickProposal,
    DragProposal,
    ExecutionOutcome,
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
    if isinstance(proposal, AltClickProposal):
        return ("alt_click", proposal.nx, proposal.ny)
    if isinstance(proposal, DragProposal):
        return ("drag", proposal.from_nx, proposal.from_ny, proposal.to_nx, proposal.to_ny)
    if isinstance(proposal, KeyProposal):
        return f"key:{proposal.key}"
    if isinstance(proposal, ScrollProposal):
        return f"scroll:{'up' if proposal.notches > 0 else 'down'}"
    if isinstance(proposal, HoldKeyProposal):
        return f"hold:{proposal.key}"
    if isinstance(proposal, CameraTurnProposal):
        direction = "right" if proposal.dx > 0 else ("left" if proposal.dx < 0 else "pitch")
        return f"turn:{direction}"
    return ""


def _same_action(a: ActionKey, b: ActionKey) -> bool:
    if isinstance(a, tuple) and isinstance(b, tuple) and a[0] == b[0] and len(a) == len(b):
        if len(a) == 3 and len(b) == 3:
            return hypot(a[1] - b[1], a[2] - b[2]) <= 0.025
        if len(a) == 5 and len(b) == 5:
            return (
                hypot(a[1] - b[1], a[2] - b[2]) <= 0.03 and hypot(a[3] - b[3], a[4] - b[4]) <= 0.03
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
        local_progressed: bool = False,
    ) -> str | None:
        self.last_loop = ""
        if action in ("wait", "resolved") or status == "resolved":
            return None
        threshold = self.same_screen_threshold
        if change_level != "major" and signature_distance(before_sig, after_sig) <= threshold:
            if local_progressed:
                self.no_progress = 0
                return None
            self.no_progress += 1
            if self.no_progress >= self.max_no_progress:
                return "no_visual_progress"
            return None

        self.no_progress = 0
        if not self._states or signature_distance(self._states[-1], before_sig) > threshold:
            self._states.clear()
            self._states.append(before_sig)
        self._states.append(after_sig)
        if _has_cycle(list(self._states), lambda a, b: signature_distance(a, b) <= threshold):
            return "state_loop"
        if self._detect_action_loop(action_key):
            return "action_loop"
        return None
