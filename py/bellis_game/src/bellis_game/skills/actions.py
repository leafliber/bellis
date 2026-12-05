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


def _bounded_float(value: object, upper: float, message: str) -> float:
    if (
        isinstance(value, int | float) and type(value) is not bool
        and math.isfinite(value) and 0 <= value <= upper
    ):  # fmt: skip
        return float(value)
    raise ProposalError(message)


def _coordinate(value: object) -> float:
    return _bounded_float(value, 1.0, "expected normalized coordinates in [0, 1]")


def _thousand_coord(value: object) -> float:
    return round(_bounded_float(value, 1000.0, "expected 0-1000 coordinates") / 1000.0, 4)


def _extract_bbox(box: object, field: str) -> tuple[float, float]:
    if not isinstance(box, list):
        raise ProposalError(f"{field} must be [x1, y1, x2, y2] in [0, 1000]")
    coords = cast(list[object], box)
    if len(coords) == 1 and isinstance(coords[0], list):
        coords = cast(list[object], coords[0])
    if len(coords) == 2:
        return _thousand_coord(coords[0]), _thousand_coord(coords[1])
    if len(coords) != 4:
        raise ProposalError(
            f"{field} must be [x1, y1, x2, y2] in [0, 1000] (got len={len(coords)})"
        )
    x1, y1, x2, y2 = (_thousand_coord(v) for v in coords)
    if x1 > x2 or y1 > y2:
        raise ProposalError(f"{field} must satisfy x1 <= x2 and y1 <= y2")
    return round((x1 + x2) / 2.0, 4), round((y1 + y2) / 2.0, 4)


def _extract_coords(
    raw: Mapping[str, object], bbox_key: str, x_key: str, y_key: str, *, allow_norm: bool = False
) -> tuple[float, float]:
    has_bbox, has_xy = bool(bbox_key) and bbox_key in raw, x_key in raw or y_key in raw
    has_norm = allow_norm and ("nx" in raw or "ny" in raw)
    if sum((has_bbox, has_xy, has_norm)) != 1:
        raise ProposalError(
            "provide exactly one coordinate form: bbox_2d, (x, y), or (nx, ny)"
            if allow_norm
            else f"provide exactly one of {bbox_key} or ({x_key}, {y_key})"
        )
    if has_bbox:
        return _extract_bbox(raw[bbox_key], bbox_key)
    if has_xy:
        return _thousand_coord(raw.get(x_key)), _thousand_coord(raw.get(y_key))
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


def _check_duration(value: int, high: int, label: str = "duration_ms") -> None:
    if type(value) is not int or not 100 <= value <= high:
        raise ProposalError(f"{label} must be an integer in [100, {high}]")


@dataclass(frozen=True, slots=True)
class DragProposal:
    from_nx: float
    from_ny: float
    to_nx: float
    to_ny: float
    duration_ms: int
    target: str
    expected_effect: str = ""

    def __post_init__(self) -> None:
        _check_duration(self.duration_ms, 1500, "drag duration_ms")
        if math.hypot(self.to_nx - self.from_nx, self.to_ny - self.from_ny) < 0.02:
            raise ProposalError("drag distance too short (must be >= 20 in 0-1000 coordinates)")


@dataclass(frozen=True, slots=True)
class HoldKeyProposal:
    key: str
    duration_ms: int
    reason: str = ""
    expected_effect: str = ""

    def __post_init__(self) -> None:
        _check_duration(self.duration_ms, 1500, "hold duration_ms")


@dataclass(frozen=True, slots=True)
class WaitProposal:
    duration_ms: int
    reason: str = ""

    def __post_init__(self) -> None:
        _check_duration(self.duration_ms, 5000)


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


type InputProposal = ClickProposal | KeyProposal | ScrollProposal | DragProposal | HoldKeyProposal


def describe_input(proposal: InputProposal) -> tuple[str, str]:
    if isinstance(proposal, ClickProposal):
        return "click", f"{proposal.target} ({proposal.nx}, {proposal.ny})"
    if isinstance(proposal, ScrollProposal):
        return "scroll", f"{proposal.target} ({proposal.nx}, {proposal.ny}, {proposal.notches:+d})"
    if isinstance(proposal, DragProposal):
        pts = f"{proposal.from_nx},{proposal.from_ny}->{proposal.to_nx},{proposal.to_ny}"
        return "drag", f"{proposal.target} ({pts})"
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
        kind = _text(self.screen_kind, "screen_kind", optional=True).strip().casefold()
        if kind and kind not in VALID_SCREEN_KINDS:
            raise ProposalError("invalid screen_kind")
        hl = _text(self.highlight, "highlight", optional=True).strip()
        line = _text(self.dialogue_line, "dialogue_line", optional=True).strip()[:200]
        for k, v in (("highlight", hl), ("screen_kind", kind), ("dialogue_line", line)):
            object.__setattr__(self, k, v)


DECISION_REQUIRED_KEYS = frozenset({"observation", "action"})
_OPT = {"target", "expected_effect", "reason"}
_PT = {"nx", "ny", "x", "y", "bbox_2d"}
_ACTION_FIELDS = {
    "click": _PT | _OPT,
    "key_press": {"key"} | _OPT,
    "scroll": _PT | {"notches"} | _OPT,
    "drag": {"from_bbox_2d", "to_bbox_2d", "from_x", "from_y", "to_x", "to_y", "duration_ms"}
    | _OPT,
    "hold_key": {"key", "duration_ms"} | _OPT,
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
            # Tolerate empty string or empty list placeholders emitted by small VLMs on unused keys.
            unused_schema = _NULLABLE_KEYS - _COMMON_KEYS - allowed
            raw = {k: v for k, v in raw.items() if not (k in unused_schema and v in ("", []))}
            extra = raw.keys() - _COMMON_KEYS - allowed
            if extra:
                # Reject cross-action schema conflicts, privileged internal keys, and unsafe names;
                # safely drop benign lowercase commentary keys (e.g. thought/note/label) unread.
                rejected = {
                    k for k in extra
                    if k in unused_schema
                    or k in _FORBIDDEN_INTERNAL_KEYS
                    or not _SAFE_KEY.fullmatch(k)
                }  # fmt: skip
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
            nx, ny = _extract_coords(raw, "bbox_2d", "x", "y", allow_norm=True)
            proposal = ClickProposal(
                nx, ny, _text(raw.get("target"), "target"), optional("expected_effect")
            )
        case "key_press":
            optional("target")
            proposal = KeyProposal(
                _text(raw.get("key"), "key"), optional("reason"), optional("expected_effect")
            )
        case "scroll":
            optional("reason")
            nx, ny = _extract_coords(raw, "bbox_2d", "x", "y", allow_norm=True)
            proposal = ScrollProposal(
                nx, ny, _whole_int(raw.get("notches"), "notches"),
                _text(raw.get("target"), "target"), optional("expected_effect"),
            )  # fmt: skip
        case "drag":
            optional("reason")
            fx, fy = _extract_coords(raw, "from_bbox_2d", "from_x", "from_y")
            tx, ty = _extract_coords(raw, "to_bbox_2d", "to_x", "to_y")
            default_ms = round(min(900, max(450, 320 + math.hypot(tx - fx, ty - fy) * 850)))
            proposal = DragProposal(
                fx, fy, tx, ty, _whole_int(raw.get("duration_ms", default_ms), "duration_ms"),
                _text(raw.get("target"), "target"), optional("expected_effect"),
            )  # fmt: skip
        case "hold_key":
            optional("target")
            proposal = HoldKeyProposal(
                _text(raw.get("key"), "key"), _whole_int(raw.get("duration_ms"), "duration_ms"),
                optional("reason"), optional("expected_effect"),
            )  # fmt: skip
        case "wait":
            optional("expected_effect")
            proposal = WaitProposal(
                _whole_int(raw.get("duration_ms"), "duration_ms"), optional("reason")
            )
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
        observation, proposal, optional("highlight"), optional("screen_kind"),
        optional("dialogue_line"), cast(bool | None, raw.get("prev_succeeded")), ignored,
    )  # fmt: skip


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


type ResolvedAction = (
    ResolvedClick | ResolvedKeyPress | ResolvedScroll | ResolvedDrag | ResolvedHoldKey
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
    if isinstance(proposal, ScrollProposal):
        if not policy.scroll:
            raise ActionPolicyError("scroll_not_allowed")
        x, y = _resolve_point(proposal.nx, proposal.ny, profile, transform)
        return ResolvedScroll(x, y, proposal.notches, proposal.nx, proposal.ny, proposal.target)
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
            fx, fy, tx, ty, rpc.MouseButton.LEFT, proposal.duration_ms,
            proposal.from_nx, proposal.from_ny, proposal.to_nx, proposal.to_ny, proposal.target,
        )  # fmt: skip
    x, y = _resolve_point(proposal.nx, proposal.ny, profile, transform)
    return ResolvedClick(x, y, rpc.MouseButton.LEFT, proposal.nx, proposal.ny, proposal.target)


def build_action_block(
    proposal: InputProposal, profile: GameProfile, producer: rpc.Producer, seq: int,
    frame: RingFrame, transform: FrameTransform, deadline_s: float,
) -> rpc.ActionBlock:  # fmt: skip
    resolved = resolve_input_action(proposal, profile=profile, transform=transform)
    if isinstance(resolved, (ResolvedClick, ResolvedScroll, ResolvedDrag)) and (
        (transform.frame_number, transform.capture_ns, transform.transform_version)
        != (frame.frame_number, frame.capture_ns, frame.transform_version)
        or (transform.source_width, transform.source_height) != (frame.width, frame.height)
    ):
        raise ActionPolicyError("invalid_coordinates")
    start, dl_ns = perf_counter_ns(), int(deadline_s * 1e9)
    if isinstance(resolved, ResolvedHoldKey):
        dur_ns = resolved.duration_ms * 1_000_000
        steps = (
            rpc.ControlStep(0, held=(rpc.HeldKey(resolved.scan_code),)),
            rpc.ControlStep(dur_ns, held=()),
        )
        return rpc.ActionBlock(
            producer, seq, frame.frame_number, start, start + dur_ns + dl_ns, steps
        )
    extra_ns = resolved.duration_ms * 1_000_000 if isinstance(resolved, ResolvedDrag) else 0
    action: rpc.Action = (
        rpc.Click(seq, resolved.x, resolved.y, resolved.button)
        if isinstance(resolved, ResolvedClick)
        else rpc.Scroll(seq, resolved.x, resolved.y, resolved.notches)
        if isinstance(resolved, ResolvedScroll)
        else rpc.Drag(
            seq, resolved.from_x, resolved.from_y, resolved.to_x, resolved.to_y,
            resolved.button, resolved.duration_ms,
        )
        if isinstance(resolved, ResolvedDrag)
        else rpc.KeyPress(seq, resolved.scan_code)
    )  # fmt: skip
    return rpc.ActionBlock(
        producer, seq, frame.frame_number, start, start + extra_ns + dl_ns,
        (rpc.ControlStep(0, actions=(action,)),),
    )  # fmt: skip
