"""Streaming PCM synthesis and short provider probes."""

import asyncio
import re
from collections.abc import AsyncGenerator, Mapping
from contextlib import aclosing
from dataclasses import dataclass, replace
from functools import partial
from time import perf_counter
from typing import Any, cast
from urllib.parse import urlsplit

import httpx2
from bellis_common.telemetry import JsonlTelemetry, current_trace_id, new_trace_id

from .tts import MinimaxConfig, MiniMaxTtsClient, TtsChunk, TtsError
from .tts_config import (
    CredReader,
    TtsProtocolKind,
    TtsProvider,
    TtsVoiceProfile,
    resolve_tts_provider_key,
    synthesis_settings,
)


class TtsConnectionError(TtsError):
    """Transport failed before the provider completed the request."""


def tts_api_base(endpoint: str) -> str:
    return endpoint.rstrip("/") + ("" if urlsplit(endpoint).path.strip("/") else "/v1")


def _headers(key: str | None) -> dict[str, str]:
    if key is None:
        raise TtsError("missing TTS credentials", auth=True)
    return {"Authorization": f"Bearer {key}"} if key else {}


def _check_status(response: httpx2.Response) -> None:
    code = response.status_code
    if not 200 <= code < 300:
        raise TtsError(f"HTTP {code}", auth=code in (401, 403), rate_limited=code == 429)


class OpenAiPcmTtsClient:
    def __init__(
        self,
        provider: TtsProvider,
        voice: TtsVoiceProfile,
        *,
        explicit_key: str | None = None,
        env: Mapping[str, str] | None = None,
        cred_reader: CredReader | None = None,
        transport: httpx2.AsyncBaseTransport | None = None,
        telemetry: JsonlTelemetry | None = None,
    ):
        self.provider, self.voice, self.sample_rate = provider, voice, voice.sample_rate
        self._auth = partial(resolve_tts_provider_key, provider, explicit_key, env, cred_reader)
        self._telemetry = telemetry
        self._http = httpx2.AsyncClient(follow_redirects=False, transport=transport)

    async def _stream(self, text: str) -> AsyncGenerator[TtsChunk]:
        voice = self.voice
        headers = _headers(self._auth())
        body = {
            "input": text,
            "model": voice.model,
            "voice": voice.voice_id,
            "response_format": "pcm",
            "speed": voice.speed,
        }
        url = tts_api_base(self.provider.endpoint) + "/audio/speech"
        try:
            async with self._http.stream(
                "POST", url, json=body, headers=headers, timeout=voice.timeout_s
            ) as response:
                _check_status(response)
                rate = self.sample_rate
                if (raw := response.headers.get("X-Sample-Rate")) is not None:
                    if not re.fullmatch(r"[0-9]{4,5}", raw) or not 8000 <= int(raw) <= 96000:
                        raise TtsError("invalid X-Sample-Rate")
                    rate = int(raw)
                tail = b""
                async for block in response.aiter_bytes():
                    audio = tail + block
                    size = len(audio) & ~1
                    tail = audio[size:]
                    if size:
                        yield TtsChunk(audio[:size], rate)
                if tail:
                    raise TtsError("incomplete PCM sample")
        except (httpx2.RequestError, OSError):
            raise TtsConnectionError("TTS connection failed") from None
        except ValueError:
            raise TtsError("invalid TTS request or response") from None

    async def synthesize(
        self, text: str, *, cancel: asyncio.Event | None = None
    ) -> AsyncGenerator[TtsChunk]:
        start, tid = perf_counter(), current_trace_id.get() or new_trace_id()
        ok, samples = False, 0
        if cancel and cancel.is_set():
            return
        queue: asyncio.Queue[TtsChunk | Exception | None] = asyncio.Queue(1)

        async def produce() -> None:
            try:
                async with aclosing(self._stream(text)) as stream:
                    async for chunk in stream:
                        await queue.put(chunk)
            except Exception as exc:
                await queue.put(exc)
            else:
                await queue.put(None)

        producer = asyncio.create_task(produce())

        async def interrupt(event: asyncio.Event) -> None:
            await event.wait()
            producer.cancel()
            if not queue.empty():
                queue.get_nowait()
            queue.put_nowait(None)

        stop = asyncio.create_task(interrupt(cancel)) if cancel else None
        try:
            while True:
                item = await queue.get()
                if cancel and cancel.is_set():
                    return
                if isinstance(item, Exception):
                    raise item
                if item is None:
                    if not samples:
                        raise TtsError("empty PCM stream")
                    ok = True
                    return
                if not samples and self._telemetry:
                    self._telemetry.record_elapsed(
                        "tts.first_audio", start, tid, model=self.voice.model
                    )
                samples += len(item.pcm) // 2
                yield item
        finally:
            if stop:
                stop.cancel()
            if not producer.cancelling():
                producer.cancel()
            await asyncio.gather(producer, *((stop,) if stop else ()), return_exceptions=True)
            if self._telemetry:
                self._telemetry.record_elapsed(
                    "tts.synthesize", start, tid, ok=ok, model=self.voice.model, samples=samples
                )

    async def close(self) -> None:
        await self._http.aclose()


def make_tts_client(
    provider: TtsProvider,
    voice: TtsVoiceProfile,
    key: str | None,
    *,
    minimax: MinimaxConfig | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
    telemetry: JsonlTelemetry | None = None,
) -> OpenAiPcmTtsClient | MiniMaxTtsClient:
    if key is None or (provider.protocol == "minimax" and not key):
        raise TtsError("missing TTS credentials", auth=True)
    if provider.protocol == "openai_pcm":
        return OpenAiPcmTtsClient(
            provider, voice, explicit_key=key, transport=transport, telemetry=telemetry
        )
    legacy = minimax if (provider.id, voice.id) == ("minimax", "minimax/default") else None
    native = legacy or MinimaxConfig()
    cfg = replace(native, endpoint=provider.endpoint, **synthesis_settings(voice))
    if legacy is None or voice.timeout_s != TtsVoiceProfile.timeout_s:
        cfg = replace(
            cfg,
            connect_timeout_s=voice.timeout_s,
            first_audio_timeout_s=voice.timeout_s,
            stall_timeout_s=voice.timeout_s,
        )
    return MiniMaxTtsClient(cfg, api_key=key, telemetry=telemetry)


@dataclass(frozen=True)
class CustomVoice:
    id: str
    name: str


async def fetch_custom_voices(
    provider: TtsProvider,
    *,
    explicit_key: str | None = None,
    env: Mapping[str, str] | None = None,
    cred_reader: CredReader | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
    timeout_s: float = 10.0,
) -> list[CustomVoice]:
    if provider.protocol != "openai_pcm":
        raise TtsError("Minimax does not support custom voice listing")
    headers = _headers(resolve_tts_provider_key(provider, explicit_key, env, cred_reader))
    async with httpx2.AsyncClient(follow_redirects=False, transport=transport) as http:
        try:
            url = tts_api_base(provider.endpoint) + "/voices/custom"
            response = await http.get(url, headers=headers, timeout=timeout_s)
            _check_status(response)
            rows = response.json()["voices"]
            if not isinstance(rows, list):
                raise ValueError
            voices: dict[str, CustomVoice] = {}
            for row in cast(list[Any], rows):
                ref = row["id"]
                name = row.get("name", ref)
                if not isinstance(ref, str) or not ref.strip() or not isinstance(name, str):
                    raise ValueError
                voices.setdefault(ref, CustomVoice(ref, name or ref))
            return list(voices.values())
        except (httpx2.RequestError, OSError):
            raise TtsConnectionError("TTS connection failed") from None
        except (ValueError, KeyError, TypeError, RecursionError):
            raise TtsError("invalid custom voices response") from None


@dataclass(frozen=True)
class TtsTestResult:
    ok: bool
    latency_ms: float
    protocol: TtsProtocolKind
    detail: str
    tested_voice: str | None = None
    sample_rate: int | None = None
    pcm_bytes: int | None = None
    voices_count: int | None = None


async def test_tts_provider(
    provider: TtsProvider,
    *,
    voice: TtsVoiceProfile | None = None,
    explicit_key: str | None = None,
    env: Mapping[str, str] | None = None,
    cred_reader: CredReader | None = None,
    transport: httpx2.AsyncBaseTransport | None = None,
    timeout_s: float = 12.0,
) -> TtsTestResult:
    start = perf_counter()
    first_audio = None
    count = rate = size = None
    detail = "ok"
    try:
        async with asyncio.timeout(timeout_s):
            if provider.protocol == "openai_pcm" and voice is None:
                voices = await fetch_custom_voices(
                    provider,
                    explicit_key=explicit_key,
                    env=env,
                    cred_reader=cred_reader,
                    transport=transport,
                    timeout_s=timeout_s,
                )
                count = len(voices)
            else:
                cfg = MinimaxConfig()
                voice = voice or TtsVoiceProfile("probe", provider.id, cfg.model, cfg.voice_id)
                key = resolve_tts_provider_key(provider, explicit_key, env, cred_reader)
                client = make_tts_client(provider, voice, key, transport=transport)
                cancel = asyncio.Event()
                try:
                    stream = client.synthesize("测试", cancel=cancel)
                    async with aclosing(cast(AsyncGenerator[TtsChunk], stream)):
                        async for chunk in stream:
                            if chunk.pcm:
                                first_audio = perf_counter()
                                rate, size = chunk.sample_rate, len(chunk.pcm)
                                cancel.set()
                                break
                        else:
                            raise TtsError("empty PCM stream")
                finally:
                    await client.close()
    except TtsError as exc:
        detail = str(exc)
    except Exception:
        detail = "TTS probe failed"
    latency = ((first_audio or perf_counter()) - start) * 1000
    tested = voice.voice_id if voice else None
    ok = detail == "ok"
    return TtsTestResult(ok, latency, provider.protocol, detail, tested, rate, size, count)
