"""Dynamic ModeCard mounting/unmounting and in-game tutorial harvesting."""

from __future__ import annotations

from collections import deque
from collections.abc import Sequence

from bellis_common import agent_events as ev

import bellis_game.perception as vision
import bellis_game.skills as skills
from bellis_game.io import RingFrame

from .advisor_schema import CandidateHypothesis
from .notebook import SessionNotebook


class ModeRouter:
    """Detect active sub-mode from OCR/VLM screen anchors and harvest in-game tutorial pages."""

    def __init__(self, cards: Sequence[vision.ModeCard] = ()) -> None:
        self._cards = tuple(cards)
        self.active_card: vision.ModeCard | None = None
        self.screen_anchor: str = ""
        self.harvested_rules: list[str] = []
        self._tutorial_attempts: dict[str, int] = {}
        self._pending_lessons: list[tuple[str, str, str, str]] = []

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

    def record_hypothesis(self, hyp: CandidateHypothesis) -> bool:
        """Bind an Advisor troubleshooting hypothesis to active (mode_id, screen_anchor)."""
        mode_id = (hyp.mode_id or self.active_mode_id).strip()[:48]
        anchor = (hyp.screen_anchor or self.screen_anchor).strip()[:64]
        content = hyp.content.strip()[:160]
        if not (mode_id and anchor and content):
            return False
        item = (mode_id, anchor, content, hyp.kind)
        if item not in self._pending_lessons:
            self._pending_lessons.append(item)
            if len(self._pending_lessons) > 8:
                del self._pending_lessons[0]
        return True

    def record_scoped_hints(
        self,
        mode_id: str,
        anchor: str,
        hints: Sequence[str] = (),
        avoid: Sequence[str] = (),
    ) -> None:
        """Track recalled scoped lessons so milestone pass/fail feeds 4-state auto-promotion."""
        m_id = mode_id.strip()[:48]
        s_anc = anchor.strip()[:64]
        if not (m_id and s_anc):
            return
        for text in hints:
            clean = text.strip()[:160]
            if clean and (m_id, s_anc, clean, "tip") not in self._pending_lessons:
                self._pending_lessons.append((m_id, s_anc, clean, "tip"))
        for text in avoid:
            clean = text.strip()[:160]
            if clean and (m_id, s_anc, clean, "avoid") not in self._pending_lessons:
                self._pending_lessons.append((m_id, s_anc, clean, "avoid"))

    def settle_lessons(self, goal_id: str, *, verified: bool) -> tuple[ev.LessonOutcome, ...]:
        """Drain active scoped candidates/recalls into deterministic LessonOutcome wire events."""
        if not self._pending_lessons:
            return ()
        cur_mode = self.active_mode_id
        outcomes: list[ev.LessonOutcome] = []
        remaining: list[tuple[str, str, str, str]] = []
        for m_id, anchor, content, kind in self._pending_lessons:
            if not cur_mode or m_id == cur_mode:
                outcomes.append(ev.LessonOutcome(goal_id, m_id, anchor, content, kind, verified))
            else:
                remaining.append((m_id, anchor, content, kind))
        self._pending_lessons = remaining
        return tuple(outcomes)


def scan_dialogue_context(
    ocr: vision.OcrEngine, frame: RingFrame, story_buffer: deque[str]
) -> tuple[vision.DialogueObservation | None, dict[str, object] | None]:
    diag = vision.extract_dialogue_scene(ocr, frame)
    if diag is None or diag.is_tutorial:
        return diag, None
    line = diag.formatted_line
    if line and (not story_buffer or story_buffer[-1] != line):
        story_buffer.append(line)
    if diag.choices:
        return diag, {
            "recent_dialogue": list(story_buffer)[-15:],
            "dialogue_choices": list(diag.choices),
        }
    return diag, None
