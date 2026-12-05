"""Provider-specific request bodies and response envelopes."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast, get_args
from urllib.parse import quote, urlsplit

from .config import LlmModelProfile, LlmProvider, ProtocolKind

type ErrorCode = Literal[
    "invalid_config",
    "missing_credentials",
    "timeout",
    "http_error",
    "network_error",
    "invalid_json",
    "schema_error",
    "truncated",
    "closed",
    "cancelled",
]
type Object = dict[str, Any]


class LlmCallError(Exception):
    def __init__(
        self, code: ErrorCode, *, status_code: int | None = None, schema_issue: str | None = None
    ) -> None:
        self.code: ErrorCode = code if code in get_args(ErrorCode.__value__) else "invalid_config"
        self.status_code = (
            status_code if type(status_code) is int and 100 <= status_code <= 599 else None
        )
        self.schema_issue = (
            schema_issue
            if schema_issue
            in (
                None,
                "bad_envelope",
                "not_object",
                "missing_required",
                "unexpected_keys",
                "token_counts",
                "empty_stream",
                "model_list",
            )
            else "bad_envelope"
        )
        self.retryable = self.code not in ("invalid_config", "closed", "cancelled")
        super().__init__(self.code)


@dataclass(frozen=True)
class LlmMessage:
    role: Literal["system", "user", "assistant"]
    text: str
    image_media_type: str | None = None
    image_base64: str | None = None

    def __post_init__(self) -> None:
        if (
            self.role not in ("system", "user", "assistant")
            or type(self.text) is not str
            or (self.image_media_type is None) != (self.image_base64 is None)
        ):
            raise LlmCallError("invalid_config")


@dataclass(frozen=True)
class LlmUsage:
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int


@dataclass(frozen=True)
class LlmCompletionResult:
    text: str
    model: str
    finish_reason: str | None
    dur_ms: float
    usage: LlmUsage | None
    provider_id: str
    model_ref: str
    protocol: ProtocolKind


def api_base(p: LlmProvider) -> str:
    base = p.base_url
    path = urlsplit(base).path
    if p.protocol == "anthropic" and not path.endswith("/v1"):
        return base + "/v1"
    if p.protocol == "gemini" and not path.endswith(("/v1", "/v1beta")):
        return base + "/v1beta"
    return base


def request_url(p: LlmProvider, model: str, stream: bool) -> str:
    paths = {
        "openai_chat": "/chat/completions",
        "openai_responses": "/responses",
        "anthropic": "/messages",
    }
    if p.protocol != "gemini":
        return api_base(p) + paths[p.protocol]
    method = ":streamGenerateContent?alt=sse" if stream else ":generateContent"
    return f"{api_base(p)}/models/{quote(model.removeprefix('models/'), safe='')}{method}"


def _parts(protocol: ProtocolKind, m: LlmMessage) -> list[Object]:
    if protocol == "gemini":
        parts: list[Object] = [{"text": m.text}]
    else:
        kind = "input_text" if protocol == "openai_responses" else "text"
        parts = [{"type": kind, "text": m.text}]
    if m.image_base64 is None:
        return parts
    if protocol in ("openai_chat", "openai_responses"):
        url = f"data:{m.image_media_type};base64,{m.image_base64}"
        if protocol == "openai_chat":
            parts.append({"type": "image_url", "image_url": {"url": url}})
        else:
            parts.append({"type": "input_image", "image_url": url})
    elif protocol == "anthropic":
        parts.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": m.image_media_type,
                    "data": m.image_base64,
                },
            }
        )
    else:
        parts.append({"inlineData": {"mimeType": m.image_media_type, "data": m.image_base64}})
    return parts


def request_body(
    protocol: ProtocolKind,
    model: LlmModelProfile,
    messages: Sequence[LlmMessage],
    stream: bool,
    *,
    local_openai_compat: bool = False,
) -> Object:
    if not messages or any(
        m.image_base64 is not None
        and (not model.supports_vision or (m.role == "system" and protocol != "openai_chat"))
        for m in messages
    ):
        raise LlmCallError("invalid_config")
    system = "\n\n".join(m.text for m in messages if m.role == "system")
    history = [m for m in messages if m.role != "system"]
    temperature = {} if model.temperature is None else {"temperature": model.temperature}
    effort = model.reasoning_effort
    if protocol == "gemini":
        gen: Object = {"maxOutputTokens": model.max_tokens, **temperature}
        if effort is not None:
            gen["thinkingConfig"] = {
                "thinkingBudget": {"none": 0, "low": 1024, "medium": 4096, "high": 8192}[effort]
            }
        if model.response_format_json:
            gen["responseMimeType"] = "application/json"
        body: Object = {
            "generationConfig": gen,
            "contents": [
                {"role": "model" if m.role == "assistant" else "user", "parts": _parts(protocol, m)}
                for m in history
            ],
        }
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        return body
    body = {"model": model.model, **temperature}
    if stream:
        body["stream"] = True
    if protocol == "openai_responses":
        body["max_output_tokens"] = model.max_tokens
        body["input"] = [{"role": m.role, "content": _parts(protocol, m)} for m in history]
        if system:
            body["instructions"] = system
        if model.response_format_json:
            body["text"] = {"format": {"type": "json_object"}}
        if effort is not None:
            body["reasoning"] = {"effort": effort}
    elif protocol == "anthropic":
        body["max_tokens"] = model.max_tokens
        body["messages"] = [{"role": m.role, "content": _parts(protocol, m)} for m in history]
        if system:
            body["system"] = system
        budget = {"low": 1024, "medium": 2048, "high": 4096}.get(effort or "")
        if budget is not None and model.max_tokens > budget:
            body["thinking"] = {"type": "enabled", "budget_tokens": budget}
            body.pop("temperature", None)
    else:
        body["max_tokens"] = model.max_tokens
        body["messages"] = [
            {"role": m.role, "content": m.text if m.image_base64 is None else _parts(protocol, m)}
            for m in messages
        ]
        if model.response_format_json:
            body["response_format"] = {"type": "json_object"}
        if effort is not None:
            body["reasoning_effort"] = effort
            if effort == "none" and local_openai_compat:
                body["chat_template_kwargs"] = {"enable_thinking": False}
    return body


def obj(raw: object) -> Object:
    if not isinstance(raw, dict):
        raise LlmCallError("schema_error", schema_issue="not_object")
    return cast(Object, raw)


def objects(raw: object) -> list[Object]:
    if not isinstance(raw, list):
        raise LlmCallError("schema_error", schema_issue="bad_envelope")
    return [obj(x) for x in cast(list[object], raw)]


def _str(value: object) -> str:
    if not isinstance(value, str):
        raise LlmCallError("schema_error", schema_issue="bad_envelope")
    return value


def _first(raw: object) -> Object:
    items = objects(raw)
    if not items:
        raise LlmCallError("schema_error", schema_issue="bad_envelope")
    return items[0]


def _usage(protocol: ProtocolKind, data: Object) -> LlmUsage | None:
    raw = data.get("usageMetadata" if protocol == "gemini" else "usage")
    if raw is None:
        return None
    u = obj(raw)
    keys = {
        "openai_chat": ("prompt_tokens", "completion_tokens", "total_tokens"),
        "openai_responses": ("input_tokens", "output_tokens", "total_tokens"),
        "anthropic": ("input_tokens", "output_tokens", "total_tokens"),
        "gemini": ("promptTokenCount", "candidatesTokenCount", "totalTokenCount"),
    }[protocol]
    prompt, completion, total = (u.get(k) for k in keys)
    if (
        type(prompt) is not int
        or prompt < 0
        or type(completion) is not int
        or completion < 0
        or (total is not None and (type(total) is not int or total < 0))
    ):
        raise LlmCallError("schema_error", schema_issue="token_counts")
    return LlmUsage(prompt, completion, prompt + completion if total is None else total)


def _gemini_text(candidate: Object) -> str:
    parts = obj(candidate.get("content", {})).get("parts", [])
    return "".join(_str(p["text"]) for p in objects(parts) if not p.get("thought") and "text" in p)


def completion(protocol: ProtocolKind, data: Object) -> tuple[str, str | None, LlmUsage | None]:
    if "error" in data or data.get("status") == "failed":
        raise LlmCallError("http_error")
    if protocol == "openai_chat":
        choice = _first(data.get("choices"))
        reason = choice.get("finish_reason")
        if reason not in (None, "length", "stop", "content_filter", "function_call", "tool_calls"):
            reason = "unknown"
        msg = obj(choice.get("message"))
        content = msg.get("content")
        if (content is None or content == "") and isinstance(msg.get("reasoning_content"), str):
            raise LlmCallError("truncated")
        text = _str(content)
    elif protocol == "openai_responses":
        text = data.get("output_text")
        if text is None:
            text = "".join(
                _str(part.get("text"))
                for msg in objects(data.get("output"))
                if msg.get("type") == "message"
                for part in objects(msg.get("content"))
                if part.get("type") == "output_text"
            )
        text = _str(text)
        reason = "stop"
        if data.get("status") == "incomplete":
            why = obj(data.get("incomplete_details")).get("reason")
            reason = "content_filter" if why == "content_filter" else "length"
    elif protocol == "anthropic":
        text = "".join(
            _str(p.get("text")) for p in objects(data.get("content")) if p.get("type") == "text"
        )
        reason = {
            "end_turn": "stop",
            "stop_sequence": "stop",
            "max_tokens": "length",
            "refusal": "content_filter",
        }.get(_str(data.get("stop_reason")), "unknown")
    else:
        candidate = _first(data.get("candidates"))
        text = _gemini_text(candidate)
        reason = {
            "STOP": "stop",
            "MAX_TOKENS": "length",
            "SAFETY": "content_filter",
            "RECITATION": "content_filter",
            "PROHIBITED_CONTENT": "content_filter",
        }.get(_str(candidate.get("finishReason")), "unknown")
    return text, reason, _usage(protocol, data)


def stream_delta(protocol: ProtocolKind, event: str, data: Object) -> tuple[str, bool]:
    kind = data.get("type", event)
    if "error" in data or kind in ("error", "response.failed") or event == "error":
        raise LlmCallError("http_error")
    if protocol == "openai_chat":
        choices = objects(data.get("choices"))
        choice = choices[0] if choices else {}
        reason = choice.get("finish_reason")
        if reason in ("length", "content_filter"):
            raise LlmCallError("truncated")
        delta = obj(choice.get("delta", {}))
        content = delta.get("content")
        return "" if content is None else _str(content), reason == "stop"
    if protocol == "openai_responses":
        if kind == "response.output_text.delta":
            return _str(data.get("delta")), False
        return "", kind in ("response.completed", "response.incomplete")
    if protocol == "anthropic":
        if kind == "content_block_delta":
            delta = obj(data.get("delta"))
            if delta.get("type") == "text_delta":
                return _str(delta.get("text")), False
        return "", kind == "message_stop"
    candidates = objects(data.get("candidates", []))
    if not candidates:
        return "", False
    return _gemini_text(candidates[0]), "finishReason" in candidates[0]
