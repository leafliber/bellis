"""Submit one authorized input and verify its effect on independently captured pixels."""

import asyncio
from contextlib import suppress
from dataclasses import astuple, dataclass, replace
from enum import StrEnum, auto
from math import isfinite
from typing import Literal, Protocol, Self

import bellis_game.perception as perception
from bellis_game.io import FrameRingTornError, RingFrame
from bellis_game.io import protocol as rpc

from . import actions

_FATAL_VERIFICATIONS = frozenset(
    (
        rpc.ReleaseVerification.UP_FAILED,
        rpc.ReleaseVerification.RESIDUAL,
        rpc.ReleaseVerification.UNAVAILABLE,
    )
)


class FrameReader(Protocol):
    def read_latest(self) -> RingFrame | None: ...


class ActionCore(Protocol):
    async def submit_action_block(self, block: rpc.ActionBlock) -> rpc.ActionSubmitResult: ...


class ExecutionStatus(StrEnum):
    VERIFIED_CHANGED = auto()
    NO_VISUAL_CHANGE = auto()
    WAITED = auto()
    POLICY_BLOCKED = auto()
    REJECTED = auto()
    DROPPED = auto()
    UNCERTAIN = auto()
    RECEIPT_TIMEOUT = auto()
    NO_NEW_FRAME = auto()
    CONTROL_RELEASED = auto()


@dataclass(frozen=True, slots=True)
class ExecutionConfig:
    action_deadline_s: float = 1.4
    receipt_timeout_s: float = 1.5
    post_action_delay_s: float = 0.6
    verify_timeout_s: float = 1.5
    poll_interval_s: float = 0.02
    min_changed_ratio: float = 0.005
    min_mean_abs_diff: float = 1.5
    settle_window_s: float = 0.25
    settle_max_changed_ratio: float = 0.03
    settle_timeout_s: float = 1.6
    minor_change_max_ratio: float = 0.025
    major_signature_diff: float = 0.035
    baseline_noise_factor: float = 2.0
    max_effective_changed_ratio: float = 0.04
    max_effective_mean_diff: float = 12.0

    def __post_init__(self) -> None:
        if not all(type(v) in (int, float) and isfinite(v) and v > 0 for v in astuple(self)):
            raise ValueError("execution thresholds and timeouts must be finite and positive")


@dataclass(frozen=True, slots=True)
class ExecutionOutcome:
    status: ExecutionStatus
    detail: str
    base_frame: int
    block_seq: int | None = None
    action_id: int | None = None
    after_frame: RingFrame | None = None
    diff: perception.FrameDiff | None = None
    release: rpc.InputReleasedParams | None = None
    receipt: rpc.ActionReceiptParams | None = None
    change_level: Literal["none", "minor", "major"] = "none"
    baseline_ratio: float = 0.0
    signature_diff: float = 0.0

    def with_release(self, rel: rpc.InputReleasedParams) -> Self:
        return replace(
            self, status=ExecutionStatus.CONTROL_RELEASED, detail=rel.reason, release=rel
        )


def _drag_rois(proposal: actions.InputProposal) -> tuple[rpc.NormRect, rpc.NormRect] | None:
    if not isinstance(proposal, actions.DragProposal):
        return None
    pad = 0.06

    def box(x: float, y: float) -> rpc.NormRect:
        return rpc.NormRect(
            max(0.0, x - pad), max(0.0, y - pad), min(1.0, x + pad), min(1.0, y + pad)
        )

    return box(proposal.from_nx, proposal.from_ny), box(proposal.to_nx, proposal.to_ny)


class ActionExecutor:
    def __init__(
        self,
        core: ActionCore,
        frames: FrameReader,
        profile: perception.GameProfile,
        producer: rpc.Producer,
        *,
        config: ExecutionConfig | None = None,
    ) -> None:
        self._core, self._frames, self._profile, self._producer = core, frames, profile, producer
        self._cfg = config or ExecutionConfig()
        self._paused_through: int = 0
        self._paused_active: bool = False
        self._seq = 0
        self._receipts: dict[int, asyncio.Future[rpc.ActionReceiptParams]] = {}
        self._last_release: rpc.InputReleasedParams | None = None
        self._signal: asyncio.Future[rpc.InputReleasedParams] | None = None
        self._final_releases: dict[int, rpc.InputReleasedParams] = {}
        self._release_updated = asyncio.Event()
        self._pending_deadline_id: int | None = None
        self._deadline_clear = asyncio.Event()
        self._deadline_clear.set()

    def on_receipt(self, rec: rpc.ActionReceiptParams) -> None:
        if rec.producer != self._producer or len(rec.outcomes) != 1:
            return
        waiter = self._receipts.get(rec.block_seq)
        if waiter is not None and not waiter.done() and rec.outcomes[0].id == rec.block_seq:
            waiter.set_result(rec)

    def begin_pause(self) -> None:
        self._paused_through = max(self._paused_through, self._producer.generation)
        self._paused_active = True

    def switch_producer(self, producer: rpc.Producer) -> None:
        if producer.generation <= self._producer.generation:
            raise ValueError("producer generation must advance")
        self._producer = producer
        self._seq = 0
        self._paused_active = False

    def on_released(self, rel: rpc.InputReleasedParams) -> None:
        if rel.verification not in _FATAL_VERIFICATIONS:
            if rel.reason == rpc.ReleaseReason.CORE_START:
                return
            if rel.reason in (
                rpc.ReleaseReason.GENERATION_REVOKED,
                rpc.ReleaseReason.PRODUCER_CHANGED,
            ):
                # Delayed releases from superseded or paused generations must not kill this one.
                if rel.producer is None:
                    expected = (
                        self._paused_active
                        if rel.reason == rpc.ReleaseReason.GENERATION_REVOKED
                        else False
                    )
                else:
                    older_same_producer = (
                        rel.producer.id == self._producer.id
                        and rel.producer.generation < self._producer.generation
                    )
                    expected = (
                        older_same_producer or rel.producer.generation <= self._paused_through
                    )
                if expected:
                    return
            if rel.reason == rpc.ReleaseReason.DEADLINE_EXPIRED:
                pending = self._pending_deadline_id
                if rel.verification == rpc.ReleaseVerification.UNVERIFIED:
                    self._pending_deadline_id = rel.release_id
                    self._deadline_clear.clear()
                elif pending is not None and rel.release_id >= pending:
                    self._pending_deadline_id = None
                    self._deadline_clear.set()
                return
        if rel.verification != rpc.ReleaseVerification.UNVERIFIED:
            self._final_releases[rel.release_id] = rel
            if len(self._final_releases) > 32:
                del self._final_releases[next(iter(self._final_releases))]
        preserve_primary = (
            self._last_release is not None
            and self._last_release.reason
            in (rpc.ReleaseReason.FOCUS_LOST, rpc.ReleaseReason.TAKEOVER)
            and self._last_release.verification not in _FATAL_VERIFICATIONS
            and rel.reason == rpc.ReleaseReason.LEASE_REVOKED
            and rel.verification not in _FATAL_VERIFICATIONS
        )
        if not preserve_primary and (
            self._last_release is None or rel.release_id >= self._last_release.release_id
        ):
            self._last_release = rel
        if self._signal is not None and not self._signal.done():
            self._signal.set_result(rel)
        self._signal = None
        self._deadline_clear.set()
        self._release_updated.set()
        self._release_updated.clear()

    async def wait_release_final(
        self,
        rel: rpc.InputReleasedParams,
        *,
        timeout_s: float = 0.3,
    ) -> rpc.InputReleasedParams:
        """Wait briefly for an unverified release to receive its physical verification."""
        with suppress(TimeoutError):
            async with asyncio.timeout(timeout_s):
                while True:
                    current = self._last_release or rel
                    if current.verification != rpc.ReleaseVerification.UNVERIFIED:
                        return current
                    if (final := self._final_releases.get(current.release_id)) is not None:
                        return final
                    await self._release_updated.wait()
        return self._last_release or rel

    @property
    def control_released(self) -> bool:
        return self._last_release is not None

    @property
    def last_release(self) -> rpc.InputReleasedParams | None:
        return self._last_release

    def release_signal(self) -> asyncio.Future[rpc.InputReleasedParams]:
        if self._signal is None:
            self._signal = asyncio.get_running_loop().create_future()
            if self._last_release is not None:
                self._signal.set_result(self._last_release)
        return self._signal

    def _read_frame(self) -> RingFrame | None:
        try:
            return self._frames.read_latest()
        except FrameRingTornError:
            return None

    async def _verify_after_frame(
        self,
        outcome: ExecutionOutcome,
        *,
        before_frame: RingFrame,
        ref_frame: RingFrame | None = None,
        min_capture_ns: int,
        verify_roi: rpc.NormRect | None,
        drag_rois: tuple[rpc.NormRect, rpc.NormRect] | None = None,
        signal: asyncio.Future[rpc.InputReleasedParams],
        baseline_ratio: float = 0.0,
        baseline_mean: float = 0.0,
    ) -> ExecutionOutcome:
        cfg = self._cfg
        loop = asyncio.get_running_loop()
        base = before_frame.frame_number
        compare = ref_frame if ref_frame is not None else before_frame
        rebased = ref_frame is not None and ref_frame is not before_frame
        deadline = loop.time() + cfg.verify_timeout_s
        while not signal.done():
            remaining = deadline - loop.time()
            if remaining <= 0:
                return replace(outcome, status=ExecutionStatus.NO_NEW_FRAME, detail="no new frame")
            frame = self._read_frame()
            if frame and frame.frame_number > base and frame.capture_ns >= min_capture_ns:
                diff = perception.frame_diff(compare, frame, roi=verify_roi)
                sig_diff = perception.signature_distance(
                    perception.frame_signature(compare), perception.frame_signature(frame)
                )
                scale = 1.1 if rebased else cfg.baseline_noise_factor
                ratio_cap = 0.35 if rebased else cfg.max_effective_changed_ratio
                eff_ratio = min(max(cfg.min_changed_ratio, baseline_ratio * scale), ratio_cap)
                eff_mean = min(
                    max(cfg.min_mean_abs_diff, baseline_mean * scale), cfg.max_effective_mean_diff
                )
                changed = diff.changed_ratio >= eff_ratio or diff.mean_abs_diff >= eff_mean
                drag_local_major = False
                if drag_rois is not None and not rebased:
                    src_diff = perception.frame_diff(compare, frame, roi=drag_rois[0])
                    dst_diff = perception.frame_diff(compare, frame, roi=drag_rois[1])
                    if dst_diff.changed_ratio >= 0.08 and (
                        src_diff.changed_ratio >= 0.05 or changed
                    ):
                        changed = drag_local_major = True
                level: Literal["none", "minor", "major"] = "none"
                status = ExecutionStatus.NO_VISUAL_CHANGE
                if changed:
                    status = ExecutionStatus.VERIFIED_CHANGED
                    major_ratio = (
                        max(cfg.minor_change_max_ratio, baseline_ratio * 1.35)
                        if rebased
                        else cfg.minor_change_max_ratio
                    )
                    major = drag_local_major or diff.changed_ratio >= major_ratio
                    level = "major" if major or sig_diff >= cfg.major_signature_diff else "minor"
                return replace(
                    outcome, status=status, detail=status.value, after_frame=frame, diff=diff,
                    change_level=level, signature_diff=sig_diff, baseline_ratio=baseline_ratio,
                )  # fmt: skip
            await asyncio.wait((signal,), timeout=min(cfg.poll_interval_s, remaining))
        return outcome.with_release(signal.result())

    async def execute_input(
        self,
        proposal: actions.InputProposal,
        *,
        before_frame: RingFrame,
        transform: perception.FrameTransform,
        verify_roi: rpc.NormRect | None = None,
    ) -> ExecutionOutcome:
        cfg = self._cfg
        signal = self.release_signal()
        base = before_frame.frame_number
        if self._pending_deadline_id is not None and not signal.done():
            cleared = asyncio.create_task(self._deadline_clear.wait())
            try:
                await asyncio.wait(
                    (cleared, signal),
                    timeout=min(cfg.receipt_timeout_s, 0.5),
                    return_when=asyncio.FIRST_COMPLETED,
                )
            finally:
                cleared.cancel()
                await asyncio.gather(cleared, return_exceptions=True)
        if signal.done():
            rel = signal.result()
            return ExecutionOutcome(ExecutionStatus.CONTROL_RELEASED, rel.reason, base, release=rel)
        seq = self._seq + 1
        try:
            block = actions.build_action_block(
                proposal,
                self._profile,
                self._producer,
                seq,
                before_frame,
                transform,
                cfg.action_deadline_s,
            )
        except actions.ActionPolicyError as exc:
            return ExecutionOutcome(ExecutionStatus.POLICY_BLOCKED, exc.reason, base)
        self._seq = seq
        latest = self._read_frame()
        baseline_ratio = baseline_mean = 0.0
        if latest is not None and latest.frame_number > base:
            baseline_diff = perception.frame_diff(before_frame, latest, roi=verify_roi)
            baseline_ratio = baseline_diff.changed_ratio
            baseline_mean = baseline_diff.mean_abs_diff
        # Rebase onto the pre-injection frame when heavy 3D background motion (>8%) already
        # drifted from before_frame during VLM inference, so dead clicks don't look "major".
        ref_frame = latest if (latest is not None and baseline_ratio > 0.08) else None
        if isinstance(proposal, actions.HoldKeyProposal):
            outcome = ExecutionOutcome(
                ExecutionStatus.NO_NEW_FRAME,
                "no new frame",
                base,
                seq,
                baseline_ratio=baseline_ratio,
            )
            submission = asyncio.create_task(self._core.submit_action_block(block))
            try:
                await asyncio.wait((submission, signal), return_when=asyncio.FIRST_COMPLETED)
            finally:
                submission.cancel()
                await asyncio.gather(submission, return_exceptions=True)
            if signal.done():
                return outcome.with_release(signal.result())
            result = submission.result()
            if isinstance(result, rpc.Rejected):
                return replace(outcome, status=ExecutionStatus.REJECTED, detail=result.reason)
            wait_s = proposal.duration_ms / 1000 + cfg.post_action_delay_s
            await asyncio.wait((signal,), timeout=wait_s)
            if signal.done():
                return outcome.with_release(signal.result())
            return await self._verify_after_frame(
                outcome,
                before_frame=before_frame,
                ref_frame=ref_frame,
                min_capture_ns=before_frame.capture_ns + 1,
                verify_roi=verify_roi,
                signal=signal,
                baseline_ratio=baseline_ratio,
                baseline_mean=baseline_mean,
            )
        loop = asyncio.get_running_loop()
        receipt: asyncio.Future[rpc.ActionReceiptParams] = loop.create_future()
        self._receipts[seq] = receipt
        outcome = ExecutionOutcome(
            ExecutionStatus.RECEIPT_TIMEOUT,
            "receipt timeout",
            base,
            seq,
            seq,
            baseline_ratio=baseline_ratio,
        )

        receipt_timeout = cfg.receipt_timeout_s + (
            proposal.duration_ms / 1000.0 + 0.5
            if isinstance(proposal, actions.DragProposal)
            else 0.0
        )

        async def submit_and_wait() -> rpc.Rejected | rpc.ActionReceiptParams | None:
            if signal.done():
                return None
            result = await self._core.submit_action_block(block)
            if isinstance(result, rpc.Rejected):
                return result
            try:
                return await asyncio.wait_for(receipt, receipt_timeout)
            except TimeoutError:
                return None

        submission = asyncio.create_task(submit_and_wait())
        try:
            await asyncio.wait((submission, signal), return_when=asyncio.FIRST_COMPLETED)
        finally:
            del self._receipts[seq]
            submission.cancel()
            await asyncio.gather(submission, return_exceptions=True)
        if signal.done():
            return outcome.with_release(signal.result())
        rec = submission.result()
        if isinstance(rec, rpc.Rejected):
            return replace(outcome, status=ExecutionStatus.REJECTED, detail=rec.reason)
        if rec is None:
            return outcome
        outcome = replace(outcome, receipt=rec)
        event = rec.outcomes[0]
        if isinstance(event, rpc.Dropped):
            return replace(outcome, status=ExecutionStatus.DROPPED, detail=event.reason)
        if isinstance(event, rpc.Uncertain):
            return replace(outcome, status=ExecutionStatus.UNCERTAIN, detail="execution uncertain")
        drag_rois = _drag_rois(proposal) if verify_roi is None else None
        await asyncio.wait((signal,), timeout=cfg.post_action_delay_s)
        return await self._verify_after_frame(
            outcome, before_frame=before_frame, ref_frame=ref_frame, min_capture_ns=event.at_ns,
            verify_roi=verify_roi, drag_rois=drag_rois, signal=signal,
            baseline_ratio=baseline_ratio, baseline_mean=baseline_mean,
        )  # fmt: skip

    async def execute_wait(
        self, proposal: actions.WaitProposal, *, before_frame: RingFrame
    ) -> ExecutionOutcome:
        signal = self.release_signal()
        outcome = ExecutionOutcome(
            ExecutionStatus.WAITED, proposal.reason, before_frame.frame_number
        )
        if not signal.done():
            await asyncio.wait((signal,), timeout=proposal.duration_ms / 1000)
        if signal.done():
            return outcome.with_release(signal.result())
        after = self._read_frame()
        diff = perception.frame_diff(before_frame, after) if after is not None else None
        return replace(outcome, after_frame=after, diff=diff)

    async def wait_for_settle(self, *, roi: rpc.NormRect | None = None) -> RingFrame | None:
        signal = self.release_signal()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._cfg.settle_timeout_s
        anchor = latest = None
        while not signal.done():
            frame = self._read_frame()
            if frame is not None:
                latest = frame
                if anchor is None:
                    anchor = frame
                elif (
                    frame.frame_number > anchor.frame_number
                    and frame.capture_ns - anchor.capture_ns >= self._cfg.settle_window_s * 1e9
                ):
                    if (
                        perception.frame_diff(anchor, frame, roi=roi).changed_ratio
                        <= self._cfg.settle_max_changed_ratio
                    ):
                        return frame
                    anchor = frame
            remaining = deadline - loop.time()
            if remaining <= 0:
                return latest
            await asyncio.wait((signal,), timeout=min(remaining, self._cfg.poll_interval_s))
        return None
