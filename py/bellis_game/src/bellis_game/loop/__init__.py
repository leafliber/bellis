"""Public interface for running a bounded, independently authorized game goal."""

from .advisor import AdvisorDecision, SessionNotebook
from .agent import (
    FastLoop,
    LoopConfig,
    LoopControl,
    LoopCore,
    VisionModel,
    build_system_prompt,
    build_user_prompt,
)
from .events import (
    ActionRecord,
    ControlReleased,
    DecisionNeeded,
    DecisionResolved,
    FastEvent,
    GameVoiceChanged,
    GoalCompleted,
    GoalSet,
    GoalStuck,
    HighlightObserved,
    LoopOutcome,
    SceneObserved,
    StepProgress,
)
from .session import GameSession, GameSessionConfig

__all__ = [
    "ActionRecord",
    "AdvisorDecision",
    "ControlReleased",
    "DecisionNeeded",
    "DecisionResolved",
    "FastEvent",
    "FastLoop",
    "GameSession",
    "GameSessionConfig",
    "GameVoiceChanged",
    "GoalCompleted",
    "GoalSet",
    "GoalStuck",
    "HighlightObserved",
    "LoopConfig",
    "LoopControl",
    "LoopCore",
    "LoopOutcome",
    "SceneObserved",
    "SessionNotebook",
    "StepProgress",
    "VisionModel",
    "build_system_prompt",
    "build_user_prompt",
]
