"""Strictly-observed 3-tier story journal (L1 story_episodes + L2 observed_lore)."""

from __future__ import annotations

import re
from contextlib import suppress
from dataclasses import dataclass

from bellis_common.spoilers import is_story_screen

from .memory import check_public_memory_text, clean_memory_text
from .store import HostStore, StoreError

_GAME_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")
_SPEAKER_SPLIT_RE = re.compile(r"^([^:：]{1,18})[:：]\s*(.+)$")


@dataclass(frozen=True, slots=True)
class StoryEpisode:
    id: int
    game_id: str
    summary: str
    speakers: tuple[str, ...]
    line_count: int
    created_at_ms: int


@dataclass(frozen=True, slots=True)
class ObservedLore:
    id: int
    game_id: str
    term: str
    note: str
    first_seen_ms: int
    updated_at_ms: int


def _split_speaker(line: str) -> tuple[str, str]:
    m = _SPEAKER_SPLIT_RE.match(line.strip())
    if m is None:
        return "", line.strip()
    speaker = m.group(1).strip("【】[] ")
    text = m.group(2).strip()
    if len(speaker) > 16 or not text:
        return "", line.strip()
    return speaker, text


def compact_episode_lines(lines: list[str], *, max_chars: int = 220) -> tuple[str, tuple[str, ...]]:
    """Deterministically summarize observed dialogue lines without injecting external knowledge."""
    speakers: list[str] = []
    excerpts: list[str] = []
    for raw in lines:
        clean = clean_memory_text(raw, 180)
        if not clean or check_public_memory_text(clean):
            continue
        sp, txt = _split_speaker(clean)
        if sp and sp not in speakers:
            speakers.append(sp)
        snippet = f"{sp}:{txt[:45]}" if sp else txt[:52]
        excerpts.append(snippet)
    if not excerpts:
        return "", ()
    if len(excerpts) <= 4:
        joined = " / ".join(excerpts)
    else:
        chosen = [excerpts[0], excerpts[len(excerpts) // 2], excerpts[-2], excerpts[-1]]
        joined = " / ".join(dict.fromkeys(chosen))
    return joined[:max_chars].strip(), tuple(speakers[:8])


class StoryJournalService:
    """Record strictly-observed in-game dialogue episodes and first-hand character lore."""

    def __init__(self, store: HostStore, *, lines_per_episode: int = 12) -> None:
        self.store = store
        self.lines_per_episode = max(3, lines_per_episode)
        self._active_lines: dict[str, list[str]] = {}
        self._in_story: dict[str, bool] = {}

    def observe_scene(
        self, game_id: str, screen_kind: str, dialogue_line: str
    ) -> StoryEpisode | None:
        if not _GAME_ID_RE.fullmatch(game_id):
            return None
        story_now = is_story_screen(screen_kind)
        was_story = self._in_story.get(game_id, False)
        self._in_story[game_id] = story_now

        clean_line = clean_memory_text(dialogue_line, 200)
        if clean_line and not check_public_memory_text(clean_line):
            buf = self._active_lines.setdefault(game_id, [])
            if not buf or buf[-1] != clean_line:
                buf.append(clean_line)
            speaker, utterance = _split_speaker(clean_line)
            if speaker and not check_public_memory_text(speaker):
                with suppress(StoreError):
                    self.store.upsert_observed_lore(
                        game_id=game_id,
                        term=speaker,
                        note=f"近期台词：{utterance[:48]}",
                    )
            if len(buf) >= self.lines_per_episode:
                return self.flush(game_id)

        if was_story and not story_now:
            return self.flush(game_id)
        return None

    def flush(self, game_id: str) -> StoryEpisode | None:
        buf = self._active_lines.pop(game_id, [])
        if len(buf) < 2:
            return None
        summary, speakers = compact_episode_lines(buf)
        if not summary:
            return None
        with suppress(StoreError):
            row = self.store.append_story_episode(
                game_id=game_id,
                summary=summary,
                speakers="、".join(speakers),
                line_count=len(buf),
            )
            return StoryEpisode(
                id=int(row["id"]),
                game_id=str(row["game_id"]),
                summary=str(row["summary"]),
                speakers=speakers,
                line_count=int(row["line_count"]),
                created_at_ms=int(row["created_at_ms"]),
            )
        return None

    def recent_episodes(self, game_id: str, *, limit: int = 6) -> tuple[StoryEpisode, ...]:
        if not _GAME_ID_RE.fullmatch(game_id):
            return ()
        rows = self.store.list_story_episodes(game_id, limit=limit)
        out: list[StoryEpisode] = []
        for row in rows:
            summary = clean_memory_text(str(row["summary"]), 220)
            if not summary or check_public_memory_text(summary):
                continue
            sp_raw = str(row["speakers"]).strip()
            speakers = tuple(s for s in sp_raw.split("、") if s) if sp_raw else ()
            out.append(
                StoryEpisode(
                    id=int(row["id"]),
                    game_id=str(row["game_id"]),
                    summary=summary,
                    speakers=speakers,
                    line_count=int(row["line_count"]),
                    created_at_ms=int(row["created_at_ms"]),
                )
            )
        return tuple(out)

    def recent_lore(self, game_id: str, *, limit: int = 16) -> tuple[ObservedLore, ...]:
        if not _GAME_ID_RE.fullmatch(game_id):
            return ()
        rows = self.store.list_observed_lore(game_id, limit=limit)
        out: list[ObservedLore] = []
        for row in rows:
            term = clean_memory_text(str(row["term"]), 32)
            note = clean_memory_text(str(row["note"]), 80)
            if not term or check_public_memory_text(term) or check_public_memory_text(note):
                continue
            out.append(
                ObservedLore(
                    id=int(row["id"]),
                    game_id=str(row["game_id"]),
                    term=term,
                    note=note,
                    first_seen_ms=int(row["first_seen_ms"]),
                    updated_at_ms=int(row["updated_at_ms"]),
                )
            )
        return tuple(out)

    def director_snapshot(self, game_id: str | None) -> dict[str, object] | None:
        if not game_id:
            return None
        episodes = self.recent_episodes(game_id, limit=6)
        lore = self.recent_lore(game_id, limit=12)
        if not episodes and not lore:
            return None
        snap: dict[str, object] = {}
        if episodes:
            snap["episodes"] = [
                {"id": ep.id, "summary": ep.summary, "speakers": list(ep.speakers)}
                for ep in episodes
            ]
        if lore:
            snap["observed_characters"] = [{"name": item.term, "note": item.note} for item in lore]
        return snap
