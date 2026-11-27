"""Read-only readiness checks for the components wired into this Host."""

from dataclasses import asdict, dataclass
from typing import Literal

from bellis_common.cred import CredError

from .director_llm import DirectorConfig, resolve_llm_api_key
from .game_control import GameController
from .game_permit import HostGamePermit
from .obs import ObsClient, ObsError
from .safety import SafetyCore
from .stage import StageServer
from .store import StoreError
from .tts import MinimaxConfig, resolve_minimax_api_key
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

    def to_dict(self) -> dict[str, object]:
        return {
            "live_ok": self.live_ok,
            "game_ok": self.game_ok,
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
        director_config: DirectorConfig | None = None,
        tts_config: MinimaxConfig | None = None,
        game_permit: HostGamePermit | None = None,
        game: GameController | None = None,
    ):
        self.safety = safety
        self.obs = obs
        self.stage = stage
        self.watchdog = watchdog
        self.director_config = director_config
        self.tts_config = tts_config
        self.game_permit = game_permit
        self.game = game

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

    def _credentials(self) -> list[PreflightItem]:
        items: list[PreflightItem] = []
        if self.director_config is not None:
            items.append(
                _item(
                    "llm_credential",
                    "live",
                    bool(resolve_llm_api_key(self.director_config)),
                    "llm_credential_missing",
                    "缺少语言模型凭据",
                )
            )
        if self.tts_config is not None:
            try:
                available = bool(resolve_minimax_api_key(self.tts_config))
            except CredError:
                available = False
            items.append(
                _item(
                    "tts_credential",
                    "live",
                    available,
                    "tts_credential_missing",
                    "缺少语音合成凭据",
                )
            )
        return items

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
        items.extend(self._credentials())
        live_ok = all(item.ok for item in items)
        game = self._game_items()
        game_ok = unknown.ok and all(item.ok for item in game) if game else live_ok
        return PreflightReport(live_ok, game_ok, tuple(items + game))
