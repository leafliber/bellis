"""Public interface for running a bounded, independently authorized game goal."""

from .advisor import AdvisorDecision, AgendaItem, CandidateHypothesis, SessionNotebook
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
    LessonOutcome,
    LoopConfig,
    LoopControl,
    LoopCore,
    LoopOutcome,
    ModeChanged,
    SceneObserved,
    StepProgress,
    VisionModel,
    build_system_prompt,
    build_user_prompt,
)
from .mode_router import ModeRouter
from .notebook import decompose_activity_steps
from .session import GameSession, GameSessionConfig
from .takeover import TakeoverObserver, TakeoverSummary
from .troubleshooter import Troubleshooter, TroubleshootPlan

__all__ = [
    "ActionRecord",
    "AdvisorDecision",
    "AgendaItem",
    "CandidateHypothesis",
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
    "LessonOutcome",
    "LoopConfig",
    "LoopControl",
    "LoopCore",
    "LoopOutcome",
    "ModeChanged",
    "ModeRouter",
    "SceneObserved",
    "SessionNotebook",
    "StepProgress",
    "TakeoverObserver",
    "TakeoverSummary",
    "TroubleshootPlan",
    "Troubleshooter",
    "VisionModel",
    "build_system_prompt",
    "build_user_prompt",
    "decompose_activity_steps",
]
