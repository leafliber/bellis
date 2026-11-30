"""Event-driven host director. Only the speech arbiter can admit audio to Stage."""

import asyncio
import json
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from threading import Lock, get_ident
from typing import Literal
from uuid import uuid4

from bellis_common.agent_events import (
    CommandAck,
    ControlReleased,
    DecisionNeeded,
    FastEvent,
    GameVoiceChanged,
    SceneObserved,
    StepProgress,
)
from bellis_common.telemetry import JsonlTelemetry, current_trace_id, new_trace_id

from .audience import AudienceHub, DanmakuCandidate, VoteSnapshot
from .director_llm import DEFAULT_PERSONA as DEFAULT_PERSONA
from .director_llm import DirectorConfig as DirectorConfig
from .director_llm import IntentScanner as IntentScanner
from .director_llm import LlmStreamer as LlmStreamer
from .director_llm import RoutedDirectorLlm as RoutedDirectorLlm
from .director_llm import build_messages as build_messages
from .director_llm import extract_game_tip, read_intent, should_attach_vision
from .game_control import GameController
from .game_knowledge import GameKnowledgeService
from .memory import PublicMemoryService
from .safety import HostMode, SafetyCore
from .speech import SpeechArbiter, SpeechRequest
from .store import StoreError
from .vts import VtsClient


@dataclass(frozen=True)
class DirectorResult:
    action: Literal["speak", "vote", "silence", "skipped", "interrupted", "error"]
    text: str = ""
    reply_to: str | None = None
    reason: str = ""
    game_ack: CommandAck | None = None


_DEFAULT_CONFIG = DirectorConfig()


class SlowDirector:
    def __init__(
        self, safety: SafetyCore, audience: AudienceHub, speech: SpeechArbiter,
        llm: LlmStreamer, *, config: DirectorConfig = _DEFAULT_CONFIG,
        game: GameController | None = None,
        memory: PublicMemoryService | None = None,
        knowledge: GameKnowledgeService | None = None,
        vts: VtsClient | None = None,
        telemetry: JsonlTelemetry | None = None,
    ):  # fmt: skip
        self._telemetry = telemetry
        self.safety, self.audience, self.speech = safety, audience, speech
        self.llm, self.config = llm, config
        self.game = game
        self.memory, self.knowledge = memory, knowledge
        self.vts = vts
        self._game_events: deque[tuple[str | None, FastEvent]] = deque(maxlen=8)
        self._events_lock = Lock()
        self._vote_ended = False
        self._objective_resumed = self._operator_hint = False
        self._last_vision_at: float = -1e9
        self._turn: asyncio.Task[DirectorResult] | None = None
        self._timer: asyncio.Task[None] | None = None
        self._idle_timer: asyncio.Task[None] | None = None
        self._idle_streak = 0
        self._votes: set[asyncio.Task[None]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread = get_ident()
        self._cancel = asyncio.Event()
        self._closed = False
        self._off = safety.on_emergency(lambda _: self.interrupt("emergency"))

    async def start(self) -> None:
        self._loop, self._thread = asyncio.get_running_loop(), get_ident()
        self.notify_live()

    def submit_danmaku(self, viewer_id: str, viewer_name: str, text: str) -> bool:
        if self._closed or not self.audience.ingest(viewer_id, viewer_name, text):
            return False
        self._idle_streak = 0
        self._wake_if_live()
        return True

    def submit_game_event(self, event: FastEvent) -> bool:
        if self._closed:
            return False
        if self.game is not None:
            self.game.on_game_event(event)
        if isinstance(event, GameVoiceChanged):
            if event.state != "busy":
                self._wake_if_live()
            return True
        if isinstance(event, SceneObserved | StepProgress):
            return True
        with self._events_lock:
            gid = self.game.link.snapshot().game_id if self.game else None
            self._game_events.append((gid, event))
        self._idle_streak = 0
        self._wake_if_live()
        return True

    def _has_urgent_work(self) -> bool:
        if self._vote_ended or self._operator_hint:
            return True
        with self._events_lock:
            return any(
                isinstance(e, DecisionNeeded | ControlReleased) for _, e in self._game_events
            )

    def notify_vote_ended(self) -> None:
        self._idle_streak = 0
        if not self._closed and self.game and self.game.link.pending_decision is not None:
            self._vote_ended = True
            self._wake_if_live()
        else:
            self.notify_live()

    def notify_operator_hint(self) -> None:
        self._operator_hint = True
        self._idle_streak = 0
        self._wake_if_live()

    def notify_objective_resumed(self) -> None:
        self._idle_streak = 0
        if (
            not self._closed
            and self.game
            and self.game.link.connected
            and self.game.link.snapshot().active_goal_id is None
        ):
            self._objective_resumed = True
            self._wake_if_live()
        else:
            self.notify_live()

    def _has_work(self) -> bool:
        return bool(
            self.audience.pending_count()
            or self._game_events
            or self._vote_ended
            or self._objective_resumed
            or self._operator_hint
        )

    def _can_idle(self) -> bool:
        return (
            self.config.idle_interval_s > 0
            and self._idle_streak < self.config.max_consecutive_idle
            and not self._closed
            and self.safety.snapshot().mode == HostMode.LIVE
            and not (self._turn or self._timer or self._idle_timer or self._has_work())
        )

    def notify_live(self) -> None:
        if self._loop and self._thread != get_ident():
            self._loop.call_soon_threadsafe(self.notify_live)
        elif self._operator_hint and self.safety.snapshot().mode == HostMode.LIVE:
            self._schedule()
        elif self._can_idle():
            self._idle_timer = asyncio.create_task(self._idle_after_interval())

    def _wake_if_live(self) -> None:
        if self._closed or self.safety.snapshot().mode != HostMode.LIVE:
            return
        if self._loop and self._thread != get_ident():
            self._loop.call_soon_threadsafe(self._wake_if_live)
        elif self._has_work():
            self._schedule()
        else:
            self.notify_live()

    async def _idle_after_interval(self) -> None:
        await asyncio.sleep(self.config.idle_interval_s)
        self._idle_timer = None
        if self._can_idle():
            if self.game and self.game.voice_busy:
                self.notify_live()
                return
            self._idle_streak += 1
            await self.run_once(trigger="idle")

    def _cancel_idle(self) -> None:
        if self._idle_timer:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _schedule(self) -> None:
        self._cancel_idle()
        if not self._closed and not self._timer and not self._turn:
            self._timer = asyncio.create_task(self._batch())

    async def _batch(self) -> None:
        await asyncio.sleep(self.config.batch_window_s)
        deadline = time.monotonic() + self.config.max_voice_defer_s
        while (
            not self._closed
            and self.safety.snapshot().mode == HostMode.LIVE
            and self.game is not None
            and self.game.voice_busy
            and not self._has_urgent_work()
            and time.monotonic() < deadline
        ):
            await asyncio.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
        self._timer = None
        await self.run_once()

    async def run_once(self, trigger: str = "danmaku") -> DirectorResult:
        self._cancel_idle()
        if self._timer:
            self._timer.cancel()
            self._timer = None
        if self._closed or self._turn or self.safety.snapshot().mode != HostMode.LIVE:
            return DirectorResult("skipped")
        self._cancel = asyncio.Event()
        if self._vote_ended:
            self._vote_ended = False
            if self.game and self.game.link.pending_decision is not None:
                trigger = "vote_ended"
        elif self._operator_hint:
            self._operator_hint = False
            trigger = "operator_hint"
        elif self._objective_resumed:
            self._objective_resumed = False
            trigger = "objective_resumed"
        if trigger != "idle":
            self._idle_streak = 0
        self._turn = asyncio.create_task(self._respond(trigger, self._cancel))
        try:
            if self._loop is None:
                await self.start()
            return await self._turn
        except asyncio.CancelledError:
            return DirectorResult("interrupted")
        except Exception as exc:
            return DirectorResult("error", reason=type(exc).__name__)
        finally:
            self._turn = None
            self._wake_if_live()

    async def _respond(self, trigger: str, cancel: asyncio.Event) -> DirectorResult:
        start, trace_id = time.perf_counter(), new_trace_id()
        candidates = self.audience.drain_candidates()
        with self._events_lock:
            gid = self.game.link.snapshot().game_id if self.game else None
            events = tuple(e for game_id, e in self._game_events if gid is None or game_id == gid)
            self._game_events.clear()
        token = current_trace_id.set(trace_id)
        try:
            result = await self._run_turn(trigger, cancel, candidates, events, trace_id)
        except asyncio.CancelledError:
            result = DirectorResult("interrupted")
        except Exception as exc:
            result = DirectorResult("error", reason=type(exc).__name__)
        finally:
            current_trace_id.reset(token)
        if self._telemetry:
            self._telemetry.record_elapsed(
                "director.turn",
                start,
                trace_id,
                ok=result.action != "error",
                trigger=trigger,
                action=result.action,
                reason=result.reason,
                candidates=len(candidates),
                events=len(events),
            )
        return result

    def _supports_vision(self) -> bool:
        return bool(getattr(self.llm, "supports_vision", False))

    async def _snapshot(self, mode: str, trace_id: str) -> tuple[str, str] | None:
        assert self.game
        start = time.perf_counter()
        snap = None
        try:
            snap = await self.game.link.request_frame_snapshot()
        finally:
            if self._telemetry:
                self._telemetry.record_elapsed(
                    "director.snapshot", start, trace_id, ok=bool(snap), mode=mode
                )
        if snap:
            self._last_vision_at = time.monotonic()
            return snap.media_type, snap.base64_data
        return None

    async def _run_turn(
        self,
        trigger: str,
        cancel: asyncio.Event,
        candidates: tuple[DanmakuCandidate, ...],
        events: tuple[FastEvent, ...],
        trace_id: str,
    ) -> DirectorResult:
        votes = self.audience.active_vote(), self.audience.last_ended_vote()
        game = (
            self.game.director_context(events)
            if self.game and (self.game.link.connected or events)
            else None
        )
        pending = self.game.link.pending_decision if self.game else None
        memories: list[dict[str, str]] = []
        if self.memory:
            narrative = self.game.link.snapshot().recent_narrative if self.game and game else ()
            with suppress(StoreError):
                recalled = self.memory.recall(
                    viewer_names=[c.viewer_name for c in candidates],
                    query_texts=[*(c.text for c in candidates), *narrative],
                )
                memories = [
                    {"content": item.content, "viewer": item.viewer_name, "topic": item.topic}
                    for item in recalled
                ]
        viewers = {c.candidate_id: c.viewer_name for c in candidates}
        gid = self.game.grounded_game_id(trigger, events, bool(candidates)) if self.game else None

        def remember(obj: dict[str, object], reply_to: str | None = None) -> None:
            if gid and self.knowledge and self.game and (tip := extract_game_tip(obj)):
                snap = self.game.link.snapshot()
                if snap.connected and snap.game_id == gid:
                    with suppress(StoreError, ValueError):
                        self.knowledge.learn(gid, tip[0], kind=tip[1], source="director")
            value = obj.get("memory")
            if self.memory and isinstance(value, str) and value.strip():
                # Playback is already complete even if the optional journal write fails.
                with suppress(StoreError):
                    self.memory.remember(value, viewer_name=viewers.get(reply_to or "", ""))

        vision = bool(self.game and self.game.link.connected and self._supports_vision())
        image = None
        if vision and should_attach_vision(
            trigger,
            events,
            game,
            has_danmaku=bool(candidates),
            last_vision_at=self._last_vision_at,
            now=time.monotonic(),
        ):
            image = await self._snapshot("auto", trace_id)
        for attempt in range(2):
            can_inspect = vision and image is None and attempt == 0
            messages = build_messages(
                self.config.persona,
                trigger,
                self.speech.recent_heard(),
                candidates,
                *votes,
                game=game,
                memories=memories,
                emotions=self.vts.expressions if self.vts else (),
                image=image,
                can_inspect=can_inspect,
            )
            async with read_intent(
                self.llm,
                messages,
                self.speech,
                viewers,
                self.config.max_speak_chars,
                cancel,
                telemetry=self._telemetry,
                trace_id=trace_id,
                trigger=trigger,
            ) as (scanner, sent, reply, playback):
                game_task: asyncio.Task[CommandAck | None] | None = None
                if cancel.is_set():
                    return DirectorResult("interrupted")
                obj: dict[str, object] = json.loads(scanner.raw)
                if scanner.action == "inspect":
                    if not (
                        can_inspect
                        and self.game
                        and self.game.link.connected
                        and self._supports_vision()
                    ):
                        break
                    image = await self._snapshot("inspect", trace_id)
                    if image is None:
                        break
                    continue
                action_fields = obj.keys() - {"game", "memory", "emotion", "game_tip"}
                if playback and action_fields <= {"action", "replyTo", "text"}:
                    if reply != scanner.reply_to or obj.get("text") != scanner.text:
                        raise ValueError("inconsistent speech intent")
                    if self.game and obj.get("game") is not None:
                        game_task = asyncio.create_task(
                            self.game.dispatch_directive(obj["game"], pending)
                        )
                    try:
                        await self._express(obj.get("emotion"), cancel)
                        outcome = await asyncio.shield(playback)
                        game_ack = await game_task if game_task else None
                    finally:
                        if game_task and not game_task.done():
                            game_task.cancel()
                            await asyncio.gather(game_task, return_exceptions=True)
                    if cancel.is_set():
                        return DirectorResult("interrupted")
                    if outcome.status == "completed":
                        remember(obj, reply)
                        return DirectorResult(
                            "speak", scanner.text[:sent], scanner.reply_to, game_ack=game_ack
                        )
                    action = "interrupted" if outcome.status == "interrupted" else "error"
                    return DirectorResult(action, reason=outcome.reason, game_ack=game_ack)
                if scanner.action == "silence" and action_fields <= {"action", "reason"}:
                    reason = obj.get("reason", "")
                    if isinstance(reason, str):
                        ack = (
                            await self.game.dispatch_directive(obj.get("game"), pending)
                            if self.game
                            else None
                        )
                        if cancel.is_set():
                            return DirectorResult("interrupted")
                        await self._express(obj.get("emotion"), cancel)
                        remember(obj)
                        return DirectorResult("silence", reason=reason, game_ack=ack)
                if scanner.action == "vote":
                    vote, opening = self.audience.start_vote_fields(obj)
                    task = asyncio.create_task(self._announce_end(vote, trace_id))
                    self._votes.add(task)
                    task.add_done_callback(self._votes.discard)
                    await self.speech.speak(SpeechRequest(uuid4().hex, opening, trace_id=trace_id))
                    return DirectorResult("interrupted" if cancel.is_set() else "vote", opening)
                raise ValueError("invalid intent")
        return DirectorResult("silence", reason="inspect_unavailable")

    async def _express(self, emotion: object, cancel: asyncio.Event) -> None:
        if (
            self.vts
            and isinstance(emotion, str)
            and emotion in self.vts.expressions
            and not self._closed
            and not cancel.is_set()
            and self.safety.snapshot().mode == HostMode.LIVE
        ):
            with suppress(Exception):
                await self.vts.trigger_expression(emotion)

    async def _announce_end(self, vote: VoteSnapshot, trace_id: str) -> None:
        if result := await self.audience.close_at_deadline(vote):
            await self.speech.speak(SpeechRequest(uuid4().hex, result[1], trace_id=trace_id))
            self.notify_vote_ended()

    def interrupt(self, reason: str = "operator_interrupt") -> None:
        self.speech.interrupt(reason)
        turn, event = self._turn, self._cancel

        def stop() -> None:
            self._cancel_idle()
            if turn and not event.is_set():
                event.set()
                turn.cancel()
            if self._timer:
                self._timer.cancel()
                self._timer = None

        if self._loop and self._thread != get_ident():
            self._loop.call_soon_threadsafe(stop)
        else:
            stop()

    async def quiesce(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._off()
        pending = [t for t in (self._turn, self._timer, self._idle_timer) if t]
        self.interrupt("closed")
        for task in self._votes:
            task.cancel()
        await asyncio.gather(*self._votes, *pending, return_exceptions=True)

    close = quiesce
