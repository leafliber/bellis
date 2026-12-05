"""Session-scoped working memory, verified facts, and generic gameplay agenda."""

from __future__ import annotations

import json
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Literal

from bellis_common import agent_events as ev

from bellis_game.perception import AgendaActivity

type ActivityStatus = Literal["pending", "active", "done", "skipped"]

_UNRECOVERABLE_STUCK = frozenset(
    {"cancelled", "no_fresh_frame", "decision_unavailable", "rejected", "loop_error"}
)
_MAX_FACTS = 12


def is_recoverable_stuck(reason: str, detail: str) -> bool:
    if reason == "vlm_error":
        return detail.startswith(("vlm:schema_error", "vlm:invalid_json", "vlm:truncated"))
    return reason not in _UNRECOVERABLE_STUCK


@dataclass
class AgendaItem:
    """Mutable per-session state for one game-agnostic agenda activity."""

    id: str
    title: str
    goal: str
    done_when: str = ""
    repeatable: bool = False
    status: ActivityStatus = "pending"
    note: str = ""
    rounds: int = 0

    def to_prompt_dict(self) -> dict[str, object]:
        data: dict[str, object] = {"id": self.id, "title": self.title, "status": self.status}
        if self.done_when:
            data["done_when"] = self.done_when
        if self.repeatable:
            data["repeatable"] = True
        if self.note:
            data["note"] = self.note[:80]
        return data

    def to_wire_dict(self) -> dict[str, str]:
        return {
            "id": self.id[:32],
            "title": self.title[:48],
            "status": self.status,
            "note": self.note[:60],
        }


@dataclass
class SessionNotebook:
    """Compact session memory, verified facts, and optional multi-activity agenda."""

    objective: str
    autonomous: bool = False
    strategy: str = ""
    plan: deque[str] = field(default_factory=lambda: deque(maxlen=6))
    completed: deque[str] = field(default_factory=lambda: deque(maxlen=12))
    failed: deque[str] = field(default_factory=lambda: deque(maxlen=6))
    hints: deque[str] = field(default_factory=lambda: deque(maxlen=8))
    avoid: deque[str] = field(default_factory=lambda: deque(maxlen=8))
    facts: dict[str, str] = field(default_factory=dict[str, str])
    agenda: list[AgendaItem] = field(default_factory=list[AgendaItem])

    @classmethod
    def from_goal(
        cls, goal: ev.GoalSet, *, agenda: Sequence[AgendaActivity] = ()
    ) -> SessionNotebook:
        nb = cls(objective=goal.description.strip(), autonomous=goal.autonomous)
        nb.add_constraints(goal.hints, goal.avoid)
        if goal.autonomous and agenda:
            nb.seed_agenda(agenda)
        return nb

    @staticmethod
    def _merge(target: deque[str], items: Sequence[str]) -> None:
        existing = {x.casefold().replace(" ", "") for x in target}
        for raw in items:
            text = " ".join(raw.split())[:160].strip()
            key = text.casefold().replace(" ", "")
            if text and key not in existing:
                target.append(text)
                existing.add(key)

    def seed_agenda(self, activities: Sequence[AgendaActivity]) -> None:
        if self.agenda or not activities:
            return
        self.agenda = [
            AgendaItem(a.id, a.title, a.goal, a.done_when, a.repeatable) for a in activities[:12]
        ]
        self._activate_next()

    def active_activity(self) -> AgendaItem | None:
        return next((item for item in self.agenda if item.status == "active"), None)

    def _activate_next(self) -> AgendaItem | None:
        for want_repeatable in (False, True):
            for item in self.agenda:
                if item.status == "pending" and item.repeatable == want_repeatable:
                    item.status = "active"
                    return item
        for item in self.agenda:
            if item.repeatable and item.status != "skipped":
                item.status = "active"
                return item
        return None

    def has_alternate_activity(self) -> bool:
        current = self.active_activity()
        return any(
            item is not current and (item.status == "pending" or item.repeatable)
            for item in self.agenda
        )

    def select_activity(self, activity_id: str) -> AgendaItem | None:
        target = next((item for item in self.agenda if item.id == activity_id), None)
        if target is None or target.status == "active":
            return target
        if target.status == "done" and not target.repeatable:
            return None
        if current := self.active_activity():
            current.status = "pending"
        target.status = "active"
        target.note = ""
        return target

    def advance_activity(
        self, outcome: Literal["done", "skipped"], note: str = "", *, next_id: str = ""
    ) -> AgendaItem | None:
        clean_note = " ".join(note.split())[:80].strip()
        if current := self.active_activity():
            current.note = clean_note
            if outcome == "done":
                current.rounds += 1
                self.record_completed(current.title, clean_note or "completed")
            else:
                self.record_failed(current.title, "skipped", clean_note or "skipped")
            current.status = outcome
        self.plan.clear()
        self.failed.clear()
        if next_id:
            chosen = self.select_activity(next_id)
            if chosen is not None:
                return chosen
        return self._activate_next()

    def update_facts(self, patch: Mapping[str, str | None]) -> bool:
        changed = False
        for raw_k, raw_v in patch.items():
            key = " ".join(raw_k.split())[:32].strip()
            if not key:
                continue
            if raw_v is None or not raw_v.strip():
                if key in self.facts:
                    del self.facts[key]
                    changed = True
                continue
            val = " ".join(raw_v.split())[:80].strip()
            if self.facts.get(key) != val:
                if key not in self.facts and len(self.facts) >= _MAX_FACTS:
                    self.facts.pop(next(iter(self.facts)))
                self.facts[key] = val
                changed = True
        return changed

    def add_constraints(self, hints: Sequence[str] = (), avoid: Sequence[str] = ()) -> None:
        self._merge(self.hints, hints)
        self._merge(self.avoid, avoid)

    def set_plan(
        self, steps: Sequence[str], *, extra_avoid: Sequence[str] = (), strategy: str = ""
    ) -> None:
        self.plan.clear()
        for step in steps[:5]:
            if text := " ".join(step.split())[:140].strip():
                self.plan.append(text)
        if strategy:
            self.strategy = " ".join(strategy.split())[:240].strip()
        if extra_avoid:
            self._merge(self.avoid, extra_avoid)

    def active_milestone(self) -> str:
        if self.plan:
            return self.plan[0]
        if act := self.active_activity():
            return act.goal
        return self.objective

    def record_completed(self, milestone: str, evidence: str) -> None:
        if self.plan and self.plan[0] == milestone:
            self.plan.popleft()
        clean_ev = " ".join(evidence.split())[:80].strip()
        summary = f"{milestone[:60]} -> {clean_ev}".strip(" ->")
        if summary and summary not in self.completed:
            self.completed.append(summary)

    def record_failed(self, milestone: str, reason: str, detail: str) -> None:
        clean_detail = " ".join(detail.split())[:60].strip()
        summary = f"{milestone[:50]} ({reason}: {clean_detail})"
        if summary not in self.failed:
            self.failed.append(summary)

    def wire_payload(self) -> tuple[str, str]:
        agenda_json = (
            json.dumps(
                [item.to_wire_dict() for item in self.agenda],
                ensure_ascii=False,
                separators=(",", ":"),
            )
            if self.agenda
            else ""
        )
        facts_json = (
            json.dumps(self.facts, ensure_ascii=False, separators=(",", ":")) if self.facts else ""
        )
        return agenda_json, facts_json

    def to_prompt_dict(self, *, omit_active: bool = False) -> dict[str, object]:
        data: dict[str, object] = {"objective": self.objective}
        if self.autonomous:
            data["mode"] = "autonomous_agenda"
        if act := self.active_activity():
            data["active_activity"] = {
                "id": act.id, "title": act.title, "goal": act.goal,
                **({"done_when": act.done_when} if act.done_when else {}),
                **({"repeatable": True} if act.repeatable else {}),
            }  # fmt: skip
        if self.agenda and not omit_active:
            data["agenda"] = [item.to_prompt_dict() for item in self.agenda]
        if self.facts:
            data["facts"] = dict(self.facts)
        if self.strategy:
            data["strategy"] = self.strategy
        upcoming = list(self.plan)[1:] if omit_active else list(self.plan)
        if upcoming:
            data["upcoming_plan"] = upcoming
        if self.completed:
            data["completed"] = list(self.completed)
        if self.failed:
            data["failed_attempts"] = list(self.failed)
        return data


@dataclass
class ContinuousState:
    """Milestone progress, activity-skip isolation, and recoverable-stuck bookkeeping."""

    notebook: SessionNotebook
    per_milestone_steps: int
    max_consecutive_stuck: int
    milestones_done: int = 0
    milestone_steps: int = 0
    milestone_actions: int = 0
    consecutive_stuck: int = 0
    consecutive_skipped: int = 0
    zero_action_done: int = 0

    def can_continue(self, goal: ev.GoalSet) -> bool:
        return True if self.notebook.autonomous else self.milestones_done < goal.max_steps

    def prompt_goal(self, goal: ev.GoalSet) -> ev.GoalSet:
        return ev.GoalSet(
            goal.goal_id,
            self.notebook.active_milestone(),
            max_steps=self.per_milestone_steps,
            timeout_s=goal.timeout_s,
            hints=tuple(self.notebook.hints)[-8:],
            avoid=tuple(self.notebook.avoid)[-8:],
            continuous=True,
            autonomous=self.notebook.autonomous,
        )

    def on_milestone_done(
        self, goal: ev.GoalSet, evidence: str, *, has_advisor: bool
    ) -> tuple[bool, str, tuple[str, str] | None]:
        milestone = self.notebook.active_milestone()
        self.milestones_done += 1
        self.consecutive_stuck = self.consecutive_skipped = 0
        self.zero_action_done = self.zero_action_done + 1 if self.milestone_actions == 0 else 0
        self.milestone_steps = self.milestone_actions = 0
        self.notebook.record_completed(milestone, evidence)
        label = (
            f"完成 {self.milestones_done}"
            if self.notebook.autonomous
            else (f"完成 {self.milestones_done}/{goal.max_steps}")
        )
        summary = f"{label}: {evidence}"
        if not self.notebook.autonomous and self.milestones_done >= goal.max_steps:
            return True, summary, None
        if self.zero_action_done >= 2 and has_advisor:
            self.zero_action_done = 0
            return False, summary, ("stuck", "repeated zero-action done without acting")
        if not self.notebook.plan:
            return False, summary, ("next_milestone", "")
        return False, summary, None

    def on_stuck(self, stuck: ev.GoalStuck, *, has_advisor: bool) -> str | None:
        if not is_recoverable_stuck(stuck.reason, stuck.detail):
            return None
        self.notebook.record_failed(self.notebook.active_milestone(), stuck.reason, stuck.detail)
        self.consecutive_stuck += 1
        if self.consecutive_stuck > (self.max_consecutive_stuck if has_advisor else 2):
            return None
        self.milestone_steps = self.milestone_actions = 0
        return "need_advisor" if stuck.reason == "need_advisor" else "stuck"

    def note_replan(self, prev_milestone: str, stuck_reason: str) -> None:
        if (
            stuck_reason.startswith(("max_steps_exceeded:", "wait_limit:"))
            and self.notebook.active_milestone() != prev_milestone
        ):
            self.consecutive_stuck = 0

    def resolve_terminal(
        self,
        goal: ev.GoalSet,
        terminal: ev.GoalCompleted | ev.GoalStuck,
        *,
        steps: int,
        last_frame: int | None,
        has_advisor: bool,
        on_milestone: Callable[[int, str], None],
    ) -> tuple[ev.LoopOutcome | None, tuple[str, str] | None, bool]:
        if isinstance(terminal, ev.GoalCompleted):
            done_all, summary, adv_req = self.on_milestone_done(
                goal, terminal.evidence, has_advisor=has_advisor
            )
            on_milestone(self.milestones_done, summary)
            if done_all:
                return (
                    ev.GoalCompleted(goal.goal_id, terminal.evidence, steps, last_frame or 0),
                    None,
                    True,
                )
            return None, adv_req, True
        trigger = self.on_stuck(terminal, has_advisor=has_advisor)
        if trigger is None:
            if (
                self.notebook.autonomous
                and is_recoverable_stuck(terminal.reason, terminal.detail)
                and self.notebook.has_alternate_activity()
                and self.consecutive_skipped < 1
            ):
                self.consecutive_skipped += 1
                self.consecutive_stuck = self.milestone_steps = self.milestone_actions = 0
                nxt = self.notebook.advance_activity(
                    "skipped", f"{terminal.reason}: {terminal.detail}"
                )
                if nxt is not None:
                    return None, ("next_activity", f"skipped after {terminal.reason}"), True
            return terminal, None, False
        if not has_advisor and self.notebook.plan:
            self.notebook.plan.popleft()
        return None, (trigger, f"{terminal.reason}: {terminal.detail}"), True
