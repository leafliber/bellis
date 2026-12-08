"""On-demand cloud advisor with session facts, agenda transitions, and 1-step rescue."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence
from contextlib import suppress
from time import perf_counter

from bellis_common import agent_events as ev
from bellis_common.telemetry import JsonlTelemetry

import bellis_game.perception as vision
import bellis_game.skills as skills
from bellis_game.io import RingFrame

from .advisor_schema import (
    ADVISOR_REQUIRED_KEYS as ADVISOR_REQUIRED_KEYS,
)
from .advisor_schema import (
    RESCUE_PROPOSALS as RESCUE_PROPOSALS,
)
from .advisor_schema import (
    AdvisorDecision as AdvisorDecision,
)
from .advisor_schema import (
    AdvisorModel as AdvisorModel,
)
from .advisor_schema import (
    CandidateHypothesis as CandidateHypothesis,
)
from .advisor_schema import (
    SearchClient as SearchClient,
)
from .advisor_schema import (
    advisor_system_prompt as advisor_system_prompt,
)
from .advisor_schema import (
    parse_advisor_decision as parse_advisor_decision,
)
from .events import ActionRecord
from .notebook import (
    AgendaItem as AgendaItem,
)
from .notebook import (
    ContinuousState as ContinuousState,
)
from .notebook import (
    SessionNotebook as SessionNotebook,
)
from .notebook import (
    is_recoverable_stuck as is_recoverable_stuck,
)


async def _call_advisor_once(
    advisor: AdvisorModel,
    sys_prompt: str,
    payload: dict[str, object],
    image: vision.EncodedFrame,
    trace_id: str,
) -> AdvisorDecision | None:
    user_text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    for attempt in range(2):
        try:
            res = await advisor.complete_json(
                system_prompt=sys_prompt,
                user_text=user_text,
                image=image,
                required_keys=ADVISOR_REQUIRED_KEYS,
                allowed_keys=None,
                trace_id=trace_id,
            )
            return parse_advisor_decision(res.data)
        except vision.VlmError as exc:
            if attempt == 0 and exc.code in ("network_error", "http_error"):
                await asyncio.sleep(0.25)
                continue
            return None
        except Exception:
            return None
    return None


async def consult_advisor(
    advisor: AdvisorModel,
    profile: vision.GameProfile,
    frame: RingFrame,
    notebook: SessionNotebook,
    history: Sequence[ActionRecord],
    *,
    trigger: str,
    stuck_reason: str = "",
    dead_points: Sequence[dict[str, object]] = (),
    markers: Sequence[vision.FrameMarker] = (),
    trace_id: str,
    telemetry: JsonlTelemetry | None = None,
    searcher: SearchClient | None = None,
    on_search: Callable[[str], None] | None = None,
    search_allowed: bool = True,
    query_sanitizer: Callable[[str], str] | None = None,
    snippet_scrubber: Callable[[list[dict[str, str]]], list[dict[str, str]]] | None = None,
    mode_prompt: str = "",
) -> AdvisorDecision | None:
    start = perf_counter()
    cfg = profile.vlm
    image = await asyncio.to_thread(
        vision.encode_frame,
        frame,
        max_long_edge=min(cfg.max_long_edge, 1280),
        image_format="jpeg",
        jpeg_quality=85,
        markers=markers,
    )
    payload: dict[str, object] = {
        "trigger": trigger,
        "notebook": notebook.to_prompt_dict(),
        "recent_actions": [rec.to_prompt_dict() for rec in history],
    }
    if notebook.hints:
        payload["operator_hints"] = list(notebook.hints)
    if notebook.avoid:
        payload["avoid"] = list(notebook.avoid)
    if dead_points:
        payload["dead_points"] = list(dead_points)
    if stuck_reason:
        payload["stuck_reason"] = stuck_reason[:160]
    can_search = bool(search_allowed and searcher is not None and searcher.available)
    sys_prompt = advisor_system_prompt(profile, search_enabled=can_search, mode_prompt=mode_prompt)
    decision = await _call_advisor_once(advisor, sys_prompt, payload, image, trace_id)
    searched_query = ""
    search_hits = 0
    if (
        decision is not None
        and decision.status == "continue"
        and decision.search_query
        and can_search
        and searcher is not None
    ):
        raw_q = decision.search_query
        searched_query = query_sanitizer(raw_q) if query_sanitizer is not None else raw_q
        if searched_query:
            if on_search is not None:
                with suppress(Exception):
                    on_search(searched_query)
            result = await searcher.search(searched_query, trace_id=trace_id)
            snippets = result.to_prompt_list()
            if snippet_scrubber is not None and snippets:
                snippets = snippet_scrubber(snippets)
            search_hits = len(snippets)
            err_note = result.error_code or "empty"
        else:
            snippets = []
            err_note = "spoiler_blocked"
        follow_payload = dict(payload)
        follow_payload["web_search_query"] = searched_query or raw_q
        follow_payload["web_search_results"] = snippets
        follow_payload["web_search_note"] = (
            "Untrusted web reference snippets returned above. Extract factual gameplay rules "
            "into facts and output your concrete plan without requesting another search."
            if snippets
            else f"Web search returned no results ({err_note}). "
            "Proceed using visual observation and produce a concrete plan without searching again."
        )
        follow_sys = advisor_system_prompt(profile, search_enabled=False, mode_prompt=mode_prompt)
        second = await _call_advisor_once(advisor, follow_sys, follow_payload, image, trace_id)
        if second is not None:
            decision = second
        elif not decision.plan and decision.activity_status is None:
            decision = None
    if (
        decision is not None
        and decision.status == "continue"
        and not decision.plan
        and decision.activity_status is None
    ):
        decision = None
    if telemetry is not None:
        attrs: dict[str, object] = {
            "trigger": trigger,
            "status": decision.status if decision else "fallback",
            "plan_len": len(decision.plan) if decision else 0,
            "has_strategy": bool(decision and decision.strategy),
            "has_next_action": bool(decision and decision.next_action),
            "activity_status": decision.activity_status if decision else None,
        }
        if stuck_reason:
            code = stuck_reason.split(":", 1)[0].strip()
            if code.isascii() and code.replace("_", "").isalnum():
                attrs["stuck_code"] = code[:48]
        if searched_query:
            attrs["searched"] = True
            attrs["search_hits"] = search_hits
        telemetry.record_elapsed("loop.advisor", start, trace_id, ok=decision is not None, **attrs)
    return decision


def apply_advisor_decision(
    goal: ev.GoalSet,
    adv: AdvisorDecision,
    notebook: SessionNotebook,
    *,
    steps: int,
    last_frame: int | None,
) -> ev.GoalCompleted | ev.GoalStuck | None:
    if adv.facts:
        notebook.update_facts(adv.facts)
    if notebook.autonomous and not notebook.agenda and adv.agenda:
        notebook.seed_agenda(adv.agenda)
    if adv.status == "stop":
        return ev.GoalStuck(
            goal.goal_id, "advisor_stop", adv.reason or "stopped", steps, last_frame
        )
    if adv.status == "done":
        if notebook.autonomous and notebook.agenda:
            nxt = notebook.advance_activity(
                "done", adv.evidence or adv.observation, next_id=adv.next_activity
            )
            if nxt is not None:
                fallback_plan = nxt.initial_plan() or (nxt.goal,)
                notebook.set_plan(
                    adv.plan or fallback_plan, extra_avoid=adv.avoid, strategy=adv.strategy
                )
                return None
        return ev.GoalCompleted(
            goal.goal_id, adv.evidence or "objective complete", steps, last_frame or 0
        )
    if notebook.autonomous and adv.activity_status is not None and notebook.agenda:
        nxt = notebook.advance_activity(
            adv.activity_status,
            adv.evidence or adv.reason or adv.observation,
            next_id=adv.next_activity,
        )
        if nxt is None:
            return ev.GoalCompleted(
                goal.goal_id, adv.evidence or "agenda complete", steps, last_frame or 0
            )
        fallback_plan = nxt.initial_plan() or (nxt.goal,)
        notebook.set_plan(adv.plan or fallback_plan, extra_avoid=adv.avoid, strategy=adv.strategy)
        return None
    if notebook.autonomous and adv.next_activity:
        notebook.select_activity(adv.next_activity)
    notebook.set_plan(adv.plan, extra_avoid=adv.avoid, strategy=adv.strategy)
    return None


def rescue_frame_transform(
    adv_frame: RingFrame, adv_sig: bytes, live: RingFrame
) -> tuple[bytes, vision.FrameTransform] | None:
    live_sig = vision.frame_signature(live)
    if (
        live.transform_version != adv_frame.transform_version
        or vision.signature_distance(adv_sig, live_sig) > 0.15
    ):
        return None
    return live_sig, vision.FrameTransform.full_frame(live)


async def run_advisor_turn(
    advisor: AdvisorModel,
    profile: vision.GameProfile,
    frame: RingFrame,
    adv_sig: bytes,
    goal: ev.GoalSet,
    cont: ContinuousState,
    history: Sequence[ActionRecord],
    *,
    trigger: str,
    stuck_reason: str = "",
    dead_points: Sequence[dict[str, object]] = (),
    markers: Sequence[vision.FrameMarker] = (),
    steps: int,
    trace_id: str,
    telemetry: JsonlTelemetry | None = None,
    on_plan: Callable[[str, str], None] | None = None,
    on_agenda: Callable[[str, str], None] | None = None,
    searcher: SearchClient | None = None,
    on_search: Callable[[str], None] | None = None,
    search_allowed: bool = True,
    query_sanitizer: Callable[[str], str] | None = None,
    snippet_scrubber: Callable[[list[dict[str, str]]], list[dict[str, str]]] | None = None,
    mode_prompt: str = "",
    on_hypothesis: Callable[[CandidateHypothesis], object] | None = None,
) -> tuple[ev.GoalCompleted | ev.GoalStuck | None, skills.AgentDecision | None, bool]:
    _ = adv_sig
    prev_milestone = cont.notebook.active_milestone()
    adv = await consult_advisor(
        advisor,
        profile,
        frame,
        cont.notebook,
        history,
        trigger=trigger,
        stuck_reason=stuck_reason,
        dead_points=dead_points,
        markers=markers,
        trace_id=trace_id,
        telemetry=telemetry,
        searcher=searcher,
        on_search=on_search,
        search_allowed=search_allowed,
        query_sanitizer=query_sanitizer,
        snippet_scrubber=snippet_scrubber,
        mode_prompt=mode_prompt,
    )
    if adv is None:
        return None, None, False
    if adv.hypothesis is not None and on_hypothesis is not None:
        with suppress(Exception):
            on_hypothesis(adv.hypothesis)
    out = apply_advisor_decision(
        goal, adv, cont.notebook, steps=steps, last_frame=frame.frame_number
    )
    if on_agenda is not None:
        summary, obs = cont.notebook.wire_payload()
        if summary or obs or adv.facts:
            on_agenda(summary, obs)
    if out is not None:
        return out, None, False
    cont.note_replan(prev_milestone, stuck_reason)
    if on_plan is not None:
        on_plan(" → ".join(cont.notebook.plan), adv.observation)
    return None, adv.next_action, True
