"""Declarative per-mode prior knowledge cards (ModeCard) loaded from games/<id>/modes/*.toml."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import cast

_MODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")


class ModeCardError(ValueError):
    """Invalid declarative ModeCard TOML file."""


@dataclass(frozen=True, slots=True)
class ModeCard:
    mode_id: str
    title: str
    anchors: tuple[str, ...]
    exit_anchors: tuple[str, ...] = ()
    ui_affordances: tuple[str, ...] = ()
    strategy_heuristics: tuple[str, ...] = ()
    state_schema: tuple[str, ...] = ()
    repeatable_actions: tuple[str, ...] = ()

    def match_score(self, text: str) -> tuple[int, str]:
        """Return (score, matched_anchor) against ``text``, preferring longer/multiple anchors."""
        hay = text.casefold()
        if not hay.strip():
            return 0, ""
        total = 0
        best_anchor = ""
        for anchor in self.anchors:
            needle = anchor.casefold()
            if needle and needle in hay:
                total += len(needle) + 2
                if len(anchor) > len(best_anchor):
                    best_anchor = anchor
        return total, best_anchor

    def matches_exit(self, text: str) -> str:
        """Return matched exit anchor when ``text`` indicates leaving this mode, else ``''``."""
        hay = text.casefold()
        if not hay.strip():
            return ""
        for anchor in self.exit_anchors:
            if anchor and anchor.casefold() in hay:
                return anchor
        return ""

    def to_prompt_block(self, harvested_rules: tuple[str, ...] = ()) -> str:
        """Format compact declarative mode knowledge for VLM and Advisor system prompts."""
        lines = [f"[Active ModeCard: {self.title} ({self.mode_id})]"]
        if self.ui_affordances:
            lines.append("Mode UI contracts: " + "；".join(self.ui_affordances))
        if self.strategy_heuristics:
            lines.append("Mode strategy priors: " + "；".join(self.strategy_heuristics))
        if self.state_schema:
            lines.append(
                "Pinned mode_state keys (maintain in facts when observed): "
                + ", ".join(self.state_schema)
            )
        if harvested_rules:
            lines.append("In-game tutorial rules observed: " + "；".join(harvested_rules[:4]))
        return "\n".join(lines)


def _str_field(table: dict[str, object], key: str, *, max_len: int) -> str:
    raw = table.get(key)
    if not isinstance(raw, str) or not raw.strip() or "\0" in raw:
        raise ModeCardError(f"ModeCard field {key!r} must be a non-empty string")
    return " ".join(raw.split())[:max_len].strip()


def _str_tuple(
    table: dict[str, object],
    key: str,
    *,
    required: bool = False,
    max_items: int = 16,
    max_len: int = 160,
) -> tuple[str, ...]:
    raw = table.get(key)
    if raw is None:
        if required:
            raise ModeCardError(f"ModeCard missing required list {key!r}")
        return ()
    if not isinstance(raw, list):
        raise ModeCardError(f"ModeCard field {key!r} must be an array of strings")
    items = cast(list[object], raw)
    if len(items) > max_items:
        raise ModeCardError(f"ModeCard field {key!r} exceeds {max_items} entries")
    cleaned: list[str] = []
    for entry in items:
        if not isinstance(entry, str) or not entry.strip() or "\0" in entry:
            raise ModeCardError(f"ModeCard field {key!r} must contain non-empty strings")
        val = " ".join(entry.split())[:max_len].strip()
        if val not in cleaned:
            cleaned.append(val)
    if required and not cleaned:
        raise ModeCardError(f"ModeCard field {key!r} must not be empty")
    return tuple(cleaned)


def parse_mode_card(raw: object, *, source_name: str = "<mode_card>") -> ModeCard:
    if not isinstance(raw, dict):
        raise ModeCardError(f"{source_name}: expected TOML root table")
    table = cast(dict[str, object], raw)
    allowed = {
        "mode_id",
        "title",
        "anchors",
        "exit_anchors",
        "ui_affordances",
        "strategy_heuristics",
        "state_schema",
        "repeatable_actions",
    }
    extra = table.keys() - allowed
    if extra:
        raise ModeCardError(f"{source_name}: unknown ModeCard fields {sorted(extra)}")
    mode_id = _str_field(table, "mode_id", max_len=48)
    if _MODE_ID_RE.fullmatch(mode_id) is None:
        raise ModeCardError(f"{source_name}: invalid mode_id {mode_id!r}")
    title = _str_field(table, "title", max_len=64)
    anchors = _str_tuple(table, "anchors", required=True, max_items=24, max_len=48)
    exit_anchors = _str_tuple(table, "exit_anchors", max_items=16, max_len=48)
    ui_affordances = _str_tuple(table, "ui_affordances", max_items=10, max_len=160)
    strategy_heuristics = _str_tuple(table, "strategy_heuristics", max_items=10, max_len=160)
    state_schema = _str_tuple(table, "state_schema", max_items=8, max_len=32)
    repeatable_actions = _str_tuple(table, "repeatable_actions", max_items=16, max_len=32)
    return ModeCard(
        mode_id=mode_id,
        title=title,
        anchors=anchors,
        exit_anchors=exit_anchors,
        ui_affordances=ui_affordances,
        strategy_heuristics=strategy_heuristics,
        state_schema=state_schema,
        repeatable_actions=repeatable_actions,
    )


def load_mode_cards(profile_path: Path | str, game_id: str) -> tuple[ModeCard, ...]:
    """Load optional declarative ModeCard TOML packs from ``<profile_dir>/<game_id>/modes/``."""
    modes_dir = Path(profile_path).resolve().parent / game_id / "modes"
    if not modes_dir.is_dir():
        return ()
    cards: list[ModeCard] = []
    seen_ids: set[str] = set()
    for toml_path in sorted(modes_dir.glob("*.toml")):
        try:
            with toml_path.open("rb") as stream:
                card = parse_mode_card(tomllib.load(stream), source_name=toml_path.name)
        except ModeCardError:
            raise
        except (tomllib.TOMLDecodeError, OSError) as exc:
            raise ModeCardError(f"{toml_path.name}: failed to read ModeCard TOML") from exc
        if card.mode_id in seen_ids:
            raise ModeCardError(f"{toml_path.name}: duplicate mode_id {card.mode_id!r}")
        seen_ids.add(card.mode_id)
        cards.append(card)
    return tuple(cards)
