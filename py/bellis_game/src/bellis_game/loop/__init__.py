"""Public interface for running a bounded, independently authorized game goal."""

from .advisor import AdvisorDecision, AgendaItem, SessionNotebook
from .agent import FastLoop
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
    LoopConfig,
    LoopControl,
    LoopCore,
    LoopOutcome,
    SceneObserved,
    StepProgress,
    VisionModel,
    build_system_prompt,
    build_user_prompt,
)
from .session import GameSession, GameSessionConfig

__all__ = [
    "ActionRecord",
    "AdvisorDecision",
    "AgendaItem",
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
