"""Translate untrusted decisions into proposals and resolve input against the game policy."""

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from time import perf_counter_ns
from typing import cast

from bellis_common.agent_events import VALID_SCREEN_KINDS, valid_decision_options

from bellis_game.io import RingFrame
from bellis_game.io import protocol as rpc
from bellis_game.perception import FrameTransform, GameProfile


class ProposalError(ValueError):
    """The decision does not conform to the selected action's schema."""


class ActionPolicyError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _text(value: object, name: str, *, optional: bool = False) -> str:
    if not isinstance(value, str) or (not optional and not value.strip()):
        raise ProposalError(f"invalid {name}")
    return value


def _whole_int(value: object, name: str) -> int:
    if type(value) is int:
        return value
    if type(value) is float and math.isfinite(value) and value.is_integer():
        return int(value)
    raise ProposalError(f"{name} must be an integer")


def _coordinate(value: object) -> float:
    if (type(value) is int or (type(value) is float and math.isfinite(value))) and 0 <= value <= 1:
        return float(value)
    raise ProposalError("expected normalized coordinates in [0, 1]")


def _thousand_coord(value: object) -> float:
    if (
        type(value) is int or (type(value) is float and math.isfinite(value))
    ) and 0 <= value <= 1000:
        return round(float(value) / 1000.0, 4)
    raise ProposalError("expected 0-1000 coordinates")


def _extract_point(raw: Mapping[str, object], *, allow_bbox: bool = False) -> tuple[float, float]:
    has_bbox = allow_bbox and "bbox_2d" in raw
    has_xy = "x" in raw or "y" in raw
    has_norm = "nx" in raw or "ny" in raw
    if sum((has_bbox, has_xy, has_norm)) != 1:
        raise ProposalError("provide exactly one coordinate form: bbox_2d, (x, y), or (nx, ny)")
    if has_bbox:
        box = raw["bbox_2d"]
        if not isinstance(box, list):
            raise ProposalError("bbox_2d must be [x1, y1, x2, y2] in [0, 1000]")
        coords = cast(list[object], box)
        if len(coords) != 4:
            raise ProposalError("bbox_2d must be [x1, y1, x2, y2] in [0, 1000]")
        x1, y1, x2, y2 = (_thousand_coord(v) for v in coords)
        if x1 > x2 or y1 > y2:
            raise ProposalError("bbox_2d must satisfy x1 <= x2 and y1 <= y2")
        return round((x1 + x2) / 2.0, 4), round((y1 + y2) / 2.0, 4)
    if has_xy:
        return _thousand_coord(raw.get("x")), _thousand_coord(raw.get("y"))
    return _coordinate(raw.get("nx")), _coordinate(raw.get("ny"))


@dataclass(frozen=True, slots=True)
class ClickProposal:
    nx: float
    ny: float
    target: str
    expected_effect: str = ""


@dataclass(frozen=True, slots=True)
class KeyProposal:
    key: str
    reason: str = ""
    expected_effect: str = ""


@dataclass(frozen=True, slots=True)
class ScrollProposal:
    nx: float
    ny: float
    notches: int
    target: str
    expected_effect: str = ""

    def __post_init__(self) -> None:
        if type(self.notches) is not int or not -10 <= self.notches <= 10 or self.notches == 0:
            raise ProposalError("notches must be a non-zero integer in [-10, 10]")


@dataclass(frozen=True, slots=True)
class HoldKeyProposal:
    key: str
    duration_ms: int
    reason: str = ""
    expected_effect: str = ""

    def __post_init__(self) -> None:
        if type(self.duration_ms) is not int or not 100 <= self.duration_ms <= 1500:
            raise ProposalError("hold duration_ms must be an integer in [100, 1500]")


@dataclass(frozen=True, slots=True)
class WaitProposal:
    duration_ms: int
    reason: str = ""

    def __post_init__(self) -> None:
        if type(self.duration_ms) is not int or not 100 <= self.duration_ms <= 5000:
            raise ProposalError("duration_ms must be an integer in [100, 5000]")


@dataclass(frozen=True, slots=True)
class DoneProposal:
    evidence: str

    def __post_init__(self) -> None:
        _text(self.evidence, "evidence")


@dataclass(frozen=True, slots=True)
class StopProposal:
    reason: str
    detail: str = ""

    def __post_init__(self) -> None:
        _text(self.reason, "reason")


@dataclass(frozen=True, slots=True)
class AskDecisionProposal:
    question: str
    options: tuple[str, ...]
    reason: str = ""

    def __post_init__(self) -> None:
        _text(self.question, "question")
        _text(self.reason, "reason", optional=True)
        if not valid_decision_options(self.options):
            raise ProposalError("expected 2 to 4 distinct non-empty options")


type InputProposal = ClickProposal | KeyProposal | ScrollProposal | HoldKeyProposal


def describe_input(proposal: InputProposal) -> tuple[str, str]:
    if isinstance(proposal, ClickProposal):
        return "click", f"{proposal.target} ({proposal.nx}, {proposal.ny})"
    if isinstance(proposal, ScrollProposal):
        return "scroll", f"{proposal.target} ({proposal.nx}, {proposal.ny}, {proposal.notches:+d})"
    if isinstance(proposal, HoldKeyProposal):
        return "hold_key", f"{proposal.key} ({proposal.duration_ms} ms)"
    return "key_press", proposal.key


type ActionProposal = (
    InputProposal | WaitProposal | DoneProposal | StopProposal | AskDecisionProposal
)


@dataclass(frozen=True, slots=True)
class AgentDecision:
    observation: str
    proposal: ActionProposal
    highlight: str = ""
    screen_kind: str = ""
    dialogue_line: str = ""
    prev_succeeded: bool | None = None
    ignored_keys: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.prev_succeeded is not None and type(self.prev_succeeded) is not bool:
            raise ProposalError("invalid prev_succeeded")
        _text(self.observation, "observation")
        object.__setattr__(
            self, "highlight", _text(self.highlight, "highlight", optional=True).strip()
        )
        kind = _text(self.screen_kind, "screen_kind", optional=True).strip().casefold()
        if kind and kind not in VALID_SCREEN_KINDS:
            raise ProposalError("invalid screen_kind")
        object.__setattr__(self, "screen_kind", kind)
        object.__setattr__(
            self,
            "dialogue_line",
            _text(self.dialogue_line, "dialogue_line", optional=True).strip()[:200],
        )


DECISION_REQUIRED_KEYS = frozenset({"observation", "action"})
_ACTION_FIELDS = {
    "click": {"nx", "ny", "x", "y", "bbox_2d", "target", "expected_effect", "reason"},
    "key_press": {"key", "target", "reason", "expected_effect"},
    "scroll": {
        "nx",
        "ny",
        "x",
        "y",
        "bbox_2d",
        "notches",
        "target",
        "expected_effect",
        "reason",
    },
    "hold_key": {"key", "duration_ms", "target", "reason", "expected_effect"},
    "wait": {"duration_ms", "reason", "expected_effect"},
    "ask_decision": {"question", "options", "reason"},
    "done": {"evidence", "reason"},
    "stop": {"reason", "detail"},
}
_COMMON_KEYS = DECISION_REQUIRED_KEYS | {
    "highlight",
    "screen_kind",
    "dialogue_line",
    "prev_succeeded",
}
DECISION_ALLOWED_KEYS = _COMMON_KEYS.union(*_ACTION_FIELDS.values())
_NULLABLE_KEYS = DECISION_ALLOWED_KEYS - DECISION_REQUIRED_KEYS
_FORBIDDEN_INTERNAL_KEYS = frozenset(
    {"scan_code", "producer", "lease_token", "token", "lease", "capabilities", "source"}
)
_SAFE_KEY = re.compile(r"[a-z0-9_]{1,24}")


def parse_agent_decision(raw: Mapping[str, object]) -> AgentDecision:
    raw = {k: v for k, v in raw.items() if v is not None or k not in _NULLABLE_KEYS}
    ignored: tuple[str, ...] = ()
    match raw:
        case {"observation": str() as observation, "action": str() as action}:
            allowed = _ACTION_FIELDS.get(action)
            if allowed is None:
                raise ProposalError("unknown action")
            # Tolerate empty string placeholders emitted by small VLMs on unused schema keys.
            unused_schema = _NULLABLE_KEYS - _COMMON_KEYS - allowed
            raw = {k: v for k, v in raw.items() if not (k in unused_schema and v == "")}
            extra = raw.keys() - _COMMON_KEYS - allowed
            if extra:
                # Reject cross-action schema conflicts, privileged internal keys, and unsafe names;
                # safely drop benign lowercase commentary keys (e.g. thought/note/label) unread.
                rejected = {
                    k
                    for k in extra
                    if k in unused_schema
                    or k in _FORBIDDEN_INTERNAL_KEYS
                    or not _SAFE_KEY.fullmatch(k)
                }
                if rejected:
                    names = sorted(k if _SAFE_KEY.fullmatch(k) else "<invalid>" for k in rejected)
                    raise ProposalError(f"unexpected fields for {action}: {', '.join(names[:4])}")
                ignored = tuple(sorted(extra)[:4])
        case _:
            raise ProposalError("expected an observation and a supported action")

    def optional(field: str) -> str:
        return _text(raw.get(field, ""), field, optional=True)

    proposal: ActionProposal
    match action:
        case "click":
            optional("reason")
            nx, ny = _extract_point(raw, allow_bbox=True)
            proposal = ClickProposal(
                nx,
                ny,
                _text(raw.get("target"), "target"),
                optional("expected_effect"),
            )
        case "key_press":
            optional("target")
            proposal = KeyProposal(
                _text(raw.get("key"), "key"), optional("reason"), optional("expected_effect")
            )
        case "scroll":
            optional("reason")
            notches = _whole_int(raw.get("notches"), "notches")
            nx, ny = _extract_point(raw, allow_bbox=True)
            proposal = ScrollProposal(
                nx,
                ny,
                notches,
                _text(raw.get("target"), "target"),
                optional("expected_effect"),
            )
        case "hold_key":
            optional("target")
            duration = _whole_int(raw.get("duration_ms"), "duration_ms")
            proposal = HoldKeyProposal(
                _text(raw.get("key"), "key"),
                duration,
                optional("reason"),
                optional("expected_effect"),
            )
        case "wait":
            optional("expected_effect")
            duration = _whole_int(raw.get("duration_ms"), "duration_ms")
            proposal = WaitProposal(duration, optional("reason"))
        case "ask_decision":
            options = raw.get("options")
            if not isinstance(options, list):
                raise ProposalError("expected options list")
            proposal = AskDecisionProposal(
                _text(raw.get("question"), "question"),
                tuple(_text(item, "option").strip() for item in cast(list[object], options)),
                optional("reason"),
            )
        case "done":
            optional("reason")
            proposal = DoneProposal(_text(raw.get("evidence"), "evidence"))
        case _:
            proposal = StopProposal(_text(raw.get("reason"), "reason"), optional("detail"))
    return AgentDecision(
        observation,
        proposal,
        optional("highlight"),
        optional("screen_kind"),
        optional("dialogue_line"),
        cast(bool | None, raw.get("prev_succeeded")),  # Validated by AgentDecision.
        ignored,
    )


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
class ResolvedHoldKey:
    key: str
    scan_code: int
    duration_ms: int


type ResolvedAction = ResolvedClick | ResolvedKeyPress | ResolvedScroll | ResolvedHoldKey


def _resolve_point(
    nx: float, ny: float, *, profile: GameProfile, transform: FrameTransform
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
    if isinstance(proposal, KeyProposal):
        code = profile.scan_code_for(proposal.key)
        if code is None:
            raise ActionPolicyError("unknown_key")
        if code not in profile.input_policy.press_keys:
            raise ActionPolicyError("key_not_allowed")
        return ResolvedKeyPress(proposal.key, code)
    if isinstance(proposal, HoldKeyProposal):
        code = profile.scan_code_for(proposal.key)
        if code is None:
            raise ActionPolicyError("unknown_key")
        max_hold = profile.input_policy.max_hold_ms
        if code not in profile.input_policy.hold_keys or max_hold is None:
            raise ActionPolicyError("hold_not_allowed")
        if proposal.duration_ms > max_hold - 100:
            raise ActionPolicyError("hold_too_long")
        return ResolvedHoldKey(proposal.key, code, proposal.duration_ms)
    if isinstance(proposal, ScrollProposal):
        if not profile.input_policy.scroll:
            raise ActionPolicyError("scroll_not_allowed")
        x, y = _resolve_point(proposal.nx, proposal.ny, profile=profile, transform=transform)
        return ResolvedScroll(x, y, proposal.notches, proposal.nx, proposal.ny, proposal.target)
    if rpc.MouseButton.LEFT not in profile.input_policy.click_buttons:
        raise ActionPolicyError("button_not_allowed")
    x, y = _resolve_point(proposal.nx, proposal.ny, profile=profile, transform=transform)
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
    if isinstance(resolved, (ResolvedClick, ResolvedScroll)) and (
        transform.frame_number != frame.frame_number
        or transform.capture_ns != frame.capture_ns
        or transform.transform_version != frame.transform_version
        or (transform.source_width, transform.source_height) != (frame.width, frame.height)
    ):
        raise ActionPolicyError("invalid_coordinates")
    start = perf_counter_ns()
    if isinstance(resolved, ResolvedHoldKey):
        duration_ns = resolved.duration_ms * 1_000_000
        deadline = start + duration_ns + int(deadline_s * 1e9)
        steps = (
            rpc.ControlStep(0, held=(rpc.HeldKey(resolved.scan_code),)),
            rpc.ControlStep(duration_ns, held=()),
        )
        return rpc.ActionBlock(producer, seq, frame.frame_number, start, deadline, steps)
    action: rpc.Action
    if isinstance(resolved, ResolvedClick):
        action = rpc.Click(seq, resolved.x, resolved.y, resolved.button)
    elif isinstance(resolved, ResolvedScroll):
        action = rpc.Scroll(seq, resolved.x, resolved.y, resolved.notches)
    else:
        action = rpc.KeyPress(seq, resolved.scan_code)
    deadline = start + int(deadline_s * 1e9)
    step = rpc.ControlStep(0, actions=(action,))
    return rpc.ActionBlock(producer, seq, frame.frame_number, start, deadline, (step,))
