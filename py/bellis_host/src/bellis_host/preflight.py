"""Read-only readiness checks for the components wired into this Host."""

from dataclasses import asdict, dataclass
from typing import Literal

from bellis_common.llm import LlmSlot

from .bilibili import BilibiliDanmakuClient
from .game_control import GameController
from .game_permit import HostGamePermit
from .llm_manager import HostLlmManager
from .obs import ObsClient, ObsError
from .safety import SafetyCore
from .stage import StageServer
from .store import StoreError
from .tts_manager import HostTtsManager
from .vts import VtsClient
from .watchdog import WatchdogLink

type Scope = Literal["live", "game"]


@dataclass(frozen=True)
class PreflightItem:
    name: str
    scope: Scope
    ok: bool
    code: str
    detail: str


@dataclass(frozen=True)
class PreflightReport:
    live_ok: bool
    game_ok: bool
    items: tuple[PreflightItem, ...]

    warnings: tuple[PreflightItem, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "live_ok": self.live_ok,
            "game_ok": self.game_ok,
            "warnings": [asdict(w) for w in self.warnings],
            "items": [asdict(item) for item in self.items],
        }

    def failed(self, scope: Scope | None = None) -> tuple[PreflightItem, ...]:
        return tuple(i for i in self.items if not i.ok and (scope is None or i.scope == scope))


def _item(name: str, scope: Scope, ok: bool, code: str, detail: str) -> PreflightItem:
    return PreflightItem(name, scope, ok, "ok" if ok else code, "通过" if ok else detail)


class HostPreflight:
    def __init__(
        self,
        safety: SafetyCore,
        *,
        obs: ObsClient | None = None,
        stage: StageServer | None = None,
        watchdog: WatchdogLink | None = None,
        llm_manager: HostLlmManager | None = None,
        check_llm: bool = True,
        tts_manager: HostTtsManager | None = None,
        check_tts: bool = True,
        game_permit: HostGamePermit | None = None,
        game: GameController | None = None,
        bilibili: BilibiliDanmakuClient | None = None,
        vts: VtsClient | None = None,
    ):
        self.safety = safety
        self.obs = obs
        self.stage = stage
        self.watchdog = watchdog
        self.llm_manager = llm_manager
        self.check_llm = check_llm
        self.tts_manager, self.check_tts = tts_manager, check_tts
        self.game_permit = game_permit
        self.game = game
        self.bilibili = bilibili
        self.vts = vts

    def _unknown_intents(self) -> PreflightItem:
        try:
            unknown = self.safety.unknown_intents()
        except StoreError:
            return _item("unknown_intents", "live", False, "store_unavailable", "无法读取意图日志")
        return _item(
            "unknown_intents",
            "live",
            not unknown,
            "unresolved_unknown_intents",
            f"有 {len(unknown)} 条中断意图需要人工结案",
        )

    async def _obs_item(self, obs: ObsClient) -> PreflightItem:
        if not obs.connected:
            return _item("obs", "live", False, "obs_disconnected", "OBS 未连接")
        try:
            await obs.preflight()
            muted = await obs.get_stage_muted()
        except ObsError as exc:
            return _item("obs", "live", False, "obs_preflight_failed", f"OBS 检查失败（{exc}）")
        return _item("obs", "live", not muted, "obs_stage_muted", "OBS 的 Stage 音源已静音")

    def _llm_item(self, slot: LlmSlot, warnings: list[PreflightItem]) -> PreflightItem:
        assert self.llm_manager is not None
        scope: Scope = "live" if slot == "slow_director" else "game"
        prefix, label = ("llm", "主播语言") if scope == "live" else ("vlm", "游戏视觉")
        name = prefix + "_credential"
        readiness = self.llm_manager.slot_readiness(slot)
        if readiness.degraded:
            model = next(
                m for m in self.llm_manager.config.models if m.id == readiness.available_ref
            )
            warnings.append(
                PreflightItem(
                    name,
                    scope,
                    True,
                    prefix + "_using_fallback",
                    f"将使用备用模型 {model.display_name}（{model.id}）",
                )
            )
        return _item(name, scope, readiness.ready, name + "_missing", f"缺少可用的{label}模型凭据")

    def _game_items(self) -> list[PreflightItem]:
        permit = self.game_permit
        if permit is None and self.game is None:
            return []
        items = [
            _item(
                "game_core",
                "game",
                permit is not None and permit.connected,
                "game_core_disconnected",
                "游戏实时核未连接",
            ),
            _item(
                "game_capture",
                "game",
                permit is not None and permit.snapshot().capture == "capturing",
                "game_not_capturing",
                "游戏实时核尚未采集画面",
            ),
        ]
        if self.game is not None:
            items.append(
                _item(
                    "game_agent",
                    "game",
                    self.game.link.connected,
                    "game_agent_disconnected",
                    "游戏 Agent 未连接",
                )
            )
        return items

    async def check(self) -> PreflightReport:
        items: list[PreflightItem] = []
        if self.obs is not None:
            items.append(await self._obs_item(self.obs))
        # Sample local state after the network round trips, immediately before admission.
        unknown = self._unknown_intents()
        items.append(unknown)
        if self.stage is not None:
            items.append(
                _item(
                    "stage",
                    "live",
                    self.stage.connected,
                    "stage_disconnected",
                    "Stage 页面未连接",
                )
            )
        if self.watchdog is not None:
            items.append(
                _item(
                    "watchdog",
                    "live",
                    self.watchdog.connected,
                    "watchdog_disconnected",
                    "看门狗未连接",
                )
            )
        warnings: list[PreflightItem] = []
        if self.vts and (vts := self.vts.snapshot()).enabled and not vts.ready:
            if vts.denied:
                detail = "VTS 授权被拒绝"
            elif vts.halted:
                detail = "VTS 口型控制已停止"
            elif vts.awaiting_approval:
                detail = "VTS 正在等待授权确认"
            else:
                detail = "VTS 正在认证" if vts.connected else "VTS 未连接"
            warnings.append(PreflightItem("vts", "live", True, "vts_not_ready", detail))
        if self.bilibili is not None and self.bilibili.snapshot().enabled:
            has_creds = self.bilibili.has_credentials()
            items.append(
                _item(
                    "bilibili_credential",
                    "live",
                    has_creds,
                    "bilibili_credential_missing",
                    "缺少可用的 B 站开放平台凭据",
                )
            )
            if has_creds and not self.bilibili.connected:
                warnings.append(
                    PreflightItem(
                        "bilibili_connection",
                        "live",
                        True,
                        "bilibili_disconnected",
                        "B 站弹幕尚未连接，将在后台自动重连",
                    )
                )
        if self.check_llm and self.llm_manager:
            items.append(self._llm_item("slow_director", warnings))
        if self.check_tts and self.tts_manager:
            ready = self.tts_manager.readiness()
            items.append(
                _item(
                    "tts_credential",
                    "live",
                    ready.ready,
                    "tts_credential_missing",
                    "缺少可用的语音合成凭据",
                )
            )
            if ready.degraded:
                voice = next(
                    v for v in self.tts_manager.config.voices if v.id == ready.available_ref
                )
                warnings.append(
                    PreflightItem(
                        "tts_credential",
                        "live",
                        True,
                        "tts_using_fallback",
                        f"将使用备用语音 {voice.display_name}（{voice.id}）",
                    )
                )
        live_ok = all(item.ok for item in items)
        game = self._game_items()
        if game and self.check_llm and self.llm_manager:
            game.append(self._llm_item("fast_vlm", warnings))
        game_ok = unknown.ok and all(item.ok for item in game) if game else live_ok
        return PreflightReport(live_ok, game_ok, tuple(items + game), tuple(warnings))
