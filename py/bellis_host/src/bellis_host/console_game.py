"""Game controls for the authenticated loopback operator console."""

import sys
from dataclasses import asdict, dataclass

from bellis_common.agent_events import CommandAck, GoalCancel, GoalSet, SlowCommand
from bellis_common.channel import ChannelError

from .console_http import Data, HttpError, require_text
from .director import SlowDirector
from .game_control import GameController, parse_game_directive
from .game_knowledge import AUTONOMOUS_OBJECTIVE_DESC, GameKnowledgeService
from .game_permit import HostGamePermit
from .preflight import HostPreflight
from .safety import HostMode, SafetyCore
from .store import IntentSource


@dataclass
class GameConsoleApi:
    game: GameController | None
    game_permit: HostGamePermit | None
    director: SlowDirector | None
    safety: SafetyCore
    preflight: HostPreflight
    knowledge: GameKnowledgeService | None = None

    async def handle(self, path: str, data: Data) -> Data:
        if path in {"/api/game/arm", "/api/game/disarm"}:
            return await self._game_permit_api(path, data)
        if path == "/api/game/auto-resume":
            return self._game_auto_resume_api(data)
        if path == "/api/game/decision":
            return await self._game_decision_api(data)
        if path in {"/api/game/goal", "/api/game/cancel", "/api/game/pause", "/api/game/resume"}:
            return await self._game_command(path.rsplit("/", 1)[1], data)
        if path == "/api/game/objective":
            return await self._game_objective_api(data)
        if path == "/api/game/hint":
            return await self._hint(data)
        raise HttpError(404)

    async def _hint(self, data: Data) -> Data:
        if self.game is None:
            raise HttpError(503)
        result: Data = {"ok": True}
        if data.keys() == {"clear"} and data["clear"] is True:
            self.game.clear_operator_hints()
        else:
            replace_active = data.get("replace_active", False)
            save = data.get("save_long_term", False)
            if (
                data.keys() - {"text", "replace_active", "save_long_term"}
                or type(replace_active) is not bool
                or type(save) is not bool
            ):
                raise HttpError(400)
            text = require_text(data, "text")
            self.game.add_operator_hint(text)
            if save:
                snap = self.game.link.snapshot()
                result["saved_long_term"] = bool(
                    self.knowledge
                    and snap.connected
                    and snap.game_id
                    and self.knowledge.learn(snap.game_id, text, source="operator")
                )
            pushed = await self.game.push_hint_if_active((text,))
            if (
                not pushed
                and self.game.is_autonomous_active()
                and self.game_permit is not None
                and self.game_permit.armed
            ):
                pushed = self.game.dispatch_objective_queued()
            if not pushed:
                if replace_active and (goal_id := self.game.link.snapshot().active_goal_id):
                    await self._dispatch(GoalCancel(goal_id, "operator_hint"))
                if self.director:
                    self.director.notify_operator_hint()
        return {**result, "hints": list(self.game.operator_hints())}

    def handle_knowledge(self, method: str, path: str, data: Data) -> Data:
        if self.knowledge is None:
            raise HttpError(503, "game_knowledge_unavailable")
        if path == "/api/game/knowledge":
            if method == "GET":
                entries = self.knowledge.list_recent(limit=sys.maxsize)
                return {"entries": [asdict(item) for item in entries]}
            if method == "POST":
                kind = data.get("kind", "tip")
                allowed = {"game_id", "content", "kind", "mode_id", "screen_anchor"}
                mode_id = data.get("mode_id", "")
                anchor = data.get("screen_anchor", "")
                if (
                    data.keys() - allowed
                    or kind not in ("tip", "avoid")
                    or not isinstance(mode_id, str)
                    or not isinstance(anchor, str)
                ):
                    raise HttpError(400)
                entry = self.knowledge.learn(
                    require_text(data, "game_id"),
                    require_text(data, "content"),
                    kind=kind,
                    source="operator",
                    mode_id=mode_id,
                    screen_anchor=anchor,
                )
                if not entry:
                    raise HttpError(400, "blocked")
                return {"ok": True, "entry": asdict(entry)}
        if path == "/api/game/story" and method == "GET":
            snap = self.game.story_snapshot() if self.game is not None else None
            return {"story": snap or {"episodes": [], "observed_characters": []}}
        if path == "/api/game/knowledge/delete" and method == "POST":
            entry_id = data.get("id")
            if data.keys() != {"id"} or type(entry_id) is not int or entry_id < 1:
                raise HttpError(400)
            if not self.knowledge.delete(entry_id):
                raise HttpError(404)
            return {"ok": True, "deleted": True}
        raise HttpError(405)

    async def _game_permit_api(self, path: str, data: Data) -> Data:
        if self.game_permit is None:
            raise HttpError(503)
        if path == "/api/game/arm":
            if not self.game_permit.connected:
                raise HttpError(503)
            if data.keys() - {"wait_for_focus", "settle_s", "auto_play"}:
                raise HttpError(400)
            wait_focus = data.get("wait_for_focus", False)
            raw_settle = data.get("settle_s", 2.0)
            auto_play = data.get("auto_play", wait_focus)
            if (
                type(wait_focus) is not bool
                or type(auto_play) is not bool
                or not (type(raw_settle) is int or type(raw_settle) is float)
            ):
                raise HttpError(400)
            if self.safety.snapshot().mode != HostMode.LIVE:
                raise HttpError(409, "arming game input requires LIVE")
            report = await self.preflight.check()
            if not self.game_permit.connected:
                raise HttpError(503)
            if any(i.code == "unresolved_unknown_intents" for i in report.failed("live")):
                raise HttpError(409, "unresolved_unknown_intents")
            if not report.game_ok:
                raise HttpError(409, "preflight_failed", {"preflight": report.to_dict()})
            try:
                status, token = await self.game_permit.request_arm(
                    actor="operator", wait_for_focus=wait_focus, settle_s=float(raw_settle)
                )
            except ChannelError:
                raise HttpError(503) from None
            if wait_focus and self.game is not None:
                self.game.set_auto_play_on_arm(auto_play)
            if status == "armed" and wait_focus and self.game is not None:
                if (queued := self.game.take_queued_goal()) is not None:
                    self.game.dispatch_queued(queued)
                elif self.game.activate_on_arm(allow_autonomous=auto_play):
                    self.game.dispatch_objective_queued()
            if wait_focus:
                return {"ok": True, "status": status, "token": token}
            return {"ok": True, "token": token}
        if self.game is not None:
            self.game.clear_queued_goal()
            self.game.set_auto_play_on_arm(False)
            obj = self.game.objective_snapshot()
            if obj and obj.get("autonomous"):
                self.game.halt_auto_continue()
        token = await self.game_permit.disarm_input(
            reason=require_text(data, "reason", "operator_disarm")
        )
        return {"ok": True, "token": token}

    def _game_auto_resume_api(self, data: Data) -> Data:
        if self.game_permit is None:
            raise HttpError(503)
        if data.keys() - {"enabled", "idle_s"}:
            raise HttpError(400)
        enabled = data.get("enabled")
        raw_idle = data.get("idle_s")
        if type(enabled) is not bool:
            raise HttpError(400)
        idle_s: float | None = None
        if raw_idle is not None:
            if type(raw_idle) is int or type(raw_idle) is float:
                idle_s = float(raw_idle)
            else:
                raise HttpError(400)
        active, wait_s = self.game_permit.set_auto_resume(enabled, idle_s=idle_s)
        return {"ok": True, "auto_resume": active, "auto_resume_idle_s": wait_s}

    async def _game_decision_api(self, data: Data) -> Data:
        if self.game is None:
            raise HttpError(503)
        index, reason = data.get("chosen_index"), data.get("reason", "")
        if (
            data.keys() - {"chosen_index", "decision_id", "reason"}
            or type(index) is not int
            or not isinstance(reason, str)
        ):
            raise HttpError(400)
        decision_id = require_text(data, "decision_id") if "decision_id" in data else None
        reason.encode("utf-8")
        try:
            ack = await self.game.resolve_decision(
                index,
                decision_id=decision_id,
                reason=reason,
                source=IntentSource.OPERATOR,
                holder="operator",
            )
        except ChannelError:
            raise HttpError(503) from None
        return {"ok": ack.accepted, "reason": ack.reason}

    async def _game_objective_api(self, data: Data) -> Data:
        if self.game is None:
            raise HttpError(503)
        allowed = {
            "description",
            "auto_continue",
            "max_auto_steps",
            "autonomous",
            "clear",
            "cancel_active",
        }
        if data.keys() - allowed:
            raise HttpError(400)
        autonomous = data.get("autonomous", False)
        if type(autonomous) is not bool:
            raise HttpError(400)
        desc = data.get("description", "")
        if data.get("clear") is True or (
            not autonomous and isinstance(desc, str) and not desc.strip()
        ):
            self.game.clear_objective()
            if data.get("cancel_active") is True:
                await self.game.cancel_for_stop("operator_stop")
            return {"ok": True, "objective": None}
        auto_continue = data.get("auto_continue", True)
        max_auto = data.get("max_auto_steps", 30 if autonomous else 12)
        if type(auto_continue) is not bool or type(max_auto) is not int:
            raise HttpError(400)
        text = (
            AUTONOMOUS_OBJECTIVE_DESC
            if autonomous and (desc == "" or desc is None)
            else require_text(data, "description")
        )
        self.game.clear_queued_goal()
        obj = self.game.set_objective(
            text,
            auto_continue=auto_continue,
            max_auto_steps=max_auto,
            autonomous=autonomous,
        )
        if (
            obj.auto_continue
            and self.game_permit is not None
            and self.game_permit.armed
            and self.game.link.connected
            and self.game.link.snapshot().active_goal_id is None
        ):
            self.game.dispatch_objective_queued()
        return {"ok": True, "objective": asdict(obj)}

    async def _game_command(self, action: str, data: Data) -> Data:
        if self.game is None:
            raise HttpError(503)
        if action == "goal":
            if data.keys() - {"description", "max_steps", "timeout_s", "wait_for_arm"}:
                raise HttpError(400)
            wait_for_arm = data.get("wait_for_arm", False)
            if type(wait_for_arm) is not bool:
                raise HttpError(400)
            fields = {k: v for k, v in data.items() if k != "wait_for_arm"}
            command = parse_game_directive({"command": "set_goal", **fields})
            if (
                wait_for_arm
                and isinstance(command, GoalSet)
                and self.game_permit is not None
                and not self.game_permit.armed
                and self.game_permit.snapshot().arm_pending
            ):
                try:
                    self.game.queue_goal(command)
                except ChannelError:
                    raise HttpError(503) from None
                return {"ok": True, "goal_id": command.goal_id, "queued": True}
        else:
            if data.keys() - {"reason"}:
                raise HttpError(400)
            name = {"cancel": "cancel_goal", "pause": "pause_pacing", "resume": "resume_pacing"}
            command = parse_game_directive(
                {"command": name[action], "reason": data.get("reason", f"operator_{action}")}
            )
        ack = await self._dispatch(command)
        result: Data = {"ok": ack.accepted, "reason": ack.reason}
        if isinstance(command, GoalSet):
            result["goal_id"] = command.goal_id
        return result

    async def _dispatch(self, command: SlowCommand) -> CommandAck:
        assert self.game is not None
        try:
            return await self.game.dispatch(
                command, source=IntentSource.OPERATOR, holder="operator"
            )
        except ChannelError:
            raise HttpError(503) from None
