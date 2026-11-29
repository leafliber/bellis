"""Authenticated console operations for the Host-owned LLM registry."""

import asyncio
import hashlib
import re
from dataclasses import asdict
from typing import Any, cast

from bellis_common.cred import CredError
from bellis_common.llm import (
    ALL_SLOTS,
    LlmCallError,
    LlmConfigError,
    LlmModelProfile,
    LlmProvider,
    ProviderTestResult,
    SlotRoute,
    default_provider_cred_target,
)
from bellis_common.secret_cli import SECRET_NAME_RE

from .console_http import Data, HttpError
from .llm_manager import HostLlmManager

_PROVIDER = {"id", "name", "protocol", "base_url", "auth_mode", "enabled", "cred_target", "api_key"}
_MODEL = {
    "id",
    "provider_id",
    "model",
    "display_name",
    "enabled",
    "supports_vision",
    "response_format_json",
    "reasoning_effort",
    "max_tokens",
    "temperature",
    "timeout_s",
}


def _fields(data: Data, allowed: set[str]) -> None:
    if data.keys() - allowed:
        raise LlmConfigError("invalid fields")


def _string(data: Data, key: str, default: str = "") -> str:
    value = data.get(key, default)
    if not isinstance(value, str) or (value and not value.isprintable()):
        raise LlmConfigError("invalid text")
    return value.strip()


def _flag(data: Data, key: str, default: bool) -> bool:
    value = data.get(key, default)
    if type(value) is not bool:
        raise LlmConfigError("invalid flag")
    return value


def _strings(value: object) -> list[str]:
    if not isinstance(value, list):
        raise LlmConfigError("invalid list")
    result: list[str] = []
    for item in cast(list[object], value):
        if not isinstance(item, str) or not item.strip() or not item.isprintable():
            raise LlmConfigError("invalid list item")
        result.append(item)
    return result


def _saved(manager: HostLlmManager, provider_id: str) -> LlmProvider:
    for provider in manager.config.providers:
        if provider.id == provider_id:
            return provider
    raise LlmConfigError("unknown provider")


def _provider(data: Data, saved: LlmProvider | None, *, draft: bool = False) -> LlmProvider:
    provider_id = _string(data, "id", saved.id if saved else ("draft" if draft else ""))
    target = _string(data, "cred_target")
    targets = saved.cred_targets if saved else ()
    if target:
        if target != default_provider_cred_target(provider_id) and not SECRET_NAME_RE.fullmatch(
            target
        ):
            raise LlmConfigError("invalid credential target")
        targets = (target, *(t for t in targets if t != target))
    options: dict[str, Any] = {
        k: data[k] for k in ("protocol", "base_url", "auth_mode", "enabled") if k in data
    }
    if saved:
        options = {**asdict(saved), **options}
    options.update(
        id=provider_id,
        name=_string(data, "name", saved.name if saved else (provider_id if draft else "")),
        cred_targets=targets,
    )
    if "protocol" not in options or "base_url" not in options:
        raise LlmConfigError("incomplete provider")
    return LlmProvider(**options)


def _model_id(provider_id: str, model: str, used: set[str]) -> str:
    stem = re.sub(r"[^A-Za-z0-9._:/-]+", "-", f"{provider_id}/{model}")
    if stem == f"{provider_id}/{model}" and len(stem) <= 128 and stem not in used:
        return stem
    digest = hashlib.sha256(model.encode()).hexdigest()[:12]
    base = stem[:108] + "-" + digest
    ref = base
    suffix = 1
    while ref in used:
        ref = f"{base}-{suffix}"
        suffix += 1
    return ref


async def _batch(manager: HostLlmManager, data: Data) -> Data:
    _fields(data, {"provider_id", "models", "supports_vision", "response_format_json"})
    provider = _saved(manager, _string(data, "provider_id"))
    names = _strings(data.get("models"))
    if len(names) > 50:
        raise LlmConfigError("batch limit")
    vision = _flag(data, "supports_vision", False)
    json_mode = _flag(data, "response_format_json", True)
    existing = {m.model for m in manager.config.models if m.provider_id == provider.id}
    ids = {m.id for m in manager.config.models}
    additions: list[LlmModelProfile] = []
    for name in names:
        if name in existing:
            continue
        ref = _model_id(provider.id, name, ids)
        additions.append(
            LlmModelProfile(
                ref, provider.id, name, supports_vision=vision, response_format_json=json_mode
            )
        )
        existing.add(name)
        ids.add(ref)
    await manager.add_models(tuple(additions))
    return {"added": len(additions), "skipped": len(names) - len(additions)}


async def _probe(manager: HostLlmManager, data: Data, *, test: bool) -> Data:
    _fields(data, (_PROVIDER - {"enabled"}) | {"provider_id"} | ({"model"} if test else set()))
    saved_id = _string(data, "provider_id")
    saved = (
        _saved(manager, saved_id)
        if saved_id
        else next((p for p in manager.config.providers if p.id == data.get("id")), None)
    )
    provider = _provider(data, saved, draft=True)
    key = _string(data, "api_key") or None
    model = _string(data, "model") or None
    loop = asyncio.get_running_loop()
    start = loop.time()
    try:
        async with asyncio.timeout(15):
            if test:
                result = await manager.test_provider(draft=provider, api_key=key, model=model)
                return {"ok": result.ok, "result": asdict(result)}
            models = await manager.fetch_models(draft=provider, api_key=key)
            return {"ok": True, "models": models}
    except (TimeoutError, LlmCallError) as exc:
        code = exc.code if isinstance(exc, LlmCallError) else "timeout"
        if test:
            result = ProviderTestResult(
                False, (loop.time() - start) * 1000, provider.protocol, code, model
            )
            return {"ok": False, "result": asdict(result)}
        status = exc.status_code if isinstance(exc, LlmCallError) else None
        return {"ok": False, "code": code, "status_code": status, "models": []}


def _route(value: object) -> SlotRoute:
    if not isinstance(value, dict):
        raise LlmConfigError("invalid slot")
    options = cast(dict[str, Any], value).copy()
    _fields(options, {"primary", "fallbacks", "cooldown_s", "failure_threshold"})
    if options.get("primary") == "":
        options["primary"] = None
    options["fallbacks"] = tuple(_strings(options.get("fallbacks", [])))
    return SlotRoute(**options)


async def _dispatch(manager: HostLlmManager, method: str, path: str, data: Data) -> Data:
    if path == "config":
        if method != "GET":
            raise HttpError(405)
        return manager.console_snapshot()
    if method != "POST":
        raise HttpError(405)
    extra: Data = {}
    if path == "provider/save":
        _fields(data, _PROVIDER | {"clear_api_key"})
        saved = next((p for p in manager.config.providers if p.id == data.get("id")), None)
        await manager.save_provider(
            _provider(data, saved),
            api_key=_string(data, "api_key"),
            clear_api_key=_flag(data, "clear_api_key", False),
            cred_target=_string(data, "cred_target") or None,
        )
    elif path == "provider/delete":
        _fields(data, {"provider_id"})
        await manager.delete_provider(_string(data, "provider_id"))
    elif path in ("provider/test", "provider/models/fetch"):
        return await _probe(manager, data, test=path == "provider/test")
    elif path == "model/save":
        _fields(data, _MODEL)
        provider = _saved(manager, _string(data, "provider_id"))
        name = _string(data, "model")
        options: dict[str, Any] = dict(data)
        ref = _string(data, "id")
        if not ref:
            ref = _model_id(provider.id, name, {m.id for m in manager.config.models})
            for model in manager.config.models:
                if (model.provider_id, model.model) == (provider.id, name):
                    ref = model.id
                    break
        options.update(id=ref, model=name, provider_id=provider.id)
        await manager.save_model(LlmModelProfile(**options))
    elif path == "model/batch-add":
        extra = await _batch(manager, data)
    elif path == "model/delete":
        _fields(data, {"model_id"})
        await manager.delete_model(_string(data, "model_id"))
    elif path == "routes/save":
        _fields(data, set(ALL_SLOTS))
        if not data:
            raise LlmConfigError("empty routes")
        await manager.save_routes(**{slot: _route(options) for slot, options in data.items()})
    elif path == "health/reset":
        _fields(data, {"slot"})
        slot = _string(data, "slot")
        if slot != "slow_director" and slot != "fast_vlm" and slot != "all":
            raise LlmConfigError("invalid slot")
        await manager.reset_health(slot)
    else:
        raise HttpError(404)
    return {"ok": True, **extra, "config": manager.console_snapshot()}


async def handle_llm_api(
    manager: HostLlmManager | None, method: str, path: str, data: Data
) -> Data:
    if manager is None:
        raise HttpError(503, "llm_unavailable")
    try:
        return await _dispatch(manager, method, path.removeprefix("/api/llm/"), data)
    except LlmConfigError as exc:
        detail = str(exc)
        if "primary model is in use" in detail:
            raise HttpError(409, "primary_model_in_use") from None
        for entity in ("provider", "model"):
            if f"unknown {entity}" in detail or detail == f"invalid {entity} reference":
                raise HttpError(404, f"unknown_{entity}") from None
        raise HttpError(400, "invalid_llm_config") from None
    except CredError:
        raise HttpError(503, "cred_store_error") from None
