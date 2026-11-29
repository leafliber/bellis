"""Authenticated console operations for speech providers, voices and routing."""

import asyncio
import re
from dataclasses import asdict
from time import monotonic
from typing import Any, cast

from bellis_common.cred import CredError
from bellis_common.secret_cli import SECRET_NAME_RE

from .console_http import Data, HttpError
from .tts import MinimaxConfig, TtsError
from .tts_config import (
    TtsConfigError,
    TtsProvider,
    TtsRoute,
    TtsVoiceProfile,
    default_tts_cred_target,
)
from .tts_http import TtsTestResult
from .tts_manager import HostTtsManager

_PROVIDER = {"id", "name", "protocol", "endpoint", "auth_mode", "enabled"}
_VOICE = {
    "id",
    "provider_id",
    "model",
    "voice_id",
    "display_name",
    "enabled",
    "sample_rate",
    "speed",
    "timeout_s",
    "vol",
    "pitch",
    "emotion",
    "language_boost",
}
_TEST = {"voice_ref", "voice_id", "model", "sample_rate", "speed"}


def _fields(data: Data, allowed: set[str]) -> None:
    if data.keys() - allowed:
        raise TtsConfigError("invalid fields")


def _text(data: Data, name: str, default: str = "") -> str:
    value = data.get(name, default)
    if not isinstance(value, str) or (value and not value.isprintable()):
        raise TtsConfigError("invalid text")
    return value.strip()


def _provider(manager: HostTtsManager, data: Data, *, draft: bool = False) -> TtsProvider:
    ref = _text(data, "provider_id") if "provider_id" in data else _text(data, "id")
    saved = next((p for p in manager.config.providers if p.id == ref), None)
    if "provider_id" in data and not saved:
        raise TtsConfigError("unknown provider")
    if "id" in data and _text(data, "id") != ref:
        raise TtsConfigError("conflicting provider references")
    ref = ref or ("draft" if draft else "")
    options: dict[str, Any] = asdict(saved) if saved else {"name": ref if draft else ""}
    options.update({k: v for k, v in data.items() if k in _PROVIDER}, id=ref)
    if not {"protocol", "endpoint"} <= options.keys():
        raise TtsConfigError("incomplete provider")
    if target := _text(data, "cred_target"):
        if target != default_tts_cred_target(ref) and not SECRET_NAME_RE.fullmatch(target):
            raise TtsConfigError("invalid credential target")
        targets = saved.cred_targets if saved else ()
        options["cred_targets"] = (target, *(t for t in targets if t != target))
    return TtsProvider(**options)


def _voice(data: Data, used: set[str]) -> TtsVoiceProfile:
    options: dict[str, Any] = dict(data)
    provider, voice = _text(data, "provider_id"), _text(data, "voice_id")
    ref = _text(data, "id")
    if not ref:
        stem = re.sub(r"[^A-Za-z0-9._:/-]+", "-", f"{provider}/{voice}")[:128]
        ref = stem
        suffix = 2
        while ref in used:
            tail = f"-{suffix}"
            ref = stem[: 128 - len(tail)] + tail
            suffix += 1
    options.update(id=ref, provider_id=provider, voice_id=voice, model=_text(data, "model"))
    return TtsVoiceProfile(**options)


async def _batch(manager: HostTtsManager, data: Data) -> Data:
    _fields(data, {"provider_id", "model", "voices", "sample_rate", "speed"})
    raw = data.get("voices")
    if not isinstance(raw, list) or len(cast(list[object], raw)) > 50:
        raise TtsConfigError("invalid batch")
    provider, model = _text(data, "provider_id"), _text(data, "model")
    if not model:
        raise TtsConfigError("missing model")
    if not any(p.id == provider for p in manager.config.providers):
        raise TtsConfigError("unknown provider")
    existing = {
        v.voice_id for v in manager.config.voices if (v.provider_id, v.model) == (provider, model)
    }
    used = {v.id for v in manager.config.voices}
    additions: list[TtsVoiceProfile] = []
    defaults = {k: v for k, v in data.items() if k != "voices"}
    rows = cast(list[object], raw)
    for row in rows:
        if not isinstance(row, dict):
            raise TtsConfigError("invalid voice row")
        item = cast(Data, row)
        _fields(item, {"id", "name"})
        voice = _voice(
            {**defaults, "voice_id": _text(item, "id"), "display_name": _text(item, "name")}, used
        )
        if voice.voice_id not in existing:
            additions.append(voice)
            existing.add(voice.voice_id)
            used.add(voice.id)
    if additions:
        await manager.add_voices(tuple(additions))
    return {"added": len(additions), "skipped": len(rows) - len(additions)}


def _test_voice(
    manager: HostTtsManager, provider: TtsProvider, data: Data
) -> TtsVoiceProfile | None:
    if "voice_ref" in data:
        if data.keys() & (_TEST - {"voice_ref"}):
            raise TtsConfigError("conflicting voice selection")
        ref = _text(data, "voice_ref")
        for v in manager.config.voices:
            if v.id == ref and v.provider_id == provider.id:
                return v
        raise TtsConfigError("unknown voice")
    if not data.keys() & _TEST:
        return None
    native = MinimaxConfig()
    options: dict[str, Any] = {
        "model": native.model if provider.protocol == "minimax" else "cosyvoice-v3",
        "voice_id": native.voice_id if provider.protocol == "minimax" else "",
    }
    options.update({k: v for k, v in data.items() if k in _TEST})
    return TtsVoiceProfile("probe", provider.id, **options)


async def _probe(manager: HostTtsManager, data: Data, test: bool) -> Data:
    allowed = (_PROVIDER - {"enabled"}) | {"provider_id", "cred_target", "api_key"}
    _fields(data, allowed | _TEST if test else allowed)
    provider = _provider(manager, data, draft=True)
    key = _text(data, "api_key") or None
    voice = _test_voice(manager, provider, data) if test else None
    start = monotonic()
    try:
        async with asyncio.timeout(15):
            if test:
                result = await manager.test_provider(draft=provider, api_key=key, voice=voice)
                return {"ok": result.ok, "result": asdict(result)}
            if provider.protocol != "openai_pcm":
                return {"ok": False, "code": "unsupported", "voices": []}
            voices = await manager.fetch_voices(draft=provider, api_key=key)
            return {"ok": True, "voices": [asdict(v) for v in voices]}
    except (TimeoutError, TtsError) as exc:
        if isinstance(exc, TimeoutError):
            code = "timeout"
        elif exc.auth:
            code = "authentication_failed"
        else:
            code = "rate_limited" if exc.rate_limited else "tts_request_failed"
        if test:
            result = TtsTestResult(
                False,
                (monotonic() - start) * 1000,
                provider.protocol,
                code,
                voice.voice_id if voice else None,
            )
            return {"ok": False, "result": asdict(result)}
        return {"ok": False, "code": code, "voices": []}


async def _dispatch(manager: HostTtsManager, method: str, path: str, data: Data) -> Data:
    if path == "config":
        if method != "GET":
            raise HttpError(405)
        return manager.console_snapshot()
    if method != "POST":
        raise HttpError(405)
    extra: Data = {}
    if path == "provider/save":
        _fields(data, _PROVIDER | {"cred_target", "api_key", "clear_api_key"})
        clear = data.get("clear_api_key", False)
        if not isinstance(clear, bool):
            raise TtsConfigError("invalid clear_api_key")
        provider = _provider(manager, data)
        key, target = _text(data, "api_key"), _text(data, "cred_target")
        if not target and (key or clear) and provider.cred_targets:
            target = provider.cred_targets[0]
        await manager.save_provider(
            provider, api_key=key, clear_api_key=clear, cred_target=target or None
        )
    elif path == "provider/delete":
        _fields(data, {"provider_id"})
        await manager.delete_provider(_text(data, "provider_id"))
    elif path in ("provider/test", "provider/voices/fetch"):
        return await _probe(manager, data, path == "provider/test")
    elif path == "voice/save":
        _fields(data, _VOICE)
        await manager.save_voice(_voice(data, {v.id for v in manager.config.voices}))
    elif path == "voice/batch-add":
        extra = await _batch(manager, data)
    elif path == "voice/delete":
        _fields(data, {"voice_id"})
        await manager.delete_voice(_text(data, "voice_id"))
    elif path == "route/save":
        _fields(data, {"primary", "fallbacks", "cooldown_s", "failure_threshold"})
        options: dict[str, Any] = dict(data)
        refs = options.get("fallbacks", [])
        if not isinstance(refs, list):
            raise TtsConfigError("invalid fallbacks")
        if options.get("primary") == "":
            options["primary"] = None
        options["fallbacks"] = tuple(cast(list[object], refs))
        await manager.save_route(TtsRoute(**options))
    elif path == "health/reset":
        _fields(data, set())
        await manager.reset_health()
    else:
        raise HttpError(404)
    return {"ok": True, **extra, "config": manager.console_snapshot()}


async def handle_tts_api(
    manager: HostTtsManager | None, method: str, path: str, data: Data
) -> Data:
    if manager is None:
        raise HttpError(503, "tts_unavailable")
    try:
        return await _dispatch(manager, method, path.removeprefix("/api/tts/"), data)
    except TtsConfigError as exc:
        detail = str(exc)
        if detail == "primary voice is in use":
            raise HttpError(409, "primary_voice_in_use") from None
        for entity in ("provider", "voice"):
            if detail in (f"unknown {entity}", f"invalid {entity} reference"):
                raise HttpError(404, f"unknown_{entity}") from None
        raise HttpError(400, "invalid_tts_config") from None
    except CredError:
        raise HttpError(503, "cred_store_error") from None
