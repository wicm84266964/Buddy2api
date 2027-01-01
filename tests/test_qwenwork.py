import asyncio
import hashlib
import json
import time
from pathlib import Path

import pytest
from fastapi import HTTPException

import credential_crypto
import database as db
import providers
import router
from providers.qwenwork import cosy
from providers.qwenwork.chat import (
    build_body,
    envelope_error,
    static_headers,
    translate_model,
    unwrap_sse_payload,
    usage_from_payload,
)
from providers.qwenwork.encode import prepare_infer
from providers.qwenwork.constants import COSY_VERSION, COSY_VERSION_FROZEN, RSA_PUBLIC_KEY_PEM, STATIC_MODELS
from providers.qwenwork.store import parse_credentials, qwenwork_auth_dirs


@pytest.mark.parametrize("stream", [False, True])
def test_chat_encoding_failure_preserves_original_error(monkeypatch, stream):
    from providers.qwenwork import chat
    from providers.qwenwork.encode import EncodeError

    failures = []

    async def pick(tried):
        return {"id": 1}

    def pack(*args):
        raise EncodeError("test encoding failure")

    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat, "_packed_request", pack)
    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", lambda channel: 1)
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda *args: failures.append(args))
    monkeypatch.setattr(chat, "_log", lambda *args, **kwargs: None)

    async def run():
        kind, result = await chat.chat_completions(
            {"model": "qwork-advanced", "messages": [{"role": "user", "content": "ping"}], "stream": stream},
            None,
        )
        if stream:
            assert kind == "stream"
            assert b"test encoding failure" in await anext(result)
            await result.aclose()
        else:
            assert kind == "error"
            assert result[0] == 503
            assert result[1]["error"]["message"] == "test encoding failure"

    asyncio.run(run())
    assert failures == [(1, 503)]


def test_stream_closes_after_upstream_error(monkeypatch):
    from contextlib import asynccontextmanager
    import httpx
    from providers.qwenwork import chat

    closed = []

    async def pick(tried):
        return {"id": 1}

    @asynccontextmanager
    async def slot(account):
        yield

    class Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            closed.append("client")

        @asynccontextmanager
        async def stream(self, *args, **kwargs):
            try:
                yield httpx.Response(400, content=b"upstream rejected request")
            finally:
                closed.append("response")

    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat, "_packed_request", lambda *args: ("https://example.test", {}, "{}"))
    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", lambda channel: 1)
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda *args: None)
    monkeypatch.setattr(chat.rate_limiter, "account_slot", slot)
    monkeypatch.setattr(chat.httpx, "AsyncClient", Client)

    async def run():
        result = chat._stream("{}", "test", "qwork-advanced", None, "qwork-advanced")
        assert b"upstream rejected request" in await anext(result)
        await result.aclose()

    asyncio.run(run())
    assert closed == ["response", "client"]



@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stage", ["limit", "pick"])
def test_qwenwork_account_selection_errors_are_bounded(monkeypatch, stream, stage):
    from providers.qwenwork import chat

    picks = []
    failures = []
    message = "qwen-selection-secret https://private.qwenwork.test/accounts " + "x" * 10000

    def attempt_limit(channel):
        if stage == "limit":
            raise RuntimeError(message)
        return 2

    async def pick(tried):
        picks.append(set(tried))
        raise RuntimeError(message)

    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", attempt_limit)
    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda *args: failures.append(args))
    monkeypatch.setattr(chat, "_log", lambda *args, **kwargs: None)

    kind, result = asyncio.run(chat.chat_completions({"model": "qwork-advanced", "stream": stream}, None))
    if stream:
        assert kind == "stream"
        [error] = asyncio.run(_collect_qwen_async(result))
        assert error.startswith(b"data: ") and error.endswith(b"\n\n")
        detail = json.loads(error[6:])
        rendered = error
    else:
        assert kind == "error"
        status, detail = result
        assert status == 503
        rendered = json.dumps(detail).encode()
    assert detail["error"]["status"] == 503
    assert detail["error"]["code"] == "channel_unavailable"
    assert detail["error"]["channel"] == "qwenwork"
    assert len(rendered) < 512
    assert b"qwen-selection-secret" not in rendered and b"private.qwenwork.test" not in rendered
    assert picks == ([] if stage == "limit" else [set(), set()])
    assert not failures


@pytest.mark.parametrize("stream", [False, True])
def test_qwenwork_packed_setup_exception_is_bounded_and_retried(monkeypatch, stream):
    from providers.qwenwork import chat

    token = "qwen-runtime-secret"
    picks = []
    failures = []

    async def pick(tried):
        picks.append(set(tried))
        return {"id": 2 if tried else 1, "access_token": token}

    def fail_packed(*args):
        raise RuntimeError(f"Bearer {token} https://private.qwenwork.test/pack")

    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat, "_packed_request", fail_packed)
    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", lambda channel: 2)
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda *args: failures.append(args))

    kind, result = asyncio.run(chat.chat_completions(
        {"model": "qwork-advanced", "messages": [{"role": "user", "content": "ping"}], "stream": stream},
        None,
    ))
    if stream:
        rendered = b"".join(asyncio.run(_collect_qwen_async(result)))
    else:
        assert kind == "error"
        rendered = repr(result).encode()
        assert result[0] == 503
    assert kind == "stream" if stream else True
    assert b"Upstream request failed" in rendered
    assert token.encode() not in rendered
    assert b"private.qwenwork.test" not in rendered
    assert picks == [set(), {1}]
    assert failures == [(1, 503), (2, 503)]


async def _collect_qwen_async(iterator):
    return [item async for item in iterator]


def test_qwenwork_partial_output_exception_does_not_rotate(monkeypatch):
    from contextlib import asynccontextmanager
    from providers.qwenwork import chat

    account = {"id": 1, "access_token": "partial-qwen-secret"}
    picks = []

    async def pick(tried):
        picks.append(set(tried))
        return account

    @asynccontextmanager
    async def slot(_account):
        yield

    class Response:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            yield 'data: {"body":"{\\"choices\\":[{\\"delta\\":{\\"content\\":\\"partial\\"}}]}"}'
            raise RuntimeError("Bearer partial-qwen-secret https://private.qwenwork.test/stream")

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat, "_packed_request", lambda *args: ("https://upstream.test", {}, b"{}"))
    monkeypatch.setattr(chat.rate_limiter, "account_slot", slot)
    monkeypatch.setattr(chat.httpx, "AsyncClient", lambda **kwargs: Client())
    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", lambda channel: 2)

    _kind, result = asyncio.run(chat.chat_completions(
        {"model": "qwork-advanced", "messages": [{"role": "user", "content": "ping"}], "stream": True},
        None,
    ))
    rendered = b"".join(asyncio.run(_collect_qwen_async(result)))
    assert b"partial" in rendered
    assert b'"status": 502' in rendered
    assert b"partial-qwen-secret" not in rendered
    assert b"private.qwenwork.test" not in rendered
    assert picks == [set()]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("wire,status,code,error_type,retryable", [
    ("http", 400, "invalid_image", "invalid_request_error", False),
    ("http", 401, None, "server_error", True),
    ("http", 402, None, "server_error", True),
    ("http", 403, None, "server_error", True),
    ("http", 413, None, "server_error", False),
    ("http", 429, None, "server_error", True),
    ("http", 503, None, "server_error", True),
    ("http", 422, "invalid_image_format", "invalid_request_error", False),
    ("http", 500, "unsupported_image_media_type", "server_error", False),
    ("http", 500, "server_error", "server_error", True),
    ("http", 500, "invalid_prompt", "server_error", False),
    ("envelope", 400, "rejected", "invalid_prompt", False),
    ("envelope", 500, "server_error", "server_error", True),
    ("sse", 400, "invalid_image", "invalid_request_error", False),
    ("statusless_envelope", 400, "image_too_large", "server_error", False),
    ("statusless_envelope", 400, None, "permission_error", False),
    ("statusless_envelope", 500, "server_error", "server_error", True),
    ("sse", 400, "image_parse_error", "server_error", False),
    ("sse", 400, None, "unsupported_image_media_type", False),
    ("sse", 400, "authentication_error", "server_error", False),
    ("sse", 500, "server_error", "server_error", True),
    ("late_sse", 500, "server_error", "server_error", True),
    ("large_fields", 500, "x" * 200, "y" * 200, True),
    ("oversized_http", 500, None, "server_error", True),
])
def test_chat_preserves_bounded_upstream_errors(monkeypatch, stream, wire, status, code, error_type, retryable):
    import httpx
    from contextlib import asynccontextmanager
    from providers.qwenwork import chat

    token = "synthetic-account-secret"
    refresh_token = "synthetic-refresh-secret"
    other_token = "synthetic-bearer-secret"
    message = f"Upstream rejected {token} {refresh_token} Bearer {other_token}: " + "m" * 1024
    error = {"error": {"message": message, "code": code, "type": error_type, "debug": "private body"}}
    picks = []
    logs = []

    async def pick(tried):
        picks.append(set(tried))
        return None if tried else {"id": 1, "access_token": token, "refresh_token": refresh_token}

    @asynccontextmanager
    async def slot(account):
        yield

    def respond(request):
        if wire in {"http", "large_fields"}:
            return httpx.Response(status, json=error)
        if wire == "oversized_http":
            return httpx.Response(status, text=token + "x" * (300 * 1024))
        if wire in {"envelope", "statusless_envelope"}:
            event = {"body": json.dumps(error), "headers": {"Authorization": token}}
            if wire == "envelope":
                event["statusCodeValue"] = status
        else:
            event = error  # Direct SSE error has no explicit status.
        prefix = 'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n' if wire == "late_sse" else ""
        return httpx.Response(200, text=prefix + "data: " + json.dumps(event) + "\n\n")

    original_client = httpx.AsyncClient
    monkeypatch.setattr(chat.httpx, "AsyncClient", lambda **kw: original_client(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat, "_packed_request", lambda *args: ("https://upstream.test/chat", {}, b"{}"))
    monkeypatch.setattr(chat.rate_limiter, "account_slot", slot)
    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", lambda channel: 2)
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda *args: None)
    monkeypatch.setattr(chat.auth_manager, "mark_account_success", lambda *args: None)
    monkeypatch.setattr(chat.db, "record_request", logs.append)

    async def run():
        kind, result = await chat.chat_completions({"model": "qwork-advanced", "stream": stream}, None)
        if not stream:
            assert kind == "error"
            assert result[0] == status
            return result[1]
        assert kind == "stream"
        if wire == "late_sse":
            assert b"partial" in await anext(result)
        peeked, detail, _, rest = await router._peek_stream(result)
        await rest.aclose()
        assert peeked
        return detail

    detail = asyncio.run(run())
    fields = detail["error"]
    assert fields["status"] == status
    assert fields.get("code") == (code[:80] if code is not None else None)
    assert fields["type"] == error_type[:80]
    if wire == "oversized_http":
        assert fields["message"] == "HTTP 500"
    else:
        assert fields["message"].startswith("Upstream rejected [redacted] [redacted] [redacted]")
        assert len(fields["message"]) == 240
    assert set(fields) == ({"status", "type", "message"} | ({"code"} if code is not None else set()))
    rendered = repr((detail, logs))
    for secret in (token, refresh_token, other_token, "private body"):
        assert secret not in rendered
    assert router._responses_error_is_retryable(status, detail) is retryable
    assert picks == ([set(), {1}] if retryable and not (stream and wire == "late_sse") else [set()])


@pytest.mark.parametrize("cross", [False, True], ids=["provider-local", "router-pinned"])
@pytest.mark.parametrize("stream,status,fields,retryable,prefix", [
    pytest.param(stream, status, fields, retryable, None, id=f"{wire}-{case}")
    for stream, wire in [(False, "json"), (True, "sse")]
    for status, fields, retryable, case in [
        (500, {"type": "authentication_error"}, True, "auth"),
        (400, {"code": "insufficient_quota", "type": "invalid_request_error"}, True, "quota"),
        (400, {"code": "insufficient_balance", "type": "invalid_request_error"}, True, "balance"),
        (400, {"type": "insufficient_balance"}, False, "type-only-balance"),
        (400, {"code": "400", "type": "invalid_request_error"}, False, "deterministic-400"),
        (400, {"code": "upstream_timeout", "type": "server_error"}, False, "timeout-label-400"),
        (500, {"code": "invalid_image_format", "type": "authentication_error"}, False, "invalid-image"),
        (503, {"code": "invalid_parameter", "type": "server_error"}, False, "explicit-503"),
        (503, {"code": "invalid_request_error", "type": "server_error"}, False, "request-code-503"),
        (503, {"type": "invalid_request_error"}, True, "generic-type-503"),
    ]
] + [
    pytest.param(True, 500, {"type": "authentication_error"}, True, {"content": "partial"}, id="late-auth"),
    pytest.param(True, 400, {"code": "insufficient_quota", "type": "invalid_request_error"},
                 True, {"reasoning_content": "partial"}, id="late-quota"),
])
def test_qwenwork_account_failover(monkeypatch, cross, stream, status, fields, retryable, prefix):
    from contextlib import asynccontextmanager
    from functools import partial
    from types import SimpleNamespace

    import httpx
    from providers.qwenwork import chat

    accounts = [{"id": i, "provider": "qwenwork"} for i in (1, 2)]
    attempted, failures, successes, refreshed = [], [], [], []
    error = {"error": {**fields, "message": "first account rejected request"}}
    done = b"data: [DONE]\n\n"

    def sse(event):
        return b"data: " + json.dumps(event).encode() + b"\n\n"

    def respond(request):
        aid = int(request.headers["test-account"])
        attempted.append((aid, chat.auth_manager.pinned_for("qwenwork")))
        if aid == 1:
            if stream:
                start = sse({"choices": [{"delta": prefix}]}) if prefix else b""
                return httpx.Response(200, content=start + sse({"statusCodeValue": status, "body": error}))
            return httpx.Response(status, json=error)
        return httpx.Response(200, content=sse({"choices": [{
            "delta": {"content": "fallback"}, "finish_reason": "stop",
        }]}) + done)

    def pick(tried, *, provider):
        pinned = chat.auth_manager.pinned_for(provider)
        pool = [pinned] if pinned is not None else accounts
        return next((account for account in pool if account["id"] not in tried), None)

    async def refresh(account):
        refreshed.append(account["id"])
        return account

    @asynccontextmanager
    async def slot(account):
        yield

    provider = SimpleNamespace(translate_model=lambda name: name, list_models=lambda: [],
                               chat_completions=chat.chat_completions)
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "1" if cross else "0")
    monkeypatch.setattr(providers, "get_provider", lambda channel: provider if channel == "qwenwork" else None)
    monkeypatch.setattr(chat.auth_manager, "pick_account", pick)
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda *args: failures.append(args))
    monkeypatch.setattr(chat.auth_manager, "mark_account_success", successes.append)
    monkeypatch.setattr(chat.auth_manager, "note_dispatched_account", lambda account: None)
    # Keep the real attempt limit (>1 even when pinned). An expired sibling is
    # not in this request's queue and must not be refreshed inside a pinned hop.
    monkeypatch.setattr(chat.db, "list_accounts", lambda **kw: [
        *[dict(account, status="active") for account in accounts],
        {"id": 3, "provider": "qwenwork", "status": "expired"},
    ])
    monkeypatch.setattr(chat, "refresh_account", refresh)
    monkeypatch.setattr(chat, "_packed_request", lambda account, *args: (
        "https://qwenwork.invalid/chat", {"test-account": str(account["id"])}, b"{}",
    ))
    monkeypatch.setattr(chat, "_log", lambda *args, **kw: None)
    monkeypatch.setattr(chat.rate_limiter, "account_slot", slot)
    monkeypatch.setattr(chat.httpx, "AsyncClient",
                        partial(httpx.AsyncClient, transport=httpx.MockTransport(respond)))

    async def run():
        payload = {"model": "qwork-advanced", "stream": stream,
                   "messages": [{"role": "user", "content": "ping"}]}
        kind, value = await router._walk_account_queue(
            payload["model"], payload, {}, [("qwenwork", account) for account in accounts],
        )
        return kind, b"".join(await _collect_qwen_async(value)) if kind == "stream" else value

    kind, value = asyncio.run(run())
    rotated = retryable and prefix is None
    expected_accounts = accounts if rotated else accounts[:1]
    assert attempted == [(account["id"], account if cross else None) for account in expected_accounts]
    assert refreshed == []
    assert failures == ([(1, status)] if retryable else [])
    assert successes == ([2] if rotated else [])
    if prefix:
        assert kind == "stream"
        frames = [json.loads(line[6:]) for line in value.splitlines()
                  if line.startswith(b"data: ") and line != b"data: [DONE]"]
        assert len(frames) == 2
        assert frames[0]["choices"][0]["delta"] == prefix
        assert frames[1]["error"] == {**error["error"], "status": status}
    elif stream:
        assert kind == "stream" and value.endswith(done)
        frame = json.loads(value.splitlines()[0][6:])
        if retryable:
            assert frame["choices"][0]["delta"]["content"] == "fallback"
        else:
            assert frame["error"] == {**error["error"], "status": status}
    elif retryable:
        assert kind == "json" and value["choices"][0]["message"]["content"] == "fallback"
    else:
        assert kind == "error" and value == (status, {"error": {**error["error"], "status": status}})


@pytest.mark.parametrize("code", sorted({
    "invalid_request_error", "authentication_error", "permission_error",
    "invalid_prompt", "invalid_api_key", "permission_denied",
    "invalid_parameter", "missing_required_parameter", "unsupported_parameter",
    "invalid_image", "invalid_image_format", "invalid_base64_image",
    "invalid_image_url", "image_too_large", "image_too_small", "image_parse_error",
    "image_content_policy_violation", "invalid_image_mode", "image_file_too_large",
    "unsupported_image_media_type", "empty_image_file", "failed_to_download_image",
    "image_file_not_found",
}))
def test_qwenwork_deterministic_request_errors_do_not_rotate_accounts(code):
    from providers.qwenwork.chat import _error_detail, _invalid_input

    for field in ("code", "type"):
        assert _invalid_input({"error": {field: code}})
        status, detail = _error_detail({field: code})
        assert status == detail["error"]["status"] == 400
        assert detail["error"][field] == code


def test_qwenwork_server_error_remains_retryable():
    from providers.qwenwork.chat import _invalid_input

    assert not _invalid_input({"error": {"code": "server_error", "type": "server_error"}})


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    path = tmp_path / "gateway.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setenv("CB_GATEWAY_MASTER_KEY", "pytest-master-key")
    credential_crypto.reset_cache()
    db.init_db()
    yield path
    credential_crypto.reset_cache()


@pytest.fixture()
def qwen_enabled(monkeypatch):
    monkeypatch.setenv("CB_GATEWAY_PROVIDERS", "workbuddy,qwenwork")
    yield
    monkeypatch.delenv("CB_GATEWAY_PROVIDERS", raising=False)


def test_qwenwork_in_default_registry(monkeypatch):
    monkeypatch.delenv("CB_GATEWAY_PROVIDERS", raising=False)
    assert providers.enabled_provider_ids() == [
        "workbuddy",
        "workbuddy-i",
        "qwenwork",
        "qoder",
        "qoder-i",
        "traework",
        "loomy",
        "xiaohuanxiong",
    ]
    assert providers.get_provider("qwenwork") is not None
    assert "qwenwork" in providers._LOADED


def test_cosy_version_is_frozen():
    assert COSY_VERSION_FROZEN is True
    assert COSY_VERSION == "1.1.32"
    assert RSA_PUBLIC_KEY_PEM.startswith("-----BEGIN PUBLIC KEY-----")


def test_signing_path_strips_algo_and_query():
    assert cosy.signing_path(
        "https://gateway.qwenwork.cn/algo/api/v2/service/pro/sse/agent_chat_generation?FetchKeys=x"
    ) == "/api/v2/service/pro/sse/agent_chat_generation"


def test_cosy_md5_is_stable_with_injected_key():
    material = cosy.encrypt_user_info(
        uid="u1",
        name="n",
        email="e@x",
        access_token="tok",
        aes_key="0123456789abcdef",
        rsa_cipher_b64="RSAKEY",
    )
    token = cosy.generate_auth_token(
        material,
        url="https://gateway.qwenwork.cn/algo/api/v2/x?q=1",
        body="{}",
        timestamp=1700000000,
        request_id="aabbccddeeff00112233445566778899",
    )
    expected = hashlib.md5(token["sign_str"].encode("utf-8")).hexdigest()
    assert token["Authorization"] == f"Bearer COSY.{token['Authorization'].split('.')[1]}.{expected}"
    assert token["Cosy-Key"] == "RSAKEY"
    assert token["Cosy-User"] == "u1"
    assert "\nRSAKEY\n1700000000\n{}\n/api/v2/x" in token["sign_str"]


def test_aes_key_is_16_ascii_hex():
    key = cosy.new_aes_key()
    assert len(key) == 16
    assert all(ch in "0123456789abcdef" for ch in key)


def test_parse_credentials_official_shape():
    parsed = parse_credentials(
        {
            "token": "jwt-access",
            "refreshToken": "ory_rt_x",
            "expiresAt": "2026-08-25T14:09:38Z",
            "user": {"id": "uid-1", "name": "书虫", "email": "a@b"},
            "loginDeviceId": "dev-1",
        }
    )
    assert parsed["provider"] == "qwenwork"
    assert parsed["access_token"] == "jwt-access"
    assert parsed["refresh_token"] == "ory_rt_x"
    assert parsed["uid"] == "uid-1"
    assert parsed["extra"]["login_device_id"] == "dev-1"
    assert parsed["expires_at"] > 10_000_000_000


def test_parse_credentials_requires_token():
    with pytest.raises(ValueError):
        parse_credentials({"user": {"id": "1"}})


def test_qwenwork_quota_remaining_nested():
    from providers.qwenwork import _quota_remaining

    assert _quota_remaining({"quota": {"remaining": 88}}) == 88
    assert _quota_remaining({"plan": {"credits": 12}}) == 12
    assert _quota_remaining({"data": {"user": {}, "quota": {"balance": 3.5}}}) == 3.5
    assert _quota_remaining({"code": 0, "data": {"quota": {"remaining": 2098.8}}}) == 2098.8
    assert _quota_remaining({"foo": 1}) is None


def test_bind_qwenwork_when_enabled(qwen_enabled):
    key = {"default_channel": "qwenwork"}
    assert router.admit_model(key, "auto") == "auto"
    assert router.admit_model(key, "qwenwork/qwork-advanced") == "qwork-advanced"
    with pytest.raises(HTTPException) as err:
        router.admit_model(key, "glm-5.2")
    assert err.value.status_code == 400
    assert err.value.detail["error"]["code"] == "unknown_model"


def test_bind_qwenwork_disabled_is_unknown_channel(monkeypatch):
    monkeypatch.setenv("CB_GATEWAY_PROVIDERS", "workbuddy")
    with pytest.raises(HTTPException) as err:
        router.admit_model({"default_channel": "qwenwork"}, "qwenwork/qwork-advanced")
    assert err.value.status_code == 400
    assert err.value.detail["error"]["code"] == "unknown_channel"


def test_qwenwork_sources_do_not_touch_workbuddy_stack():
    root = Path(__file__).resolve().parents[1] / "providers" / "qwenwork"
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "copilot.tencent.com" not in text
        assert "import fingerprint" not in text
        assert "from fingerprint" not in text
        assert "X-IDE-Type" not in text


def test_qwenwork_auth_dirs_ignore_workbuddy_cb_auth_dir(monkeypatch, tmp_path):
    qdir = tmp_path / "qwen-auth"
    qdir.mkdir()
    wb = tmp_path / "workbuddy-auth"
    wb.mkdir()
    monkeypatch.setenv("CB_QWENWORK_AUTH_DIR", str(qdir))
    monkeypatch.setenv("CB_AUTH_DIR", str(wb))
    dirs = [path.resolve() for path in qwenwork_auth_dirs()]
    assert qdir.resolve() in dirs
    assert wb.resolve() not in dirs


def test_envelope_error_from_outer_400():
    raw = '{"headers":{},"body":"{\\"code\\":\\"400\\",\\"message\\":\\"Invalid agent chat JSON body\\"}","statusCodeValue":400}'
    assert "Invalid agent chat JSON body" in (envelope_error(raw) or "")
    assert unwrap_sse_payload(raw) == []


def test_unwrap_outer_sse_envelope():
    inner = '{"id":"1","choices":[{"delta":{"content":"hi"}}]}'
    payloads = unwrap_sse_payload('{"headers":{},"body":%s,"statusCodeValue":200}' % inner)
    assert payloads == [inner]
    assert unwrap_sse_payload("[DONE]") == []
    assert unwrap_sse_payload("{}") == []
    assert unwrap_sse_payload(inner) == [inner]


def test_usage_is_read_from_stream_payload():
    usage, finish = usage_from_payload(
        '{"choices":[{"finish_reason":"tool_calls","delta":{}}],"usage":{"prompt_tokens":12,"completion_tokens":3,"total_tokens":15}}'
    )
    assert usage["prompt_tokens"] == 12
    assert usage["completion_tokens"] == 3
    assert finish == "tool_calls"
    assert usage_from_payload("not-json") == ({}, "")


def _qwenwork_envelope(body: str | dict | list | None, *, status: int = 200) -> str:
    return json.dumps({"headers": {}, "body": body, "statusCodeValue": status, "statusCode": "OK"})


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("case", [
    "wrapped-empty-choices", "wrapped-missing-choices", "bare-before-done", "bare-after-done",
    "wrapped-raw-usage", "bare-raw-usage", "nested-raw-usage", "invalid-raw-usage",
    "empty-envelopes", "metrics-at-eof", "usage-before-content", "unknown-after-done",
    "unknown-after-literal-done", "unknown-after-finish",
    "wrapped-unknown", "usage-with-unknown-key", "usage-with-null-choices", "usage-not-object",
    "usage-with-bool-count", "usage-with-mixed-invalid-count", "429-after-done", "retry-after-usage", "exhausted-after-usage",
    "retry-after-finish-with-usage",
    "unexpected-finish-with-usage", "wrapped-unexpected-finish-with-usage", "finish-without-delta",
    "unexpected-chunk-with-delta", "invalid-finish-type", "empty-envelope-with-usage",
    "empty-envelope-with-usage-no-terminal", "empty-envelope-with-usage-429", "unexpected-finish-429",
    "tool-delta-and-finish-with-usage",
    "outer-usage-on-chunk", "inner-usage-overrides-outer",
    "provider-metadata-on-finish-usage",
    "provider-finish-without-delta",
    "empty-delta-usage", "empty-delta-usage-merge", "empty-delta-usage-before-forwarded",
    "empty-delta-cached-details", "retry-before-empty-delta-cached-details",
    "invalid-overwrite-empty-delta-cached-details",
    "retry-after-empty-delta-usage", "error-after-empty-delta-usage",
    "message-only-content", "message-only-tool-call", "message-only-reasoning",
    "content-after-wrapped-done", "content-after-literal-done", "late-chunk-after-output",
])
def test_qwenwork_sse_trailers(monkeypatch, stream, case):
    from contextlib import asynccontextmanager

    import httpx
    from providers.qwenwork import chat

    usage = {"prompt_tokens": 32, "completion_tokens": 17, "total_tokens": 49, "credit": 1.5}
    stale_usage = {"prompt_tokens": 999, "credit": 99}
    content = {"id": "1", "object": "chat.completion.chunk",
               "choices": [{"index": 0, "delta": {"content": "Hi!"}, "finish_reason": None}]}
    finish = {"id": "1", "object": "chat.completion.chunk",
              "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
    head = [_qwenwork_envelope(json.dumps(item)) for item in (content, finish)]
    done = _qwenwork_envelope("[DONE]")
    metrics = '{"firstTokenDuration":669,"serverDuration":17,"totalDuration":909}'
    trailer = {"usage": usage}
    bare = json.dumps(trailer)
    wrapped = _qwenwork_envelope(json.dumps({"id": "1", "object": "chat.completion.chunk", **trailer}))
    empty_choices = {"id": "1", "object": "chat.completion.chunk", "choices": [], **trailer,
                     # Live QwenWork usage trailers also carry provider metadata.
                     "raw_usage": {"data": usage}, "sub_usages": [], "metadata": {}, "agent": {}}
    rate_limit = _qwenwork_envelope(None, status=429)
    finish_only = {"choices": [{"finish_reason": "stop"}], "usage": stale_usage}
    unexpected_finish = {**finish_only, "unexpected": True}
    empty_with_usage = {**json.loads(_qwenwork_envelope(None)), "usage": stale_usage}
    expected_error = None
    expected_accounts = [1]
    prior_chunks = [content, finish]
    has_prior_usage = True
    expected_frames = None
    deferred_usage = usage
    attempts = [head + [bare, done, metrics]]
    empty_delta = {**finish, "choices": [{"index": 0, "delta": {}, "finish_reason": None}]}
    if case == "empty-delta-usage":
        attempts = [[head[0], json.dumps({**empty_delta, "usage": usage}), "[DONE]"]]
        expected_frames = [content]
    elif case == "empty-delta-usage-merge":
        content = {**content, "usage": {"prompt_tokens": 32, "credit": 99}}
        empty1 = {**empty_delta, "usage": {"prompt_tokens": 32, "credit": 99}}
        deferred_usage = {"completion_tokens": 17, "total_tokens": 49, "credit": 1.5}
        empty2 = {**empty_delta, "usage": deferred_usage}
        attempts = [[json.dumps(content), json.dumps(empty1), _qwenwork_envelope(empty2), done, metrics]]
        expected_frames = [content]
    elif case.endswith("empty-delta-cached-details"):
        deferred_usage = {"prompt_tokens": 10, "prompt_tokens_details": {"cached_tokens": 7}}
        content = {**content, "usage": {"prompt_tokens": 10}}
        usage = {**content["usage"], **deferred_usage}
        attempts = [[json.dumps(content), json.dumps({**empty_delta, "usage": usage}), "[DONE]"]]
        expected_frames = [content]
        if case.startswith("retry-"):
            attempts.insert(0, [json.dumps({**empty_delta, "usage": {
                **stale_usage, "prompt_tokens_details": {"cached_tokens": 900},
            }}), rate_limit])
            expected_accounts = [1, 2]
        elif case.startswith("invalid-overwrite-"):
            attempts[0].insert(-1, json.dumps({**empty_delta, "usage": {
                "prompt_tokens": True, "prompt_tokens_details": {"cached_tokens": 900},
            }}))
    elif case == "empty-delta-usage-before-forwarded":
        empty = {**empty_delta, "usage": stale_usage}
        finish = {**finish, "usage": usage}
        attempts = [[head[0], json.dumps(empty), json.dumps(finish), done]]
        expected_frames = [content, finish]
        deferred_usage = None
    elif case == "retry-after-empty-delta-usage":
        attempts = [[json.dumps({**empty_delta, "usage": stale_usage}), rate_limit],
                    [head[0], json.dumps({**empty_delta, "usage": usage}), done]]
        expected_accounts = [1, 2]
        expected_frames = [content]
    elif case == "error-after-empty-delta-usage":
        attempts = [[head[0], json.dumps({**empty_delta, "usage": usage}), done, rate_limit]]
        prior_chunks = [content]
        expected_error = 429
    elif case == "empty-envelope-with-usage":
        attempts = [[head[0], json.dumps(empty_with_usage), head[1], done, metrics]]
    elif case == "tool-delta-and-finish-with-usage":
        call = {"id": "call_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
        content = {"choices": [{"delta": {"tool_calls": [{"index": 0, **call}]}}]}
        finish = {"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "usage": usage}
        attempts = [[json.dumps(content), _qwenwork_envelope(finish), metrics]]
    elif case == "outer-usage-on-chunk":
        attempts = [[json.dumps({**json.loads(_qwenwork_envelope(content)), "usage": usage}),
                     head[1], done, metrics]]
        content = {**content, "usage": usage}
    elif case == "provider-metadata-on-finish-usage":
        finish = {**finish, "usage": usage,
                  "raw_usage": {"data": usage}, "sub_usages": []}
        attempts = [[head[0], _qwenwork_envelope(json.dumps(finish)), done, metrics]]
    elif case == "provider-finish-without-delta":
        finish = {"id": "1", "object": "chat.completion.chunk",
                  "choices": [{"index": 0, "finish_reason": "stop"}],
                  "usage": usage, "raw_usage": {"data": usage}}
        attempts = [[head[0], _qwenwork_envelope(json.dumps(finish)), done, metrics]]
    elif case == "inner-usage-overrides-outer":
        inner_usage = {"completion_tokens": 17, "total_tokens": 49, "credit": 1.5}
        inner = {**finish, "usage": inner_usage}
        outer = {**json.loads(_qwenwork_envelope(json.dumps(inner))),
                 "usage": {"prompt_tokens": 32, "completion_tokens": 999, "credit": 99}}
        attempts = [[head[0], json.dumps(outer), done, metrics]]
        finish = {**finish, "usage": usage}
    elif case.startswith("message-only-"):
        message = {
            "message-only-content": {"content": "unsupported"},
            "message-only-tool-call": {"tool_calls": [{"id": "call_1", "type": "function",
                                                       "function": {"name": "lookup", "arguments": "{}"}}]},
            "message-only-reasoning": {"reasoning_content": "unsupported"},
        }[case]
        message = {"object": "chat.completion", "choices": [{
            "message": {"role": "assistant", **message}, "finish_reason": "stop",
        }], "usage": stale_usage}
        attempts = [[_qwenwork_envelope(message), done]]
        prior_chunks = []
        has_prior_usage = False
        expected_error = 502
    elif case in {"content-after-wrapped-done", "content-after-literal-done", "late-chunk-after-output"}:
        terminal = "[DONE]" if case == "content-after-literal-done" else done
        late = {"choices": [{"delta": {"content": "late"}, "finish_reason": None}], "usage": stale_usage}
        prior_chunks = [content] if case == "late-chunk-after-output" else []
        prefix = head[:1] if prior_chunks else []
        attempts = [prefix + [terminal, bare, metrics, json.dumps(late)]]
        has_prior_usage = bool(prior_chunks)
        expected_error = 502
    elif case in {
        "unexpected-finish-with-usage", "wrapped-unexpected-finish-with-usage", "finish-without-delta",
        "unexpected-chunk-with-delta", "invalid-finish-type",
        "empty-envelope-with-usage-no-terminal", "empty-envelope-with-usage-429", "unexpected-finish-429",
    }:
        bad = {
            "unexpected-finish-with-usage": json.dumps(unexpected_finish),
            "wrapped-unexpected-finish-with-usage": _qwenwork_envelope(unexpected_finish),
            "finish-without-delta": json.dumps(finish_only),
            "unexpected-chunk-with-delta": json.dumps({**finish, "usage": stale_usage, "unexpected": True}),
            "invalid-finish-type": json.dumps({"choices": [{"delta": {}, "finish_reason": True}], "usage": stale_usage}),
            "empty-envelope-with-usage-no-terminal": json.dumps({**empty_with_usage, "choices": finish["choices"]}),
            "empty-envelope-with-usage-429": json.dumps({**empty_with_usage, "statusCodeValue": 429}),
            "unexpected-finish-429": json.dumps({**unexpected_finish, "statusCodeValue": 429}),
        }[case]
        prior_chunks = [content]
        has_prior_usage = False
        attempts = [[head[0], bad]]
        expected_error = 429 if case.endswith("-429") else 502
    elif case == "wrapped-raw-usage":
        attempts = [head + [_qwenwork_envelope({"choices": [], "raw_usage": usage}), done, metrics]]
    elif case == "nested-raw-usage":
        attempts = [head + [_qwenwork_envelope({"raw_usage": {"data": usage}, "sub_usages": []}), done, metrics]]
    elif case == "bare-raw-usage":
        attempts = [head + [json.dumps({"raw_usage": usage}), done, metrics]]
    elif case == "wrapped-empty-choices":
        attempts = [head + [_qwenwork_envelope(json.dumps(empty_choices)), done, metrics]]
    elif case == "wrapped-missing-choices":
        attempts = [head + [wrapped, done, metrics]]
    elif case == "bare-after-done":
        attempts = [head + ["[DONE]", bare, metrics]]
    elif case == "empty-envelopes":
        attempts = [head + [wrapped, done, "{}", '{"headers":{},"statusCodeValue":200}'] + [
            _qwenwork_envelope(body) for body in (None, "", "  ", " null ", "{}", {}, [])
        ] + [metrics]]
    elif case == "metrics-at-eof":
        attempts = [head + [wrapped, metrics]]
    elif case == "usage-before-content":
        attempts = [[wrapped] + head + [done, metrics]]
    elif case in {"retry-after-usage", "exhausted-after-usage", "retry-after-finish-with-usage"}:
        if case == "retry-after-finish-with-usage":
            first_frames = [json.dumps({**finish, "usage": stale_usage})]
        else:
            first_frames = [
                _qwenwork_envelope(json.dumps({"choices": [], "usage": stale_usage})),
                json.dumps({"usage": stale_usage}),
            ]
        attempts = [first_frames + [rate_limit]]
        if case != "exhausted-after-usage":
            attempts.append(head + [wrapped, done, metrics])
            expected_accounts = [1, 2]
        else:
            expected_error = 429
            prior_chunks = []
            has_prior_usage = False
    elif case != "bare-before-done":
        unknown = '{"unexpected":true}'
        bad = {
            "invalid-raw-usage": json.dumps({"choices": [], "raw_usage": {"total_tokens": True}}),
            "unknown-after-done": unknown,
            "unknown-after-literal-done": unknown,
            "unknown-after-finish": unknown,
            "wrapped-unknown": _qwenwork_envelope('{"unexpected":true}'),
            "usage-with-unknown-key": json.dumps({"usage": stale_usage, "unexpected": True}),
            "usage-with-null-choices": _qwenwork_envelope(json.dumps({"choices": None, "usage": stale_usage})),
            "usage-not-object": json.dumps({"choices": [], "usage": [32, 17, 49]}),
            "usage-with-bool-count": json.dumps({"usage": {"prompt_tokens": True}}),
            "usage-with-mixed-invalid-count": json.dumps({"choices": [], "usage": {
                "prompt_tokens": True, "completion_tokens": 4, "credit": 0,
            }}),
            "429-after-done": rate_limit,
        }[case]
        terminal = {"unknown-after-literal-done": ["[DONE]"], "unknown-after-finish": []}.get(case, [done])
        attempts = [head + [wrapped] + terminal + [bad]]
        expected_error = 429 if case == "429-after-done" else 502

    logs, accounts, failed, succeeded = [], [], [], []
    logged_usage = []
    log_request = chat._log

    def log_with_usage(*args, **kwargs):
        logged_usage.append(kwargs.get("usage"))
        log_request(*args, **kwargs)

    @asynccontextmanager
    async def slot(account):
        accounts.append(account["id"])
        yield

    def respond(_request):
        wire = "".join(("event: finish\n" if frame == metrics else "") + f"data: {frame}\n\n"
                       for frame in attempts[len(accounts) - 1])
        return httpx.Response(200, text=wire)

    async def pick(tried):
        return {"id": len(tried) + 1, "name": "synthetic"}

    client = httpx.AsyncClient
    monkeypatch.setattr(chat.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat, "_packed_request", lambda *args: ("https://upstream.test/chat", {}, "{}"))
    monkeypatch.setattr(chat.rate_limiter, "account_slot", slot)
    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", lambda channel: len(attempts))
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda *args: failed.append(args))
    monkeypatch.setattr(chat.auth_manager, "mark_account_success", succeeded.append)
    monkeypatch.setattr(chat.db, "record_request", logs.append)
    monkeypatch.setattr(chat, "_log", log_with_usage)

    async def run():
        kind, result = await chat.chat_completions({"model": "deepseek-flash", "stream": stream}, None)
        if not stream:
            assert kind == ("error" if expected_error else "json"), result
            return result
        assert kind == "stream"
        return [frame.decode().strip().removeprefix("data: ") async for frame in result]

    output = asyncio.run(run())
    assert accounts == expected_accounts
    if expected_error:
        assert succeeded == []
        assert failed == [(1, expected_error)]
        if stream:
            assert output[:-1] == [json.dumps(item) for item in prior_chunks]
            detail = json.loads(output[-1])
        else:
            status, detail = output
            assert status == expected_error
        assert detail["error"]["status"] == expected_error
        assert detail["error"]["message"] == ("HTTP 429" if expected_error == 429 else "Malformed upstream stream")
        assert detail["error"]["type"] == ("rate_limit_error" if expected_error == 429 else "server_error")
        expected_counts = (32, 17, 49, 1.5) if stream and has_prior_usage else (0, 0, 0, None)
        assert len(logs) == 1
        assert logs[0]["finish_reason"] == "error"
        assert logs[0]["status_code"] == expected_error
    else:
        assert succeeded == [expected_accounts[-1]]
        retried = len(expected_accounts) > 1
        assert failed == ([(1, 429)] if retried else [])
        no_usage = case == "empty-envelope-with-usage"
        tool_call = case == "tool-delta-and-finish-with-usage"
        finish_reason = finish["choices"][0]["finish_reason"]
        if stream:
            assert output[-1] == "[DONE]"
            frames = [json.loads(frame) for frame in output[:-1]]
            if expected_frames is not None:
                assert frames[:len(expected_frames)] == expected_frames
                deferred = frames[len(expected_frames):]
                if deferred_usage is None:
                    assert deferred == []
                else:
                    assert len(deferred) == 1
                    assert deferred[0].get("choices", []) == []
                    assert deferred[0]["usage"] == deferred_usage
            else:
                assert frames[:2] == [content, finish]
                if no_usage or tool_call or case in {"outer-usage-on-chunk", "inner-usage-overrides-outer",
                                                       "provider-metadata-on-finish-usage", "provider-finish-without-delta"}:
                    assert len(frames) == 2
                else:
                    assert len(frames) == 3
                    assert frames[2]["usage"] == usage
                    if case in {"wrapped-raw-usage", "bare-raw-usage", "nested-raw-usage"}:
                        assert "raw_usage" not in frames[2]
                    if case == "wrapped-empty-choices":
                        assert frames[2]["raw_usage"] == {"data": usage}
                    if case in {"wrapped-empty-choices", "wrapped-raw-usage"}:
                        assert frames[2]["choices"] == []
                    else:
                        assert "choices" not in frames[2]
        else:
            choice = output["choices"][0]
            assert choice["message"]["content"] == ("" if tool_call else "Hi!")
            if tool_call:
                assert choice["message"]["tool_calls"] == [call]
            assert choice["finish_reason"] == finish_reason
            assert output["usage"] == ({"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
                                       if no_usage else usage)
        if not stream and retried:
            assert len(logs) == 2
            retry = logs[0]
            assert (retry["account_id"], retry["status_code"], retry["finish_reason"]) == (1, 429, "retry")
            assert (retry["prompt_tokens"], retry["completion_tokens"], retry["total_tokens"], retry["credit"]) == (0, 0, 0, None)
            assert not retry["increment_usage"]
        else:
            assert len(logs) == 1
        assert (logs[-1]["account_id"], logs[-1]["status_code"], logs[-1]["finish_reason"]) == (
            expected_accounts[-1], 200, finish_reason,
        )
        if case.endswith("empty-delta-cached-details"):
            assert logged_usage == ([None] if retried and not stream else []) + [usage]
            expected_counts = (10, 0, 10, None)
        else:
            expected_counts = (0, 0, 0, None) if no_usage else (32, 17, 49, 1.5)
    log = logs[-1]
    assert log["increment_usage"]
    assert (log["prompt_tokens"], log["completion_tokens"], log["total_tokens"], log["credit"]) == expected_counts


@pytest.mark.parametrize("case", [
    "reviewer", "late-trailer", "partial-trailer", "multiple", "failure",
    "trimmed-trailer-details", "zero-credit", "nested-types",
    "no-final-anchor-trailer", "no-final-anchor-empty-delta", "never-had-an-anchor",
    "credit-anchor", "invalid-inner-metrics", "float-inner-zero", "invalid-trailer-credits",
])
def test_qwenwork_interleaved_usage(monkeypatch, isolated_db, case):
    from contextlib import asynccontextmanager

    import httpx
    from providers.qwenwork import chat
    from providers.usage import StreamUsage, credit_amount, token_counts

    client_usage = StreamUsage()

    def counts(prompt, cached, **extra):
        return {"prompt_tokens": prompt, "prompt_tokens_details": {"cached_tokens": cached}, **extra}

    content = {"choices": [{"delta": {"content": "Hello"}, "finish_reason": None}]}
    empty = {"choices": [{"delta": {}, "finish_reason": None}], "usage": counts(10, 5)}
    trailer = {"choices": [], "usage": counts(11, 6)}
    finish = {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": counts(12, 7)}
    expected = finish["usage"]
    source = [content, empty, trailer, finish, "[DONE]"]
    expected_frames = [content, finish]
    if case == "late-trailer":
        source = [content, empty, finish, "[DONE]", trailer]
        expected = trailer["usage"]
        expected_frames.append(trailer)
    elif case == "partial-trailer":
        empty["usage"]["total_tokens"] = 40
        trailer.update(id="partial", usage=counts(11, 6, completion_tokens=4))
        remaining_trailer = {**trailer, "usage": {"completion_tokens": 4}}
        supplement = {"choices": [], "usage": {"total_tokens": 40}}
        expected = counts(12, 7, completion_tokens=4, total_tokens=40)
        expected_frames.extend((remaining_trailer, supplement))
    elif case == "multiple":
        trailer.update(id="early", usage=counts(11, 6, completion_tokens=4, credit=1))
        empty["usage"]["credit"] = 2
        late = {"id": "late", "choices": [], "usage": {"prompt_tokens": 13, "total_tokens": 20, "credit": 3}}
        last_empty = {**empty, "usage": counts(12, 8)}
        source = [content, trailer, empty, finish, late, last_empty, "[DONE]"]
        expected = counts(12, 8, completion_tokens=4, total_tokens=20, credit=3)
        expected_frames.extend((
            {**trailer, "usage": {"completion_tokens": 4}},
            {**late, "usage": {"total_tokens": 20, "credit": 3}},
            # The changed details need a parser anchor, not a second charge.
            {"choices": [], "usage": counts(12, 8)},
        ))
    elif case == "trimmed-trailer-details":
        trailer.update(id="trimmed")
        last_content = {"choices": [{"delta": {"content": " again"}}], "usage": {"prompt_tokens": 12}}
        source = [content, trailer, last_content, "[DONE]"]
        expected = counts(12, 6)
        expected_frames = [content, last_content, {**trailer, "usage": expected}]
    elif case == "zero-credit":
        content["usage"] = {"credit": False}
        expected = {"credit": 0}
        source = [content, {**empty, "usage": expected}, "[DONE]"]
        expected_frames = [{"choices": content["choices"]}, {"choices": [], "usage": expected}]
    elif case == "nested-types":
        details = {"cached_tokens": 6, "samples": [0, {"value": 1}]}
        content["usage"] = {"prompt_tokens": 12, "prompt_tokens_details": {
            **details, "samples": [False, {"value": True}],
        }, "other_details": [1]}
        deferred = {"prompt_tokens_details": details, "credit": 0}
        expected = {"prompt_tokens": 12, "other_details": [1.0], **deferred}
        source = [content, {**empty, "usage": expected}, "[DONE]"]
        expected_frames = [content, {"choices": [], "usage": deferred}]
    elif case.startswith("no-final-anchor-"):
        # An invalid later count cannot erase a real zero from either source.
        buffered = trailer if case.endswith("trailer") else empty
        buffered["usage"]["prompt_tokens"] = 0
        last_content = {"choices": [{"delta": {"content": " again"}}]}
        source = [content, buffered, {**last_content, "usage": {"prompt_tokens": False}}, "[DONE]"]
        expected = buffered["usage"]
        expected_frames = [content, last_content, {"choices": [], "usage": expected}]
    elif case == "never-had-an-anchor":
        expected = {"prompt_tokens_details": {"cached_tokens": 6}}
        last_content = {"choices": [{"delta": {"content": " again"}}], "usage": None}
        source = [{**content, "usage": {**expected, "prompt_tokens": False, "credit": None}},
                  {**empty, "usage": {"prompt_tokens_details": {"cached_tokens": 99}}}, last_content, "[DONE]"]
        expected_frames = [{**content, "usage": expected}, last_content]
    elif case == "credit-anchor":
        content["usage"] = {"points_consumed": "1.25"}
        expected = {**content["usage"], "prompt_tokens_details": {"cached_tokens": 6}}
        source = [content, {**empty, "usage": expected}, "[DONE]"]
        expected_frames = [content, {"choices": [], "usage": expected}]
    elif case == "invalid-inner-metrics":
        expected = counts(0, 6, completion_tokens=4, total_tokens=4, credit="0.50", points_consumed=1.25)
        inner = {**content, "usage": {
            "prompt_tokens": False, "completion_tokens": "4", "total_tokens": 4.0,
            "credit": "NaN", "points_consumed": [],
        }}
        source = [{**json.loads(_qwenwork_envelope(inner)), "usage": expected}, "[DONE]"]
        expected_frames = [{**content, "usage": expected}]
    elif case == "float-inner-zero":
        content["usage"] = {"prompt_tokens": 10, "completion_tokens": 7}
        empty["usage"] = counts(10, 6)
        last_content = {"choices": [{"delta": {"content": " again"}}], "usage": {"completion_tokens": 0.0}}
        envelope = {**json.loads(_qwenwork_envelope(last_content)), "usage": {"completion_tokens": 0}}
        source = [content, empty, envelope, "[DONE]"]
        expected = counts(10, 6, completion_tokens=0)
        expected_frames = [
            content,
            {**last_content, "usage": {"completion_tokens": 0}},
            {"choices": [], "usage": {"completion_tokens": 0, "prompt_tokens_details": {"cached_tokens": 6}}},
        ]
    elif case == "invalid-trailer-credits":
        content["usage"] = {"credit": "0.50", "points_consumed": 1.25}
        expected = {**content["usage"], **trailer["usage"]}
        source = [content, "[DONE]", {**trailer, "usage": {**trailer["usage"],
                                                        "credit": False, "points_consumed": -1}}]
        expected_frames = [content, trailer]
    elif case == "failure":
        trailer["usage"]["credit"] = 99
        empty["usage"]["total_tokens"] = 99
        source.append(_qwenwork_envelope(None, status=429))

    def respond(_request):
        wire = "".join(f"data: {frame if isinstance(frame, str) else json.dumps(frame)}\n\n" for frame in source)
        return httpx.Response(200, text=wire)

    @asynccontextmanager
    async def slot(_account):
        yield

    async def pick(tried):
        assert not tried
        return {"id": 1, "name": "synthetic"}

    logged_usage, records = [], []
    log_request = chat._log

    def log_with_usage(*args, **kwargs):
        logged_usage.append(kwargs.get("usage"))
        log_request(*args, **kwargs)

    client = httpx.AsyncClient
    monkeypatch.setattr(chat.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat, "_packed_request", lambda *args: ("https://upstream.test/chat", {}, "{}"))
    monkeypatch.setattr(chat.rate_limiter, "account_slot", slot)
    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", lambda channel: 1)
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda *args: None)
    monkeypatch.setattr(chat.auth_manager, "mark_account_success", lambda *args: None)
    monkeypatch.setattr(chat.db, "record_request", records.append)
    monkeypatch.setattr(chat, "_log", log_with_usage)

    def assert_integer_zero(usage):
        count = usage["completion_tokens"]
        assert type(count) is int and count == 0

    async def run():
        kind, result = await chat.chat_completions({"model": "deepseek-flash"}, None)
        if case == "float-inner-zero":
            assert kind == "json"
            assert_integer_zero(result["usage"])
            assert result["usage"]["prompt_tokens_details"] == {"cached_tokens": 6}
        if case == "failure":
            assert kind == "error"
            assert result[0] == 429
        else:
            assert kind == "json"
            assert result["usage"] == expected

        kind, result = await chat.chat_completions({"model": "deepseek-flash", "stream": True}, None)
        assert kind == "stream"
        frames = [frame async for frame in result]
        if case == "float-inner-zero":
            # Inspect the wire before the reader can sanitize invalid counts.
            for frame in frames[1:3]:
                assert_integer_zero(json.loads(frame.removeprefix(b"data: "))["usage"])
            assert json.loads(frames[2].removeprefix(b"data: "))["usage"]["prompt_tokens_details"] == {"cached_tokens": 6}
        if case != "failure":
            response = httpx.Response(200, content=b"".join(frames))
            async for chunk in chat._read_sse(response, (), streaming=True):
                client_usage.observe(f"data: {chunk.text}")
        return [frame.decode().strip().removeprefix("data: ") for frame in frames]

    output = asyncio.run(run())
    if case == "failure":
        assert [json.loads(frame) for frame in output[:-1]] == expected_frames
        detail = json.loads(output[-1])
        assert detail["error"]["status"] == 429
        assert "usage" not in detail
        assert [(row["stream"], row["status_code"], row["finish_reason"]) for row in records] == [
            (0, 429, "error"), (1, 429, "error"),
        ]
        return

    assert logged_usage == [expected, expected]
    if case == "float-inner-zero":
        for usage in [client_usage.usage, *logged_usage]:
            assert_integer_zero(usage)
            assert usage["prompt_tokens_details"] == {"cached_tokens": 6}
    assert [(row["stream"], row["status_code"]) for row in records] == [(0, 200), (1, 200)]
    for row in records:
        assert row["increment_usage"]
        assert (row["prompt_tokens"], row["completion_tokens"], row["total_tokens"]) == token_counts(expected)
        assert row["credit"] == credit_amount(expected)
    assert client_usage.counts == token_counts(expected)
    assert credit_amount(client_usage.usage) == credit_amount(expected)
    assert client_usage.usage == expected
    if case == "nested-types":
        samples = client_usage.usage["prompt_tokens_details"]["samples"]
        assert type(samples[0]) is int and type(samples[1]["value"]) is int
    assert output[-1] == "[DONE]"
    frames = [json.loads(frame) for frame in output[:-1]]
    assert frames == expected_frames
    if case in {"trimmed-trailer-details", "credit-anchor"}:
        # Compare actual consumer results with and without the repeated anchor.
        before = StreamUsage()
        for frame in output[:-2]:
            before.observe(f"data: {frame}")
        assert len(frames[-1]["usage"]) == 2
        assert "prompt_tokens_details" not in before.usage
        assert client_usage.counts == before.counts
        assert credit_amount(client_usage.usage) == credit_amount(before.usage)
        assert client_usage.usage["prompt_tokens_details"] == {"cached_tokens": 6}


@pytest.mark.parametrize(("usage", "expected"), [
    ({"completion_tokens": 0.0, "prompt_tokens": 0}, ("prompt_tokens", 0)),
    ({"credit": False, "points_consumed": "1.25"}, ("points_consumed", "1.25")),
    ({"completion_tokens": 0.0, "credit": False}, ("total_tokens", 17)),
])
def test_qwenwork_usage_anchor_skips_invalid_candidates(usage, expected):
    from providers.qwenwork.chat import _usage_anchor

    # _read_sse normally cleans these values before anchor selection.
    anchor = _usage_anchor(usage, ("total_tokens", 17))
    assert anchor == expected
    assert type(anchor[1]) is type(expected[1])


def test_static_models_include_live_and_legacy_ids():
    assert "pro" in STATIC_MODELS
    assert "flash" in STATIC_MODELS
    assert "qwen3.8-max-preview" in STATIC_MODELS
    assert "qwork-advanced" in STATIC_MODELS
    assert "qwork-auto" in STATIC_MODELS
    assert "qwork-ultimate" in STATIC_MODELS


def test_translate_model_sends_official_tier_keys():
    assert translate_model("qwork-advanced") == "qwork-advanced"
    assert translate_model("auto") == "qwork-advanced"
    assert translate_model("pro") == "qwork-advanced"
    assert translate_model("advanced") == "qwork-advanced"
    assert translate_model("qwork-auto") == "qwork-auto"
    assert translate_model("flash") == "qwork-auto"
    assert translate_model("qwork-ultimate") == "qwork-ultimate"
    assert translate_model("ultimate") == "qwork-ultimate"
    assert translate_model("qwork-lite") == "qwork-lite"


def test_parse_qwenwork_supplier_models():
    from providers.qwenwork.models import parse_supplier_models

    models = parse_supplier_models(
        {
            "qwork": [
                {"key": "pro", "display_name": "高级", "enable": True},
                {"key": "flash", "display_name": "标准", "enable": True},
                {"key": "hidden", "display_name": "x", "enable": False},
            ]
        }
    )
    ids = {item["id"] for item in models}
    assert ids == {"pro", "flash"}
    assert next(item["name"] for item in models if item["id"] == "pro") == "高级"


@pytest.mark.parametrize(
    ("controls", "expected"),
    [
        ({}, False),
        ({"reasoning_effort": "high"}, True),
        ({"thinking": {"type": "enabled"}}, True),
        ({"reasoning_effort": "none"}, False),
        ({"enable_thinking": False}, False),
    ],
)
def test_qwenwork_build_body_applies_reasoning_switch(controls, expected):
    body, _, _ = build_body({
        "model": "qwork-advanced",
        "messages": [{"role": "user", "content": "hello"}],
        **controls,
    })

    assert body["chat_context"]["extra"]["modelConfig"]["is_reasoning"] is expected
    assert body["model_config"]["is_reasoning"] is expected
    assert body["model_config"]["key"] == "qwork-advanced"
    assert body["business"] == {
        "product": "qoder_work",
        "type": "agent",
        "version": "1",
        "feature_switches": {},
    }
    assert body["chat_context"]["extra"]["modelConfig"]["key"] == "qwork-advanced"
    assert body["chat_context"]["text"] == body["chat_context"]["extra"]["originalContent"] == "hello"
    assert body["chat_context"]["imageUrls"] is None


def test_qwenwork_build_body_preserves_supported_user_and_tool_images():
    payload = {
        "model": "qwork-advanced",
        "messages": [
            {"role": "system", "content": [{"type": "text", "text": "rules"}, {
                "type": "image_url", "image_url": {"url": "https://secret.example/system.png"},
            }]},
            {"role": "user", "content": [
                {"type": "text", "text": "before"},
                {"type": "image_url", "image_url": {"url": "https://example.test/user.png"}},
                {"type": "text", "text": "after"},
            ]},
            {"role": "tool", "tool_call_id": "call-1", "content": [
                {"type": "text", "text": "tool before"},
                {"type": "image_url", "image_url": {"url": "https://example.test/tool.png"}},
            ]},
        ],
    }
    body, raw, _ = build_body(payload)

    assert json.loads(raw) == body
    assert body["system"] == "rules\n[image omitted]"
    assert body["messages"] == [
        {"role": "system", "content": "rules\n[image omitted]"},
        *payload["messages"][1:],
    ]
    assert body["chat_context"] == {
        "text": "before\nafter",
        "features": [],
        "extra": {"context": [], "modelConfig": {"key": "qwork-advanced", "is_reasoning": False},
                  "originalContent": "before\nafter"},
        "chatPrompt": "",
        "imageUrls": ["https://example.test/user.png", "https://example.test/tool.png"],
    }
    assert "secret.example" not in raw


def test_qwenwork_supplier_models_keep_structured_images():
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,c3ludGhldGlj"}}
    payload = {"model": "deepseek-flash", "messages": [{"role": "user", "content": [
        {"type": "text", "text": "inspect"}, image,
    ]}]}

    body, raw, resolved = build_body(payload)

    assert resolved == "deepseek-flash"
    assert body["model_config"]["is_vl"] is True
    assert body["messages"][0]["content"] == payload["messages"][0]["content"]
    assert body["chat_context"]["imageUrls"] == [image["image_url"]["url"]]
    assert image["image_url"]["url"] in raw

    body, raw, _ = build_body({**payload, "model": "qwork-lite"})
    assert body["model_config"]["is_vl"] is False
    assert body["messages"][0]["content"] == "inspect\n[image omitted]"
    assert body["chat_context"]["imageUrls"] is None


@pytest.mark.parametrize("model", ["pro", "flash"])
def test_qwenwork_legacy_pro_flash_keep_structured_images(model):
    payload = {
        "model": model,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": "inspect"},
            {"type": "image_url", "image_url": {"url": "https://example.test/image.png"}},
        ]}],
    }

    body, raw, resolved = build_body(payload)

    assert resolved in {"qwork-advanced", "qwork-auto"}
    assert body["messages"][0]["content"] == payload["messages"][0]["content"]
    assert body["chat_context"]["imageUrls"] == ["https://example.test/image.png"]
    assert json.loads(raw) == body


@pytest.mark.parametrize("model,vision", [("qwork-advanced", True), ("qwork-lite", False)])
def test_qwenwork_direct_mixed_content_bounds_unsupported_parts(model, vision):
    url = "https://example.test/prompt.png"
    image = {"type": "image_url", "image_url": {"url": url}}
    file_data = "data:application/octet-stream;base64," + "ZmFrZQ==" * 10000
    long_text = "visible " * 10000
    content = [
        {"type": "text", "content": "before"},
        {"type": "input_file", "text": "not a text part", "file_data": file_data},
        image,
        {"content": {"image": file_data}},
        {"type": "input_text", "text": "", "value": "after"},
        {"type": "output_text", "text": long_text},
    ]
    _, raw, _ = build_body({"model": model, "messages": [{"role": "user", "content": content}]})

    body = json.loads(raw)
    actual = body["messages"][0]["content"]
    texts = ["before", "[unsupported content]", "[unsupported content]", "after", long_text[:16 * 1024]]
    if vision:
        expected = [{"type": "text", "text": text} for text in texts]
        expected.insert(2, image)
        assert actual == expected
    else:
        texts.insert(2, "[image omitted]")
        assert actual == "\n".join(texts).strip()
        assert url not in raw
    context = body["chat_context"]
    assert context["text"] == context["extra"]["originalContent"] == "\n".join(texts).strip()
    assert context["imageUrls"] == ([url] if vision else None)
    assert "data:application" not in raw and "ZmFrZQ==" not in raw
    assert "not a text part" not in raw


@pytest.mark.parametrize("model,vision", [("qwork-advanced", True), ("qwork-lite", False)])
def test_qwenwork_build_body_mixed_tool_without_user(model, vision):
    url = "data:image/png;base64,c3ludGhldGlj"
    tool = {"role": "tool", "tool_call_id": "call-1", "content": [
        {"type": "text", "text": "tool result"},
        {"type": "image_url", "image_url": {"url": url, "detail": "high"}},
    ]}
    body, raw, _ = build_body({"model": model, "messages": [tool]})

    assert json.loads(raw) == body
    context = body["chat_context"]
    assert context["text"] == context["extra"]["originalContent"] == ("tool result" if vision else "")
    assert context["imageUrls"] == ([url] if vision else None)
    assert body["messages"] == ([tool] if vision else [{**tool, "content": "tool result\n[image omitted]"}])
    if not vision:
        assert url not in raw


def test_build_body_maps_legacy_ids_to_official_keys():
    body, _, model = build_body({
        "model": "pro",
        "messages": [{"role": "user", "content": "hello"}],
    })
    assert model == "qwork-advanced"
    assert body["model_config"]["key"] == "qwork-advanced"
    headers = static_headers(model, "req-1", "dev-machine")
    assert headers["x-model-key"] == "qwork-advanced"
    assert headers["X-Model-Key"] == "qwork-advanced"
    assert headers["x-internal-model-key"] == "qwork-advanced"
    assert headers["Cosy-Version"] == "1.1.32"
    assert headers["X-QwenWork-Version"] == "1.0.4"
    assert headers["Cosy-MachineType"] == "5"
    assert headers["Cosy-MachineToken"] == "dev-machine"

    body, _, model = build_body({
        "model": "flash",
        "messages": [{"role": "user", "content": "hello"}],
    })
    assert model == "qwork-auto"
    assert body["model_config"]["key"] == "qwork-auto"


def test_prepare_infer_emits_encode_body():
    body, raw, model = build_body({
        "model": "pro",
        "messages": [{"role": "user", "content": "ping"}],
        "max_tokens": 32,
    })
    prepared = prepare_infer(
        body=raw,
        model_key=model,
        machine_id="dev-machine",
        uid="u1",
        name="n",
        email="e@x",
        access_token="tok",
    )
    assert "Encode=1" in prepared.url
    assert prepared.url.endswith("Encode=1") or "&Encode=1" in prepared.url
    assert prepared.body
    assert not prepared.body.lstrip().startswith("{")
    assert prepared.headers.get("X-Model-Key") == model
    assert prepared.headers.get("Cosy-Version") == "1.1.32"
    assert "Authorization" in prepared.headers
    assert "Cosy-Key" in prepared.headers


def test_daily_credit_notice_unwraps_adapter_payload():
    from providers.qwenwork.checkin import parse_daily_credit_notice

    assert parse_daily_credit_notice({"data": {"should_show": True, "credits": 100}}) == {
        "should_show": True,
        "credits": 100.0,
    }
    assert parse_daily_credit_notice({"data": {"data": {"should_show": False, "credits": 0}}})["should_show"] is False
    assert parse_daily_credit_notice({"data": {"should_show": True, "credits": 1.5}})["credits"] == 0


def test_claim_reads_same_day_wallet_and_status_keeps_it(isolated_db, monkeypatch):
    from providers.qwenwork import checkin

    account_id = db.add_account(
        {
            "name": "qw",
            "uid": "qw-1",
            "provider": "qwenwork",
            "access_token": "device-token",
            "expires_at": 9_999_999_999_999,
        }
    )
    account = db.get_account(account_id)
    calls = []

    class FakeResponse:
        status_code = 200

        def json(self):
            return {
                "data": {
                    "active_wallets": {
                        "wallets": [
                            {"balance": 99.5, "valid_to": checkin._next_shanghai_midnight().isoformat()},
                            {"balance": 2000, "valid_to": "2026-11-18T22:09:24+08:00"},
                        ]
                    }
                }
            }

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            raise AssertionError(f"claim must not POST {url}")

        async def get(self, url, **kwargs):
            calls.append((url, kwargs["headers"]))
            return FakeResponse()

    monkeypatch.setattr(checkin.httpx, "AsyncClient", FakeClient)
    result = asyncio.run(checkin.claim_checkin(account))
    assert result["ok"] is True
    assert result["claimed"] is False
    assert result["already_claimed"] is True
    assert result["credit"] == 99.5
    assert result["message"] == "今日每日积分已到账 99.5"
    assert calls[0][0].endswith("/api/v1/adapter/user/wallets")
    assert "daily-credit-notice" not in calls[0][0]
    assert calls[0][1]["Authorization"] == "Bearer device-token"
    assert calls[0][1]["X-QwenWork-App-Mode"] == "standard"
    assert calls[0][1]["X-QwenWork-Version"] == "1.3.1"

    status = asyncio.run(checkin.fetch_checkin(account))
    assert status["already_claimed"] is True
    assert status["claimed"] is False
    assert status["credit"] == 99.5
    assert len(calls) == 1


def test_claim_refreshes_once_after_unauthorized(isolated_db, monkeypatch):
    from providers.qwenwork import checkin

    account_id = db.add_account(
        {
            "name": "qw",
            "uid": "qw-2",
            "provider": "qwenwork",
            "access_token": "old",
            "expires_at": 9_999_999_999_999,
        }
    )
    account = db.get_account(account_id)
    posts = {"n": 0}

    class FakeResponse:
        def __init__(self, status_code):
            self.status_code = status_code

        def json(self):
            if self.status_code >= 400:
                return {}
            return {"data": {"should_show": False, "credits": 0}}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            posts["n"] += 1
            assert "daily-credit-notice" not in url
            if posts["n"] == 1:
                assert kwargs["headers"]["Authorization"] == "Bearer old"
                return FakeResponse(401)
            assert kwargs["headers"]["Authorization"] == "Bearer fresh"
            return FakeResponse(200)

    async def fake_refresh(row):
        return {**row, "access_token": "fresh"}

    monkeypatch.setattr(checkin.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(checkin, "refresh_account", fake_refresh)
    result = asyncio.run(checkin.claim_checkin(account))
    assert posts["n"] == 2
    assert result["ok"] is True
    assert result["already_claimed"] is False
    assert result["no_campaign"] is True
    assert "尚未到账" in result["message"]
    assert "不能代领" in result["message"]


def test_claim_400_includes_upstream_message(isolated_db, monkeypatch):
    from providers.qwenwork import checkin

    account_id = db.add_account(
        {
            "name": "qw",
            "uid": "qw-400",
            "provider": "qwenwork",
            "access_token": "tok",
            "expires_at": 9_999_999_999_999,
        }
    )

    class FakeResponse:
        status_code = 400

        def json(self):
            return {"errorCode": "BAD_REQUEST", "errorMessage": "unexpected body"}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            assert url.endswith("/api/v1/adapter/user/wallets")
            return FakeResponse()

    monkeypatch.setattr(checkin.httpx, "AsyncClient", FakeClient)
    result = asyncio.run(checkin.claim_checkin(db.get_account(account_id)))
    assert result["ok"] is False
    assert result["status_code"] == 400
    assert "unexpected body" in result["message"]


def test_refresh_uses_openapi_identity_without_bearer(isolated_db, monkeypatch):
    from providers.qwenwork import token

    account_id = db.add_account(
        {
            "name": "qw",
            "uid": "qw-refresh",
            "provider": "qwenwork",
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "expires_at": 1_700_000_000_000,
        }
    )
    calls = []

    class FakeResponse:
        status_code = 200

        def json(self):
            return {
                "device_token": "new-access",
                "refresh_token": "new-refresh",
                "expires_in": 3600,
                "refresh_token_expires_in": 86400,
            }

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            calls.append((url, kwargs["headers"], kwargs["json"]))
            return FakeResponse()

    monkeypatch.setattr(token.httpx, "AsyncClient", FakeClient)
    fresh = asyncio.run(token.refresh_account(db.get_account(account_id)))
    assert calls[0][0].endswith("/api/v1/deviceToken/refresh")
    assert calls[0][1]["X-QwenWork-Version"] == "1.3.1"
    assert calls[0][1]["X-QwenWork-App-Mode"] == "standard"
    assert calls[0][1]["User-Agent"] == "qoderwork/1.3.1"
    assert "Authorization" not in calls[0][1]
    assert calls[0][2] == {"refresh_token": "old-refresh", "target": "c"}
    assert fresh["access_token"] == "new-access"
    assert fresh["refresh_token"] == "new-refresh"


def test_refresh_401_explains_claim_can_still_succeed(isolated_db, monkeypatch):
    from providers.qwenwork import token

    expires_at = int((time.time() + 3 * 86400) * 1000)
    account_id = db.add_account(
        {
            "name": "qw",
            "uid": "qw-dead-refresh",
            "provider": "qwenwork",
            "access_token": "still-valid",
            "refresh_token": "dead-refresh",
            "expires_at": expires_at,
        }
    )

    class FakeResponse:
        status_code = 401

        def json(self):
            return {
                "errorCode": "INVALID_REFRESH_TOKEN",
                "errorMessage": "refresh token is invalid",
                "upstreamError": {"code": "invalid_grant"},
            }

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            return FakeResponse()

    monkeypatch.setattr(token.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(token, "read_official_session", lambda path=None: None)
    with pytest.raises(token.QwenWorkAuthError) as caught:
        asyncio.run(token.refresh_account(db.get_account(account_id)))
    assert "续期令牌已失效" in str(caught.value)
    assert "领取不受影响" in str(caught.value)
    saved = db.get_account(account_id)
    assert saved["access_token"] == "still-valid"
    assert saved["refresh_token"] == "dead-refresh"


def test_refresh_retries_a_newer_official_session(isolated_db, monkeypatch):
    from providers.qwenwork import token

    account_id = db.add_account(
        {
            "name": "qw",
            "uid": "qw-stale",
            "provider": "qwenwork",
            "access_token": "old-access",
            "refresh_token": "stale-refresh",
            "expires_at": 1_700_000_000_000,
        }
    )
    used = []

    class FakeResponse:
        def __init__(self, status_code):
            self.status_code = status_code

        def json(self):
            if self.status_code >= 400:
                return {"errorCode": "INVALID_REFRESH_TOKEN", "errorMessage": "refresh token is invalid"}
            return {"token": "fresh-access", "refresh_token": "fresh-refresh", "expires_in": 60}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            refresh = kwargs["json"]["refresh_token"]
            used.append(refresh)
            return FakeResponse(401 if refresh == "stale-refresh" else 200)

    monkeypatch.setattr(token.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(
        token,
        "read_official_session",
        lambda path=None: {
            "uid": "qw-stale",
            "access_token": "official-access",
            "refresh_token": "official-refresh",
            "expires_at": 1_800_000_000_000,
        },
    )
    fresh = asyncio.run(token.refresh_account(db.get_account(account_id)))
    assert used == ["stale-refresh", "official-refresh"]
    assert fresh["access_token"] == "fresh-access"
    assert fresh["refresh_token"] == "fresh-refresh"


def test_provider_checkin_is_enabled():
    from providers.qwenwork import PROVIDER

    assert PROVIDER.checkin_supported is True
    assert hasattr(PROVIDER, "claim_checkin")
    assert hasattr(PROVIDER, "fetch_checkin")


def test_wallet_expiry_skips_spent_and_past_wallets():
    from datetime import datetime, timedelta

    from providers.qwenwork import checkin

    now = datetime(2026, 11, 1, 12, 0, tzinfo=checkin.SHANGHAI)
    soon = (now + timedelta(days=3)).isoformat()
    later = (now + timedelta(days=40)).isoformat()
    past = (now - timedelta(days=1)).isoformat()
    payload = {
        "data": {
            "active_wallets": {
                "wallets": [
                    {"balance": 0, "valid_to": soon},
                    {"balance": 500, "valid_to": past},
                    {"balance": 2000, "valid_to": later},
                    {"balance": 99.5, "valid_to": soon},
                    {"balance": 10},
                ]
            }
        }
    }
    assert checkin.wallet_expiry(payload, now=now) == datetime.fromisoformat(soon).timestamp()
    assert checkin.wallet_expiry({"data": {"active_wallets": {"wallets": []}}}, now=now) is None
    assert checkin.wallet_expiry({}, now=now) is None


def test_status_checkin_caches_the_wallet_deadline(isolated_db, qwen_enabled, monkeypatch):
    import control_plane
    import routing
    from datetime import datetime, timedelta

    from providers.qwenwork import checkin

    account_id = db.add_account(
        {
            "name": "qw",
            "uid": "qw-deadline",
            "provider": "qwenwork",
            "access_token": "device-token",
            "expires_at": 9_999_999_999_999,
        }
    )
    account = db.get_account(account_id)
    expiry = datetime.now(checkin.SHANGHAI) + timedelta(days=30)

    class FakeResponse:
        status_code = 200

        def json(self):
            return {"data": {"active_wallets": {"wallets": [{"balance": 2000, "valid_to": expiry.isoformat()}]}}}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            return FakeResponse()

    monkeypatch.setattr(checkin.httpx, "AsyncClient", FakeClient)

    result = asyncio.run(control_plane.checkin_status_one(account, force=True))
    # The daily bucket is missing, but the long-lived pack still has a deadline.
    assert result["no_campaign"] is True
    assert result["expire_source"] == checkin.WALLET_EXPIRE_SOURCE
    assert abs(float(result["next_expire_ts"]) - expiry.timestamp()) < 1

    fresh = db.get_account(account_id)
    snapshot = routing.resource_snapshot(fresh)
    assert snapshot["next_expire_ts"] == snapshot["expires_at"]
    assert abs(float(snapshot["next_expire_ts"]) - expiry.timestamp()) < 1
    assert snapshot["next_expire_days"] == 30
    # A wallet balance is a daily bucket, not the account total: never cached as
    # remaining, or routing would drop the account as exhausted.
    assert "remaining" not in snapshot
    assert routing.urgency_source(fresh, "qwenwork") == "quota"
    assert routing.urgency_days(fresh, "qwenwork") == 30.0
    assert routing.quota_exhausted(fresh) is False


def test_status_checkin_without_a_deadline_writes_nothing(isolated_db, qwen_enabled, monkeypatch):
    import control_plane
    import routing
    from providers.qwenwork import checkin

    account_id = db.add_account(
        {
            "name": "qw",
            "uid": "qw-no-deadline",
            "provider": "qwenwork",
            "access_token": "device-token",
            "expires_at": 9_999_999_999_999,
        }
    )
    account = db.get_account(account_id)

    class FakeResponse:
        status_code = 200

        def json(self):
            # Spent daily bucket: no valid_to worth routing on.
            return {"data": {"active_wallets": {"wallets": [{"balance": 0}]}}}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            return FakeResponse()

    monkeypatch.setattr(checkin.httpx, "AsyncClient", FakeClient)

    result = asyncio.run(control_plane.checkin_status_one(account, force=True))
    assert "next_expire_ts" not in result
    assert routing.resource_snapshot(db.get_account(account_id)) == {}
    assert routing.urgency_source(db.get_account(account_id), "qwenwork") == "default"
    assert routing.urgency_days(db.get_account(account_id), "qwenwork") == routing.DEFAULT_URGENCY_DAYS


def test_resource_cache_takes_remaining_without_inventing_an_expiry(isolated_db):
    import resource_sync
    import routing

    account_id = db.add_account({"name": "x", "uid": "x-1", "provider": "xiaohuanxiong", "status": "active"})
    account = db.get_account(account_id)

    stored = resource_sync.store_quota_expiry(account, remaining=500, source="test")
    assert stored["remaining"] == 500
    assert stored["available_total"] == 500
    assert "next_expire_ts" not in stored
    assert "expires_at" not in stored
    assert "next_expire_days" not in stored

    snapshot = routing.resource_snapshot(account)
    assert snapshot["remaining"] == 500
    assert "next_expire_ts" not in snapshot
    assert routing.urgency_source(account, "xiaohuanxiong") == "default"
    assert routing.urgency_days(account, "xiaohuanxiong") == routing.DEFAULT_URGENCY_DAYS
    assert routing.quota_exhausted(account) is False

    # A deadline that already passed is not a deadline: keep the older reading.
    assert resource_sync.store_quota_expiry(account, expires_at=time.time() - 60) == {}
    assert routing.resource_snapshot(account)["remaining"] == 500
    assert resource_sync.store_quota_expiry(account) == {}
    assert routing.resource_snapshot(account)["remaining"] == 500


def test_daily_bucket_keeps_the_fraction_of_a_day(isolated_db):
    import resource_sync
    import routing
    from providers.qwenwork import checkin

    # The daily bucket expires at the next Shanghai midnight, so the cached
    # deadline must carry the fraction of a day: flattening it to whole days
    # would report "expires now" for most of the afternoon.
    midnight = checkin._next_shanghai_midnight()
    account_id = db.add_account({"name": "qw", "uid": "qw-daily", "provider": "qwenwork", "status": "active"})
    fresh = db.get_account(account_id)
    stored = resource_sync.store_quota_expiry(fresh, expires_at=midnight.timestamp(), source=checkin.WALLET_EXPIRE_SOURCE)

    days = stored["next_expire_days"]
    assert isinstance(days, float)
    assert 0 < days <= 1
    assert abs(days - (midnight.timestamp() - time.time()) / 86400) < 0.01

    snapshot = routing.resource_snapshot(fresh)
    assert snapshot["next_expire_days"] == days
    assert 0 < routing.urgency_days(fresh, "qwenwork") <= 1
    assert routing.urgency_days(fresh, "qwenwork") == days
    assert routing.urgency_source(fresh, "qwenwork") == "quota"


@pytest.mark.parametrize("empty_content", ["", None, " ", "\n\t"])
@pytest.mark.parametrize("role", ["tool", "user", "assistant"])
def test_qwenwork_empty_message_content_gets_placeholder(role, empty_content):
    message = {"role": role, "content": empty_content}
    if role == "tool":
        message["tool_call_id"] = "call_1"
    body, raw, _ = build_body({"model": "kimi-k3.2-flash", "messages": [message]})
    assert body["messages"][-1]["content"] == "(empty)"
    assert json.loads(raw) == body


@pytest.mark.parametrize("empty_content", ["", None, "  "])
def test_qwenwork_tool_call_history_uses_placeholder(empty_content):
    payload = {
        "model": "qwenwork/kimi-k3.2-flash",
        "messages": [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Check status"},
            {"role": "assistant", "content": "", "tool_calls": [
                {"id": "call_1", "type": "function", "function": {"name": "run_cmd", "arguments": "{}"}},
            ]},
            {"role": "tool", "tool_call_id": "call_1", "content": empty_content},
            {"role": "user", "content": "Continue"},
        ],
    }
    body, _, _ = build_body(payload)
    assert body["messages"][2]["content"] == " "
    assert body["messages"][3]["content"] == "(empty)"
    assert body["messages"][3]["tool_call_id"] == "call_1"


def test_qwenwork_repairs_dangling_tool_calls():
    payload = {"model": "qwork-advanced", "messages": [
        {"role": "user", "content": "Check status"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call_1", "type": "function", "function": {"name": "run_cmd", "arguments": "{}"}},
            {"id": "call_2", "type": "function", "function": {"name": "read_file", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call_1", "content": ""},
        {"role": "user", "content": "Continue"},
    ]}
    body, _, _ = build_body(payload)
    calls = body["messages"][1]["tool_calls"]
    assert [call["id"] for call in calls] == ["call_1"]
    assert body["messages"][2]["content"] == "(empty)"


def test_qwenwork_preserves_supported_images_and_nonempty_content():
    payload = {"model": "qwork-advanced", "messages": [
        {"role": "user", "content": [
            {"type": "text", "text": "inspect"},
            {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}},
        ]},
    ]}
    body, _, _ = build_body(payload)
    assert body["messages"][0]["content"] == payload["messages"][0]["content"]
    assert body["chat_context"]["imageUrls"] == ["https://example.test/a.png"]


@pytest.mark.parametrize("role", ["user", "tool"])
def test_qwenwork_missing_content_is_treated_as_empty(role):
    message = {"role": role}
    if role == "tool":
        message["tool_call_id"] = "call_1"
    _, raw, _ = build_body({"model": "kimi-k3.2-flash", "messages": [message]})
    assert json.loads(raw)["messages"] == [{**message, "content": "(empty)"}]
    assert "content" not in message


@pytest.mark.parametrize("keys", [("tool_calls", "tool_call_id"), ("toolCalls", "toolCallId")])
def test_qwenwork_completed_tool_turn_keeps_calls_and_reasoning(keys):
    calls_key, result_key = keys
    call = {"id": "call_1", "type": "function", "function": {"name": "inspect", "arguments": "{}"}}
    reasoning = "plan"
    messages = [
        {"role": "assistant", calls_key: [call], "reasoning_content": reasoning},
        {"role": "tool", result_key: "call_1"},
        {"role": "developer"},
    ]
    body, _, _ = build_body({"model": "kimi-k3.2-flash", "messages": messages})
    assert body["messages"] == [
        {"role": "assistant", "tool_calls": [call], "content": " ", "reasoning_content": reasoning},
        {"role": "tool", "tool_call_id": "call_1", "content": "(empty)"},
        {"role": "developer"},
    ]
    assert "content" not in messages[0] and "content" not in messages[1]


def test_qwenwork_repair_keeps_multimodal_tool_result_and_assistant_fields():
    calls = [{"id": name, "type": "function", "function": {"name": "inspect", "arguments": "{}"}}
             for name in ("keep", "drop")]
    image = {"type": "image_url", "image_url": {"url": "https://example.test/fixture.png"}}
    assistant = {"role": "assistant", "tool_calls": calls, "reasoning_content": "plan", "content": "look"}
    result = {"role": "tool", "tool_call_id": "keep", "content": [image]}
    prompt = {"role": "user", "content": "Continue"}
    body, _, _ = build_body({"model": "qwork-advanced", "messages": [assistant, prompt, result]})
    assert body["messages"] == [dict(assistant, tool_calls=calls[:1]), result, prompt]
    assert body["chat_context"]["imageUrls"] == [image["image_url"]["url"]]
    assert len(assistant["tool_calls"]) == 2


def test_qwenwork_nonprose_assistant_uses_wire_sentinel():
    history = [{"role": "assistant", "reasoning_content": "plan", "content": []},
               {"role": "user", "content": [{"type": "text", "text": " real text "}]},
               {"role": "assistant", "function_call": {"name": "inspect", "arguments": "{}"}}]
    body, _, _ = build_body({"model": "kimi-k3.2-flash", "messages": history})
    assert body["messages"] == [dict(history[0], content=" "), dict(history[1], content="real text"),
                               dict(history[2], content=" ")]


@pytest.mark.parametrize("stream", [False, True])
def test_qwenwork_deterministic_400_is_not_retried(monkeypatch, stream):
    from contextlib import asynccontextmanager
    from functools import partial
    import httpx
    from providers.qwenwork import chat

    attempts = []
    failures = []
    error = {"statusCodeValue": 400, "body": json.dumps({
        "code": "400", "message": "Error in upstream response",
    })}

    @asynccontextmanager
    async def slot(account):
        yield

    def respond(request):
        attempts.append(request.headers["test-account"])
        return httpx.Response(200, content=b"data: " + json.dumps(error).encode() + b"\n\n")

    async def pick(tried):
        return {"id": 1}

    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", lambda channel: 3)
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda *args: failures.append(args))
    monkeypatch.setattr(chat, "_log", lambda *args, **kwargs: None)
    monkeypatch.setattr(chat, "_packed_request", lambda *args: (
        "https://qwenwork.invalid/chat", {"test-account": "1"}, "{}",
    ))
    monkeypatch.setattr(chat.rate_limiter, "account_slot", slot)
    monkeypatch.setattr(chat.httpx, "AsyncClient",
                        partial(httpx.AsyncClient, transport=httpx.MockTransport(respond)))

    async def run():
        payload = {"model": "kimi-k3.2-flash", "stream": stream,
                   "messages": [{"role": "tool", "tool_call_id": "call_1", "content": ""}]}
        kind, value = await chat.chat_completions(payload, None)
        if stream:
            assert b"Error in upstream response" in await anext(value)
            await value.aclose()
        else:
            assert kind == "error"
            assert value[0] == 400
            assert value[1]["error"]["message"] == "Error in upstream response"

    asyncio.run(run())
    assert attempts == ["1"]
    assert failures == []
