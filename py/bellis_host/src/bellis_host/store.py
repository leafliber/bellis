"""Host intent journal. Open one HostStore per host lifetime to run restart recovery."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable, Collection, Generator, Mapping
from contextlib import contextmanager
from pathlib import Path
from threading import RLock
from typing import Literal, Self

from . import store_intents as si
from . import store_memories as sm
from .store_intents import EventRecord as EventRecord
from .store_intents import IntentRecord as IntentRecord
from .store_intents import IntentSource as IntentSource
from .store_intents import IntentState as IntentState
from .store_intents import StoreError as StoreError
from .store_intents import payload_hash as payload_hash

_SCHEMA = f"""
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
INSERT OR IGNORE INTO meta VALUES ('schema_version','1');
CREATE TABLE IF NOT EXISTS events(
    seq INTEGER PRIMARY KEY AUTOINCREMENT, type TEXT NOT NULL, source TEXT NOT NULL,
    occurred_at_ms INTEGER NOT NULL, recorded_at_ms INTEGER NOT NULL, data TEXT NOT NULL);
CREATE TRIGGER IF NOT EXISTS events_no_update BEFORE UPDATE ON events
    BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_delete BEFORE DELETE ON events
    BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS events_no_replace BEFORE INSERT ON events
    WHEN EXISTS (SELECT 1 FROM events WHERE seq=NEW.seq)
    BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TABLE IF NOT EXISTS intents(
    id INTEGER PRIMARY KEY AUTOINCREMENT, key TEXT NOT NULL UNIQUE, type TEXT NOT NULL,
    target TEXT NOT NULL, payload_hash TEXT NOT NULL, source TEXT NOT NULL,
    capabilities TEXT NOT NULL, time_sensitive INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending','executing','succeeded','failed','unknown')),
    result TEXT, error TEXT, created_at_ms INTEGER NOT NULL, updated_at_ms INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS intents_state ON intents(state);
{sm.MEMORY_TABLES_DDL}
CREATE TABLE IF NOT EXISTS lease_tokens(
    resource TEXT PRIMARY KEY, token INTEGER NOT NULL CHECK (token > 0)) STRICT, WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS token_increases BEFORE UPDATE ON lease_tokens
    WHEN NEW.token <= OLD.token OR NEW.resource != OLD.resource
    BEGIN SELECT RAISE(ABORT, 'lease token must increase'); END;
CREATE TRIGGER IF NOT EXISTS tokens_no_delete BEFORE DELETE ON lease_tokens
    BEGIN SELECT RAISE(ABORT, 'lease tokens are never removed'); END;
CREATE TRIGGER IF NOT EXISTS tokens_no_reset BEFORE INSERT ON lease_tokens
    WHEN NEW.token <= (SELECT token FROM lease_tokens WHERE resource=NEW.resource)
    BEGIN SELECT RAISE(ABORT, 'lease token must increase'); END;
"""


class HostStore:
    def __init__(self, path: Path | str, *, now_ms: Callable[[], int] | None = None) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._now = now_ms or (lambda: time.time_ns() // 1_000_000)
        self._lock = RLock()
        self._closed = False
        self._db = sqlite3.connect(path, isolation_level="IMMEDIATE", check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        try:
            with self._access() as db:
                db.execute("PRAGMA busy_timeout = 5000")
                mode = db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                if str(path) != ":memory:" and mode != "wal":
                    raise StoreError("WAL unavailable")
                db.execute("PRAGMA synchronous = FULL")
                db.executescript(_SCHEMA)
                sm.migrate_game_knowledge_columns(db)
                version = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                if version[0] != "1":
                    raise StoreError("unsupported schema version")
                rows = db.execute(
                    "UPDATE intents SET state='unknown', error='interrupted_by_restart', "
                    "updated_at_ms=? WHERE state IN ('pending','executing') RETURNING *",
                    (self._now(),),
                )
                self.recovered_intents = tuple(
                    sorted(map(si.decode_intent, rows), key=lambda i: i.id)
                )
                for intent in self.recovered_intents:
                    self._event("intent.recovered", {"id": intent.id, "key": intent.key})
        except BaseException:
            self.close()
            raise

    @contextmanager
    def _access(self) -> Generator[sqlite3.Connection]:
        try:
            with self._lock, self._db:
                yield self._db
        except sqlite3.Error as exc:
            raise StoreError(str(exc)) from exc

    def _event(
        self, event_type: str, data: object, source: str = "host", occurred_at_ms: int | None = None
    ) -> EventRecord:
        return si.append_event_row(
            self._db,
            self._now,
            event_type,
            data,
            source=source,
            occurred_at_ms=occurred_at_ms,
        )

    def append_event(
        self,
        event_type: str,
        data: object,
        *,
        source: str = "host",
        occurred_at_ms: int | None = None,
    ) -> EventRecord:
        with self._access():
            return self._event(event_type, data, source, occurred_at_ms)

    def list_events(self, *, after_seq: int = 0, limit: int = 200) -> list[EventRecord]:
        with self._access() as db:
            rows = db.execute(
                "SELECT * FROM events WHERE seq>? ORDER BY seq LIMIT ?", (after_seq, limit)
            )
            return [
                EventRecord(seq, kind, src, occurred, recorded, json.loads(data))
                for seq, kind, src, occurred, recorded, data in rows
            ]

    def upsert_public_memory(
        self,
        content: str,
        viewer_id: str,
        viewer_name: str,
        topic: str,
        source: str,
        *,
        max_entries: int,
    ) -> sqlite3.Row:
        with self._access() as db:
            return sm.upsert_public_memory_row(
                db,
                self._now,
                content=content,
                viewer_id=viewer_id,
                viewer_name=viewer_name,
                topic=topic,
                source=source,
                max_entries=max_entries,
            )

    def list_public_memories(self, limit: int) -> list[sqlite3.Row]:
        with self._access() as db:
            return db.execute(
                "SELECT * FROM public_memories ORDER BY last_used_at_ms DESC, id DESC LIMIT ?",
                (limit,),
            ).fetchall()

    def touch_public_memories(self, ids: Collection[int]) -> None:
        with self._access() as db:
            sm.touch_rows(db, self._now, "public_memories", ids)

    def delete_public_memory(self, memory_id: int) -> bool:
        with self._access() as db:
            deleted = db.execute("DELETE FROM public_memories WHERE id=?", (memory_id,)).rowcount
            if deleted:
                self._event("memory.deleted", {"id": memory_id})
            return bool(deleted)

    def count_public_memories(self) -> int:
        with self._access() as db:
            return int(db.execute("SELECT count(*) FROM public_memories").fetchone()[0])

    def upsert_game_knowledge(
        self,
        *,
        game_id: str,
        content: str,
        kind: str,
        source: str,
        max_entries: int,
        mode_id: str = "",
        screen_anchor: str = "",
        status: str = "promoted",
        pass_count: int = 1,
        fail_count: int = 0,
    ) -> sqlite3.Row:
        with self._access() as db:
            return sm.upsert_game_knowledge_row(
                db,
                self._now,
                game_id=game_id,
                content=content,
                kind=kind,
                source=source,
                max_entries=max_entries,
                mode_id=mode_id,
                screen_anchor=screen_anchor,
                status=status,
                pass_count=pass_count,
                fail_count=fail_count,
            )

    def record_scoped_lesson_outcome(
        self,
        *,
        game_id: str,
        mode_id: str,
        screen_anchor: str,
        content: str,
        kind: str,
        verified: bool,
        source: str = "auto_verifier",
        promote_threshold: int = 2,
        quarantine_threshold: int = 2,
        max_entries: int = 100,
    ) -> sqlite3.Row | None:
        with self._access() as db:
            return sm.apply_scoped_lesson_outcome_row(
                db,
                self._now,
                game_id=game_id,
                mode_id=mode_id,
                screen_anchor=screen_anchor,
                content=content,
                kind=kind,
                verified=verified,
                source=source,
                promote_threshold=promote_threshold,
                quarantine_threshold=quarantine_threshold,
                max_entries=max_entries,
            )

    def list_game_knowledge(
        self, game_id: str | None = None, *, limit: int = 100
    ) -> tuple[sqlite3.Row, ...]:
        where = "" if game_id is None else " WHERE game_id=?"
        params = (limit,) if game_id is None else (game_id, limit)
        with self._access() as db:
            return tuple(
                db.execute(
                    f"SELECT * FROM game_knowledge{where}"
                    " ORDER BY last_used_at_ms DESC, id DESC LIMIT ?",
                    params,
                )
            )

    def touch_game_knowledge(self, ids: Collection[int]) -> None:
        with self._access() as db:
            sm.touch_rows(db, self._now, "game_knowledge", ids)

    def delete_game_knowledge(self, entry_id: int) -> bool:
        with self._access() as db:
            return bool(db.execute("DELETE FROM game_knowledge WHERE id=?", (entry_id,)).rowcount)

    def append_story_episode(
        self,
        *,
        game_id: str,
        summary: str,
        speakers: str = "",
        line_count: int = 1,
        max_episodes: int = 80,
    ) -> sqlite3.Row:
        with self._access() as db:
            return sm.append_story_episode_row(
                db,
                self._now,
                game_id=game_id,
                summary=summary,
                speakers=speakers,
                line_count=line_count,
                max_episodes=max_episodes,
            )

    def list_story_episodes(self, game_id: str, *, limit: int = 10) -> tuple[sqlite3.Row, ...]:
        with self._access() as db:
            return sm.list_story_episode_rows(db, game_id, limit=limit)

    def upsert_observed_lore(
        self, *, game_id: str, term: str, note: str = "", max_terms: int = 120
    ) -> sqlite3.Row:
        with self._access() as db:
            return sm.upsert_observed_lore_row(
                db, self._now, game_id=game_id, term=term, note=note, max_terms=max_terms
            )

    def list_observed_lore(self, game_id: str, *, limit: int = 20) -> tuple[sqlite3.Row, ...]:
        with self._access() as db:
            return sm.list_observed_lore_rows(db, game_id, limit=limit)

    def clear_memories(
        self, *, clear_knowledge: bool = False, source: str = "operator"
    ) -> dict[str, int]:
        with self._access() as db:
            mem = db.execute("DELETE FROM public_memories").rowcount
            know = 0
            episodes = 0
            if clear_knowledge:
                know = db.execute("DELETE FROM game_knowledge").rowcount
                episodes = db.execute("DELETE FROM story_episodes").rowcount
                db.execute("DELETE FROM observed_lore")
            counts = {"public_memories": mem, "game_knowledge": know}
            self._event(
                "memory.reset",
                {**counts, "story_episodes": episodes, "clear_knowledge": clear_knowledge},
                source,
            )
            return counts

    def next_lease_token(self, resource: str) -> int:
        with self._access() as db:
            return int(
                db.execute(
                    "INSERT INTO lease_tokens VALUES(?1, COALESCE("
                    "(SELECT token+1 FROM lease_tokens WHERE resource=?1),1)) "
                    "ON CONFLICT(resource) DO UPDATE SET token=excluded.token RETURNING token",
                    (resource,),
                ).fetchone()[0]
            )

    def current_lease_token(self, resource: str) -> int:
        with self._access() as db:
            row = db.execute(
                "SELECT token FROM lease_tokens WHERE resource=?", (resource,)
            ).fetchone()
            return int(row[0]) if row else 0

    def record_control(
        self, event: str, source: str, revoked: Mapping[str, int], reason: str
    ) -> None:
        with self._access() as db:
            db.executemany(
                "UPDATE lease_tokens SET token=token+1 WHERE resource=? AND token=?",
                revoked.items(),
            )
            self._event(event, {"reason": reason, "resources": tuple(revoked)}, source)

    def create_intent(
        self,
        key: str,
        intent_type: str,
        target: str,
        payload: object,
        source: IntentSource,
        capabilities: Collection[str],
        *,
        time_sensitive: bool = True,
    ) -> tuple[IntentRecord, bool]:
        with self._access() as db:
            return si.create_intent_row(
                db,
                self._now,
                key=key,
                intent_type=intent_type,
                target=target,
                payload=payload,
                source=source,
                capabilities=capabilities,
                time_sensitive=time_sensitive,
            )

    def mark_executing(self, intent_id: int) -> IntentRecord:
        with self._access() as db:
            row = db.execute(
                "UPDATE intents SET state='executing', updated_at_ms=? "
                "WHERE id=? AND state='pending' RETURNING *",
                (self._now(), intent_id),
            ).fetchone()
            if not row:
                raise StoreError("intent is not pending")
            return si.decode_intent(row)

    def finish_intent(
        self,
        intent_id: int,
        state: Literal[IntentState.SUCCEEDED, IntentState.FAILED, IntentState.UNKNOWN],
        *,
        result: object = None,
        error: str | None = None,
    ) -> IntentRecord:
        with self._access() as db:
            return si.finish_intent_row(db, self._now, intent_id, state, result=result, error=error)

    def list_unknown_intents(self) -> tuple[IntentRecord, ...]:
        with self._access() as db:
            rows = db.execute("SELECT * FROM intents WHERE state='unknown' ORDER BY id")
            return tuple(map(si.decode_intent, rows))

    def resolve_unknown_intent(
        self,
        intent_id: int,
        resolution: Literal[IntentState.SUCCEEDED, IntentState.FAILED],
        *,
        note: str = "",
        actor: str = "operator",
    ) -> IntentRecord:
        with self._access() as db:
            return si.resolve_unknown_intent_row(
                db, self._now, intent_id, resolution, note=note, actor=actor
            )

    def get_intent(self, key: str) -> IntentRecord | None:
        with self._access() as db:
            row = db.execute("SELECT * FROM intents WHERE key=?", (key,)).fetchone()
            return si.decode_intent(row) if row else None

    @property
    def closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        with self._lock:
            self._db.close()
            self._closed = True

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()
