"""Tests for unified FastLoop continuous mode, SessionNotebook, advisor rescue, and HintUpdate."""

from __future__ import annotations

import asyncio
import json
from collections import deque
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from bellis_common import agent_events as ev
from bellis_common import launcher
from bellis_common.llm import default_llm_config
from bellis_common.telemetry import JsonlTelemetry
from bellis_game.io import protocol as rpc
from bellis_game.loop import (
    FastLoop,
    GameSession,
    GameSessionConfig,
    LoopControl,
    SessionNotebook,
)
from bellis_game.loop.advisor import parse_advisor_decision
from bellis_game.perception import (
    AgendaActivity,
    EncodedFrame,
    VlmClient,
    VlmError,
    VlmJsonResult,
)
from bellis_game.skills import ClickProposal, KeyProposal
from bellis_host import ConsoleConfig, DirectorConfig, HostApp, HostConfig, HostStore, StageConfig
from test_director_vision_and_replace import TurnModel, login
from test_fast_loop import CONFIG, DONE, KEY, PRODUCER, PROFILE, WAIT, Model, Session
from test_game_agent_session import ACK, running
from test_stage_and_speech import Voice

CLICK_BOX: dict[str, object] = {
    "action": "click",
    "bbox_2d": [400, 400, 440, 440],
    "target": "btn",
    "expected_effect": "open",
}


class FakeAdvisor:
    def __init__(self, *answers: dict[str, object] | Exception) -> None:
        self.answers: deque[dict[str, object] | Exception] = deque(answers)
        self.prompts: list[dict[str, Any]] = []
        self.routes: list[object] = []
        self.resets = 0

    def update_route(self, route: object) -> None:
        self.routes.append(route)

    def reset_health(self) -> None:
        self.resets += 1

    async def complete_json(
        self,
        *,
        system_prompt: str,
        user_text: str,
        image: EncodedFrame,
        required_keys: frozenset[str] = frozenset(),
        allowed_keys: frozenset[str] | None = None,
        trace_id: str | None = None,
    ) -> VlmJsonResult:
        assert "untrusted data" in system_prompt
        assert image.media_type == "image/jpeg"
        self.prompts.append(json.loads(user_text))
        ans = self.answers.popleft()
        if isinstance(ans, Exception):
            raise ans
        return VlmJsonResult(dict(ans), json.dumps(ans), "cloud-advisor", "stop", 15.0, None)


def test_session_notebook_tracks_completed_failed_and_deduped_constraints() -> None:
    goal = ev.GoalSet(
        "g1", "自主清日常", max_steps=10, hints=("按 f4 打开指南",), avoid=("勿点工具",)
    )
    nb = SessionNotebook.from_goal(goal)
    nb.set_plan(["打开指南", "领取活跃度"], extra_avoid=("勿点公告", "勿点工具"))
    assert nb.active_milestone() == "打开指南"
    nb.record_completed("打开指南", "已进入每日实训")
    assert nb.active_milestone() == "领取活跃度"
    nb.record_failed("领取活跃度", "state_loop", "点击反复切换")
    nb.add_constraints(hints=("按 f4 打开指南", "优先领右侧箱子"))
    prompt = nb.to_prompt_dict()
    assert prompt["objective"] == "自主清日常"
    assert prompt["upcoming_plan"] == ["领取活跃度"]
    assert prompt["completed"] == ["打开指南 -> 已进入每日实训"]
    assert prompt["failed_attempts"] == ["领取活跃度 (state_loop: 点击反复切换)"]
    assert list(nb.hints) == ["按 f4 打开指南", "优先领右侧箱子"]
    assert list(nb.avoid) == ["勿点工具", "勿点公告"]


async def test_unified_fastloop_continuous_runs_single_producer_and_on_demand_advisor() -> None:
    # Step 1 (milestone 1): KEY -> DONE; Step 2 (milestone 2): CLICK_BOX -> DONE.
    # Advisor is called on start (plans 2 milestones) and after plan empties (marks done).
    # Single Producer generation stays alive across all milestones without teardown!
    s = Session(KEY, DONE, CLICK_BOX, DONE)
    advisor = FakeAdvisor(
        {
            "observation": "overworld",
            "status": "continue",
            "plan": ["按 f4 打开指南", "点击领取奖励"],
            "avoid": ["不点游戏工具"],
        },
        {
            "observation": "all claimed",
            "status": "done",
            "evidence": "每日实训已全部领取",
        },
    )
    progress: list[ev.StepProgress] = []
    loop = FastLoop(
        s,
        s.frames,
        s.model,
        s.executor,
        PROFILE,
        PRODUCER,
        advisor=advisor,
        config=CONFIG,
        on_step=s.records.append,
        on_progress=progress.append,
    )
    goal = ev.GoalSet("auto-1", "自主清日常", max_steps=6, timeout_s=30.0, continuous=True)
    outcome = await loop.run_goal(goal, control=LoopControl())

    assert isinstance(outcome, ev.GoalCompleted)
    assert outcome.evidence == "每日实训已全部领取"
    assert outcome.steps_taken == 4
    # Single producer generation across the whole continuous run (revoked once on completion)!
    assert s.revoked == [PRODUCER.generation]
    # Advisor called ONLY twice (start + next_milestone), NOT on every single step!
    assert [p["trigger"] for p in advisor.prompts] == ["start", "next_milestone"]
    assert len(advisor.prompts[1]["notebook"]["completed"]) == 2
    # Local VLM received compact session context (active milestone omitted from upcoming_plan).
    first_local_prompt = json.loads(s.model.prompts[0])
    assert first_local_prompt["goal"] == "按 f4 打开指南"
    assert first_local_prompt["session"]["upcoming_plan"] == ["点击领取奖励"]
    last_local_prompt = json.loads(s.model.prompts[-1])
    assert last_local_prompt["session"]["completed"][0].startswith("按 f4 打开指南 -> ")
    assert "upcoming_plan" not in last_local_prompt["session"]
    assert len(last_local_prompt["history"]) >= 3
    assert any(p.phase == "advising" for p in progress)
    assert sum(1 for p in progress if p.action == "milestone" and p.status == "done") == 2


async def test_unified_fastloop_consults_advisor_on_stuck_and_executes_rescue_action(
    tmp_path: Path,
) -> None:
    # Milestone 1 triggers need_advisor -> advisor proposes recovery plan + 1-step click rescue!
    # Rescue executes through ActionExecutor, logs advisor_rescue telemetry, then local finishes!
    need_help: dict[str, object] = {
        "action": "stop",
        "reason": "need_advisor",
        "detail": "陌生弹窗",
    }
    path = tmp_path / "rescue.jsonl"
    s = Session(need_help, DONE)
    advisor = FakeAdvisor(
        {"observation": "start", "status": "continue", "plan": ["点开活动"]},
        {
            "observation": "popup visible",
            "status": "continue",
            "plan": ["确认弹窗已关闭"],
            "avoid": ["勿点弹窗外链"],
            "next_action": {
                "action": "click",
                "bbox_2d": [760, 340, 860, 400],
                "target": "传送",
                "expected_effect": "进入副本",
            },
        },
        {"observation": "done", "status": "done", "evidence": "已安全关闭并完成"},
    )
    with JsonlTelemetry(path) as telemetry:
        loop = FastLoop(
            s,
            s.frames,
            s.model,
            s.executor,
            PROFILE,
            PRODUCER,
            advisor=advisor,
            config=replace(CONFIG, max_frame_age_s=5.0),
            telemetry=telemetry,
            on_step=s.records.append,
        )
        goal = ev.GoalSet("auto-2", "自主探索", max_steps=5, timeout_s=30.0, continuous=True)
        outcome = await loop.run_goal(goal, control=LoopControl())

    assert isinstance(outcome, ev.GoalCompleted)
    assert [p["trigger"] for p in advisor.prompts] == ["start", "need_advisor", "next_milestone"]
    assert "need_advisor: 陌生弹窗" in advisor.prompts[1]["stuck_reason"]
    assert "勿点弹窗外链" in json.loads(s.model.prompts[-1])["avoid"]
    # Rescue click executed via ActionExecutor and appears in local VLM history + telemetry!
    assert len(s.blocks) == 1
    assert [r.action for r in s.records] == ["stop", "click", "done"]
    spans = [json.loads(line) for line in path.read_text("utf-8").splitlines()]
    assert any(
        row["span"] == "loop.step" and row["attrs"].get("advisor_rescue") is True for row in spans
    )
    assert any(
        row["span"] == "loop.advisor" and row["attrs"].get("has_next_action") is True
        for row in spans
    )


def test_parse_advisor_next_action_validation_and_safety_filters() -> None:
    # Valid click & key_press rescue actions parse through skills.parse_agent_decision.
    click_adv = parse_advisor_decision(
        {
            "observation": "survival index",
            "status": "continue",
            "plan": ["进入副本"],
            "next_action": {"action": "click", "bbox_2d": [700, 300, 800, 360], "target": "传送"},
        }
    )
    assert click_adv is not None and click_adv.next_action is not None
    assert isinstance(click_adv.next_action.proposal, ClickProposal)
    assert click_adv.next_action.proposal.nx == pytest.approx(0.75)

    key_adv = parse_advisor_decision(
        {
            "observation": "menu",
            "status": "continue",
            "plan": ["退回大世界"],
            "next_action": {"action": "key_press", "key": "esc"},
        }
    )
    assert key_adv is not None and key_adv.next_action is not None
    assert key_adv.next_action.proposal == KeyProposal("esc")

    # Disallowed actions (done/stop/ask_decision) or invalid coords are dropped safely while
    # preserving the rest of the advisor plan.
    for bad in (
        {"action": "done", "evidence": "fake"},
        {"action": "stop", "reason": "bad"},
        {"action": "ask_decision", "question": "q", "options": ["a", "b"]},
        {"action": "click", "x": 5000, "y": 500, "target": "oob"},
        "not-a-dict",
    ):
        adv = parse_advisor_decision(
            {"observation": "screen", "status": "continue", "plan": ["继续"], "next_action": bad}
        )
        assert adv is not None and adv.next_action is None and adv.plan == ("继续",)


async def test_unified_fastloop_policy_blocks_unsafe_rescue_without_crashing() -> None:
    # Advisor next_action clicking top-right excluded zone is blocked by GameProfile policy;
    # the session records policy_blocked and lets local VLM proceed cleanly on the plan.
    s = Session(DONE)
    advisor = FakeAdvisor(
        {
            "observation": "menu",
            "status": "continue",
            "plan": ["安全推进"],
            "next_action": {"action": "click", "x": 990, "y": 5, "target": "close-corner"},
        },
        {"observation": "ok", "status": "done", "evidence": "安全完成"},
    )
    loop = FastLoop(
        s,
        s.frames,
        s.model,
        s.executor,
        PROFILE,
        PRODUCER,
        advisor=advisor,
        config=replace(CONFIG, max_frame_age_s=5.0),
        on_step=s.records.append,
    )
    outcome = await loop.run_goal(
        ev.GoalSet("safe-1", "安全测试", max_steps=3, timeout_s=30.0, continuous=True)
    )
    assert isinstance(outcome, ev.GoalCompleted)
    assert not s.blocks
    assert s.records[0].status == "policy_blocked"


async def test_unified_fastloop_detects_cross_milestone_state_loop() -> None:
    # A -> B (milestone 1 done) -> A (milestone 2 done) -> B triggers state_loop across
    # milestones because StateLoopTracker persists inside the single FastLoop!
    s = Session(KEY, DONE, KEY, DONE, KEY, DONE)
    advisor = FakeAdvisor(
        {"observation": "start", "status": "continue", "plan": ["里程碑1", "里程碑2", "里程碑3"]},
        {"observation": "looping", "status": "continue", "plan": ["换新策略"]},
        {"observation": "done", "status": "done", "evidence": "跨里程碑环路已纠偏完成"},
    )
    loop = FastLoop(
        s,
        s.frames,
        s.model,
        s.executor,
        PROFILE,
        PRODUCER,
        advisor=advisor,
        config=replace(CONFIG, max_frame_age_s=5.0),
    )
    outcome = await loop.run_goal(
        ev.GoalSet("loop-1", "跨里程碑检测", max_steps=6, timeout_s=30.0, continuous=True)
    )
    assert isinstance(outcome, ev.GoalCompleted)
    assert [p["trigger"] for p in advisor.prompts] == ["start", "stuck", "next_milestone"]
    assert "state_loop" in advisor.prompts[1]["stuck_reason"]
    assert s.revoked == [PRODUCER.generation]


async def test_unified_fastloop_degrades_gracefully_when_advisor_fails() -> None:
    s = Session(DONE, DONE)
    advisor = FakeAdvisor(VlmError("timeout", "cloud timed out"), VlmError("network_error", "down"))
    loop = FastLoop(
        s,
        s.frames,
        s.model,
        s.executor,
        PROFILE,
        PRODUCER,
        advisor=advisor,
        config=replace(CONFIG, max_frame_age_s=5.0),
    )
    goal = ev.GoalSet("auto-3", "单本地推进", max_steps=2, timeout_s=30.0, continuous=True)
    outcome = await loop.run_goal(goal, control=LoopControl())
    assert isinstance(outcome, ev.GoalCompleted) and outcome.steps_taken == 2


async def test_game_session_routes_advisor_slot_and_live_hint_update() -> None:
    model = Model((WAIT, DONE))
    model.gate = asyncio.Event()
    advisor = FakeAdvisor(
        {"observation": "screen", "status": "continue", "plan": ["执行第一步"]},
        {"observation": "done", "status": "done", "evidence": "完成"},
    )
    # Build GameSession with advisor attached via running helper pattern.
    async with running(model) as (link, core, events):
        core.session._advisor = advisor  # pyright: ignore[reportPrivateUsage]
        slow_route = default_llm_config().resolve_slot("slow_director")
        ack = await link.push_llm_route(slow_route)
        assert ack == ACK
        assert advisor.routes == [slow_route]

        goal = ev.GoalSet("auto-4", "持续探索", max_steps=4, timeout_s=30.0, continuous=True)
        assert await link.send_command(goal) == ACK
        await model.called.wait()
        # Live HintUpdate injects directly into SessionNotebook without cancelling the goal.
        hint_ack = await link.send_command(
            ev.HintUpdate(hints=("先领左上角邮箱",), avoid=("勿点社区",))
        )
        assert hint_ack == ACK
        model.gate.set()
        advising_start = await events.get()
        assert isinstance(advising_start, ev.StepProgress) and advising_start.action == "advisor"
        milestone = await events.get()
        assert isinstance(milestone, ev.StepProgress) and milestone.action == "milestone"
        advising_next = await events.get()
        assert isinstance(advising_next, ev.StepProgress) and advising_next.action == "advisor"
        outcome = await events.get()
        assert isinstance(outcome, ev.GoalCompleted) and outcome.goal_id == "auto-4"
        assert "先领左上角邮箱" in advisor.prompts[-1]["operator_hints"]
        assert "勿点社区" in advisor.prompts[-1]["avoid"]


def test_agent_events_hint_update_and_continuous_goal_wire_roundtrip() -> None:
    raw_goal = ev.GoalSet(
        "g1", "自主游玩", max_steps=10, timeout_s=600.0, continuous=True
    ).to_dict()
    parsed_goal = ev.parse_slow_command(raw_goal)
    assert isinstance(parsed_goal, ev.GoalSet) and parsed_goal.continuous is True
    # Legacy payload without 'continuous' defaults to False.
    legacy = dict(raw_goal)
    del legacy["continuous"]
    parsed_legacy = ev.parse_slow_command(legacy)
    assert isinstance(parsed_legacy, ev.GoalSet) and parsed_legacy.continuous is False

    hint = ev.HintUpdate(hints=("走左边",), avoid=("勿点网页",))
    assert ev.parse_slow_command(hint.to_dict()) == hint
    assert ev.StepProgress("g1", 1, 10, "advising", "advisor", "会诊").phase == "advising"
    assert isinstance(GameSessionConfig(), GameSessionConfig)
    assert GameSession is not None
    with pytest.raises(ev.ProtocolError):
        ev.HintUpdate(hints=("",))


def test_vlm_client_defaults_fast_vlm_temperature_and_caps_max_tokens() -> None:
    cfg = default_llm_config()
    fast_route = cfg.resolve_slot("fast_vlm")
    first = fast_route.candidates[0]
    null_temp = replace(
        fast_route,
        candidates=(replace(first, model=replace(first.model, temperature=None)),),
    )
    client = VlmClient(null_temp)
    assert client._client.route.candidates[0].model.temperature == 0.2  # pyright: ignore[reportPrivateUsage]

    explicit_temp = replace(
        fast_route,
        candidates=(replace(first, model=replace(first.model, temperature=0.3)),),
    )
    client.update_route(explicit_temp)
    assert client._client.route.candidates[0].model.temperature == 0.3  # pyright: ignore[reportPrivateUsage]

    slow_route = cfg.resolve_slot("slow_director")
    s_first = slow_route.candidates[0]
    slow_null = replace(
        slow_route,
        candidates=(
            replace(s_first, model=replace(s_first.model, temperature=None, max_tokens=4096)),
        ),
    )
    advisor_client = VlmClient(slow_null, max_tokens_cap=1200)
    assert advisor_client._client.route.candidates[0].model.temperature is None  # pyright: ignore[reportPrivateUsage]
    assert advisor_client._client.route.candidates[0].model.max_tokens == 1200  # pyright: ignore[reportPrivateUsage]
    advisor_client.update_route(slow_null)
    assert advisor_client._client.route.candidates[0].model.max_tokens == 1200  # pyright: ignore[reportPrivateUsage]


async def test_autonomous_vlm_error_skips_advisor_and_zero_action_done_escalates() -> None:
    # Local vlm_error must exit cleanly without calling Cloud Advisor.
    s_err = Session(
        VlmError("http_503", "busy", status_code=503),
        VlmError("http_503", "busy", status_code=503),
        VlmError("http_503", "busy", status_code=503),
    )
    adv_err = FakeAdvisor({"observation": "start", "status": "continue", "plan": ["打开指南"]})
    loop_err = FastLoop(
        s_err,
        s_err.frames,
        s_err.model,
        s_err.executor,
        PROFILE,
        PRODUCER,
        advisor=adv_err,
        config=CONFIG,
    )
    out = await loop_err.run_goal(
        ev.GoalSet("err-1", "日常", max_steps=4, timeout_s=30.0, continuous=True),
        control=LoopControl(),
    )
    assert isinstance(out, ev.GoalStuck) and out.reason == "vlm_error"
    assert [p["trigger"] for p in adv_err.prompts] == ["start"]

    # Model-output schema_error MUST escalate to Cloud Advisor (not abort the session),
    # and Cloud Advisor retries once on transient network_error before succeeding!
    s_schema = Session(
        VlmError("schema_error", "bad", schema_issue="missing_required"),
        VlmError("schema_error", "bad", schema_issue="missing_required"),
        VlmError("schema_error", "bad", schema_issue="missing_required"),
        DONE,
    )
    adv_recover = FakeAdvisor(
        VlmError("network_error", "transient blip"),
        {"observation": "start", "status": "continue", "plan": ["打开指南"]},
        {"observation": "recovered", "status": "continue", "plan": ["完成"]},
        {"observation": "all done", "status": "done", "evidence": "恢复并完成"},
    )
    loop_rec = FastLoop(
        s_schema,
        s_schema.frames,
        s_schema.model,
        s_schema.executor,
        PROFILE,
        PRODUCER,
        advisor=adv_recover,
        config=replace(CONFIG, max_frame_age_s=5.0),
    )
    out_rec = await loop_rec.run_goal(
        ev.GoalSet("rec-1", "日常", max_steps=4, timeout_s=30.0, continuous=True),
        control=LoopControl(),
    )
    assert isinstance(out_rec, ev.GoalCompleted) and out_rec.evidence == "恢复并完成"
    assert [p["trigger"] for p in adv_recover.prompts] == [
        "start",
        "start",
        "stuck",
        "next_milestone",
    ]

    # Two consecutive 0-action done milestones must escalate to Cloud Advisor & record facts.
    s_zero = Session(DONE, DONE)
    adv_zero = FakeAdvisor(
        {
            "observation": "start",
            "status": "continue",
            "plan": ["第一步", "第二步", "第三步"],
            "facts": {"指南快捷键": "按 f4 可直接打开指南界面"},
        },
        {"observation": "verified", "status": "done", "evidence": "经云端核实已完成"},
    )
    progress: list[ev.StepProgress] = []
    loop2 = FastLoop(
        s_zero,
        s_zero.frames,
        s_zero.model,
        s_zero.executor,
        PROFILE,
        PRODUCER,
        advisor=adv_zero,
        config=CONFIG,
        on_progress=progress.append,
    )
    out2 = await loop2.run_goal(
        ev.GoalSet("zero-1", "日常", max_steps=6, timeout_s=30.0, continuous=True),
        control=LoopControl(),
    )
    assert isinstance(out2, ev.GoalCompleted) and out2.evidence == "经云端核实已完成"
    assert [p["trigger"] for p in adv_zero.prompts] == ["start", "stuck"]
    assert "zero-action" in adv_zero.prompts[1]["stuck_reason"]
    assert (
        json.loads(s_zero.model.prompts[0])["session"]["facts"]["指南快捷键"]
        == "按 f4 可直接打开指南界面"
    )
    assert any(p.action == "plan" and "第一步 → 第二步 → 第三步" in p.summary for p in progress)


async def test_reset_history_store_console_api_and_cli_preserves_audit_and_tokens(
    tmp_path: Path,
) -> None:
    db = tmp_path / "reset.sqlite3"
    with HostStore(db) as store:
        tok1 = store.next_lease_token("game.input")
        store.upsert_public_memory("小茶喜欢流萤", "v1", "小茶", "", "director", max_entries=50)
        store.upsert_game_knowledge(
            game_id="hsr", content="按 f4 打开指南", kind="tip", source="operator", max_entries=50
        )
        before_events = len(store.list_events())
        cleared = store.clear_memories(clear_knowledge=False)
        assert cleared == {"public_memories": 1, "game_knowledge": 0}
        assert store.count_public_memories() == 0
        assert len(store.list_game_knowledge()) == 1
        assert store.current_lease_token("game.input") == tok1
        events = store.list_events()
        assert len(events) == before_events + 1 and events[-1].event_type == "memory.reset"

    # Console API blocks reset while LIVE, allows when paused, and supports clear_knowledge.
    cfg = HostConfig(
        db_path=db,
        stage=StageConfig(port=0),
        console=ConsoleConfig(port=0),
        enable_obs=False,
        enable_watchdog=False,
        director=DirectorConfig(batch_window_s=0.01),
    )
    app = HostApp(cfg, tts=Voice(), llm=TurnModel())
    await app.start()
    try:
        browser = await login(app.console)
        app.memory.remember("阿明喜欢看模拟宇宙", viewer_name="阿明")
        app.safety.start_live()
        code, body = await browser.api("/api/control/reset-history", {"clear_knowledge": False})
        assert code == 409 and body["reason"] == "reset_requires_not_live"
        app.safety.pause_live(reason="test")
        assert (await browser.api("/api/control/reset-history", {"clear_knowledge": 1}))[0] == 400
        code, body = await browser.api("/api/control/reset-history", {"clear_knowledge": True})
        assert code == 200 and body == {
            "ok": True,
            "cleared": {"public_memories": 1, "game_knowledge": 1},
        }
        assert not app.memory.list_recent() and not app.game_knowledge.list_recent()
    finally:
        await app.close()

    # Startup flags (--reset-memory / --reset-all) propagate through launcher and HostApp.
    args_mem = launcher.build_parser().parse_args(["all", "--reset-memory"])
    assert "--reset-memory" in launcher._host_live_args(args_mem)  # pyright: ignore[reportPrivateUsage]
    args_all = launcher.build_parser().parse_args(["live", "--reset-all"])
    assert "--reset-all" in launcher._host_live_args(args_all)  # pyright: ignore[reportPrivateUsage]

    with HostStore(db) as store:
        store.upsert_public_memory("测试记忆", "", "", "", "director", max_entries=50)
        store.upsert_game_knowledge(
            game_id="hsr", content="按 m 打开地图", kind="tip", source="advisor", max_entries=50
        )
    app2 = HostApp(replace(cfg, reset_memory_on_start=True), tts=Voice(), llm=TurnModel())
    await app2.start()
    try:
        assert not app2.memory.list_recent()
        assert len(app2.game_knowledge.list_recent()) == 1
    finally:
        await app2.close()


async def test_continuous_waits_checkpoint_reset_and_advisor_no_timeout_retry() -> None:
    # 1) Long waits (e.g. auto-battle) must not burn per_milestone_steps (4); 6 waits + DONE works.
    s_wait = Session(WAIT, WAIT, WAIT, WAIT, WAIT, WAIT, DONE)
    adv_wait = FakeAdvisor(
        {"observation": "combat", "status": "continue", "plan": ["等待自动战斗结束"]},
        {"observation": "victory", "status": "done", "evidence": "战斗结束"},
    )
    loop_w = FastLoop(
        s_wait,
        s_wait.frames,
        s_wait.model,
        s_wait.executor,
        PROFILE,
        PRODUCER,
        advisor=adv_wait,
        config=replace(CONFIG, max_frame_age_s=10.0),
        per_milestone_steps=4,
        max_consecutive_stuck=1,
    )
    out_w = await loop_w.run_goal(
        ev.GoalSet("wait-1", "刷副本", max_steps=6, timeout_s=30.0, continuous=True),
        control=LoopControl(),
    )
    assert isinstance(out_w, ev.GoalCompleted)
    assert [p["trigger"] for p in adv_wait.prompts] == ["start", "next_milestone"]

    # 2) Budget checkpoint replanning to a NEW milestone resets consecutive_stuck so a later real
    # stuck still consults Advisor instead of aborting early.
    class ProgressSession(Session):
        async def submit_action_block(self, block: rpc.ActionBlock) -> rpc.ActionSubmitResult:
            res = await super().submit_action_block(block)
            assert self.frames.frame is not None
            val = (block.seq * 29) % 250
            self.frames.frame = replace(self.frames.frame, pixels=bytes([val] * 128))
            return res

    space: dict[str, object] = {"action": "key_press", "key": "space"}
    s_prog = ProgressSession(space, space, space, space, space, space, space, space, DONE)
    adv_prog = FakeAdvisor(
        {"observation": "s0", "status": "continue", "plan": ["阶段一"]},
        {"observation": "s1", "status": "continue", "plan": ["阶段二"]},
        {"observation": "s2", "status": "continue", "plan": ["阶段三"]},
        {"observation": "done", "status": "done", "evidence": "全部完成"},
    )
    loop_p = FastLoop(
        s_prog,
        s_prog.frames,
        s_prog.model,
        s_prog.executor,
        PROFILE,
        PRODUCER,
        advisor=adv_prog,
        config=CONFIG,
        per_milestone_steps=4,
        max_consecutive_stuck=1,
    )
    out_p = await loop_p.run_goal(
        ev.GoalSet("prog-1", "多阶段推进", max_steps=6, timeout_s=30.0, continuous=True),
        control=LoopControl(),
    )
    assert isinstance(out_p, ev.GoalCompleted) and out_p.evidence == "全部完成"
    assert [p["trigger"] for p in adv_prog.prompts] == ["start", "stuck", "stuck", "next_milestone"]
    assert "max_steps_exceeded" in adv_prog.prompts[1]["stuck_reason"]
    assert "max_steps_exceeded" in adv_prog.prompts[2]["stuck_reason"]

    # 3) Advisor timeout must NOT trigger an immediate 2nd 30s retry (falls back after 1 attempt).
    s_to = Session(DONE)
    adv_to = FakeAdvisor(VlmError("timeout", "slow cloud"))
    loop_to = FastLoop(
        s_to,
        s_to.frames,
        s_to.model,
        s_to.executor,
        PROFILE,
        PRODUCER,
        advisor=adv_to,
        config=CONFIG,
    )
    out_to = await loop_to.run_goal(
        ev.GoalSet("to-1", "单步", max_steps=1, timeout_s=30.0, continuous=True),
        control=LoopControl(),
    )
    assert isinstance(out_to, ev.GoalCompleted)
    assert len(adv_to.prompts) == 1


async def test_autonomous_agenda_facts_skip_isolation_and_host_sync(tmp_path: Path) -> None:
    from bellis_host.director_llm import build_messages
    from bellis_host.game_knowledge import AUTONOMOUS_OBJECTIVE_DESC

    activities = (
        AgendaActivity("daily", "每日实训", "完成每日实训", done_when="500/500"),
        AgendaActivity("stamina", "清理体力", "消耗体力"),
        AgendaActivity("quest", "任务探索", "推进当前任务", repeatable=True),
    )
    goal = ev.GoalSet(
        "auto-1", AUTONOMOUS_OBJECTIVE_DESC, max_steps=1, continuous=True, autonomous=True
    )
    nb = SessionNotebook.from_goal(goal, agenda=activities)
    act = nb.active_activity()
    assert act is not None and act.id == "daily"
    assert nb.update_facts({"每日活跃度": "500/500", "体力": "20/300"})
    assert nb.update_facts({"体力": None}) and nb.facts == {"每日活跃度": "500/500"}

    # End-to-end autonomous FastLoop:
    # 1) Start immediately on daily (skips redundant startup advisor when [[agenda]] is loaded!)
    #    -> DONE -> advisor marks daily done + updates facts -> moves to stamina
    # 2) Stamina hits 2 consecutive stucks (> max_consecutive_stuck=1) -> skipped cleanly to quest
    # 3) Repeatable quest completes a round and reactivates itself; then advisor stops cleanly.
    prof = replace(PROFILE, agenda=activities)
    s_auto = Session(
        KEY,
        DONE,
        {"action": "stop", "reason": "need_advisor"},
        {"action": "stop", "reason": "need_advisor"},
        KEY,
        DONE,
    )
    adv = FakeAdvisor(
        {
            "observation": "500/500 claimed",
            "status": "continue",
            "activity_status": "done",
            "evidence": "500/500 已领",
            "facts": {"活跃度": "500/500 已领"},
            "plan": ["进入副本清体力"],
        },
        {"observation": "still stuck", "status": "continue", "plan": ["重试副本"]},
        {"observation": "switched to quest", "status": "continue", "plan": ["打开任务列表"]},
        {
            "observation": "quest round 1 done",
            "status": "done",
            "evidence": "完成第一阶段",
            "plan": ["继续下一阶段探索"],
        },
        {"observation": "operator wrap", "status": "stop", "reason": "done_for_test"},
    )
    prog: list[ev.StepProgress] = []
    loop = FastLoop(
        s_auto,
        s_auto.frames,
        s_auto.model,
        s_auto.executor,
        prof,
        PRODUCER,
        advisor=adv,
        config=CONFIG,
        max_consecutive_stuck=1,
        on_progress=prog.append,
    )
    # Inject one extra DONE for the reactivated repeatable quest round before advisor stops.
    s_auto.model.answers.append(DONE)
    out = await loop.run_goal(goal, control=LoopControl())
    assert isinstance(out, ev.GoalStuck) and out.reason == "advisor_stop"
    assert adv.prompts[0]["trigger"] == "next_milestone"
    agenda_events = [p for p in prog if p.action == "agenda"]
    assert agenda_events
    last_agenda = json.loads(agenda_events[-1].summary)
    by_id = {item["id"]: item["status"] for item in last_agenda}
    assert by_id == {"daily": "done", "stamina": "skipped", "quest": "active"}
    assert json.loads(agenda_events[-1].observation) == {"活跃度": "500/500 已领"}
    from bellis_host.game_link import _parse_agenda, _parse_facts  # pyright: ignore[reportPrivateUsage]

    parsed_agenda = _parse_agenda(agenda_events[-1].summary)
    assert [item["status"] for item in parsed_agenda] == ["done", "skipped", "active"]
    assert _parse_facts(agenda_events[-1].observation) == (
        {"key": "活跃度", "value": "500/500 已领"},
    )
    assert _parse_facts("") == ()

    # Host GameLink parses agenda/facts into snapshot; Console API accepts autonomous objective;
    # SlowDirector prompt exposes agenda/facts and proactive vote freedom.
    cfg = HostConfig(
        db_path=tmp_path / "auto.sqlite3",
        stage=StageConfig(port=0),
        console=ConsoleConfig(port=0),
        enable_obs=False,
        enable_watchdog=False,
        director=DirectorConfig(batch_window_s=0.05),
    )
    app = HostApp(cfg, tts=Voice(), llm=TurnModel())
    await app.start()
    try:
        browser = await login(app.console)
        code, body = await browser.api(
            "/api/game/objective", {"autonomous": True, "description": "", "auto_continue": True}
        )
        assert code == 200 and body["objective"]["autonomous"] is True
        assert body["objective"]["description"] == AUTONOMOUS_OBJECTIVE_DESC
        msgs = build_messages(
            "贝莉",
            "idle",
            (),
            (),
            None,
            None,
            game=app.game.director_context(()),
        )
        assert "agenda" in msgs[0]["content"] and "session_facts" in msgs[0]["content"]
        assert "不限于 pending_decision" in msgs[0]["content"]
    finally:
        await app.close()


async def test_advisor_dead_click_rescue_filtered_and_autonomous_ignores_short_timeout() -> None:
    from bellis_game.loop.guards import SessionGuards
    from bellis_game.perception import frame_signature

    s = Session({"action": "stop", "reason": "need_advisor"}, DONE)
    guards = SessionGuards()
    assert s.frames.frame is not None
    sig = frame_signature(s.frames.frame)
    guards.mark_dead(sig, 0.25, 0.25, "dead_tab", reason="no_visual_change")
    adv = FakeAdvisor(
        {
            "observation": "start",
            "status": "continue",
            "plan": ["点菜单"],
        },
        {
            "observation": "stuck on dead tab",
            "status": "continue",
            "plan": ["换方法"],
            "next_action": {
                "action": "click",
                "x": 250,
                "y": 250,
                "target": "dead_tab",
            },
        },
        {"observation": "finished", "status": "done", "evidence": "ok"},
    )
    loop = FastLoop(
        s,
        s.frames,
        s.model,
        s.executor,
        PROFILE,
        PRODUCER,
        advisor=adv,
        config=CONFIG,
        guards=guards,
    )
    out = await loop.run_goal(
        ev.GoalSet("dead-rescue", "test", max_steps=3, timeout_s=30.0, continuous=True)
    )
    assert isinstance(out, ev.GoalCompleted)
    # Rescue click targeting a known dead point must be dropped before execution.
    assert not s.blocks

    # Autonomous goal with tiny timeout_s=0.02 must NOT terminate due to goal_timeout.
    async def slow_complete(**kwargs: object) -> object:
        await asyncio.sleep(0.05)
        return await orig(**kwargs)  # type: ignore[misc]

    s2 = Session(DONE)
    orig = s2.model.complete_json
    s2.model.complete_json = slow_complete  # type: ignore[method-assign]
    adv2 = FakeAdvisor({"observation": "done", "status": "stop", "reason": "wrapped"})
    prof = replace(PROFILE, agenda=(AgendaActivity("a1", "日常", "清日常"),))
    loop2 = FastLoop(
        s2, s2.frames, s2.model, s2.executor, prof, PRODUCER, advisor=adv2, config=CONFIG
    )
    out2 = await loop2.run_goal(
        ev.GoalSet(
            "auto-no-to", "auto", max_steps=1, timeout_s=0.02, continuous=True, autonomous=True
        )
    )
    assert isinstance(out2, ev.GoalStuck) and out2.reason == "advisor_stop"
