"""Host-owned registry, credential mutations and live routing for both agents."""

import time
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any, Literal, cast

import httpx2
from bellis_common import cred
from bellis_common.llm import (
    ALL_PROTOCOLS,
    ALL_SLOTS,
    DEFAULT_BASE_URLS,
    LlmConfigError,
    LlmConfigStore,
    LlmModelProfile,
    LlmProvider,
    LlmRegistryConfig,
    LlmRoutes,
    LlmSlot,
    ProviderTestResult,
    ResolvedRoute,
    RoutedLlmClient,
    RouteHealthTracker,
    SlotReadiness,
    SlotRoute,
    default_llm_config,
    default_provider_cred_target,
    evaluate_slot_readiness,
    fetch_provider_models,
    provider_has_api_key,
    test_provider_connection,
)
from bellis_common.secret_cli import SECRET_NAME_RE
from bellis_common.telemetry import JsonlTelemetry

from .director_llm import RoutedDirectorLlm
from .game_link import HostGameLink


class HostLlmManager:
    def __init__(
        self,
        store: LlmConfigStore | None = None,
        *,
        seed: LlmRegistryConfig | None = None,
        env: Mapping[str, str] | None = None,
        cred_reader: Callable[[str], str | None] | None = None,
        cred_writer: Callable[[str, str], None] | None = None,
        cred_deleter: Callable[[str], bool] | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        telemetry: JsonlTelemetry | None = None,
    ) -> None:
        self._store = store
        self._config = (
            store.load(lambda: seed or default_llm_config())
            if store
            else seed or default_llm_config()
        )
        self._env, self._transport = env, transport
        self._read = cred_reader or cred.read_secret_text
        self._write = cred_writer or cred.write_secret_text
        self._delete = cred_deleter or cred.delete_secret
        self.slow_client = RoutedLlmClient(
            self.resolve_slot("slow_director"),
            env=env,
            cred_reader=self._read,
            transport=transport,
            telemetry=telemetry,
        )
        self.slow_streamer = RoutedDirectorLlm(self.slow_client)
        self.game_link: HostGameLink | None = None
        self._fast_status: dict[str, object] | None = None
        self._received = 0.0

    @property
    def config(self) -> LlmRegistryConfig:
        return self._config

    def resolve_slot(self, slot: LlmSlot) -> ResolvedRoute:
        return self.config.resolve_slot(slot)

    def on_llm_status(self, status: dict[str, object] | None) -> None:
        self._fast_status = status
        self._received = time.monotonic()

    def _status(self, slot: LlmSlot) -> dict[str, Any]:
        if slot == "slow_director":
            return self.slow_client.status_snapshot()
        if self._fast_status is None:
            return RouteHealthTracker().snapshot(self.resolve_slot(slot))
        status = dict(self._fast_status)
        elapsed = time.monotonic() - self._received
        rows: list[dict[str, Any]] = []
        for row in cast(list[dict[str, Any]], status.get("candidates", [])):
            remaining = max(0.0, row["cooldown_remaining_s"] - elapsed)
            rows.append({**row, "cooldown_remaining_s": remaining, "in_cooldown": remaining > 0})
        status["candidates"] = rows
        active = status["active_ref"]
        status["degraded"] = (active is not None and active != status["primary_ref"]) or any(
            r["is_primary"] and r["in_cooldown"] for r in rows
        )
        return status

    def _has_key(self, provider: LlmProvider) -> bool:
        return provider_has_api_key(provider, env=self._env, cred_reader=self._read)

    def slot_readiness(self, slot: LlmSlot) -> SlotReadiness:
        rows = self._status(slot)["candidates"]
        cooldowns = {r["model_ref"]: r["cooldown_remaining_s"] for r in rows if r["in_cooldown"]}
        return evaluate_slot_readiness(
            self.config, slot, env=self._env, cred_reader=self._read, cooldowns=cooldowns
        )

    def status_summary(self) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for slot in ALL_SLOTS:
            status = self._status(slot)
            primary = self.config.routes.for_slot(slot).primary
            remaining = next(
                (
                    r["cooldown_remaining_s"]
                    for r in status["candidates"]
                    if r["model_ref"] == primary
                ),
                0.0,
            )
            synced = slot == "slow_director" or bool(
                self.game_link
                and self.game_link.connected
                and self.game_link.synced_route == self.resolve_slot(slot)
            )
            result[slot] = dict(
                primary_ref=primary,
                active_ref=status["active_ref"],
                degraded=status["degraded"],
                cooldown_remaining_s=remaining,
                cooldowns={
                    r["model_ref"]: r["cooldown_remaining_s"]
                    for r in status["candidates"]
                    if r["in_cooldown"]
                },
                synced=synced,
            )
        return result

    def console_snapshot(self) -> dict[str, Any]:
        cfg = self.config.to_dict()
        for row, provider in zip(cfg["providers"], self.config.providers, strict=True):
            row["has_api_key"] = provider.auth_mode != "none" and self._has_key(provider)
        return dict(
            **cfg,
            health={slot: self._status(slot) for slot in ALL_SLOTS},
            status=self.status_summary(),
            protocols=list(ALL_PROTOCOLS),
            default_base_urls=dict(DEFAULT_BASE_URLS),
        )

    def _install(self, config: LlmRegistryConfig) -> None:
        if self._store:
            self._store.save(config)
        self._config = config
        self.slow_client.update_route(self.resolve_slot("slow_director"))

    async def _push(self) -> None:
        if self.game_link and self.game_link.connected:
            await self.game_link.push_llm_route(self.resolve_slot("fast_vlm"))
            await self.game_link.push_llm_route(self.resolve_slot("slow_director"))

    def _provider(self, provider_id: str) -> LlmProvider:
        for provider in self.config.providers:
            if provider.id == provider_id:
                return provider
        raise LlmConfigError("unknown provider")

    async def save_provider(
        self,
        provider: LlmProvider,
        *,
        api_key: str | None = None,
        clear_api_key: bool = False,
        cred_target: str | None = None,
    ) -> None:
        managed = default_provider_cred_target(provider.id)
        key = (api_key or "").strip()
        if key and clear_api_key:
            raise LlmConfigError("conflicting key operations")
        providers = {p.id: p for p in self.config.providers}
        if original := providers.get(provider.id):
            provider = replace(
                provider,
                cred_targets=provider.cred_targets or original.cred_targets,
                api_key_env=provider.api_key_env or original.api_key_env,
            )
        target = cred_target or managed
        if (
            clear_api_key
            and not cred_target
            and managed not in provider.cred_targets
            and provider.cred_targets
        ):
            target = provider.cred_targets[0]
        if target != managed and not SECRET_NAME_RE.fullmatch(target):
            raise LlmConfigError("invalid credential target")
        if cred_target is not None or key or clear_api_key:
            # Validate the selected write/delete target before touching Credential Manager.
            provider = replace(
                provider, cred_targets=(target, *(t for t in provider.cred_targets if t != target))
            )
        providers[provider.id] = provider
        config = replace(self.config, providers=tuple(providers.values()))
        if key or clear_api_key:
            previous = self._read(target)
            if key:
                self._write(target, key)
            else:
                self._delete(target)
            try:
                self._install(config)
            except Exception:
                if previous is None:
                    self._delete(target)
                else:
                    self._write(target, previous)
                raise
        else:
            self._install(config)
        await self._push()

    def _remove_models(self, refs: set[str]) -> LlmRegistryConfig:
        routes = self.config.routes
        for slot in ALL_SLOTS:
            r = routes.for_slot(slot)
            if r.primary in refs:
                raise LlmConfigError("primary model is in use")
            routes = routes.with_slot(
                slot, replace(r, fallbacks=tuple(f for f in r.fallbacks if f not in refs))
            )
        return replace(
            self.config,
            models=tuple(m for m in self.config.models if m.id not in refs),
            routes=routes,
        )

    async def delete_provider(self, provider_id: str) -> None:
        self._provider(provider_id)
        config = self._remove_models(
            {m.id for m in self.config.models if m.provider_id == provider_id}
        )
        self._install(
            replace(config, providers=tuple(p for p in config.providers if p.id != provider_id))
        )
        await self._push()

    async def save_model(self, model: LlmModelProfile) -> None:
        models = {m.id: m for m in self.config.models}
        models[model.id] = model
        self._install(replace(self.config, models=tuple(models.values())))
        await self._push()

    async def add_models(self, models: tuple[LlmModelProfile, ...]) -> None:
        if models:
            self._install(replace(self.config, models=self.config.models + models))
            await self._push()

    async def delete_model(self, model_id: str) -> None:
        if not any(m.id == model_id for m in self.config.models):
            raise LlmConfigError("unknown model")
        self._install(self._remove_models({model_id}))
        await self._push()

    async def save_routes(
        self, *, slow_director: SlotRoute | None = None, fast_vlm: SlotRoute | None = None
    ) -> None:
        old = self.config.routes
        self._install(
            replace(
                self.config,
                routes=LlmRoutes(slow_director or old.slow_director, fast_vlm or old.fast_vlm),
            )
        )
        await self._push()

    async def reset_health(self, slot: LlmSlot | Literal["all"]) -> None:
        if slot not in (*ALL_SLOTS, "all"):
            raise LlmConfigError("invalid slot")
        if slot != "fast_vlm":
            self.slow_client.reset_health()
        if slot != "slow_director" and self.game_link and self.game_link.connected:
            await self.game_link.reset_game_llm_health()

    def _probe_provider(self, provider_id: str | None, draft: LlmProvider | None) -> LlmProvider:
        saved = self._provider(provider_id) if provider_id is not None else None
        if draft and saved:
            return replace(
                draft,
                cred_targets=saved.cred_targets,
                api_key_env=saved.api_key_env,
            )
        if provider := draft or saved:
            return provider
        raise LlmConfigError("provider required")

    async def test_provider(
        self,
        provider_id: str | None = None,
        *,
        draft: LlmProvider | None = None,
        api_key: str | None = None,
        model: str | None = None,
    ) -> ProviderTestResult:
        return await test_provider_connection(
            self._probe_provider(provider_id, draft),
            model=model,
            explicit_key=api_key,
            env=self._env,
            cred_reader=self._read,
            transport=self._transport,
        )

    async def fetch_models(
        self,
        provider_id: str | None = None,
        *,
        draft: LlmProvider | None = None,
        api_key: str | None = None,
    ) -> list[str]:
        return await fetch_provider_models(
            self._probe_provider(provider_id, draft),
            explicit_key=api_key,
            env=self._env,
            cred_reader=self._read,
            transport=self._transport,
        )

    async def close(self) -> None:
        await self.slow_client.close()
