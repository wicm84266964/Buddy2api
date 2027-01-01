"""
responses.py — Responses API → Chat Completions 协议转换层

Codex 从 2026.2 起强制要求 wire_api="responses"，不再支持 chat/completions。
此模块在 Buddy2api 内部把 /v1/responses 请求转换为 Chat Completions 格式转发，
再映射响应/流事件回 Responses API 格式。
"""

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import AsyncGenerator, Optional

import proxy
from reasoning_controls import normalize_chat_reasoning
from streaming import ClosingStream, close_stream
from providers.usage import credit_amount


_DEBUG_SECRET_KEYS = {
    "access_token", "accesstoken", "refresh_token", "refreshtoken",
    "api_key", "authorization", "session_state", "sessionstate",
}
_DEBUG_CONTENT_KEYS = {"content", "input", "instructions", "output"}
_RESPONSE_ERROR_CODES = frozenset({
    "server_error",
    "rate_limit_exceeded",
    "invalid_prompt",
    "vector_store_timeout",
    "invalid_image",
    "invalid_image_format",
    "invalid_base64_image",
    "invalid_image_url",
    "image_too_large",
    "image_too_small",
    "image_parse_error",
    "image_content_policy_violation",
    "invalid_image_mode",
    "image_file_too_large",
    "unsupported_image_media_type",
    "empty_image_file",
    "failed_to_download_image",
    "image_file_not_found",
})
_RESPONSE_ERROR_MESSAGE_LIMIT = 500
_RESPONSE_ERROR_REDACTED = "[redacted]"
_RESPONSE_ERROR_DATA_URL = re.compile(r'''(?i)\bdata:[^\s<>"']+''')
_RESPONSE_ERROR_URL = re.compile(r'''(?i)\b(?:https?|wss?|ftp)://[^\s<>"']+''')
_RESPONSE_ERROR_AUTH = re.compile(
    r'''(?i)(\b(?:authorization|access[\s_-]*token|api[\s_-]*key)\b\s*[:=]\s*)'''
    r'''(?:"[^"]*"|'[^']*'|[^\s,;}\]]+)'''
)
_RESPONSE_ERROR_BEARER = re.compile(r'''(?i)\bBearer\s+[^\s,;}\]]+''')
_RESPONSE_ERROR_BASE64 = re.compile(
    r'''(?<![A-Za-z0-9+/=_-])[A-Za-z0-9+/=_-]{32,}(?![A-Za-z0-9+/=_-])'''
)


def _redact_debug_value(value, *, include_content: bool = False):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            normalized = str(key).replace("-", "").replace("_", "").lower()
            if normalized in {name.replace("_", "") for name in _DEBUG_SECRET_KEYS}:
                result[key] = "<redacted>"
            elif key in _DEBUG_CONTENT_KEYS and not include_content:
                result[key] = "<content redacted>"
            else:
                result[key] = _redact_debug_value(item, include_content=include_content)
        return result
    if isinstance(value, list):
        return [_redact_debug_value(item, include_content=include_content) for item in value]
    return value


def _maybe_dump(label: str, obj) -> None:
    """Write an opt-in, redacted debug dump for protocol troubleshooting."""
    if os.environ.get("CB_DEBUG_DUMP", "").strip().lower() not in {"1", "true", "yes", "on"}:
        return
    try:
        d = Path(__file__).parent / ".debug"
        d.mkdir(exist_ok=True)
        if os.name != "nt":
            os.chmod(d, 0o700)
        ts = int(time.time() * 1000)
        include_content = os.environ.get("CB_DEBUG_DUMP_INCLUDE_CONTENT", "") == "1"
        target = d / f"{label}_{ts}.json"
        target.write_text(
            json.dumps(
                _redact_debug_value(obj, include_content=include_content),
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        if os.name != "nt":
            os.chmod(target, 0o600)
    except Exception:
        pass


def _structured_response_format(resp_payload: dict) -> Optional[dict]:
    """Map Responses text.format onto Chat response_format.

    Only json_schema and json_object are forwarded. text and ordinary requests
    stay unchanged so existing Codex conversations are not forced into JSON.
    """
    text = resp_payload.get("text")
    if not isinstance(text, dict):
        return None
    fmt = text.get("format")
    if not isinstance(fmt, dict):
        return None
    fmt_type = fmt.get("type")
    if fmt_type == "json_object":
        return {"type": "json_object"}
    if fmt_type != "json_schema":
        return None

    nested = fmt.get("json_schema") if isinstance(fmt.get("json_schema"), dict) else {}
    schema = nested.get("schema", fmt.get("schema"))
    schema_obj = {
        "name": nested.get("name") or fmt.get("name") or "response",
        "schema": schema if isinstance(schema, dict) else {},
    }
    description = nested.get("description", fmt.get("description"))
    if description is not None:
        schema_obj["description"] = description
    if "strict" in nested:
        schema_obj["strict"] = nested["strict"]
    elif "strict" in fmt:
        schema_obj["strict"] = fmt["strict"]
    return {"type": "json_schema", "json_schema": schema_obj}


def _structured_output_instruction(response_format: dict) -> Optional[str]:
    """Ask for schema JSON in its own system message, separate from instructions."""
    if not isinstance(response_format, dict):
        return None
    fmt_type = response_format.get("type")
    if fmt_type == "json_object":
        return (
            "Respond with a single JSON object only. "
            "Do not include markdown, commentary, or code fences."
        )
    if fmt_type != "json_schema":
        return None

    schema_obj = response_format.get("json_schema")
    schema = schema_obj.get("schema") if isinstance(schema_obj, dict) else None
    parts = [
        "Respond with a single JSON object that matches the required schema. "
        "Do not include markdown, commentary, or code fences."
    ]
    if isinstance(schema, dict) and schema:
        try:
            parts.append("Schema: " + json.dumps(schema, ensure_ascii=False))
        except (TypeError, ValueError):
            pass
    return "\n".join(parts)


def responses_to_chat(resp_payload: dict, *, supports_images: bool = False) -> dict:
    """
    将 Responses API 请求转换为 Chat Completions 请求。

    Responses 请求结构:
      model, input[], instructions, tools[], stream, temperature,
      max_output_tokens, reasoning.effort, text.format

    Chat 请求结构:
      model, messages[], tools[], stream, temperature, max_tokens,
      response_format
    """
    messages = []

    # instructions → system message
    instructions = resp_payload.get("instructions")
    if instructions:
        inst_content = _flatten_content(instructions, supports_images=supports_images)
        if inst_content:
            messages.append({"role": "system", "content": inst_content})

    # Keep the schema constraint in its own message so a long instruction
    # cannot bury it.
    response_format = _structured_response_format(resp_payload)
    if response_format:
        constraint = _structured_output_instruction(response_format)
        if constraint:
            messages.append({"role": "system", "content": constraint})

    # input[] → messages[]
    inp = resp_payload.get("input")
    if isinstance(inp, list):
        pending_tool_calls = []
        for item in inp:
            chat_msg = _input_item_to_chat_message(item, supports_images=supports_images)
            if not chat_msg:
                continue

            # Responses represents parallel calls as adjacent function_call items.
            # Chat Completions requires those calls on one assistant message so the
            # following tool results all belong to the same turn.
            if chat_msg.get("role") == "assistant" and chat_msg.get("tool_calls"):
                pending_tool_calls.extend(chat_msg["tool_calls"])
                continue

            if pending_tool_calls:
                messages.append({
                    "role": "assistant",
                    "content": None,
                    "tool_calls": pending_tool_calls,
                })
                pending_tool_calls = []

            if chat_msg.get("role") == "developer":
                chat_msg["role"] = "system"
            messages.append(chat_msg)

        if pending_tool_calls:
            messages.append({
                "role": "assistant",
                "content": None,
                "tool_calls": pending_tool_calls,
            })
    elif isinstance(inp, str) and inp.strip():
        messages.append({"role": "user", "content": inp})

    # tools[]: Responses 格式 {type:"function", name:..., parameters:...}
    #          → Chat 格式 {type:"function", function: {name:..., parameters:...}}
    # 非 function 类型工具（web_search, file_search 等）跳过，Chat API 不支持
    raw_tools = resp_payload.get("tools") or []
    tools = []
    for t in raw_tools:
        if not isinstance(t, dict):
            continue
        if t.get("type") == "function":
            name = t.get("name", "")
            if not name:
                continue  # 没有函数名的跳过
            tools.append({
                "type": "function",
                "function": {
                    "name": name,
                    "description": t.get("description"),
                    "parameters": t.get("parameters"),
                    "strict": t.get("strict"),
                },
            })
        else:
            # web_search, file_search, code_interpreter 等后端不支持：跳过，
            # 但记录日志，便于诊断"模型因缺少工具而用文字代替"的退化（issue #31）。
            print(
                "[responses] dropping unsupported tool type "
                f"{t.get('type')!r}"
                + (f" name={t.get('name')!r}" if t.get('name') else ""),
                file=sys.stderr,
            )

    # tool_choice
    tool_choice = resp_payload.get("tool_choice")
    if tool_choice and isinstance(tool_choice, str):
        # Responses uses simple string "auto"/"none"/"required"
        # Chat uses "auto"/"none"/"required" or {"type":"function","function":{"name":"x"}}
        pass

    chat_payload = {
        "model": resp_payload.get("model", "auto"),
        "messages": messages,
        "stream": resp_payload.get("stream", False),
    }
    if tools:
        chat_payload["tools"] = tools
    if tool_choice is not None:
        chat_payload["tool_choice"] = tool_choice
    if resp_payload.get("temperature") is not None:
        chat_payload["temperature"] = resp_payload["temperature"]
    if resp_payload.get("max_output_tokens"):
        chat_payload["max_tokens"] = resp_payload["max_output_tokens"]
    if resp_payload.get("top_p") is not None:
        chat_payload["top_p"] = resp_payload["top_p"]
    if response_format is not None:
        chat_payload["response_format"] = response_format

    # Responses prefers reasoning.effort. Compatibility forms used by
    # OpenCode, DSH, Cherry Studio, and Claude-style clients are normalized
    # to the Chat reasoning_effort field here.
    normalized_reasoning = normalize_chat_reasoning(resp_payload, prefer_nested=True)
    for key in (
        "reasoning_effort",
        "reasoning_summary",
        "reasoning",
        "thinking",
        "output_config",
    ):
        if key in normalized_reasoning:
            chat_payload[key] = normalized_reasoning[key]

    return chat_payload


_IMAGE_PLACEHOLDER = "[image omitted]"
_UNSUPPORTED_CONTENT_PLACEHOLDER = "[unsupported content]"
_TEXT_PART_TYPES = ("input_text", "output_text", "text")
_IMAGE_PART_TYPES = ("input_image", "image_url", "image")


_TOOL_STRING_LIMIT = 4096
_TOOL_TEXT_LIMIT = 16 * 1024
_TOOL_JSON_DEPTH_LIMIT = 32
_DATA_URL = re.compile(
    r'''data:(?:(?=image)|(?:[\w.+!#$&^%-]+/[\w.+!#$&^%-]+)?(?:;[^,\s"'<>]*)?,)[^\s"'<>]*''',
    re.IGNORECASE | re.ASCII,
)
# Also recognize common 64–76 character line wrapping in bare Base64. A
# delimiter-aware 64-character token threshold catches short image outputs
# without matching a token embedded in a longer alphanumeric identifier.
_LONG_BASE64 = re.compile(
    r"^(?:[A-Za-z0-9+/_-]{64,76}\r?\n){3,}[A-Za-z0-9+/_-]{1,76}={0,2}(?=\r?$)"
    r"|(?<![A-Za-z0-9+/_-])[A-Za-z0-9+/_-]{64,}={0,2}(?![A-Za-z0-9+/_-])",
    re.MULTILINE,
)
_TOOL_OUTPUT_TRUNCATED = "[tool output truncated]"


def _scrub_tool_text(text: str) -> str:
    text = _DATA_URL.sub("[data omitted]", text)
    text = _LONG_BASE64.sub("[base64 omitted]", text)
    return text if len(text) <= _TOOL_STRING_LIMIT else text[:_TOOL_STRING_LIMIT - 1] + "…"


def _safe_json_text(value) -> str:
    """Write compact, scrubbed JSON without building an unbounded serialized result."""
    def encode(item, depth):
        if isinstance(item, (dict, list)) and depth >= _TOOL_JSON_DEPTH_LIMIT:
            yield json.dumps(_TOOL_OUTPUT_TRUNCATED)
        elif isinstance(item, dict):
            yield "{"
            for i, (key, child) in enumerate(item.items()):
                if i:
                    yield ","
                yield json.dumps(_scrub_tool_text(str(key)), ensure_ascii=False)
                yield ":"
                yield from encode(child, depth + 1)
            yield "}"
        elif isinstance(item, list):
            yield "["
            for i, child in enumerate(item):
                if i:
                    yield ","
                yield from encode(child, depth + 1)
            yield "]"
        else:
            if isinstance(item, str):
                item = _scrub_tool_text(item)
            yield json.dumps(item, ensure_ascii=False)

    size, pieces = 0, []
    for piece in encode(value, 0):
        size += len(piece)
        if size > _TOOL_TEXT_LIMIT:
            return _TOOL_OUTPUT_TRUNCATED
        pieces.append(piece)
    return "".join(pieces)


def _is_tool_content_part(value) -> bool:
    # Tool outputs may be arbitrary JSON: a type tag alone is not a content part.
    if not isinstance(value, dict):
        return False
    kind = value.get("type")
    if kind in _TEXT_PART_TYPES:
        return isinstance(value.get("text"), str)
    return kind in _IMAGE_PART_TYPES and _image_part(value) is not None


def _image_part(value: dict) -> Optional[dict]:
    source = value.get("image_url", value.get("image"))
    if isinstance(source, dict):
        url, detail = source.get("url"), source.get("detail")
    else:
        url, detail = source, value.get("detail")
    if not isinstance(url, str) or not url:
        return None
    image_url = {"url": url}
    if detail is not None:
        image_url["detail"] = detail
    return {"type": "image_url", "image_url": image_url}


def _content_parts(content, *, supports_images: bool) -> tuple[list[dict], bool]:
    if isinstance(content, str):
        return ([{"type": "text", "text": content}], False)
    if isinstance(content, dict):
        kind = content.get("type", "")
        if kind in _IMAGE_PART_TYPES:
            image = _image_part(content) if supports_images else None
            if image is not None:
                return ([image], True)
            return ([{"type": "text", "text": _IMAGE_PLACEHOLDER}], False)
        if (kind in _TEXT_PART_TYPES or not kind) and isinstance(content.get("text"), str):
            return ([{"type": "text", "text": content["text"]}], False)
        return ([{"type": "text", "text": _UNSUPPORTED_CONTENT_PLACEHOLDER}], False)
    if isinstance(content, list):
        parts, has_image = [], False
        for item in content:
            item_parts, item_image = _content_parts(item, supports_images=supports_images)
            parts.extend(item_parts)
            has_image = has_image or item_image
        return parts, has_image
    if content is None:
        return [], False
    return ([{"type": "text", "text": str(content)}], False)


def _flatten_content(content, *, supports_images: bool = False):
    parts, has_image = _content_parts(content, supports_images=supports_images)
    if supports_images and has_image:
        return parts
    return "\n".join(part.get("text", _IMAGE_PLACEHOLDER) for part in parts)


def _tool_output_content(output, *, supports_images: bool):
    if _is_tool_content_part(output):
        source = [output]
    # A valid part identifies a content list even when other entries are unsupported.
    elif isinstance(output, list) and any(_is_tool_content_part(item) for item in output):
        source = output
    elif isinstance(output, (dict, list)):
        return _safe_json_text(output)
    else:
        return _scrub_tool_text(output if isinstance(output, str) else str(output))

    parts = []
    has_image = False
    remaining = _TOOL_TEXT_LIMIT - len(_TOOL_OUTPUT_TRUNCATED) - 1
    for item in source:
        if not _is_tool_content_part(item):
            text = _UNSUPPORTED_CONTENT_PLACEHOLDER
        elif item["type"] in _IMAGE_PART_TYPES:
            image = _image_part(item) if supports_images else None
            if image is not None:
                parts.append(image)
                has_image = True
                continue
            text = _IMAGE_PLACEHOLDER
        elif remaining >= 0:
            text = _scrub_tool_text(item["text"])
        else:
            continue
        if remaining >= 0:
            remaining -= len(text) + 1  # Include the separator used in the plain-text form.
            if remaining >= 0:
                parts.append({"type": "text", "text": text})
            else:
                parts.append({"type": "text", "text": _TOOL_OUTPUT_TRUNCATED})
                if not supports_images:
                    break
    if has_image:
        return parts
    return "\n".join(part["text"] for part in parts)


def _input_item_to_chat_message(item, *, supports_images: bool = False) -> Optional[dict]:
    if not isinstance(item, dict):
        return None
    kind = item.get("type", "")
    if kind == "message":
        role = "system" if item.get("role", "user") == "developer" else item.get("role", "user")
        msg = {"role": role, "content": _flatten_content(item.get("content"), supports_images=supports_images)}
        if item.get("name"):
            msg["name"] = item["name"]
        return msg
    if kind == "function_call_output":
        content = _tool_output_content(item.get("output", ""), supports_images=supports_images)
        return {"role": "tool", "tool_call_id": item.get("call_id", ""), "content": content}
    if kind == "function_call":
        args = item.get("arguments", {})
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": item.get("call_id", item.get("id", "")), "type": "function",
            "function": {"name": item.get("name", ""), "arguments": json.dumps(args) if isinstance(args, dict) else str(args)},
        }]}
    if kind == "reasoning":
        return None
    content = _flatten_content(item.get("content"), supports_images=supports_images)
    return {"role": "user", "content": content} if content else None


# Chat → Responses 响应映射（非流式）
# ============================================================

def _responses_usage(usage: dict) -> dict:
    input_tokens = usage.get("prompt_tokens", usage.get("input_tokens", 0))
    output_tokens = usage.get("completion_tokens", usage.get("output_tokens", 0))
    input_details = usage.get("prompt_tokens_details") or usage.get("input_tokens_details") or {}
    output_details = usage.get("completion_tokens_details") or usage.get("output_tokens_details") or {}
    result = {
        "input_tokens": input_tokens,
        "input_tokens_details": {
            "cached_tokens": input_details.get("cached_tokens", 0),
        },
        "output_tokens": output_tokens,
        "output_tokens_details": {
            "reasoning_tokens": output_details.get("reasoning_tokens", 0),
        },
        "total_tokens": usage.get("total_tokens", input_tokens + output_tokens),
    }
    for key in ("credit", "points_consumed"):
        amount = credit_amount({key: usage.get(key)})
        if amount is not None:
            result[key] = amount
    return result


def _safe_response_error_message(message, default: str = "The upstream response failed.") -> str:
    """Return bounded, non-sensitive text suitable for a Responses error event."""
    if not isinstance(message, str) or not message:
        message = default
    message = _RESPONSE_ERROR_DATA_URL.sub(_RESPONSE_ERROR_REDACTED, message)
    message = _RESPONSE_ERROR_URL.sub(_RESPONSE_ERROR_REDACTED, message)
    message = _RESPONSE_ERROR_AUTH.sub(r"\1" + _RESPONSE_ERROR_REDACTED, message)
    message = _RESPONSE_ERROR_BEARER.sub(_RESPONSE_ERROR_REDACTED, message)
    message = _RESPONSE_ERROR_BASE64.sub(_RESPONSE_ERROR_REDACTED, message)
    if len(message) > _RESPONSE_ERROR_MESSAGE_LIMIT:
        # Do not expose a partial response body: even a bounded prefix may
        # contain an arbitrary secret or exception detail.
        return default
    return message


def _response_error(error: Optional[dict]) -> Optional[dict]:
    if not error:
        return None
    code = str(error.get("code") or "server_error")
    if code == "local_rate_limit" or error.get("type") == "rate_limit_error":
        code = "rate_limit_exceeded"
    elif code == "context_length_exceeded":
        code = "invalid_prompt"
    return {
        "code": code if code in _RESPONSE_ERROR_CODES else "server_error",
        "message": _safe_response_error_message(error.get("message")),
    }


def _response_request_fields(resp_payload: Optional[dict]) -> dict:
    payload = resp_payload if isinstance(resp_payload, dict) else {}
    parallel_tool_calls = payload.get("parallel_tool_calls")
    if not isinstance(parallel_tool_calls, bool):
        parallel_tool_calls = True
    tools = payload.get("tools")
    if not isinstance(tools, list):
        tools = []
    tool_choice = payload.get("tool_choice")
    if tool_choice is None:
        tool_choice = "auto"
    return {
        "parallel_tool_calls": parallel_tool_calls,
        "tool_choice": tool_choice,
        "tools": tools,
    }


def chat_response_to_responses(
    chat_resp: dict,
    model: str,
    resp_payload: Optional[dict] = None,
) -> dict:
    """将 Chat Completions 非流式响应转换为 Responses API 响应。"""
    resp_id = "resp_" + chat_resp.get("id", os.urandom(12).hex())
    output = []

    for choice in chat_resp.get("choices") or []:
        msg = choice.get("message") or {}

        # reasoning 内容
        reasoning = msg.get("reasoning_content")
        if reasoning:
            output.append({
                "type": "reasoning",
                "id": _gen_item_id("rsn"),
                "status": "completed",
                "summary": [{"type": "summary_text", "text": reasoning}],
            })

        # 文本内容。部分兼容上游会把 reasoning_content 复制进空 content，
        # 相同文本只作为 reasoning 输出，避免客户端重复显示。
        content = msg.get("content")
        if content and content != reasoning:
            output.append({
                "type": "message",
                "id": _gen_item_id("msg"),
                "role": "assistant",
                "status": "completed",
                "content": [{
                    "type": "output_text",
                    "text": content,
                    "annotations": [],
                }],
            })

        # tool_calls
        for tc in msg.get("tool_calls") or []:
            fn = tc.get("function") or {}
            output.append({
                "type": "function_call",
                "id": tc.get("id") or _gen_item_id("fc"),
                "call_id": tc.get("id") or _gen_item_id("fc"),
                "name": fn.get("name", ""),
                "arguments": fn.get("arguments", ""),
                "status": "completed",
            })

    finish_reasons = {
        choice.get("finish_reason")
        for choice in chat_resp.get("choices") or []
        if choice.get("finish_reason")
    }
    status = "completed"
    incomplete_details = None
    error = None
    if "length" in finish_reasons:
        status = "incomplete"
        incomplete_details = {"reason": "max_output_tokens"}
    elif "content_filter" in finish_reasons:
        status = "incomplete"
        incomplete_details = {"reason": "content_filter"}
    elif not output:
        status = "failed"
        error = {
            "code": "empty_upstream_response",
            "message": "The upstream response contained no displayable content or tool call.",
        }

    usage = chat_resp.get("usage") or {}
    return {
        "id": resp_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": status,
        "model": chat_resp.get("model") or model,
        "output": output,
        "error": _response_error(error),
        "incomplete_details": incomplete_details,
        **_response_request_fields(resp_payload),
        "usage": _responses_usage(usage),
    }


# ============================================================
# 流式 SSE: Chat delta → Responses events
# ============================================================


async def _iter_chat_sse_data(
    chat_stream: AsyncGenerator[bytes | bytearray | str, None],
) -> AsyncGenerator[str, None]:
    """Yield complete SSE data events from HTTP byte chunks or text SSE frames."""
    buffer = bytearray()
    pos = 0
    data_lines: list[bytes] = []
    event_bytes = 0
    max_event_bytes = 8 * 1024 * 1024

    def take_line(*, final: bool = False) -> Optional[bytes]:
        nonlocal pos
        n = len(buffer)
        if pos >= n:
            return None
        lf = buffer.find(b"\n", pos)
        if lf != -1:
            cr = buffer.find(b"\r", pos, lf)
            if cr != -1:
                line = bytes(buffer[pos:cr])
                pos = lf + 1 if cr + 1 == lf else cr + 1
                return line
            line = bytes(buffer[pos:lf])
            pos = lf + 1
            return line
        cr = buffer.find(b"\r", pos)
        if cr != -1:
            if cr + 1 == n and not final:
                return None
            line = bytes(buffer[pos:cr])
            pos = cr + 1
            return line
        if final:
            line = bytes(buffer[pos:])
            pos = n
            return line
        return None

    def consume_line(line: bytes) -> Optional[str]:
        nonlocal event_bytes
        if len(line) > max_event_bytes:
            raise ValueError("upstream SSE line exceeds the size limit")
        if not line:
            if not data_lines:
                return None
            data = data_lines[0] if len(data_lines) == 1 else b"\n".join(data_lines)
            data_lines.clear()
            event_bytes = 0
            return data.decode("utf-8")
        if line.startswith(b"data:"):
            data = line[6:] if len(line) > 5 and line[5] == 0x20 else line[5:]
            event_bytes += len(data) + 1
            if event_bytes > max_event_bytes:
                raise ValueError("upstream SSE event exceeds the size limit")
            data_lines.append(data)
        return None

    async for chunk in chat_stream:
        if not chunk:
            continue
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        if not isinstance(chunk, (bytes, bytearray)):
            raise TypeError("upstream stream chunks must be bytes")
        buffer.extend(chunk)

        if buffer.find(b"\r", pos) == -1:
            while True:
                lf = buffer.find(b"\n", pos)
                if lf == -1:
                    break
                if lf - pos > max_event_bytes:
                    raise ValueError("upstream SSE line exceeds the size limit")
                if lf == pos:
                    if data_lines:
                        data = data_lines[0] if len(data_lines) == 1 else b"\n".join(data_lines)
                        data_lines.clear()
                        event_bytes = 0
                        pos = lf + 1
                        yield data.decode("utf-8")
                        continue
                elif buffer.startswith(b"data:", pos, lf):
                    start = pos + 6 if (pos + 5 < lf and buffer[pos + 5] == 0x20) else pos + 5
                    event_bytes += (lf - start) + 1
                    if event_bytes > max_event_bytes:
                        raise ValueError("upstream SSE event exceeds the size limit")
                    data_lines.append(bytes(buffer[start:lf]))
                pos = lf + 1
        else:
            while True:
                line = take_line()
                if line is None:
                    break
                data = consume_line(line)
                if data is not None:
                    yield data

        if pos:
            if pos >= len(buffer):
                buffer.clear()
            else:
                del buffer[:pos]
            pos = 0
        if len(buffer) > max_event_bytes and (
            len(buffer) > max_event_bytes + 1 or not buffer.endswith(b"\r")
        ):
            raise ValueError("upstream SSE line exceeds the size limit")

    while True:
        line = take_line(final=True)
        if line is None:
            break
        data = consume_line(line)
        if data is not None:
            yield data
    if pos:
        buffer.clear()
        pos = 0
    if data_lines:
        yield b"\n".join(data_lines).decode("utf-8")


def chat_stream_to_responses_stream(
    chat_stream: AsyncGenerator[bytes | bytearray | str, None],
    model: str,
    resp_payload: Optional[dict] = None,
) -> ClosingStream:
    """Convert a Chat Completions SSE stream into Responses API events."""
    data_stream = ClosingStream(_iter_chat_sse_data(chat_stream), upstream=chat_stream)
    return ClosingStream(
        _chat_stream_to_responses_stream(data_stream, model, resp_payload),
        upstream=data_stream,
    )


async def _chat_stream_to_responses_stream(data_stream, model, resp_payload):
    resp_id = "resp_" + os.urandom(12).hex()
    created_at = int(time.time())
    response_model = model
    seq = -1
    output_items: list[dict] = []
    item_states: list[dict] = []
    reasoning_states: dict[int, dict] = {}
    text_states: dict[int, dict] = {}
    tool_states: dict[tuple[int, int], dict] = {}
    usage: dict = {}
    seen_choices: set[int] = set()
    finished_choices: dict[int, str] = {}
    productive_choices: set[int] = set()
    saw_done = False
    stream_error: Optional[dict] = None
    request_fields = _response_request_fields(resp_payload)

    def event(event_name: str, **data) -> str:
        nonlocal seq
        seq += 1
        return _make_sse_event(event_name, {
            "type": event_name,
            "sequence_number": seq,
            **data,
        })

    def response_usage() -> dict:
        return _responses_usage(usage)

    def state_text(state: dict) -> str:
        cached = state["text_cache"]
        if cached is None:
            parts = state["text_parts"]
            cached = "".join(parts)
            if len(parts) > 1:
                parts[:] = [cached]
            state["text_cache"] = cached
        return cached

    def state_arguments(state: dict) -> str:
        cached = state["arguments_cache"]
        if cached is None:
            parts = state["arguments_parts"]
            cached = "".join(parts)
            if len(parts) > 1:
                parts[:] = [cached]
            state["arguments_cache"] = cached
        return cached

    def materialize_item(state: dict) -> None:
        item = state["item"]
        kind = state["kind"]
        if kind == "reasoning":
            if state["text_parts"]:
                item["summary"] = [{
                    "type": "summary_text",
                    "text": state_text(state),
                }]
        elif kind == "text":
            if state["text_parts"]:
                item["content"] = [{
                    "type": "output_text",
                    "text": state_text(state),
                    "annotations": [],
                    "logprobs": [],
                }]
        elif kind == "tool":
            if state["arguments_parts"]:
                item["arguments"] = state_arguments(state)

    def response_snapshot(status: str, **extra) -> dict:
        for state in item_states:
            if not state.get("closed"):
                materialize_item(state)
        snapshot = {
            "id": resp_id,
            "object": "response",
            "created_at": created_at,
            "status": status,
            "model": response_model,
            "output": output_items,
            "error": None,
            "incomplete_details": None,
            "usage": None if status == "in_progress" else response_usage(),
            **request_fields,
        }
        if extra.get("error") is not None:
            extra["error"] = _response_error(extra["error"])
        snapshot.update(extra)
        return snapshot

    def close_item(state: dict, status: str) -> list[str]:
        if state.get("closed"):
            return []
        materialize_item(state)
        item = state["item"]
        output_index = state["output_index"]
        item["status"] = status
        events = []
        if state["kind"] == "reasoning":
            text = state_text(state)
            item["summary"] = [{
                "type": "summary_text",
                "text": text,
            }]
            events.append(event(
                "response.reasoning_summary_text.done",
                item_id=item["id"],
                output_index=output_index,
                summary_index=0,
                text=text,
            ))
            events.append(event(
                "response.reasoning_summary_part.done",
                item_id=item["id"],
                output_index=output_index,
                summary_index=0,
                part={
                    "type": "summary_text",
                    "text": text,
                },
            ))
        elif state["kind"] == "text":
            text = state_text(state)
            events.append(event(
                "response.output_text.done",
                item_id=item["id"],
                output_index=output_index,
                content_index=0,
                text=text,
                logprobs=[],
            ))
            events.append(event(
                "response.content_part.done",
                item_id=item["id"],
                output_index=output_index,
                content_index=0,
                part={
                    "type": "output_text",
                    "text": text,
                    "annotations": [],
                    "logprobs": [],
                },
            ))
        elif status == "completed":
            events.append(event(
                "response.function_call_arguments.done",
                item_id=item["id"],
                output_index=output_index,
                arguments=state_arguments(state),
            ))
        events.append(event(
            "response.output_item.done",
            output_index=output_index,
            item=item,
        ))
        state["closed"] = True
        return events

    try:
        yield event("response.created", response=response_snapshot("in_progress"))
        yield event("response.in_progress", response=response_snapshot("in_progress"))
        async for data_str in data_stream:
            data_str = data_str.strip()
            if not data_str:
                continue
            if data_str == "[DONE]":
                saw_done = True
                break

            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                stream_error = {
                    "code": "invalid_upstream_event",
                    "message": "The upstream returned a malformed SSE JSON event.",
                }
                break
            if not isinstance(chunk, dict):
                stream_error = {
                    "code": "invalid_upstream_event",
                    "message": "The upstream returned a non-object SSE event.",
                }
                break
            if chunk.get("error"):
                upstream_error = chunk["error"]
                if isinstance(upstream_error, dict):
                    message = upstream_error.get("message") or "The upstream stream failed."
                    code = upstream_error.get("code") or upstream_error.get("type") or "upstream_error"
                else:
                    # Do not stringify arbitrary upstream objects: their repr/str can
                    # contain a response body, credentials, or a private URL.
                    message = "The upstream stream failed."
                    code = "upstream_error"
                if not isinstance(message, str):
                    message = "The upstream stream failed."
                stream_error = {"code": str(code), "message": message}
                break

            response_model = chunk.get("model") or response_model
            if chunk.get("usage"):
                usage.update(chunk["usage"])

            for choice in chunk.get("choices") or []:
                if not isinstance(choice, dict):
                    continue
                try:
                    choice_index = int(choice.get("index", 0))
                except (TypeError, ValueError):
                    choice_index = 0
                seen_choices.add(choice_index)
                delta = choice.get("delta") or {}
                finish_reason = choice.get("finish_reason")
                if finish_reason:
                    finished_choices[choice_index] = str(finish_reason)

                reasoning_delta = delta.get("reasoning_content", "")
                if reasoning_delta:
                    has_open_tool = any(
                        current_choice == choice_index and not state.get("closed")
                        for (current_choice, _), state in tool_states.items()
                    )
                    if choice_index in text_states or has_open_tool:
                        stream_error = {
                            "code": "invalid_upstream_event",
                            "message": (
                                "The upstream emitted reasoning after answer or tool output "
                                "had already started."
                            ),
                        }
                        break
                    if not isinstance(reasoning_delta, str):
                        reasoning_delta = str(reasoning_delta)
                    productive_choices.add(choice_index)
                    state = reasoning_states.get(choice_index)
                    if state is None:
                        text_state = text_states.pop(choice_index, None)
                        if text_state:
                            for pending_event in close_item(text_state, "completed"):
                                yield pending_event
                        item = {
                            "type": "reasoning",
                            "id": _gen_item_id("rsn"),
                            "status": "in_progress",
                            "summary": [],
                        }
                        output_index = len(output_items)
                        output_items.append(item)
                        state = {
                            "kind": "reasoning",
                            "item": item,
                            "output_index": output_index,
                            "text_parts": [],
                            "text_len": 0,
                            "text_cache": None,
                            "closed": False,
                        }
                        reasoning_states[choice_index] = state
                        item_states.append(state)
                        yield event(
                            "response.output_item.added",
                            output_index=output_index,
                            item=item,
                        )
                        yield event(
                            "response.reasoning_summary_part.added",
                            item_id=item["id"],
                            output_index=output_index,
                            summary_index=0,
                            part={"type": "summary_text", "text": ""},
                        )
                    state["text_parts"].append(reasoning_delta)
                    state["text_len"] += len(reasoning_delta)
                    state["text_cache"] = None
                    yield event(
                        "response.reasoning_summary_text.delta",
                        item_id=state["item"]["id"],
                        output_index=state["output_index"],
                        summary_index=0,
                        delta=reasoning_delta,
                    )

                text = delta.get("content", "")
                if reasoning_delta and text == reasoning_delta:
                    text = ""
                reasoning_state = reasoning_states.get(choice_index)
                if (
                    text
                    and reasoning_state
                    and isinstance(text, str)
                    and len(text) == reasoning_state["text_len"]
                    and text == state_text(reasoning_state)
                ):
                    text = ""
                if text:
                    if not isinstance(text, str):
                        text = str(text)
                    productive_choices.add(choice_index)
                    state = text_states.get(choice_index)
                    if state is None:
                        reasoning_state = reasoning_states.pop(choice_index, None)
                        if reasoning_state:
                            for pending_event in close_item(reasoning_state, "completed"):
                                yield pending_event
                        item = {
                            "type": "message",
                            "id": _gen_item_id("msg"),
                            "role": "assistant",
                            "status": "in_progress",
                            "content": [],
                        }
                        output_index = len(output_items)
                        output_items.append(item)
                        state = {
                            "kind": "text",
                            "item": item,
                            "output_index": output_index,
                            "text_parts": [],
                            "text_cache": None,
                            "closed": False,
                        }
                        text_states[choice_index] = state
                        item_states.append(state)
                        yield event(
                            "response.output_item.added",
                            output_index=output_index,
                            item=item,
                        )
                        yield event(
                            "response.content_part.added",
                            item_id=item["id"],
                            output_index=output_index,
                            content_index=0,
                            part={
                                "type": "output_text",
                                "text": "",
                                "annotations": [],
                                "logprobs": [],
                            },
                        )
                    state["text_parts"].append(text)
                    state["text_cache"] = None
                    yield event(
                        "response.output_text.delta",
                        item_id=state["item"]["id"],
                        output_index=state["output_index"],
                        content_index=0,
                        delta=text,
                        logprobs=[],
                    )

                for tc in delta.get("tool_calls") or []:
                    if not isinstance(tc, dict):
                        continue
                    productive_choices.add(choice_index)
                    try:
                        tool_index = int(tc.get("index", 0))
                    except (TypeError, ValueError):
                        tool_index = 0
                    key = (choice_index, tool_index)
                    state = tool_states.get(key)
                    fn = tc.get("function") or {}

                    if state is None:
                        reasoning_state = reasoning_states.pop(choice_index, None)
                        if reasoning_state:
                            for pending_event in close_item(reasoning_state, "completed"):
                                yield pending_event
                        text_state = text_states.pop(choice_index, None)
                        if text_state:
                            for pending_event in close_item(text_state, "completed"):
                                yield pending_event
                        call_id = tc.get("id") or _gen_item_id("call")
                        item = {
                            "type": "function_call",
                            "id": _gen_item_id("fc"),
                            "call_id": call_id,
                            "name": str(fn.get("name") or ""),
                            "arguments": "",
                            "status": "in_progress",
                        }
                        output_index = len(output_items)
                        output_items.append(item)
                        state = {
                            "kind": "tool",
                            "item": item,
                            "output_index": output_index,
                            "arguments_parts": [],
                            "arguments_cache": None,
                            "closed": False,
                        }
                        tool_states[key] = state
                        item_states.append(state)
                        yield event(
                            "response.output_item.added",
                            output_index=output_index,
                            item=item,
                        )

                    name = fn.get("name")
                    if name:
                        name = str(name)
                        current_name = state["item"]["name"]
                        if not current_name or name.startswith(current_name):
                            state["item"]["name"] = name
                        elif not current_name.endswith(name):
                            state["item"]["name"] += name

                    if fn.get("arguments") is not None and fn.get("arguments") != "":
                        args = fn["arguments"]
                        if not isinstance(args, str):
                            args = json.dumps(args, ensure_ascii=False)
                        state["arguments_parts"].append(args)
                        state["arguments_cache"] = None
                        yield event(
                            "response.function_call_arguments.delta",
                            item_id=state["item"]["id"],
                            output_index=state["output_index"],
                            delta=args,
                        )
            if stream_error:
                break
    except (UnicodeDecodeError, TypeError, ValueError):
        stream_error = {
            "code": "upstream_stream_error",
            "message": "Unable to decode the upstream SSE stream",
        }
    except Exception:
        stream_error = {
            "code": "upstream_stream_error",
            "message": "The upstream SSE stream failed",
        }
    finally:
        await close_stream(data_stream)

    terminal_status = "completed"
    incomplete_reason = None
    finish_reasons = set(finished_choices.values())
    unfinished_choices = seen_choices.difference(finished_choices)
    if stream_error:
        terminal_status = "failed"
    elif "length" in finish_reasons:
        terminal_status = "incomplete"
        incomplete_reason = "max_output_tokens"
    elif "content_filter" in finish_reasons:
        terminal_status = "incomplete"
        incomplete_reason = "content_filter"
    elif (
        (not saw_done and (not seen_choices or unfinished_choices))
        or (saw_done and finished_choices and unfinished_choices)
    ):
        terminal_status = "failed"
        stream_error = {
            "code": "upstream_stream_ended",
            "message": "The upstream stream ended before a terminal event.",
        }
    elif not seen_choices or not output_items or any(
        reason not in {"length", "content_filter"}
        and choice_index not in productive_choices
        for choice_index, reason in finished_choices.items()
    ):
        terminal_status = "failed"
        stream_error = {
            "code": "empty_upstream_response",
            "message": "The upstream response contained no displayable content or tool call.",
        }

    if terminal_status == "completed":
        for state in tool_states.values():
            if state.get("closed"):
                continue
            try:
                parsed_arguments = json.loads(state_arguments(state))
            except (json.JSONDecodeError, TypeError):
                parsed_arguments = None
            if not state["item"]["name"] or not isinstance(parsed_arguments, dict):
                terminal_status = "failed"
                stream_error = {
                    "code": "invalid_tool_arguments",
                    "message": "The upstream returned incomplete or invalid JSON tool arguments.",
                }
                break

    item_status = "completed" if terminal_status == "completed" else "incomplete"
    for state in sorted(item_states, key=lambda value: value["output_index"]):
        for pending_event in close_item(state, item_status):
            yield pending_event

    if terminal_status == "completed":
        yield event(
            "response.completed",
            response=response_snapshot("completed"),
        )
    elif terminal_status == "incomplete":
        yield event(
            "response.incomplete",
            response=response_snapshot(
                "incomplete",
                incomplete_details={"reason": incomplete_reason},
            ),
        )
    else:
        yield event(
            "response.failed",
            response=response_snapshot(
                "failed",
                error=stream_error or {
                    "code": "upstream_stream_error",
                    "message": "The upstream stream failed.",
                },
            ),
        )


def _make_sse_event(event_name: str, data: dict) -> str:
    """构建 Responses API 风格的 SSE 事件字符串。"""
    return f"event: {event_name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _gen_item_id(prefix: str) -> str:
    return f"{prefix}_{os.urandom(8).hex()}"


async def proxy_responses(
    resp_payload: dict,
    api_key_info: Optional[dict] = None,
    *,
    chat_handler=None,
    supports_images: bool = False,
) -> tuple:
    """
    主代理函数 — Responses API 版本。

    返回:
      - ("stream", async_generator)  流式响应
      - ("json", dict)               非流式响应
      - ("error", (status_code, detail)) 错误
    """
    # 1. 转换为 Chat Completions 格式
    chat_payload = responses_to_chat(resp_payload, supports_images=supports_images)
    _maybe_dump("responses_request_raw", resp_payload)
    _maybe_dump("responses_request_chat", chat_payload)

    # 2. 调用现有 proxy
    handler = chat_handler or proxy.proxy_chat_completions
    result = await handler(chat_payload, api_key_info)
    return map_chat_result(result, chat_payload.get("model", "auto"), resp_payload)


def map_chat_result(result: tuple, model: str, resp_payload: dict) -> tuple:
    """Translate a Chat result back to Responses without rendering the request again."""
    if result[0] == "error":
        status, detail = result[1]
        if isinstance(detail, dict) and isinstance(detail.get("error"), dict):
            if detail["error"].get("code") == "local_rate_limit":
                return ("error", (status, {**detail, "error": {
                    **detail["error"], "code": "rate_limit_exceeded",
                }}))
        return result

    if result[0] == "json":
        # 非流式: 映射响应
        chat_resp = result[1]
        resp = chat_response_to_responses(chat_resp, model, resp_payload)
        return ("json", resp)

    elif result[0] == "stream":
        # 流式: 映射事件
        chat_gen = result[1]
        resp_gen = chat_stream_to_responses_stream(chat_gen, model, resp_payload)
        return ("stream", resp_gen)
