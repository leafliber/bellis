"""Resolve validated action proposals against game input policy and wire ActionBlocks."""

from __future__ import annotations

from dataclasses import dataclass
from time import perf_counter_ns

from bellis_game.io import RingFrame
from bellis_game.io import protocol as rpc
from bellis_game.perception import FrameTransform, GameProfile

from .proposals import (
    DECISION_ALLOWED_KEYS as DECISION_ALLOWED_KEYS,
)
from .proposals import (
    DECISION_REQUIRED_KEYS as DECISION_REQUIRED_KEYS,
)
from .proposals import (
    ActionProposal as ActionProposal,
)
from .proposals import (
    AgentDecision as AgentDecision,
)
from .proposals import (
    AltClickProposal as AltClickProposal,
)
from .proposals import (
    AskDecisionProposal as AskDecisionProposal,
)
from .proposals import (
    CameraTurnProposal as CameraTurnProposal,
)
from .proposals import (
    ClickProposal as ClickProposal,
)
from .proposals import (
    DoneProposal as DoneProposal,
)
from .proposals import (
    DragProposal as DragProposal,
)
from .proposals import (
    HoldKeyProposal as HoldKeyProposal,
)
from .proposals import (
    InputProposal as InputProposal,
)
from .proposals import (
    KeyProposal as KeyProposal,
)
from .proposals import (
    ProposalError as ProposalError,
)
from .proposals import (
    ScrollProposal as ScrollProposal,
)
from .proposals import (
    StopProposal as StopProposal,
)
from .proposals import (
    WaitProposal as WaitProposal,
)
from .proposals import (
    describe_input as describe_input,
)
from .proposals import (
    parse_agent_decision as parse_agent_decision,
)


class ActionPolicyError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class ResolvedClick:
    x: int
    y: int
    button: rpc.MouseButton
    nx: float
    ny: float
    target: str


@dataclass(frozen=True, slots=True)
class ResolvedKeyPress:
    key: str
    scan_code: int


@dataclass(frozen=True, slots=True)
class ResolvedScroll:
    x: int
    y: int
    notches: int
    nx: float
    ny: float
    target: str


@dataclass(frozen=True, slots=True)
class ResolvedDrag:
    from_x: int
    from_y: int
    to_x: int
    to_y: int
    button: rpc.MouseButton
    duration_ms: int
    from_nx: float
    from_ny: float
    to_nx: float
    to_ny: float
    target: str


@dataclass(frozen=True, slots=True)
class ResolvedHoldKey:
    key: str
    scan_code: int
    duration_ms: int


@dataclass(frozen=True, slots=True)
class ResolvedCameraTurn:
    dx: int
    dy: int


@dataclass(frozen=True, slots=True)
class ResolvedAltClick:
    x: int
    y: int
    button: rpc.MouseButton
    alt_scan_code: int
    nx: float
    ny: float
    target: str


type ResolvedAction = (
    ResolvedClick
    | ResolvedAltClick
    | ResolvedKeyPress
    | ResolvedScroll
    | ResolvedDrag
    | ResolvedHoldKey
    | ResolvedCameraTurn
)


def _resolve_point(
    nx: float, ny: float, profile: GameProfile, transform: FrameTransform
) -> tuple[int, int]:
    try:
        x, y = transform.norm_to_client(nx, ny)
    except ValueError as exc:
        raise ActionPolicyError("invalid_coordinates") from exc
    if not profile.point_allowed(x, y, transform.source_width, transform.source_height):
        raise ActionPolicyError("point_not_allowed")
    return x, y


def resolve_input_action(
    proposal: InputProposal, *, profile: GameProfile, transform: FrameTransform
) -> ResolvedAction:
    policy = profile.input_policy
    if isinstance(proposal, KeyProposal | HoldKeyProposal):
        if (code := profile.scan_code_for(proposal.key)) is None:
            raise ActionPolicyError("unknown_key")
        if isinstance(proposal, KeyProposal):
            if code not in policy.press_keys:
                raise ActionPolicyError("key_not_allowed")
            return ResolvedKeyPress(proposal.key, code)
        if code not in policy.hold_keys or policy.max_hold_ms is None:
            raise ActionPolicyError("hold_not_allowed")
        if proposal.duration_ms > policy.max_hold_ms - 100:
            raise ActionPolicyError("hold_too_long")
        return ResolvedHoldKey(proposal.key, code, proposal.duration_ms)
    if isinstance(proposal, CameraTurnProposal):
        if not policy.relative_move or policy.max_relative_delta is None:
            raise ActionPolicyError("camera_turn_not_allowed")
        lim = policy.max_relative_delta
        if abs(proposal.dx) > lim or abs(proposal.dy) > lim:
            raise ActionPolicyError("camera_turn_too_large")
        return ResolvedCameraTurn(proposal.dx, proposal.dy)
    if isinstance(proposal, ScrollProposal):
        if not policy.scroll:
            raise ActionPolicyError("scroll_not_allowed")
        x, y = _resolve_point(proposal.nx, proposal.ny, profile, transform)
        return ResolvedScroll(x, y, proposal.notches, proposal.nx, proposal.ny, proposal.target)
    if isinstance(proposal, AltClickProposal):
        alt_code = profile.scan_code_for("alt")
        if (
            "alt" not in profile.hold_key_names
            or alt_code is None
            or alt_code not in policy.hold_keys
            or policy.max_hold_ms is None
            or policy.max_hold_ms < 550
        ):
            raise ActionPolicyError("alt_click_not_allowed")
        if rpc.MouseButton.LEFT not in policy.click_buttons:
            raise ActionPolicyError("button_not_allowed")
        x, y = _resolve_point(proposal.nx, proposal.ny, profile, transform)
        return ResolvedAltClick(
            x, y, rpc.MouseButton.LEFT, alt_code, proposal.nx, proposal.ny, proposal.target
        )
    if isinstance(proposal, DragProposal) and not policy.drag:
        raise ActionPolicyError("drag_not_allowed")
    if rpc.MouseButton.LEFT not in policy.click_buttons:
        raise ActionPolicyError("button_not_allowed")
    if isinstance(proposal, DragProposal):
        if policy.max_hold_ms is not None and proposal.duration_ms > policy.max_hold_ms:
            raise ActionPolicyError("drag_too_long")
        fx, fy = _resolve_point(proposal.from_nx, proposal.from_ny, profile, transform)
        tx, ty = _resolve_point(proposal.to_nx, proposal.to_ny, profile, transform)
        return ResolvedDrag(
            fx,
            fy,
            tx,
            ty,
            rpc.MouseButton.LEFT,
            proposal.duration_ms,
            proposal.from_nx,
            proposal.from_ny,
            proposal.to_nx,
            proposal.to_ny,
            proposal.target,
        )
    x, y = _resolve_point(proposal.nx, proposal.ny, profile, transform)
    return ResolvedClick(x, y, rpc.MouseButton.LEFT, proposal.nx, proposal.ny, proposal.target)


def build_action_block(
    proposal: InputProposal,
    profile: GameProfile,
    producer: rpc.Producer,
    seq: int,
    frame: RingFrame,
    transform: FrameTransform,
    deadline_s: float,
) -> rpc.ActionBlock:
    resolved = resolve_input_action(proposal, profile=profile, transform=transform)
    if isinstance(resolved, (ResolvedClick, ResolvedAltClick, ResolvedScroll, ResolvedDrag)) and (
        (transform.frame_number, transform.capture_ns, transform.transform_version)
        != (frame.frame_number, frame.capture_ns, frame.transform_version)
        or (transform.source_width, transform.source_height) != (frame.width, frame.height)
    ):
        raise ActionPolicyError("invalid_coordinates")
    start = perf_counter_ns()
    dl_ns = int(deadline_s * 1e9)
    if isinstance(resolved, ResolvedHoldKey):
        dur_ns = resolved.duration_ms * 1_000_000
        steps = (
            rpc.ControlStep(0, held=(rpc.HeldKey(resolved.scan_code),)),
            rpc.ControlStep(dur_ns, held=()),
        )
        return rpc.ActionBlock(
            producer, seq, frame.frame_number, start, start + dur_ns + dl_ns, steps
        )
    if isinstance(resolved, ResolvedAltClick):
        lead_ns = 60_000_000
        release_ns = 520_000_000
        held_alt = (rpc.HeldKey(resolved.alt_scan_code),)
        click_act = rpc.Click(seq, resolved.x, resolved.y, resolved.button)
        steps = (
            rpc.ControlStep(0, held=held_alt),
            rpc.ControlStep(lead_ns, held=held_alt, actions=(click_act,)),
            rpc.ControlStep(release_ns, held=()),
        )
        return rpc.ActionBlock(
            producer, seq, frame.frame_number, start, start + release_ns + dl_ns, steps
        )
    extra_ns = (
        resolved.duration_ms * 1_000_000
        if isinstance(resolved, ResolvedDrag)
        else (450_000_000 if isinstance(resolved, ResolvedCameraTurn) else 0)
    )
    action: rpc.Action
    if isinstance(resolved, ResolvedClick):
        action = rpc.Click(seq, resolved.x, resolved.y, resolved.button)
    elif isinstance(resolved, ResolvedScroll):
        action = rpc.Scroll(seq, resolved.x, resolved.y, resolved.notches)
    elif isinstance(resolved, ResolvedDrag):
        action = rpc.Drag(
            seq,
            resolved.from_x,
            resolved.from_y,
            resolved.to_x,
            resolved.to_y,
            resolved.button,
            resolved.duration_ms,
        )
    elif isinstance(resolved, ResolvedCameraTurn):
        action = rpc.MouseMove(seq, resolved.dx, resolved.dy)
    else:
        action = rpc.KeyPress(seq, resolved.scan_code)
    return rpc.ActionBlock(
        producer,
        seq,
        frame.frame_number,
        start,
        start + extra_ns + dl_ns,
        (rpc.ControlStep(0, actions=(action,)),),
    )
