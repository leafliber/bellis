"""Fallback routing with per-model health and monotonic cooldowns."""

import asyncio
import time
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import aclosing, suppress
from dataclasses import asdict, dataclass

import httpx2

from bellis_common.telemetry import JsonlTelemetry, new_trace_id

from .config import (
    CredReader,
    LlmRegistryConfig,
    LlmSlot,
    ResolvedCandidate,
    ResolvedRoute,
    provider_has_api_key,
)
from .protocols import LlmCallError, LlmCompletionResult, LlmMessage, LlmProtocolClient


@dataclass(frozen=True)
class SlotReadiness:
    ready: bool
    primary_issue: str | None
    available_ref: str | None
    degraded: bool


def evaluate_slot_readiness(
    config: LlmRegistryConfig,
    slot: LlmSlot,
    *,
    env: Mapping[str, str] | None = None,
    cred_reader: CredReader | None = None,
    cooldowns: Mapping[str, float] | None = None,
) -> SlotReadiness:
    route = config.resolve_slot(slot)
    issue = route.primary_issue
    cooling: list[tuple[float, str]] = []
    for c in route.candidates:
        ref = c.model.id
        if slot == "fast_vlm" and not c.model.supports_vision:
            unavailable = "vision_unsupported"
        elif not provider_has_api_key(c.provider, env=env, cred_reader=cred_reader):
            unavailable = "missing_credentials"
        else:
            remaining = cooldowns.get(ref, 0.0) if cooldowns else 0.0
            if remaining <= 0:
                return SlotReadiness(True, issue, ref, ref != route.primary_ref)
            unavailable = "cooldown"
            cooling.append((remaining, ref))
        if ref == route.primary_ref:
            issue = unavailable
    if cooling:
        _, ref = min(cooling, key=lambda pair: pair[0])
        return SlotReadiness(True, issue, ref, ref != route.primary_ref)
    return SlotReadiness(False, issue, None, False)


@dataclass
class _Health:
    consecutive_failures: int = 0
    cooldown_until: float = 0
    last_error_code: str | None = None
    last_status_code: int | None = None
    last_success_at: float | None = None


class RouteHealthTracker:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._states: dict[str, _Health] = {}
        self._active: dict[LlmSlot, str] = {}

    def reset(self) -> None:
        self._states.clear()
        self._active.clear()

    def update_route(self, old: ResolvedRoute, new: ResolvedRoute) -> None:
        previous = {c.model.id: c for c in old.candidates}
        current = {c.model.id: c for c in new.candidates}
        for ref in previous:
            if previous[ref] != current.get(ref):
                self._states.pop(ref, None)
                for slot, active in tuple(self._active.items()):
                    if active == ref:
                        del self._active[slot]
        if new.slot != old.slot:
            self._active.pop(old.slot, None)

    def _until(self, ref: str) -> float:
        state = self._states.get(ref)
        return state.cooldown_until if state else 0.0

    def order(self, route: ResolvedRoute) -> tuple[ResolvedCandidate, ...]:
        now = self._clock()
        ready = tuple(c for c in route.candidates if self._until(c.model.id) <= now)
        return ready or tuple(sorted(route.candidates, key=lambda c: self._until(c.model.id)))

    def failure(self, route: ResolvedRoute, ref: str, error: LlmCallError) -> None:
        state = self._states.setdefault(ref, _Health())
        state.consecutive_failures += 1
        state.last_error_code = error.code
        state.last_status_code = error.status_code
        immediate = error.code in ("missing_credentials", "network_error") or (
            error.code == "http_error" and error.status_code in (401, 403, 404, 429, 502, 503, 504)
        )
        if immediate or state.consecutive_failures >= route.failure_threshold:
            state.cooldown_until = self._clock() + route.cooldown_s

    def success(self, route: ResolvedRoute, ref: str) -> None:
        self._states[ref] = _Health(last_success_at=self._clock())
        self._active[route.slot] = ref

    def snapshot(self, route: ResolvedRoute) -> dict[str, object]:
        now = self._clock()
        active = self._active.get(route.slot)
        candidates: list[dict[str, object]] = []
        for c in route.candidates:
            state = self._states.get(c.model.id, _Health())
            candidates.append(
                {
                    "model_ref": c.model.id,
                    "provider_id": c.provider.id,
                    "provider_name": c.provider.name,
                    "model": c.model.model,
                    "display_name": c.model.display_name,
                    "protocol": c.provider.protocol,
                    "is_primary": c.model.id == route.primary_ref,
                    "in_cooldown": state.cooldown_until > now,
                    **asdict(state),
                    "cooldown_remaining_s": max(0.0, state.cooldown_until - now),
                }
            )
        degraded = (active is not None and active != route.primary_ref) or (
            route.primary_ref is not None and self._until(route.primary_ref) > now
        )
        return {
            "slot": route.slot,
            "primary_ref": route.primary_ref,
            "active_ref": active,
            "primary_issue": route.primary_issue,
            "cooldown_s": route.cooldown_s,
            "failure_threshold": route.failure_threshold,
            "degraded": degraded,
            "candidates": candidates,
        }


class RoutedLlmClient:
    def __init__(
        self,
        route: ResolvedRoute,
        *,
        explicit_key: str | None = None,
        on_status_change: Callable[[dict[str, object]], None] | None = None,
        health: RouteHealthTracker | None = None,
        env: Mapping[str, str] | None = None,
        cred_reader: CredReader | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        telemetry: JsonlTelemetry | None = None,
    ) -> None:
        self._route = route
        self._health = health or RouteHealthTracker()
        self._protocols = LlmProtocolClient(
            explicit_key=explicit_key, env=env, cred_reader=cred_reader, transport=transport
        )
        self._telemetry = telemetry
        self._closed = False
        self._on_status_change = on_status_change

    @property
    def route(self) -> ResolvedRoute:
        return self._route

    def set_status_callback(self, cb: Callable[[dict[str, object]], None] | None) -> None:
        self._on_status_change = cb

    def _notify(self) -> None:
        if self._on_status_change:
            with suppress(Exception):
                self._on_status_change(self.status_snapshot())

    def update_route(self, route: ResolvedRoute) -> None:
        self._health.update_route(self._route, route)
        self._route = route
        self._notify()

    def reset_health(self) -> None:
        self._health.reset()
        self._notify()

    def status_snapshot(self) -> dict[str, object]:
        return self._health.snapshot(self._route)

    def _order(self, route: ResolvedRoute) -> tuple[ResolvedCandidate, ...]:
        if self._closed:
            raise LlmCallError("closed")
        if not route.candidates:
            raise LlmCallError("invalid_config")
        return self._health.order(route)

    def _record(
        self,
        route: ResolvedRoute,
        candidate: ResolvedCandidate,
        attempt: int,
        start: float,
        trace_id: str,
        span: str,
        *,
        error: LlmCallError | None = None,
        result: LlmCompletionResult | None = None,
    ) -> None:
        ref = candidate.model.id
        # An older in-flight call must not repopulate a replaced candidate's health.
        if route.slot == self._route.slot and candidate in self._route.candidates:
            if error is None:
                self._health.success(route, ref)
                self._notify()
            elif error.retryable:
                self._health.failure(self._route, ref, error)
                self._notify()
        if self._telemetry is None:
            return
        attrs: dict[str, object] = {
            "provider_id": candidate.provider.id,
            "model": candidate.model.model,
            "model_ref": ref,
            "protocol": candidate.provider.protocol,
            "attempt": attempt,
            "is_fallback": ref != route.primary_ref,
        }
        if ref != route.primary_ref:
            attrs["fallback_from"] = route.primary_ref
        if error is not None:
            attrs["error_code"] = error.code
            if error.status_code is not None:
                attrs["status_code"] = error.status_code
            if error.schema_issue is not None:
                attrs["schema_issue"] = error.schema_issue
        elif result is not None:
            attrs["finish_reason"] = result.finish_reason
            if result.usage is not None:
                attrs.update(asdict(result.usage))
        self._telemetry.record(
            span,
            trace_id=trace_id,
            dur_ms=(time.perf_counter() - start) * 1000,
            ok=error is None,
            attrs=attrs,
        )

    async def complete(
        self,
        messages: Sequence[LlmMessage],
        *,
        validator: Callable[[LlmCompletionResult], object] | None = None,
        trace_id: str | None = None,
        span_name: str = "llm.call",
    ) -> LlmCompletionResult:
        route = self._route
        tid = trace_id or new_trace_id()
        last = LlmCallError("invalid_config")
        for attempt, c in enumerate(self._order(route), 1):
            start = time.perf_counter()
            try:
                result = await self._protocols.complete(c, messages)
                if validator is not None:
                    validator(result)
            except LlmCallError as exc:
                self._record(route, c, attempt, start, tid, span_name, error=exc)
                if exc.code in ("closed", "cancelled"):
                    raise
                last = exc
            else:
                self._record(route, c, attempt, start, tid, span_name, result=result)
                return result
        raise last

    async def stream_chat(
        self,
        messages: Sequence[LlmMessage],
        *,
        cancel: asyncio.Event | None = None,
        trace_id: str | None = None,
    ) -> AsyncGenerator[str]:
        route = self._route
        tid = trace_id or new_trace_id()
        if cancel is not None and cancel.is_set():
            return
        last = LlmCallError("invalid_config")
        for attempt, c in enumerate(self._order(route), 1):
            if cancel is not None and cancel.is_set():
                return
            start = time.perf_counter()
            emitted = False
            try:
                async with aclosing(
                    self._protocols.stream_chat(c, messages, cancel=cancel)
                ) as stream:
                    async for part in stream:
                        emitted = True
                        yield part
                if not emitted:
                    raise LlmCallError("schema_error", schema_issue="empty_stream")
            except LlmCallError as exc:
                error = LlmCallError("cancelled") if cancel is not None and cancel.is_set() else exc
                self._record(route, c, attempt, start, tid, "llm.stream", error=error)
                if error.code == "cancelled":
                    return
                if emitted or error.code == "closed":
                    raise
                last = error
            else:
                self._record(route, c, attempt, start, tid, "llm.stream")
                return
        raise last

    async def close(self) -> None:
        self._closed = True
        await self._protocols.close()
