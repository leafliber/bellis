"""Cross-protocol wire contracts, credential isolation, and fallback behavior."""

import asyncio
import json
import os
import traceback
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import httpx2
import pytest
from bellis_common.cred import CredError
from bellis_common.llm import (
    ALL_PROTOCOLS,
    ALL_SLOTS,
    LlmCallError,
    LlmConfigError,
    LlmConfigStore,
    LlmMessage,
    LlmModelProfile,
    LlmProtocolClient,
    LlmProvider,
    LlmRegistryConfig,
    LlmRoutes,
    LlmUsage,
    ProtocolKind,
    ResolvedCandidate,
    ResolvedRoute,
    RoutedLlmClient,
    RouteHealthTracker,
    SlotRoute,
    checked_llm_base_url,
    default_llm_config,
    default_provider_cred_target,
    evaluate_slot_readiness,
    fetch_provider_models,
    find_candidate_api_key,
    provider_has_api_key,
)
from bellis_common.llm import test_provider_connection as probe
from bellis_common.telemetry import JsonlTelemetry

KEY = "credential-secret"
PROMPT = "private prompt"
IMAGE = "cHJpdmF0ZUltYWdl"
BODY = "private provider body"
MESSAGES = [
    LlmMessage("system", "role"),
    LlmMessage("assistant", "history"),
    LlmMessage("user", PROMPT, "image/png", IMAGE),
]
TEXT = [LlmMessage("user", PROMPT)]
ENV = {"TEST_KEY": KEY}


def candidate(protocol: ProtocolKind, ref: str = "main") -> ResolvedCandidate:
    p = LlmProvider(ref, ref, protocol, "https://llm.example/api/", api_key_env="TEST_KEY")
    m = LlmModelProfile(ref, p.id, ref, supports_vision=True, temperature=0.5)
    return ResolvedCandidate(p, m)


def route_for(*cs: ResolvedCandidate) -> ResolvedRoute:
    return ResolvedRoute("fast_vlm", cs[0].model.id, None, cs, 10, 2)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org/v1",
        "http://localhost",
        "http://127.99.0.1",
        "http://[::1]:1234",
        "http://192.168.1.1",
        "http://10.2.3.4",
        "http://172.16.0.1",
        "http://172.31.255.255",
        "http://100.64.0.1",
        "http://100.127.255.255",
        "http://[fd00::1]",
        "http://[fc00::1]",
    ],
)
def test_url_allowed(url: str) -> None:
    assert checked_llm_base_url(url + "/") == url


@pytest.mark.parametrize(
    "url",
    [
        "http://example.org",
        "http://localhost.example",
        "http://169.254.169.254",
        "http://[fe80::1]",
        "https://[::ffff:169.254.169.254]",
        "https://169.254.169.254.",
        "http://100.128.0.1",
        "http://172.32.0.1",
        "file:///x",
        "https://user@host",
        "https://@host",
        "https://host?x=1",
        "https://host?",
        "https://host#frag",
        "https://host#",
        "https:///api",
        "https://h%31",
        "https://host\\other",
        "https://host:65536",
        "https://host:-1",
        "http://[::1]malformed",
        "http://[fe80::1%25eth0]",
        "http://127.0.0.1\n.bad",
    ],
)
def test_url_rejected(url: str) -> None:
    with pytest.raises(LlmConfigError):
        checked_llm_base_url(url)


def test_loopback_only() -> None:
    assert checked_llm_base_url("http://[::1]", allow_lan_http=False) == "http://[::1]"
    with pytest.raises(LlmConfigError):
        checked_llm_base_url("http://10.1.2.3", allow_lan_http=False)


def test_seed_roundtrip_and_atomic_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    store = LlmConfigStore()
    assert store.path == tmp_path / "Bellis/llm_config.json"
    assert not store.exists()
    config = store.load()
    for slot in ALL_SLOTS:
        route = config.resolve_slot(slot)
        (c,) = route.candidates
        assert c.provider.id == "volces-ark" and c.provider.protocol == "openai_chat"
        assert c.provider.base_url == "https://ark.cn-beijing.volces.com/api/plan/v3"
        assert c.provider.cred_targets == ("ark.bellis", "ark.bellis-game-runtime")
        assert c.provider.api_key_env == "BELLIS_VLM_API_KEY"
        assert c.model.id == route.primary_ref == "volces-ark/deepseek-v4.1-flash"
        assert c.model.supports_vision and c.model.reasoning_effort == "low"
        assert (c.model.max_tokens, c.model.temperature, c.model.timeout_s) == (2048, 0.7, 30)
        assert ResolvedRoute.from_dict(json.loads(json.dumps(route.to_dict()))) == route
        assert ResolvedCandidate.from_dict(c.to_dict()) == c
    store.save(config)
    assert store.exists() and store.load() == config
    original = store.path.read_bytes()
    assert json.loads(original) == config.to_dict()
    assert b"\r" not in original and LlmRegistryConfig.from_dict(json.loads(original)) == config

    def fail_replace(src: Path, dest: Path) -> None:
        assert src.parent == dest.parent == store.path.parent
        raise PermissionError

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(PermissionError):
        store.save(LlmRegistryConfig())
    assert store.path.read_bytes() == original and list(store.path.parent.iterdir()) == [store.path]
    store.path.write_text("{", encoding="utf-8")
    with pytest.raises(LlmConfigError):
        store.load()


@pytest.mark.parametrize(
    ("layer", "field", "value"),
    [
        ("providers", "id", "BAD!"),
        ("providers", "name", ""),
        ("providers", "enabled", 1),
        ("providers", "protocol", "unknown"),
        ("providers", "api_key", KEY),
        ("providers", "cred_targets", "bad"),
        ("providers", "auth_mode", "key"),
        ("models", "id", "/invalid"),
        ("models", "provider_id", "missing"),
        ("models", "model", ""),
        ("models", "reasoning_effort", "x"),
        ("models", "response_format_json", 0),
        ("models", "supports_vision", 1),
        ("models", "max_tokens", True),
        ("models", "max_tokens", 131073),
        ("models", "temperature", float("nan")),
        ("models", "temperature", -1),
        ("models", "timeout_s", float("inf")),
        ("models", "timeout_s", 0.5),
        ("slot", "primary", "missing"),
        ("slot", "fallbacks", ["x", "x"]),
        ("slot", "cooldown_s", 4.9),
        ("slot", "failure_threshold", 11),
    ],
)
def test_invalid_registry(layer: str, field: str, value: object) -> None:
    raw = default_llm_config().to_dict()
    record = raw["routes"]["fast_vlm"] if layer == "slot" else raw[layer][0]
    record[field] = value
    with pytest.raises(LlmConfigError) as error:
        LlmRegistryConfig.from_dict(raw)
    assert KEY not in str(error.value)


def test_registry_references_and_credential_order() -> None:
    cfg = default_llm_config()
    p, m = cfg.providers[0], cfg.models[0]
    with pytest.raises(LlmConfigError):
        replace(cfg, models=(m, m))
    with pytest.raises(LlmConfigError):
        replace(cfg, providers=(p, p))
    with pytest.raises(LlmConfigError):
        SlotRoute(m.id, (m.id,))
    calls: list[str] = []

    def reader(target: str) -> str | None:
        calls.append(target)
        if target == p.cred_targets[0]:
            raise CredError()
        return KEY

    c = ResolvedCandidate(p, m)
    assert default_provider_cred_target(p.id) == "llm.volces-ark.bellis"
    env = {p.api_key_env: "env key"}
    assert (
        find_candidate_api_key(c, explicit_key="explicit", env=env, cred_reader=reader)
        == "explicit"
    )
    assert find_candidate_api_key(c, env=env, cred_reader=reader) == "env key"
    assert calls == []
    assert find_candidate_api_key(c, env={}, cred_reader=reader) == KEY
    assert tuple(calls) == p.cred_targets
    backup = replace(p, id="backup", auth_mode="none")
    public = ResolvedCandidate(backup, replace(m, id="second", provider_id=backup.id))
    assert find_candidate_api_key(public, explicit_key=KEY) == "" and provider_has_api_key(backup)
    cfg = replace(
        cfg,
        providers=(p, backup),
        models=(m, public.model),
        routes=cfg.routes.with_slot("fast_vlm", SlotRoute(m.id, ("second",))),
    )
    for issue, primary in ((None, p), ("provider_disabled", replace(p, enabled=False))):
        updated = replace(cfg, providers=(primary, backup))
        ready = evaluate_slot_readiness(updated, "fast_vlm", env={}, cred_reader=lambda _: None)
        assert ready.ready and ready.degraded and ready.available_ref == "second"
        assert ready.primary_issue == (issue or "missing_credentials")
    assert evaluate_slot_readiness(cfg, "fast_vlm", env=env).degraded is False
    disabled = replace(cfg, models=(replace(m, enabled=False), public.model))
    assert disabled.resolve_slot("fast_vlm").primary_issue == "model_disabled"
    unbound = replace(cfg, routes=LlmRoutes(fast_vlm=SlotRoute(fallbacks=("second",))))
    assert evaluate_slot_readiness(unbound, "fast_vlm").primary_issue == "unconfigured"
    assert not evaluate_slot_readiness(unbound, "slow_director").ready


def envelope(protocol: ProtocolKind) -> dict[str, Any]:
    if protocol == "openai_chat":
        return {
            "choices": [{"message": {"content": "OK"}, "finish_reason": "length"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
        }
    if protocol == "openai_responses":
        return {
            "output": [
                {"type": "reasoning"},
                {
                    "type": "message",
                    "content": [
                        {"type": "output_text", "text": "O"},
                        {"type": "output_text", "text": "K"},
                    ],
                },
            ],
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "usage": {"input_tokens": 5, "output_tokens": 2, "total_tokens": 7},
        }
    if protocol == "anthropic":
        return {
            "content": [{"type": "thinking", "thinking": "hidden"}, {"type": "text", "text": "OK"}],
            "stop_reason": "max_tokens",
            "usage": {"input_tokens": 5, "output_tokens": 2},
        }
    return {
        "candidates": [
            {
                "content": {"parts": [{"thought": True, "text": "hidden"}, {"text": "OK"}]},
                "finishReason": "MAX_TOKENS",
            }
        ],
        "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 2, "totalTokenCount": 7},
    }


PATHS = {
    "openai_chat": "/api/chat/completions",
    "openai_responses": "/api/responses",
    "anthropic": "/api/v1/messages",
    "gemini": "/api/v1beta/models/main:generateContent",
}


def check_auth(req: httpx2.Request, protocol: ProtocolKind, auth: bool = True) -> None:
    assert KEY not in str(req.url)
    name = {"anthropic": "x-api-key", "gemini": "x-goog-api-key"}.get(protocol, "authorization")
    for header in ("authorization", "x-api-key", "x-goog-api-key"):
        expected = ("Bearer " if name == "authorization" else "") + KEY
        assert req.headers.get(header) == (expected if auth and header == name else None)
    if protocol == "anthropic":
        assert req.headers["anthropic-version"] == "2023-06-01"


@pytest.mark.parametrize("protocol", ALL_PROTOCOLS)
@pytest.mark.parametrize("effort", [None, "low", "none", "medium", "high"])
async def test_multimodal_wire(protocol: ProtocolKind, effort: str | None) -> None:
    c = candidate(protocol)
    c = replace(c, model=replace(c.model, reasoning_effort=effort))

    def respond(req: httpx2.Request) -> httpx2.Response:
        check_auth(req, protocol)
        assert req.method == "POST" and req.url.path == PATHS[protocol]
        b = json.loads(req.content)
        assert "stream" not in b
        url = f"data:image/png;base64,{IMAGE}"
        if protocol == "openai_chat":
            assert b["messages"][0] == {"role": "system", "content": "role"}
            assert b["messages"][-1]["content"] == [
                {"type": "text", "text": PROMPT},
                {"type": "image_url", "image_url": {"url": url}},
            ]
            assert b["response_format"] == {"type": "json_object"} and b["max_tokens"] == 2048
            assert b["temperature"] == 0.5
            assert ("reasoning_effort" in b) == (effort is not None)
            assert b.get("reasoning_effort") == effort
        elif protocol == "openai_responses":
            assert b["instructions"] == "role" and b["input"][0]["role"] == "assistant"
            assert b["input"][-1]["content"] == [
                {"type": "input_text", "text": PROMPT},
                {"type": "input_image", "image_url": url},
            ]
            assert (
                b["text"] == {"format": {"type": "json_object"}} and b["max_output_tokens"] == 2048
            )
            assert b["temperature"] == 0.5
            assert ("reasoning" in b) == (effort is not None)
            assert b.get("reasoning") == ({"effort": effort} if effort else None)
        elif protocol == "anthropic":
            assert b["system"] == "role" and len(b["messages"]) == 2
            assert b["messages"][-1]["content"] == [
                {"type": "text", "text": PROMPT},
                {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": IMAGE},
                },
            ]
            assert b["max_tokens"] == 2048
            if effort == "low":
                assert b["thinking"] == {"type": "enabled", "budget_tokens": 1024}
                assert "temperature" not in b
            else:
                assert "thinking" not in b and b["temperature"] == 0.5
        else:
            assert b["systemInstruction"] == {"parts": [{"text": "role"}]}
            assert b["contents"][0]["role"] == "model"
            assert b["contents"][-1]["parts"] == [
                {"text": PROMPT},
                {"inlineData": {"mimeType": "image/png", "data": IMAGE}},
            ]
            gen = b["generationConfig"]
            assert gen["responseMimeType"] == "application/json" and gen["maxOutputTokens"] == 2048
            assert gen["temperature"] == 0.5 and ("thinkingConfig" in gen) == (effort is not None)
            if effort:
                assert (
                    gen["thinkingConfig"]["thinkingBudget"]
                    == {"none": 0, "low": 1024, "medium": 4096, "high": 8192}[effort]
                )
        return httpx2.Response(200, json=envelope(protocol))

    client = LlmProtocolClient(env=ENV, transport=httpx2.MockTransport(respond))
    try:
        result = await client.complete(c, MESSAGES)
        assert (result.text, result.usage, result.finish_reason) == (
            "OK",
            LlmUsage(5, 2, 7),
            "length",
        )
        assert (result.model_ref, result.provider_id, result.protocol) == ("main", "main", protocol)
    finally:
        await client.close()


@pytest.mark.parametrize("protocol", ALL_PROTOCOLS)
@pytest.mark.parametrize("versioned", [True, False])
async def test_models_and_connection(protocol: ProtocolKind, versioned: bool) -> None:
    c = candidate(protocol)
    suffix = {"gemini": "/v1", "anthropic": "/v1"}.get(protocol, "") if versioned else ""
    provider = replace(c.provider, base_url=c.provider.base_url + suffix, auth_mode="none")
    expected = (
        provider.base_url
        if versioned
        else c.provider.base_url + {"gemini": "/v1beta", "anthropic": "/v1"}.get(protocol, "")
    )

    def respond(req: httpx2.Request) -> httpx2.Response:
        check_auth(req, protocol, False)
        if req.method == "GET":
            assert req.url.path == expected.removeprefix("https://llm.example") + "/models"
            names = ["b", "a", "a"]
            data = (
                {"models": [{"name": "models/" + n} for n in names]}
                if protocol == "gemini"
                else {"data": [{"id": n} for n in names]}
            )
        else:
            b = json.loads(req.content)
            opts = b.get("generationConfig", b)
            assert 256 in opts.values()
            assert not {"responseMimeType", "response_format", "text", "thinking"} & opts.keys()
            data = envelope(protocol)
        return httpx2.Response(200, json=data)

    transport = httpx2.MockTransport(respond)
    assert await fetch_provider_models(provider, explicit_key=KEY, transport=transport) == [
        "a",
        "b",
    ]
    listed = await probe(provider, transport=transport)
    assert listed.ok and listed.latency_ms >= 0 and listed.models_count == 2
    for model in ("main", c.model):
        result = await probe(provider, model=model, transport=transport)
        assert result.ok and result.tested_model == "main" and result.protocol == protocol


def delta(protocol: ProtocolKind, text: str) -> dict[str, Any]:
    if protocol == "openai_chat":
        return {"choices": [{"delta": {"content": text}}]}
    if protocol == "openai_responses":
        return {"type": "response.output_text.delta", "delta": text}
    if protocol == "anthropic":
        return {"type": "content_block_delta", "delta": {"type": "text_delta", "text": text}}
    return {
        "candidates": [
            {"content": {"parts": [{"thought": True, "text": "secret"}, {"text": text}]}}
        ]
    }


def frame(data: object) -> bytes:
    return ("data: " + json.dumps(data, ensure_ascii=False) + "\n\n").encode()


def terminator(protocol: ProtocolKind) -> bytes:
    if protocol == "openai_responses":
        return frame({"type": "response.completed"})
    if protocol == "anthropic":
        return frame({"type": "message_stop"})
    if protocol == "gemini":
        return frame({"candidates": [{"finishReason": "STOP"}]})
    return b"data: [DONE]\n\n"


SSE = {"content-type": "text/event-stream; charset=utf-8"}


@pytest.mark.parametrize("protocol", ALL_PROTOCOLS)
async def test_stream(protocol: ProtocolKind) -> None:
    c = candidate(protocol)

    def respond(req: httpx2.Request) -> httpx2.Response:
        check_auth(req, protocol)
        if protocol == "gemini":
            assert req.url.path == PATHS[protocol].replace(":generate", ":streamGenerate")
            assert req.url.query == b"alt=sse"
        else:
            assert req.url.path == PATHS[protocol] and json.loads(req.content)["stream"] is True
        data = b": heartbeat\n\n" + frame(delta(protocol, "甲")) + frame(delta(protocol, "乙"))
        return httpx2.Response(200, headers=SSE, content=data + terminator(protocol) + frame("bad"))

    client = RoutedLlmClient(route_for(c), env=ENV, transport=httpx2.MockTransport(respond))
    try:
        assert [p async for p in client.stream_chat(TEXT)] == ["甲", "乙"]
    finally:
        await client.close()


@pytest.mark.parametrize("protocol", ALL_PROTOCOLS)
@pytest.mark.parametrize("first", [True, False])
async def test_cancel_blocked_stream(protocol: ProtocolKind, first: bool) -> None:
    reading, closed, cancel = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class Stalled(httpx2.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            if first:
                yield frame(delta(protocol, "one"))
            reading.set()
            await asyncio.Event().wait()

        async def aclose(self) -> None:
            closed.set()

    hits: list[str] = []

    def respond(req: httpx2.Request) -> httpx2.Response:
        hits.append(req.url.path)
        return httpx2.Response(200, headers=SSE, stream=Stalled())

    client = RoutedLlmClient(
        route_for(candidate(protocol), candidate(protocol, "backup")),
        env=ENV,
        transport=httpx2.MockTransport(respond),
    )
    stream = client.stream_chat(TEXT, cancel=cancel)
    try:
        if first:
            assert await anext(stream) == "one"
        async with asyncio.timeout(2):
            pending = None if first else asyncio.create_task(anext(stream, "end"))
            await reading.wait()
            cancel.set()
            await closed.wait()
            assert (await pending if pending else await anext(stream, "end")) == "end"
        assert len(hits) == 1
        assert [x async for x in client.stream_chat(TEXT, cancel=cancel)] == []
        assert len(hits) == 1
    finally:
        await stream.aclose()
        await client.close()


@pytest.mark.parametrize("protocol", ALL_PROTOCOLS)
@pytest.mark.parametrize("status", [302, 401])
async def test_redaction_and_redirect(protocol: ProtocolKind, status: int, tmp_path: Path) -> None:
    c = candidate(protocol)
    hits = 0

    def respond(req: httpx2.Request) -> httpx2.Response:
        nonlocal hits
        hits += 1
        assert req.url.host == "llm.example"
        return httpx2.Response(
            status,
            text=" ".join((KEY, PROMPT, IMAGE, BODY)),
            headers={"location": "https://elsewhere.example/" + KEY},
        )

    transport = httpx2.MockTransport(respond)
    path = tmp_path / "trace.jsonl"
    with JsonlTelemetry(path) as telemetry:
        client = RoutedLlmClient(route_for(c), env=ENV, telemetry=telemetry, transport=transport)
        try:
            with pytest.raises(LlmCallError) as err:
                await client.complete(MESSAGES)
            with pytest.raises(LlmCallError) as stream_err:
                _ = [chunk async for chunk in client.stream_chat(TEXT)]
        finally:
            await client.close()
    failed = await probe(c.provider, transport=transport, env=ENV)
    assert not failed.ok and hits == 3
    for exc in (err.value, stream_err.value):
        assert (exc.code, exc.status_code) == ("http_error", status)
        output = "".join(traceback.format_exception(exc)) + path.read_text() + failed.detail
        assert all(secret not in output for secret in (KEY, PROMPT, IMAGE, BODY))
    assert all(
        json.loads(line)["attrs"]["status_code"] == status for line in path.read_text().splitlines()
    )


@pytest.mark.parametrize("fault", ["network_error", "429"])
async def test_failover_cooldown_and_recovery(fault: str, tmp_path: Path) -> None:
    clock = [100.0]
    hits: list[str] = []

    def respond(req: httpx2.Request) -> httpx2.Response:
        model = json.loads(req.content)["model"]
        hits.append(model)
        if model == "main" and len(hits) == 1:
            if fault == "network_error":
                raise httpx2.ConnectError(KEY)
            return httpx2.Response(429, text=BODY)
        return httpx2.Response(200, json=envelope("openai_chat"))

    route = route_for(candidate("openai_chat"), candidate("openai_chat", "backup"))
    path = tmp_path / "trace"
    with JsonlTelemetry(path) as telemetry:
        client = RoutedLlmClient(
            route,
            health=RouteHealthTracker(clock=lambda: clock[0]),
            transport=httpx2.MockTransport(respond),
            env=ENV,
            telemetry=telemetry,
        )
        try:
            assert (await client.complete(TEXT, trace_id="trace")).model_ref == "backup"
            assert client.status_snapshot()["degraded"]
            clock[0] += 9
            assert (await client.complete(TEXT)).model_ref == "backup"
            states = cast(list[dict[str, Any]], client.status_snapshot()["candidates"])
            assert states[0]["cooldown_remaining_s"] == 1 and states[0]["consecutive_failures"] == 1
            clock[0] += 1
            assert (await client.complete(TEXT)).model_ref == "main"
            assert not client.status_snapshot()["degraded"]
            assert hits == ["main", "backup", "backup", "main"]
        finally:
            await client.close()
    trace = [json.loads(line) for line in path.read_text().splitlines()]
    attrs = trace[1]["attrs"]
    assert trace[1]["trace_id"] == trace[0]["trace_id"] == "trace"
    assert attrs["attempt"] == 2 and attrs["is_fallback"] and attrs["fallback_from"] == "main"
    assert attrs["finish_reason"] == "length" and attrs["total_tokens"] == 7
    assert KEY not in path.read_text()


@pytest.mark.parametrize("fault", ["empty", "before", "after"])
async def test_stream_fallback_boundary(fault: str) -> None:
    hits: list[str] = []

    def respond(req: httpx2.Request) -> httpx2.Response:
        model = json.loads(req.content)["model"]
        hits.append(model)
        done = terminator("openai_chat")
        chunk = frame(delta("openai_chat", model))
        if model == "backup":
            data = chunk + done
        elif fault == "empty":
            data = done
        else:
            data = (chunk if fault == "after" else b"") + b"data: malformed\n\n"
        return httpx2.Response(200, headers=SSE, content=data)

    route = route_for(candidate("openai_chat"), candidate("openai_chat", "backup"))
    client = RoutedLlmClient(route, env=ENV, transport=httpx2.MockTransport(respond))
    try:
        if fault == "after":
            stream = client.stream_chat(TEXT)
            assert await anext(stream) == "main"
            with pytest.raises(LlmCallError, match="invalid_json"):
                await anext(stream)
            assert hits == ["main"]
        else:
            assert [part async for part in client.stream_chat(TEXT)] == ["backup"]
            assert hits == ["main", "backup"]
    finally:
        await client.close()


async def test_hot_update_reset_and_all_cooling() -> None:
    cs = (candidate("openai_chat"), candidate("openai_chat", "backup"))
    current = route_for(*cs)
    now = [20.0]
    hits: list[str] = []

    def respond(req: httpx2.Request) -> httpx2.Response:
        hits.append(json.loads(req.content)["model"])
        now[0] += 1
        return httpx2.Response(503)

    client = RoutedLlmClient(
        current,
        env=ENV,
        health=RouteHealthTracker(clock=lambda: now[0]),
        transport=httpx2.MockTransport(respond),
    )

    async def failed() -> None:
        with pytest.raises(LlmCallError, match="http_error"):
            await client.complete(TEXT)

    try:
        await failed()
        assert hits == ["main", "backup"]
        hits.clear()
        client.update_route(route_for(cs[1], cs[0]))
        await failed()
        assert hits == ["main", "backup"]  # Both cooling, earliest expiry wins.
        hits.clear()
        changed = replace(cs[1], model=replace(cs[1].model, model="new"))
        client.update_route(route_for(changed, cs[0]))
        await failed()
        assert hits == ["new"]  # The unchanged model is still cooling.
        hits.clear()
        client.reset_health()
        await failed()
        assert hits == ["new", "main"]
    finally:
        await client.close()
    with pytest.raises(LlmCallError, match="closed"):
        await client.complete(TEXT)


async def test_validator_threshold_and_last_error() -> None:
    client = RoutedLlmClient(
        route_for(candidate("openai_chat"), candidate("openai_chat", "backup")),
        env=ENV,
        transport=httpx2.MockTransport(
            lambda _: httpx2.Response(200, json=envelope("openai_chat"))
        ),
    )
    hits: list[str] = []

    def validate(result: Any) -> None:
        hits.append(result.model_ref)
        if result.model_ref == "main":
            raise LlmCallError("schema_error", schema_issue="missing_required")

    try:
        for _ in range(3):
            await client.complete(TEXT, validator=validate)
        assert hits == ["main", "backup", "main", "backup", "backup"]

        def reject(_: Any) -> None:
            raise LlmCallError("truncated")

        with pytest.raises(LlmCallError, match="truncated"):
            await client.complete(TEXT, validator=reject)
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("protocol", "reason"),
    [
        ("openai_responses", "content_filter"),
        ("anthropic", "refusal"),
        ("gemini", "RECITATION"),
        ("gemini", "PROHIBITED_CONTENT"),
        ("gemini", "SAFETY"),
    ],
)
async def test_filtered_responses(protocol: ProtocolKind, reason: str) -> None:
    body = envelope(protocol)
    if protocol == "openai_responses":
        body.update(output_text="preferred", incomplete_details={"reason": reason})
    elif protocol == "anthropic":
        body["stop_reason"] = reason
    else:
        body["candidates"][0]["finishReason"] = reason
    client = LlmProtocolClient(
        env=ENV, transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=body))
    )
    try:
        result = await client.complete(candidate(protocol), TEXT)
        assert result.finish_reason == "content_filter"
        assert result.text == ("preferred" if protocol == "openai_responses" else "OK")
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("protocol", "kind"),
    [
        ("anthropic", "error"),
        ("openai_responses", "response.failed"),
        ("openai_responses", "error"),
    ],
)
async def test_provider_stream_error(protocol: ProtocolKind, kind: str) -> None:
    body = frame(delta(protocol, "first")) + frame({"type": kind, "message": BODY})
    client = LlmProtocolClient(
        env=ENV,
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, headers=SSE, content=body)),
    )
    try:
        stream = client.stream_chat(candidate(protocol), TEXT)
        assert await anext(stream) == "first"
        with pytest.raises(LlmCallError, match="^http_error$"):
            await anext(stream)
    finally:
        await client.close()


@pytest.mark.parametrize(
    ("fault", "code", "cooling"),
    [
        ("credentials", "missing_credentials", True),
        ("timeout", "timeout", False),
        ("json", "invalid_json", False),
        ("schema", "schema_error", False),
    ],
)
async def test_transport_errors_and_cooling(fault: str, code: str, cooling: bool) -> None:
    def respond(_: httpx2.Request) -> httpx2.Response:
        assert fault != "credentials"
        if fault == "timeout":
            raise httpx2.ReadTimeout(KEY)
        if fault == "json":
            return httpx2.Response(200, content=BODY)
        return httpx2.Response(200, json=[BODY])

    client = RoutedLlmClient(
        route_for(candidate("openai_chat")),
        env={} if fault == "credentials" else ENV,
        transport=httpx2.MockTransport(respond),
    )
    try:
        for attempt in (1, 2):
            with pytest.raises(LlmCallError) as err:
                await client.complete(TEXT)
            assert str(err.value) == code
            assert client.status_snapshot()["degraded"] == (cooling or attempt == 2)
    finally:
        await client.close()


@pytest.mark.parametrize("reason", ["stop", "length", "content_filter"])
async def test_chat_finish_without_done(reason: str) -> None:
    chunk = frame({"choices": [{"delta": {"content": "x"}, "finish_reason": reason}]})
    client = RoutedLlmClient(
        route_for(candidate("openai_chat")),
        explicit_key=KEY,
        transport=httpx2.MockTransport(lambda _: httpx2.Response(200, headers=SSE, content=chunk)),
    )
    try:
        if reason == "stop":
            assert [text async for text in client.stream_chat(TEXT)] == ["x"]
        else:
            with pytest.raises(LlmCallError, match="truncated"):
                _ = [text async for text in client.stream_chat(TEXT)]
    finally:
        await client.close()


async def test_local_openai_chat_disables_thinking_and_handles_reasoning_truncation() -> None:
    seen: list[dict[str, object]] = []

    def respond(req: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(req.content))
        if len(seen) == 1:
            return httpx2.Response(
                200,
                json={"choices": [{"message": {"content": "OK"}, "finish_reason": "stop"}]},
            )
        return httpx2.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"content": "", "reasoning_content": "still thinking..."},
                        "finish_reason": "length",
                    }
                ]
            },
        )

    base = candidate("openai_chat")
    local_c = replace(
        base,
        provider=replace(base.provider, base_url="http://127.0.0.1:8080/v1", auth_mode="none"),
        model=replace(base.model, reasoning_effort="none"),
    )
    client = LlmProtocolClient(transport=httpx2.MockTransport(respond))
    try:
        res = await client.complete(local_c, TEXT)
        assert res.text == "OK"
        assert seen[0]["chat_template_kwargs"] == {"enable_thinking": False}
        with pytest.raises(LlmCallError, match="truncated"):
            await client.complete(local_c, TEXT)
    finally:
        await client.close()
