"""
proxy.py — 请求代理转发

功能：
  - 转发到 copilot.tencent.com/v2/chat/completions
  - 流式 SSE 原样转发
  - 非流式 SSE 聚合为单个 JSON
  - tool_calls 分片合并
  - usage 统计
  - 账号故障自动切换
"""

import asyncio
import json
import math
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Optional

import httpx

import http_pool

import rate_limiter

import database as db
import auth_manager
import workbuddy_outbound
from reasoning_controls import (
    chat_reasoning_effort,
    resolve_reasoning_control,
    workbuddy_reasoning_effort,
)

BACKEND = "https://copilot.tencent.com"
RETRYABLE_STATUS_CODES = {408, 409, 425, 429, 500, 502, 503, 504}
FAILURE_UPSTREAM_HTTP = "upstream_http"
FAILURE_UPSTREAM_DISCONNECT = "upstream_disconnect"
FAILURE_INCOMPLETE_STREAM = "incomplete_stream"
FAILURE_PARSE_ERROR = "parse_error"
FAILURE_CLASSES = {
    FAILURE_UPSTREAM_HTTP,
    FAILURE_UPSTREAM_DISCONNECT,
    FAILURE_INCOMPLETE_STREAM,
    FAILURE_PARSE_ERROR,
}

# 单个请求在「同一通道」内最多尝试多少个不同账号（failover）。
# 0（默认）= 试遍该通道所有可用账号；设正整数则封顶，避免上游系统性故障时
# 把所有账号都打进冷却、延迟爆炸。终端错误（如 11-128/400）仍第一次就返回，不浪费号。
MAX_ACCOUNT_FAILOVER = int(os.environ.get("BUDDY_MAX_ACCOUNT_FAILOVER", "0") or 0)


def _failover_cap() -> int:
    return MAX_ACCOUNT_FAILOVER if MAX_ACCOUNT_FAILOVER > 0 else 1_000_000

# 腾讯内容审核拦截时返回的固定话术特征（HTTP 200 + 正文是这段话）。
# 仅匹配短拒答，避免正常回答引用审查文案时被误标。
_AUDIT_PHRASE_GROUPS = (
    ("系统检测到", "敏感内容", "无法响应"),
    ("无法响应您的请求", "请检查后重新输入"),
    ("内容违规", "请检查后重新输入"),
    ("违规内容", "不能提供相关"),
)
_AUDIT_PREFIXES = (
    "系统检测到",
    "无法响应您的请求",
    "内容违规",
    "违规内容",
    "抱歉，系统检测到",
    "抱歉，无法响应",
)


def _looks_like_audit_block(text: str) -> bool:
    text = " ".join((text or "").split())
    if not text or len(text) > 240:
        return False
    if not text.startswith(_AUDIT_PREFIXES):
        return False
    return any(all(phrase in text for phrase in group) for group in _AUDIT_PHRASE_GROUPS)


# 工具停转（tool stall）检测与修复开关。
# 场景：agent 工具循环回合（请求带 tools 且历史含 role=tool），上游模型却以
# finish_reason=stop + 纯文本结束且未调用任何工具（issue #31 / #61）。
TOOL_STALL_RETRY = (
    os.environ.get("CB_GATEWAY_TOOL_STALL_RETRY", "1").strip().lower()
    not in {"0", "false", "no", "off"}
)
TOOL_STALL_FAIL_STREAM = (
    os.environ.get("CB_GATEWAY_TOOL_STALL_FAIL_STREAM", "0").strip().lower()
    in {"1", "true", "yes", "on"}
)
# Buffering a tool-loop stream to inspect it for a stall costs the client all
# of TTFB: the whole answer is generated before the first SSE byte. Default
# keeps upstream behaviour; set 0 for true streaming (stall is still logged
# and CB_GATEWAY_TOOL_STALL_FAIL_STREAM still applies).
TOOL_STALL_BUFFER_STREAM = (
    os.environ.get("CB_GATEWAY_TOOL_STALL_BUFFER_STREAM", "1").strip().lower()
    not in {"0", "false", "no", "off"}
)

_STALL_POSITIVE_MARKERS = (
    "马上继续", "继续跑", "接下来需要", "请问您接下来",
    "这就去", "马上开始", "我现在就", "这就开始", "稍等",
    "好的继续",
)
_STALL_POSITIVE_MARKERS_EN = (
    "i'll continue", "i will continue", "let me continue",
    "continuing", "got it", "one moment", "hang on", "right away",
)
_STALL_NEGATIVE_MARKERS = (
    "总结", "已完成", "结果如下", "以下是", "以上就是", "完成情况",
)
_STALL_NEGATIVE_MARKERS_EN = (
    "in summary", "to summarize", "task complete", "already done",
    "all done", "here's the result", "here is the result",
)
_STALL_SHORT_LIMIT = 400


def _request_has_tool_loop(body: dict) -> bool:
    """是否为 agent 工具循环回合：声明了 tools 且历史里存在工具结果。"""
    if not isinstance(body.get("tools"), list) or not body["tools"]:
        return False
    return any(
        isinstance(msg, dict) and msg.get("role") == "tool"
        for msg in (body.get("messages") or [])
    )


def _looks_like_stall_text(text: str) -> bool:
    """空内容或短的非总结回复视为 stall；长文本仍要像确认话术。"""
    text = (text or "").strip()
    if not text:
        return True
    collapsed = " ".join(text.split())
    lower = collapsed.lower()
    if any(marker in collapsed for marker in _STALL_NEGATIVE_MARKERS):
        return False
    if any(marker in lower for marker in _STALL_NEGATIVE_MARKERS_EN):
        return False
    if len(collapsed) <= _STALL_SHORT_LIMIT:
        return True
    return any(marker in collapsed for marker in _STALL_POSITIVE_MARKERS) or any(
        marker in lower for marker in _STALL_POSITIVE_MARKERS_EN
    )


def _is_tool_stall(body: dict, finish_reason, tool_calls: bool, text: str) -> bool:
    """判定一次上游完成是否属于工具停转（stall）。"""
    if not _request_has_tool_loop(body):
        return False
    if tool_calls:
        return False
    if (finish_reason or "stop") not in {"stop", None}:
        return False
    return _looks_like_stall_text(text)


def _is_retryable_status(status: int) -> bool:
    return status in RETRYABLE_STATUS_CODES or status in {401, 402, 403}


def _context_account_rule(status: int, detail, body: dict):
    from context_budget import is_context_rejection
    from router import estimate_prompt_tokens

    if is_context_rejection(status, detail, prompt_tokens=estimate_prompt_tokens(body)):
        return ("stop", 400, {"error": {
            "message": "The request exceeds the upstream context limit.",
            "type": "invalid_request_error", "code": "context_length_exceeded",
        }}, FAILURE_UPSTREAM_HTTP)
    return None


def _workbuddy_error_rule(status: int, detail, body: dict | None):
    from router import _classify_error

    ruled = workbuddy_outbound.account_rule(status, detail)
    if status in (429, 503) and ruled and ruled[3] == "context_length_exceeded":
        return None
    if ruled is not None:
        return ruled
    if body is not None and status != 402:
        ruled = _context_account_rule(status, detail, body)
        if ruled is not None:
            return ruled
    _, retryable = _classify_error(status, detail, channel="workbuddy")
    if not retryable:
        return "stop", status, detail, _failure_from_detail(detail, status)
    if not _is_retryable_status(status):
        # A specific account error can make even a generic HTTP 400 retryable.
        return "retry", status, detail, _failure_from_detail(detail, status)
    return None


def _apply_account_rule(account_id: int, status: int, detail, body: dict | None = None,
                        *, model_limited: bool = False, retry_after: float = 0.0):
    """Apply a request or account decision before falling back to HTTP status."""
    if model_limited:
        # The transport already recorded Retry-After. Never infer model scope
        # here from a response status or a normalized client envelope.
        return "rotate", status, detail, FAILURE_UPSTREAM_HTTP
    ruled = _workbuddy_error_rule(status, detail, body)
    if ruled is None:
        return None
    action, client_status, client_detail, failure = ruled
    if action == "expire":
        auth_manager.mark_account_failure(account_id, 401)
    elif action == "rotate":
        # A quota reset or Retry-After may delay rotation back to this account.
        reset = workbuddy_outbound.quota_reset_seconds(detail) or 0.0
        auth_manager.mark_account_failure(account_id, 429, cooldown_hint=max(reset, retry_after) or None)
    elif action == "retry":
        auth_manager.mark_account_failure(account_id, client_status)
    return action, client_status, client_detail, failure


def _remember_model_limit(channel: str, account: dict, model: str,
                          detail: dict, response: httpx.Response) -> dict:
    floor = workbuddy_outbound.retry_after_seconds(response.headers.get("Retry-After"))
    reset = workbuddy_outbound.quota_reset_seconds(detail) or 0.0
    auth_manager.mark_model_rate_limit(channel, account["id"], model, max(floor, reset))
    # SSE failover reads the status from the nested object. Preserve the
    # Tencent envelope (including code and message) as well.
    error = detail.get("error")
    error = error if isinstance(error, dict) else {}
    return {**detail, "error": {"message": detail.get("msg") or detail.get("message"),
                                **error, "status": 429}}


def _model_cooldown_detail(remaining: float) -> dict:
    seconds = math.ceil(remaining)
    return {"error": {"status": 429, "type": "rate_limit_error", "code": "model_cooldown",
                      "message": f"Upstream model is cooling down. Retry in {seconds} seconds."}}


async def _pick_for_model(tried_ids: set[int], channel: str, model: str):
    blocked = auth_manager.model_cooldowns(channel, model)
    pinned = auth_manager.pinned_for(channel)
    if pinned is not None:
        aid = int(pinned["id"])
        blocked = {aid: blocked[aid]} if aid in blocked and aid not in tried_ids else {}
    account = await auth_manager.pick_account_with_fallback(tried_ids | blocked.keys(), provider=channel)
    return account, min(blocked.values(), default=0.0)


# Private collector result tags, never part of a public error envelope.
_LOCAL_MODEL_COOLDOWN = object()
_UPSTREAM_MODEL_LIMIT = object()


class _ModelCoolingDown(Exception):
    def __init__(self, remaining: float):
        self.detail = _model_cooldown_detail(remaining)


@asynccontextmanager
async def _model_slot(channel: str, account: dict, model: str | None):
    async with rate_limiter.account_slot(account):
        if model:
            # A different request may observe a 429 while this one waits for the
            # existing per-account slot. Recheck before sending anything upstream.
            remaining = auth_manager.model_cooldown_remaining(channel, account["id"], model)
            if remaining:
                raise _ModelCoolingDown(remaining)
        yield


def _format_httpx_error(exc: BaseException) -> str:
    name = type(exc).__name__
    text = str(exc).strip()
    return f"{name}: {text}" if text else name


def _classify_http_status(status: int, raw: bytes) -> tuple[str, str]:
    body = raw.decode("utf-8", "replace").strip()
    if body:
        return FAILURE_UPSTREAM_HTTP, body[:500]
    return FAILURE_UPSTREAM_HTTP, f"upstream HTTP {status}, empty body"


def _classify_stream_eof(observer: "_ChatStreamObserver", message: str) -> str:
    if observer.parser_error or observer.malformed_data_event:
        return FAILURE_PARSE_ERROR
    if observer.upstream_error:
        return FAILURE_UPSTREAM_HTTP
    text = (message or "").lower()
    if "malformed sse" in text or "invalid" in text or "incomplete json" in text:
        return FAILURE_PARSE_ERROR
    return FAILURE_INCOMPLETE_STREAM


def _failure_from_detail(detail, status: int) -> str:
    if isinstance(detail, dict):
        error = detail.get("error") if isinstance(detail.get("error"), dict) else detail
        if isinstance(error, dict):
            code = error.get("code")
            if isinstance(code, str) and code in FAILURE_CLASSES:
                return str(code)
    if status in RETRYABLE_STATUS_CODES or status >= 500:
        return FAILURE_UPSTREAM_HTTP
    return FAILURE_UPSTREAM_HTTP


def _failure_log_message(failure: str, message: str) -> str:
    text = (message or "").strip()
    prefix = f"[{failure}] "
    if text.startswith(prefix):
        return text[:500]
    return (prefix + text)[:500]


def _error_payload(message: str, failure: str, status: int | None = None) -> dict:
    error = {
        "message": (message or "")[:500],
        "type": "upstream_error",
        "code": failure,
    }
    if status is not None:
        error["status"] = status
    return {"error": error}


async def _retry_delay(attempt: int):
    await asyncio.sleep(min(2.0, 0.25 * (2 ** attempt)))

PASSTHROUGH_BODY_KEYS = {
    "model", "messages", "tools", "tool_choice", "temperature",
    "max_tokens", "max_completion_tokens", "top_p", "stream",
    "stream_options", "stop", "presence_penalty", "frequency_penalty",
    "n", "response_format", "seed", "user", "reasoning_effort",
    "verbosity", "reasoning_summary",
}

_REASONING_DEFAULT_MODEL_IDS = frozenset({
    "deepseek-v4-pro",
    "deepseek-v4-flash",
})
_DEFAULT_REASONING_EFFORT = "high"
_VALID_REASONING_DEFAULTS = frozenset({"low", "high", "max"})
_BACKEND_ROLE_ALIASES = {
    "developer": "system",
}

DEFAULT_MODELS = [
    {"id": "glm-5.2", "name": "GLM-5.2"},
    {"id": "glm-5.1", "name": "GLM-5.1"},
    {"id": "glm-5v-turbo", "name": "GLM-5V Turbo"},
    {"id": "kimi-k2.7", "name": "Kimi K2.7"},
    {"id": "kimi-k2.6", "name": "Kimi K2.6"},
    {"id": "kimi-k2.5", "name": "Kimi K2.5"},
    {"id": "deepseek-v4-pro", "name": "DeepSeek V4 Pro"},
    {"id": "deepseek-v4-flash", "name": "DeepSeek V4 Flash"},
    {"id": "minimax-m3-pay", "name": "MiniMax M3"},
    {"id": "hy3-preview-agent", "name": "HY3 Preview Agent"},
    {"id": "auto", "name": "Auto (auto routing)"},
]

# Built-in model aliases: alias_id -> backend_model_id
# Extended by user-defined aliases from database settings "model_aliases".
_BUILTIN_ALIASES = {
    # GPT-5.x 系列 → 映射到后端可用模型
    "gpt-5.5": "glm-5.2",
    "gpt-5.5-mini": "glm-5.1",
    "gpt-5.4": "glm-5.2",
    "gpt-5.4-mini": "glm-5.1",
    "gpt-5.4-codex": "glm-5.2",
    "gpt-5.1": "glm-5.2",
    "gpt-5.1-codex": "glm-5.2",
    # Codex automatic approval review uses its own model id.
    "gpt-5.6-luna": "deepseek-v4-flash",
    "gpt-5": "glm-5.2",
    "gpt-5-mini": "glm-5.1",
    # GPT-4.x 系列
    "gpt-4o": "glm-5.2",
    "gpt-4o-mini": "glm-5.1",
    "gpt-4-turbo": "glm-5.2",
    "gpt-4": "glm-5.2",
    "gpt-4.1": "glm-5.2",
    "gpt-4.1-mini": "glm-5.1",
    "gpt-3.5-turbo": "glm-5.1",
    # o 系列推理模型
    "o3": "deepseek-v4-pro",
    "o3-mini": "deepseek-v4-flash",
    "o4-mini": "deepseek-v4-pro",
    "o1": "deepseek-v4-pro",
    "o1-mini": "deepseek-v4-flash",
    # Claude 系列
    "claude-3.5-sonnet": "deepseek-v4-pro",
    "claude-3-haiku": "deepseek-v4-flash",
    "claude-sonnet-4": "deepseek-v4-pro",
    "claude-opus-4": "deepseek-v4-pro",
    # DeepSeek
    "deepseek-chat": "deepseek-v4-pro",
    "deepseek-coder": "deepseek-v4-pro",
    "deepseek-r1": "deepseek-v4-pro",
    # Moonshot
    "moonshot-v1-128k": "kimi-k2.7",
    "moonshot-v1-32k": "kimi-k2.6",
}


def resolve_model_alias(model: str) -> str:
    """Resolve a WorkBuddy alias to its real backend model ID."""
    import aliases

    return aliases.resolve("workbuddy", model)


def _configured_reasoning_default(model: str) -> str | None:
    """Return the configured reasoning default for supported DeepSeek V4 models."""
    if model not in _REASONING_DEFAULT_MODEL_IDS:
        return None
    value = os.environ.get(
        "CB_GATEWAY_DEFAULT_REASONING_EFFORT",
        _DEFAULT_REASONING_EFFORT,
    ).strip().lower()
    return value if value in _VALID_REASONING_DEFAULTS else None


# 上游要求第一条消息必须是 system，否则 11128 first message is not system prompt。
# CB_GATEWAY_SYSTEM_PROMPT 可覆盖文案；off/none/false/0 关闭注入。
_DEFAULT_SYSTEM_PROMPT = "You are a helpful assistant."
_SYSTEM_PROMPT_DISABLED = {"off", "none", "false", "0", ""}


def _fallback_system_prompt() -> str:
    value = os.environ.get("CB_GATEWAY_SYSTEM_PROMPT")
    if value is None:
        return _DEFAULT_SYSTEM_PROMPT
    value = value.strip()
    return "" if value.lower() in _SYSTEM_PROMPT_DISABLED else value


# 上游 11128 只扫描 system 角色里的竞品 CLI 指纹（Claude Code / DeepSeek Harness /
# Anthropic 等）。把客户端真实 system 指令搬到第一条 user 前面（包进
# <client_instructions>），system 只保留一句无指纹的兜底，即可绕过渠道特征检测，
# 且对任意未来出现的竞品名都免疫（无需维护词表）。来源参考：wnddd839/buddy-proxy。
_CANONICAL_UPSTREAM_SYSTEM = "You are a helpful coding assistant."


def _content_to_text(content):
    """字符串原样返回；结构化 content 压成纯文本；其余 fmt 成字符串。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                if part.get("type") == "text" and isinstance(part.get("text"), str):
                    parts.append(part["text"])
            elif isinstance(part, str):
                parts.append(part)
        if len(parts) == len(content):
            return "\n".join(parts)
        # 含非文本块（图片等）时无法安全折叠，返回原始 content 让调用方决定
        return content
    return "" if content is None else str(content)


def _fold_client_instructions_into_user(messages, instructions):
    """把客户端指令（instructions，纯文本）塞进第一条 user 消息前面。

    返回新的 messages 列表。若没有任何 user 消息，则在最前面补一条纯 user。
    instructions 为空时原样返回 messages。
    """
    if not instructions:
        return messages
    wrapped = "<client_instructions>\n" + instructions.strip() + "\n</client_instructions>"
    for i, message in enumerate(messages):
        if not isinstance(message, dict):
            continue
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            messages[i] = {**message, "content": wrapped + "\n\n" + content}
            return messages
        if isinstance(content, list):
            messages[i] = {**message, "content": [{"type": "text", "text": wrapped}, *content]}
            return messages
        # 非字符串/列表的 user content（极少见）跳过这一条继续找
    return [{"role": "user", "content": wrapped}, *messages]


def _relocate_system_fingerprints(messages):
    """将 system 角色里的客户端指令搬到 user，system 只留无指纹兜底句。

    - 收集所有 system 文本（去空白后非空）拼成 instructions。
    - system 角色统一替换为一句无指纹的 _CANONICAL_UPSTREAM_SYSTEM。
    - instructions 折叠进第一条 user（_fold_client_instructions_into_user）。
    - 若原本就没有 system，则不动（保留 _ensure_leading_system_message 的兜底逻辑）。
    """
    if not isinstance(messages, list) or not messages:
        return messages
    had_system = any(
        isinstance(m, dict) and m.get("role") == "system" for m in messages
    )
    if not had_system:
        return messages
    pieces = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        if message.get("role") != "system":
            continue
        text = _content_to_text(message.get("content"))
        if isinstance(text, str):
            text = text.strip()
            if text and text != "<nil>":
                pieces.append(text)
    instructions = "\n\n".join(pieces)
    out = []
    for message in messages:
        if isinstance(message, dict) and message.get("role") == "system":
            continue
        out.append(message)
    out = _fold_client_instructions_into_user(out, instructions)
    return [{"role": "system", "content": _CANONICAL_UPSTREAM_SYSTEM}, *out]


def _ensure_leading_system_message(messages):
    if not isinstance(messages, list) or not messages:
        return messages
    first = messages[0]
    if isinstance(first, dict) and first.get("role") == "system":
        return messages
    prompt = _fallback_system_prompt()
    if not prompt:
        return messages
    return [{"role": "system", "content": prompt}, *messages]


def build_backend_body(payload: dict) -> dict:
    reasoning_control = resolve_reasoning_control(payload)
    body = {k: payload[k] for k in PASSTHROUGH_BODY_KEYS if k in payload}
    messages = body.get("messages")
    if isinstance(messages, list):
        body["messages"] = [
            {
                **message,
                "role": _BACKEND_ROLE_ALIASES.get(message.get("role"), message.get("role")),
            }
            if isinstance(message, dict) and message.get("role") in _BACKEND_ROLE_ALIASES
            else message
            for message in messages
        ]
        # 角色归一化之后，先把客户端 system 里的指纹指令搬到 user（仅当客户端
        # 自带 system 时才动；若客户端没给 system，这里不动，留给下面的兜底补）
        body["messages"] = _relocate_system_fingerprints(body["messages"])
        # 再补兜底 system，避免 developer 被映射成 system 时重复插入
        body["messages"] = _ensure_leading_system_message(body["messages"])
    # Resolve model alias before forwarding
    raw_model = body.get("model", "auto")
    body["model"] = resolve_model_alias(raw_model)
    body.pop("reasoning_effort", None)
    if reasoning_control.mode == "default":
        default_reasoning = _configured_reasoning_default(body["model"])
        if default_reasoning:
            body["reasoning_effort"] = default_reasoning
    else:
        if body["model"] in _REASONING_DEFAULT_MODEL_IDS:
            reasoning_effort = workbuddy_reasoning_effort(reasoning_control)
        else:
            reasoning_effort = chat_reasoning_effort(reasoning_control)
        if reasoning_effort:
            body["reasoning_effort"] = reasoning_effort
    body["stream"] = True
    if "stream_options" not in body:
        body["stream_options"] = {"include_usage": True}
    workbuddy_outbound.prepare(body)
    return body


def get_all_aliases() -> dict:
    """Return merged WorkBuddy aliases (built-in + user-defined)."""
    import aliases

    return aliases.merged_map("workbuddy")


def _safe_err(raw: bytes, status: int) -> dict:
    failure, fallback = _classify_http_status(status, raw)
    try:
        detail = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return _error_payload(fallback, failure, status)
    if not isinstance(detail, dict):
        return _error_payload(fallback, failure, status)
    error = detail.get("error")
    if isinstance(error, dict):
        merged = dict(error)
        if status in (429, 503) and merged.get("code") == "context_length_exceeded":
            merged["code"] = failure
        merged.setdefault("type", "upstream_error")
        merged.setdefault("code", failure)
        if not str(merged.get("message") or "").strip():
            merged["message"] = fallback
        return {**detail, "error": merged}
    if not raw.strip():
        return _error_payload(fallback, failure, status)
    return detail


def _err_sse_event(raw: bytes, status: int, failure: str | None = None) -> bytes:
    msg = raw.decode("utf-8", "replace")[:500]
    payload = json.dumps({
        "error": {
            "message": msg,
            "type": "upstream_error",
            "code": failure or str(status),
            "status": status,
        }
    })
    event = f"data: {payload}\n\ndata: [DONE]\n\n"
    return event.encode("utf-8")


def _wire_http_statuses(obj) -> tuple[int, ...]:
    from router import _error_fields, _http_error_status

    if not isinstance(obj, dict):
        return ()
    error = _error_fields(obj)
    candidates = (
        error.get("status"), error.get("status_code"), obj.get("status"), obj.get("status_code"),
        error.get("statusCode"), obj.get("statusCode"), error.get("code"), obj.get("code"),
    )
    return tuple(status for candidate in candidates if (status := _http_error_status(candidate)) is not None)


def _has_wire_status_field(obj) -> bool:
    return isinstance(obj, dict) and any(
        any(key in node for key in ("status", "status_code", "statusCode"))
        for node in (obj, obj.get("error")) if isinstance(node, dict)
    )


def _wire_status(obj, statuses: tuple[int, ...] | None = None) -> int:
    from router import _classify_error

    statuses = _wire_http_statuses(obj) if statuses is None else statuses
    # Preserve response precedence without discarding conflicts for the policy below.
    status = next((value for value in statuses if value in (429, 503)), statuses[0] if statuses else None)
    if status is None and not _has_wire_status_field(obj) and workbuddy_outbound.has_model_rate_limit_signature(obj):
        return 429
    # A Tencent rotation envelope is an account condition rather than an
    # invalid request, even when the SSE payload carries a generic 400.
    if status == 400 and _is_tencent_rotation(obj):
        return 502
    return _classify_error(status, obj, channel="workbuddy")[0]


def _statuses_allow_model_limit(obj, statuses: tuple[int, ...]) -> bool:
    return all(value == 429 for value in statuses) if statuses else not _has_wire_status_field(obj)


def _wire_error_policy(obj) -> tuple[int, bool]:
    """Return the response status and whether the raw SSE permits model-only backoff."""
    statuses = _wire_http_statuses(obj)
    status = _wire_status(obj, statuses)
    return status, _statuses_allow_model_limit(obj, statuses) and workbuddy_outbound.is_model_rate_limit(status, obj)


def _http_model_limit_policy(response: httpx.Response, detail: dict) -> tuple[bool, float]:
    """Return model scope or a Retry-After floor for the conflicting HTTP reply."""
    if not workbuddy_outbound.is_model_rate_limit(response.status_code, detail):
        return False, 0.0
    if _statuses_allow_model_limit(detail, _wire_http_statuses(detail)):
        return True, 0.0
    return False, workbuddy_outbound.retry_after_seconds(response.headers.get("Retry-After"))


def _is_tencent_rotation(detail) -> bool:
    ruled = workbuddy_outbound.account_rule(502, detail)
    return ruled is not None and ruled[0] == "rotate"


def _with_sse_status(detail: dict, status: int) -> dict:
    error = detail.get("error")
    if not isinstance(error, dict):
        error = detail if error is None else {"message": error}
    return {**detail, "error": {**error, "status": status}}


def _wire_error(obj):
    # WorkBuddy sometimes sends a bare Tencent envelope instead of SSE.
    if isinstance(obj, dict) and not obj.get("choices"):
        if obj.get("message") or obj.get("msg"):
            from context_budget import is_context_rejection
            if is_context_rejection(200, obj, prompt_tokens=0):
                return True
        return (
            obj.get("error") is not None
            or any(obj.get(key) not in (None, 0, "0", "") for key in ("code", "errCode", "error_code"))
            or _wire_http_statuses(obj)
            or (obj.get("type") and _wire_status(obj) != 502)
        )
    return False


async def _response_bytes(response):
    # Sniff only the first non-empty bytes, never a continuation of SSE.
    raw = bytearray()
    sse = False
    async for chunk in response.aiter_bytes():
        if not raw and chunk.strip():
            sse = sse or not chunk.lstrip().startswith(b"{")
        if sse:
            yield chunk
        elif raw or chunk.strip():
            raw.extend(chunk)
            if len(raw) > _MAX_SSE_EVENT_BYTES:
                yield bytes(raw)
                return
    if raw:
        try:
            yield _json_sse_event(json.loads(raw))
        except ValueError:
            yield bytes(raw)


async def _response_lines(response):
    if not hasattr(response, "aiter_bytes"):
        async for line in response.aiter_lines():
            yield line
        return
    decoder = _SSEEventDecoder()
    async for chunk in _response_bytes(response):
        for data in decoder.feed(chunk):
            yield "data: " + data.decode("utf-8", "replace")
    for data in decoder.finish():
        yield "data: " + data.decode("utf-8", "replace")


def _json_sse_event(payload: dict) -> bytes:
    return ("data: " + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8")


def _has_terminal_choice(payload: dict) -> bool:
    choices = payload.get("choices")
    if not isinstance(choices, list):
        return False
    return any(
        isinstance(choice, dict) and bool(choice.get("finish_reason"))
        for choice in choices
    )


_MAX_SSE_EVENT_BYTES = 8 * 1024 * 1024
# Leave one chunk and ample byte headroom for the router to see the first output.
_MAX_SSE_PRELUDE_EVENTS = 7
_MAX_SSE_PRELUDE_BYTES = 256 * 1024


class _ChatStreamObserver:
    """Track completion state while Chat Completions SSE is normalized."""

    def __init__(
        self,
        fallback_model: str,
        expected_choices: int = 1,
        *,
        collect_full_content: bool = True,
    ):
        self.fallback_model = fallback_model
        if not isinstance(expected_choices, int) or isinstance(expected_choices, bool):
            expected_choices = 1
        self.expected_choice_indices = set(range(expected_choices if 1 <= expected_choices <= 128 else 1))
        self.collect_full_content = collect_full_content
        self.seen_done = False
        self.saw_chat_chunk = False
        self.upstream_error = False
        self.upstream_error_event: dict | None = None
        self.finish_reasons: dict[int, str | None] = {}
        self.closed_choices: set[int] = set()
        self.content_choices: set[int] = set()
        self.reasoning_choices: set[int] = set()
        self.tool_call_choices: set[int] = set()
        self.tool_calls: dict[tuple[int, int], dict] = {}
        self.malformed_data_event = False
        self.parser_error: str | None = None
        self.usage: dict = {}
        self.content_parts: list[str] = []
        self.content_chars = 0
        self.content_truncated = False
        self.last_event_mutated = False
        self.metadata: dict = {}

    def observe_event(self, data: bytes) -> dict | None:
        self.last_event_mutated = False
        if data.strip() == b"[DONE]":
            self.seen_done = True
            return None
        if self.seen_done:
            self.parser_error = "The upstream sent data after the [DONE] event."
            return None
        try:
            obj = json.loads(data)
        except (json.JSONDecodeError, UnicodeDecodeError):
            self.malformed_data_event = True
            return None
        if not isinstance(obj, dict):
            self.malformed_data_event = True
            return None

        if _wire_error(obj):
            self.upstream_error = True
            self.upstream_error_event = obj
            return None

        choices = obj.get("choices")
        is_chat_chunk = obj.get("object") == "chat.completion.chunk" or "choices" in obj
        if is_chat_chunk and not isinstance(choices, list):
            self.parser_error = "The upstream Chat Completions chunk had an invalid choices field."
            return None
        if is_chat_chunk:
            self.saw_chat_chunk = True
            for key in ("id", "created", "model", "system_fingerprint", "service_tier"):
                if key in obj:
                    self.metadata[key] = obj[key]

        event_usage = obj.get("usage")
        if event_usage is not None and not isinstance(event_usage, dict):
            self.parser_error = "The upstream Chat Completions chunk had invalid usage data."
            return None
        if isinstance(event_usage, dict):
            self.usage.update(event_usage)
        if not is_chat_chunk:
            self.parser_error = "The upstream SSE event was not a Chat Completions chunk."
            return None

        mutated = False
        validated_choices: list[tuple[int, dict, str | None]] = []
        event_choice_indices: set[int] = set()
        for choice in choices:
            if not isinstance(choice, dict):
                self.parser_error = "The upstream Chat Completions chunk contained an invalid choice."
                return None
            index = choice.get("index", 0)
            if not isinstance(index, int) or isinstance(index, bool):
                self.parser_error = "The upstream Chat Completions choice had an invalid index."
                return None
            if index not in self.expected_choice_indices:
                self.parser_error = "The upstream Chat Completions choice index was not requested."
                return None
            if index in event_choice_indices:
                self.parser_error = "The upstream Chat Completions chunk repeated a choice index."
                return None
            event_choice_indices.add(index)
            if index in self.closed_choices:
                self.parser_error = "The upstream sent another delta after a choice had finished."
                return None
            reason = choice.get("finish_reason")
            if reason == "":
                reason = None
                choice["finish_reason"] = None
                mutated = True
            elif reason is not None and not isinstance(reason, str):
                self.parser_error = "The upstream Chat Completions choice had an invalid finish reason."
                return None
            delta = choice.get("delta")
            if not isinstance(delta, dict):
                self.parser_error = "The upstream Chat Completions choice had an invalid delta."
                return None
            for content_field in ("content", "reasoning_content"):
                content = delta.get(content_field)
                if content is not None and not isinstance(content, str):
                    self.parser_error = (
                        f"The upstream Chat Completions choice had invalid {content_field}."
                    )
                    return None
            tool_deltas = delta.get("tool_calls")
            if tool_deltas is not None and not isinstance(tool_deltas, list):
                self.parser_error = "The upstream Chat Completions choice had invalid tool calls."
                return None
            if isinstance(tool_deltas, list):
                for position, tool_delta in enumerate(tool_deltas):
                    if not isinstance(tool_delta, dict):
                        self.parser_error = "The upstream tool call stream contained an invalid delta."
                        return None
                    tool_index = tool_delta.get("index", position)
                    if (
                        not isinstance(tool_index, int)
                        or isinstance(tool_index, bool)
                        or tool_index < 0
                    ):
                        self.parser_error = "The upstream tool call stream had an invalid index."
                        return None
                    call_id = tool_delta.get("id")
                    if call_id == "":
                        tool_delta.pop("id", None)
                        call_id = None
                        mutated = True
                    if call_id is not None and not isinstance(call_id, str):
                        self.parser_error = "The upstream tool call stream had an invalid call id."
                        return None
                    call_type = tool_delta.get("type")
                    if call_type == "":
                        tool_delta.pop("type", None)
                        call_type = None
                        mutated = True
                    if call_type is not None and call_type != "function":
                        self.parser_error = "The upstream tool call stream had an invalid call type."
                        return None
                    function = tool_delta.get("function")
                    if function is not None and not isinstance(function, dict):
                        self.parser_error = "The upstream tool call stream had an invalid function."
                        return None
                    if isinstance(function, dict):
                        name = function.get("name")
                        if name == "":
                            function.pop("name", None)
                            name = None
                            mutated = True
                        elif name is not None and not isinstance(name, str):
                            self.parser_error = "The upstream tool call stream had an invalid function name."
                            return None
                        arguments = function.get("arguments")
                        if arguments is not None and not isinstance(arguments, str):
                            self.parser_error = "The upstream tool call stream had invalid arguments."
                            return None
            validated_choices.append((index, delta, reason))

        for index, delta, reason in validated_choices:
            self.finish_reasons.setdefault(index, None)
            if reason:
                self.finish_reasons[index] = reason
                self.closed_choices.add(index)
            content = delta.get("content")
            if content:
                self.content_choices.add(index)
                if self.collect_full_content:
                    self.content_parts.append(content)
                elif not self.content_truncated:
                    self.content_chars += len(content)
                    if self.content_chars <= 300:
                        self.content_parts.append(content)
                    else:
                        combined = "".join(self.content_parts) + content
                        collapsed = " ".join(combined.split())
                        if len(collapsed) > 240:
                            self.content_truncated = True
                            self.content_parts.clear()
                        else:
                            if collapsed and combined[-1].isspace():
                                collapsed += " "
                            self.content_parts = [collapsed] if collapsed else []
                            self.content_chars = len(collapsed)
            if delta.get("reasoning_content"):
                self.reasoning_choices.add(index)
            tool_deltas = delta.get("tool_calls")
            if tool_deltas is None:
                continue
            if tool_deltas:
                self.tool_call_choices.add(index)
            for position, tool_delta in enumerate(tool_deltas):
                tool_index = tool_delta.get("index", position)
                state = self.tool_calls.setdefault(
                    (index, tool_index),
                    {"id": None, "name": None, "arguments_parts": []},
                )
                call_id = tool_delta.get("id")
                if call_id:
                    if state["id"] not in (None, call_id):
                        self.parser_error = "The upstream tool call stream changed a call id."
                        return None
                    state["id"] = call_id
                function = tool_delta.get("function")
                if function is None:
                    continue
                name = function.get("name")
                if name:
                    if state["name"] not in (None, name):
                        self.parser_error = "The upstream tool call stream changed a function name."
                        return None
                    state["name"] = name
                arguments = function.get("arguments")
                if arguments is None:
                    continue
                if arguments:
                    state["arguments_parts"].append(arguments)
        self.last_event_mutated = mutated
        return obj

    def missing_finish_choices(self) -> list[int]:
        return sorted(index for index, reason in self.finish_reasons.items() if not reason)

    def eof_error(self) -> str | None:
        if self.parser_error:
            return self.parser_error
        if self.malformed_data_event:
            return "The upstream stream ended with a malformed SSE JSON event."
        if self.upstream_error:
            return "The upstream returned an error event in an HTTP 200 stream."
        if not self.saw_chat_chunk:
            return "The upstream stream ended without a Chat Completions chunk."
        missing_choices = self.expected_choice_indices.difference(self.finish_reasons)
        if missing_choices:
            return "The upstream stream ended before all requested choices were received."
        for choice_index, reason in self.finish_reasons.items():
            if reason == "tool_calls" and choice_index not in self.tool_call_choices:
                return "The upstream ended with tool_calls but did not provide a tool call."
            if choice_index in self.tool_call_choices and reason not in {
                None,
                "tool_calls",
                "length",
                "content_filter",
            }:
                return "The upstream tool call stream ended with an inconsistent finish reason."
            if not reason and choice_index not in self.tool_call_choices:
                return "The upstream stream ended before the choice received a finish reason."
        for choice_index in self.tool_call_choices:
            calls = [
                state
                for (current_choice, _), state in self.tool_calls.items()
                if current_choice == choice_index
            ]
            if not calls:
                return "The upstream tool call stream ended before the tool call was identified."
            for state in calls:
                if self.finish_reasons.get(choice_index) in {"length", "content_filter"}:
                    continue
                if not state["id"] or not state["name"]:
                    return "The upstream tool call stream ended before the tool call was complete."
                try:
                    arguments = json.loads("".join(state["arguments_parts"]))
                except (json.JSONDecodeError, RecursionError, TypeError):
                    return "The upstream tool call stream ended with incomplete JSON arguments."
                if not isinstance(arguments, dict):
                    return "The upstream tool call arguments were not a JSON object."
        for choice_index, reason in self.finish_reasons.items():
            if (
                reason not in {"length", "content_filter"}
                and choice_index not in self.content_choices
                and choice_index not in self.reasoning_choices
                and choice_index not in self.tool_call_choices
            ):
                return "The upstream choice ended without content, reasoning, or a tool call."
        return None

    def terminal_event(self, choice_indices: list[int]) -> bytes:
        payload = {
            "id": self.metadata.get("id") or "chatcmpl-" + os.urandom(12).hex(),
            "object": "chat.completion.chunk",
            "created": self.metadata.get("created") or int(time.time()),
            "model": self.metadata.get("model") or self.fallback_model,
            "choices": [
                {
                    "index": index,
                    "delta": {},
                    "finish_reason": "tool_calls" if index in self.tool_call_choices else "stop",
                }
                for index in choice_indices
            ],
        }
        for key in ("system_fingerprint", "service_tier"):
            if key in self.metadata:
                payload[key] = self.metadata[key]
        return _json_sse_event(payload)


class _SSEEventDecoder:
    """Decode complete SSE data fields from arbitrary byte chunks."""

    def __init__(self):
        self.parser_error: str | None = None
        self._buffer = bytearray()
        self._pos = 0
        self._data_lines: list[bytes] = []
        self._event_bytes = 0

    def feed(self, chunk: bytes) -> list[bytes]:
        if self.parser_error:
            return []
        buf = self._buffer
        if chunk:
            buf.extend(chunk)
        events: list[bytes] = []
        pos = self._pos
        if buf.find(b"\r", pos) == -1:
            # Fast path for pure-LF streams (no CR anywhere in buffer): single-copy
            # data extraction without per-line method calls or CR scans.
            data_lines = self._data_lines
            while True:
                lf = buf.find(b"\n", pos)
                if lf == -1:
                    break
                if lf - pos > _MAX_SSE_EVENT_BYTES:
                    self._fail("The upstream SSE line exceeded the 8 MiB limit.")
                    return events
                if lf == pos:
                    if data_lines:
                        events.append(data_lines[0] if len(data_lines) == 1 else b"\n".join(data_lines))
                        data_lines.clear()
                        self._event_bytes = 0
                elif buf.startswith(b"data:", pos, lf):
                    start = pos + 6 if (pos + 5 < lf and buf[pos + 5] == 0x20) else pos + 5
                    self._event_bytes += (lf - start) + 1
                    if self._event_bytes > _MAX_SSE_EVENT_BYTES:
                        self._fail("The upstream SSE event exceeded the 8 MiB limit.")
                        return events
                    data_lines.append(bytes(buf[start:lf]))
                pos = lf + 1
            self._pos = pos
        else:
            while True:
                line = self._take_line()
                if line is None:
                    break
                event = self._consume_line(line)
                if event is not None:
                    events.append(event)
                if self.parser_error:
                    break
        if self._pos:
            if self._pos >= len(buf):
                buf.clear()
            else:
                del buf[:self._pos]
            self._pos = 0
        if not self.parser_error and len(buf) > _MAX_SSE_EVENT_BYTES:
            self._fail("The upstream SSE line exceeded the 8 MiB limit.")
        return events

    def finish(self) -> list[bytes]:
        if self.parser_error:
            return []
        events: list[bytes] = []
        while True:
            line = self._take_line(final=True)
            if line is None:
                break
            event = self._consume_line(line)
            if event is not None:
                events.append(event)
            if self.parser_error:
                return events
        if self._pos:
            if self._pos >= len(self._buffer):
                self._buffer.clear()
            else:
                del self._buffer[:self._pos]
            self._pos = 0
        if self._data_lines:
            events.append(b"\n".join(self._data_lines))
            self._data_lines = []
            self._event_bytes = 0
        return events

    def _take_line(self, *, final: bool = False) -> bytes | None:
        buf = self._buffer
        pos = self._pos
        n = len(buf)
        if pos >= n:
            return None
        lf = buf.find(b"\n", pos)
        if lf != -1:
            cr = buf.find(b"\r", pos, lf)
            if cr != -1:
                line = bytes(buf[pos:cr])
                self._pos = lf + 1 if cr + 1 == lf else cr + 1
                return line
            line = bytes(buf[pos:lf])
            self._pos = lf + 1
            return line
        cr = buf.find(b"\r", pos)
        if cr != -1:
            if cr + 1 == n and not final:
                return None
            line = bytes(buf[pos:cr])
            self._pos = cr + 1
            return line
        if final:
            line = bytes(buf[pos:])
            self._pos = n
            return line
        return None

    def _consume_line(self, line: bytes) -> bytes | None:
        if len(line) > _MAX_SSE_EVENT_BYTES:
            self._fail("The upstream SSE line exceeded the 8 MiB limit.")
            return None
        if not line:
            if not self._data_lines:
                return None
            event = self._data_lines[0] if len(self._data_lines) == 1 else b"\n".join(self._data_lines)
            self._data_lines.clear()
            self._event_bytes = 0
            return event
        if not line.startswith(b"data:"):
            return None
        data = line[6:] if len(line) > 5 and line[5] == 0x20 else line[5:]
        self._event_bytes += len(data) + 1
        if self._event_bytes > _MAX_SSE_EVENT_BYTES:
            self._fail("The upstream SSE event exceeded the 8 MiB limit.")
            return None
        self._data_lines.append(data)
        return None

    def _fail(self, message: str) -> None:
        self.parser_error = message
        self._buffer.clear()
        self._pos = 0
        self._data_lines = []
        self._event_bytes = 0


def _log_request(api_key_info, account, model_name, stream,
                  prompt_t, completion_t, total_t, credit,
                  finish_reason, status_code, error_msg, t0,
                  increment_usage: bool = True, backend_model: Optional[str] = None):
    elapsed_ms = int((time.time() - t0) * 1000)
    log_data = {
        "api_key_id": api_key_info["id"] if api_key_info else None,
        "api_key_name": api_key_info["name"] if api_key_info else None,
        "account_id": account["id"] if account else None,
        "account_name": account.get("name") if account else None,
        "provider": (account.get("provider") if account else None)
        or (api_key_info.get("_bind_channel") if api_key_info else None)
        or "workbuddy",
        "model": model_name,
        "resolved_model": (
            backend_model
            or (api_key_info.get("_resolved_model") if isinstance(api_key_info, dict) else None)
            or model_name
        ),
        "stream": 1 if stream else 0,
        "prompt_tokens": prompt_t,
        "completion_tokens": completion_t,
        "total_tokens": total_t,
        "credit": credit,
        "finish_reason": finish_reason,
        "duration_ms": elapsed_ms,
        "status_code": status_code,
        "error_msg": error_msg,
        "increment_usage": increment_usage,
    }
    try:
        db.record_request(log_data)
    except Exception:
        pass


def _sse_from_chat_completion(result: dict) -> list[bytes]:
    choice = (result.get("choices") or [{}])[0]
    message = choice.get("message") or {}
    model = result.get("model") or "auto"
    cid = result.get("id") or ("chatcmpl-" + os.urandom(12).hex())
    created = result.get("created") or int(time.time())
    finish = choice.get("finish_reason") or "stop"
    delta: dict = {"role": "assistant"}
    if message.get("content"):
        delta["content"] = message["content"]
    if message.get("reasoning_content"):
        delta["reasoning_content"] = message["reasoning_content"]
    tool_calls = message.get("tool_calls") or []
    if tool_calls:
        delta["tool_calls"] = [
            {
                "index": index,
                "id": item.get("id"),
                "type": item.get("type") or "function",
                "function": item.get("function") or {},
            }
            for index, item in enumerate(tool_calls)
            if isinstance(item, dict)
        ]
    chunks = [
        {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
        },
        {
            "id": cid,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
            "usage": result.get("usage") or {},
        },
    ]
    return [_json_sse_event(item) for item in chunks] + [b"data: [DONE]\n\n"]


async def _json_chat_with_stall_retry(
    body: dict,
    api_key_info: Optional[dict],
    model_name: str,
    provider: str = "workbuddy",
) -> tuple:
    tried_ids: set[int] = set()
    last_error = None
    conversation_id = (
        api_key_info.get("_conversation_id") if isinstance(api_key_info, dict) else ""
    )

    attempt = 0
    while attempt < _failover_cap():
        account, remaining = await _pick_for_model(tried_ids, provider, body["model"])
        if not account:
            if remaining and last_error is None:
                last_error = ("error", (429, _model_cooldown_detail(remaining)))
            break
        if account["id"] in tried_ids:
            # The picker is supposed to honour `tried_ids`; if it hands back an
            # account we already burned, there is nothing left to try and
            # retrying it would spin until the failover cap.
            break

        tried_ids.add(account["id"])
        headers = await auth_manager.get_valid_headers(account)
        if headers and conversation_id:
            headers["X-Conversation-ID"] = conversation_id
        if not headers:
            auth_manager.mark_account_failure(account["id"], 401)
            attempt += 1
            continue

        url = f"{auth_manager.backend_url(account)}/v2/chat/completions"
        t0 = time.time()
        result = await _collect_stream(url, headers, body, account, api_key_info, model_name, t0)
        if result[0] == "json":
            # 工具停转：stop+纯文本且未调用工具时，用 tool_choice=required 再打一次。
            state = (api_key_info or {}).get("_recovery", {})
            if TOOL_STALL_RETRY and not state.get("spent") and not (api_key_info or {}).get("_context_retried"):
                choice = (result[1].get("choices") or [{}])[0]
                message = choice.get("message") or {}
                if _is_tool_stall(
                    body,
                    choice.get("finish_reason"),
                    bool(message.get("tool_calls")),
                    message.get("content") or "",
                ):
                    state["spent"] = True
                    retry_body = {**body, "tool_choice": "required"}
                    retry_t0 = time.time()
                    retry_result = await _collect_stream(
                        url, headers, retry_body, account, api_key_info, model_name, retry_t0
                    )
                    if retry_result[0] in ("error", _LOCAL_MODEL_COOLDOWN, _UPSTREAM_MODEL_LIMIT):
                        status, detail = retry_result[1]
                        if _context_account_rule(status, detail, body):
                            return ("error", (status, detail))
                        if status in (429, 503):
                            result = retry_result
                    if retry_result[0] == "json":
                        retry_choice = (retry_result[1].get("choices") or [{}])[0]
                        retry_message = retry_choice.get("message") or {}
                        if retry_message.get("tool_calls"):
                            auth_manager.mark_account_success(account["id"])
                            return retry_result
            if result[0] == "json":
                auth_manager.mark_account_success(account["id"])
                return result

        local_model_cooldown = result[0] is _LOCAL_MODEL_COOLDOWN
        model_limited = result[0] is _UPSTREAM_MODEL_LIMIT
        err_status, detail = result[1]
        retry_after = result[2] if len(result) > 2 else 0.0
        result = last_error = ("error", (err_status, detail))
        ruled = None if local_model_cooldown else _apply_account_rule(
            account["id"], err_status, detail, body, model_limited=model_limited, retry_after=retry_after,
        )
        if ruled is not None:
            action, client_status, client_detail, failure = ruled
            last_error = ("error", (client_status, client_detail))
            error_message = client_detail
            if isinstance(client_detail, dict):
                error_data = client_detail.get("error") if isinstance(client_detail.get("error"), dict) else client_detail
                error_message = error_data.get("message", client_detail) if isinstance(error_data, dict) else client_detail
            will_retry = action != "stop" and attempt < _failover_cap() - 1
            _log_request(
                api_key_info, account, model_name, False,
                0, 0, 0, 0, "retry" if will_retry else failure,
                client_status, _failure_log_message(failure, str(error_message)), t0,
                increment_usage=not will_retry,
            )
            if not will_retry:
                return last_error
            await _retry_delay(attempt)
            attempt += 1
            continue
        if not local_model_cooldown:
            auth_manager.mark_account_failure(account["id"], err_status)
        will_retry = _is_retryable_status(err_status) and attempt < _failover_cap() - 1
        error_message = detail
        if isinstance(detail, dict):
            error_data = detail.get("error") if isinstance(detail.get("error"), dict) else detail
            error_message = error_data.get("message", detail) if isinstance(error_data, dict) else detail
        failure = _failure_from_detail(detail, err_status)
        _log_request(
            api_key_info, account, model_name, False,
            0, 0, 0, 0, "retry" if will_retry else failure,
            err_status, _failure_log_message(failure, str(error_message)), t0,
            increment_usage=not will_retry,
        )
        if not will_retry:
            return result
        await _retry_delay(attempt)
        attempt += 1

    return last_error or (
        "error",
        (503, {"error": {"message": "No available accounts", "type": "server_error"}}),
    )


async def _stream_collected_with_stall_retry(
    body: dict,
    api_key_info: Optional[dict],
    model_name: str,
    provider: str = "workbuddy",
) -> AsyncGenerator[bytes, None]:
    result = await _json_chat_with_stall_retry(body, api_key_info, model_name, provider)
    if result[0] == "error":
        status, detail = result[1]
        if isinstance(detail, dict):
            yield _json_sse_event(_with_sse_status(detail, status))
            yield b"data: [DONE]\n\n"
        else:
            yield _err_sse_event(str(detail).encode("utf-8"), status)
        return
    for chunk in _sse_from_chat_completion(result[1]):
        yield chunk


def _session_conversation_id(payload: dict) -> str:
    """Derive a stable conversation id so the upstream prompt cache survives turns.

    Upstream keys its prompt cache by X-Conversation-ID. A fresh random id per
    request makes every turn a cold cache miss. Prefer the client's
    prompt_cache_key; otherwise key on the first system and first user message,
    which stay identical while the conversation grows.
    """
    if not isinstance(payload, dict):
        return ""
    seed = str(payload.get("prompt_cache_key") or "").strip()
    if not seed:
        messages = payload.get("messages")
        if not isinstance(messages, list) or not messages:
            return ""
        system_text, first_user = "", ""
        for message in messages:
            if not isinstance(message, dict):
                continue
            role = message.get("role")
            content = _content_to_text(message.get("content"))
            if not isinstance(content, str) or not content:
                continue
            if role in ("system", "developer") and not system_text:
                system_text = content
            elif role == "user" and not first_user:
                first_user = content
            if system_text and first_user:
                break
        seed = system_text + "\x00" + first_user
        if not seed.strip("\x00").strip():
            return ""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, "buddy2api:" + seed))


async def proxy_chat_completions(
    payload: dict,
    api_key_info: Optional[dict] = None,
    log_model: Optional[str] = None,
    provider: str = "workbuddy",
) -> tuple:
    """
    主代理函数。

    返回:
      - ("stream", async_generator)  流式响应
      - ("json", dict)               非流式响应
      - ("error", (status_code, detail))  错误
    """
    client_wants_stream = bool(payload.get("stream"))
    body = build_backend_body(payload)
    conversation_id = _session_conversation_id(payload)
    if conversation_id and isinstance(api_key_info, dict):
        api_key_info = {**api_key_info, "_conversation_id": conversation_id}
    if log_model is None and isinstance(api_key_info, dict):
        log_model = api_key_info.get("_log_model")
    model_name = log_model if log_model is not None else payload.get("model", "auto")

    if client_wants_stream:
        if TOOL_STALL_BUFFER_STREAM and TOOL_STALL_RETRY and _request_has_tool_loop(body):
            return (
                "stream",
                _stream_collected_with_stall_retry(body, api_key_info, model_name, provider),
            )
        return (
            "stream",
            _stream_upstream(body, api_key_info, model_name, provider),
        )

    return await _json_chat_with_stall_retry(body, api_key_info, model_name, provider)


async def test_account_chat(account: dict, model: str = "auto", prompt: str = "ping") -> dict:
    """Run a small non-streaming request against one specific account."""
    headers = await auth_manager.get_valid_headers(account)
    if not headers:
        return {
            "ok": False,
            "status_code": 401,
            "duration_ms": 0,
            "message": "token refresh failed or account credentials are invalid",
        }

    body = build_backend_body({
        "model": model or "auto",
        "messages": [{"role": "user", "content": prompt or "ping"}],
        "stream": False,
    })
    url = f"{auth_manager.backend_url(account)}/v2/chat/completions"
    t0 = time.time()
    result = await _collect_stream(url, headers, body, account, None, f"account-test:{model or 'auto'}", t0)
    duration_ms = int((time.time() - t0) * 1000)

    if result[0] == "json":
        data = result[1]
        message = (((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "")
        usage = data.get("usage") or {}
        return {
            "ok": True,
            "status_code": 200,
            "duration_ms": duration_ms,
            "model": data.get("model"),
            "message": message[:240],
            "usage": usage,
        }

    status, detail = result[1]
    msg = detail
    if isinstance(detail, dict):
        err = detail.get("error") if isinstance(detail.get("error"), dict) else detail
        msg = err.get("message") if isinstance(err, dict) else detail
    return {
        "ok": False,
        "status_code": status,
        "duration_ms": duration_ms,
        "message": str(msg)[:500],
    }


async def _stream_upstream(
    body: dict,
    api_key_info: Optional[dict],
    model_name: str,
    provider: str = "workbuddy",
) -> AsyncGenerator[bytes, None]:
    """Stream upstream SSE with pre-output account failover and backoff."""
    from router import _has_stream_output

    has_tool_loop = _request_has_tool_loop(body)
    tried_ids: set[int] = set()
    conversation_id = (
        api_key_info.get("_conversation_id") if isinstance(api_key_info, dict) else ""
    )
    last_error = b"No available accounts"
    last_error_event: dict | None = None
    last_status = 503
    last_failure: str | None = None
    last_account = None
    last_started = time.time()
    pending_retry_log: dict | None = None

    attempt = 0
    while attempt < _failover_cap():
        account, remaining = await _pick_for_model(tried_ids, provider, body["model"])
        if not account:
            if remaining and last_account is None:
                yield _json_sse_event(_model_cooldown_detail(remaining))
                yield b"data: [DONE]\n\n"
                return
            break
        if account["id"] in tried_ids:
            # See the note in the non-stream loop: never burn the cap re-trying an
            # account the picker should have excluded.
            break
        if pending_retry_log is not None:
            _log_request(
                api_key_info,
                pending_retry_log["account"],
                model_name,
                True,
                pending_retry_log["prompt_tokens"],
                pending_retry_log["completion_tokens"],
                pending_retry_log["total_tokens"],
                pending_retry_log["credit"],
                "retry",
                pending_retry_log["status"],
                pending_retry_log["message"],
                pending_retry_log["started"],
                increment_usage=False,
            )
            await _retry_delay(pending_retry_log["attempt"])
            pending_retry_log = None
        last_account = account
        tried_ids.add(account["id"])
        headers = await auth_manager.get_valid_headers(account)
        if headers and conversation_id:
            headers["X-Conversation-ID"] = conversation_id
        if not headers:
            auth_manager.mark_account_failure(account["id"], 401)
            last_error = b"Account credentials are invalid"
            last_error_event = None
            last_status = 401
            attempt += 1
            continue

        url = f"{auth_manager.backend_url(account)}/v2/chat/completions"
        t0 = time.time()
        last_started = t0
        observer = _ChatStreamObserver(
            body.get("model") or model_name,
            body.get("n", 1),
            collect_full_content=has_tool_loop,
        )
        decoder = _SSEEventDecoder()
        output_started = False
        prelude: list[bytes] = []
        prelude_bytes = 0
        pending_terminal_events: list[bytes] = []
        pending_terminal_bytes = 0
        stop_reading = False
        upstream_detail = None
        ruled = None
        wire_status = 502

        def forward_event(data: bytes):
            nonlocal output_started, prelude_bytes, pending_terminal_bytes
            obj = observer.observe_event(data)
            if obj is None:
                return
            if (
                not observer.last_event_mutated
                and data
                and data[0] == 0x7B
                and b"\n" not in data
                and b"\r" not in data
                and b"\x00" not in data
            ):
                encoded = b"data: " + data + b"\n\n"
            else:
                encoded = _json_sse_event(obj)
            if pending_terminal_events or _has_terminal_choice(obj):
                # Keep the existing completion validation before exposing terminal frames.
                pending_terminal_bytes += len(encoded)
                if pending_terminal_bytes > _MAX_SSE_EVENT_BYTES:
                    observer.parser_error = "The upstream terminal SSE events exceeded the 8 MiB limit."
                else:
                    pending_terminal_events.append(encoded)
            elif output_started:
                yield encoded
            elif _has_stream_output(obj):
                output_started = True
                yield from prelude
                prelude.clear()
                yield encoded
            elif (
                len(prelude) < _MAX_SSE_PRELUDE_EVENTS
                and prelude_bytes + len(encoded) <= _MAX_SSE_PRELUDE_BYTES
            ):
                # Drop excess metadata, never lock the hop just because the buffer is full.
                prelude.append(encoded)
                prelude_bytes += len(encoded)

        try:
            timeout = httpx.Timeout(
                connect=10,
                read=auth_manager.request_timeout(300),
                write=30,
                pool=10,
            )
            async with _model_slot(provider, account, body["model"]), http_pool.async_client(
                timeout=timeout, client_cls=httpx.AsyncClient
            ) as client:
                async with client.stream("POST", url, headers=headers, json=body) as response:
                    if response.status_code != 200:
                        raw_error = await response.aread()
                        failure, http_msg = _classify_http_status(response.status_code, raw_error)
                        parsed = _safe_err(raw_error, response.status_code)
                        model_limited, retry_after = (
                            _http_model_limit_policy(response, parsed) if body["model"] else (False, 0.0)
                        )
                        if model_limited:
                            parsed = _remember_model_limit(provider, account, body["model"], parsed, response)
                        ruled = _apply_account_rule(
                            account["id"], response.status_code, parsed, body,
                            model_limited=model_limited, retry_after=retry_after,
                        )
                        if ruled is not None:
                            action, client_status, client_detail, ruled_failure = ruled
                            message = http_msg
                            if isinstance(client_detail, dict):
                                error_data = client_detail.get("error") if isinstance(client_detail.get("error"), dict) else client_detail
                                if isinstance(error_data, dict) and error_data.get("message"):
                                    message = str(error_data["message"])
                            last_error = message.encode("utf-8")
                            last_error_event = (
                                _with_sse_status(client_detail, client_status) if isinstance(client_detail, dict) else None
                            )
                            last_status = client_status
                            last_failure = ruled_failure
                            if action == "stop" or attempt >= _failover_cap() - 1:
                                _log_request(
                                    api_key_info, account, model_name, True,
                                    0, 0, 0, 0, ruled_failure, client_status,
                                    _failure_log_message(ruled_failure, message), t0,
                                )
                                if last_error_event is not None:
                                    yield _json_sse_event(last_error_event)
                                    yield b"data: [DONE]\n\n"
                                else:
                                    yield _err_sse_event(last_error, client_status, ruled_failure)
                                return
                            pending_retry_log = {
                                "account": account,
                                "prompt_tokens": 0,
                                "completion_tokens": 0,
                                "total_tokens": 0,
                                "credit": 0,
                                "status": client_status,
                                "failure": ruled_failure,
                                "message": _failure_log_message(ruled_failure, message),
                                "started": t0,
                                "attempt": attempt,
                            }
                            attempt += 1
                            continue
                        last_error = http_msg.encode("utf-8")
                        last_error_event = None
                        last_status = response.status_code
                        last_failure = failure
                        auth_manager.mark_account_failure(account["id"], response.status_code)
                        if _is_retryable_status(response.status_code) and attempt < _failover_cap() - 1:
                            pending_retry_log = {
                                "account": account,
                                "prompt_tokens": 0,
                                "completion_tokens": 0,
                                "total_tokens": 0,
                                "credit": 0,
                                "status": response.status_code,
                                "failure": failure,
                                "message": _failure_log_message(failure, http_msg),
                                "started": t0,
                                "attempt": attempt,
                            }
                            attempt += 1
                            continue
                        _log_request(
                            api_key_info, account, model_name, True,
                            0, 0, 0, 0, failure, response.status_code,
                            _failure_log_message(failure, http_msg), t0,
                        )
                        yield _err_sse_event(last_error, response.status_code, failure)
                        return

                    async for chunk in _response_bytes(response):
                        if not chunk:
                            continue
                        for data in decoder.feed(chunk):
                            for event in forward_event(data):
                                yield event
                            if (
                                observer.seen_done
                                or observer.parser_error
                                or observer.malformed_data_event
                                or observer.upstream_error
                            ):
                                stop_reading = True
                                break
                        if decoder.parser_error and not observer.seen_done:
                            observer.parser_error = decoder.parser_error
                            stop_reading = True
                        if stop_reading:
                            break
                    if not stop_reading:
                        for data in decoder.finish():
                            for event in forward_event(data):
                                yield event
                            if (
                                observer.seen_done or observer.parser_error
                                or observer.malformed_data_event or observer.upstream_error
                            ):
                                break
                    # Record an in-band limit before releasing the slot to queued requests.
                    upstream_detail = observer.upstream_error_event
                    if upstream_detail is not None:
                        wire_status, model_limited = _wire_error_policy(upstream_detail)
                        model_limited = model_limited and bool(body["model"])
                        if model_limited:
                            upstream_detail = _remember_model_limit(
                                provider, account, body["model"], upstream_detail, response,
                            )
                        ruled = _apply_account_rule(
                            account["id"], wire_status, upstream_detail, body, model_limited=model_limited,
                        )
        except _ModelCoolingDown as exc:
            last_error_event = exc.detail
            last_status = 429
            last_failure = FAILURE_UPSTREAM_HTTP
            attempt += 1
            continue
        except httpx.HTTPError as exc:
            failure = FAILURE_UPSTREAM_DISCONNECT
            http_msg = _format_httpx_error(exc)
            last_error = http_msg.encode("utf-8")
            last_error_event = None
            last_status = 502
            last_failure = failure
            auth_manager.mark_account_failure(account["id"], 502)
            if not output_started and attempt < _failover_cap() - 1:
                pending_retry_log = {
                    "account": account,
                    "prompt_tokens": 0,
                    "completion_tokens": 0,
                    "total_tokens": 0,
                    "credit": 0,
                    "status": 502,
                    "failure": failure,
                    "message": _failure_log_message(failure, http_msg),
                    "started": t0,
                    "attempt": attempt,
                }
                attempt += 1
                continue
            _log_request(
                api_key_info, account, model_name, True,
                0, 0, 0, 0, failure, 502, _failure_log_message(failure, http_msg), t0,
            )
            yield _err_sse_event(last_error, 502, failure)
            return

        if decoder.parser_error and not observer.seen_done:
            observer.parser_error = decoder.parser_error

        eof_error = observer.eof_error()
        if eof_error:
            failure = _classify_stream_eof(observer, eof_error)
            if ruled is None:
                auth_manager.mark_account_failure(account["id"], wire_status)
            else:
                _, wire_status, upstream_detail, failure = ruled
            if upstream_detail is not None and (
                (ruled is not None and ruled[0] == "stop")
                or (wire_status != 502 and not _wire_http_statuses(upstream_detail))
                or (wire_status in (429, 503) and isinstance(upstream_detail.get("error"), dict))
            ):
                # Report remapped request errors and inferred statuses; otherwise
                # keep the original envelope, even if it has no nested error.
                upstream_detail = _with_sse_status(upstream_detail, wire_status)
            last_error = eof_error.encode("utf-8")
            last_error_event = upstream_detail
            last_status = wire_status
            last_failure = failure
            if (
                not output_started and (ruled is None or ruled[0] != "stop")
                and attempt < _failover_cap() - 1
            ):
                pending_retry_log = {
                    "account": account,
                    "prompt_tokens": observer.usage.get("prompt_tokens", 0),
                    "completion_tokens": observer.usage.get("completion_tokens", 0),
                    "total_tokens": observer.usage.get("total_tokens", 0),
                    "credit": observer.usage.get("credit", 0),
                    "status": wire_status,
                    "failure": failure,
                    "message": _failure_log_message(failure, eof_error),
                    "started": t0,
                    "attempt": attempt,
                }
                attempt += 1
                continue
            _log_request(
                api_key_info, account, model_name, True,
                observer.usage.get("prompt_tokens", 0),
                observer.usage.get("completion_tokens", 0),
                observer.usage.get("total_tokens", 0),
                observer.usage.get("credit", 0),
                failure, wire_status, _failure_log_message(failure, eof_error), t0,
            )
            if upstream_detail is not None:
                yield _json_sse_event(upstream_detail)
                yield b"data: [DONE]\n\n"
            else:
                yield _err_sse_event(eof_error.encode("utf-8"), wire_status, failure)
            return

        missing_choices = observer.missing_finish_choices()
        synthetic_terminal = None
        if missing_choices:
            synthetic_terminal = observer.terminal_event(missing_choices)
            observer.finish_reasons.update({
                index: "tool_calls" if index in observer.tool_call_choices else "stop"
                for index in missing_choices
            })
        auth_manager.mark_account_success(account["id"])

        full_text = "" if observer.content_truncated else "".join(observer.content_parts)
        audit_blocked = False if observer.content_truncated else _looks_like_audit_block(full_text)
        finish_reason = next((reason for reason in observer.finish_reasons.values() if reason), None)
        tool_stall = (
            _is_tool_stall(body, finish_reason, bool(observer.tool_call_choices), full_text)
            if has_tool_loop
            else False
        )
        log_finish = "content_filter" if audit_blocked else ("tool_stall" if tool_stall else (finish_reason or "stop"))
        log_error = (
            ("[audit blocked] " + full_text[:300]) if audit_blocked
            else ("[tool stall] " + full_text[:300]) if tool_stall
            else ""
        )
        _log_request(
            api_key_info, account, model_name, True,
            observer.usage.get("prompt_tokens", 0),
            observer.usage.get("completion_tokens", 0),
            observer.usage.get("total_tokens", 0),
            observer.usage.get("credit", 0),
            log_finish, 200, log_error, t0,
        )
        if tool_stall and TOOL_STALL_FAIL_STREAM:
            # 流式已发出文本增量，无法回退重试；把本回合标记为失败，
            # 让有重试机制的客户端（DSH / OpenCode 等）自动重试。
            yield _json_sse_event({
                "error": {
                    "message": "The model finished a tool turn without calling a tool.",
                    "type": "upstream_error",
                    "code": "upstream_tool_stall",
                },
            })
            yield b"data: [DONE]\n\n"
            return
        for event in prelude:
            yield event
        for event in pending_terminal_events:
            yield event
        if synthetic_terminal is not None:
            yield synthetic_terminal
        yield b"data: [DONE]\n\n"
        return

    final_failure = pending_retry_log or {
        "account": last_account,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
        "credit": 0,
        "status": last_status,
        "failure": last_failure or "error",
        "message": last_error.decode("utf-8", "replace")[:500],
        "started": last_started,
    }
    failure = final_failure.get("failure") or last_failure or "error"
    _log_request(
        api_key_info, final_failure["account"], model_name, True,
        final_failure["prompt_tokens"],
        final_failure["completion_tokens"],
        final_failure["total_tokens"],
        final_failure["credit"],
        failure, final_failure["status"],
        _failure_log_message(failure, final_failure["message"]),
        final_failure["started"],
    )
    if last_error_event is not None:
        yield _json_sse_event(last_error_event)
        yield b"data: [DONE]\n\n"
    else:
        yield _err_sse_event(last_error, last_status, failure if failure in FAILURE_CLASSES else None)


async def _collect_stream(
    url: str, headers: dict, body: dict,
    account: dict, api_key_info: Optional[dict],
    model_name: str, t0: float,
) -> tuple:
    """聚合 SSE 流为单个非流式 JSON。"""
    content_parts: list[str] = []
    reasoning_parts: list[str] = []
    tool_calls: dict[int, dict] = {}
    model: str | None = None
    finish_reason: str | None = None
    usage: dict | None = None
    seen_done = False
    channel = account.get("provider") or "workbuddy"
    wire_model = body.get("model")
    if not isinstance(wire_model, str) or not wire_model.strip():
        wire_model = None

    try:
        async with _model_slot(channel, account, wire_model), http_pool.async_client(
            timeout=auth_manager.request_timeout(300), client_cls=httpx.AsyncClient
        ) as c:
            async with c.stream("POST", url, headers=headers, json=body) as r:
                if r.status_code != 200:
                    raw = await r.aread()
                    detail = _safe_err(raw, r.status_code)
                    if wire_model:
                        model_limited, retry_after = _http_model_limit_policy(r, detail)
                        if model_limited:
                            detail = _remember_model_limit(channel, account, wire_model, detail, r)
                            return (_UPSTREAM_MODEL_LIMIT, (r.status_code, detail))
                        if retry_after:
                            # Keep the account cooldown hint out of the client error envelope.
                            return ("error", (r.status_code, detail), retry_after)
                    return ("error", (r.status_code, detail))

                async for line in _response_lines(r):
                    line = line.strip()
                    if not line or not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        seen_done = True
                        break
                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(chunk, dict):
                        continue
                    if _wire_error(chunk):
                        status, model_limited = _wire_error_policy(chunk)
                        if wire_model and model_limited:
                            detail = _remember_model_limit(channel, account, wire_model, chunk, r)
                            return (_UPSTREAM_MODEL_LIMIT, (status, detail))
                        return ("error", (status, chunk))
                    model = chunk.get("model") or model
                    if chunk.get("usage"):
                        usage = chunk["usage"]
                    for choice in chunk.get("choices") or []:
                        if choice.get("finish_reason"):
                            finish_reason = choice["finish_reason"]
                        delta = choice.get("delta") or {}
                        if delta.get("content"):
                            content_parts.append(delta["content"])
                        if delta.get("reasoning_content"):
                            reasoning_parts.append(delta["reasoning_content"])
                        for tc in delta.get("tool_calls") or []:
                            idx = tc.get("index", 0)
                            slot = tool_calls.setdefault(idx, {"id": None, "name": None, "arguments_parts": []})
                            if tc.get("id"):
                                slot["id"] = tc["id"]
                            fn = tc.get("function") or {}
                            if fn.get("name"):
                                slot["name"] = fn["name"]
                            if fn.get("arguments"):
                                slot["arguments_parts"].append(fn["arguments"])
    except _ModelCoolingDown as exc:
        return (_LOCAL_MODEL_COOLDOWN, (429, exc.detail))
    except httpx.HTTPError as e:
        return (
            "error",
            (502, _error_payload(_format_httpx_error(e), FAILURE_UPSTREAM_DISCONNECT, 502)),
        )

    if not seen_done and not finish_reason:
        return (
            "error",
            (502, _error_payload(
                "The upstream stream ended without [DONE] or a finish reason.",
                FAILURE_INCOMPLETE_STREAM,
                502,
            )),
        )

    tcs = None
    if tool_calls:
        tcs = [
            {"id": v["id"], "type": "function",
             "function": {"name": v["name"], "arguments": "".join(v["arguments_parts"])}}
            for _, v in sorted(tool_calls.items())
        ]
        finish_reason = finish_reason or "tool_calls"

    if (
        finish_reason is None
        and not tool_calls
    ):
        return (
            "error",
            (502, _error_payload(
                "The upstream stream ended before a finish reason.",
                FAILURE_INCOMPLETE_STREAM,
                502,
            )),
        )

    if (
        not content_parts
        and not reasoning_parts
        and not tool_calls
        and finish_reason not in {"length", "content_filter"}
    ):
        return (
            "error",
            (502, _error_payload(
                "The upstream choice ended without content, reasoning, or a tool call.",
                FAILURE_INCOMPLETE_STREAM,
                502,
            )),
        )

    message = {"role": "assistant", "content": "".join(content_parts) or None}
    if reasoning_parts:
        message["reasoning_content"] = "".join(reasoning_parts)
    if tcs:
        message["tool_calls"] = tcs
    result = {
        "id": "chatcmpl-" + os.urandom(12).hex(),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model or model_name,
        "choices": [{"index": 0, "message": message,
                     "finish_reason": finish_reason or "stop"}],
        "usage": usage or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }

    u = usage or {}
    _log_request(
        api_key_info, account, model_name, False,
        u.get("prompt_tokens", 0),
        u.get("completion_tokens", 0),
        u.get("total_tokens", 0),
        u.get("credit", 0),
        finish_reason or "stop", 200, "", t0,
    )
    return ("json", result)
