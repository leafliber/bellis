"""Host speech routing, short-lived health and live registry updates."""

import asyncio
import time
from collections.abc import AsyncGenerator, Callable, Mapping
from contextlib import aclosing, asynccontextmanager
from dataclasses import replace
from functools import partial
from typing import Any, cast

import httpx2
from bellis_common import cred
from bellis_common.llm import SlotReadiness
from bellis_common.secret_cli import SECRET_NAME_RE
from bellis_common.telemetry import JsonlTelemetry
from websockets.exceptions import ConnectionClosed, InvalidStatus

from . import tts_config as registry
from . import tts_http
from .tts import MinimaxConfig, MiniMaxTtsClient, TtsChunk, TtsError
from .tts_config import ResolvedTtsCandidate, ResolvedTtsRoute, TtsProvider, TtsVoiceProfile


class TtsHealthTracker:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.failures: dict[str, int] = {}
        self.until: dict[str, float] = {}
        self.active_ref: str | None = None

    def clear(self, ref: str) -> None:
        self.failures.pop(ref, None)
        self.until.pop(ref, None)
        if self.active_ref == ref:
            self.active_ref = None

    def reset(self) -> None:
        self.failures.clear()
        self.until.clear()
        self.active_ref = None

    def order(
        self, route: ResolvedTtsRoute, has_key: Callable[[TtsProvider], bool] | None = None
    ) -> tuple[ResolvedTtsCandidate, ...]:
        now = self.clock()
        ready = tuple(c for c in route.candidates if self.until.get(c.voice.id, 0) <= now)
        if len(ready) == len(route.candidates) or (ready and has_key is None):
            return ready
        if has_key and any(has_key(c.provider) for c in ready):
            return ready
        return tuple(sorted(route.candidates, key=lambda c: self.until.get(c.voice.id, 0)))

    def failure(self, route: ResolvedTtsRoute, ref: str, error: TtsError) -> None:
        self.failures[ref] = self.failures.get(ref, 0) + 1
        cause = error.__context__
        network = isinstance(error, tts_http.TtsConnectionError) or isinstance(cause, OSError)
        immediate = (
            network or error.auth or error.rate_limited or isinstance(cause, ConnectionClosed)
        )
        if isinstance(cause, InvalidStatus):
            immediate = cause.response.status_code in (401, 403, 429)
        if immediate or self.failures[ref] >= route.failure_threshold:
            self.until[ref] = self.clock() + route.cooldown_s


type Client = tts_http.OpenAiPcmTtsClient | MiniMaxTtsClient


class RoutedTtsClient:
    def __init__(
        self,
        route: ResolvedTtsRoute,
        *,
        health: TtsHealthTracker | None = None,
        env: Mapping[str, str] | None = None,
        cred_reader: registry.CredReader | None = None,
        minimax: MinimaxConfig | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        telemetry: JsonlTelemetry | None = None,
    ):
        self.route, self.health = route, health or TtsHealthTracker()
        self._current = {c: c for c in route.candidates}
        self._key = partial(registry.resolve_tts_provider_key, env=env, cred_reader=cred_reader)
        self._make = partial(
            tts_http.make_tts_client, minimax=minimax, transport=transport, telemetry=telemetry
        )
        self._idle: dict[ResolvedTtsCandidate, tuple[str | None, Client]] = {}
        self._closing: set[asyncio.Task[None]] = set()
        self._closed = False

    @property
    def sample_rate(self) -> int:
        order = self.health.order(self.route)
        return order[0].voice.sample_rate if order else 24000

    def update_route(self, route: ResolvedTtsRoute, *, changed_provider: str | None = None) -> None:
        for c in self.route.candidates:
            if c not in route.candidates or c.provider.id == changed_provider:
                self.health.clear(c.voice.id)
                if idle := self._idle.pop(c, None):
                    task = asyncio.create_task(idle[1].close())
                    self._closing.add(task)
                    task.add_done_callback(self._closing.discard)
        self._current = {
            c: self._current.get(c, c) if c.provider.id != changed_provider else c
            for c in route.candidates
        }
        self.route = replace(route, candidates=tuple(self._current.values()))

    def reset_health(self) -> None:
        self.health.reset()

    def status_snapshot(self) -> dict[str, Any]:
        h, r = self.health, self.route
        now = h.clock()
        cooldowns = {ref: until - now for ref, until in h.until.items() if until > now}
        return dict(
            primary_ref=r.primary_ref,
            primary_issue=r.primary_issue,
            active_ref=h.active_ref,
            degraded=(h.active_ref is not None and h.active_ref != r.primary_ref)
            or r.primary_ref in cooldowns,
            cooldowns=cooldowns,
            cooldown_remaining_s=cooldowns.get(r.primary_ref or "", 0),
            consecutive_failures=dict(h.failures),
        )

    @asynccontextmanager
    async def _borrow(self, c: ResolvedTtsCandidate) -> AsyncGenerator[Client]:
        key = self._key(c.provider)
        idle = self._idle.pop(c, None)
        if idle and idle[0] == key:
            client = idle[1]
        else:
            if idle:
                await idle[1].close()
            client = self._make(c.provider, c.voice, key)
        try:
            yield client
        finally:
            if not self._closed and self._current.get(c) is c and c not in self._idle:
                self._idle[c] = key, client
            else:
                await client.close()

    async def synthesize(
        self, text: str, *, cancel: asyncio.Event | None = None
    ) -> AsyncGenerator[TtsChunk]:
        last = TtsError("no available TTS voice")
        if cancel and cancel.is_set():
            return

        def available(p: TtsProvider) -> bool:
            return (p.protocol == "openai_pcm" and p.auth_mode == "none") or bool(self._key(p))

        for c in self.health.order(self.route, available):
            if cancel and cancel.is_set():
                return
            if self._closed:
                raise TtsError("TTS client closed")
            emitted = False
            pending = None
            try:
                async with self._borrow(c) as client:
                    stream = cast(AsyncGenerator[TtsChunk], client.synthesize(text, cancel=cancel))
                    async with aclosing(stream):
                        async for chunk in stream:
                            if cancel and cancel.is_set():
                                return
                            if not emitted and not chunk.pcm:
                                pending = chunk.words or pending
                                continue
                            if pending and not chunk.words:
                                chunk = replace(chunk, words=pending)
                            pending = None
                            emitted = True
                            yield chunk
                if cancel and cancel.is_set():
                    return
                if not emitted:
                    raise TtsError("empty PCM stream")
            except TtsError as exc:
                if cancel and cancel.is_set():
                    return
                if self._current.get(c) is c:
                    self.health.failure(self.route, c.voice.id, exc)
                if emitted:
                    raise
                last = exc
            else:
                if self._current.get(c) is c:
                    self.health.clear(c.voice.id)
                    self.health.active_ref = c.voice.id
                return
        raise last

    async def close(self) -> None:
        self._closed = True
        idle, self._idle = self._idle, {}
        await asyncio.gather(*(client.close() for _, client in idle.values()), *self._closing)


class HostTtsManager:
    def __init__(
        self,
        store: registry.TtsConfigStore | None = None,
        *,
        seed: registry.TtsRegistryConfig | None = None,
        env: Mapping[str, str] | None = None,
        cred_reader: registry.CredReader | None = None,
        cred_writer: Callable[[str, str], None] | None = None,
        cred_deleter: Callable[[str], bool] | None = None,
        minimax: MinimaxConfig | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        telemetry: JsonlTelemetry | None = None,
    ):
        self._store = store
        initial = seed or registry.seed_tts_config(minimax)
        self._config = store.load(lambda: initial) if store else initial
        self._read = cred_reader or cred.read_secret_text
        self._write = cred_writer or cred.write_secret_text
        self._delete = cred_deleter or cred.delete_secret
        self._has_key = partial(registry.tts_provider_has_key, env=env, cred_reader=self._read)
        self._readiness = partial(registry.evaluate_tts_readiness, env=env, cred_reader=self._read)
        self._probe_voice = partial(
            tts_http.test_tts_provider, env=env, cred_reader=self._read, transport=transport
        )
        self._list = partial(
            tts_http.fetch_custom_voices, env=env, cred_reader=self._read, transport=transport
        )
        self.client = RoutedTtsClient(
            self.resolve_route(),
            env=env,
            cred_reader=self._read,
            minimax=minimax,
            transport=transport,
            telemetry=telemetry,
        )

    @property
    def config(self) -> registry.TtsRegistryConfig:
        return self._config

    def resolve_route(self) -> ResolvedTtsRoute:
        return self.config.resolve_route()

    def readiness(self) -> SlotReadiness:
        return self._readiness(self.config, cooldowns=self.status_summary()["cooldowns"])

    def status_summary(self) -> dict[str, Any]:
        return self.client.status_snapshot()

    def console_snapshot(self) -> dict[str, Any]:
        cfg = self.config.to_dict()
        for row, p in zip(cfg["providers"], self.config.providers, strict=True):
            row["has_api_key"] = p.auth_mode != "none" and self._has_key(p)
        cfg.update(
            status=self.status_summary(),
            protocols=list(registry.ALL_TTS_PROTOCOLS),
            default_endpoints=dict(registry.DEFAULT_TTS_ENDPOINTS),
        )
        return cfg

    def _install(
        self, cfg: registry.TtsRegistryConfig, changed_provider: str | None = None
    ) -> None:
        if self._store:
            self._store.save(cfg)
        self._config = cfg
        self.client.update_route(cfg.resolve_route(), changed_provider=changed_provider)

    def _provider(self, ref: str) -> TtsProvider:
        if provider := next((p for p in self.config.providers if p.id == ref), None):
            return provider
        raise registry.TtsConfigError("unknown provider")

    def _set_key(self, target: str, key: str | None) -> None:
        if key is None:
            self._delete(target)
        else:
            self._write(target, key)

    async def save_provider(
        self,
        provider: TtsProvider,
        *,
        api_key: str | None = None,
        clear_api_key: bool = False,
        cred_target: str | None = None,
    ) -> None:
        providers = {p.id: p for p in self.config.providers}
        if original := providers.get(provider.id):
            provider = replace(
                provider,
                cred_targets=provider.cred_targets or original.cred_targets,
                api_key_env=provider.api_key_env or original.api_key_env,
            )
        key = (api_key or "").strip()
        if key and clear_api_key:
            raise registry.TtsConfigError("conflicting key operations")
        managed = registry.default_tts_cred_target(provider.id)
        target = cred_target if cred_target is not None else managed
        targets = provider.cred_targets
        if clear_api_key and cred_target is None and targets and managed not in targets:
            target = targets[0]
        if target != managed and not SECRET_NAME_RE.fullmatch(target):
            raise registry.TtsConfigError("invalid credential target")
        if cred_target is not None or key or clear_api_key:
            targets = (target, *(t for t in provider.cred_targets if t != target))
            provider = replace(provider, cred_targets=targets)
        providers[provider.id] = provider
        cfg = replace(self.config, providers=tuple(providers.values()))
        if not key and not clear_api_key:
            self._install(cfg)
            return
        previous = self._read(target)
        self._set_key(target, key or None)
        try:
            self._install(cfg, provider.id)
        except Exception:
            self._set_key(target, previous)
            raise

    def _remove(self, refs: set[str]) -> registry.TtsRegistryConfig:
        route = self.config.route
        if route.primary in refs:
            raise registry.TtsConfigError("primary voice is in use")
        return replace(
            self.config,
            voices=tuple(v for v in self.config.voices if v.id not in refs),
            route=replace(route, fallbacks=tuple(f for f in route.fallbacks if f not in refs)),
        )

    async def delete_provider(self, provider_id: str) -> None:
        provider = self._provider(provider_id)
        cfg = self._remove({v.id for v in self.config.voices if v.provider_id == provider_id})
        self._install(replace(cfg, providers=tuple(p for p in cfg.providers if p != provider)))

    async def save_voice(self, voice: TtsVoiceProfile) -> None:
        voices = {v.id: v for v in self.config.voices}
        voices[voice.id] = voice
        self._install(replace(self.config, voices=tuple(voices.values())))

    async def add_voices(self, voices: tuple[TtsVoiceProfile, ...]) -> None:
        self._install(replace(self.config, voices=self.config.voices + tuple(voices)))

    async def delete_voice(self, voice_id: str) -> None:
        if not any(v.id == voice_id for v in self.config.voices):
            raise registry.TtsConfigError("unknown voice")
        self._install(self._remove({voice_id}))

    async def save_route(self, route: registry.TtsRoute) -> None:
        self._install(replace(self.config, route=route))

    async def reset_health(self) -> None:
        self.client.reset_health()

    def _probe(self, provider_id: str | None, draft: TtsProvider | None) -> TtsProvider:
        saved = self._provider(provider_id) if provider_id is not None else None
        if draft and saved:
            return replace(draft, cred_targets=saved.cred_targets, api_key_env=saved.api_key_env)
        if provider := draft or saved:
            return provider
        raise registry.TtsConfigError("provider required")

    async def test_provider(
        self,
        provider_id: str | None = None,
        *,
        draft: TtsProvider | None = None,
        api_key: str | None = None,
        voice: TtsVoiceProfile | None = None,
    ) -> tts_http.TtsTestResult:
        provider = self._probe(provider_id, draft)
        return await self._probe_voice(provider, voice=voice, explicit_key=api_key)

    async def fetch_voices(
        self,
        provider_id: str | None = None,
        *,
        draft: TtsProvider | None = None,
        api_key: str | None = None,
    ) -> list[tts_http.CustomVoice]:
        return await self._list(self._probe(provider_id, draft), explicit_key=api_key)

    async def close(self) -> None:
        await self.client.close()
