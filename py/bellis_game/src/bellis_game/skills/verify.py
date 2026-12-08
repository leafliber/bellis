"""Visual and local-ROI effect grading for independently captured post-action frames."""

from __future__ import annotations

from dataclasses import astuple, dataclass, replace
from enum import StrEnum, auto
from math import isfinite
from typing import Literal, Self

import bellis_game.perception as perception
from bellis_game.io import RingFrame
from bellis_game.io import protocol as rpc

from . import proposals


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
    local_changed: bool = False
    local_before_sig: bytes = b""
    local_after_sig: bytes = b""

    def with_release(self, rel: rpc.InputReleasedParams) -> Self:
        return replace(
            self, status=ExecutionStatus.CONTROL_RELEASED, detail=rel.reason, release=rel
        )


def _norm_box(nx: float, ny: float, pad: float) -> rpc.NormRect:
    left = max(0.0, min(0.96, nx - pad))
    top = max(0.0, min(0.96, ny - pad))
    right = min(1.0, max(left + 0.04, nx + pad))
    bottom = min(1.0, max(top + 0.04, ny + pad))
    return rpc.NormRect(left, top, right, bottom)


def click_roi(proposal: proposals.InputProposal, *, pad: float = 0.08) -> rpc.NormRect | None:
    if not isinstance(proposal, proposals.ClickProposal | proposals.AltClickProposal):
        return None
    if not (0.0 <= proposal.nx <= 1.0 and 0.0 <= proposal.ny <= 1.0):
        return None
    return _norm_box(proposal.nx, proposal.ny, pad)


def drag_rois(
    proposal: proposals.InputProposal, *, pad: float = 0.06
) -> tuple[rpc.NormRect, rpc.NormRect] | None:
    if not isinstance(proposal, proposals.DragProposal):
        return None
    return (
        _norm_box(proposal.from_nx, proposal.from_ny, pad),
        _norm_box(proposal.to_nx, proposal.to_ny, pad),
    )


def evaluate_post_frame(
    outcome: ExecutionOutcome,
    cfg: ExecutionConfig,
    *,
    compare: RingFrame,
    after: RingFrame,
    rebased: bool,
    verify_roi: rpc.NormRect | None,
    target_click_roi: rpc.NormRect | None,
    target_drag_rois: tuple[rpc.NormRect, rpc.NormRect] | None,
    baseline_ratio: float,
    baseline_mean: float,
    local_baseline_ratio: float = 0.0,
    local_baseline_mean: float = 0.0,
) -> ExecutionOutcome:
    diff = perception.frame_diff(compare, after, roi=verify_roi)
    sig_diff = perception.signature_distance(
        perception.frame_signature(compare), perception.frame_signature(after)
    )
    scale = 1.1 if rebased else cfg.baseline_noise_factor
    ratio_cap = 0.35 if rebased else cfg.max_effective_changed_ratio
    eff_ratio = min(max(cfg.min_changed_ratio, baseline_ratio * scale), ratio_cap)
    eff_mean = min(max(cfg.min_mean_abs_diff, baseline_mean * scale), cfg.max_effective_mean_diff)
    changed = diff.changed_ratio >= eff_ratio or diff.mean_abs_diff >= eff_mean

    drag_local_major = False
    if target_drag_rois is not None and not rebased:
        src_diff = perception.frame_diff(compare, after, roi=target_drag_rois[0])
        dst_diff = perception.frame_diff(compare, after, roi=target_drag_rois[1])
        if dst_diff.changed_ratio >= 0.08 and (src_diff.changed_ratio >= 0.05 or changed):
            changed = drag_local_major = True

    local_changed = False
    local_before_sig = b""
    local_after_sig = b""
    if target_click_roi is not None and verify_roi is None and not rebased:
        loc_diff = perception.frame_diff(compare, after, roi=target_click_roi)
        loc_eff_ratio = min(max(0.035, local_baseline_ratio * 2.2), 0.35)
        loc_eff_mean = min(max(2.5, local_baseline_mean * 2.2), 18.0)
        if loc_diff.changed_ratio >= loc_eff_ratio and loc_diff.mean_abs_diff >= loc_eff_mean:
            local_changed = True
            changed = True
            local_before_sig = perception.roi_signature(compare, target_click_roi)
            local_after_sig = perception.roi_signature(after, target_click_roi)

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
        outcome,
        status=status,
        detail=status.value,
        after_frame=after,
        diff=diff,
        change_level=level,
        signature_diff=sig_diff,
        baseline_ratio=baseline_ratio,
        local_changed=local_changed,
        local_before_sig=local_before_sig,
        local_after_sig=local_after_sig,
    )
