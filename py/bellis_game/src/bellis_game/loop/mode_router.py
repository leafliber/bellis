"""Dynamic ModeCard mounting/unmounting and in-game tutorial harvesting."""

from __future__ import annotations

from collections.abc import Sequence

import bellis_game.perception as vision
import bellis_game.skills as skills
from bellis_game.io import RingFrame

from .notebook import SessionNotebook


class ModeRouter:
    """Detect active sub-mode from OCR/VLM screen anchors and harvest in-game tutorial pages."""

    def __init__(self, cards: Sequence[vision.ModeCard] = ()) -> None:
        self._cards = tuple(cards)
        self.active_card: vision.ModeCard | None = None
        self.screen_anchor: str = ""
        self.harvested_rules: list[str] = []
        self._tutorial_attempts: dict[str, int] = {}

    @property
    def active_mode_id(self) -> str:
        return self.active_card.mode_id if self.active_card is not None else ""

    @property
    def active_mode_title(self) -> str:
        return self.active_card.title if self.active_card is not None else ""

    @property
    def repeatable_keywords(self) -> tuple[str, ...]:
        return self.active_card.repeatable_actions if self.active_card is not None else ()

    @property
    def mode_prompt(self) -> str:
        rules = tuple(self.harvested_rules[-4:])
        if self.active_card is not None:
            return self.active_card.to_prompt_block(rules)
        if rules:
            return "[In-game tutorial rules observed]\n" + "；".join(rules)
        return ""

    def observe_texts(self, texts: Sequence[str], notebook: SessionNotebook | None = None) -> bool:
        """Update mounted ModeCard from screen texts; return True if active mode changed."""
        combined = " ".join(t.strip() for t in texts if t and t.strip())
        if not combined or not self._cards:
            return False

        best_card: vision.ModeCard | None = None
        best_score = 0
        best_anchor = ""
        for card in self._cards:
            score, anchor = card.match_score(combined)
            if score > best_score:
                best_score = score
                best_card = card
                best_anchor = anchor

        if best_card is not None and best_score > 0:
            self.screen_anchor = best_anchor
            changed = self.active_card != best_card
            self.active_card = best_card
            if notebook is not None:
                notebook.mount_mode_schema(best_card.mode_id, best_card.state_schema)
            return changed

        if self.active_card is not None and (
            exit_anchor := self.active_card.matches_exit(combined)
        ):
            self.active_card = None
            self.screen_anchor = exit_anchor
            if notebook is not None:
                notebook.mount_mode_schema("", ())
            return True

        return False

    def harvest_tutorial_frame(
        self,
        ocr: vision.OcrEngine,
        frame: RingFrame,
        notebook: SessionNotebook | None = None,
        *,
        allow_esc: bool = True,
    ) -> tuple[bool, skills.AgentDecision | None]:
        """Scan a frame for ModeCard header anchors and multi-page in-game tutorial modals."""
        headers = vision.extract_header_anchors(ocr, frame)
        changed = self.observe_texts(headers, notebook)
        if headers and not self.screen_anchor:
            self.screen_anchor = headers[0][:32]

        full_snap = ocr.scan(frame)
        if full_snap.full_text:
            changed = self.observe_texts((full_snap.full_text,), notebook) or changed
        obs = skills.inspect_tutorial_modal(full_snap, allow_esc=allow_esc)
        if obs is None:
            return changed, None

        attempts = self._tutorial_attempts.get(obs.page_key, 0)
        if attempts >= 2:
            return changed, None
        self._tutorial_attempts[obs.page_key] = attempts + 1

        page_tag = (
            f"{obs.page_index}/{obs.page_total}"
            if obs.page_index is not None and obs.page_total is not None
            else "1/1"
        )
        rule_entry = f"{obs.title}({page_tag}): {obs.rule_summary}"[:160]
        if rule_entry not in self.harvested_rules:
            self.harvested_rules.append(rule_entry)
            if len(self.harvested_rules) > 8:
                del self.harvested_rules[0]
        if notebook is not None:
            fact_key = f"教学:{obs.title[:16]}({page_tag})"[:32]
            notebook.update_facts({fact_key: obs.rule_summary[:120]})

        decision = skills.AgentDecision(
            observation=f"精读局内教学 {obs.title} ({page_tag}): {obs.rule_summary[:90]}",
            proposal=obs.next_proposal,
            screen_kind="menu",
        )
        return changed, decision
