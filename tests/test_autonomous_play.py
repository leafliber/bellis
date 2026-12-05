"""Slice D tests: autonomous play loop, stuck-retry budget, race fix, and memory hygiene."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from time import perf_counter_ns

import pytest
from bellis_common import agent_events as ev
from bellis_common import permit
from bellis_common.permit import PermitMethods
from bellis_game.io import RingFrame
from bellis_game.io import protocol as rpc
from bellis_game.perception import encode_frame
from bellis_game.skills import (
    ClickProposal,
    DoneProposal,
    ExecutionStatus,
    ProposalError,
    WaitProposal,
    parse_agent_decision,
)
from bellis_host import ConsoleConfig, DirectorConfig, HostApp, HostConfig, StageConfig
from bellis_host.director_llm import should_attach_vision
from bellis_host.game_knowledge import AUTONOMOUS_OBJECTIVE_DESC
from bellis_host.memory import is_transient_gameplay_log
from test_director_vision_and_replace import Studio, TurnModel, login
from test_director_vision_and_replace import studio as studio
from test_fast_loop import DONE, GOAL, Model
from test_game_agent_session import ACK, COMPLETED, STUCK, running
from test_host_game_integration import agent
from test_host_game_permit import pipe, respond, start_capture, until
from test_skills import KEY, PRODUCER, setup_executor
from test_stage_and_speech import Voice


def _rect_frame(num: int, *, top_rows: int = 0, top_shade: int = 220, bg: int = 80) -> RingFrame:
    row_bytes = 100 * 4
    pixels = bytes([top_shade]) * (top_rows * row_bytes) + bytes([bg]) * (
        (100 - top_rows) * row_bytes
    )
    return RingFrame(num, perf_counter_ns(), 1, 100, 100, row_bytes, pixels)


def test_executor_ignores_stale_generation_releases_only() -> None:
    executor, _, _ = setup_executor(_rect_frame(2))

    def rel(
        reason: rpc.ReleaseReason,
        gen: int,
        *,
        pid: str = PRODUCER.id,
        ver: rpc.ReleaseVerification = rpc.ReleaseVerification.VERIFIED,
    ) -> rpc.InputReleasedParams:
        return rpc.InputReleasedParams(10, None, reason, rpc.Producer(pid, gen), 1000, ver, ())

    for reason in (rpc.ReleaseReason.GENERATION_REVOKED, rpc.ReleaseReason.PRODUCER_CHANGED):
        executor.on_released(rel(reason, PRODUCER.generation - 1))
        assert not executor.control_released

    # Different producer id or fatal verification must never be ignored.
    executor.on_released(
        rel(rpc.ReleaseReason.GENERATION_REVOKED, PRODUCER.generation - 1, pid="other")
    )
    assert executor.control_released

    fatal_exec, _, _ = setup_executor(_rect_frame(2))
    fatal_exec.on_released(
        rel(
            rpc.ReleaseReason.GENERATION_REVOKED,
            PRODUCER.generation - 1,
            ver=rpc.ReleaseVerification.RESIDUAL,
        )
    )
    assert fatal_exec.control_released

    same_gen, _, _ = setup_executor(_rect_frame(2))
    same_gen.on_released(rel(rpc.ReleaseReason.GENERATION_REVOKED, PRODUCER.generation))
    assert same_gen.control_released


def test_executor_preserves_focus_lost_over_followup_lease_revoked() -> None:
    executor, _, _ = setup_executor(_rect_frame(2))
    focus = rpc.InputReleasedParams(
        10, 1, rpc.ReleaseReason.FOCUS_LOST, PRODUCER, 1000, rpc.ReleaseVerification.VERIFIED, ()
    )
    revoked = rpc.InputReleasedParams(
        11,
        1,
        rpc.ReleaseReason.LEASE_REVOKED,
        PRODUCER,
        1005,
        rpc.ReleaseVerification.VERIFIED,
        (),
    )
    executor.on_released(focus)
    executor.on_released(revoked)
    assert executor.last_release is not None
    assert executor.last_release.reason == rpc.ReleaseReason.FOCUS_LOST

    # Fatal verification must still escalate over a latched focus_lost.
    fatal = rpc.InputReleasedParams(
        12,
        1,
        rpc.ReleaseReason.LEASE_REVOKED,
        PRODUCER,
        1010,
        rpc.ReleaseVerification.RESIDUAL,
        (),
    )
    executor.on_released(fatal)
    assert executor.last_release.verification == rpc.ReleaseVerification.RESIDUAL


async def test_focus_lost_echoed_lease_revoked_preserves_auto_resume(studio: Studio) -> None:
    app, _ = studio
    game = app.game_permit
    async with pipe(game) as peer:
        await start_capture(peer, game)
        respond(peer, PermitMethods.LEASE_RENEW)
        revoke = respond(peer, PermitMethods.LEASE_REVOKE)
        game.set_auto_resume(True, idle_s=2.0)
        token = await game.arm_input()
        focus = rpc.InputReleasedParams(
            20,
            token,
            rpc.ReleaseReason.FOCUS_LOST,
            None,
            1000,
            rpc.ReleaseVerification.VERIFIED,
            (),
        )
        peer.notify(PermitMethods.INPUT_RELEASED, focus.to_dict())
        await until(lambda: revoke.called)
        # Simulate realtime-core broadcasting LEASE_REVOKED right after Host's pause().
        echoed = rpc.InputReleasedParams(
            21,
            token,
            rpc.ReleaseReason.LEASE_REVOKED,
            None,
            1005,
            rpc.ReleaseVerification.VERIFIED,
            (),
        )
        peer.notify(PermitMethods.INPUT_RELEASED, echoed.to_dict())
        await asyncio.sleep(0.05)
        assert game.snapshot().last_release_reason == "focus_lost"
        # Returning focus and idling must auto-resume cleanly.
        focused = permit.HealthParams(
            3,
            permit.CaptureState.CAPTURING,
            permit.CaptureState.IDLE,
            False,
            None,
            None,
            None,
            permit.LeaseStatus.REVOKED,
            0,
            target_focused=True,
            human_idle_ms=2500,
        )
        peer.notify(PermitMethods.HEALTH, focused.to_dict())
        await until(lambda: game.armed)


def test_vlm_parser_strips_think_block() -> None:
    from bellis_game.perception.vlm import parse_strict_json_object

    parsed = parse_strict_json_object(
        '<think>locate target icon at 835,345</think>\n{"observation":"ok","action":"done"}'
    )
    assert parsed == {"observation": "ok", "action": "done"}


async def test_replace_goal_survives_delayed_old_generation_release() -> None:
    model = Model((DONE, DONE))
    model.gate = asyncio.Event()
    async with running(model) as (link, core, events):
        assert await link.send_command(GOAL) == ACK
        await model.called.wait()
        replacement = replace(GOAL, goal_id="second", replace_active=True)
        model.called.clear()
        assert await link.send_command(replacement) == ACK
        old = await events.get()
        assert isinstance(old, ev.GoalStuck) and (old.reason, old.detail) == (
            "cancelled",
            "replaced",
        )
        await model.called.wait()
        # Simulate realtime-core delivering gen 1's verification right after gen 2 starts.
        core.session.on_released(
            rpc.InputReleasedParams(
                99,
                None,
                rpc.ReleaseReason.GENERATION_REVOKED,
                rpc.Producer(ev.GAME_AGENT_ROLE, 1),
                perf_counter_ns(),
                rpc.ReleaseVerification.VERIFIED,
                (),
            )
        )
        model.gate.set()
        done = await events.get()
        assert isinstance(done, ev.GoalCompleted) and done.goal_id == "second"


async def test_baseline_cap_preserves_real_ui_transition() -> None:
    before = _rect_frame(1, top_rows=0)
    # 5% transient animation during VLM inference; click then changes 6% of pixels.
    baseline = _rect_frame(2, top_rows=5)
    after = _rect_frame(3, top_rows=6)
    executor, _, _ = setup_executor(baseline, after)
    outcome = await executor.execute_input(
        KEY, before_frame=before, transform=encode_frame(before).transform
    )
    assert outcome.status == ExecutionStatus.VERIFIED_CHANGED
    assert outcome.change_level == "major"
    assert outcome.baseline_ratio == pytest.approx(0.05)


def test_parse_decision_tolerates_benign_metadata_and_empty_unused_fields() -> None:
    click = parse_agent_decision(
        {
            "observation": "按钮可见",
            "action": "click",
            "nx": 0.5,
            "ny": 0.5,
            "target": "合成",
            "reason": "点击合成按钮",
            "key": "",
            "evidence": "",
        }
    )
    assert click.proposal == ClickProposal(0.5, 0.5, "合成")
    waited = parse_agent_decision(
        {
            "observation": "动画中",
            "action": "wait",
            "duration_ms": 500,
            "expected_effect": "弹窗结束",
            "target": "",
        }
    )
    assert waited.proposal == WaitProposal(500)
    done = parse_agent_decision(
        {"observation": "已获得道具", "action": "done", "evidence": "弹窗可见", "reason": "完成"}
    )
    assert done.proposal == DoneProposal("弹窗可见")
    with pytest.raises(ProposalError, match=r"^unexpected fields for click: key$"):
        parse_agent_decision(
            {
                "observation": "screen",
                "action": "click",
                "nx": 0.5,
                "ny": 0.5,
                "target": "ok",
                "key": "esc",
            }
        )
    with pytest.raises(ProposalError, match=r"^unexpected fields for done: <invalid>$"):
        parse_agent_decision(
            {"observation": "screen", "action": "done", "evidence": "ok", "SECRET KEY\n": "x"}
        )
    with pytest.raises(ProposalError, match="^invalid reason$"):
        parse_agent_decision(
            {
                "observation": "screen",
                "action": "click",
                "nx": 0.5,
                "ny": 0.5,
                "target": "ok",
                "reason": 1,
            }
        )


async def test_arm_without_objective_starts_autonomous_play(studio: Studio) -> None:
    app, model = studio
    browser = await login(app.console)
    fast = Model((DONE, DONE))
    fast.gate = asyncio.Event()
    async with agent(app, fast), pipe(app.game_permit) as peer:
        await start_capture(peer, app.game_permit)
        respond(peer, PermitMethods.LEASE_RENEW)
        respond(peer, PermitMethods.LEASE_REVOKE)
        # Clicking arm when not focused queues waiting_focus with autonomous play armed.
        code, res = await browser.api("/api/game/arm", {"wait_for_focus": True})
        assert code == 200 and res["status"] == "waiting_focus"
        assert app.game.objective_snapshot() is None

        # When game gains focus and human idles, permit arms and directly dispatches continuous play
        # to bellis_game WITHOUT waking SlowDirector!
        health = permit.HealthParams(
            2,
            permit.CaptureState.CAPTURING,
            permit.CaptureState.IDLE,
            False,
            None,
            None,
            None,
            permit.LeaseStatus.REVOKED,
            0,
            target_focused=True,
            human_idle_ms=3000,
        )
        peer.notify(PermitMethods.HEALTH, health.to_dict())
        await until(lambda: app.game_permit.armed)
        await fast.called.wait()
        assert len(model.calls) == 0
        obj = app.game.objective_snapshot()
        assert obj is not None
        assert obj["autonomous"] is True and obj["auto_continue"] is True
        assert obj["description"] == AUTONOMOUS_OBJECTIVE_DESC

        # Disarming halts autonomous auto_continue; cancelling/re-arming resumes directly.
        assert (await browser.api("/api/game/disarm", {}))[0] == 200
        assert (await browser.api("/api/game/cancel", {}))[0] == 200
        await until(lambda: app.game_link.snapshot().active_goal_id is None)
        obj = app.game.objective_snapshot()
        assert obj is not None and obj["auto_continue"] is False

        fast.called.clear()
        code, res = await browser.api("/api/game/arm", {"wait_for_focus": True})
        assert code == 200 and res["status"] == "armed"
        await fast.called.wait()
        assert len(model.calls) == 0
        obj = app.game.objective_snapshot()
        assert obj is not None and obj["auto_continue"] is True
        assert (await browser.api("/api/game/cancel", {}))[0] == 200
        await until(lambda: app.game_link.snapshot().active_goal_id is None)

        # Passing auto_play=False does NOT start autonomous play when objective is cleared.
        assert (await browser.api("/api/game/objective", {"clear": True}))[0] == 200
        assert (await browser.api("/api/game/disarm", {}))[0] == 200
        assert (await browser.api("/api/game/arm", {"wait_for_focus": True, "auto_play": False}))[
            0
        ] == 200
        assert app.game.objective_snapshot() is None
        fast.gate.set()


def test_objective_progress_fail_closed_stuck_and_hint_recovery(studio: Studio) -> None:
    app, _ = studio
    app.game.set_objective("推进日常", auto_continue=True, max_auto_steps=5)
    # Milestone done advances progress while staying active.
    app.game.on_game_event(
        ev.StepProgress("g1", 1, 5, "step_done", "milestone", "完成里程碑 1", "done")
    )
    snap = app.game.objective_snapshot()
    assert snap is not None and snap["completed_steps"] == 1 and snap["auto_continue"] is True
    # Any non-replaced GoalStuck halts auto_continue immediately (fail-closed).
    app.game.on_game_event(replace(STUCK, detail="advisor exhausted"))
    snap = app.game.objective_snapshot()
    assert snap is not None and snap["auto_continue"] is False
    # Operator hint re-arms auto_continue when below max_auto_steps.
    app.game.add_operator_hint("先按 esc 退回主界面")
    snap = app.game.objective_snapshot()
    assert snap is not None and snap["auto_continue"] is True
    # Replaced cancel keeps auto_continue; operator_stop cancel halts immediately.
    app.game.on_game_event(replace(STUCK, reason="cancelled", detail="replaced"))
    assert (app.game.objective_snapshot() or {})["auto_continue"] is True
    app.game.on_game_event(replace(STUCK, reason="cancelled", detail="operator_stop"))
    assert (app.game.objective_snapshot() or {})["auto_continue"] is False
    # GoalCompleted finishes the objective and preserves completed milestones.
    app.game.add_operator_hint("继续")
    app.game.on_game_event(COMPLETED)
    snap = app.game.objective_snapshot()
    assert snap is not None and snap["completed_steps"] == 1 and snap["auto_continue"] is False


async def test_autonomous_throttled_commentary_and_read_only_director(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = TurnModel()
    cfg = HostConfig(
        db_path=tmp_path / "solo.sqlite3",
        stage=StageConfig(port=0),
        console=ConsoleConfig(port=0),
        enable_obs=False,
        enable_watchdog=False,
        director=DirectorConfig(batch_window_s=0.01, commentary_cooldown_s=30.0),
    )
    app = HostApp(cfg, tts=Voice(), llm=model)
    await app.start()
    try:
        app.safety.start_live()
        browser = await login(app.console)
        fast = Model((DONE,))
        fast.gate = asyncio.Event()
        async with agent(app, fast):
            monkeypatch.setattr(type(app.game_permit), "armed", property(lambda _: True))
            # Continuous objective dispatches directly to game-agent with 0 SlowDirector calls.
            code, _ = await browser.api(
                "/api/game/objective",
                {"description": "自主探索", "auto_continue": True, "max_auto_steps": 5},
            )
            assert code == 200
            await fast.called.wait()
            active_id = app.game_link.snapshot().active_goal_id
            assert active_id is not None
            assert len(model.calls) == 0

            # Live operator hint injects directly into bellis_game without waking SlowDirector.
            hint_code, _ = await browser.api("/api/game/hint", {"text": "优先开宝箱"})
            assert hint_code == 200
            await asyncio.sleep(0.05)
            assert len(model.calls) == 0

            # First highlight/milestone wakes SlowDirector for non-blocking read-only commentary
            # (with vision attached), while a second highlight inside cooldown is throttled!
            app.director.submit_game_event(ev.HighlightObserved(active_id, "发现宝箱", 1, 1))
            await until(lambda: len(model.calls) == 1)
            assert model.context()["trigger"] == "highlight"
            assert "image_base64" in model.calls[-1][-1]

            app.director.submit_game_event(
                ev.StepProgress(active_id, 1, 5, "step_done", "milestone", "完成 1/5", "done")
            )
            await asyncio.sleep(0.05)
            assert len(model.calls) == 1

            # Real viewer danmaku STILL wakes SlowDirector immediately, and any set_goal/
            # replace_goal/cancel_goal attempt is deterministically rejected (director_read_only).
            model.answers.append(
                {
                    "action": "silence",
                    "reason": "chat",
                    "game": {"command": "replace_goal", "description": "抢占", "goal_id": "hijack"},
                }
            )
            assert app.audience.ingest("v1", "观众", "这是哪里呀")
            res = await app.director.run_once()
            assert res.action == "silence"
            assert res.game_ack == ev.CommandAck(False, "director_read_only")
            assert app.game_link.snapshot().active_goal_id == active_id
            assert (await browser.api("/api/game/cancel", {}))[0] == 200
            fast.gate.set()
    finally:
        await app.close()


async def test_highlight_blocks_goal_collision_and_solo_turns_block_fake_memory(
    studio: Studio,
) -> None:
    app, model = studio
    fast = Model((DONE,))
    fast.gate = asyncio.Event()
    async with agent(app, fast):
        assert (await app.game.dispatch(GOAL)).accepted
        await fast.called.wait()
        # Highlight while a goal is active must NOT dispatch set_goal/replace_goal or fake memory.
        model.answers.append(
            {
                "action": "silence",
                "reason": "highlight",
                "memory": "观众喜欢轻松节奏，卡住的任务先跳过",
                "game": {
                    "command": "replace_goal",
                    "description": "错误打断",
                    "goal_id": "hijack",
                },
            }
        )
        app.director.submit_game_event(ev.HighlightObserved(GOAL.goal_id, "合出软糖", 2, 2))
        result = await app.director.run_once()
        assert result.action == "silence"
        assert result.game_ack == ev.CommandAck(False, "director_read_only")
        assert model.context()["trigger"] == "highlight"
        assert app.game_link.snapshot().active_goal_id == GOAL.goal_id
        assert not app.memory.list_recent()

        # Real viewer danmaku CAN still write public memory.
        assert app.audience.ingest("v1", "小茶", "我最喜欢流萤")
        model.answers.append({"action": "silence", "memory": "小茶最喜欢流萤"})
        assert (await app.director.run_once()).action == "silence"
        assert [m.content for m in app.memory.list_recent()] == ["小茶最喜欢流萤"]
        fast.gate.set()


def test_idle_vision_while_playing_and_legacy_transient_logs() -> None:
    idle_game = {"snapshot": {"active_goal_id": None}, "permit_armed": False, "objective": None}
    assert not should_attach_vision(
        "idle", (), idle_game, has_danmaku=False, last_vision_at=0, now=30
    )
    armed_game = {"snapshot": {"active_goal_id": None}, "permit_armed": True, "objective": None}
    assert should_attach_vision("idle", (), armed_game, has_danmaku=False, last_vision_at=0, now=30)
    assert not should_attach_vision(
        "idle", (), armed_game, has_danmaku=False, last_vision_at=25, now=30
    )
    for legacy in (
        "操作恢复,改从星轨航图低消耗副本开战,推进累计消灭敌人进度",
        "回应观众点击前往;改走星轨航图低消耗副本推进敌人进度4/20",
        "已回应自动战斗次数建议,准备查看每日实训第二任务进度并视情况领奖或补战斗",
    ):
        assert is_transient_gameplay_log(legacy)
    assert not is_transient_gameplay_log("委托和每日实训不一样,委托自己完成,不用等")


async def test_advising_warmup_commentary_and_autonomous_resume_past_max_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model = TurnModel()
    cfg = HostConfig(
        db_path=tmp_path / "adv.sqlite3",
        stage=StageConfig(port=0),
        console=ConsoleConfig(port=0),
        enable_obs=False,
        enable_watchdog=False,
        director=DirectorConfig(batch_window_s=0.01, commentary_cooldown_s=20.0),
    )
    app = HostApp(cfg, tts=Voice(), llm=model)
    await app.start()
    try:
        app.safety.start_live()
        fast = Model((DONE,))
        fast.gate = asyncio.Event()
        async with agent(app, fast):
            monkeypatch.setattr(type(app.game_permit), "armed", property(lambda _: True))
            assert (await app.game.dispatch(GOAL)).accepted
            await fast.called.wait()
            # Game-agent entering advising wakes SlowDirector in parallel with trigger="advising"
            # and attaches a live screen snapshot so the room stays lively.
            app.game_link._receive_event(  # pyright: ignore[reportPrivateUsage]
                ev.StepProgress(
                    GOAL.goal_id, 1, 5, "advising", "advisor", "会诊（stuck）"
                ).to_dict()
            )
            await until(lambda: len(model.calls) == 1)
            assert model.context()["trigger"] == "advising"
            assert "image_base64" in model.calls[-1][-1]
            fast.gate.set()

        # Autonomous objective past max_auto_steps (30+) still resumes after takeover.
        obj = app.game.set_objective(
            "自主玩", auto_continue=True, max_auto_steps=30, autonomous=True
        )
        for i in range(32):
            app.game.on_game_event(
                ev.StepProgress("g", i + 1, 30, "step_done", "milestone", f"完成 {i + 1}", "done")
            )
        snap = app.game.objective_snapshot()
        assert snap is not None and snap["completed_steps"] == 32 and obj.autonomous
        from bellis_common.permit import ReleaseReason, ReleaseVerification

        app.game.on_game_event(
            ev.ControlReleased("g", ReleaseReason.TAKEOVER, ReleaseVerification.VERIFIED, 32)
        )
        assert app.game.resume_objective_after_takeover() is True
    finally:
        await app.close()
