"""A routed, JSON-only vision client with redacted errors and telemetry."""

import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from time import perf_counter
from typing import Self, cast

import httpx2
from bellis_common import cred
from bellis_common.llm import (
    LlmCallError,
    LlmCompletionResult,
    LlmConfigError,
    LlmMessage,
    ProtocolKind,
    ResolvedRoute,
    RoutedLlmClient,
    RouteHealthTracker,
    find_candidate_api_key,
    seed_llm_config,
)
from bellis_common.llm import LlmUsage as VlmUsage
from bellis_common.telemetry import JsonlTelemetry

from .frame import EncodedFrame
from .profile import ProfileError, VlmProfileConfig, checked_base_url, timeout_seconds


class VlmError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int | None = None,
        schema_issue: str | None = None,
    ) -> None:
        self.code = code
        self.status_code = status_code
        self.schema_issue = schema_issue
        super().__init__(message)


@dataclass(frozen=True, slots=True)
class VlmConfig:
    base_url: str
    model: str
    timeout_s: float = 30.0
    max_tokens: int = 4096
    reasoning_effort: str | None = "low"
    response_format_json: bool = True
    cred_targets: tuple[str, ...] = ("ark.bellis", "ark.bellis-game-runtime")
    api_key_env: str = "BELLIS_VLM_API_KEY"
    protocol: ProtocolKind = "openai_chat"

    def __post_init__(self) -> None:
        try:
            checked_base_url(self.base_url)
            timeout_seconds(self.timeout_s)
        except ProfileError:
            raise VlmError("invalid_config", "Invalid VLM URL or timeout") from None
        if type(self.model) is not str or not self.model.strip():
            raise VlmError("invalid_config", "Invalid VLM model")
        if type(self.max_tokens) is not int or self.max_tokens < 1:
            raise VlmError("invalid_config", "Invalid VLM token limit")

    def to_route(self) -> ResolvedRoute:
        try:
            return seed_llm_config(vlm=asdict(self)).resolve_slot("fast_vlm")
        except LlmConfigError:
            raise VlmError("invalid_config", "Invalid VLM configuration") from None

    @classmethod
    def from_profile(cls, profile_vlm: VlmProfileConfig) -> Self:
        return cls(
            profile_vlm.base_url,
            profile_vlm.model,
            timeout_s=profile_vlm.timeout_s,
            reasoning_effort=profile_vlm.reasoning_effort,
            cred_targets=profile_vlm.cred_targets,
        )


def resolve_vlm_api_key(
    config: VlmConfig,
    *,
    explicit_key: str | None = None,
    env: Mapping[str, str] | None = None,
    cred_reader: Callable[[str], str | None] | None = None,
) -> str:
    key = find_candidate_api_key(
        config.to_route().candidates[0],
        explicit_key=explicit_key,
        env=env,
        cred_reader=cred_reader or cred.read_secret_text,
    )
    if key is None:
        raise VlmError("missing_credentials", "No VLM credential found")
    return key


@dataclass(frozen=True, slots=True)
class VlmJsonResult:
    data: dict[str, object]
    raw_text: str
    model: str
    finish_reason: str | None
    dur_ms: float
    usage: VlmUsage | None


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate key")
    return obj


def _finite(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError("non-finite number")
    return value


_THINK_PREFIX = re.compile(r"^\s*<think>.*?</think>\s*", re.DOTALL | re.IGNORECASE)
_THINK_END = re.compile(r"</think>\s*", re.IGNORECASE)


def parse_strict_json_object(
    text: str,
    *,
    required_keys: frozenset[str] = frozenset(),
    allowed_keys: frozenset[str] | None = None,
) -> dict[str, object]:
    text = _THINK_PREFIX.sub("", text).strip()
    # Handle llama.cpp templates that pre-fill "<think>" in the prompt, leaving "... </think>".
    if not text.startswith(("{", "```")) and (end := _THINK_END.search(text)):
        text = text[end.end() :].strip()
    fence = re.fullmatch(r"```(?:json)?[ \t]*\r?\n(.*?)\r?\n```", text, re.DOTALL | re.IGNORECASE)
    try:
        obj: object = json.loads(
            fence[1] if fence else text,
            object_pairs_hook=_unique_object,
            parse_constant=_finite,
            parse_float=_finite,
        )
    except (ValueError, RecursionError):
        raise VlmError("invalid_json", "Invalid JSON response") from None
    if not isinstance(obj, dict):
        raise VlmError("schema_error", "Expected a JSON object", schema_issue="not_object")
    data = cast("dict[str, object]", obj)
    if required_keys - data.keys():
        raise VlmError(
            "schema_error", "Missing required response fields", schema_issue="missing_required"
        )
    if allowed_keys is not None and data.keys() - allowed_keys:
        raise VlmError("schema_error", "Unexpected response fields", schema_issue="unexpected_keys")
    return data


def _vlm_error(exc: LlmCallError) -> VlmError:
    messages = {
        "closed": "VLM client is closed",
        "timeout": "VLM request timed out",
        "missing_credentials": "No VLM credential found",
        "network_error": "VLM connection failed",
        "http_error": f"VLM HTTP request failed (status={exc.status_code})",
        "truncated": "Incomplete VLM response",
        "invalid_json": "Invalid VLM response envelope",
        "schema_error": "Malformed VLM completion",
        "invalid_config": "Invalid VLM configuration",
    }
    message = (
        "Invalid VLM token counts" if exc.schema_issue == "token_counts" else messages[exc.code]
    )
    return VlmError(exc.code, message, status_code=exc.status_code, schema_issue=exc.schema_issue)


def _deterministic_route(
    route: ResolvedRoute,
    *,
    max_tokens_cap: int | None = None,
    min_timeout_s: float | None = None,
) -> ResolvedRoute:
    """Apply fast_vlm temperature default and optional token/timeout bounds."""
    candidates = tuple(
        replace(
            c,
            model=replace(
                c.model,
                temperature=(
                    0.2
                    if route.slot == "fast_vlm" and c.model.temperature is None
                    else c.model.temperature
                ),
                max_tokens=(
                    min(c.model.max_tokens, max_tokens_cap)
                    if max_tokens_cap is not None
                    else c.model.max_tokens
                ),
                timeout_s=(
                    max(c.model.timeout_s, min_timeout_s)
                    if min_timeout_s is not None
                    else c.model.timeout_s
                ),
            ),
        )
        for c in route.candidates
    )
    return replace(route, candidates=candidates)


class VlmClient:
    def __init__(
        self,
        config: VlmConfig | ResolvedRoute,
        *,
        api_key: str | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        telemetry: JsonlTelemetry | None = None,
        env: Mapping[str, str] | None = None,
        cred_reader: Callable[[str], str | None] | None = None,
        health: RouteHealthTracker | None = None,
        on_status_change: Callable[[dict[str, object]], None] | None = None,
        max_tokens_cap: int | None = None,
        min_timeout_s: float | None = None,
    ) -> None:
        self._max_tokens_cap = max_tokens_cap
        self._min_timeout_s = min_timeout_s
        legacy = isinstance(config, VlmConfig)
        if isinstance(config, VlmConfig):
            resolve_vlm_api_key(config, explicit_key=api_key, env=env, cred_reader=cred_reader)
            route = _deterministic_route(
                config.to_route(), max_tokens_cap=max_tokens_cap, min_timeout_s=min_timeout_s
            )
        else:
            route = _deterministic_route(
                config, max_tokens_cap=max_tokens_cap, min_timeout_s=min_timeout_s
            )
        self._legacy_telemetry = telemetry if legacy else None
        self._client = RoutedLlmClient(
            route,
            explicit_key=api_key,
            env=env,
            health=health,
            cred_reader=cred_reader or cred.read_secret_text,
            transport=transport,
            telemetry=None if legacy else telemetry,
            on_status_change=on_status_change,
        )

    def update_route(self, route: ResolvedRoute) -> None:
        self._client.update_route(
            _deterministic_route(
                route, max_tokens_cap=self._max_tokens_cap, min_timeout_s=self._min_timeout_s
            )
        )

    def reset_health(self) -> None:
        self._client.reset_health()

    def status_snapshot(self) -> dict[str, object]:
        return self._client.status_snapshot()

    def set_status_callback(self, cb: Callable[[dict[str, object]], None] | None) -> None:
        self._client.set_status_callback(cb)

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_text: str,
        image: EncodedFrame,
        required_keys: frozenset[str] = frozenset(),
        allowed_keys: frozenset[str] | None = None,
        trace_id: str | None = None,
    ) -> VlmJsonResult:
        start = perf_counter()
        route = self._client.route
        attrs: dict[str, object] = (
            {"model": route.candidates[0].model.model} if route.candidates else {}
        )
        data: dict[str, object] = {}

        def validate(result: LlmCompletionResult) -> None:
            nonlocal data
            attrs["finish_reason"] = result.finish_reason
            if result.finish_reason not in (None, "stop"):
                raise LlmCallError("truncated")
            if usage := result.usage:
                attrs.update(
                    prompt_tokens=usage.prompt_tokens, completion_tokens=usage.completion_tokens
                )
            try:
                data = parse_strict_json_object(
                    result.text, required_keys=required_keys, allowed_keys=allowed_keys
                )
            except VlmError as exc:
                raise LlmCallError(
                    "invalid_json" if exc.code == "invalid_json" else "schema_error",
                    schema_issue=exc.schema_issue,
                ) from exc

        messages = [
            LlmMessage("system", system_prompt),
            LlmMessage("user", user_text, image.media_type, image.base64_data),
        ]
        ok = False
        try:
            result = await self._client.complete(
                messages, validator=validate, trace_id=trace_id, span_name="vlm.call"
            )
            ok = True
            return VlmJsonResult(
                data,
                result.text,
                result.model,
                result.finish_reason,
                (perf_counter() - start) * 1000,
                result.usage,
            )
        except LlmCallError as exc:
            attrs["error_code"] = exc.code
            if exc.schema_issue:
                attrs["schema_issue"] = exc.schema_issue
            if exc.status_code is not None:
                attrs["status_code"] = exc.status_code
            if isinstance(exc.__cause__, VlmError):
                raise exc.__cause__ from None
            raise _vlm_error(exc) from None
        finally:
            if self._legacy_telemetry:
                self._legacy_telemetry.record(
                    "vlm.call",
                    dur_ms=(perf_counter() - start) * 1000,
                    ok=ok,
                    trace_id=trace_id,
                    attrs=attrs,
                )

    async def close(self) -> None:
        await self._client.close()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()
