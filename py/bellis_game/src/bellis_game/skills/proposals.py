"""Action proposal schemas and untrusted VLM JSON decision parser."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import cast

from bellis_common.agent_events import VALID_SCREEN_KINDS, valid_decision_options


class ProposalError(ValueError):
    """The decision does not conform to the selected action's schema."""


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
        isinstance(value, int | float)
        and type(value) is not bool
        and math.isfinite(value)
        and 0 <= value <= upper
    ):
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
    has_bbox = bool(bbox_key) and bbox_key in raw
    has_xy = x_key in raw or y_key in raw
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


def _check_duration(value: int, high: int, label: str = "duration_ms") -> None:
    if type(value) is not int or not 100 <= value <= high:
        raise ProposalError(f"{label} must be an integer in [100, {high}]")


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
class CameraTurnProposal:
    dx: int
    dy: int = 0
    reason: str = ""
    expected_effect: str = ""

    def __post_init__(self) -> None:
        if type(self.dx) is not int or type(self.dy) is not int:
            raise ProposalError("camera_turn dx and dy must be integers")
        if self.dx == 0 and self.dy == 0:
            raise ProposalError("camera_turn requires non-zero dx or dy")
        if not (-2400 <= self.dx <= 2400 and -1200 <= self.dy <= 1200):
            raise ProposalError("camera_turn dx/dy outside allowed bounds")


@dataclass(frozen=True, slots=True)
class AltClickProposal:
    nx: float
    ny: float
    target: str
    expected_effect: str = ""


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


type InputProposal = (
    ClickProposal
    | AltClickProposal
    | KeyProposal
    | ScrollProposal
    | DragProposal
    | HoldKeyProposal
    | CameraTurnProposal
)
type ActionProposal = (
    InputProposal | WaitProposal | DoneProposal | StopProposal | AskDecisionProposal
)


def describe_input(proposal: InputProposal) -> tuple[str, str]:
    if isinstance(proposal, ClickProposal):
        return "click", f"{proposal.target} ({proposal.nx}, {proposal.ny})"
    if isinstance(proposal, AltClickProposal):
        return "alt_click", f"{proposal.target} ({proposal.nx}, {proposal.ny})"
    if isinstance(proposal, ScrollProposal):
        return "scroll", f"{proposal.target} ({proposal.nx}, {proposal.ny}, {proposal.notches:+d})"
    if isinstance(proposal, DragProposal):
        pts = f"{proposal.from_nx},{proposal.from_ny}->{proposal.to_nx},{proposal.to_ny}"
        return "drag", f"{proposal.target} ({pts})"
    if isinstance(proposal, HoldKeyProposal):
        return "hold_key", f"{proposal.key} ({proposal.duration_ms} ms)"
    if isinstance(proposal, CameraTurnProposal):
        return "camera_turn", f"dx={proposal.dx:+d}, dy={proposal.dy:+d}"
    return "key_press", proposal.key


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
    "alt_click": _PT | _OPT,
    "key_press": {"key"} | _OPT,
    "scroll": _PT | {"notches"} | _OPT,
    "drag": {"from_bbox_2d", "to_bbox_2d", "from_x", "from_y", "to_x", "to_y", "duration_ms"}
    | _OPT,
    "hold_key": {"key", "duration_ms"} | _OPT,
    "camera_turn": {"dx", "dy"} | _OPT,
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
    cleaned = {k: v for k, v in raw.items() if v is not None or k not in _NULLABLE_KEYS}
    ignored: tuple[str, ...] = ()
    match cleaned:
        case {"observation": str() as observation, "action": str() as action}:
            allowed = _ACTION_FIELDS.get(action)
            if allowed is None:
                raise ProposalError("unknown action")
            unused_schema = _NULLABLE_KEYS - _COMMON_KEYS - allowed
            cleaned = {
                k: v for k, v in cleaned.items() if not (k in unused_schema and v in ("", []))
            }
            extra = cleaned.keys() - _COMMON_KEYS - allowed
            if extra:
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
        return _text(cleaned.get(field, ""), field, optional=True)

    proposal: ActionProposal
    match action:
        case "click":
            optional("reason")
            nx, ny = _extract_coords(cleaned, "bbox_2d", "x", "y", allow_norm=True)
            proposal = ClickProposal(
                nx, ny, _text(cleaned.get("target"), "target"), optional("expected_effect")
            )
        case "alt_click":
            optional("reason")
            nx, ny = _extract_coords(cleaned, "bbox_2d", "x", "y", allow_norm=True)
            proposal = AltClickProposal(
                nx, ny, _text(cleaned.get("target"), "target"), optional("expected_effect")
            )
        case "key_press":
            optional("target")
            proposal = KeyProposal(
                _text(cleaned.get("key"), "key"), optional("reason"), optional("expected_effect")
            )
        case "scroll":
            optional("reason")
            nx, ny = _extract_coords(cleaned, "bbox_2d", "x", "y", allow_norm=True)
            proposal = ScrollProposal(
                nx,
                ny,
                _whole_int(cleaned.get("notches"), "notches"),
                _text(cleaned.get("target"), "target"),
                optional("expected_effect"),
            )
        case "drag":
            optional("reason")
            fx, fy = _extract_coords(cleaned, "from_bbox_2d", "from_x", "from_y")
            tx, ty = _extract_coords(cleaned, "to_bbox_2d", "to_x", "to_y")
            default_ms = round(min(900, max(450, 320 + math.hypot(tx - fx, ty - fy) * 850)))
            proposal = DragProposal(
                fx,
                fy,
                tx,
                ty,
                _whole_int(cleaned.get("duration_ms", default_ms), "duration_ms"),
                _text(cleaned.get("target"), "target"),
                optional("expected_effect"),
            )
        case "hold_key":
            optional("target")
            proposal = HoldKeyProposal(
                _text(cleaned.get("key"), "key"),
                _whole_int(cleaned.get("duration_ms"), "duration_ms"),
                optional("reason"),
                optional("expected_effect"),
            )
        case "camera_turn":
            optional("target")
            proposal = CameraTurnProposal(
                _whole_int(cleaned.get("dx"), "dx"),
                _whole_int(cleaned.get("dy", 0), "dy"),
                optional("reason"),
                optional("expected_effect"),
            )
        case "wait":
            optional("expected_effect")
            proposal = WaitProposal(
                _whole_int(cleaned.get("duration_ms"), "duration_ms"), optional("reason")
            )
        case "ask_decision":
            options = cleaned.get("options")
            if not isinstance(options, list):
                raise ProposalError("expected options list")
            proposal = AskDecisionProposal(
                _text(cleaned.get("question"), "question"),
                tuple(_text(item, "option").strip() for item in cast(list[object], options)),
                optional("reason"),
            )
        case "done":
            optional("reason")
            proposal = DoneProposal(_text(cleaned.get("evidence"), "evidence"))
        case _:
            proposal = StopProposal(_text(cleaned.get("reason"), "reason"), optional("detail"))
    return AgentDecision(
        observation,
        proposal,
        optional("highlight"),
        optional("screen_kind"),
        optional("dialogue_line"),
        cast(bool | None, cleaned.get("prev_succeeded")),
        ignored,
    )
