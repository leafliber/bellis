"""Validated registry and credential references shared by both agent processes."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
import tempfile
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from bellis_common.cred import DEFAULT_OBS_TARGET, CredError, read_secret_text
from bellis_common.secret_cli import MANAGED_TARGETS

type ProtocolKind = Literal["openai_chat", "openai_responses", "anthropic", "gemini"]
ALL_PROTOCOLS: tuple[ProtocolKind, ...] = ("openai_chat", "openai_responses", "anthropic", "gemini")
type AuthMode = Literal["cred", "none"]
type LlmSlot = Literal["slow_director", "fast_vlm"]
ALL_SLOTS: tuple[LlmSlot, ...] = ("slow_director", "fast_vlm")
DEFAULT_BASE_URLS: dict[ProtocolKind, str] = {
    "openai_chat": "https://api.openai.com/v1",
    "openai_responses": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com",
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
}
type CredReader = Callable[[str], str | None]
_PROVIDER = r"[a-z0-9][a-z0-9._-]{0,63}"
_MODEL = r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}"
_LAN = tuple(
    ipaddress.ip_network(n)
    for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10", "fc00::/7")
)


class LlmConfigError(ValueError):
    """Malformed registry or resolved route."""


def _check(valid: bool, field: str) -> None:
    if not valid:
        raise LlmConfigError(f"invalid {field}")


def _matches(value: object, pattern: str) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and value.isprintable()


def _number(value: object, low: float, high: float, *, integer: bool = False) -> bool:
    return (type(value) is int or (not integer and type(value) is float)) and low <= value <= high


def checked_llm_base_url(base_url: str, *, allow_lan_http: bool = True) -> str:
    _check(_text(base_url) and not re.search(r"[\s\\?#]", base_url), "endpoint")
    try:
        url = urlsplit(base_url)
        host = url.hostname or ""
        port = url.port
        ip = None
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            domain = host.removesuffix(".").encode("idna").decode("ascii")
            label = r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
            _check(
                len(domain) <= 253 and all(_matches(s, label) for s in domain.split(".")),
                "hostname",
            )
            # Windows also resolves historical numeric IPv4 spellings without DNS.
            try:
                numeric = ipaddress.IPv4Address(socket.inet_aton(domain))
            except OSError:
                pass
            else:
                _check(not numeric.is_link_local, "link-local endpoint")
        authority = r"\[[^\]]+\]" if isinstance(ip, ipaddress.IPv6Address) else r"[^@:%\[\]]+"
        _check("%" not in host and _matches(url.netloc, authority + r"(?::[0-9]+)?"), "authority")
        _check(port is None or 1 <= port <= 65535, "port")
    except (ValueError, UnicodeError):
        raise LlmConfigError("invalid endpoint") from None
    effective_ip = (ip.ipv4_mapped or ip) if isinstance(ip, ipaddress.IPv6Address) else ip
    _check(effective_ip is None or not effective_ip.is_link_local, "link-local endpoint")
    plain = host == "localhost" or (
        ip is not None and (ip.is_loopback or (allow_lan_http and any(ip in n for n in _LAN)))
    )
    _check(url.scheme == "https" or (url.scheme == "http" and plain), "endpoint scheme")
    return base_url.rstrip("/")


def default_provider_cred_target(provider_id: str) -> str:
    _check(_matches(provider_id, _PROVIDER), "provider id")
    return f"llm.{provider_id}.bellis"


@dataclass(frozen=True)
class LlmProvider:
    id: str
    name: str
    protocol: ProtocolKind
    base_url: str
    enabled: bool = True
    auth_mode: AuthMode = "cred"
    cred_targets: tuple[str, ...] = ()
    api_key_env: str = ""

    def __post_init__(self) -> None:
        _check(_matches(self.id, _PROVIDER) and _text(self.name), "provider")
        _check(
            self.protocol in ALL_PROTOCOLS and self.auth_mode in ("cred", "none"), "protocol/auth"
        )
        _check(type(self.enabled) is bool, "enabled")
        _check(type(self.cred_targets) is tuple and all(map(_text, self.cred_targets)), "targets")
        reserved = MANAGED_TARGETS | {DEFAULT_OBS_TARGET}
        _check(
            all(t.strip().casefold() not in reserved for t in self.cred_targets), "reserved target"
        )
        _check(_matches(self.api_key_env, r"(?:[A-Za-z_][A-Za-z0-9_]*)?"), "api_key_env")
        object.__setattr__(self, "base_url", checked_llm_base_url(self.base_url))


@dataclass(frozen=True)
class LlmModelProfile:
    id: str
    provider_id: str
    model: str
    display_name: str = ""
    enabled: bool = True
    supports_vision: bool = False
    response_format_json: bool = True
    reasoning_effort: str | None = None
    max_tokens: int = 2048
    temperature: float | None = None
    timeout_s: float = 30.0

    def __post_init__(self) -> None:
        _check(_matches(self.id, _MODEL) and _matches(self.provider_id, _PROVIDER), "model id")
        _check(_text(self.model) and (self.display_name == "" or _text(self.display_name)), "model")
        object.__setattr__(self, "display_name", self.display_name or self.model)
        _check(
            all(
                type(x) is bool
                for x in (self.enabled, self.supports_vision, self.response_format_json)
            ),
            "model flags",
        )
        _check(self.reasoning_effort in (None, "none", "low", "medium", "high"), "reasoning_effort")
        _check(_number(self.max_tokens, 1, 131072, integer=True), "max_tokens")
        _check(self.temperature is None or _number(self.temperature, 0, 2), "temperature")
        _check(_number(self.timeout_s, 1, 300), "timeout_s")


@dataclass(frozen=True)
class SlotRoute:
    primary: str | None = None
    fallbacks: tuple[str, ...] = ()
    cooldown_s: float = 60.0
    failure_threshold: int = 2

    def __post_init__(self) -> None:
        _check(self.primary is None or _matches(self.primary, _MODEL), "primary")
        _check(
            type(self.fallbacks) is tuple and all(_matches(x, _MODEL) for x in self.fallbacks),
            "fallbacks",
        )
        _check(
            self.primary not in self.fallbacks and len(set(self.fallbacks)) == len(self.fallbacks),
            "duplicate route reference",
        )
        _check(_number(self.cooldown_s, 5, 600), "cooldown_s")
        _check(_number(self.failure_threshold, 1, 10, integer=True), "failure_threshold")


@dataclass(frozen=True)
class LlmRoutes:
    slow_director: SlotRoute = SlotRoute()
    fast_vlm: SlotRoute = SlotRoute()

    def __post_init__(self) -> None:
        _check(all(type(r) is SlotRoute for r in (self.slow_director, self.fast_vlm)), "routes")

    def for_slot(self, slot: LlmSlot) -> SlotRoute:
        _check(slot in ALL_SLOTS, "slot")
        return self.slow_director if slot == "slow_director" else self.fast_vlm

    def with_slot(self, slot: LlmSlot, route: SlotRoute) -> LlmRoutes:
        _check(slot in ALL_SLOTS, "slot")
        return replace(self, **{slot: route})


def _obj(raw: object) -> dict[str, Any]:
    _check(isinstance(raw, dict), "object")
    return dict(cast("dict[str, Any]", raw))


def _array(raw: object) -> tuple[Any, ...]:
    _check(isinstance(raw, (list, tuple)), "array")
    return tuple(cast("list[Any] | tuple[Any, ...]", raw))


def _json_fields(fields: list[tuple[str, Any]]) -> dict[str, Any]:
    return {k: list(cast(tuple[Any, ...], v)) if isinstance(v, tuple) else v for k, v in fields}


def _build[T](cls: Callable[..., T], raw: object, **converters: Callable[[Any], Any]) -> T:
    fields = _obj(raw)
    for name, convert in converters.items():
        if name in fields:
            fields[name] = convert(fields[name])
    try:
        return cls(**fields)
    except TypeError:
        raise LlmConfigError("invalid configuration fields") from None


def _provider(raw: object) -> LlmProvider:
    return _build(LlmProvider, raw, cred_targets=_array)


def _route(raw: object) -> SlotRoute:
    return _build(SlotRoute, raw, fallbacks=_array)


@dataclass(frozen=True)
class ResolvedCandidate:
    provider: LlmProvider
    model: LlmModelProfile

    def __post_init__(self) -> None:
        _check(
            type(self.provider) is LlmProvider
            and type(self.model) is LlmModelProfile
            and self.model.provider_id == self.provider.id
            and self.model.enabled
            and self.provider.enabled,
            "candidate",
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self, dict_factory=_json_fields)

    @classmethod
    def from_dict(cls, raw: object) -> ResolvedCandidate:
        return _build(cls, raw, provider=_provider, model=lambda m: _build(LlmModelProfile, m))


@dataclass(frozen=True)
class ResolvedRoute:
    slot: LlmSlot
    primary_ref: str | None
    primary_issue: str | None
    candidates: tuple[ResolvedCandidate, ...]
    cooldown_s: float
    failure_threshold: int

    def __post_init__(self) -> None:
        _check(
            self.slot in ALL_SLOTS
            and self.primary_issue in (None, "unconfigured", "provider_disabled", "model_disabled"),
            "resolved slot",
        )
        _check(
            type(self.candidates) is tuple
            and all(type(c) is ResolvedCandidate for c in self.candidates),
            "candidates",
        )
        refs = tuple(c.model.id for c in self.candidates)
        primary_present = self.primary_ref is not None and self.primary_ref in refs
        _check(
            primary_present == (self.primary_issue is None)
            and (not primary_present or refs[0] == self.primary_ref)
            and (self.primary_ref is None) == (self.primary_issue == "unconfigured"),
            "resolved primary",
        )
        SlotRoute(
            self.primary_ref,
            refs[1:] if primary_present else refs,
            self.cooldown_s,
            self.failure_threshold,
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self, dict_factory=_json_fields)

    @classmethod
    def from_dict(cls, raw: object) -> ResolvedRoute:
        return _build(
            cls,
            raw,
            candidates=lambda cs: tuple(ResolvedCandidate.from_dict(c) for c in _array(cs)),
        )


@dataclass(frozen=True)
class LlmRegistryConfig:
    version: int = 1
    providers: tuple[LlmProvider, ...] = ()
    models: tuple[LlmModelProfile, ...] = ()
    routes: LlmRoutes = LlmRoutes()

    def __post_init__(self) -> None:
        _check(type(self.version) is int and self.version == 1, "version")
        _check(
            type(self.providers) is tuple and all(type(p) is LlmProvider for p in self.providers),
            "providers",
        )
        _check(
            type(self.models) is tuple and all(type(m) is LlmModelProfile for m in self.models),
            "models",
        )
        providers, models = {p.id for p in self.providers}, {m.id for m in self.models}
        _check(
            len(providers) == len(self.providers) and len(models) == len(self.models),
            "duplicate id",
        )
        _check(all(m.provider_id in providers for m in self.models), "provider reference")
        _check(type(self.routes) is LlmRoutes, "routes")
        for slot in ALL_SLOTS:
            r = self.routes.for_slot(slot)
            _check(
                (r.primary is None or r.primary in models) and set(r.fallbacks) <= models,
                "model reference",
            )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self, dict_factory=_json_fields)

    @classmethod
    def from_dict(cls, raw: object) -> LlmRegistryConfig:
        return _build(
            cls,
            raw,
            providers=lambda ps: tuple(_provider(p) for p in _array(ps)),
            models=lambda ms: tuple(_build(LlmModelProfile, m) for m in _array(ms)),
            routes=lambda rs: _build(LlmRoutes, rs, slow_director=_route, fast_vlm=_route),
        )

    def resolve_slot(self, slot: LlmSlot) -> ResolvedRoute:
        r = self.routes.for_slot(slot)
        models = {m.id: m for m in self.models}
        providers = {p.id: p for p in self.providers}
        candidates: list[ResolvedCandidate] = []
        issue = "unconfigured" if r.primary is None else None
        for ref in (r.primary, *r.fallbacks):
            if ref is None:
                continue
            m = models[ref]
            p = providers[m.provider_id]
            if m.enabled and p.enabled:
                candidates.append(ResolvedCandidate(p, m))
            elif ref == r.primary:
                issue = "model_disabled" if not m.enabled else "provider_disabled"
        return ResolvedRoute(
            slot, r.primary, issue, tuple(candidates), r.cooldown_s, r.failure_threshold
        )


def resolve_provider_api_key(
    provider: LlmProvider,
    explicit_key: str | None,
    env: Mapping[str, str] | None,
    cred_reader: CredReader | None,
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


def find_candidate_api_key(
    candidate: ResolvedCandidate,
    *,
    explicit_key: str | None = None,
    env: Mapping[str, str] | None = None,
    cred_reader: CredReader | None = None,
) -> str | None:
    return resolve_provider_api_key(candidate.provider, explicit_key, env, cred_reader)


def provider_has_api_key(
    provider: LlmProvider,
    *,
    env: Mapping[str, str] | None = None,
    cred_reader: CredReader | None = None,
) -> bool:
    return resolve_provider_api_key(provider, None, env, cred_reader) is not None


def default_llm_config() -> LlmRegistryConfig:
    provider = LlmProvider(
        "volces-ark",
        "Volces Ark",
        "openai_chat",
        "https://ark.cn-beijing.volces.com/api/plan/v3",
        cred_targets=("ark.bellis", "ark.bellis-game-runtime"),
        api_key_env="BELLIS_VLM_API_KEY",
    )
    model = LlmModelProfile(
        "volces-ark/deepseek-v4.1-flash",
        provider.id,
        "deepseek-v4.1-flash",
        supports_vision=True,
        reasoning_effort="low",
        temperature=0.7,
    )
    route = SlotRoute(primary=model.id)
    return LlmRegistryConfig(1, (provider,), (model,), LlmRoutes(route, route))


def seed_llm_config(
    *, director: Mapping[str, Any] | None = None, vlm: Mapping[str, Any] | None = None
) -> LlmRegistryConfig:
    """Import legacy settings while keeping provider and model references stable."""
    default = default_llm_config()
    providers: list[LlmProvider] = []
    models: list[LlmModelProfile] = []
    routes = LlmRoutes()
    for slot, settings in zip(ALL_SLOTS, (director, vlm), strict=True):
        if settings is None and providers:
            routes = routes.with_slot(slot, SlotRoute(models[0].id))
            continue
        fields = settings or {}
        if slot == "fast_vlm":
            fields = {"temperature": None, "max_tokens": 4096, **fields}
        source, profile = default.providers[0], default.models[0]
        provider_fields = ("base_url", "protocol", "cred_targets", "api_key_env")
        provider = replace(source, **{k: fields[k] for k in provider_fields if k in fields})
        if providers and provider != providers[0]:
            provider = replace(provider, id="game-vlm", name="Game VLM")
        if provider not in providers:
            providers.append(provider)
        model_fields = (
            "model",
            "max_tokens",
            "temperature",
            "reasoning_effort",
            "timeout_s",
            "response_format_json",
        )
        options = {k: fields[k] for k in model_fields if k in fields}
        model = replace(profile, provider_id=provider.id, display_name="", **options)
        if model != profile:
            model = replace(model, id=slot)
        if model not in models:
            models.append(model)
        routes = routes.with_slot(slot, SlotRoute(model.id))
    return LlmRegistryConfig(1, tuple(providers), tuple(models), routes)


class LlmConfigStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or Path(
            os.getenv("LOCALAPPDATA") or tempfile.gettempdir(), "Bellis/llm_config.json"
        )

    def exists(self) -> bool:
        return self.path.exists()

    def load(
        self, default_factory: Callable[[], LlmRegistryConfig] = default_llm_config
    ) -> LlmRegistryConfig:
        try:
            return LlmRegistryConfig.from_dict(json.loads(self.path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            return default_factory()
        except (json.JSONDecodeError, UnicodeError):
            raise LlmConfigError("invalid registry JSON") from None

    def save(self, config: LlmRegistryConfig) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=self.path.parent, mode="w", encoding="utf-8", newline="\n", delete=False
            ) as f:
                tmp = Path(f.name)
                json.dump(config.to_dict(), f, ensure_ascii=False, indent=2, allow_nan=False)
                f.write("\n")
            os.replace(tmp, self.path)
        finally:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
