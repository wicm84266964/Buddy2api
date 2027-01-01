"""Admit a model id, filter the account pool by it, walk the queue. No channel binding step."""

from __future__ import annotations

import copy
from contextlib import nullcontext
import json
import os
import re
from typing import Optional

import httpx
from fastapi import HTTPException

import auth_manager
import catalog
import database as db
import providers
import responses
import routing
import rate_limiter
from provider_capabilities import supports_images
from streaming import ClosingStream, close_stream
from reasoning_controls import normalize_chat_reasoning
from model_capacity import clamp_output_tokens
from providers.protocol import (
    BindResult,
    KNOWN_CHANNEL_SET,
    UnknownChannel,
)

ANY_CHANNEL = "*"


def _key_channel(api_key_info: dict | None) -> str:
    if not api_key_info:
        return "workbuddy"
    value = str(api_key_info.get("default_channel") or "workbuddy").strip()
    return value or "workbuddy"


def _key_allows_any(key_channel: str) -> bool:
    return key_channel == ANY_CHANNEL


def _normalize_channel_order(raw) -> list[str]:
    """Configured channel order, with any unlisted enabled channel appended."""
    known = providers.enabled_provider_ids()
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = []
    if not isinstance(raw, (list, tuple)):
        raw = []
    seen: set[str] = set()
    ordered: list[str] = []
    for item in raw:
        channel = str(item or "").strip()
        if channel in known and channel not in seen:
            seen.add(channel)
            ordered.append(channel)
    for channel in known:
        if channel not in seen:
            ordered.append(channel)
    return ordered


def _channel_order() -> list[str]:
    """Channel precedence used for every tie-break in routing."""
    try:
        raw = db.get_setting("channel_order", [])
    except Exception:
        raw = []
    return _normalize_channel_order(raw)


def routable_channel_ids() -> list[str]:
    """Enabled channels that can serve a request right now.

    The client model catalog and the router share this single judgment: a
    channel is advertised and tried exactly when ``routing.channel_pool`` has
    something for it. That gate covers the active account *and* a quota that is
    not provably used up, and it is deliberately fail-open — a channel whose
    quota cannot be read stays routable, because a failed billing call must not
    empty the pool.

    A channel whose accounts are all out of quota is still routable when it has
    at least one model marked 放行: that model skips the zero reading, so
    calling the channel "未参与路由" would be wrong.
    """
    found: list[str] = []
    for channel in _channel_order():
        try:
            pool = routing.channel_pool(channel)
            if not pool and catalog.exempt_models(channel):
                with routing.quota_exempt_scope({channel}):
                    pool = routing.channel_pool(channel)
            if pool:
                found.append(channel)
        except Exception:
            continue
    return found


def _quota_exempt_channels(base: str) -> set[str]:
    """Channels that serve `base` through a model marked 放行 in their catalog.

    The mark lives on the channel's own catalog id, so the request id has to be
    translated per channel first: "deepseek-v4.1-flash-1017" is
    "DeepSeek-Flash" on qoder and "deepseek-v4.1-flash" on workbuddy.
    """
    if not base:
        return set()
    found: set[str] = set()
    for channel in _channel_order():
        provider = providers.get_provider(channel)
        if provider is None or not _channel_accepts(channel, base):
            continue
        try:
            marks = set(catalog.exempt_models(channel))
        except Exception:
            marks = set()
        if not marks:
            continue
        names = {base}
        try:
            names.add(provider.translate_model(base))
        except Exception:
            pass
        if names & marks:
            found.add(channel)
    return found


def _channels_for_name(name: str) -> list[str]:
    """Every enabled channel whose catalog serves `name` exactly as written.

    The client model id is the whole filter. A namespaced id ("qoder/auto")
    belongs to that channel alone; a bare id stays in every channel that
    recognizes it. The old binder is gone because the prefix never had to be
    parsed into a routing decision — it *is* a catalog lookup the provider
    already performs.
    """
    matched: list[str] = []
    for channel in _channel_order():
        provider = providers.get_provider(channel)
        if provider is None:
            continue
        try:
            if provider.accepts_model(name):
                matched.append(channel)
        except Exception:
            continue
    return matched


def _namespaced(name: str) -> tuple[str | None, str]:
    """Split "channel/id" only when the leading part is a known channel id.

    Returns (channel | None, base). A name with no known prefix comes back as
    (None, name) and is then treated as a bare id.
    """
    first, sep, rest = (name or "").partition("/")
    if sep and first in KNOWN_CHANNEL_SET:
        return first, rest
    return None, name


def _channel_accepts(channel: str, name: str) -> bool:
    provider = providers.get_provider(channel)
    if provider is None:
        return False
    try:
        return bool(provider.accepts_model(name))
    except Exception:
        return False


def _pinned_channel(api_key_info: dict | None) -> str | None:
    """The one channel this key is pinned to, or None when it may use any.

    ``_visible_channels`` returns the same thing as a list; this form is for
    callers that need to report the channel's own state.
    """
    if not api_key_info:
        return None
    key_channel = _key_channel(api_key_info)
    return None if _key_allows_any(key_channel) else key_channel


def _visible_channels(api_key_info: dict | None) -> list[str]:
    """Channels whose models this key may see; no binding means all of them.

    A key bound to one channel only ever sees that channel's catalog. This is
    the whole of the old per-channel binding, reduced to one filter. A falsy
    ``api_key_info`` (unauthenticated deployments) carries no binding.
    """
    if not api_key_info:
        return _channel_order()
    key_channel = _key_channel(api_key_info)
    if _key_allows_any(key_channel):
        return _channel_order()
    return [key_channel]


def _bad_model(message: str, kind: str) -> HTTPException:
    return HTTPException(
        status_code=400,
        detail={"error": {"message": message, "type": "invalid_request_error", "code": kind}},
    )


def _model_allowed(api_key_info: dict | None, channel: str, base: str) -> bool:
    """Evaluate permissions for this hop, not the union of all translations."""
    allowed = (api_key_info or {}).get("allowed_models")
    if not allowed:
        return True
    provider = providers.get_provider(channel)
    if provider is None:
        return False
    translated = provider.translate_model(base)
    variants = {base, translated, f"{channel}/{base}", f"{channel}/{translated}"}
    return not set(allowed).isdisjoint(variants)


def admit_model(api_key_info: dict | None, name) -> str:
    """One admission check, run before any account is touched.

    The request either names a model this key can use — and we hand back the
    bare id to filter the pool with — or it is rejected here with a 400.
    Nothing downstream ever asks again: passing this gate is the proof that
    some catalog owns the name and the key is allowed it.

    Deliberately name-only. It does not care whether an account is alive,
    cooling down, or out of quota; that is the queue's business, and a model
    stays admitted even at 3 a.m. when every pool is empty.

    Rejects with 400 when:
      * the name is not a string, or a namespaced id with nothing after it;
      * a namespaced id names a retired or disabled channel;
      * no channel this key can see has the name in its catalog;
      * the key carries an allowed_models whitelist and none of the name's
        legal spellings is in it.
    """
    if name is None or name == "":
        name = "auto"
    if not isinstance(name, str):
        raise _bad_model("model must be a string", "invalid_model")
    name = name.strip() or "auto"

    prefix, base = _namespaced(name)
    visible = _visible_channels(api_key_info)

    if prefix is not None:
        # A retired or disabled channel is a name the operator deleted, not a
        # name this key happens to lack: say which, even for a key bound
        # elsewhere. The old binder checked the channel's own state first and
        # that ordering is part of the error contract.
        if providers.is_retired_channel(prefix):
            raise _bad_model(providers.retired_message(prefix), "channel_retired")
        if not providers.is_channel_enabled(prefix) or providers.get_provider(prefix) is None:
            raise _bad_model(f"Unknown or disabled channel '{prefix}'", "unknown_channel")
        if prefix not in visible:
            raise _bad_model(
                f"Model '{name}' is not available for this API key",
                "model_not_allowed",
            )
        if not base:
            raise _bad_model(f"model '{name}' is missing the inner id", "invalid_model")
        if not _channel_accepts(prefix, base):
            raise _bad_model(f"Unknown model '{name}'", "unknown_model")
        candidates = [prefix]
    else:
        # A key pinned to a channel that has since retired (or been switched
        # off) is a state the operator can act on, so name it instead of
        # pretending the model does not exist. Keys are created against an
        # enabled channel, so this is a legacy row — the old binder checked it
        # here too.
        pinned = _pinned_channel(api_key_info)
        if pinned is not None:
            if providers.is_retired_channel(pinned):
                raise _bad_model(providers.retired_message(pinned), "channel_retired")
            if not providers.is_channel_enabled(pinned) or providers.get_provider(pinned) is None:
                raise _bad_model(f"Unknown or disabled channel '{pinned}'", "unknown_channel")
        candidates = [c for c in _channels_for_name(name) if c in visible]

    if not candidates:
        raise _bad_model(f"Unknown model '{name}'", "unknown_model")

    allowed = (api_key_info or {}).get("allowed_models")
    if allowed:
        if not any(_model_allowed(api_key_info, channel, base) for channel in candidates):
            raise _bad_model(
                f"Model '{name}' not allowed for this API key",
                "model_not_allowed",
            )
    return base


_CJK_RUN_RE = re.compile(r"[\u3400-\u9FFF\uF900-\uFAFF\u3000-\u303F\uFF00-\uFFEF]+")


def _estimate_text_tokens(text: str) -> int:
    """Count CJK and fullwidth characters as one token; other text as about four chars."""
    if not text:
        return 0
    if text.isascii():
        return (len(text) + 3) // 4
    cjk = sum(map(len, _CJK_RUN_RE.findall(text)))
    other = len(text) - cjk
    return cjk + (other + 3) // 4


def _estimate_value(value) -> int:
    if value is None:
        return 0
    if isinstance(value, str):
        return _estimate_text_tokens(value)
    if isinstance(value, list):
        return sum(_estimate_value(item) for item in value)
    if isinstance(value, dict):
        return sum(_estimate_value(key) + _estimate_value(item) for key, item in value.items())
    return _estimate_text_tokens(str(value))


def estimate_prompt_tokens(payload: dict) -> int:
    """Rough prompt size used only for the Codex pre-flight gate."""
    return max(1, _estimate_value(payload))


_DEFAULT_ESTIMATE_PROMPT_TOKENS = estimate_prompt_tokens


CODEX_PROMPT_TOKEN_CAP = 500000


def codex_prompt_limit(channel: str, model: str) -> tuple[int, int]:
    """Return the Codex-only input budget and the window used to derive it."""
    from model_capacity import capacity_fields
    import catalog

    row = next(
        (item for item in catalog.current_models(channel) if item.get("id") == model),
        {},
    )
    confirmed = capacity_fields(row).get("context_window")
    window = min(confirmed, CODEX_PROMPT_TOKEN_CAP) if confirmed else CODEX_PROMPT_TOKEN_CAP
    return max(1, window - 32768), window


def _is_system_item(item) -> bool:
    return isinstance(item, dict) and item.get("role") in ("system", "developer")


def _tool_ids(item):
    if not isinstance(item, dict):
        return set()
    ids = {item.get("call_id"), item.get("tool_call_id")}
    ids.update(call.get("id") for call in item.get("tool_calls") or [] if isinstance(call, dict))
    return ids - {None, ""}


def _trim_history(payload: dict, key: str, limit: int, *, estimate=estimate_prompt_tokens) -> list:
    """Only cut at user boundaries; never split a call from its results."""
    items = payload[key]
    if not items:
        return items

    item_tool_ids = [_tool_ids(item) for item in items]
    last_occurrence: dict = {}
    for index, tids in enumerate(item_tool_ids):
        for tid in tids:
            last_occurrence[tid] = index

    # Fast O(N) path for additive built-in estimators: precompute base payload
    # overhead and per-item token counts once instead of rescanning O(N^2).
    item_estimator = None
    if estimate is _DEFAULT_ESTIMATE_PROMPT_TOKENS:
        item_estimator = _estimate_value
    elif estimate is _DEFAULT_ESTIMATE_RESPONSES_CHAT and key == "messages":
        item_estimator = _estimate_responses_chat_message

    if item_estimator is not None:
        base_tokens = (
            sum(
                _estimate_value(k) + _estimate_value(v)
                for k, v in payload.items()
                if k != key
            )
            + _estimate_value(key)
        )
        item_tokens = [item_estimator(item) for item in items]
        tail_tokens = sum(item_tokens)
        instructions_tokens = 0
        instructions = []
        blocked_until = -1
        last_valid: tuple[int, int] | None = None
        for index, item in enumerate(items):
            if (
                isinstance(item, dict)
                and item.get("role") == "user"
                and index > len(instructions)
                and blocked_until < index
            ):
                last_valid = (index, len(instructions))
                if max(1, base_tokens + instructions_tokens + tail_tokens) <= limit:
                    break
            tok = item_tokens[index]
            tail_tokens -= tok
            if _is_system_item(item):
                instructions.append(item)
                instructions_tokens += tok
            else:
                for tid in item_tool_ids[index]:
                    pos = last_occurrence[tid]
                    if pos > blocked_until:
                        blocked_until = pos
        if last_valid is not None:
            cut_index, inst_len = last_valid
            payload[key] = instructions[:inst_len] + items[cut_index:]
        return payload[key]

    instructions = []
    blocked_until = -1
    for index, item in enumerate(items):
        if (
            isinstance(item, dict)
            and item.get("role") == "user"
            and index > len(instructions)
            and blocked_until < index
        ):
            payload[key] = instructions + items[index:]
            if estimate(payload) <= limit:
                break
        if _is_system_item(item):
            instructions.append(item)
        else:
            for tid in item_tool_ids[index]:
                pos = last_occurrence[tid]
                if pos > blocked_until:
                    blocked_until = pos
    return payload[key]


class _CodexPromptTooLong(HTTPException):
    """Local preflight failure; another Responses hop may have a different budget."""


def trim_codex_prompt(payload: dict, channel: str, model: str, *, estimate=estimate_prompt_tokens) -> dict:
    """Trim old Codex history so the current turn can continue."""
    limit, window = codex_prompt_limit(channel, model)
    if estimate(payload) <= limit:
        return payload
    trimmed = copy.deepcopy(payload)
    if isinstance(trimmed.get("input"), list):
        _trim_history(trimmed, "input", limit, estimate=estimate)
    elif isinstance(trimmed.get("messages"), list):
        _trim_history(trimmed, "messages", limit, estimate=estimate)
    if estimate(trimmed) <= limit:
        return trimmed
    raise _CodexPromptTooLong(
        status_code=400,
        detail={
            "error": {
                "message": (
                    f"Codex prompt is too long for {model}: the newest request still exceeds "
                    f"the {limit}-token Codex budget ({window}-token window) after trimming old history."
                ),
                "type": "invalid_request_error",
                "code": "prompt_too_long",
                "param": "input",
            }
        },
    )


def _estimate_responses_chat_message(msg: dict) -> int:
    content = msg.get("content")
    if not isinstance(content, list):
        return _estimate_value(msg)
    tokens = _estimate_value({**msg, "content": None})
    for part in content:
        if part.get("type") == "image_url":
            # Dimensions and provider-specific tokenization are unknown here.
            # Reserve per image, including remote images, rather than charging its encoding.
            tokens += 256 if part["image_url"].get("detail") == "low" else 1024
        else:
            tokens += _estimate_value(part)
    return tokens


def _estimate_responses_chat_prompt(payload: dict) -> int:
    """Budget rendered image parts as vision inputs, not as URL/Base64 text."""
    tokens = _estimate_value({key: value for key, value in payload.items() if key != "messages"})
    tokens += _estimate_text_tokens("messages")
    for msg in payload["messages"]:
        tokens += _estimate_responses_chat_message(msg)
    return max(1, tokens)


_DEFAULT_ESTIMATE_RESPONSES_CHAT = _estimate_responses_chat_prompt


def dispatch_payload(payload: dict, inner: str) -> dict:
    body = copy.copy(payload)
    body["model"] = inner
    return body


def _rewrite_json_model(obj, original: str):
    if isinstance(obj, dict):
        rewritten = None
        if "model" in obj and isinstance(obj["model"], str):
            rewritten = dict(obj)
            rewritten["model"] = original
        if isinstance(obj.get("response"), dict):
            if rewritten is None:
                rewritten = dict(obj)
            rewritten["response"] = _rewrite_json_model(obj["response"], original)
        if rewritten is not None:
            obj = rewritten
        return obj
    return obj


def _rewrite_stream_model(stream, original: str):
    return ClosingStream(_rewrite_stream_model_chunks(stream, original), upstream=stream)


async def _rewrite_stream_model_chunks(stream, original: str):
    original_json = json.dumps(original, ensure_ascii=False)
    exact_compact = f'"model":{original_json}'
    exact_spaced = f'"model": {original_json}'
    exact_compact_b = exact_compact.encode("utf-8")
    exact_spaced_b = exact_spaced.encode("utf-8")
    async for chunk in stream:
        if not isinstance(chunk, (bytes, bytearray, str)):
            yield chunk
            continue
        if isinstance(chunk, (bytes, bytearray)):
            if b'"response"' not in chunk:
                model_count = chunk.count(b'"model"')
                if model_count == 0 or model_count == (
                    chunk.count(exact_compact_b) + chunk.count(exact_spaced_b)
                ):
                    yield bytes(chunk) if isinstance(chunk, bytearray) else chunk
                    continue
            try:
                text = chunk.decode("utf-8")
            except UnicodeDecodeError:
                # A transport chunk can split a UTF-8 character. Forward it as-is
                # rather than corrupting the bytes or aborting the committed stream.
                yield chunk
                continue
        else:
            if '"response"' not in chunk:
                model_count = chunk.count('"model"')
                if model_count == 0 or model_count == (
                    chunk.count(exact_compact) + chunk.count(exact_spaced)
                ):
                    yield chunk
                    continue
            text = chunk
        rewritten = []
        changed = False
        for line in text.splitlines(keepends=True):
            raw = line[:-1] if line.endswith("\n") else line
            ended = line.endswith("\n")
            if raw.startswith("data:") and raw[5:].strip() not in {"", "[DONE]"}:
                data = raw[5:]
                if data.startswith(" "):
                    data = data[1:]
                if '"response"' not in data:
                    mc = data.count('"model"')
                    if mc == 0 or mc == data.count(exact_compact) + data.count(exact_spaced):
                        rewritten.append(line)
                        continue
                try:
                    parsed = json.loads(data)
                except json.JSONDecodeError:
                    rewritten.append(line)
                    continue
                parsed = _rewrite_json_model(parsed, original)
                changed = True
                new_line = "data: " + json.dumps(parsed, ensure_ascii=False, separators=(",", ":"))
                rewritten.append(new_line + ("\n" if ended else ""))
            else:
                rewritten.append(line)
        if not changed:
            yield bytes(chunk) if isinstance(chunk, bytearray) else chunk
            continue
        out = "".join(rewritten)
        yield out.encode("utf-8") if isinstance(chunk, (bytes, bytearray)) else out


async def echo_original(result: tuple, original: str) -> tuple:
    kind = result[0]
    if kind == "json" and isinstance(result[1], dict):
        body = dict(result[1])
        if "model" in body:
            body["model"] = original
        return ("json", body)
    if kind == "stream":
        return ("stream", _rewrite_stream_model(result[1], original))
    return result


# When enabled, a request that fails on its bound channel (or on every account
# inside it) keeps trying the other channels that can serve the same model,
# ordered by that channel's best available account priority. This makes the
# whole account pool — not just the accounts inside one channel — participate
# in failover, which is what the priority/weight fields are for.


def _cross_channel_failover_enabled() -> bool:
    return os.environ.get(
        "BUDDY_CROSS_CHANNEL_FAILOVER", "1"
    ).strip().lower() not in ("0", "false", "no", "off")


_RETRYABLE_STATUSES = (401, 403, 408, 429, 500, 502, 503, 504)
_RETRYABLE_ERRORS = {
    **dict.fromkeys(("auth_error", "authentication_error", "unauthorized", "invalid_api_key",
                     "invalid_token", "token_expired", "account_expired", "account_error"), 401),
    **dict.fromkeys(("forbidden", "permission_error", "permission_denied", "account_disabled",
                     "account_suspended", "account_deactivated"), 403),
    **dict.fromkeys(("insufficient_balance", "balance_insufficient", "balance_exhausted",
                     "payment_required", "billing_hard_limit_reached"), 402),
    **dict.fromkeys(("insufficient_quota", "quota_exceeded", "quota_exhausted", "out_of_quota",
                     "rate_limit_error", "rate_limit_exceeded", "too_many_requests"), 429),
    **dict.fromkeys(("channel_unavailable", "account_unavailable"), 503),
    **dict.fromkeys(("timeout", "upstream_timeout"), 504),
    "upstream_error": 502,
}
_GENERIC_ERROR_LABELS = {
    "invalid_api_key", "authentication_error", "permission_error", "permission_denied", "upstream_error",
}
_REQUEST_ERRORS = (
    "invalid_request_error", "invalid_prompt", "context_length_exceeded",
    "invalid_parameter", "missing_required_parameter", "unsupported_parameter",
    "invalid_base64_image", "image_too_large", "image_too_small", "image_parse_error",
    "image_content_policy_violation", "image_file_too_large", "unsupported_image_media_type",
    "empty_image_file", "failed_to_download_image", "image_file_not_found",
)


def _error_fields(detail) -> dict:
    if not isinstance(detail, dict):
        return {}
    error = detail.get("error")
    return error if isinstance(error, dict) else detail


def _http_error_status(value) -> int | None:
    if isinstance(value, str) and len(value) == 3 and value.isascii() and value.isdigit():
        value = int(value)
    return value if isinstance(value, int) and 400 <= value <= 599 else None


def _is_request_error(value: str) -> bool:
    return value in _REQUEST_ERRORS or value.startswith("invalid_image")


def _classify_error(status, detail, *, channel=None) -> tuple[int, bool]:
    """Return the reported (or inferred) HTTP status and whether to try another hop."""
    outer = detail if isinstance(detail, dict) else {}
    error = _error_fields(detail)
    code = str(error.get("code") or "").strip().lower()
    kind = str(error.get("type") or "").strip().lower()
    code_status = _http_error_status(code)
    status = (_http_error_status(status) or _http_error_status(error.get("status"))
              or _http_error_status(error.get("status_code"))
              or _http_error_status(outer.get("status")) or _http_error_status(outer.get("status_code"))
              or code_status)
    if status == 400 and channel == "qwenwork":
        from providers.qwenwork.chat import is_retryable_bad_request

        return status, is_retryable_bad_request(code)
    if "local_rate_limit" in (code, kind):
        return 429, True
    # A provider can wrap a deterministic request rejection in a 503. Only
    # an explicit request code, not a generic error type, vetoes this retry.
    if status == 503 and _is_request_error(code):
        return status, False
    # Provider HTTP throttling/unavailability is otherwise authoritative even when its
    # body uses a generic request-error label. Gateway key checks are pre-dispatch.
    if status == 400 and code == "112" and channel in {"qoder", "qoder-i"}:
        return status, True
    if status in (401, 402, 403, 429, 503):
        return status, True
    if _is_request_error(code) and code != "invalid_request_error":
        return status or 400, False
    if code in _RETRYABLE_ERRORS and code not in _GENERIC_ERROR_LABELS:
        return status or _RETRYABLE_ERRORS[code], True
    if _is_request_error(code) or _is_request_error(kind):
        return status or 400, False
    # WorkBuddy treats an otherwise ordinary 409/425 response as a transient
    # account hop failure. Keep this channel-specific so the shared Responses
    # classifier does not make the same statuses retryable for other providers.
    if channel in {"workbuddy", "workbuddy-i"} and status in (409, 425):
        return status, True
    if status is not None:
        return status, status in _RETRYABLE_STATUSES
    for value in (code, kind):
        if value in _RETRYABLE_ERRORS:
            return _RETRYABLE_ERRORS[value], True
    return 502, True


def _responses_error_is_retryable(status, detail, *, channel=None) -> bool:
    return _classify_error(status, detail, channel=channel)[1]


_STREAM_PEEK_CHUNKS = 8
_STREAM_PEEK_BYTES = 1024 * 1024
_SSE_LINE_END = re.compile(rb"\r\n|[\r\n]")


def _has_function_output(function) -> bool:
    return isinstance(function, dict) and bool(function.get("name") or function.get("arguments"))


def _has_tool_output(calls) -> bool:
    return isinstance(calls, list) and any(
        isinstance(call, dict) and (call.get("id") or _has_function_output(call.get("function")))
        for call in calls
    )


def _has_stream_output(frame: dict) -> bool:
    fields = ("content", "reasoning_content", "reasoning", "refusal", "audio")
    choices = frame.get("choices")
    if not isinstance(choices, list):
        return False
    for choice in choices:
        if not isinstance(choice, dict):
            continue
        # A content filter or length limit is a legitimate protocol outcome,
        # even if it prevented all tokens from being emitted.
        if choice.get("finish_reason") in ("content_filter", "length") or choice.get("text"):
            return True
        for message in (choice.get("delta"), choice.get("message")):
            if isinstance(message, dict) and (
                any(message.get(field) for field in fields)
                or _has_tool_output(message.get("tool_calls"))
                or _has_function_output(message.get("function_call"))
            ):
                return True
    return False


async def _peek_stream(stream, *, channel=None) -> tuple[bool, dict | None, list, object]:
    """Look through a bounded prelude, committing to this hop at the first output."""
    ait = stream.__aiter__()
    buffered = []
    pending = b""
    size = 0
    event = b""
    data_lines = []
    trailing_cr = False
    for _ in range(_STREAM_PEEK_CHUNKS):
        try:
            chunk = await ait.__anext__()
        except StopAsyncIteration:
            break
        if not isinstance(chunk, (bytes, bytearray, str)):
            continue
        data = chunk.encode("utf-8") if isinstance(chunk, str) else bytes(chunk)
        if pending and data:
            # Keep a split data line intact when the buffered prefix is replayed.
            previous = buffered.pop()
            if isinstance(previous, str) and isinstance(chunk, str):
                chunk = previous + chunk
            else:
                chunk = (previous.encode("utf-8") if isinstance(previous, str) else bytes(previous)) + data
        if data:
            buffered.append(chunk)
        if not data:
            continue
        size += len(data)
        # A CR is a complete line ending; swallow only the LF of a split CRLF.
        incoming = data[1:] if trailing_cr and data.startswith(b"\n") else data
        trailing_cr = data.endswith(b"\r")
        lines = _SSE_LINE_END.split(pending + incoming)
        pending = lines.pop()
        for line in lines:
            if line:
                field, _, value = line.partition(b":")
                if value.startswith(b" "):
                    value = value[1:]
                if field == b"event":
                    event = value
                elif field == b"data":
                    data_lines.append(value)
                continue
            event_name, event = event, b""
            if not data_lines:
                continue
            value = b"\n".join(data_lines)
            multiline = len(data_lines) > 1
            data_lines.clear()
            if value.strip() == b"[DONE]":
                return True, None, [], ait
            try:
                frame = json.loads(value)
            except ValueError:
                continue
            if not isinstance(frame, dict):
                continue
            # An error following business output, even in this same chunk,
            # stays on the committed hop and cannot trigger failover.
            if _has_stream_output(frame):
                return False, None, buffered, ait
            error = frame.get("error")
            if isinstance(error, dict) or (isinstance(error, str) and error):
                detail = frame
            elif frame.get("type") == "error" or event_name == b"error":
                # Normalize explicitly named error events for the Responses bridge.
                detail = {"error": frame}
            elif channel in {"workbuddy", "workbuddy-i"}:
                from proxy import _wire_error

                # Tencent can send an error envelope without an error field.
                if not _wire_error(frame):
                    continue
                detail = frame
            else:
                continue
            # Replay a self-contained terminal stream after closing the old hop.
            error_data = value if detail is frame and not multiline else json.dumps(detail).encode()
            error_chunk = b"data: " + error_data + b"\n\n"
            first = [error_chunk, b"data: [DONE]\n\n"]
            if isinstance(chunk, str):
                first = [item.decode("utf-8") for item in first]
            return True, detail, first, ait
        if size >= _STREAM_PEEK_BYTES:
            break
    return True, None, [], ait


def _replay(first: list, rest, account: dict | None = None):
    """Replay buffered chunks, optionally resuming the pinned upstream iterator."""
    return ClosingStream(
        _replay_chunks(first, rest, account),
        on_close=(lambda: _close_stream(rest, account)) if rest is not None else None,
    )


async def _replay_chunks(first, rest, account):
    for chunk in first:
        yield chunk
    if rest is None:
        return
    iterator = rest.__aiter__()
    while True:
        with auth_manager.pinned_account(account) if account is not None else nullcontext():
            try:
                chunk = await iterator.__anext__()
            except StopAsyncIteration:
                return
        yield chunk


def account_queue(
    name: str | None = None,
    api_key_info: dict | None = None,
    *,
    exempt: set[str] | None = None,
) -> list[tuple[str, dict]]:
    """The routing queue: every account this request may spend, in order.

    Exactly the operator's four steps, and nowhere else:

      1. drop the accounts that cannot serve at all — disabled channel, account
         that is not ``active``, account cooling down after a failure, quota
         provably used up (``routing.channel_pool`` applies that gate; a model
         marked 放行 on that channel is exempt from the quota half of it);
      2. drop the accounts whose catalog does not serve this model id: a
         namespaced id matches its own channel only, a bare id every channel
         that recognizes it, and a key bound to one channel never leaves it;
      3. order what is left: priority DESC -> channel order -> weight DESC,
         sticky account, historical request count, then id (expiry
         no longer orders anything — it is display-only, see
         ``routing.urgency_days``);
      4. hand the list to the dispatcher, which walks it one account at a time.

    ``name=None`` keeps the whole pool (no model filter); the admin page ranks
    exactly that list, so what it shows is literally the order a request would
    walk. ``api_key_info`` narrows it to the channels the key may see.

    The namespaced/bare split is re-derived here from the same one rule
    ``admit_model`` used; the queue never asks the caller to pre-slice the name.
    """
    order = _channel_order()
    rank = {channel: index for index, channel in enumerate(order)}
    prefix, base = _namespaced(name) if name else (None, "")
    if exempt is None:
        exempt = _quota_exempt_channels(base) if name else set()
    key_channel = _key_channel(api_key_info) if api_key_info else None
    key_locked = (
        None
        if key_channel is None or _key_allows_any(key_channel)
        else key_channel
    )
    rows: list[tuple[str, dict]] = []
    with routing.quota_exempt_scope(exempt):
        for channel in order:
            if prefix is not None and channel != prefix:
                continue
            if key_locked is not None and channel != key_locked:
                continue
            if name and not _channel_accepts(channel, base):
                continue
            if name and not _model_allowed(api_key_info, channel, base):
                continue
            if providers.get_provider(channel) is None:
                continue
            for account in routing.channel_pool(channel):
                aid = int(account.get("id") or 0)
                if not aid or auth_manager.account_is_cooling_down(aid):
                    continue
                rows.append((channel, account))
    if not rows:
        return rows

    preferred = {channel: auth_manager.preferred_account_id(channel) for channel in order}

    def queue_key(row: tuple[str, dict]) -> tuple:
        channel, account = row
        account_key = routing.sort_key(account, channel)
        return (
            account_key[0],
            rank.get(channel, len(order)),
            account_key[1],
            0 if preferred.get(channel) == int(account.get("id") or 0) else 1,
            *account_key[2:],
        )

    rows.sort(key=queue_key)
    return rows


_ACCOUNT_QUEUE = account_queue


def _empty_stream_error(channel: str) -> dict:
    return {"error": {"message": "Upstream stream contained no output",
                      "type": "upstream_error", "code": "upstream_error", "channel": channel}}


def _as_provider_error(result: tuple) -> tuple:
    if result[0] == "json" and isinstance(result[1], dict) and result[1].get("error"):
        return ("error", (None, result[1]))
    return result


def _no_account_error() -> tuple:
    return ("error", (503, {
        "error": {"message": "No enabled account can serve this model right now",
                  "type": "channel_unavailable", "code": "channel_unavailable"}}))


def _clean_name(name) -> str:
    name = ("auto" if name is None or name == "" else str(name)).strip()
    return name or "auto"


async def _request_queue(
    name: str,
    api_key_info: dict | None,
    *,
    exempt: set[str] | None = None,
) -> list[tuple[str, dict]]:
    def _build_queue() -> list[tuple[str, dict]]:
        if exempt is not None and account_queue is _ACCOUNT_QUEUE:
            return account_queue(name, api_key_info, exempt=exempt)
        return account_queue(name, api_key_info)

    queue = _build_queue()
    if queue:
        return queue
    # Preserve the old recovery path: when no active account can serve, give
    # expired credentials on permitted channels a chance to refresh first.
    prefix, base = _namespaced(name)
    for channel in _visible_channels(api_key_info):
        if prefix is not None and prefix != channel:
            continue
        if not _channel_accepts(channel, base) or not _model_allowed(api_key_info, channel, base):
            continue
        try:
            expired = any(a.get("status") == "expired" for a in db.list_accounts(provider=channel))
            provider = providers.get_provider(channel)
            if expired and provider is not None:
                await provider.pick_account_with_fallback()
        except Exception:
            continue
    return _build_queue()


_REQUEST_QUEUE = _request_queue


async def chat_after_name(
    name: str, payload: dict, api_key_info: dict | None, after_queue=None
) -> tuple:
    """Walk the queue for `name`, one account at a time, and return a result.

    The caller must have run ``admit_model`` first — that gate is the only
    place the name is judged. The queue is built here, once, and the walk
    consumes exactly that list: no second sort anywhere in the request path.

    ``after_queue`` is awaited once with the non-empty queue before the first
    account is spent; the server passes the key's daily quota reservation
    there, so a request that found no account at all is never counted.

    With cross-channel failover off the first hop's channel owns the request
    and the provider walks its own pool under ``account_attempt_limit``.
    With it on every hop pins exactly one account from the queue — that is
    the only walk that honors the global order.
    """
    name = _clean_name(name)
    _, base = _namespaced(name)
    # A provider picks its account lazily, inside the stream it returns, so the
    # 放行 exemption has to outlive this function rather than sit in a ``with``.
    exempt = _quota_exempt_channels(base)
    routing.note_quota_exempt(exempt)
    queue = await (
        _request_queue(name, api_key_info, exempt=exempt)
        if _request_queue is _REQUEST_QUEUE
        else _request_queue(name, api_key_info)
    )
    if not queue:
        return _no_account_error()
    if after_queue is not None:
        await after_queue(queue)

    return await _walk_account_queue(name, payload, api_key_info, queue)


async def _close_stream(stream, account: dict | None = None) -> None:
    with auth_manager.pinned_account(account) if account is not None else nullcontext():
        await close_stream(stream)


async def _walk_account_queue(name: str, payload: dict, api_key_info: dict | None,
                              queue: list[tuple[str, dict]], payload_factory=None) -> tuple:
    """Shared Chat/Responses failover; admission and daily reservation run once."""
    _, base = _namespaced(name)
    if not _cross_channel_failover_enabled():
        bound = BindResult(channel=queue[0][0], inner=base, original=name)
        info = dict(api_key_info or {})
        if bound.channel in {"workbuddy", "workbuddy-i"}:
            # The provider owns account selection here, so the context layer
            # cannot guarantee a retry on the account that rejected the request.
            info["_no_context_retry"] = True
        hop_payload = payload_factory(queue[0][0], base) if payload_factory else payload
        result = _as_provider_error(await _chat_after_bind_no_echo(bound, hop_payload, info))
        if result[0] == "error":
            status, detail = result[1]
            return ("error", (_classify_error(status, detail)[0], detail))
        if result[0] == "stream":
            stream = result[1]
            try:
                failed, detail, first, rest = await _peek_stream(stream, channel=bound.channel)
            except BaseException:
                await _close_stream(stream)
                raise
            if failed and detail is None:
                await _close_stream(rest)
                return ("error", (503, _empty_stream_error(bound.channel)))
            # The provider owns account selection here. Keep its error in the
            # stream and do not start a second router hop.
            if failed:
                await _close_stream(rest)
            result = ("stream", _replay(first, None if failed else rest))
        return await echo_original(result, name)

    last_error = None
    api_key_info = {**(api_key_info or {}), "_recovery": {}}
    for channel, account in queue:
        provider = providers.get_provider(channel)
        if provider is None:
            continue
        # One hop, one account, no pseudo-log: the walk is visible as the real
        # per-account rows the providers already write.
        sub = BindResult(channel=channel, inner=base, original=name)
        stream = None
        try:
            with auth_manager.pinned_account(account):
                try:
                    hop_payload = payload_factory(channel, base) if payload_factory else payload
                except _CodexPromptTooLong as exc:
                    # No dispatch happened. A later hop may render a smaller prompt.
                    last_error = ("error", (exc.status_code, exc.detail))
                    continue
                result = _as_provider_error(await _chat_after_bind_no_echo(sub, hop_payload, api_key_info))
                if result[0] == "stream":
                    stream = result[1]
                    failed, detail, first, rest = await _peek_stream(stream, channel=channel)
        except Exception as exc:  # a broken hop must not end the walk
            if stream is not None:
                await _close_stream(stream, account)
            if isinstance(exc, HTTPException):
                result = ("error", (exc.status_code, exc.detail))
            elif isinstance(exc, rate_limiter.RateLimitError):
                result = ("error", (429, exc.payload()))
            else:
                timeout = isinstance(exc, (TimeoutError, httpx.TimeoutException))
                code = "upstream_timeout" if timeout else "upstream_error"
                result = ("error", (504 if timeout else 502, {
                    "error": {"message": "upstream timed out" if timeout else "dispatch failed",
                              "type": code, "code": code, "channel": channel}}))
        except BaseException:
            if stream is not None:
                await _close_stream(stream, account)
            raise
        kind = result[0]
        if kind == "json":
            auth_manager.note_dispatched_account(account)
            return await echo_original(result, name)
        if kind == "error":
            status, detail = result[1]
            status, retryable = _classify_error(status, detail, channel=channel)
            last_error = ("error", (status, detail))
            if not retryable:
                return last_error
        if kind == "stream":
            if not failed:
                auth_manager.note_dispatched_account(account)
                return ("stream", _rewrite_stream_model(_replay(first, rest, account), name))
            if detail is None:
                last_error = ("error", (503, _empty_stream_error(channel)))
            else:
                wire_status = None
                if channel in {"workbuddy", "workbuddy-i"}:
                    from proxy import _wire_status

                    wire_status = _wire_status(detail)
                status, retryable = _classify_error(wire_status, detail, channel=channel)
                if not retryable:
                    await _close_stream(rest, account)
                    return ("stream", _replay(first, None))
                last_error = ("error", (status, detail))
            await _close_stream(rest, account)
    if last_error is not None:
        return last_error
    return _no_account_error()


async def _chat_after_bind_no_echo(
    bound: BindResult, payload: dict, api_key_info: dict | None
) -> tuple:
    from request_logging import bind_dispatch

    bind_dispatch(bound.channel, auth_manager.pinned_for(bound.channel), bound.inner)
    provider = providers.get_provider(bound.channel)
    if provider is None:
        raise UnknownChannel(bound.channel)
    inner = provider.translate_model(bound.inner)
    dispatch = normalize_chat_reasoning(dispatch_payload(payload, inner))
    model = next((item for item in provider.list_models()
                  if isinstance(item, dict) and item.get("id") == inner), None)
    dispatch = clamp_output_tokens(dispatch, model)
    info = dict(api_key_info or {})
    info.setdefault("_recovery", {})
    info["_log_model"] = bound.original
    info["_resolved_model"] = inner
    info["_bind_channel"] = bound.channel
    from context_budget import dispatch_with_context_policy

    try:
        result = await dispatch_with_context_policy(provider, bound.channel, dispatch, info)
    except rate_limiter.RateLimitError as exc:
        return ("error", (429, exc.payload()))
    if result[0] == "stream":
        return ("stream", rate_limiter.guard_stream(result[1]))
    return result


async def responses_after_name(
    name: str, payload: dict, api_key_info: dict | None, after_queue=None
) -> tuple:
    """Bridge Responses through the same per-account queue as Chat."""
    name = _clean_name(name)
    _, base = _namespaced(name)
    exempt = _quota_exempt_channels(base)
    routing.note_quota_exempt(exempt)
    queue = await (
        _request_queue(name, api_key_info, exempt=exempt)
        if _request_queue is _REQUEST_QUEUE
        else _request_queue(name, api_key_info)
    )
    if not queue:
        return _no_account_error()
    if after_queue is not None:
        await after_queue(queue)
    responses._maybe_dump("responses_request_raw", payload)

    def make_chat_payload(channel: str, model: str) -> dict:
        provider = providers.get_provider(channel)
        resolved = provider.translate_model(model) if provider else model
        rendered = responses.responses_to_chat(payload, supports_images=supports_images(channel, resolved))
        rendered["model"] = resolved
        trimmed = False
        if api_key_info and api_key_info.get("client_type") == "codex":
            out = trim_codex_prompt(rendered, channel, resolved, estimate=_estimate_responses_chat_prompt)
            trimmed = out is not rendered
            rendered = out
        responses._maybe_dump("responses_request_chat", rendered)
        # responses_to_chat constructs fresh message containers, while some
        # non-message fields (e.g. tool schemas, response_format) still
        # reference payload; isolate only those mutable fields.
        if not trimmed:
            for key, value in rendered.items():
                if key != "messages" and isinstance(value, (dict, list)):
                    rendered[key] = copy.deepcopy(value)
        return rendered

    result = await _walk_account_queue(name, payload, api_key_info, queue, payload_factory=make_chat_payload)
    result = responses.map_chat_result(result, name, payload)
    return await echo_original(result, name)
