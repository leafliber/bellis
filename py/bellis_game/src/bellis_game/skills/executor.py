"""Submit one authorized input and verify its effect on independently captured pixels."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace
from typing import Protocol

import bellis_game.perception as perception
from bellis_game.io import FrameRingTornError, RingFrame
from bellis_game.io import protocol as rpc

from . import actions
from .verify import (
    ExecutionConfig as ExecutionConfig,
)
from .verify import (
    ExecutionOutcome as ExecutionOutcome,
)
from .verify import (
    ExecutionStatus as ExecutionStatus,
)
from .verify import (
    click_roi,
    drag_rois,
    evaluate_post_frame,
)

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
        self._core = core
        self._frames = frames
        self._profile = profile
        self._producer = producer
        self._cfg = config or ExecutionConfig()
        self._paused_through = 0
        self._paused_active = False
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
        target_click_roi: rpc.NormRect | None = None,
        target_drag_rois: tuple[rpc.NormRect, rpc.NormRect] | None = None,
        signal: asyncio.Future[rpc.InputReleasedParams],
        baseline_ratio: float = 0.0,
        baseline_mean: float = 0.0,
        local_baseline_ratio: float = 0.0,
        local_baseline_mean: float = 0.0,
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
                return evaluate_post_frame(
                    outcome,
                    cfg,
                    compare=compare,
                    after=frame,
                    rebased=rebased,
                    verify_roi=verify_roi,
                    target_click_roi=target_click_roi,
                    target_drag_rois=target_drag_rois,
                    baseline_ratio=baseline_ratio,
                    baseline_mean=baseline_mean,
                    local_baseline_ratio=local_baseline_ratio,
                    local_baseline_mean=local_baseline_mean,
                )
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
        target_click_roi = click_roi(proposal) if verify_roi is None else None
        latest = self._read_frame()
        baseline_ratio = baseline_mean = 0.0
        local_baseline_ratio = local_baseline_mean = 0.0
        if latest is not None and latest.frame_number > base:
            baseline_diff = perception.frame_diff(before_frame, latest, roi=verify_roi)
            baseline_ratio = baseline_diff.changed_ratio
            baseline_mean = baseline_diff.mean_abs_diff
            if target_click_roi is not None:
                loc_base = perception.frame_diff(before_frame, latest, roi=target_click_roi)
                local_baseline_ratio = loc_base.changed_ratio
                local_baseline_mean = loc_base.mean_abs_diff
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
            else (
                0.6
                if isinstance(proposal, actions.CameraTurnProposal | actions.AltClickProposal)
                else 0.0
            )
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
        target_drag_rois = drag_rois(proposal) if verify_roi is None else None
        await asyncio.wait((signal,), timeout=cfg.post_action_delay_s)
        return await self._verify_after_frame(
            outcome,
            before_frame=before_frame,
            ref_frame=ref_frame,
            min_capture_ns=event.at_ns,
            verify_roi=verify_roi,
            target_click_roi=target_click_roi,
            target_drag_rois=target_drag_rois,
            signal=signal,
            baseline_ratio=baseline_ratio,
            baseline_mean=baseline_mean,
            local_baseline_ratio=local_baseline_ratio,
            local_baseline_mean=local_baseline_mean,
        )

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
