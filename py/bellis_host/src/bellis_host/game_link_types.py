"""Snapshot types, wire payload parsers, and LLM status sanitizers for HostGameLink."""

from __future__ import annotations

import json
from contextlib import suppress
from dataclasses import dataclass
from typing import cast

from bellis_common import agent_events as ev


@dataclass(frozen=True, slots=True)
class GameLinkConfig:
    cred_target: str | None = None
    rpc_timeout_s: float = 2.0
    session_id: str | None = None

    def __post_init__(self) -> None:
        if not ev.positive_time(self.rpc_timeout_s):
            raise ValueError("rpc_timeout_s must be finite and positive")
        target = self.cred_target
        if target is not None and (type(target) is not str or not target.strip() or "\0" in target):
            raise ValueError("invalid game link credential target")


_AGENDA_STATUSES = frozenset({"pending", "active", "done", "skipped"})


def parse_agenda_payload(raw: str) -> tuple[dict[str, str], ...]:
    if not raw or len(raw) > 4096:
        return ()
    out: list[dict[str, str]] = []
    with suppress(ValueError):
        if isinstance(items := json.loads(raw), list):
            for entry in cast(list[object], items)[:12]:
                if not isinstance(entry, dict):
                    continue
                d = cast(dict[object, object], entry)
                aid, title = d.get("id"), d.get("title")
                st, note = d.get("status"), d.get("note", "")
                if (
                    isinstance(aid, str)
                    and isinstance(title, str)
                    and isinstance(st, str)
                    and st in _AGENDA_STATUSES
                    and isinstance(note, str)
                ):
                    out.append(
                        {"id": aid[:32], "title": title[:48], "status": st, "note": note[:60]}
                    )
    return tuple(out)


def parse_facts_payload(raw: str) -> tuple[dict[str, str], ...]:
    if not raw or len(raw) > 2048:
        return ()
    with suppress(ValueError):
        if isinstance(obj := json.loads(raw), dict):
            return tuple(
                {"key": k[:32], "value": v[:120]}
                for k, v in list(cast(dict[object, object], obj).items())[:16]
                if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
            )
    return ()


def sanitize_game_llm_status(status: dict[str, object]) -> dict[str, object] | None:
    if status.get("slot") != "fast_vlm":
        return None
    rows = status.get("candidates")
    if not isinstance(rows, list) or type(status.get("degraded")) is not bool:
        return None
    fields = (
        "model_ref",
        "model",
        "provider_id",
        "provider_name",
        "display_name",
        "protocol",
        "is_primary",
        "in_cooldown",
        "cooldown_remaining_s",
        "consecutive_failures",
        "cooldown_until",
        "last_error_code",
        "last_status_code",
        "last_success_at",
    )
    candidates: list[dict[str, object]] = []
    for raw in cast(list[object], rows):
        if not isinstance(raw, dict):
            return None
        row = cast(dict[str, object], raw)
        if any(isinstance(row.get(k), (dict, list)) for k in fields):
            return None
        remaining = row.get("cooldown_remaining_s")
        if (
            not isinstance(row.get("model_ref"), str)
            or type(row.get("is_primary")) is not bool
            or not isinstance(remaining, (float, int))
            or not 0 <= remaining <= 600
        ):
            return None
        candidates.append({k: row.get(k) for k in fields})
    safe = {
        k: status.get(k)
        for k in (
            "slot",
            "primary_ref",
            "primary_issue",
            "active_ref",
            "cooldown_s",
            "failure_threshold",
            "degraded",
        )
    }
    if any(isinstance(v, (dict, list)) for v in safe.values()):
        return None
    safe["candidates"] = candidates
    return safe


@dataclass(frozen=True, slots=True)
class GameLinkSnapshot:
    connected: bool
    game_id: str | None
    display_name: str | None
    active_goal_id: str | None
    active_goal_description: str | None
    paused: bool
    last_outcome: str | None
    last_outcome_detail: str | None
    pending_decision: ev.DecisionNeeded | None
    last_highlight: str | None
    voice_state: str = "unknown"
    screen_kind: str = "unknown"
    recent_narrative: tuple[str, ...] = ()
    phase: str = "idle"
    current_step: int = 0
    max_steps: int = 0
    recent_steps: tuple[dict[str, object], ...] = ()
    current_plan: str = ""
    recent_milestones: tuple[str, ...] = ()
    agenda: tuple[dict[str, str], ...] = ()
    session_facts: tuple[dict[str, str], ...] = ()
    active_mode: str = ""
