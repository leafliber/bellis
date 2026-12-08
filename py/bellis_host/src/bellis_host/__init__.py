"""Deterministic safety/media host and slow-loop agent for Bellis."""

from typing import TYPE_CHECKING, Any

from .audience import (
    AudienceHub,
    DanmakuCandidate,
    VoteSnapshot,
    looks_like_injection,
    normalize_ballot,
    sanitize_name,
    sanitize_text,
)
from .bilibili import BilibiliConfig, BilibiliDanmakuClient, BilibiliSnapshot
from .bilibili_proto import BilibiliDanmaku, BilibiliError
from .console import ConsoleConfig, ConsoleServer
from .director import (
    DEFAULT_PERSONA,
    DirectorConfig,
    DirectorResult,
    IntentScanner,
    LlmStreamer,
    RoutedDirectorLlm,
    SlowDirector,
    build_messages,
)
from .game_control import GameController, parse_game_directive
from .game_link import GameLinkConfig, GameLinkSnapshot, HostGameLink
from .game_permit import GamePermitConfig, GamePermitSnapshot, HostGamePermit
from .llm_manager import HostLlmManager
from .memory import MemoryConfig, PublicMemory, PublicMemoryService
from .narrative import ObservedLore, StoryEpisode, StoryJournalService
from .obs import (
    EmergencyOutcome,
    ObsClient,
    ObsConfig,
    ObsError,
    ObsRequestResult,
    obs_auth_string,
    resolve_obs_password,
)
from .preflight import HostPreflight, PreflightItem, PreflightReport
from .safety import (
    EmergencySummary,
    GateDecision,
    HostMode,
    IntentRequest,
    Lease,
    LeaseUpdate,
    RateLimit,
    SafetyConfig,
    SafetyCore,
    SafetyError,
    SafetySnapshot,
)
from .speech import (
    Segmenter,
    SpeechArbiter,
    SpeechOutcome,
    SpeechPriority,
    SpeechRequest,
    TtsSynthesizer,
    heard_prefix,
    speakable,
    subtitle_starts,
)
from .stage import StageConfig, StageEvent, StageServer, encode_audio_frame
from .store import (
    EventRecord,
    HostStore,
    IntentRecord,
    IntentSource,
    IntentState,
    StoreError,
    payload_hash,
)
from .tts import (
    MinimaxConfig,
    MiniMaxTtsClient,
    TtsChunk,
    TtsError,
    WordStamp,
    resolve_minimax_api_key,
)
from .tts_config import (
    ALL_TTS_PROTOCOLS,
    DEFAULT_TTS_ENDPOINTS,
    ResolvedTtsCandidate,
    ResolvedTtsRoute,
    TtsConfigError,
    TtsConfigStore,
    TtsProtocolKind,
    TtsProvider,
    TtsRegistryConfig,
    TtsRoute,
    TtsVoiceProfile,
    checked_tts_endpoint,
    default_tts_cred_target,
    evaluate_tts_readiness,
    resolve_tts_provider_key,
    seed_tts_config,
    tts_provider_has_key,
)
from .tts_http import (
    CustomVoice,
    OpenAiPcmTtsClient,
    TtsTestResult,
    fetch_custom_voices,
    test_tts_provider,
    tts_api_base,
)
from .tts_manager import (
    HostTtsManager,
    RoutedTtsClient,
    TtsHealthTracker,
)
from .vts import VtsClient, VtsConfig, VtsError, VtsSnapshot
from .vts_mouth import LoudnessEnvelope, MouthTracker
from .watchdog import WATCHDOG_ROLE, WatchdogLink, find_watchdog_executable

__version__ = "0.1.0"

if TYPE_CHECKING:
    from .app import HostApp, HostConfig, StartInfo


def __getattr__(name: str) -> Any:
    # Keep the CLI module unloaded until Python executes it with -m.
    if name in {"HostApp", "HostConfig", "StartInfo"}:
        from .app import HostApp, HostConfig, StartInfo

        return {"HostApp": HostApp, "HostConfig": HostConfig, "StartInfo": StartInfo}[name]
    raise AttributeError(name)


__all__ = [
    "ALL_TTS_PROTOCOLS",
    "AudienceHub",
    "BilibiliConfig",
    "BilibiliDanmaku",
    "BilibiliDanmakuClient",
    "BilibiliError",
    "BilibiliSnapshot",
    "ConsoleConfig",
    "ConsoleServer",
    "CustomVoice",
    "DEFAULT_PERSONA",
    "DEFAULT_TTS_ENDPOINTS",
    "DanmakuCandidate",
    "DirectorConfig",
    "DirectorResult",
    "EmergencyOutcome",
    "EmergencySummary",
    "EventRecord",
    "GameController",
    "GameLinkConfig",
    "GameLinkSnapshot",
    "GamePermitConfig",
    "GamePermitSnapshot",
    "GateDecision",
    "HostApp",
    "HostConfig",
    "HostGameLink",
    "HostGamePermit",
    "HostLlmManager",
    "HostMode",
    "HostPreflight",
    "HostStore",
    "HostTtsManager",
    "IntentRecord",
    "IntentRequest",
    "IntentScanner",
    "IntentSource",
    "IntentState",
    "Lease",
    "LeaseUpdate",
    "LlmStreamer",
    "LoudnessEnvelope",
    "MemoryConfig",
    "MiniMaxTtsClient",
    "MinimaxConfig",
    "MouthTracker",
    "ObsClient",
    "ObservedLore",
    "ObsConfig",
    "ObsError",
    "ObsRequestResult",
    "OpenAiPcmTtsClient",
    "PreflightItem",
    "PreflightReport",
    "PublicMemory",
    "PublicMemoryService",
    "RateLimit",
    "ResolvedTtsCandidate",
    "ResolvedTtsRoute",
    "RoutedDirectorLlm",
    "RoutedTtsClient",
    "SafetyConfig",
    "SafetyCore",
    "SafetyError",
    "SafetySnapshot",
    "Segmenter",
    "SlowDirector",
    "SpeechArbiter",
    "SpeechOutcome",
    "SpeechPriority",
    "SpeechRequest",
    "StageConfig",
    "StageEvent",
    "StageServer",
    "StartInfo",
    "StoreError",
    "StoryEpisode",
    "StoryJournalService",
    "TtsChunk",
    "TtsConfigError",
    "TtsConfigStore",
    "TtsError",
    "TtsHealthTracker",
    "TtsProtocolKind",
    "TtsProvider",
    "TtsRegistryConfig",
    "TtsRoute",
    "TtsSynthesizer",
    "TtsTestResult",
    "TtsVoiceProfile",
    "VoteSnapshot",
    "VtsClient",
    "VtsConfig",
    "VtsError",
    "VtsSnapshot",
    "WATCHDOG_ROLE",
    "WatchdogLink",
    "WordStamp",
    "build_messages",
    "checked_tts_endpoint",
    "default_tts_cred_target",
    "encode_audio_frame",
    "evaluate_tts_readiness",
    "fetch_custom_voices",
    "find_watchdog_executable",
    "heard_prefix",
    "looks_like_injection",
    "normalize_ballot",
    "obs_auth_string",
    "parse_game_directive",
    "payload_hash",
    "resolve_minimax_api_key",
    "resolve_obs_password",
    "resolve_tts_provider_key",
    "sanitize_name",
    "sanitize_text",
    "seed_tts_config",
    "speakable",
    "subtitle_starts",
    "test_tts_provider",
    "tts_api_base",
    "tts_provider_has_key",
]
