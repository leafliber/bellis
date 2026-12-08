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
from .notebook import decompose_activity_steps
from .session import GameSession, GameSessionConfig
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
    "LoopConfig",
    "LoopControl",
    "LoopCore",
    "LoopOutcome",
    "SceneObserved",
    "SessionNotebook",
    "StepProgress",
    "TroubleshootPlan",
    "Troubleshooter",
    "VisionModel",
    "build_system_prompt",
    "build_user_prompt",
    "decompose_activity_steps",
]
