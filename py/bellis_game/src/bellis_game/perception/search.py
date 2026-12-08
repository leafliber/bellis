"""On-demand Volcengine Doubao Search client for cloud gameplay advisor."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from time import perf_counter
from typing import Any, Self, cast
from urllib.parse import urlsplit

import httpx2
from bellis_common import cred
from bellis_common.llm import (
    LlmConfigError,
    LlmConfigStore,
    LlmProvider,
    ResolvedRoute,
    resolve_provider_api_key,
)
from bellis_common.telemetry import JsonlTelemetry

DOUBAO_SEARCH_URL = "https://open.feedcoopapi.com/search_api/web_search"
_VOLC_HOSTS = ("volces.com", "volcengine.com")


def _clean_text(value: object, *, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:limit].strip()


def _is_volc_base_url(base_url: str) -> bool:
    host = (urlsplit(base_url).hostname or "").casefold().rstrip(".")
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in _VOLC_HOSTS)


def _is_volc_provider(provider: LlmProvider) -> bool:
    return (
        provider.enabled and provider.auth_mode == "cred" and _is_volc_base_url(provider.base_url)
    )


@dataclass(frozen=True, slots=True)
class SearchHit:
    title: str
    site_name: str
    summary: str
    publish_time: str = ""
    auth_level: int = 0

    def to_prompt_dict(self) -> dict[str, str]:
        out = {"title": self.title, "summary": self.summary}
        if self.site_name:
            out["site"] = self.site_name
        if self.publish_time:
            out["time"] = self.publish_time[:10]
        return out


@dataclass(frozen=True, slots=True)
class SearchResult:
    query: str
    hits: tuple[SearchHit, ...]
    cached: bool = False
    error_code: str | None = None

    def to_prompt_list(self, *, max_chars: int = 1800) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        used = 0
        for hit in self.hits:
            item = hit.to_prompt_dict()
            size = sum(len(v) for v in item.values())
            if out and used + size > max_chars:
                break
            out.append(item)
            used += size
        return out


def _parse_web_results(raw: object) -> tuple[tuple[SearchHit, ...] | None, str | None]:
    if not isinstance(raw, dict):
        return None, "bad_envelope"
    data = cast("dict[str, Any]", raw)
    meta = data.get("ResponseMetadata")
    if isinstance(meta, dict) and cast("dict[str, Any]", meta).get("Error") is not None:
        return None, "api_error"
    result = data.get("Result")
    if result is None:
        return (), None
    if not isinstance(result, dict):
        return None, "bad_envelope"
    web_items = cast("dict[str, Any]", result).get("WebResults")
    if web_items is None:
        return (), None
    if not isinstance(web_items, list):
        return None, "bad_envelope"
    hits: list[SearchHit] = []
    for entry in cast(list[object], web_items):
        if not isinstance(entry, dict):
            continue
        item = cast("dict[str, Any]", entry)
        title = _clean_text(item.get("Title"), limit=100)
        summary = _clean_text(item.get("Summary"), limit=360) or _clean_text(
            item.get("Snippet"), limit=320
        )
        if not title and not summary:
            continue
        site = _clean_text(item.get("SiteName"), limit=40)
        pub = _clean_text(item.get("PublishTime"), limit=25)
        raw_auth = item.get("AuthInfoLevel")
        auth = raw_auth if type(raw_auth) is int else 0
        hits.append(SearchHit(title or "(untitled)", site, summary, pub, auth))
    return tuple(hits), None


class DoubaoSearchClient:
    """Bounded, cached client for Volcengine Doubao Search (`open.feedcoopapi.com`).

    Reuses the already-configured Volcengine LLM provider key (from the active
    `slow_director` route or `LlmConfigStore`), never leaking non-Volcengine keys.
    """

    def __init__(
        self,
        *,
        endpoint: str = DOUBAO_SEARCH_URL,
        route: ResolvedRoute | None = None,
        providers: Sequence[LlmProvider] = (),
        config_store: LlmConfigStore | None = None,
        api_key: str | None = None,
        env: Mapping[str, str] | None = None,
        cred_reader: Callable[[str], str | None] | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        telemetry: JsonlTelemetry | None = None,
        timeout_s: float = 10.0,
        default_count: int = 5,
        max_queries: int = 12,
    ) -> None:
        if not endpoint.startswith("https://"):
            raise ValueError("Doubao Search endpoint must use https://")
        self._endpoint = endpoint
        self._route = route
        self._providers = tuple(providers)
        self._config_store = config_store
        self._explicit_key = api_key
        self._env = env
        self._read_cred = cred_reader or cred.read_secret_text
        self._http = httpx2.AsyncClient(follow_redirects=False, transport=transport)
        self._telemetry = telemetry
        self._timeout_s = max(1.0, float(timeout_s))
        self._default_count = max(1, min(10, int(default_count)))
        self._max_queries = max(1, int(max_queries))
        self._queries_used = 0
        self._cache: dict[str, tuple[SearchHit, ...]] = {}

    def update_route(self, route: ResolvedRoute) -> None:
        self._route = route

    def _iter_volc_providers(self) -> Iterator[LlmProvider]:
        seen: set[str] = set()
        if self._route is not None:
            for cand in self._route.candidates:
                if cand.provider.id not in seen and _is_volc_provider(cand.provider):
                    seen.add(cand.provider.id)
                    yield cand.provider
        for provider in self._providers:
            if provider.id not in seen and _is_volc_provider(provider):
                seen.add(provider.id)
                yield provider
        if self._config_store is not None and self._config_store.exists():
            try:
                cfg = self._config_store.load()
            except (LlmConfigError, OSError):
                return
            for provider in cfg.providers:
                if provider.id not in seen and _is_volc_provider(provider):
                    seen.add(provider.id)
                    yield provider

    def _resolve_api_key(self) -> str | None:
        if self._explicit_key and self._explicit_key.strip():
            return self._explicit_key.strip()
        for provider in self._iter_volc_providers():
            key = resolve_provider_api_key(provider, None, self._env, self._read_cred)
            if key and key.strip():
                return key.strip()
        return None

    @property
    def available(self) -> bool:
        if self._http.is_closed:
            return False
        if self._queries_used >= self._max_queries and not self._cache:
            return False
        key = self._resolve_api_key()
        return bool(key and key.isascii() and key.isprintable())

    @property
    def remaining_queries(self) -> int:
        return max(0, self._max_queries - self._queries_used)

    def _record(
        self,
        start: float,
        trace_id: str | None,
        *,
        ok: bool,
        cached: bool,
        query_len: int,
        result_count: int = 0,
        error_code: str | None = None,
        status_code: int | None = None,
    ) -> None:
        if self._telemetry is None:
            return
        attrs: dict[str, object] = {
            "cached": cached,
            "query_len": query_len,
            "result_count": result_count,
        }
        if error_code:
            attrs["error_code"] = error_code
        if status_code is not None:
            attrs["status_code"] = status_code
        self._telemetry.record(
            "advisor.search",
            dur_ms=(perf_counter() - start) * 1000,
            ok=ok,
            trace_id=trace_id,
            attrs=attrs,
        )

    async def search(
        self,
        query: str,
        *,
        count: int | None = None,
        industry: str = "game",
        trace_id: str | None = None,
    ) -> SearchResult:
        start = perf_counter()
        clean = _clean_text(query, limit=100)
        if not clean:
            return SearchResult("", (), error_code="empty_query")
        cache_key = clean.casefold()
        if (cached_hits := self._cache.get(cache_key)) is not None:
            self._record(
                start,
                trace_id,
                ok=True,
                cached=True,
                query_len=len(clean),
                result_count=len(cached_hits),
            )
            return SearchResult(clean, cached_hits, cached=True)
        if self._http.is_closed:
            return SearchResult(clean, (), error_code="closed")
        if self._queries_used >= self._max_queries:
            self._record(
                start,
                trace_id,
                ok=False,
                cached=False,
                query_len=len(clean),
                error_code="quota_exhausted",
            )
            return SearchResult(clean, (), error_code="quota_exhausted")
        key = self._resolve_api_key()
        if not key or not key.isascii() or not key.isprintable():
            self._record(
                start,
                trace_id,
                ok=False,
                cached=False,
                query_len=len(clean),
                error_code="missing_credentials",
            )
            return SearchResult(clean, (), error_code="missing_credentials")

        body: dict[str, object] = {
            "Query": clean,
            "SearchType": "web",
            "Count": max(1, min(10, self._default_count if count is None else count)),
            "Filter": {"NeedContent": False, "NeedUrl": False},
            "QueryControl": {"QueryRewrite": False},
        }
        if industry in ("finance", "game", "health", "gov"):
            body["Industry"] = industry
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
        }
        self._queries_used += 1
        try:
            response = await self._http.post(
                self._endpoint, headers=headers, json=body, timeout=self._timeout_s
            )
            if not response.is_success:
                self._record(
                    start,
                    trace_id,
                    ok=False,
                    cached=False,
                    query_len=len(clean),
                    error_code="http_error",
                    status_code=response.status_code,
                )
                return SearchResult(clean, (), error_code="http_error")
            hits, err = _parse_web_results(response.json())
        except httpx2.TimeoutException:
            self._record(
                start, trace_id, ok=False, cached=False, query_len=len(clean), error_code="timeout"
            )
            return SearchResult(clean, (), error_code="timeout")
        except httpx2.RequestError:
            self._record(
                start,
                trace_id,
                ok=False,
                cached=False,
                query_len=len(clean),
                error_code="network_error",
            )
            return SearchResult(clean, (), error_code="network_error")
        except (UnicodeError, ValueError, RecursionError):
            self._record(
                start,
                trace_id,
                ok=False,
                cached=False,
                query_len=len(clean),
                error_code="invalid_json",
            )
            return SearchResult(clean, (), error_code="invalid_json")
        if err is not None or hits is None:
            self._record(
                start,
                trace_id,
                ok=False,
                cached=False,
                query_len=len(clean),
                error_code=err or "bad_envelope",
            )
            return SearchResult(clean, (), error_code=err or "bad_envelope")
        self._cache[cache_key] = hits
        self._record(
            start, trace_id, ok=True, cached=False, query_len=len(clean), result_count=len(hits)
        )
        return SearchResult(clean, hits)

    async def close(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.close()
