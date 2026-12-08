"""Host configuration, composition and lifetime."""

import asyncio
import logging
import os
import tempfile
import tomllib
from contextlib import AsyncExitStack
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Self

import httpx2
from bellis_common.agent_events import FastEvent, HighlightObserved
from bellis_common.llm import LlmConfigStore, seed_llm_config
from bellis_common.telemetry import JsonlTelemetry

from . import watchdog
from .audience import AudienceHub
from .bilibili import BilibiliConfig, BilibiliDanmakuClient
from .bilibili_proto import BilibiliDanmaku
from .console import ConsoleConfig, ConsoleServer
from .director import DirectorConfig, LlmStreamer, SlowDirector
from .game_control import GameController
from .game_knowledge import GameKnowledgeService
from .game_link import GameLinkConfig, HostGameLink
from .game_permit import GamePermitConfig, HostGamePermit
from .llm_manager import HostLlmManager
from .memory import MemoryConfig, PublicMemoryService
from .narrative import StoryJournalService
from .obs import ObsClient, ObsConfig, ObsError
from .preflight import HostPreflight
from .safety import EmergencySummary, HostMode, LeaseUpdate, SafetyConfig, SafetyCore
from .speech import SpeechArbiter, TtsSynthesizer
from .stage import StageConfig, StageServer
from .store import HostStore
from .tts import MinimaxConfig
from .tts_config import TtsConfigStore, seed_tts_config
from .tts_manager import HostTtsManager
from .vts import VtsClient, VtsConfig


@dataclass(frozen=True)
class HostConfig:
    db_path: Path = field(
        default_factory=lambda: Path(
            os.getenv("LOCALAPPDATA") or tempfile.gettempdir(), "Bellis/host.sqlite3"
        )
    )
    telemetry_path: Path | None = None
    obs: ObsConfig = ObsConfig()
    enable_obs: bool = True
    stage: StageConfig = StageConfig(port=18765)
    console: ConsoleConfig = ConsoleConfig(port=18766)
    tts: MinimaxConfig = MinimaxConfig()
    director: DirectorConfig = DirectorConfig()
    watchdog_heartbeat_s: float = 0.25
    watchdog_timeout_ms: int = 1000
    enable_watchdog: bool = True
    permit: GamePermitConfig = GamePermitConfig()
    game_link: GameLinkConfig = GameLinkConfig()
    llm_config_path: Path | None = None
    tts_config_path: Path | None = None
    memory: MemoryConfig = MemoryConfig()
    bilibili: BilibiliConfig = BilibiliConfig()
    vts: VtsConfig = VtsConfig()
    reset_memory_on_start: bool = False
    reset_knowledge_on_start: bool = False

    def registry_path(self, explicit: Path | None, filename: str) -> Path | None:
        return explicit or (
            self.db_path.parent / filename if str(self.db_path) != ":memory:" else None
        )

    @classmethod
    def from_toml(
        cls,
        path: Path,
        *,
        default_permit_cred: str | None = None,
        default_link_cred: str | None = None,
    ) -> Self:
        with path.open("rb") as stream:
            values = tomllib.load(stream)
        defaults = cls()
        targets = (("permit", default_permit_cred), ("game_link", default_link_cred))
        for section, fallback in targets:
            options = values.pop(section, {})
            target = options.pop("cred_target", fallback)
            values[section] = replace(
                getattr(defaults, section), cred_target=None if target == "" else target, **options
            )
        for key in ("db_path", "telemetry_path", "llm_config_path", "tts_config_path"):
            if key in values:
                values[key] = path.parent / values[key]
        if "vts" in values:
            options = values["vts"]
            if isinstance(options.get("expressions"), dict):
                options["expressions"] = tuple(options["expressions"].items())
            values["vts"] = replace(defaults.vts, **options)
        for key in ("obs", "stage", "console", "tts", "director", "memory", "bilibili"):
            if key in values:
                options = values[key]
                if "static_dir" in options:
                    options["static_dir"] = path.parent / options["static_dir"]
                if "cred_targets" in options:
                    options["cred_targets"] = tuple(options["cred_targets"])
                values[key] = replace(getattr(defaults, key), **options)
        cfg = cls(**values)
        switches = (
            cfg.enable_obs,
            cfg.enable_watchdog,
            cfg.obs.stop_stream,
            cfg.bilibili.enabled,
            cfg.vts.enabled,
            cfg.reset_memory_on_start,
            cfg.reset_knowledge_on_start,
        )
        if any(type(value) is not bool for value in switches):
            raise ValueError("Host and OBS switches require TOML booleans")
        return cfg


@dataclass(frozen=True)
class StartInfo:
    console_login_url: str
    stage_url: str
    console_port: int
    stage_port: int


# EmergencySummary carries the free-form reason. Preserve the actual source
# through the synchronous safety notification, including calls on other threads.
_source = ContextVar("emergency_source", default="host")


class _HostSafety(SafetyCore):
    def trigger_emergency(self, reason: str, *, source: str = "operator") -> EmergencySummary:
        token = _source.set(source)
        try:
            return super().trigger_emergency(reason, source=source)
        finally:
            _source.reset(token)


class HostApp:
    def __init__(
        self,
        config: HostConfig,
        *,
        tts: TtsSynthesizer | None = None,
        llm: LlmStreamer | None = None,
        bilibili_transport: httpx2.AsyncBaseTransport | None = None,
    ):
        self.config, self._stack = config, AsyncExitStack()
        self._tts, self._llm = tts, llm
        self._bilibili_transport = bilibili_transport
        self._lock = asyncio.Lock()
        self._info: StartInfo | None = None
        self._closed = False
        self._emergency: asyncio.Task[None] | None = None
        self._refresh: asyncio.Task[object] | None = None
        self._obs_seen = False
        self._background: set[asyncio.Task[None]] = set()

    def _wire(self) -> None:
        cfg, stack = self.config, self._stack
        self.store = stack.enter_context(HostStore(cfg.db_path))
        if cfg.reset_memory_on_start or cfg.reset_knowledge_on_start:
            self.store.clear_memories(
                clear_knowledge=cfg.reset_knowledge_on_start, source="startup"
            )
        telemetry = (
            stack.enter_context(JsonlTelemetry(cfg.telemetry_path)) if cfg.telemetry_path else None
        )
        ttls = {**SafetyConfig().lease_ttl_s, "game.input": cfg.permit.lease_ttl_s}
        self.safety = _HostSafety(
            self.store, config=SafetyConfig(lease_ttl_s=ttls), telemetry=telemetry
        )
        stack.callback(self.safety.close)
        self.watchdog = None
        if cfg.enable_watchdog:
            self.watchdog = watchdog.WatchdogLink(
                self.safety,
                credentials=watchdog.credentials_from_env(),
                heartbeat_interval_s=cfg.watchdog_heartbeat_s,
            )
            stack.push_async_callback(self.watchdog.close, planned=True)
        self.obs = None
        if cfg.enable_obs:
            self.obs = ObsClient(
                cfg.obs,
                auto_reconnect=True,
                on_connection=self._on_obs_connection,
                on_external_emergency=self.safety.reconcile_obs_external,
            )
            stack.push_async_callback(self.obs.close)
            loop = asyncio.get_running_loop()

            def emergency(_: EmergencySummary) -> None:
                if not self._closed and _source.get() not in {"watchdog", "obs"}:
                    loop.call_soon_threadsafe(self._schedule_emergency)

            stack.callback(self.safety.on_emergency(emergency))
        path = cfg.registry_path(cfg.tts_config_path, "tts_config.json")
        self.tts_manager = HostTtsManager(
            TtsConfigStore(path) if path else None,
            seed=seed_tts_config(cfg.tts),
            minimax=cfg.tts,
            telemetry=telemetry,
        )
        stack.push_async_callback(self.tts_manager.close)
        voice = self.tts_manager.client if self._tts is None else self._tts
        if close := getattr(self._tts, "close", None):
            stack.push_async_callback(close)
        self.stage = StageServer(self.safety, cfg.stage, on_reauth_needed=self._reauth)
        stack.push_async_callback(self.stage.close)
        self.speech = SpeechArbiter(self.safety, self.store, self.stage, voice, telemetry=telemetry)
        stack.push_async_callback(self.speech.close)
        self.vts: VtsClient | None = None
        if cfg.vts.enabled:
            self.vts = vts = VtsClient(
                cfg.vts,
                envelope_lookup=self.speech.envelope,
                presentation_delay_ms=cfg.stage.presentation_delay_ms,
                telemetry=telemetry,
            )
            stack.push_async_callback(vts.close)
            stack.callback(self.stage.on_event(vts.on_stage_event))
            stack.callback(
                self.safety.on_emergency(lambda _: vts.force_close_mouth(reset_expression=True))
            )

            def close_on_revoke(change: LeaseUpdate) -> None:
                if change.resource == "stage.audio" and change.lease is None:
                    vts.force_close_mouth()

            stack.callback(self.safety.on_lease_update(close_on_revoke))
        self.memory = PublicMemoryService(self.store, cfg.memory)
        self.game_knowledge = GameKnowledgeService(self.store)
        self.story_journal = StoryJournalService(self.store)
        self.audience = AudienceHub(self.safety, self.store)
        path = cfg.registry_path(cfg.llm_config_path, "llm_config.json")
        self.llm_manager = HostLlmManager(
            LlmConfigStore(path) if path else None,
            seed=seed_llm_config(director=asdict(cfg.director)),
            telemetry=telemetry,
        )
        stack.push_async_callback(self.llm_manager.close)
        model = self._llm if self._llm is not None else self.llm_manager.slow_streamer
        self.game_permit = HostGamePermit(
            self.safety, cfg.permit, on_auto_resumed=self._on_permit_auto_resumed
        )
        stack.push_async_callback(self.game_permit.close)
        self.game_link = HostGameLink(
            cfg.game_link,
            on_event=self._on_game_event,
            on_llm_status=self.llm_manager.on_llm_status,
            fast_route_provider=partial(self.llm_manager.resolve_slot, "fast_vlm"),
            advisor_route_provider=partial(self.llm_manager.resolve_slot, "slow_director"),
        )
        self.llm_manager.game_link = self.game_link
        stack.push_async_callback(self.game_link.close)
        self.game = GameController(
            self.safety,
            self.store,
            self.game_link,
            permit_armed=lambda: self.game_permit.armed,
            telemetry=telemetry,
            knowledge=self.game_knowledge,
            story_journal=self.story_journal,
        )
        stack.push_async_callback(self.game.close)
        self.director = SlowDirector(
            self.safety,
            self.audience,
            self.speech,
            model,
            config=cfg.director,
            game=self.game,
            memory=self.memory,
            vts=self.vts,
            telemetry=telemetry,
        )
        stack.push_async_callback(self.director.close)
        self.bilibili = None
        if cfg.bilibili.enabled:
            self.bilibili = BilibiliDanmakuClient(
                cfg.bilibili,
                self._on_bilibili_danmaku,
                transport=self._bilibili_transport,
                telemetry=telemetry,
            )
            stack.push_async_callback(self.bilibili.close)
        self.preflight = HostPreflight(
            safety=self.safety,
            obs=self.obs,
            stage=self.stage,
            watchdog=self.watchdog,
            llm_manager=self.llm_manager,
            check_llm=self._llm is None,
            tts_manager=self.tts_manager,
            check_tts=self._tts is None,
            game_permit=self.game_permit,
            game=self.game,
            bilibili=self.bilibili,
            vts=self.vts,
        )
        self.console = ConsoleServer(
            self.safety,
            director=self.director,
            game_permit=self.game_permit,
            game=self.game,
            game_knowledge=self.game_knowledge,
            config=cfg.console,
            llm_manager=self.llm_manager,
            tts_manager=self.tts_manager,
            on_emergency_obs=self._console_emergency if self.obs else None,
            preflight=self.preflight,
            memory=self.memory,
            bilibili=self.bilibili,
            vts=self.vts,
            on_unmute_stage=partial(self.obs.set_stage_muted, False) if self.obs else None,
        )
        stack.push_async_callback(self._drain_background)
        stack.push_async_callback(self.console.close)

    def _on_obs_connection(self, connected: bool) -> None:
        if self._closed:
            return
        if connected:
            if not self._obs_seen:
                self._obs_seen = True
                return
            task = asyncio.create_task(self._recover_obs())
        elif self.safety.snapshot().mode == HostMode.LIVE:
            reason = "obs_disconnected"
            self.safety.pause_live(reason=reason)
            self.game_permit.cancel_pending_arm()
            self.director.interrupt(reason)
            task = asyncio.create_task(self.game.cancel_for_stop(reason))
        else:
            return
        self._track(task)

    def _track(self, task: asyncio.Task[None]) -> None:
        self._background.add(task)
        task.add_done_callback(self._background.discard)
        task.add_done_callback(_observe)

    async def _recover_obs(self) -> None:
        assert self.obs
        await self.obs.preflight()
        if not self.stage.connected:
            await self.obs.set_stage_url(self.stage.issue_stage_url())

    def _on_game_event(self, event: FastEvent) -> None:
        self.director.submit_game_event(event)
        if (
            isinstance(event, HighlightObserved)
            and self.vts
            and "highlight" in self.vts.expressions
            and not self._closed
            and self.safety.snapshot().mode == HostMode.LIVE
        ):
            self._track(asyncio.create_task(self._highlight(self.vts)))

    async def _highlight(self, vts: VtsClient) -> None:
        if not self._closed and self.safety.snapshot().mode == HostMode.LIVE:
            await vts.trigger_expression("highlight")

    def _on_bilibili_danmaku(self, dm: BilibiliDanmaku) -> None:
        self.director.submit_danmaku(dm.viewer_id, dm.viewer_name, dm.text)

    def _on_permit_auto_resumed(self) -> None:
        if (queued := self.game.take_queued_goal()) is not None:
            self.game.dispatch_queued(queued)
            return
        if self.game.activate_on_arm():
            self.game.dispatch_objective_queued()

    async def _run_obs_emergency(self) -> None:
        assert self.obs
        if not (await self.obs.run_emergency()).ok:
            raise ObsError("OBS emergency batch failed")

    def _reauth(self) -> None:
        if self.obs and not self._closed and (not self._refresh or self._refresh.done()):
            self._refresh = asyncio.create_task(
                self.obs.set_stage_url(self.stage.issue_stage_url())
            )
            self._refresh.add_done_callback(_observe)

    def _schedule_emergency(self) -> None:
        if not self._emergency or self._emergency.done():
            self._emergency = asyncio.create_task(self._run_obs_emergency())
            self._emergency.add_done_callback(_observe)

    async def _console_emergency(self) -> None:
        self._schedule_emergency()
        if self._emergency:
            await asyncio.shield(self._emergency)

    async def _drain_background(self) -> None:
        await asyncio.sleep(0)  # Admit already queued thread-safe emergency callbacks.
        pending: list[asyncio.Task[object]] = list(self._background)
        if self._refresh:
            pending.append(self._refresh)
        for task in pending:
            task.cancel()
        if self._emergency:
            pending.append(self._emergency)
        await asyncio.gather(*pending, return_exceptions=True)

    async def start(self) -> StartInfo:
        async with self._lock:
            if self._closed:
                raise RuntimeError("Host is closed")
            if self._info:
                return self._info
            try:
                self._wire()
                self.game.start()
                await self.game_link.start()
                await self.game_permit.start()
                if self.obs:
                    await self.obs.connect()
                    await self.obs.preflight()
                await self.stage.start()
                url = self.stage.issue_stage_url()
                if self.obs:
                    await self.obs.set_stage_url(url)
                if self.watchdog:
                    await self.watchdog.start()
                    if os.getenv("BELLIS_LAUNCHER_STDIN") == "1":
                        await self.watchdog.wait_connected(10)
                if self.vts:
                    await self.vts.start()
                await self.director.start()
                if self.bilibili is not None:
                    await self.bilibili.start()
                await self.console.start()
                self._info = StartInfo(
                    self.console.issue_login_url(), url, self.console.port, self.stage.port
                )
                return self._info
            except BaseException:
                self._closed = True
                await self._stack.aclose()
                raise

    async def close(self) -> None:
        async with self._lock:
            self._closed = True
            await self._stack.aclose()

    quiesce = close


def _observe(task: asyncio.Task[object]) -> None:
    if not task.cancelled() and (error := task.exception()):
        logging.error("Host background request failed (%s)", type(error).__name__)
