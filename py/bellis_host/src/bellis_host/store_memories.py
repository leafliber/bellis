"""SQLite helpers for public memories, scoped 4-state game knowledge, and observed story tables."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Collection
from typing import Literal

MEMORY_TABLES_DDL = """
CREATE TABLE IF NOT EXISTS public_memories(
    id INTEGER PRIMARY KEY AUTOINCREMENT, content TEXT NOT NULL,
    viewer_id TEXT NOT NULL DEFAULT '', viewer_name TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT 'director',
    created_at_ms INTEGER NOT NULL, last_used_at_ms INTEGER NOT NULL) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS memory_content ON public_memories(lower(replace(content,' ','')));
CREATE INDEX IF NOT EXISTS memory_recent ON public_memories(last_used_at_ms DESC, id DESC);

CREATE TABLE IF NOT EXISTS game_knowledge(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    mode_id TEXT NOT NULL DEFAULT '',
    screen_anchor TEXT NOT NULL DEFAULT '',
    content TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'tip' CHECK (kind IN ('tip','avoid')),
    status TEXT NOT NULL DEFAULT 'promoted' CHECK (status IN ('verified','promoted','quarantined')),
    pass_count INTEGER NOT NULL DEFAULT 1,
    fail_count INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'director',
    created_at_ms INTEGER NOT NULL,
    last_used_at_ms INTEGER NOT NULL) STRICT;
CREATE INDEX IF NOT EXISTS game_knowledge_recent
    ON game_knowledge(game_id, last_used_at_ms DESC, id DESC);

CREATE TABLE IF NOT EXISTS story_episodes(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    summary TEXT NOT NULL,
    speakers TEXT NOT NULL DEFAULT '',
    line_count INTEGER NOT NULL DEFAULT 1,
    created_at_ms INTEGER NOT NULL) STRICT;
CREATE INDEX IF NOT EXISTS story_episodes_recent
    ON story_episodes(game_id, id DESC);

CREATE TABLE IF NOT EXISTS observed_lore(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id TEXT NOT NULL,
    term TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    first_seen_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL) STRICT;
CREATE UNIQUE INDEX IF NOT EXISTS observed_lore_term
    ON observed_lore(game_id, lower(term));
"""


def migrate_game_knowledge_columns(db: sqlite3.Connection) -> None:
    cols = {str(row[1]) for row in db.execute("PRAGMA table_info(game_knowledge)").fetchall()}
    additions = (
        ("mode_id", "TEXT NOT NULL DEFAULT ''"),
        ("screen_anchor", "TEXT NOT NULL DEFAULT ''"),
        ("status", "TEXT NOT NULL DEFAULT 'promoted'"),
        ("pass_count", "INTEGER NOT NULL DEFAULT 1"),
        ("fail_count", "INTEGER NOT NULL DEFAULT 0"),
    )
    for col, spec in additions:
        if col not in cols:
            db.execute(f"ALTER TABLE game_knowledge ADD COLUMN {col} {spec}")
    db.execute("DROP INDEX IF EXISTS game_knowledge_entry")
    db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS game_knowledge_scoped_entry "
        "ON game_knowledge(game_id, mode_id, screen_anchor, lower(replace(content,' ','')))"
    )


def memory_time(
    db: sqlite3.Connection,
    now_fn: Callable[[], int],
    table: Literal["public_memories", "game_knowledge", "story_episodes", "observed_lore"],
    col: str = "last_used_at_ms",
) -> int:
    latest = db.execute(f"SELECT max({col}) FROM {table}").fetchone()[0]
    return max(now_fn(), int(latest) + 1) if latest is not None else now_fn()


def upsert_public_memory_row(
    db: sqlite3.Connection,
    now_fn: Callable[[], int],
    *,
    content: str,
    viewer_id: str,
    viewer_name: str,
    topic: str,
    source: str,
    max_entries: int,
) -> sqlite3.Row:
    now = memory_time(db, now_fn, "public_memories")
    row = db.execute(
        "INSERT INTO public_memories(content, viewer_id, viewer_name, topic, source,"
        " created_at_ms, last_used_at_ms) VALUES(?,?,?,?,?,?,?)"
        " ON CONFLICT DO UPDATE SET last_used_at_ms=excluded.last_used_at_ms RETURNING *",
        (content, viewer_id, viewer_name, topic, source, now, now),
    ).fetchone()
    db.execute(
        "DELETE FROM public_memories WHERE id IN (SELECT id FROM public_memories"
        " ORDER BY last_used_at_ms DESC, id DESC LIMIT -1 OFFSET ?)",
        (max_entries,),
    )
    return row


def upsert_game_knowledge_row(
    db: sqlite3.Connection,
    now_fn: Callable[[], int],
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
    now = memory_time(db, now_fn, "game_knowledge")
    row = db.execute(
        "INSERT INTO game_knowledge(game_id, mode_id, screen_anchor, content, kind, status,"
        " pass_count, fail_count, source, created_at_ms, last_used_at_ms)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT DO UPDATE SET"
        " kind=excluded.kind, status=excluded.status, pass_count=excluded.pass_count,"
        " fail_count=excluded.fail_count, source=excluded.source,"
        " last_used_at_ms=excluded.last_used_at_ms RETURNING *",
        (
            game_id,
            mode_id,
            screen_anchor,
            content,
            kind,
            status,
            pass_count,
            fail_count,
            source,
            now,
            now,
        ),
    ).fetchone()
    db.execute(
        "DELETE FROM game_knowledge WHERE id IN (SELECT id FROM game_knowledge"
        " WHERE game_id=? ORDER BY last_used_at_ms DESC, id DESC LIMIT -1 OFFSET ?)",
        (game_id, max_entries),
    )
    return row


def apply_scoped_lesson_outcome_row(
    db: sqlite3.Connection,
    now_fn: Callable[[], int],
    *,
    game_id: str,
    mode_id: str,
    screen_anchor: str,
    content: str,
    kind: str,
    verified: bool,
    source: str,
    promote_threshold: int = 2,
    quarantine_threshold: int = 2,
    max_entries: int = 100,
) -> sqlite3.Row | None:
    norm_key = content.lower().replace(" ", "")
    existing = db.execute(
        "SELECT * FROM game_knowledge WHERE game_id=? AND mode_id=? AND screen_anchor=?"
        " AND lower(replace(content,' ',''))=?",
        (game_id, mode_id, screen_anchor, norm_key),
    ).fetchone()
    now = memory_time(db, now_fn, "game_knowledge")

    if existing is None:
        if not verified:
            return None
        init_status = "promoted" if promote_threshold <= 1 else "verified"
        return upsert_game_knowledge_row(
            db,
            now_fn,
            game_id=game_id,
            mode_id=mode_id,
            screen_anchor=screen_anchor,
            content=content,
            kind=kind,
            status=init_status,
            pass_count=1,
            fail_count=0,
            source=source,
            max_entries=max_entries,
        )

    cur_status = str(existing["status"])
    passes = int(existing["pass_count"])
    fails = int(existing["fail_count"])
    if verified:
        passes += 1
        fails = 0
        if cur_status == "verified" and passes >= promote_threshold:
            new_status = "promoted"
        elif cur_status == "quarantined" and passes >= promote_threshold + 1:
            new_status = "verified"
        else:
            new_status = cur_status
        return db.execute(
            "UPDATE game_knowledge SET pass_count=?, fail_count=?, status=?, last_used_at_ms=?"
            " WHERE id=? RETURNING *",
            (passes, fails, new_status, now, existing["id"]),
        ).fetchone()

    fails += 1
    if cur_status == "verified":
        db.execute("DELETE FROM game_knowledge WHERE id=?", (existing["id"],))
        return None
    new_status = "quarantined" if fails >= quarantine_threshold else cur_status
    return db.execute(
        "UPDATE game_knowledge SET fail_count=?, status=?, last_used_at_ms=?"
        " WHERE id=? RETURNING *",
        (fails, new_status, now, existing["id"]),
    ).fetchone()


def append_story_episode_row(
    db: sqlite3.Connection,
    now_fn: Callable[[], int],
    *,
    game_id: str,
    summary: str,
    speakers: str,
    line_count: int,
    max_episodes: int = 80,
) -> sqlite3.Row:
    now = memory_time(db, now_fn, "story_episodes", col="created_at_ms")
    row = db.execute(
        "INSERT INTO story_episodes(game_id, summary, speakers, line_count, created_at_ms)"
        " VALUES(?,?,?,?,?) RETURNING *",
        (game_id, summary, speakers, max(1, line_count), now),
    ).fetchone()
    db.execute(
        "DELETE FROM story_episodes WHERE id IN (SELECT id FROM story_episodes"
        " WHERE game_id=? ORDER BY id DESC LIMIT -1 OFFSET ?)",
        (game_id, max_episodes),
    )
    return row


def list_story_episode_rows(
    db: sqlite3.Connection, game_id: str, *, limit: int = 10
) -> tuple[sqlite3.Row, ...]:
    rows = db.execute(
        "SELECT * FROM story_episodes WHERE game_id=? ORDER BY id DESC LIMIT ?",
        (game_id, max(0, limit)),
    ).fetchall()
    return tuple(reversed(rows))


def upsert_observed_lore_row(
    db: sqlite3.Connection,
    now_fn: Callable[[], int],
    *,
    game_id: str,
    term: str,
    note: str,
    max_terms: int = 120,
) -> sqlite3.Row:
    now = memory_time(db, now_fn, "observed_lore", col="updated_at_ms")
    row = db.execute(
        "INSERT INTO observed_lore(game_id, term, note, first_seen_ms, updated_at_ms)"
        " VALUES(?,?,?,?,?) ON CONFLICT(game_id, lower(term)) DO UPDATE SET"
        " note=CASE WHEN excluded.note != '' THEN excluded.note ELSE observed_lore.note END,"
        " updated_at_ms=excluded.updated_at_ms RETURNING *",
        (game_id, term, note, now, now),
    ).fetchone()
    db.execute(
        "DELETE FROM observed_lore WHERE id IN (SELECT id FROM observed_lore"
        " WHERE game_id=? ORDER BY updated_at_ms DESC, id DESC LIMIT -1 OFFSET ?)",
        (game_id, max_terms),
    )
    return row


def list_observed_lore_rows(
    db: sqlite3.Connection, game_id: str, *, limit: int = 20
) -> tuple[sqlite3.Row, ...]:
    return tuple(
        db.execute(
            "SELECT * FROM observed_lore WHERE game_id=?"
            " ORDER BY updated_at_ms DESC, id DESC LIMIT ?",
            (game_id, max(0, limit)),
        ).fetchall()
    )


def touch_rows(
    db: sqlite3.Connection,
    now_fn: Callable[[], int],
    table: Literal["public_memories", "game_knowledge"],
    ids: Collection[int],
) -> None:
    if ids:
        now = memory_time(db, now_fn, table)
        db.executemany(
            f"UPDATE {table} SET last_used_at_ms=? WHERE id=?",
            ((now, item_id) for item_id in ids),
        )
