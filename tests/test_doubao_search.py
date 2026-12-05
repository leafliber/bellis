"""Tests for Doubao Search, two-stage advisor research, phase-change & notebook retention."""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx2
from bellis_common import agent_events as ev
from bellis_common.llm import (
    LlmConfigStore,
    LlmModelProfile,
    LlmProvider,
    LlmRegistryConfig,
    LlmRoutes,
    SlotRoute,
)
from bellis_common.permit_messages import InputReleasedParams, ReleaseReason, ReleaseVerification
from bellis_common.telemetry import JsonlTelemetry
from bellis_game.loop import FastLoop, LoopControl, cli
from bellis_game.perception import DOUBAO_SEARCH_URL, DoubaoSearchClient, SearchHit, SearchResult
from test_fast_loop import DONE, KEY, PRODUCER, PROFILE, WAIT, Model, Session
from test_game_agent_session import ACK, running
from test_single_loop_agent import FakeAdvisor


def _volc_route() -> Any:
    provider = LlmProvider(
        "volces-ark",
        "Volces Ark",
        "openai_chat",
        "https://ark.cn-beijing.volces.com/api/plan/v3",
        cred_targets=("llm.volces-ark.bellis",),
        api_key_env="ARK_TEST_KEY",
    )
    model = LlmModelProfile(
        "volces-ark/deepseek", provider.id, "deepseek-v4.1-flash", supports_vision=True
    )
    return LlmRegistryConfig(
        1, (provider,), (model,), LlmRoutes(SlotRoute(model.id), SlotRoute(model.id))
    ).resolve_slot("slow_director")


def _openai_route() -> Any:
    provider = LlmProvider(
        "openai",
        "OpenAI",
        "openai_chat",
        "https://api.openai.com/v1",
        cred_targets=("llm.openai.bellis",),
        api_key_env="OPENAI_TEST_KEY",
    )
    model = LlmModelProfile("openai/gpt", provider.id, "gpt-4o", supports_vision=True)
    return LlmRegistryConfig(
        1, (provider,), (model,), LlmRoutes(SlotRoute(model.id), SlotRoute(model.id))
    ).resolve_slot("slow_director")


async def test_doubao_search_client_protocol_cache_quota_and_key_isolation(tmp_path: Path) -> None:
    seen_requests: list[tuple[str, str, dict[str, Any]]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append((str(request.url), request.headers.get("Authorization", ""), body))
        if body["Query"] == "trigger-error":
            return httpx2.Response(
                200,
                json={
                    "ResponseMetadata": {"Error": {"Code": "10400", "Message": "bad query"}},
                    "Result": None,
                },
            )
        return httpx2.Response(
            200,
            json={
                "ResponseMetadata": {"RequestId": "req-1"},
                "Result": {
                    "ResultCount": 1,
                    "WebResults": [
                        {
                            "Id": "1",
                            "SortId": 1,
                            "Title": "崩坏星穹铁道货币战争攻略",
                            "SiteName": "米游社",
                            "Snippet": "备战阶段需把角色从备战席拖拽到前台或后台格子",
                            "Summary": (
                                "备战阶段点击战利品法球，用局内金币在商店买角色并拖拽上阵满编后再出战。"
                            ),
                            "PublishTime": "2026-12-01T10:00:00+08:00",
                            "AuthInfoLevel": 2,
                        }
                    ],
                },
            },
        )

    t_path = tmp_path / "search.jsonl"
    secret = "agent-plan-secret-key"
    with JsonlTelemetry(t_path) as telemetry:
        async with DoubaoSearchClient(
            route=_volc_route(),
            env={"ARK_TEST_KEY": secret},
            cred_reader=lambda _: None,
            transport=httpx2.MockTransport(handler),
            telemetry=telemetry,
            max_queries=2,
        ) as client:
            assert client.available is True
            r1 = await client.search("崩坏星穹铁道 货币战争 玩法", trace_id="t1")
            assert not r1.cached and r1.error_code is None and len(r1.hits) == 1
            assert "拖拽上阵" in r1.hits[0].summary
            # Cached query does not trigger a second HTTP call or consume quota.
            r2 = await client.search("  崩坏星穹铁道   货币战争 玩法 ", trace_id="t1")
            assert r2.cached and r2.hits == r1.hits and len(seen_requests) == 1
            # API error response fails closed gracefully.
            r3 = await client.search("trigger-error", trace_id="t1")
            assert r3.error_code == "api_error" and not r3.hits
            # Quota exhausted after 2 network requests.
            r4 = await client.search("third unique query", trace_id="t1")
            assert r4.error_code == "quota_exhausted"

    assert seen_requests[0][0] == DOUBAO_SEARCH_URL
    assert seen_requests[0][1] == f"Bearer {secret}"
    assert seen_requests[0][2]["SearchType"] == "web"
    assert seen_requests[0][2]["Industry"] == "game"
    raw_log = t_path.read_text(encoding="utf-8")
    assert secret not in raw_log
    assert any(json.loads(line)["span"] == "advisor.search" for line in raw_log.splitlines())

    # Non-Volcengine provider keys must NEVER be sent to Doubao Search.
    async with DoubaoSearchClient(
        route=_openai_route(),
        env={"OPENAI_TEST_KEY": "sk-openai-never-leak"},
        cred_reader=lambda _: None,
        transport=httpx2.MockTransport(handler),
    ) as non_volc:
        assert non_volc.available is False
        res = await non_volc.search("test")
        assert res.error_code == "missing_credentials"

    # Even if slow_director uses OpenAI, reuse enabled Volcengine provider key from LlmConfigStore.
    volc_provider = LlmProvider(
        "volces-ark",
        "Volces Ark",
        "openai_chat",
        "https://ark.cn-beijing.volces.com/api/plan/v3",
        cred_targets=("ark.bellis",),
        api_key_env="BELLIS_VLM_API_KEY",
    )
    openai_provider = LlmProvider(
        "openai",
        "OpenAI",
        "openai_chat",
        "https://api.openai.com/v1",
        cred_targets=("llm.openai.bellis",),
        api_key_env="OPENAI_TEST_KEY",
    )
    openai_model = LlmModelProfile("openai/gpt", openai_provider.id, "gpt-4o", supports_vision=True)
    store = LlmConfigStore(tmp_path / "llm_config.json")
    store.save(
        LlmRegistryConfig(
            1,
            (openai_provider, volc_provider),
            (openai_model,),
            LlmRoutes(SlotRoute(openai_model.id), SlotRoute(openai_model.id)),
        )
    )
    store_headers: list[str] = []

    def store_handler(request: httpx2.Request) -> httpx2.Response:
        store_headers.append(request.headers.get("Authorization", ""))
        return httpx2.Response(200, json={"ResponseMetadata": {}, "Result": {"WebResults": []}})

    creds = {"ark.bellis": "volc-credman-key", "llm.openai.bellis": "openai-never-use"}
    async with DoubaoSearchClient(
        route=store.load().resolve_slot("slow_director"),
        config_store=store,
        env={"OPENAI_TEST_KEY": "sk-openai-never-leak"},
        cred_reader=creds.get,
        transport=httpx2.MockTransport(store_handler),
    ) as from_store:
        assert from_store.available is True
        r_store = await from_store.search("崩坏星穹铁道 攻略")
        assert r_store.error_code is None
    assert store_headers == ["Bearer volc-credman-key"]


class FakeSearch:
    def __init__(self, hits: tuple[SearchHit, ...]) -> None:
        self.hits = hits
        self.queries: list[str] = []
        self.available = True

    async def search(
        self,
        query: str,
        *,
        count: int | None = None,
        industry: str = "game",
        trace_id: str | None = None,
    ) -> SearchResult:
        _ = count, industry, trace_id
        self.queries.append(query)
        return SearchResult(query, self.hits)


async def test_advisor_two_stage_search_and_phase_change_planning(tmp_path: Path) -> None:
    assert cli._ADVISOR_MAX_TOKENS >= 4096  # pyright: ignore[reportPrivateUsage]
    searcher = FakeSearch(
        (
            SearchHit(
                "货币战争机制",
                "Wiki",
                "先拾取法球，再点商店用局内金币买棋子并按前后台图标拖拽上阵至满编，最后点出战。",
            ),
        )
    )
    # Startup advisor requests web search -> receives snippets -> emits strategy + plan + facts.
    # Then local executes 3 waits + 1 major key transition -> triggers proactive `phase_change`!
    s = Session(WAIT, WAIT, WAIT, KEY, DONE)
    adv = FakeAdvisor(
        {
            "observation": "陌生自走棋备战界面，右侧很多球，下方有商店和备战角色",
            "status": "continue",
            "search_query": "崩坏星穹铁道 货币战争 玩法 上阵 法球",
        },
        {
            "observation": "已了解货币战争机制",
            "status": "continue",
            "strategy": "先等待本轮自动战斗结算，回到备战后满编再出战",
            "plan": ["等待战斗结束并点击继续"],
            "facts": {"模式": "货币战争", "规则": "需拖拽上阵满编"},
            "avoid": ["未满编前不要点出战"],
        },
        {
            "observation": "进入新一轮备战阶段",
            "status": "continue",
            "strategy": "先拾取法球再补满阵容",
            "plan": ["完成本轮备战确认"],
            "facts": {"阶段": "备战 1-2"},
        },
        {"observation": "完成", "status": "done", "evidence": "目标达成"},
    )
    progress: list[ev.StepProgress] = []
    emitted: list[ev.FastEvent] = []
    t_path = tmp_path / "adv_search.jsonl"
    with JsonlTelemetry(t_path) as telemetry:
        loop = FastLoop(
            s,
            s.frames,
            s.model,
            s.executor,
            PROFILE,
            PRODUCER,
            advisor=adv,
            searcher=searcher,
            config=replace(s.loop._config, max_frame_age_s=5.0),  # pyright: ignore[reportPrivateUsage]
            telemetry=telemetry,
            on_step=s.records.append,
            on_event=emitted.append,
            on_progress=progress.append,
        )
        goal = ev.GoalSet("chess-1", "打一局货币战争", max_steps=6, timeout_s=30.0, continuous=True)
        outcome = await loop.run_goal(goal, control=LoopControl())

    assert isinstance(outcome, ev.GoalCompleted)
    assert searcher.queries == ["崩坏星穹铁道 货币战争 玩法 上阵 法球"]
    assert any(p.phase == "advising" and p.action == "search" for p in progress)
    # Sequence: start(round1->search), start(round2 with hits), phase_change, next_milestone
    assert [p["trigger"] for p in adv.prompts] == [
        "start",
        "start",
        "phase_change",
        "next_milestone",
    ]
    assert "web_search_results" in adv.prompts[1]
    assert adv.prompts[1]["web_search_results"][0]["title"] == "货币战争机制"
    local_first = json.loads(s.model.prompts[0])
    assert local_first["session"]["strategy"].startswith("先等待")
    assert local_first["session"]["facts"]["规则"] == "需拖拽上阵满编"
    spans = [json.loads(line) for line in t_path.read_text(encoding="utf-8").splitlines()]
    assert any(
        row["span"] == "loop.advisor" and row["attrs"].get("search_hits") == 1 for row in spans
    )


async def test_game_session_retains_notebook_across_takeover_for_same_objective() -> None:
    model = Model((WAIT, DONE))
    adv = FakeAdvisor(
        {
            "observation": "start",
            "status": "continue",
            "strategy": "保持阵容策略",
            "plan": ["第一步"],
            "facts": {"金币": "57", "人口": "1/5"},
        },
        {"observation": "done", "status": "done", "evidence": "恢复后完成"},
    )
    async with running(model) as (link, core, events):
        core.session._advisor = adv  # pyright: ignore[reportPrivateUsage]
        goal1 = ev.GoalSet("g-1", "打货币战争", max_steps=6, timeout_s=30.0, continuous=True)
        assert await link.send_command(goal1) == ACK
        await model.called.wait()
        # Simulate user takeover mid-goal; GameSession must preserve SessionNotebook for resume.
        core.session.on_released(
            InputReleasedParams(
                1, None, ReleaseReason.TAKEOVER, None, 100, ReleaseVerification.VERIFIED, ()
            )
        )
        while True:
            event = await events.get()
            if isinstance(event, ev.ControlReleased):
                assert event.reason == ReleaseReason.TAKEOVER
                break
        # Resume with the SAME objective -> skips redundant start advisor and retains facts!
        goal2 = ev.GoalSet("g-2", "打货币战争", max_steps=6, timeout_s=30.0, continuous=True)
        assert await link.send_command(goal2) == ACK
        while True:
            event = await events.get()
            if isinstance(event, ev.GoalCompleted | ev.GoalStuck):
                assert isinstance(event, ev.GoalCompleted)
                break
        resumed_prompt = json.loads(model.prompts[-1])
        assert resumed_prompt["session"]["facts"] == {"金币": "57", "人口": "1/5"}
        assert resumed_prompt["session"]["strategy"] == "保持阵容策略"
        # Start advisor was NOT called a second time because the preserved plan was still active!
        assert [p["trigger"] for p in adv.prompts] == ["start", "next_milestone"]


def test_notebook_constraints_respect_goal_set_limit_and_advisor_timeout_floor() -> None:
    from bellis_game.loop.notebook import ContinuousState, SessionNotebook
    from bellis_game.perception import VlmClient

    goal = ev.GoalSet("g-limit", "打货币战争", max_steps=12, timeout_s=600.0, continuous=True)
    nb = SessionNotebook.from_goal(goal)
    nb.add_constraints(
        hints=[f"hint-{i}" for i in range(12)],
        avoid=[f"avoid-{i}" for i in range(12)],
    )
    assert len(nb.hints) == 8 and len(nb.avoid) == 8
    cont = ContinuousState(nb, per_milestone_steps=10, max_consecutive_stuck=3)
    prompt_goal = cont.prompt_goal(goal)
    assert len(prompt_goal.hints) == 8 and len(prompt_goal.avoid) == 8

    # Advisor client enforces min_timeout_s floor (>=60s) over default 30s model profile.
    route = _volc_route()
    assert route.candidates[0].model.timeout_s == 30.0
    client = VlmClient(route, max_tokens_cap=4096, min_timeout_s=60.0)
    assert client._client._route.candidates[0].model.timeout_s == 60.0  # pyright: ignore[reportPrivateUsage]
    client.update_route(route)
    assert client._client._route.candidates[0].model.timeout_s == 60.0  # pyright: ignore[reportPrivateUsage]
