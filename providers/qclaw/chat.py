"""Aizone chat client. Isolated from the WorkBuddy outbound stack."""

from __future__ import annotations

import json
import time
from typing import AsyncGenerator

import httpx

import http_pool

import rate_limiter

import auth_manager
import database as db
from providers.usage import StreamUsage, request_stream_usage, token_counts
from reasoning_controls import normalize_chat_reasoning
from providers.qclaw.constants import AIZONE_BASE, CHANNEL_ID, RETRYABLE_STATUS
from providers.qclaw.sign import aizone_headers


def translate_model(model: str) -> str:
    import aliases

    inner = (model or "default").strip() or "default"
    return aliases.resolve(CHANNEL_ID, inner)


def _alt_text(value) -> str:
    if isinstance(value, str) and value:
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, dict):
                parts.append(str(item.get("text") or item.get("content") or ""))
            elif item:
                parts.append(str(item))
        return "".join(parts)
    return ""


def fill_empty_content(payload: dict) -> dict:
    """Aizone often fills reasoning_content first; OpenAI clients only render content."""
    if not isinstance(payload, dict):
        return payload
    out = dict(payload)
    content = out.get("content")
    if content not in (None, ""):
        return out
    for key in ("reasoning_content", "reasoning"):
        text = _alt_text(out.get(key))
        if text:
            if key == "reasoning":
                out["reasoning_content"] = text
            out["content"] = text
            return out
    return out


def _normalize_completion(data: dict) -> dict:
    if not isinstance(data, dict):
        return data
    out = dict(data)
    choices = []
    for choice in out.get("choices") or []:
        if not isinstance(choice, dict):
            choices.append(choice)
            continue
        item = dict(choice)
        if isinstance(item.get("message"), dict):
            item["message"] = fill_empty_content(item["message"])
        if isinstance(item.get("delta"), dict):
            item["delta"] = fill_empty_content(item["delta"])
        choices.append(item)
    out["choices"] = choices
    return out


def _ids(account: dict) -> tuple[str, str, str, str]:
    extra = account.get("extra") if isinstance(account.get("extra"), dict) else {}
    guid = str(extra.get("guid") or "") 
    user_id = str(account.get("uid") or "")
    jwt = str(account.get("refresh_token") or "")
    api_key = str(account.get("access_token") or "")
    return guid, user_id, jwt, api_key


def _log(api_key_info, account, model_name, stream, prompt_t, completion_t, total_t,
         finish_reason, status_code, error_msg, t0, increment_usage=True):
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
                "credit": 0,
                "finish_reason": finish_reason,
                "duration_ms": int((time.time() - t0) * 1000),
                "status_code": status_code,
                "error_msg": error_msg,
                "increment_usage": increment_usage,
            }
        )
    except Exception:
        pass


def _build_body(payload: dict) -> tuple[dict, str]:
    body = normalize_chat_reasoning(payload)
    request_stream_usage(body)
    body["model"] = translate_model(str(body.get("model") or "default"))
    raw = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    return body, raw


def _headers_for(account: dict) -> dict[str, str]:
    guid, user_id, jwt, api_key = _ids(account)
    return aizone_headers(api_key=api_key, jwt=jwt, guid=guid, account=user_id)


async def chat_completions(payload: dict, api_key_info: dict | None) -> tuple:
    client_wants_stream = bool(payload.get("stream"))
    log_model = None
    if isinstance(api_key_info, dict):
        log_model = api_key_info.get("_log_model")
    model_name = log_model if log_model is not None else payload.get("model", "default")
    body, raw = _build_body(payload)

    if client_wants_stream:
        return ("stream", _stream(body, raw, api_key_info, model_name))

    tried: set[int] = set()
    last_error = None
    max_attempts = auth_manager.account_attempt_limit(CHANNEL_ID)
    for attempt in range(max_attempts):
        account = auth_manager.pick_account(tried, provider=CHANNEL_ID)
        if not account:
            break
        tried.add(account["id"])
        t0 = time.time()
        try:
            headers = _headers_for(account)
            async with rate_limiter.account_slot(account), http_pool.async_client(timeout=120.0, client_cls=httpx.AsyncClient) as client:
                response = await client.post(
                    f"{AIZONE_BASE}/chat/completions",
                    headers=headers,
                    content=raw,
                )
        except httpx.HTTPError as exc:
            auth_manager.mark_account_failure(account["id"], 503)
            last_error = ("error", (503, {"error": {"message": str(exc)[:240], "type": "server_error"}}))
            continue
        if response.status_code < 400:
            auth_manager.mark_account_success(account["id"])
            try:
                data = _normalize_completion(response.json())
            except ValueError:
                data = {"id": "qclaw", "object": "chat.completion", "choices": []}
            usage = data.get("usage") or {}
            _log(
                api_key_info, account, model_name, False,
                *token_counts(usage),
                ((data.get("choices") or [{}])[0].get("finish_reason") or "stop"),
                response.status_code, "", t0,
            )
            return ("json", data)
        status = response.status_code
        try:
            detail = response.json()
        except ValueError:
            detail = {"error": {"message": response.text[:400], "type": "server_error"}}
        auth_manager.mark_account_failure(account["id"], status)
        last_error = ("error", (status, detail))
        _log(
            api_key_info, account, model_name, False,
            0, 0, 0, "retry" if status in RETRYABLE_STATUS and attempt < max_attempts - 1 else "error",
            status, str(detail)[:400], t0,
            increment_usage=status not in RETRYABLE_STATUS or attempt == max_attempts - 1,
        )
        if status not in RETRYABLE_STATUS:
            return last_error
    return last_error or (
        "error",
        (503, {"error": {"message": "No available accounts", "type": "channel_unavailable", "code": "channel_unavailable", "channel": CHANNEL_ID}}),
    )


async def _stream(body: dict, raw: str, api_key_info, model_name: str) -> AsyncGenerator[bytes, None]:
    tried: set[int] = set()
    last_error = b"data: {\"error\":{\"message\":\"No available accounts\"}}\n\n"
    last_status = 503
    max_attempts = auth_manager.account_attempt_limit(CHANNEL_ID)
    for attempt in range(max_attempts):
        account = auth_manager.pick_account(tried, provider=CHANNEL_ID)
        if not account:
            break
        tried.add(account["id"])
        t0 = time.time()
        output_started = False
        observed = StreamUsage()
        try:
            headers = _headers_for(account)
            async with rate_limiter.account_slot(account), http_pool.async_client(timeout=None, client_cls=httpx.AsyncClient) as client:
                async with client.stream(
                    "POST",
                    f"{AIZONE_BASE}/chat/completions",
                    headers=headers,
                    content=raw,
                ) as response:
                    last_status = response.status_code
                    if response.status_code >= 400:
                        text = (await response.aread()).decode("utf-8", errors="replace")[:400]
                        auth_manager.mark_account_failure(account["id"], response.status_code)
                        last_error = f"data: {json.dumps({'error': {'message': text}}, ensure_ascii=False)}\n\n".encode()
                        if response.status_code not in RETRYABLE_STATUS:
                            yield last_error
                            _log(api_key_info, account, model_name, True, 0, 0, 0, "error", response.status_code, text, t0)
                            return
                        continue
                    auth_manager.mark_account_success(account["id"])
                    async for line in response.aiter_lines():
                        observed.observe(line)
                        if not line:
                            continue
                        if not line.startswith("data:"):
                            output_started = True
                            yield (line + "\n").encode("utf-8")
                            continue
                        data = line[5:].strip()
                        if data == "[DONE]":
                            output_started = True
                            yield b"data: [DONE]\n\n"
                            continue
                        try:
                            parsed = _normalize_completion(json.loads(data))
                            payload = json.dumps(parsed, ensure_ascii=False)
                        except (json.JSONDecodeError, TypeError):
                            payload = data
                        output_started = True
                        yield f"data: {payload}\n\n".encode("utf-8")
            _log(api_key_info, account, model_name, True, *observed.counts,
                 "error" if observed.error else observed.finish,
                 502 if observed.error else 200, observed.error, t0)
            return
        except httpx.HTTPError as exc:
            if output_started:
                return
            auth_manager.mark_account_failure(account["id"], 503)
            last_error = f"data: {json.dumps({'error': {'message': str(exc)[:240]}}, ensure_ascii=False)}\n\n".encode()
            last_status = 503
            continue
    yield last_error
    _log(api_key_info, None, model_name, True, 0, 0, 0, "error", last_status, "stream failed", time.time())


async def test_chat(account: dict, model: str = "default", prompt: str = "ping") -> dict:
    payload = {
        "model": model or "default",
        "messages": [{"role": "user", "content": prompt or "ping"}],
        "stream": False,
        "max_tokens": 64,
    }
    t0 = time.time()
    body, raw = _build_body(payload)
    try:
        headers = _headers_for(account)
        async with rate_limiter.account_slot(account), http_pool.async_client(timeout=45.0, client_cls=httpx.AsyncClient) as client:
            response = await client.post(
                f"{AIZONE_BASE}/chat/completions",
                headers=headers,
                content=raw,
            )
    except httpx.HTTPError as exc:
        return {"ok": False, "status_code": 0, "duration_ms": int((time.time() - t0) * 1000), "message": str(exc)[:240]}
    duration_ms = int((time.time() - t0) * 1000)
    if response.status_code >= 400:
        return {
            "ok": False,
            "status_code": response.status_code,
            "duration_ms": duration_ms,
            "message": response.text[:400],
        }
    try:
        data = _normalize_completion(response.json())
    except ValueError:
        data = {}
    message_obj = ((data.get("choices") or [{}])[0].get("message") or {})
    message = message_obj.get("content") or message_obj.get("reasoning_content") or ""
    return {
        "ok": True,
        "status_code": 200,
        "duration_ms": duration_ms,
        "model": data.get("model"),
        "message": str(message)[:240],
        "usage": data.get("usage") or {},
    }
