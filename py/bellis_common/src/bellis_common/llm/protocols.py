"""HTTP and SSE lifecycle for the four supported provider protocols."""

import asyncio
import json
from collections.abc import AsyncGenerator, Generator, Mapping, Sequence
from contextlib import aclosing, contextmanager
from dataclasses import dataclass, replace
from time import perf_counter
from urllib.parse import urlsplit

import httpx2

from .config import (
    CredReader,
    LlmConfigError,
    LlmModelProfile,
    LlmProvider,
    ProtocolKind,
    ResolvedCandidate,
    resolve_provider_api_key,
)
from .protocol_payloads import (
    LlmCallError,
    LlmCompletionResult,
    LlmMessage,
    LlmUsage,
    api_base,
    completion,
    obj,
    objects,
    request_body,
    request_url,
    stream_delta,
)

__all__ = [
    "LlmCallError",
    "LlmCompletionResult",
    "LlmMessage",
    "LlmProtocolClient",
    "LlmUsage",
    "ProviderTestResult",
    "fetch_provider_models",
    "test_provider_connection",
]


@dataclass(frozen=True)
class ProviderTestResult:
    ok: bool
    latency_ms: float
    protocol: ProtocolKind
    detail: str
    tested_model: str | None = None
    models_count: int | None = None


@contextmanager
def _redacted_errors() -> Generator[None]:
    try:
        yield
    except httpx2.TimeoutException:
        raise LlmCallError("timeout") from None
    except httpx2.InvalidURL:
        raise LlmCallError("invalid_config") from None
    except httpx2.RequestError:
        raise LlmCallError("network_error") from None
    except (UnicodeError, ValueError, RecursionError):
        raise LlmCallError("invalid_json") from None


def _check_status(response: httpx2.Response) -> None:
    if not response.is_success:
        raise LlmCallError("http_error", status_code=response.status_code)


class LlmProtocolClient:
    def __init__(
        self,
        *,
        explicit_key: str | None = None,
        env: Mapping[str, str] | None = None,
        cred_reader: CredReader | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
    ) -> None:
        self._http = httpx2.AsyncClient(follow_redirects=False, transport=transport)
        self._explicit_key = explicit_key
        self._env = env
        self._cred_reader = cred_reader

    def _headers(self, provider: LlmProvider) -> dict[str, str]:
        if self._http.is_closed:
            raise LlmCallError("closed")
        headers = {"anthropic-version": "2023-06-01"} if provider.protocol == "anthropic" else {}
        key = resolve_provider_api_key(provider, self._explicit_key, self._env, self._cred_reader)
        if key is None:
            raise LlmCallError("missing_credentials")
        if key:
            if not key.isascii() or not key.isprintable():
                raise LlmCallError("invalid_config")
            if provider.protocol == "gemini":
                headers["x-goog-api-key"] = key
            elif provider.protocol == "anthropic":
                headers["x-api-key"] = key
            else:
                headers["Authorization"] = "Bearer " + key
        return headers

    async def fetch_models(self, provider: LlmProvider, timeout_s: float) -> list[str]:
        with _redacted_errors():
            response = await self._http.get(
                api_base(provider) + "/models", headers=self._headers(provider), timeout=timeout_s
            )
            _check_status(response)
            root = obj(response.json())
            gemini = provider.protocol == "gemini"
            ids: set[str] = set()
            for item in objects(root.get("models" if gemini else "data")):
                name = item.get("name" if gemini else "id")
                if not isinstance(name, str) or not name.strip():
                    raise LlmCallError("schema_error", schema_issue="model_list")
                ids.add(name.removeprefix("models/") if gemini else name)
            return sorted(ids)

    def _request(
        self, candidate: ResolvedCandidate, messages: Sequence[LlmMessage], *, stream: bool
    ) -> httpx2.Request:
        p, m = candidate.provider, candidate.model
        local = p.protocol == "openai_chat" and urlsplit(p.base_url).scheme == "http"
        return self._http.build_request(
            "POST",
            request_url(p, m.model, stream),
            headers=self._headers(p),
            timeout=m.timeout_s,
            json=request_body(p.protocol, m, messages, stream, local_openai_compat=local),
        )

    async def complete(
        self, candidate: ResolvedCandidate, messages: Sequence[LlmMessage]
    ) -> LlmCompletionResult:
        start = perf_counter()
        p, m = candidate.provider, candidate.model
        with _redacted_errors():
            response = await self._http.send(self._request(candidate, messages, stream=False))
            _check_status(response)
            data = obj(response.json())
            text, reason, usage = completion(p.protocol, data)
            model = data.get("modelVersion" if p.protocol == "gemini" else "model", m.model)
            if not isinstance(model, str):
                raise LlmCallError("schema_error", schema_issue="bad_envelope")
        return LlmCompletionResult(
            text, model, reason, (perf_counter() - start) * 1000, usage, p.id, m.id, p.protocol
        )

    async def _stream(
        self, candidate: ResolvedCandidate, messages: Sequence[LlmMessage]
    ) -> AsyncGenerator[str]:
        protocol = candidate.provider.protocol
        with _redacted_errors():
            response = await self._http.send(
                self._request(candidate, messages, stream=True), stream=True
            )
            try:
                _check_status(response)
                saw_stop = False
                async for event in httpx2.EventSource(response):
                    if event.data.strip() == "[DONE]":
                        return
                    if not event.data and event.event != "error":
                        continue
                    data = obj(json.loads(event.data)) if event.data else {}
                    text, done = stream_delta(protocol, event.event, data)
                    if text:
                        yield text
                    if done:
                        if protocol != "openai_chat":
                            return
                        saw_stop = True  # Chat may send usage before [DONE] or close at EOF.
                if protocol != "gemini" and not saw_stop:
                    raise LlmCallError("truncated")
            finally:
                await response.aclose()

    async def stream_chat(
        self,
        candidate: ResolvedCandidate,
        messages: Sequence[LlmMessage],
        *,
        cancel: asyncio.Event | None = None,
    ) -> AsyncGenerator[str]:
        if cancel is None:
            async with aclosing(self._stream(candidate, messages)) as stream:
                async for part in stream:
                    yield part
            return
        if cancel.is_set():
            raise LlmCallError("cancelled")
        # The producer owns the response even while the consumer is suspended at a yield.
        queue: asyncio.Queue[str | None | Exception] = asyncio.Queue(maxsize=1)

        async def produce() -> None:
            try:
                async with aclosing(self._stream(candidate, messages)) as stream:
                    async for part in stream:
                        await queue.put(part)
            except Exception as exc:
                await queue.put(exc)
            else:
                await queue.put(None)

        producer = asyncio.create_task(produce())

        async def interrupt() -> None:
            await cancel.wait()
            producer.cancel()
            if not queue.empty():
                queue.get_nowait()
            queue.put_nowait(LlmCallError("cancelled"))

        interrupter = asyncio.create_task(interrupt())
        try:
            while True:
                item = await queue.get()
                if cancel.is_set():
                    raise LlmCallError("cancelled")
                if item is None:
                    return
                if isinstance(item, Exception):
                    raise item
                yield item
        finally:
            if not producer.cancelling():
                producer.cancel()
            interrupter.cancel()
            await asyncio.gather(producer, interrupter, return_exceptions=True)

    async def close(self) -> None:
        await self._http.aclose()


async def fetch_provider_models(
    provider: LlmProvider,
    *,
    explicit_key: str | None = None,
    env: Mapping[str, str] | None = None,
    cred_reader: CredReader | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
    timeout_s: float = 10.0,
) -> list[str]:
    client = LlmProtocolClient(
        explicit_key=explicit_key, env=env, cred_reader=cred_reader, transport=transport
    )
    try:
        return await client.fetch_models(provider, timeout_s)
    finally:
        await client.close()


async def test_provider_connection(
    provider: LlmProvider,
    *,
    model: str | LlmModelProfile | None = None,
    explicit_key: str | None = None,
    env: Mapping[str, str] | None = None,
    cred_reader: CredReader | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
    timeout_s: float = 10.0,
) -> ProviderTestResult:
    client = LlmProtocolClient(
        explicit_key=explicit_key, env=env, cred_reader=cred_reader, transport=transport
    )
    start = perf_counter()
    tested = model.model if isinstance(model, LlmModelProfile) else model
    count = None
    try:
        if model is None:
            count = len(await client.fetch_models(provider, timeout_s))
        else:
            profile = (
                model
                if isinstance(model, LlmModelProfile)
                else LlmModelProfile("probe", provider.id, model)
            )
            profile = replace(
                profile,
                enabled=True,
                max_tokens=256,
                response_format_json=False,
                reasoning_effort=None,
                timeout_s=timeout_s,
            )
            candidate = ResolvedCandidate(replace(provider, enabled=True), profile)
            result = await client.complete(candidate, [LlmMessage("user", "Reply OK.")])
            if not result.text.strip():
                raise LlmCallError("truncated")
        detail = "ok"
    except LlmCallError as exc:
        detail = exc.code
    except LlmConfigError:
        detail = "invalid_config"
    finally:
        await client.close()
    return ProviderTestResult(
        detail == "ok", (perf_counter() - start) * 1000, provider.protocol, detail, tested, count
    )
