"""Intent and append-only event journal records and SQLite helpers for HostStore."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Collection
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal


class StoreError(RuntimeError):
    """The journal could not perform the requested operation."""


class IntentState(StrEnum):
    PENDING = "pending"
    EXECUTING = "executing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    UNKNOWN = "unknown"


class IntentSource(StrEnum):
    OPERATOR = "operator"
    SYSTEM = "system"
    AGENT = "agent"
    UNTRUSTED = "untrusted"


@dataclass(frozen=True)
class EventRecord:
    seq: int
    event_type: str
    source: str
    occurred_at_ms: int
    recorded_at_ms: int
    data: object


@dataclass(frozen=True)
class IntentRecord:
    id: int
    key: str
    intent_type: str
    target: str
    payload_hash: str
    source: IntentSource
    capabilities: frozenset[str]
    time_sensitive: bool
    state: IntentState
    result: object
    error: str | None
    created_at_ms: int
    updated_at_ms: int


def encode_json(value: object) -> str:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    )


def payload_hash(payload: object) -> str:
    return hashlib.sha256(encode_json(payload).encode("utf-8")).hexdigest()


def decode_intent(row: sqlite3.Row) -> IntentRecord:
    fields = dict(row)
    fields["intent_type"] = fields.pop("type")
    fields["source"] = IntentSource(row["source"])
    fields["state"] = IntentState(row["state"])
    fields["capabilities"] = frozenset(json.loads(row["capabilities"]))
    fields["time_sensitive"] = bool(row["time_sensitive"])
    fields["result"] = json.loads(row["result"] or "null")
    return IntentRecord(**fields)


def append_event_row(
    db: sqlite3.Connection,
    now_fn: Callable[[], int],
    event_type: str,
    data: object,
    *,
    source: str = "host",
    occurred_at_ms: int | None = None,
) -> EventRecord:
    now = now_fn()
    occurred = now if occurred_at_ms is None else occurred_at_ms
    encoded = encode_json(data)
    seq = db.execute(
        "INSERT INTO events(type,source,occurred_at_ms,recorded_at_ms,data) VALUES(?,?,?,?,?) "
        "RETURNING seq",
        (event_type, source, occurred, now, encoded),
    ).fetchone()[0]
    return EventRecord(seq, event_type, source, occurred, now, json.loads(encoded))


def create_intent_row(
    db: sqlite3.Connection,
    now_fn: Callable[[], int],
    *,
    key: str,
    intent_type: str,
    target: str,
    payload: object,
    source: IntentSource,
    capabilities: Collection[str],
    time_sensitive: bool,
) -> tuple[IntentRecord, bool]:
    digest = payload_hash(payload)
    now = now_fn()
    caps = encode_json(sorted(set(capabilities)))
    row = db.execute(
        "INSERT INTO intents(key,type,target,payload_hash,source,capabilities,"
        "time_sensitive,state,created_at_ms,updated_at_ms) "
        "VALUES(?,?,?,?,?,?,?,'pending',?,?) ON CONFLICT(key) DO NOTHING RETURNING *",
        (key, intent_type, target, digest, source, caps, time_sensitive, now, now),
    ).fetchone()
    if row:
        append_event_row(db, now_fn, "intent.created", {"id": row["id"], "key": key})
        return decode_intent(row), False
    existing = decode_intent(db.execute("SELECT * FROM intents WHERE key=?", (key,)).fetchone())
    if existing.payload_hash != digest:
        raise StoreError("intent key has a different payload hash")
    return existing, True


def finish_intent_row(
    db: sqlite3.Connection,
    now_fn: Callable[[], int],
    intent_id: int,
    state: Literal[IntentState.SUCCEEDED, IntentState.FAILED, IntentState.UNKNOWN],
    *,
    result: object = None,
    error: str | None = None,
) -> IntentRecord:
    if state not in (IntentState.SUCCEEDED, IntentState.FAILED, IntentState.UNKNOWN):
        raise StoreError("expected final intent state")
    encoded = None if result is None else encode_json(result)
    row = db.execute(
        "UPDATE intents SET state=?, result=?, error=?, updated_at_ms=? "
        "WHERE id=? AND state IN ('pending','executing') RETURNING *",
        (state, encoded, error, now_fn(), intent_id),
    ).fetchone()
    if not row:
        raise StoreError("intent is missing or already final")
    append_event_row(
        db, now_fn, "intent.finished", {"id": intent_id, "key": row["key"], "state": state}
    )
    return decode_intent(row)


def resolve_unknown_intent_row(
    db: sqlite3.Connection,
    now_fn: Callable[[], int],
    intent_id: int,
    resolution: Literal[IntentState.SUCCEEDED, IntentState.FAILED],
    *,
    note: str = "",
    actor: str = "operator",
) -> IntentRecord:
    if type(intent_id) is not int or intent_id < 1:
        raise ValueError("intent_id must be a positive integer")
    if resolution not in (IntentState.SUCCEEDED, IntentState.FAILED):
        raise StoreError("expected succeeded or failed resolution")
    if (
        not isinstance(note, str)  # pyright: ignore[reportUnnecessaryIsInstance]
        or not isinstance(actor, str)  # pyright: ignore[reportUnnecessaryIsInstance]
        or not actor.strip()
    ):
        raise ValueError("expected string note and non-empty actor")
    clean_note, clean_actor = note.strip(), actor.strip()
    clean_note.encode("utf-8")
    clean_actor.encode("utf-8")
    existing = db.execute(
        "SELECT * FROM intents WHERE id=? AND state='unknown'", (intent_id,)
    ).fetchone()
    if not existing:
        raise StoreError("intent is missing or not unknown")
    prior_error = existing["error"]
    resolved_result = {
        "resolved_from": IntentState.UNKNOWN.value,
        "resolution": resolution.value,
        "actor": clean_actor,
        "note": clean_note,
        "prior_error": prior_error,
    }
    final_error = (
        None
        if resolution == IntentState.SUCCEEDED
        else (clean_note or prior_error or "resolved_failed")
    )
    row = db.execute(
        "UPDATE intents SET state=?, result=?, error=?, updated_at_ms=? "
        "WHERE id=? AND state='unknown' RETURNING *",
        (resolution, encode_json(resolved_result), final_error, now_fn(), intent_id),
    ).fetchone()
    if not row:
        raise StoreError("intent is missing or not unknown")
    append_event_row(
        db,
        now_fn,
        "intent.resolved",
        {"id": intent_id, "key": row["key"], "state": resolution.value, "note": clean_note},
        source=clean_actor,
    )
    return decode_intent(row)
