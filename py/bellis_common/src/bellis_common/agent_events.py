"""Shared goal, pacing and outcome messages for the authenticated agent link."""

from dataclasses import dataclass
from math import isfinite
from typing import Annotated, Final, cast

from .permit_messages import ReleaseReason, ReleaseVerification
from .wire_codec import IntRange, ProtocolError, TaggedModel, WireModel, decode_tagged

GAME_AGENT_ROLE: Final = "game-agent"
DEFAULT_GAME_LINK_TARGET: Final = "game-link.bellis"
MAX_SNAPSHOT_BASE64: Final = 524288


class AgentLinkMethods:
    LLM_ROUTE_SET: Final = "host.llm_route"
    LLM_HEALTH_RESET: Final = "host.llm_reset"
    LLM_STATUS: Final = "game.llm_status"
    AGENT_HELLO: Final = "agent.hello"
    HOST_COMMAND: Final = "host.command"
    GAME_EVENT: Final = "game.event"
    FRAME_SNAPSHOT: Final = "game.frame_snapshot"


def positive_count(value: object) -> bool:
    return type(value) is int and value >= 1


def positive_time(value: object) -> bool:
    return (type(value) is int or type(value) is float) and isfinite(value) and value > 0


def _text(value: object) -> None:
    if type(value) is not str or not value.strip():
        raise ProtocolError("expected non-empty text")


def _count(value: object) -> None:
    if type(value) is not int or value < 0:
        raise ProtocolError("expected a non-negative integer")


@dataclass(frozen=True, slots=True)
class AgentHelloParams(WireModel):
    game_id: str
    display_name: str

    def __post_init__(self) -> None:
        _text(self.game_id)
        _text(self.display_name)


@dataclass(frozen=True, slots=True)
class CommandAck(WireModel):
    accepted: bool
    reason: str = ""

    def __post_init__(self) -> None:
        if type(self.accepted) is not bool or not isinstance(self.reason, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ProtocolError("invalid command acknowledgement")


@dataclass(frozen=True, slots=True)
class FrameSnapshotParams(WireModel):
    max_long_edge: Annotated[int, IntRange(128, 1280)] = 768
    jpeg_quality: Annotated[int, IntRange(30, 95)] = 78


@dataclass(frozen=True, slots=True)
class FrameSnapshotResult(WireModel):
    available: bool
    frame_number: int = 0
    width: int = 0
    height: int = 0
    media_type: str = ""
    base64_data: str = ""
    reason: str = ""

    def __post_init__(self) -> None:
        if type(self.available) is not bool or type(self.reason) is not str:
            raise ProtocolError("invalid snapshot status")
        for count in (self.frame_number, self.width, self.height):
            _count(count)
        if self.media_type not in ("", "image/jpeg", "image/png"):
            raise ProtocolError("invalid snapshot media type")
        if type(self.base64_data) is not str or len(self.base64_data) > MAX_SNAPSHOT_BASE64:
            raise ProtocolError("invalid snapshot payload")


@dataclass(frozen=True, slots=True)
class GoalSet(TaggedModel):
    TAG = "goal_set"
    goal_id: str
    description: str
    max_steps: int = 8
    timeout_s: float = 90.0
    trace_id: str | None = None
    hints: tuple[str, ...] = ()
    avoid: tuple[str, ...] = ()
    replace_active: bool = False
    continuous: bool = False
    autonomous: bool = False

    def __post_init__(self) -> None:
        _text(self.goal_id)
        _text(self.description)
        if type(self.replace_active) is not bool:
            raise ProtocolError("replace_active must be boolean")
        if type(self.continuous) is not bool:
            raise ProtocolError("continuous must be boolean")
        if type(self.autonomous) is not bool:
            raise ProtocolError("autonomous must be boolean")
        for constraints in (self.hints, self.avoid):
            if type(constraints) is not tuple or len(constraints) > 8:
                raise ProtocolError("expected at most 8 goal constraints")
            for item in constraints:
                _text(item)
                if len(item) > 160 or item != item.strip():
                    raise ProtocolError("expected a stripped goal constraint of at most 160 chars")
        if self.trace_id is not None:
            _text(self.trace_id)
        if not positive_count(self.max_steps):
            raise ProtocolError("max_steps must be a positive integer")
        if not positive_time(self.timeout_s):
            raise ProtocolError("timeout_s must be finite and positive")


@dataclass(frozen=True, slots=True)
class HintUpdate(TaggedModel):
    TAG = "hint_update"
    hints: tuple[str, ...] = ()
    avoid: tuple[str, ...] = ()
    scoped_mode_id: str = ""
    scoped_anchor: str = ""

    def __post_init__(self) -> None:
        for constraints in (self.hints, self.avoid):
            if type(constraints) is not tuple or len(constraints) > 8:
                raise ProtocolError("expected at most 8 hint constraints")
            for item in constraints:
                _text(item)
                if len(item) > 160 or item != item.strip():
                    raise ProtocolError("expected a stripped hint constraint of at most 160 chars")
        if (
            not isinstance(self.scoped_mode_id, str)  # pyright: ignore[reportUnnecessaryIsInstance]
            or len(self.scoped_mode_id) > 48
            or not isinstance(self.scoped_anchor, str)  # pyright: ignore[reportUnnecessaryIsInstance]
            or len(self.scoped_anchor) > 64
        ):
            raise ProtocolError("invalid scoped hint metadata")


@dataclass(frozen=True, slots=True)
class GoalCancel(TaggedModel):
    TAG = "goal_cancel"
    goal_id: str | None = None
    reason: str = "cancelled"

    def __post_init__(self) -> None:
        if self.goal_id is not None:
            _text(self.goal_id)


@dataclass(frozen=True, slots=True)
class PacingPause(TaggedModel):
    TAG = "pacing_pause"
    reason: str = "pacing"


@dataclass(frozen=True, slots=True)
class PacingResume(TaggedModel):
    TAG = "pacing_resume"
    reason: str = "resumed"


@dataclass(frozen=True, slots=True)
class GoalCompleted(TaggedModel):
    TAG = "goal_completed"
    goal_id: str
    evidence: str
    steps_taken: int
    last_frame: int

    def __post_init__(self) -> None:
        _text(self.goal_id)
        _count(self.steps_taken)
        _count(self.last_frame)


@dataclass(frozen=True, slots=True)
class GoalStuck(TaggedModel):
    TAG = "goal_stuck"
    goal_id: str
    reason: str
    detail: str
    steps_taken: int
    last_frame: int | None

    def __post_init__(self) -> None:
        _text(self.goal_id)
        _count(self.steps_taken)
        if self.last_frame is not None:
            _count(self.last_frame)


@dataclass(frozen=True, slots=True)
class ControlReleased(TaggedModel):
    TAG = "control_released"
    goal_id: str
    reason: ReleaseReason
    verification: ReleaseVerification
    steps_taken: int

    def __post_init__(self) -> None:
        _text(self.goal_id)
        _count(self.steps_taken)


def valid_decision_options(options: object) -> bool:
    if not isinstance(options, tuple):
        return False
    items = cast(tuple[object, ...], options)
    if not 2 <= len(items) <= 4:
        return False
    distinct = {item.strip().casefold() for item in items if isinstance(item, str) and item.strip()}
    return len(distinct) == len(items)


@dataclass(frozen=True, slots=True)
class DecisionNeeded(TaggedModel):
    TAG = "decision_needed"
    goal_id: str
    decision_id: str
    question: str
    options: tuple[str, ...]
    reason: str = ""

    def __post_init__(self) -> None:
        _text(self.goal_id)
        _text(self.decision_id)
        _text(self.question)
        if not valid_decision_options(self.options):
            raise ProtocolError("expected 2 to 4 distinct non-empty options")
        if not isinstance(self.reason, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ProtocolError("expected string reason")


@dataclass(frozen=True, slots=True)
class DecisionResolved(TaggedModel):
    TAG = "decision_resolved"
    goal_id: str
    decision_id: str
    chosen_index: int
    chosen_option: str
    reason: str = ""

    def __post_init__(self) -> None:
        _text(self.goal_id)
        _text(self.decision_id)
        _text(self.chosen_option)
        if type(self.chosen_index) is not int or not 0 <= self.chosen_index <= 3:
            raise ProtocolError("chosen_index out of range")
        if not isinstance(self.reason, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ProtocolError("expected string reason")


@dataclass(frozen=True, slots=True)
class HighlightObserved(TaggedModel):
    TAG = "highlight_observed"
    goal_id: str
    summary: str
    step: int
    frame_number: int

    def __post_init__(self) -> None:
        _text(self.goal_id)
        _text(self.summary)
        _count(self.step)
        _count(self.frame_number)


VALID_VOICE_STATES: Final = frozenset({"busy", "idle", "unknown"})
VALID_SCREEN_KINDS: Final = frozenset(
    {"dialogue", "choice", "menu", "overworld", "combat", "loading", "cutscene", "unknown"}
)
VALID_STEP_PHASES: Final = frozenset(
    {
        "transition_wait",
        "advising",
        "thinking",
        "voice_wait",
        "acting",
        "decision_wait",
        "step_done",
    }
)


@dataclass(frozen=True, slots=True)
class GameVoiceChanged(TaggedModel):
    TAG = "game_voice_changed"
    state: str
    reason: str = ""

    def __post_init__(self) -> None:
        if type(self.state) is not str or self.state not in VALID_VOICE_STATES:
            raise ProtocolError("expected voice state busy, idle, or unknown")
        if not isinstance(self.reason, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ProtocolError("expected string reason")


@dataclass(frozen=True, slots=True)
class SceneObserved(TaggedModel):
    TAG = "scene_observed"
    goal_id: str
    screen_kind: str
    dialogue_line: str = ""
    step: int = 0
    frame_number: int = 0

    def __post_init__(self) -> None:
        _text(self.goal_id)
        if type(self.screen_kind) is not str or self.screen_kind not in VALID_SCREEN_KINDS:
            raise ProtocolError("invalid screen_kind")
        if not isinstance(self.dialogue_line, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise ProtocolError("expected string dialogue_line")
        _count(self.step)
        _count(self.frame_number)


@dataclass(frozen=True, slots=True)
class StepProgress(TaggedModel):
    TAG = "step_progress"
    goal_id: str
    step: int
    max_steps: int
    phase: str
    action: str = ""
    summary: str = ""
    status: str = ""
    observation: str = ""

    def __post_init__(self) -> None:
        _text(self.goal_id)
        _count(self.step)
        if not positive_count(self.max_steps):
            raise ProtocolError("max_steps must be a positive integer")
        if type(self.phase) is not str or self.phase not in VALID_STEP_PHASES:
            raise ProtocolError("invalid step phase")
        for value in (self.action, self.summary, self.status, self.observation):
            if not isinstance(value, str):  # pyright: ignore[reportUnnecessaryIsInstance]
                raise ProtocolError("expected string step progress field")


@dataclass(frozen=True, slots=True)
class ModeChanged(TaggedModel):
    TAG = "mode_changed"
    goal_id: str
    mode_id: str = ""
    mode_title: str = ""
    screen_anchor: str = ""

    def __post_init__(self) -> None:
        _text(self.goal_id)
        for value in (self.mode_id, self.mode_title, self.screen_anchor):
            if not isinstance(value, str) or len(value) > 120:  # pyright: ignore[reportUnnecessaryIsInstance]
                raise ProtocolError("invalid mode_changed string field")


@dataclass(frozen=True, slots=True)
class LessonOutcome(TaggedModel):
    TAG = "lesson_outcome"
    goal_id: str
    mode_id: str
    screen_anchor: str
    content: str
    kind: str = "tip"
    verified: bool = True

    def __post_init__(self) -> None:
        _text(self.goal_id)
        _text(self.mode_id)
        _text(self.screen_anchor)
        _text(self.content)
        if len(self.mode_id) > 48 or len(self.screen_anchor) > 64 or len(self.content) > 160:
            raise ProtocolError("lesson_outcome field exceeds max length")
        if self.kind not in ("tip", "avoid") or type(self.verified) is not bool:
            raise ProtocolError("invalid lesson_outcome kind or verified flag")


type SlowCommand = GoalSet | GoalCancel | PacingPause | PacingResume | DecisionResolved | HintUpdate
type LoopOutcome = GoalCompleted | GoalStuck | ControlReleased
type FastEvent = (
    LoopOutcome
    | DecisionNeeded
    | HighlightObserved
    | GameVoiceChanged
    | SceneObserved
    | StepProgress
    | ModeChanged
    | LessonOutcome
)


def parse_slow_command(raw: object) -> SlowCommand:
    if isinstance(raw, dict):
        raw = cast(dict[str, object], raw)
        if raw.get("type") == GoalSet.TAG:
            raw = {
                "trace_id": None,
                "hints": [],
                "avoid": [],
                "replace_active": False,
                "continuous": False,
                "autonomous": False,
                **raw,
            }
        elif raw.get("type") == HintUpdate.TAG:
            raw = {"hints": [], "avoid": [], "scoped_mode_id": "", "scoped_anchor": "", **raw}
    return decode_tagged(
        raw,
        (GoalSet, GoalCancel, PacingPause, PacingResume, DecisionResolved, HintUpdate),
        "host.command",
    )


def parse_fast_event(raw: object) -> FastEvent:
    return decode_tagged(
        raw,
        (
            GoalCompleted,
            GoalStuck,
            ControlReleased,
            DecisionNeeded,
            HighlightObserved,
            GameVoiceChanged,
            SceneObserved,
            StepProgress,
            ModeChanged,
            LessonOutcome,
        ),
        "game.event",
    )
