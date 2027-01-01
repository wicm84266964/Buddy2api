"""QwenWork chat client. Isolated COSY/SSE stack; never uses WorkBuddy fingerprint."""

from __future__ import annotations

import json
import re
import time
import uuid
from typing import AsyncGenerator, NamedTuple

import httpx

import http_pool

import rate_limiter

import auth_manager
import database as db
from providers.usage import credit_amount, token_counts
from reasoning_controls import resolve_reasoning_control
from providers.qwenwork import cosy
from providers.qwenwork.encode import EncodeError
from providers.qwenwork.constants import (
    BUILD,
    BUSINESS_PRODUCT,
    BUSINESS_TYPE,
    CHANNEL_ID,
    CHAT_PATH,
    CHAT_QUERY,
    CLIENT_TYPE,
    COSY_VERSION,
    DATA_POLICY,
    GATEWAY,
    IDE_VERSION,
    LOGIN_VERSION,
    MACHINE_OS,
    MACHINE_TYPE,
    RELEASE_VERSION,
    RETRYABLE_STATUS,
    SCENE,
    USER_AGENT,
)
from providers.qwenwork.token import is_token_expired, refresh_account
_ACCOUNT_RETRYABLE_STATUS = {401, 402, 403, 429, 503}
# HTTP 400 is eligible only when _invalid_input recognizes a balance/quota code.
_RETRYABLE_STATUS = RETRYABLE_STATUS | {400, 401, 402, 403}


def translate_model(model: str) -> str:
    import aliases

    inner = (model or "qwork-advanced").strip() or "qwork-advanced"
    return aliases.resolve(CHANNEL_ID, inner)


def chat_url() -> str:
    return f"{GATEWAY}{CHAT_PATH}?{CHAT_QUERY}"


def _packed_request(account: dict, raw: str, model: str) -> tuple[str, dict[str, str], str]:
    from providers.qwenwork.encode import prepare_infer

    uid, name, email, token = _ids(account)
    extra = account.get("extra") if isinstance(account.get("extra"), dict) else {}
    machine_id = str(extra.get("login_device_id") or "")
    prepared = prepare_infer(
        body=raw,
        model_key=model,
        machine_id=machine_id,
        uid=uid,
        name=name,
        email=email,
        access_token=token,
    )
    headers = static_headers(model, str(uuid.uuid4()), machine_id)
    headers.update(prepared.headers)
    return prepared.url, headers, prepared.body


def _ids(account: dict) -> tuple[str, str, str, str]:
    extra = account.get("extra") if isinstance(account.get("extra"), dict) else {}
    uid = str(account.get("uid") or extra.get("uid") or "")
    name = str(account.get("nickname") or account.get("name") or extra.get("name") or "")
    email = str(extra.get("email") or "")
    token = str(account.get("access_token") or "")
    return uid, name, email, token


def _log(api_key_info, account, model_name, stream, prompt_t, completion_t, total_t,
         finish_reason, status_code, error_msg, t0, increment_usage=True, *, usage=None):
    try:
        db.record_request(
            {
                "api_key_id": api_key_info["id"] if api_key_info else None,
                "api_key_name": api_key_info["name"] if api_key_info else None,
                "account_id": account["id"] if account else None,
                "account_name": account.get("name") if account else None,
                "provider": CHANNEL_ID,
                "model": model_name,
                "resolved_model": (api_key_info.get("_resolved_model")
                                   if isinstance(api_key_info, dict) else None) or model_name,
                "stream": 1 if stream else 0,
                "prompt_tokens": prompt_t,
                "completion_tokens": completion_t,
                "total_tokens": total_t,
                "credit": credit_amount(usage),
                "finish_reason": finish_reason,
                "duration_ms": int((time.time() - t0) * 1000),
                "status_code": status_code,
                "error_msg": error_msg,
                "increment_usage": increment_usage,
            }
        )
    except Exception:
        pass


_IMAGE_PLACEHOLDER = "[image omitted]"
_EMPTY_CONTENT_PLACEHOLDER = "(empty)"
_UNSUPPORTED_CONTENT_PLACEHOLDER = "[unsupported content]"
_TEXT_PART_LIMIT = 16 * 1024


def _image_part(value: dict) -> dict | None:
    source = value.get("image_url", value.get("image"))
    if isinstance(source, dict):
        url = source.get("url")
        detail = source.get("detail")
    else:
        url = source
        detail = value.get("detail")
    if not isinstance(url, str) or not url:
        return None
    image_url = {"url": url}
    if detail is not None:
        image_url["detail"] = detail
    return {"type": "image_url", "image_url": image_url}


def _content_parts(value, *, supports_images: bool) -> list[dict]:
    if isinstance(value, str):
        return [{"type": "text", "text": value}]
    if isinstance(value, dict):
        kind = value.get("type")
        if kind in ("text", "input_text", "output_text"):
            for key in ("text", "content", "value"):
                text = value.get(key)
                if isinstance(text, str) and text:
                    return [{"type": "text", "text": text[:_TEXT_PART_LIMIT]}]
            return [{"type": "text", "text": ""}]
        if kind in ("image_url", "input_image", "image"):
            image = _image_part(value)
            return [image] if image is not None and supports_images else [
                {"type": "text", "text": _IMAGE_PLACEHOLDER}
            ]
        # Unknown parts can carry inline file/image data; don't stringify them.
        return [{"type": "text", "text": _UNSUPPORTED_CONTENT_PLACEHOLDER}]
    if isinstance(value, list):
        parts = []
        for item in value:
            parts.extend(_content_parts(item, supports_images=supports_images))
        return parts
    if value is None:
        return []
    return [{"type": "text", "text": str(value)}]


def _content_for_model(value, *, supports_images: bool, force_text: bool = False, empty_placeholder: str = ""):
    parts = _content_parts(value, supports_images=supports_images and not force_text)
    if not force_text and supports_images and any(part.get("type") == "image_url" for part in parts):
        return parts
    text = "\n".join(part.get("text", _IMAGE_PLACEHOLDER) for part in parts).strip()
    return text or empty_placeholder


def _model_supports_images(model: str) -> bool:
    from provider_capabilities import supports_images

    return supports_images("qwenwork", model)

def _tool_result_id(item: dict) -> str:
    if item.get("role") == "tool":
        return str(item.get("tool_call_id") or item.get("toolCallId") or "")
    return ""


def _repair_tool_history(source: list[dict]) -> list[dict]:
    """Trim unanswered calls within their assistant turn, without flattening content."""
    out = []
    index = 0
    while index < len(source):
        item = source[index]
        index += 1
        calls = item.get("tool_calls") or item.get("toolCalls")
        if item.get("role") != "assistant" or not isinstance(calls, list) or not calls:
            out.append(item)
            continue
        end = index
        while end < len(source) and source[end].get("role") != "assistant":
            end += 1
        turn = source[index:end]
        index = end
        answered = {_tool_result_id(message) for message in turn} - {""}
        surviving = [call for call in calls if isinstance(call, dict)
                     and str(call.get("id") or "") in answered]
        if len(surviving) == len(calls):
            out.extend((item, *turn))
            continue
        assistant = dict(item)
        assistant.pop("toolCalls", None)
        assistant.pop("tool_calls", None)
        if surviving:
            assistant["tool_calls"] = surviving
        out.append(assistant)
        # Keep matched results next to their repaired call, retaining all fields
        # so multimodal and structured tool output reach the normal renderer.
        ids = {str(call["id"]) for call in surviving}
        out.extend(message for message in turn if _tool_result_id(message) in ids)
        out.extend(message for message in turn if _tool_result_id(message) not in ids)
    return out


def _split_messages(payload: dict, *, supports_images: bool = False) -> tuple[str, list]:
    source = [item for item in payload.get("messages") or [] if isinstance(item, dict)]
    system_parts = []
    out = []
    for item in _repair_tool_history(source):
        role = item.get("role") or "user"
        if role == "system":
            content = _content_for_model(item.get("content"), supports_images=False, force_text=True)
            if content:
                system_parts.append(str(content))
            continue
        normalized = dict(item)
        if role == "assistant" and "toolCalls" in normalized:
            calls = normalized.pop("toolCalls")
            if not normalized.get("tool_calls") and isinstance(calls, list):
                normalized["tool_calls"] = calls
        if role == "tool" and "toolCallId" in normalized:
            call_id = normalized.pop("toolCallId")
            if not normalized.get("tool_call_id") and call_id:
                normalized["tool_call_id"] = call_id
        if role in {"user", "tool", "assistant"} or "content" in item:
            placeholder = _EMPTY_CONTENT_PLACEHOLDER if role in {"user", "tool", "assistant"} else ""
            if role == "assistant" and any(normalized.get(key) for key in (
                "tool_calls", "function_call", "reasoning_content", "reasoning", "refusal", "audio",
            )):
                # These turns already have non-text output. Use the gateway's
                # wire sentinel, not synthetic assistant prose.
                placeholder = " "
            normalized["content"] = _content_for_model(
                item.get("content"), supports_images=supports_images, empty_placeholder=placeholder,
            )
        out.append(normalized)
    return "\n\n".join(system_parts), out


def _prompt_context(messages: list) -> tuple[str, list[str] | None]:
    # Local wire contract: keep the last user prompt as text (fall back to the
    # latest mixed tool result if there is no user text). imageUrls indexes the
    # user/tool image parts in transcript order; messages keep their full parts.
    user_text = tool_text = ""
    image_urls = []
    for item in messages:
        role, content = item.get("role"), item.get("content")
        if role not in {"user", "tool"}:
            continue
        if isinstance(content, list):
            image_urls.extend(part["image_url"]["url"] for part in content if part["type"] == "image_url")
            text = "\n".join(part["text"] for part in content if part["type"] == "text").strip()
            if role == "tool" and text:
                tool_text = text
        elif isinstance(content, str):
            text = content
        else:
            continue
        if role == "user":
            user_text = text
    return user_text or tool_text, image_urls or None


def build_body(payload: dict) -> tuple[dict, str, str]:
    model = translate_model(str(payload.get("model") or "qwork-advanced"))
    request_id = str(payload.get("request_id") or uuid.uuid4())
    session_id = str(payload.get("session_id") or uuid.uuid4())
    supports_images = _model_supports_images(model)
    system, messages = _split_messages(payload, supports_images=supports_images)
    if system:
        messages = [{"role": "system", "content": system}, *messages]
    prompt_text, image_urls = _prompt_context(messages)
    reasoning_control = resolve_reasoning_control(payload)
    is_reasoning = reasoning_control.enabled is True
    parameters = {}
    for key in ("temperature", "top_p", "max_tokens", "presence_penalty", "frequency_penalty"):
        if key in payload and payload[key] is not None:
            parameters[key] = payload[key]
    if "max_tokens" not in parameters:
        parameters["max_tokens"] = 32000
    body = {
        "request_id": request_id,
        "request_set_id": str(payload.get("request_set_id") or request_id),
        "chat_record_id": str(payload.get("chat_record_id") or request_id),
        "session_id": session_id,
        "stream": True,
        "chat_task": "FREE_INPUT",
        "chat_context": {
            "text": prompt_text,
            "features": [],
            "extra": {
                "context": [],
                "modelConfig": {"key": model, "is_reasoning": is_reasoning},
                "originalContent": prompt_text,
            },
            "chatPrompt": "",
            "imageUrls": image_urls,
        },
        "is_reply": True,
        "is_retry": False,
        "source": 1,
        "version": "3",
        "agent_id": "agent_common",
        "task_id": str(payload.get("task_id") or "common"),
        "session_type": "qoder_work",
        "aliyun_user_type": "",
        "model_config": {
            "key": model,
            "display_name": model,
            "model": "",
            "format": "openai",
            "is_vl": supports_images,
            "is_reasoning": is_reasoning,
            "api_key": "",
            "url": "",
            "source": "system",
            "max_input_tokens": 1000000,
        },
        "system": system,
        "messages": messages,
        "tools": payload.get("tools") or [],
        "parameters": parameters,
        # Catalog lookup reads these fields. Cosy-Business-* headers do not replace them.
        "business": {
            "product": BUSINESS_PRODUCT,
            "type": BUSINESS_TYPE,
            "version": "1",
            "feature_switches": {},
        },
    }
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return body, raw, model


def static_headers(model: str, request_id: str, machine_id: str = "") -> dict[str, str]:
    headers = {
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
        "X-Request-Id": request_id,
        "X-QwenWork-Version": IDE_VERSION,
        "X-QwenWork-Release-Version": RELEASE_VERSION,
        "X-QwenWork-Build": BUILD,
        "X-QwenWork-Platform": "win32",
        "X-QwenWork-Arch": "x64",
        "X-QwenWork-Channel": "stable",
        "Cosy-Version": COSY_VERSION,
        "Cosy-ClientType": CLIENT_TYPE,
        "Cosy-Business-Product": BUSINESS_PRODUCT,
        "Cosy-Business-Type": BUSINESS_TYPE,
        "Cosy-Scene": SCENE,
        "Cosy-MachineOS": MACHINE_OS,
        "Cosy-MachineType": MACHINE_TYPE,
        "Cosy-Data-Policy": DATA_POLICY,
        "Login-Version": LOGIN_VERSION,
        "X-Model-Key": model,
        "X-Model-Source": "system",
        "x-model-key": model,
        "x-internal-model-key": model,
        "x-model-source": "system",
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "Accept-Encoding": "identity",
    }
    if machine_id:
        headers["Cosy-MachineId"] = machine_id
        headers["Cosy-MachineToken"] = machine_id
    return headers


def _headers_for(account: dict, url: str, body: str, model: str, request_id: str) -> dict[str, str]:
    uid, name, email, token = _ids(account)
    extra = account.get("extra") if isinstance(account.get("extra"), dict) else {}
    machine_id = str(extra.get("login_device_id") or "")
    headers = static_headers(model, request_id, machine_id)
    headers.update(
        cosy.auth_headers(
            uid=uid,
            name=name,
            email=email,
            access_token=token,
            url=url,
            body=body,
            timestamp=int(time.time()),
            request_id=uuid.uuid4().hex,
        )
    )
    return headers


_ERROR_BODY_LIMIT = 256 * 1024
_CREDENTIAL_PATTERN = re.compile(
    r"(?i)\bbearer\s+[^\s,;\"']+|"
    r"\b(?:authorization|(?:access|refresh|auth|api)[_-]?token|api[_-]?key|token)"
    r"[\"']?\s*[:=]\s*(?:\"[^\"]*\"|'[^']*'|[^\s,;]+)|"
    r"data:[^\s,]+;base64,[^\s\"']+|"
    r"https?://[^\s\"'<>]+"
)


def _error_field(value, limit: int, secrets: tuple[str, ...]) -> str:
    if type(value) not in (str, int):
        return ""
    text = str(value).strip()
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return _CREDENTIAL_PATTERN.sub("[redacted]", text)[:limit]


def _error_json(raw):
    if not isinstance(raw, (str, bytes)):
        return None
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        return None


async def _read_error_body(response: httpx.Response) -> bytes:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > _ERROR_BODY_LIMIT:
            return b""
        body.extend(chunk)
    return bytes(body)


def _error_status(value) -> int | None:
    if isinstance(value, str) and len(value) == 3 and value.isascii() and value.isdecimal():
        value = int(value)
    return value if type(value) is int and 400 <= value <= 599 else None


def _error_detail(raw, *, status: int | None = None, secrets: tuple[str, ...] = ()) -> tuple[int, dict] | None:
    """Extract only bounded, redacted error fields; HTTP status takes precedence."""
    outer = raw if isinstance(raw, dict) else _error_json(raw)
    outer = outer if isinstance(outer, dict) else {}
    inner = outer.get("body")
    body = inner if isinstance(inner, dict) else _error_json(inner)
    body = body if isinstance(body, dict) else {}
    nested = next((obj["error"] for obj in (body, outer) if isinstance(obj.get("error"), dict)), None)
    sources = (nested or {}, body, outer)

    def field(key, limit):
        return next((value for obj in sources if (value := _error_field(obj.get(key), limit, secrets))), "")

    code = field("code", 80)
    kind = field("type", 80)
    status = status or next((value for obj in (outer, body, nested or {})
                             for key in ("statusCodeValue", "status", "status_code", "statusCode", "code")
                             if (value := _error_status(obj.get(key)))), None)
    request_error = any(value in _REQUEST_ERROR_CODES or value in _GENERIC_AUTH_LABELS
                        or value.startswith("invalid_") for value in (code, kind))
    if status is None and nested is None and not request_error and "server_error" not in (code, kind):
        return None
    if status is None:
        status = 400 if request_error else 500
    message = field("message", 240)
    if not message:
        plain = next((value for value in (inner, body.get("error"), outer.get("error"), raw)
                      if isinstance(value, (str, bytes)) and 0 < len(value) <= 240), "")
        if isinstance(plain, bytes):
            plain = plain.decode("utf-8", errors="replace")
        if not plain.lstrip().startswith(("{", "[", "<", '\"')):
            message = _error_field(plain, 240, secrets)
    error = {
        "status": status,
        "type": kind or ("server_error" if status >= 500 else
                         "rate_limit_error" if status == 429 else "invalid_request_error"),
        "message": message or f"HTTP {status}",
    }
    if code:
        error["code"] = code
    return status, {"error": error}


# Keep wire status inference separate from the failover decision: these legacy
# labels can imply HTTP 400 when there is no status, but do not veto HTTP 500.
_GENERIC_AUTH_LABELS = {"authentication_error", "permission_error", "invalid_api_key", "permission_denied"}
_REQUEST_ERROR_CODES = frozenset({
    "invalid_request_error", "invalid_prompt",
    "invalid_parameter", "missing_required_parameter", "unsupported_parameter", "context_length_exceeded",
    "invalid_image", "invalid_image_format", "invalid_base64_image",
    "invalid_image_url", "image_too_large", "image_too_small", "image_parse_error",
    "image_content_policy_violation", "invalid_image_mode", "image_file_too_large",
    "unsupported_image_media_type", "empty_image_file", "failed_to_download_image",
    "image_file_not_found",
})
# Mirror the router's explicit balance/quota codes, not generic error labels or
# free-form messages. Keep the dependency out of the provider registry imports.
_BALANCE_QUOTA_CODES = frozenset({
    "insufficient_balance", "balance_insufficient", "balance_exhausted",
    "payment_required", "billing_hard_limit_reached",
    "insufficient_quota", "quota_exceeded", "quota_exhausted", "out_of_quota",
})


def is_retryable_bad_request(code: str) -> bool:
    """QwenWork 400 is account-specific only for explicit balance/quota codes."""
    return code in _BALANCE_QUOTA_CODES


def _invalid_input(detail: dict) -> bool:
    error = detail.get("error") if isinstance(detail, dict) else None
    if not isinstance(error, dict):
        return False
    status = error.get("status")
    code, kind = (str(error.get(key) or "").strip().lower() for key in ("code", "type"))
    if status == 503 and (code in _REQUEST_ERROR_CODES or code.startswith("invalid_image")):
        return True
    if status in _ACCOUNT_RETRYABLE_STATUS:
        return False
    if status == 400:
        return not is_retryable_bad_request(code)
    if status in (413, 422):
        return True
    if status != 500 and (code in _GENERIC_AUTH_LABELS or kind in _GENERIC_AUTH_LABELS):
        return True
    return any(value in _REQUEST_ERROR_CODES for value in (code, kind))


def envelope_error(raw: str) -> str | None:
    error = _error_detail(raw)
    return error[1]["error"]["message"] if error else None


def usage_from_payload(raw: str) -> tuple[dict, str]:
    try:
        item = json.loads(raw)
    except json.JSONDecodeError:
        return {}, ""
    if not isinstance(item, dict):
        return {}, ""
    usage = _clean_usage(item.get("usage"))
    choices = item.get("choices") if isinstance(item.get("choices"), list) else []
    choice = choices[0] if choices and isinstance(choices[0], dict) else {}
    finish = str(choice.get("finish_reason") or "")
    return usage, finish


_STREAM_METADATA_KEYS = frozenset({"firstTokenDuration", "serverDuration", "totalDuration"})


def _is_stream_metadata(payload) -> bool:
    """QwenWork emits a trailing ``event:finish`` metrics frame after [DONE].

    The frame has no body/choices, so it is neither an error nor a completion
    chunk; it is safe to ignore.
    """
    return (
        isinstance(payload, dict)
        and bool(payload)
        and set(payload) <= _STREAM_METADATA_KEYS
        and all(isinstance(value, (int, float)) and not isinstance(value, bool)
                for value in payload.values())
    )


_ENVELOPE_KEYS = frozenset({"body", "headers", "statusCodeValue", "statusCode"})
# QwenWork attaches provider-side accounting metadata to trailers and chunks.
_PROVIDER_METADATA_KEYS = frozenset({"raw_usage", "sub_usages", "metadata", "agent"})
_CHUNK_KEYS = frozenset({"usage", "choices", "id", "object", "created", "model", "system_fingerprint", "service_tier"}) | _PROVIDER_METADATA_KEYS
_COMPLETION_OBJECTS = ("chat.completion.chunk", "chat.completion")
_TOKEN_COUNT_KEYS = ("prompt_tokens", "completion_tokens", "total_tokens")
_CREDIT_KEYS = ("credit", "points_consumed")


def _is_empty_envelope(item: dict) -> bool:
    keys = item.keys()
    # Allow outer usage only with an envelope marker; a bare usage frame is a trailer.
    if not keys <= _ENVELOPE_KEYS | {"usage"} or ("usage" in item and not keys & _ENVELOPE_KEYS):
        return False
    body = item.get("body")
    return body is None or body == {} or body == [] or (
        isinstance(body, str) and body.strip() in {"", "{}", "null"}
    )


def _is_token_count(value) -> bool:
    return type(value) is int and value >= 0


def _has_valid_usage(usage) -> bool:
    if not isinstance(usage, dict):
        return False
    counts = [usage[key] for key in _TOKEN_COUNT_KEYS if key in usage]
    return all(_is_token_count(value) for value in counts) and (
        bool(counts) or credit_amount(usage) is not None
    )


def _clean_usage(usage) -> dict:
    if not isinstance(usage, dict):
        return {}
    return {
        key: value for key, value in usage.items()
        if (key not in _TOKEN_COUNT_KEYS or _is_token_count(value))
        and (key not in _CREDIT_KEYS or credit_amount({key: value}) is not None)
    }


def _same_json(left, right) -> bool:
    # Python equates bools with numbers, even inside nested dicts and lists.
    if isinstance(left, bool) != isinstance(right, bool):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_same_json(left[key], right[key]) for key in left)
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(_same_json(a, b) for a, b in zip(left, right))
    return left == right


def _with_usage(item: dict, text: str, usage: dict) -> tuple[dict, str]:
    original = item.get("usage")
    # Top-level token counts must retain their cleaned type even when 0.0 == 0.
    if ("usage" not in item and not usage) or (
        _same_json(original, usage) and all(
            key not in usage or type(original[key]) is type(usage[key]) for key in _TOKEN_COUNT_KEYS
        )
    ):
        return item, text
    item = dict(item)
    if usage:
        item["usage"] = usage
    else:
        item.pop("usage", None)
    return item, json.dumps(item, ensure_ascii=False, separators=(",", ":"))


def _normalize_usage_trailer(item: dict) -> dict:
    # Supplier trailers can name the counts raw_usage. Keep validating the
    # exact same fields and count types as a normal usage-only chunk.
    if "usage" in item or "raw_usage" not in item or item.get("choices", []) != []:
        return item
    raw = item["raw_usage"]
    if isinstance(raw, dict) and raw.keys() == {"data"}:
        raw = raw["data"]
    if not _has_valid_usage(raw):
        return item
    result = dict(item)
    result.pop("raw_usage")
    result["usage"] = raw
    return result


def _is_usage_only(item: dict) -> bool:
    """Accept a bare usage trailer, not an arbitrary object containing usage."""
    return (item.keys() <= _CHUNK_KEYS and item.get("choices", []) == []
            and item.get("object", "chat.completion.chunk") in _COMPLETION_OBJECTS
            and _has_valid_usage(item.get("usage")))


def _completion_choice(item: dict) -> dict | None:
    """Validate the chunk shape before either chat path trusts finish or usage."""
    if (not item.keys() <= _CHUNK_KEYS
            or item.get("object", "chat.completion.chunk") not in _COMPLETION_OBJECTS):
        return None
    choices = item.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return None
    choice = choices[0]
    # Some QwenWork models emit the terminal choice without a delta object.
    if choice.get("message") is not None:
        return None
    delta = choice.get("delta")
    finish = choice.get("finish_reason")
    if finish is not None and not isinstance(finish, str):
        return None
    if delta is None:
        index = choice.get("index")
        return choice if type(index) is int and index >= 0 and finish else None
    return choice if isinstance(delta, dict) else None


def unwrap_sse_payload(raw: str, *, check_error: bool = True) -> list[str]:
    """Peel the QwenWork outer envelope; return inner OpenAI SSE data payloads."""
    text = raw.strip()
    if not text or text == "[DONE]" or text == "{}":
        return []
    if check_error and _error_detail(text):
        return []
    try:
        outer = json.loads(text)
    except json.JSONDecodeError:
        return [text]
    if not isinstance(outer, dict):
        return [text]
    if ("choices" in outer or outer.get("object") in ("chat.completion.chunk", "chat.completion")
            or _is_usage_only(_normalize_usage_trailer(outer))):
        return [text]
    inner = outer.get("body")
    if inner is None:
        return []
    if isinstance(inner, (dict, list)):
        dumped = json.dumps(inner, ensure_ascii=False, separators=(",", ":"))
        return [] if dumped in {"{}", "[]"} else [dumped]
    inner_text = str(inner).strip()
    if not inner_text or inner_text in {"[DONE]", "{}", "null"}:
        return []
    return [inner_text]


class _SSEChunk(NamedTuple):
    item: dict
    text: str
    choice: dict | None  # None for a validated usage-only frame.
    has_output: bool = False


class _SSEFailure(Exception):
    def __init__(self, failure: tuple[int, dict]):
        super().__init__(failure[1]["error"]["message"])
        self.failure = failure


async def _read_sse(response: httpx.Response, secrets: tuple[str, ...], *,
                    streaming: bool = False) -> AsyncGenerator[_SSEChunk, None]:
    def malformed(status: int = 502) -> _SSEFailure:
        return _SSEFailure(_error_detail("Malformed upstream stream", status=status))

    if response.status_code >= 400:
        raise _SSEFailure(_error_detail(await _read_error_body(response),
                                       status=response.status_code, secrets=secrets))

    saw_done = saw_finish = saw_output = False
    async for line in response.aiter_lines():
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            saw_done = True
            continue
        # Keep explicit errors visible even in the tail after [DONE].
        failure = _error_detail(data, secrets=secrets)
        if failure is not None:
            raise _SSEFailure(failure)
        outer = _error_json(data)
        if not isinstance(outer, dict):
            raise malformed()
        if outer.keys() <= _ENVELOPE_KEYS and str(outer.get("body") or "").strip() == "[DONE]":
            saw_done = True
            continue
        inners = unwrap_sse_payload(data, check_error=False)
        if not inners:
            if _is_empty_envelope(outer) or _is_stream_metadata(outer):
                continue
            raise malformed()
        for inner in inners:
            item = _error_json(inner)
            if not isinstance(item, dict):
                raise malformed()
            normalized = _normalize_usage_trailer(item)
            if normalized is not item:
                item = normalized
                inner = json.dumps(item, ensure_ascii=False, separators=(",", ":"))
            if _is_usage_only(item):
                item, inner = _with_usage(item, inner, _clean_usage(item["usage"]))
                yield _SSEChunk(item, inner, None)
                continue
            if (item.get("choices") == [] and not item.keys() & {"usage", "raw_usage"}
                    and item.keys() <= _CHUNK_KEYS):
                continue
            choice = _completion_choice(item)
            # [DONE] closes the completion, not the transport. Trailers may
            # still arrive, but a later choice cannot use that earlier marker.
            if choice is None or saw_done:
                raise malformed()
            outer_usage = outer.get("usage") if "body" in outer else None
            outer_usage = outer_usage if isinstance(outer_usage, dict) else {}
            inner_usage = item.get("usage")
            inner_usage = inner_usage if isinstance(inner_usage, dict) else {}
            delta = choice.get("delta") if isinstance(choice.get("delta"), dict) else {}
            has_output = bool(delta.get("content") or delta.get("reasoning_content") or delta.get("tool_calls"))
            finish = choice.get("finish_reason")
            usage = {}
            # Keep the original recognition gate for suppressed choices. For
            # accepted usage, clean both sources before the inner value can win.
            forwards_choice = has_output or (finish and saw_output)
            if forwards_choice or _has_valid_usage({**outer_usage, **inner_usage}):
                usage = {**_clean_usage(outer_usage), **_clean_usage(inner_usage)}
            # A direct chunk may explicitly report null usage; that is not a count.
            if usage or not forwards_choice or item.get("usage") is not None:
                item, inner = _with_usage(item, inner, usage)
            saw_output |= has_output
            saw_finish |= bool(finish)
            yield _SSEChunk(item, inner, choice, has_output)

    if not saw_output or not (saw_done or saw_finish):
        # Unfinished buffered output can still be retried on another account.
        raise malformed(502 if streaming and saw_output else 503)


def _aggregate(chunks: list[dict], model: str) -> dict:
    content = []
    reasoning = []
    tool_calls: dict[int, dict] = {}
    finish = "stop"
    usage = {}
    response_id = "qwenwork"
    for item in chunks:
        if not isinstance(item, dict):
            continue
        response_id = item.get("id") or response_id
        usage.update(_clean_usage(item.get("usage")))
        choice = (item.get("choices") or [{}])[0]
        finish = choice.get("finish_reason") or finish
        delta = choice.get("delta") or {}
        if delta.get("content"):
            content.append(str(delta["content"]))
        if delta.get("reasoning_content"):
            reasoning.append(str(delta["reasoning_content"]))
        for call in delta.get("tool_calls") or []:
            index = int(call.get("index") or 0)
            slot = tool_calls.setdefault(index, {"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
            if call.get("id"):
                slot["id"] = call["id"]
            if call.get("type"):
                slot["type"] = call["type"]
            fn = call.get("function") or {}
            if fn.get("name"):
                slot["function"]["name"] = fn["name"]
            if fn.get("arguments"):
                slot["function"]["arguments"] += str(fn["arguments"])
    message = {"role": "assistant", "content": "".join(content)}
    if reasoning:
        message["reasoning_content"] = "".join(reasoning)
    if tool_calls:
        message["tool_calls"] = [tool_calls[i] for i in sorted(tool_calls)]
    return {
        "id": response_id,
        "object": "chat.completion",
        "model": model,
        "choices": [{"index": 0, "message": message, "finish_reason": finish or "stop"}],
        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


async def _pick(tried: set[int]) -> dict | None:
    account = auth_manager.pick_account(tried, provider=CHANNEL_ID)
    if account and is_token_expired(account):
        try:
            account = await refresh_account(account)
        except Exception:
            account = None
    if account or auth_manager.pinned_for(CHANNEL_ID) is not None:
        # A router hop must not fall through to a different expired account.
        return account
    expired = [
        row
        for row in db.list_accounts(provider=CHANNEL_ID)
        if row.get("status") == "expired" and row.get("id") not in tried
    ]
    for row in expired:
        try:
            return await refresh_account(row)
        except Exception:
            continue
    return None


def _unavailable_detail() -> dict:
    return {"error": {"message": "No available accounts", "status": 503,
                      "type": "channel_unavailable", "code": "channel_unavailable", "channel": CHANNEL_ID}}


def _account_id(account: object) -> int | None:
    if not isinstance(account, dict):
        return None
    value = account.get("id")
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


async def chat_completions(payload: dict, api_key_info: dict | None) -> tuple:
    client_wants_stream = bool(payload.get("stream"))
    log_model = None
    if isinstance(api_key_info, dict):
        log_model = api_key_info.get("_log_model")
    body, raw, upstream_model = build_body(payload)
    model_name = log_model if log_model is not None else payload.get("model", upstream_model)
    request_id = str(body.get("request_id") or uuid.uuid4())

    if client_wants_stream:
        return ("stream", _stream(raw, request_id, upstream_model, api_key_info, model_name))

    tried: set[int] = set()
    unavailable = ("error", (503, _unavailable_detail()))
    last_error = unavailable
    try:
        max_attempts = auth_manager.account_attempt_limit(CHANNEL_ID)
        attempts = range(max_attempts)
    except Exception:
        return unavailable
    for attempt in attempts:
        try:
            account = await _pick(tried)
        except Exception:
            last_error = unavailable
            continue
        if not account:
            break
        account_id = _account_id(account)
        if account_id is None:
            last_error = unavailable
            continue
        tried.add(account_id)
        t0 = time.time()
        secrets = (str(account.get("access_token") or ""), str(account.get("refresh_token") or ""))
        output_started = False
        try:
            url, headers, packed = _packed_request(account, raw, upstream_model)
            chunks: list[dict] = []
            failure = None
            try:
                async with rate_limiter.account_slot(account), http_pool.async_client(timeout=120.0, client_cls=httpx.AsyncClient) as client:
                    async with client.stream("POST", url, headers=headers, content=packed) as response:
                        async for chunk in _read_sse(response, secrets):
                            chunks.append(chunk.item)
            except _SSEFailure as exc:
                failure = exc.failure
            if failure is not None:
                status, detail = failure
                invalid_input = _invalid_input(detail)
                if not invalid_input:
                    auth_manager.mark_account_failure(account_id, status)
                retry = status in _RETRYABLE_STATUS and not invalid_input and not output_started
                retrying = retry and attempt < max_attempts - 1
                _log(api_key_info, account, model_name, False, 0, 0, 0,
                     "retry" if retrying else "error", status, detail["error"]["message"], t0,
                     increment_usage=not retrying)
                last_error = ("error", failure)
                if not retry:
                    return last_error
                continue
            aggregated = _aggregate(chunks, model_name)
            usage = aggregated.get("usage") or {}
            auth_manager.mark_account_success(account_id)
            _log(
                api_key_info, account, model_name, False,
                *token_counts(usage),
                aggregated["choices"][0].get("finish_reason") or "stop",
                200, "", t0, usage=usage,
            )
            return ("json", aggregated)
        except (httpx.HTTPError, EncodeError) as exc:
            status = 502 if output_started else 503
            auth_manager.mark_account_failure(account_id, status)
            last_error = ("error", _error_detail({"message": str(exc)}, status=status, secrets=secrets))
            if output_started or attempt >= max_attempts - 1:
                return last_error
        except rate_limiter.RateLimitError:
            raise
        except Exception:
            status = 502 if output_started else 503
            auth_manager.mark_account_failure(account_id, status)
            last_error = ("error", _error_detail("Upstream request failed", status=status, secrets=secrets))
            if output_started or attempt >= max_attempts - 1:
                return last_error
    return last_error


def _usage_anchor(usage: dict, previous: tuple[str, object] | None) -> tuple[str, object] | None:
    # Keep the first valid candidate in this frame, or the last valid source anchor.
    for key, value in usage.items():
        if key in _TOKEN_COUNT_KEYS and _is_token_count(value):
            return key, value
        if key in _CREDIT_KEYS and credit_amount({key: value}) is not None:
            return key, value
    return previous


def _usage_frame(item: dict, text: str, usage: dict, anchor: tuple[str, object] | None) -> bytes | None:
    if not usage:
        return None
    if not _has_valid_usage(usage) and anchor is not None:
        # Consumers replace values per key; reusing a source anchor is not an increment.
        key, value = anchor
        usage = {**usage, key: value}
    item, text = _with_usage(item, text, usage)
    return f"data: {text}\n\n".encode("utf-8") if _is_usage_only(item) else None


async def _stream(raw: str, request_id: str, upstream_model: str, api_key_info, model_name: str) -> AsyncGenerator[bytes, None]:
    tried: set[int] = set()
    unavailable = _unavailable_detail()
    last_detail = unavailable
    try:
        attempts = range(auth_manager.account_attempt_limit(CHANNEL_ID))
    except Exception:
        attempts = range(0)
    for _attempt in attempts:
        try:
            account = await _pick(tried)
        except Exception:
            last_detail = unavailable
            continue
        if not account:
            break
        account_id = _account_id(account)
        if account_id is None:
            last_detail = unavailable
            continue
        tried.add(account_id)
        t0 = time.time()
        output_started = False
        failure = None
        secrets = (str(account.get("access_token") or ""), str(account.get("refresh_token") or ""))
        usage: dict = {}
        usage_trailers: list[tuple[dict, str]] = []
        anchor = None
        forwarded_usage: dict = {}
        # Each key belongs to its latest source frame. A pending key names a
        # trailer index, or None for usage from a suppressed choice chunk.
        pending_usage: dict[str, int | None] = {}
        finish = "stop"
        try:
            url, headers, packed = _packed_request(account, raw, upstream_model)
            try:
                async with rate_limiter.account_slot(account), http_pool.async_client(timeout=None, client_cls=httpx.AsyncClient) as client:
                    async with client.stream("POST", url, headers=headers, content=packed) as response:
                        async for item, inner, choice, has_output in _read_sse(response, secrets, streaming=True):
                            frame_usage = item.get("usage")
                            frame_usage = frame_usage if isinstance(frame_usage, dict) else {}
                            usage.update(frame_usage)
                            anchor = _usage_anchor(frame_usage, anchor)
                            if choice is None:
                                # Do not expose trailers from an attempt that may still fail.
                                pending_usage.update(dict.fromkeys(frame_usage, len(usage_trailers)))
                                usage_trailers.append((item, inner))
                                continue
                            inner_finish = choice.get("finish_reason")
                            finish = inner_finish or finish
                            if has_output or (inner_finish and output_started):
                                output_started = True
                                forwarded_usage.update(frame_usage)
                                for key in frame_usage:
                                    pending_usage.pop(key, None)
                                yield f"data: {inner}\n\n".encode("utf-8")
                            else:
                                pending_usage.update(dict.fromkeys(frame_usage))
            except _SSEFailure as exc:
                failure = exc.failure
            if failure is not None:
                status, last_detail = failure
                invalid_input = _invalid_input(last_detail)
                if not invalid_input:
                    auth_manager.mark_account_failure(account["id"], status)
                retry = status in _RETRYABLE_STATUS and not invalid_input and not output_started
                if not retry:
                    _log(api_key_info, account, model_name, True, *token_counts(usage), "error",
                         status, last_detail["error"]["message"], t0, usage=usage)
                    break
                continue
            auth_manager.mark_account_success(account["id"])
            _log(api_key_info, account, model_name, True, *token_counts(usage), finish, 200, "", t0, usage=usage)
            # Replay only the keys still owned by each trailer. A later source
            # frame supersedes an earlier value even if it was sent immediately.
            for index, (trailer, inner) in enumerate(usage_trailers):
                frame_usage = trailer["usage"]
                remaining = {key: value for key, value in frame_usage.items()
                             if pending_usage.get(key) == index}
                frame = _usage_frame(trailer, inner, remaining, anchor)
                if frame is not None:
                    yield frame
            # Suppressed choices contribute only the difference from what was
            # sent directly, plus an anchor if the subset cannot stand alone.
            missing = {key: value for key, value in usage.items()
                       if key in pending_usage and pending_usage[key] is None
                       and (key not in forwarded_usage or not _same_json(forwarded_usage[key], value))}
            frame = _usage_frame({"choices": []}, '{"choices":[]}', missing, anchor)
            if frame is not None:
                yield frame
            if output_started:
                yield b"data: [DONE]\n\n"
            return
        except (httpx.HTTPError, EncodeError) as exc:
            status = 502 if output_started else 503
            _, last_detail = _error_detail({"message": str(exc)}, status=status, secrets=secrets)
            if output_started:
                _log(api_key_info, account, model_name, True, *token_counts(usage),
                     "error", status, last_detail["error"]["message"], t0, usage=usage)
                break
            auth_manager.mark_account_failure(account["id"], status)
        except rate_limiter.RateLimitError:
            raise
        except Exception:
            status = 502 if output_started else 503
            _, last_detail = _error_detail("Upstream request failed", status=status, secrets=secrets)
            if output_started:
                _log(api_key_info, account, model_name, True, *token_counts(usage),
                     "error", status, last_detail["error"]["message"], t0, usage=usage)
                break
            auth_manager.mark_account_failure(account["id"], status)
    else:
        _log(api_key_info, None, model_name, True, 0, 0, 0, "error",
             last_detail["error"]["status"], "stream failed", time.time())
    yield f"data: {json.dumps(last_detail)}\n\n".encode("utf-8")


async def test_chat(account: dict, model: str = "qwork-advanced", prompt: str = "ping") -> dict:
    payload = {
        "model": model or "qwork-advanced",
        "messages": [{"role": "user", "content": prompt or "ping"}],
        "stream": False,
        "max_tokens": 64,
    }
    t0 = time.time()
    _body, raw, upstream_model = build_body(payload)
    secrets = (str(account.get("access_token") or ""), str(account.get("refresh_token") or ""))
    try:
        url, headers, packed = _packed_request(account, raw, upstream_model)
        chunks: list[dict] = []
        async with rate_limiter.account_slot(account), http_pool.async_client(timeout=45.0, client_cls=httpx.AsyncClient) as client:
            async with client.stream("POST", url, headers=headers, content=packed) as response:
                failure = None
                if response.status_code >= 400:
                    failure = _error_detail(await _read_error_body(response), status=response.status_code, secrets=secrets)
                else:
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        data = line[5:].strip()
                        failure = _error_detail(data, secrets=secrets)
                        if failure is not None:
                            break
                        for inner in unwrap_sse_payload(data, check_error=False):
                            try:
                                chunks.append(json.loads(inner))
                            except json.JSONDecodeError:
                                continue
        if failure is not None:
            status, detail = failure
            return {"ok": False, "status_code": status, "duration_ms": int((time.time() - t0) * 1000),
                    "message": detail["error"]["message"]}
    except httpx.HTTPError as exc:
        return {"ok": False, "status_code": 0, "duration_ms": int((time.time() - t0) * 1000),
                "message": _error_field(str(exc), 240, secrets)}
    aggregated = _aggregate(chunks, upstream_model)
    message_obj = ((aggregated.get("choices") or [{}])[0].get("message") or {})
    message = message_obj.get("content") or message_obj.get("reasoning_content") or ""
    return {
        "ok": True,
        "status_code": 200,
        "duration_ms": int((time.time() - t0) * 1000),
        "model": aggregated.get("model"),
        "message": str(message)[:240],
        "usage": aggregated.get("usage") or {},
    }
