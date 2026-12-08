"""Validated speech providers, voices, route and credential references."""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Literal, cast

from bellis_common.cred import DEFAULT_OBS_TARGET, CredError, read_secret_text
from bellis_common.llm import AuthMode, LlmConfigError, SlotReadiness, SlotRoute
from bellis_common.llm.config import checked_llm_base_url
from bellis_common.secret_cli import MANAGED_TARGETS

from .tts import MinimaxConfig

type TtsProtocolKind = Literal["minimax", "openai_pcm"]
type CredReader = Callable[[str], str | None]
ALL_TTS_PROTOCOLS: tuple[TtsProtocolKind, ...] = ("minimax", "openai_pcm")
DEFAULT_TTS_ENDPOINTS: dict[TtsProtocolKind, str] = {
    "minimax": MinimaxConfig().endpoint,
    "openai_pcm": "http://127.0.0.1:5081/v1",
}
_PROVIDER = r"[a-z0-9][a-z0-9._-]{0,63}"
_VOICE = r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}"


class TtsConfigError(ValueError):
    """Invalid speech registry or credential reference."""


def _check(ok: bool, field: str) -> None:
    if not ok:
        raise TtsConfigError(f"invalid {field}")


def _matches(value: object, pattern: str) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


def _typed_tuple(items: object, cls: type) -> bool:
    return type(items) is tuple and all(type(x) is cls for x in cast(tuple[object, ...], items))


def checked_tts_endpoint(protocol: TtsProtocolKind, endpoint: str) -> str:
    _check(protocol in ALL_TTS_PROTOCOLS and _text(endpoint), "endpoint")
    try:
        if protocol == "openai_pcm":
            return checked_llm_base_url(endpoint, allow_lan_http=True)
        scheme, sep, rest = endpoint.partition("://")
        _check(bool(sep) and scheme.lower() in ("ws", "wss"), "WebSocket endpoint")
        http_scheme = "https" if scheme.lower() == "wss" else "http"
        checked_llm_base_url(f"{http_scheme}://{rest}", allow_lan_http=True)
        return endpoint
    except LlmConfigError as exc:
        raise TtsConfigError(str(exc)) from None


def default_tts_cred_target(provider_id: str) -> str:
    _check(_matches(provider_id, _PROVIDER), "provider id")
    return f"tts.{provider_id}.bellis"


@dataclass(frozen=True)
class TtsProvider:
    id: str
    name: str
    protocol: TtsProtocolKind
    endpoint: str
    enabled: bool = True
    auth_mode: AuthMode = "cred"
    cred_targets: tuple[str, ...] = ()
    api_key_env: str = ""

    def __post_init__(self) -> None:
        _check(_matches(self.id, _PROVIDER) and _text(self.name), "provider")
        _check(type(self.enabled) is bool and self.auth_mode in ("cred", "none"), "provider flags")
        _check(_matches(self.api_key_env, r"(?:[A-Za-z_][A-Za-z0-9_]*)?"), "api_key_env")
        _check(type(self.cred_targets) is tuple and all(map(_text, self.cred_targets)), "targets")
        reserved = MANAGED_TARGETS | {DEFAULT_OBS_TARGET}
        _check(
            all(t.strip().casefold() not in reserved for t in self.cred_targets), "reserved target"
        )
        object.__setattr__(self, "endpoint", checked_tts_endpoint(self.protocol, self.endpoint))


@dataclass(frozen=True)
class TtsVoiceProfile:
    id: str
    provider_id: str
    model: str
    voice_id: str
    display_name: str = ""
    enabled: bool = True
    sample_rate: int = 24000
    speed: float = 1.0
    timeout_s: float = 15.0
    vol: float = 1.0
    pitch: int = 0
    emotion: str = ""
    language_boost: str = "Chinese"

    def __post_init__(self) -> None:
        _check(_matches(self.id, _VOICE) and _matches(self.provider_id, _PROVIDER), "voice id")
        _check(_text(self.model) and _text(self.voice_id), "model/voice")
        _check(type(self.enabled) is bool, "enabled")
        for label in (self.display_name, self.emotion, self.language_boost):
            _check(label == "" or _text(label), "voice text")
        object.__setattr__(self, "display_name", self.display_name or self.voice_id)
        _check(type(self.sample_rate) is int and 8000 <= self.sample_rate <= 96000, "sample_rate")
        _check(type(self.pitch) is int and -12 <= self.pitch <= 12, "pitch")
        bounds = ((self.speed, 0.5, 2), (self.vol, 0.1, 10), (self.timeout_s, 1, 120))
        for value, low, high in bounds:
            _check(type(value) in (int, float) and low <= value <= high, "synthesis parameter")


@dataclass(frozen=True)
class TtsRoute(SlotRoute):
    def __post_init__(self) -> None:
        try:
            super().__post_init__()
        except LlmConfigError as exc:
            raise TtsConfigError(str(exc)) from None


@dataclass(frozen=True)
class ResolvedTtsCandidate:
    provider: TtsProvider
    voice: TtsVoiceProfile

    def __post_init__(self) -> None:
        _check(
            type(self.provider) is TtsProvider
            and type(self.voice) is TtsVoiceProfile
            and self.voice.provider_id == self.provider.id
            and self.provider.enabled
            and self.voice.enabled,
            "candidate",
        )


@dataclass(frozen=True)
class ResolvedTtsRoute:
    primary_ref: str | None
    primary_issue: str | None
    candidates: tuple[ResolvedTtsCandidate, ...]
    cooldown_s: float
    failure_threshold: int

    def __post_init__(self) -> None:
        _check(_typed_tuple(self.candidates, ResolvedTtsCandidate), "candidates")
        refs = tuple(c.voice.id for c in self.candidates)
        present = self.primary_issue is None
        _check(
            self.primary_issue in (None, "unconfigured", "provider_disabled", "voice_disabled")
            and (self.primary_ref is None) == (self.primary_issue == "unconfigured")
            and (not present or bool(refs) and refs[0] == self.primary_ref),
            "resolved primary",
        )
        TtsRoute(
            self.primary_ref, refs[1:] if present else refs, self.cooldown_s, self.failure_threshold
        )


def _array(raw: object) -> tuple[Any, ...]:
    _check(isinstance(raw, (list, tuple)), "array")
    return tuple(cast("list[Any] | tuple[Any, ...]", raw))


def _build[T](cls: Callable[..., T], raw: object, **convert: Callable[[Any], Any]) -> T:
    _check(isinstance(raw, dict), "object")
    fields = dict(cast("dict[str, Any]", raw))
    for name, fn in convert.items():
        if name in fields:
            fields[name] = fn(fields[name])
    try:
        return cls(**fields)
    except TypeError:
        raise TtsConfigError("invalid registry fields") from None


@dataclass(frozen=True)
class TtsRegistryConfig:
    version: int = 1
    providers: tuple[TtsProvider, ...] = ()
    voices: tuple[TtsVoiceProfile, ...] = ()
    route: TtsRoute = TtsRoute()

    def __post_init__(self) -> None:
        _check(type(self.version) is int and self.version == 1, "version")
        _check(_typed_tuple(self.providers, TtsProvider), "providers")
        _check(_typed_tuple(self.voices, TtsVoiceProfile), "voices")
        providers, voices = {p.id for p in self.providers}, {v.id for v in self.voices}
        _check(
            len(providers) == len(self.providers) and len(voices) == len(self.voices),
            "duplicate id",
        )
        _check(all(v.provider_id in providers for v in self.voices), "provider reference")
        _check(
            type(self.route) is TtsRoute
            and (self.route.primary is None or self.route.primary in voices)
            and set(self.route.fallbacks) <= voices,
            "voice reference",
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(
            self,
            dict_factory=lambda fields: {
                k: list(cast(tuple[Any, ...], v)) if isinstance(v, tuple) else v for k, v in fields
            },
        )

    @classmethod
    def from_dict(cls, raw: object) -> TtsRegistryConfig:
        return _build(
            cls,
            raw,
            providers=lambda ps: tuple(
                _build(TtsProvider, p, cred_targets=_array) for p in _array(ps)
            ),
            voices=lambda vs: tuple(_build(TtsVoiceProfile, v) for v in _array(vs)),
            route=lambda r: _build(TtsRoute, r, fallbacks=_array),
        )

    def resolve_route(self) -> ResolvedTtsRoute:
        providers, voices = {p.id: p for p in self.providers}, {v.id: v for v in self.voices}
        r = self.route
        candidates: list[ResolvedTtsCandidate] = []
        issue = "unconfigured" if r.primary is None else None
        for ref in (r.primary, *r.fallbacks):
            if ref is None:
                continue
            voice = voices[ref]
            provider = providers[voice.provider_id]
            if voice.enabled and provider.enabled:
                candidates.append(ResolvedTtsCandidate(provider, voice))
            elif ref == r.primary:
                issue = "voice_disabled" if not voice.enabled else "provider_disabled"
        return ResolvedTtsRoute(
            r.primary, issue, tuple(candidates), r.cooldown_s, r.failure_threshold
        )


def resolve_tts_provider_key(
    provider: TtsProvider,
    explicit_key: str | None = None,
    env: Mapping[str, str] | None = None,
    cred_reader: CredReader | None = None,
) -> str | None:
    if provider.auth_mode == "none":
        return ""
    environ = os.environ if env is None else env
    for key in (explicit_key, environ.get(provider.api_key_env) if provider.api_key_env else None):
        if key and key.strip():
            return key.strip()
    for target in provider.cred_targets:
        try:
            key = (cred_reader or read_secret_text)(target)
        except CredError:
            continue
        if key and key.strip():
            return key.strip()
    return None


def tts_provider_has_key(
    provider: TtsProvider,
    *,
    env: Mapping[str, str] | None = None,
    cred_reader: CredReader | None = None,
) -> bool:
    return resolve_tts_provider_key(provider, env=env, cred_reader=cred_reader) is not None


def evaluate_tts_readiness(
    config: TtsRegistryConfig,
    *,
    env: Mapping[str, str] | None = None,
    cred_reader: CredReader | None = None,
    cooldowns: Mapping[str, float] | None = None,
) -> SlotReadiness:
    route = config.resolve_route()
    issue = route.primary_issue
    cooling: list[tuple[float, str]] = []
    for c in route.candidates:
        ref = c.voice.id
        # MiniMax's WebSocket handshake always requires a bearer credential.
        key = resolve_tts_provider_key(c.provider, env=env, cred_reader=cred_reader)
        if key is not None and (key or c.provider.protocol == "openai_pcm"):
            remaining = (cooldowns or {}).get(ref, 0)
            if remaining <= 0:
                return SlotReadiness(True, issue, ref, ref != route.primary_ref)
            cooling.append((remaining, ref))
            reason = "cooldown"
        else:
            reason = "missing_credentials"
        if ref == route.primary_ref:
            issue = reason
    if cooling:
        _, ref = min(cooling, key=lambda item: item[0])
        return SlotReadiness(True, issue, ref, ref != route.primary_ref)
    return SlotReadiness(False, issue, None, False)


def synthesis_settings(source: TtsVoiceProfile | MinimaxConfig) -> dict[str, Any]:
    fields = (
        "model",
        "voice_id",
        "sample_rate",
        "speed",
        "vol",
        "pitch",
        "emotion",
        "language_boost",
    )
    return {name: getattr(source, name) for name in fields}


def seed_tts_config(minimax: MinimaxConfig | None = None) -> TtsRegistryConfig:
    cfg = minimax or MinimaxConfig()
    p = TtsProvider(
        "minimax",
        "MiniMax",
        "minimax",
        cfg.endpoint,
        cred_targets=cfg.cred_targets,
        api_key_env=cfg.api_key_env,
    )
    v = TtsVoiceProfile("minimax/default", p.id, **synthesis_settings(cfg))
    return TtsRegistryConfig(1, (p,), (v,), TtsRoute(v.id))


class TtsConfigStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or Path(
            os.getenv("LOCALAPPDATA") or tempfile.gettempdir(), "Bellis/tts_config.json"
        )

    def exists(self) -> bool:
        return self.path.exists()

    def load(
        self, default_factory: Callable[[], TtsRegistryConfig] = seed_tts_config
    ) -> TtsRegistryConfig:
        try:
            return TtsRegistryConfig.from_dict(json.loads(self.path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return default_factory()
        except (UnicodeError, json.JSONDecodeError):
            raise TtsConfigError("invalid registry JSON") from None

    def save(self, config: TtsRegistryConfig) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self.path.parent, mode="w", encoding="utf-8", newline="\n", delete=False
            ) as stream:
                tmp = Path(stream.name)
                json.dump(config.to_dict(), stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.write("\n")
            os.replace(tmp, self.path)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
