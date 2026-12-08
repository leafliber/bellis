"""Loopback operator HTTP console. Manual say waits for its own playback outcome."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import asdict
from pathlib import Path
from uuid import uuid4

from .audience import AudienceHub, VoteSnapshot
from .bilibili import BilibiliDanmakuClient
from .console_game import GameConsoleApi
from .console_http import (
    ASSETS,
    ConsoleSessionAuth,
    Data,
    HttpError,
    read_http_request,
    require_text,
    write_http_response,
)
from .console_http import ConsoleConfig as ConsoleConfig
from .console_llm import handle_llm_api
from .console_tts import handle_tts_api
from .director import SlowDirector
from .game_control import GameController
from .game_knowledge import GameKnowledgeService
from .game_permit import HostGamePermit
from .llm_manager import HostLlmManager
from .memory import PublicMemoryService, handle_memory_api
from .preflight import HostPreflight
from .safety import HostMode, SafetyCore, SafetyError
from .speech import SpeechArbiter, SpeechPriority, SpeechRequest
from .stage import StageServer
from .store import IntentSource, IntentState, StoreError
from .tts_manager import HostTtsManager
from .vts import VtsClient

_DEFAULT_CONFIG = ConsoleConfig()


class ConsoleServer:
    def __init__(
        self,
        safety: SafetyCore,
        *,
        stage: StageServer | None = None,
        speech: SpeechArbiter | None = None,
        audience: AudienceHub | None = None,
        director: SlowDirector | None = None,
        game_permit: HostGamePermit | None = None,
        game: GameController | None = None,
        on_emergency_obs: Callable[[], Awaitable[object]] | None = None,
        on_unmute_stage: Callable[[], Awaitable[object]] | None = None,
        preflight: HostPreflight | None = None,
        llm_manager: HostLlmManager | None = None,
        tts_manager: HostTtsManager | None = None,
        memory: PublicMemoryService | None = None,
        game_knowledge: GameKnowledgeService | None = None,
        bilibili: BilibiliDanmakuClient | None = None,
        vts: VtsClient | None = None,
        config: ConsoleConfig = _DEFAULT_CONFIG,
    ):
        self.game_permit = game_permit
        self.game = game
        self.memory, self.bilibili, self.vts = memory, bilibili, vts
        self.safety, self.director = safety, director
        self.speech = speech or (director and director.speech)
        self.stage = stage or (self.speech and self.speech.stage)
        self.llm_manager = llm_manager
        self.tts_manager = tts_manager
        self.preflight = preflight or HostPreflight(
            safety,
            stage=self.stage,
            game_permit=game_permit,
            game=game,
            llm_manager=llm_manager,
            tts_manager=tts_manager,
            bilibili=bilibili,
            vts=vts,
        )
        self._game_api = GameConsoleApi(
            game, game_permit, director, safety, self.preflight, knowledge=game_knowledge
        )
        self._unmute_stage = on_unmute_stage
        self.audience = audience or (director and director.audience)
        self._obs, self.config = on_emergency_obs, config
        self._dir = config.static_dir or Path(__file__).resolve().parents[4] / "web" / "console"
        self._server: asyncio.Server | None = None
        self._auth = ConsoleSessionAuth(config.session_ttl_s)
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def port(self) -> int:
        if self._server is None:
            raise RuntimeError("console is stopped")
        return int(self._server.sockets[0].getsockname()[1])

    def issue_login_url(self) -> str:
        return self._auth.issue_login_url(self.port)

    async def start(self) -> None:
        if not self._server:
            self._server = await asyncio.start_server(
                self._handle, self.config.host, self.config.port, limit=16384
            )

    async def _say(self, text: str) -> Data:
        if not self.speech:
            raise HttpError(503)
        req = SpeechRequest(
            uuid4().hex, text, SpeechPriority.OPERATOR, IntentSource.OPERATOR, holder="operator"
        )
        return asdict(await self.speech.speak(req))

    async def _end_vote(self, vote: VoteSnapshot) -> None:
        if self.audience and (end := await self.audience.close_at_deadline(vote)) and self.speech:
            await self._say(end[1])
            if self.director:
                self.director.notify_vote_ended()

    def _unknown_intents_payload(self) -> list[Data]:
        try:
            items = self.safety.unknown_intents()
        except StoreError:
            return []
        return [
            {
                "id": item.id,
                "key": item.key,
                "intent_type": item.intent_type,
                "target": item.target,
                "source": item.source.value,
                "error": item.error or "",
                "created_at_ms": item.created_at_ms,
                "updated_at_ms": item.updated_at_ms,
            }
            for item in items
        ]

    def _resolve_intent_api(self, data: Data) -> Data:
        if data.keys() - {"intent_id", "outcome", "note"}:
            raise HttpError(400)
        intent_id = data.get("intent_id")
        outcome = data.get("outcome")
        note = data.get("note", "")
        if (
            type(intent_id) is not int
            or intent_id < 1
            or outcome not in ("succeeded", "failed")
            or not isinstance(note, str)
            or len(note) > 200
        ):
            raise HttpError(400)
        note.encode("utf-8")
        resolution = IntentState.SUCCEEDED if outcome == "succeeded" else IntentState.FAILED
        try:
            resolved = self.safety.resolve_unknown_intent(
                intent_id, resolution, note=note, actor="operator"
            )
        except StoreError as exc:
            raise HttpError(409, str(exc)) from None
        return {
            "ok": True,
            "intent": {
                "id": resolved.id,
                "key": resolved.key,
                "state": resolved.state.value,
                "error": resolved.error or "",
            },
        }

    def _status(self) -> Data:
        vote = self.audience and self.audience.active_vote()
        return {
            **asdict(self.safety.snapshot()),
            "llm_status": self.llm_manager.status_summary() if self.llm_manager else None,
            "tts_status": self.tts_manager.status_summary() if self.tts_manager else None,
            "unknown_intents": self._unknown_intents_payload(),
            "game_permit": asdict(self.game_permit.snapshot()) if self.game_permit else None,
            "game_operator_hints": list(self.game.operator_hints()) if self.game else [],
            "game_link": asdict(self.game.link.snapshot()) if self.game else None,
            "game_objective": self.game.objective_snapshot() if self.game else None,
            "game_queued_goal": self.game.queued_goal_snapshot() if self.game else None,
            "stage_connected": bool(self.stage and self.stage.connected),
            "bilibili": asdict(self.bilibili.snapshot()) if self.bilibili else None,
            "vts": asdict(self.vts.snapshot()) if self.vts else None,
            "obs_connected": self.preflight.obs.connected if self.preflight.obs else None,
            "pending_danmaku": self.audience.pending_count() if self.audience else 0,
            "active_vote": vote and asdict(vote),
            "recent_heard": self.speech.recent_heard() if self.speech else (),
        }

    async def _api(self, method: str, path: str, data: Data) -> Data:
        if path in {"/api/game/knowledge", "/api/game/knowledge/delete", "/api/game/story"}:
            return self._game_api.handle_knowledge(method, path, data)
        if path in {"/api/memories", "/api/memories/delete"}:
            return handle_memory_api(self.memory, method, path, data)
        if path.startswith("/api/tts/"):
            return await handle_tts_api(self.tts_manager, method, path, data)
        if path.startswith("/api/llm/"):
            return await handle_llm_api(self.llm_manager, method, path, data)
        if method == "GET" and path == "/api/preflight":
            return (await self.preflight.check()).to_dict()
        if method == "GET" and path == "/api/status":
            return self._status()
        if method != "POST":
            raise HttpError(405)
        controls = self.director or self.speech
        if path == "/api/obs/unmute-stage":
            if self._unmute_stage is None:
                raise HttpError(503)
            if self.safety.snapshot().mode == HostMode.EMERGENCY_STOP:
                raise HttpError(409, "emergency_stop")
            try:
                await self._unmute_stage()
            except Exception:
                raise HttpError(502) from None
            return {"ok": True, "muted": False}
        if path == "/api/intents/resolve":
            return self._resolve_intent_api(data)
        if path.startswith("/api/game/"):
            return await self._game_api.handle(path, data)
        if path == "/api/control/live":
            report = await self.preflight.check()
            if not report.live_ok:
                raise HttpError(409, "preflight_failed", {"preflight": report.to_dict()})
            self.safety.start_live(actor="operator")
            if self.director:
                self.director.notify_live()
        elif path == "/api/control/pause":
            reason = require_text(data, "reason", "operator_pause")
            self.safety.pause_live(reason=reason)
            if self.vts:
                self.vts.force_close_mouth(reset_expression=True)
            if self.game_permit:
                self.game_permit.cancel_pending_arm()
            if controls:
                controls.interrupt(reason)
            if self.game:
                await self.game.cancel_for_stop(reason)
        elif path == "/api/control/emergency":
            reason = require_text(data, "reason", "operator_emergency")
            self.safety.trigger_emergency(reason, source="operator")
            stops: list[Awaitable[object]] = []
            if self._obs:
                stops.append(self._obs())
            if self.game_permit:
                stops.append(self.game_permit.emergency_stop())
            if self.game:
                stops.append(self.game.cancel_for_stop(reason))
            results = await asyncio.gather(*stops, return_exceptions=True)
            if any(isinstance(result, BaseException) for result in results):
                raise HttpError(502)
        elif path == "/api/control/clear-emergency":
            self.safety.clear_emergency(actor="operator")
        elif path == "/api/control/reset-history":
            clear_knowledge = data.get("clear_knowledge", False)
            if data.keys() - {"clear_knowledge"} or type(clear_knowledge) is not bool:
                raise HttpError(400)
            if self.safety.snapshot().mode == HostMode.LIVE:
                raise HttpError(409, "reset_requires_not_live")
            if self.memory is None:
                raise HttpError(503, "memory_unavailable")
            try:
                cleared = self.memory.store.clear_memories(
                    clear_knowledge=clear_knowledge, source="operator"
                )
            except StoreError:
                raise HttpError(500, "store_unavailable") from None
            return {"ok": True, "cleared": cleared}
        elif path == "/api/speech/say":
            return await self._say(require_text(data, "text"))
        elif path == "/api/speech/interrupt" and controls:
            controls.interrupt(require_text(data, "reason", "operator_interrupt"))
        elif path == "/api/danmaku" and (self.director or self.audience):
            args = tuple(require_text(data, key) for key in ("viewer_id", "viewer_name", "text"))
            if self.director:
                accepted = self.director.submit_danmaku(*args)
            else:
                assert self.audience
                accepted = self.audience.ingest(*args)
            return {"ok": accepted}
        elif path in {"/api/vote/start", "/api/vote/close"} and self.audience:
            if path.endswith("/start"):
                vote, line = self.audience.start_vote_fields(
                    data, holder="operator", source=IntentSource.OPERATOR
                )
                timer = asyncio.create_task(self._end_vote(vote))
                self._tasks.add(timer)
                timer.add_done_callback(self._tasks.discard)
            else:
                if not (end := self.audience.close_vote()):
                    raise HttpError(409)
                vote, line = end
            if self.speech:
                await self._say(line)
            if self.director and path == "/api/vote/close":
                self.director.notify_vote_ended()
            return {"ok": True, "vote": asdict(vote)}
        else:
            raise HttpError(404)
        return {"ok": True}

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        try:
            status, mime, body, reason = 200, "application/json", b"", ""
            extra: dict[str, str] = {}
            extra_body: Data | None = None
            try:
                async with asyncio.timeout(5):
                    method, path, headers, data = await read_http_request(reader, self.port)
                if path.startswith("/api/"):
                    result = self._auth.authenticate(path, method, headers, data, extra)
                    if result is None:
                        result = await self._api(method, path, data)
                    body = json.dumps(result).encode()
                elif method == "GET" and path in ASSETS:
                    name, mime = ASSETS[path]
                    body = (self._dir / name).read_bytes()
                else:
                    raise HttpError(404)
            except HttpError as exc:
                status, reason, extra_body = exc.status, exc.reason, exc.extra_body
            except SafetyError as exc:
                status, reason = 409, str(exc)
            except FileNotFoundError:
                status = 404
            except (ValueError, EOFError, TimeoutError, asyncio.LimitOverrunError, RecursionError):
                status = 400
            except Exception:
                status = 500
            await write_http_response(
                writer, status, mime, body, extra, reason=reason, extra_body=extra_body
            )
        finally:
            writer.close()
            with suppress(ConnectionError):
                await writer.wait_closed()
            self._tasks.discard(task)

    async def close(self) -> None:
        self._auth.clear()
        if self._server:
            self._server.close()
            tasks = tuple(self._tasks)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await self._server.wait_closed()
            self._server = None
