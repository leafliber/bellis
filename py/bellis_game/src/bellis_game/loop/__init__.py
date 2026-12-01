"""Public interface for running a bounded, independently authorized game goal."""

from .agent import (
    FastLoop,
    LoopConfig,
    LoopControl,
    LoopCore,
    VisionModel,
    build_system_prompt,
    build_user_prompt,
)
from .autonomous import AdvisorDecision, AutonomousSession, SessionNotebook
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
    "AutonomousSession",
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
