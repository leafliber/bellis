"""Frame timing helpers, combat/wait phase tracking, and step history coalescing."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field, replace
from typing import Any, Protocol

from bellis_game.io import FrameRingTornError, RingFrame, frame_age_ns
from bellis_game.perception import VlmError, detect_transition
from bellis_game.skills import ExecutionStatus, FrameReader, ProposalError

from . import events


class FrameTiming(Protocol):
    @property
    def max_frame_age_s(self) -> float: ...
    @property
    def frame_wait_timeout_s(self) -> float: ...
    @property
    def frame_poll_interval_s(self) -> float: ...
    @property
    def max_transition_wait_s(self) -> float: ...


async def fresh_frame(frames: FrameReader, cfg: FrameTiming) -> RingFrame | None:
    max_age = cfg.max_frame_age_s * 1e9
    with suppress(TimeoutError):
        async with asyncio.timeout(cfg.frame_wait_timeout_s):
            while True:
                with suppress(FrameRingTornError):
                    frame = frames.read_latest()
                    if frame and frame_age_ns(frame.capture_ns) <= max_age:
                        return frame
                await asyncio.sleep(cfg.frame_poll_interval_s)
    return None


async def stable_frame(frames: FrameReader, cfg: FrameTiming) -> RingFrame | None:
    frame = await fresh_frame(frames, cfg)
    if frame is None or detect_transition(frame) is None:
        return frame
    clock = asyncio.get_running_loop().time
    deadline = clock() + cfg.max_transition_wait_s
    prev = frame
    while clock() < deadline:
        await asyncio.sleep(min(0.15, max(0.0, deadline - clock())))
        nxt = await fresh_frame(frames, cfg)
        if nxt is None:
            return None
        if detect_transition(nxt, prev) is None:
            return nxt
        prev = nxt
    return prev


@dataclass
class PhaseTracker:
    """Detect major phase transitions after prolonged waits or combat (e.g. battle -> prep)."""

    waits: int = 0
    had_long_wait: bool = False
    saw_combat: bool = False

    def observe_screen(self, screen_kind: str) -> None:
        if screen_kind == "combat":
            self.saw_combat = True

    def reset_waits(self) -> None:
        self.waits = 0

    def record_wait(self, *, continuous: bool) -> tuple[str, str] | None:
        self.waits += 1
        if self.waits >= 3:
            self.had_long_wait = True
        if continuous and self.waits >= 12:
            return ("wait_limit", "extended wait without completion")
        return None

    def consume_phase_change(
        self, *, status: str, change_level: str, screen_kind: str, prior_waits: int
    ) -> bool:
        if status != ExecutionStatus.VERIFIED_CHANGED or change_level != "major":
            return False
        combat_end = (
            self.saw_combat and prior_waits >= 2 and screen_kind in ("menu", "choice", "unknown")
        )
        if not (self.had_long_wait or combat_end):
            return False
        self.had_long_wait = self.saw_combat = False
        return True


@dataclass
class LoopCounters:
    """Mutable per-goal counters grouped out of FastLoop._drive."""

    errors: int = 0
    no_change: int = 0
    dead_blocks: int = 0
    voice_waited: bool = False
    first_input: bool = True
    phase: PhaseTracker = field(default_factory=PhaseTracker)

    def reset_for_replan(self) -> None:
        self.errors = self.no_change = self.dead_blocks = 0
        self.phase.reset_waits()


def handle_step_error(
    exc: VlmError | ProposalError,
    st: LoopCounters,
    *,
    step: int,
    number: int,
    attrs: dict[str, object],
    history: Any,
    on_step: Callable[[Any], None] | None,
    progress_fn: Callable[..., None],
    prompt_goal: Any,
    prompt_step: int,
    max_vlm_errors: int,
) -> tuple[str, str, bool]:
    st.errors += 1
    status, detail, record_hist = events.format_step_error(exc)
    if status == "proposal_error":
        attrs["error_detail"] = detail
    rec = events.ActionRecord(step, number, "", "none", detail, status)
    record_step_entry(
        history, on_step, progress_fn, prompt_goal, prompt_step, rec, append=record_hist
    )
    return status, detail, st.errors >= max_vlm_errors


def _parse_wait_ms(summary: str) -> tuple[int, int]:
    head, _, rest = summary.partition(" ms")
    try:
        base_ms = int(head.strip())
    except ValueError:
        return 1, 0
    if rest.startswith(" (x") and ", total " in rest and rest.endswith(" ms)"):
        cnt_s, _, tot_s = rest[3:-4].partition(", total ")
        try:
            return int(cnt_s), int(tot_s)
        except ValueError:
            pass
    return 1, base_ms


def record_step_entry(
    history: Any,
    on_step: Callable[[Any], None] | None,
    progress_fn: Callable[..., None],
    goal: Any,
    step: int,
    rec: Any,
    *,
    append: bool = True,
) -> None:
    if append:
        if (
            rec.action == "wait"
            and rec.status == "waited"
            and history
            and history[-1].action == "wait"
            and history[-1].status == "waited"
        ):
            prev_n, prev_ms = _parse_wait_ms(history[-1].summary)
            cur_n, cur_ms = _parse_wait_ms(rec.summary)
            total_n, total_ms = prev_n + cur_n, prev_ms + cur_ms
            history[-1] = replace(rec, summary=f"{cur_ms} ms (x{total_n}, total {total_ms} ms)")
        else:
            history.append(rec)
    if on_step is not None:
        on_step(rec)
    progress_fn(
        goal,
        step,
        "step_done",
        action=rec.action,
        summary=rec.summary,
        status=str(rec.status),
        observation=rec.observation,
    )
