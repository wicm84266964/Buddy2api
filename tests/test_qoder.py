import asyncio
import json
import time

import pytest
from fastapi import HTTPException

import credential_crypto
import database as db
import providers
import router
from providers.qoder.encode import encode_body
from providers.qoder.constants import upstream_key
from providers.qoder.checkin import claim_checkin, describe_campaigns, fetch_checkin
from providers.qoder.quota import parse_usage


@pytest.fixture()
def isolated_db(tmp_path, monkeypatch):
    path = tmp_path / "gateway.db"
    monkeypatch.setattr(db, "DB_PATH", path)
    monkeypatch.setenv("CB_GATEWAY_MASTER_KEY", "pytest-master-key")
    credential_crypto.reset_cache()
    db.init_db()
    yield path
    credential_crypto.reset_cache()


def test_qoder_regions_do_not_share_intl_only_models():
    cn = providers.get_provider("qoder")
    intl = providers.get_provider("qoder-i")
    assert cn.accepts_model("Qwen3.8-Flash")
    assert intl.accepts_model("Ultimate")
    assert not cn.accepts_model("Ultimate")


def test_qoder_prefix_stays_on_its_own_key(isolated_db):
    db.add_account({"name": "cn", "uid": "cn", "provider": "qoder", "priority": 0})
    db.add_account({"name": "intl", "uid": "intl", "provider": "qoder-i", "priority": 0})
    key = {"default_channel": "qoder-i"}
    assert router.admit_model(key, "qoder-i/Ultimate") == "Ultimate"
    # The intl-only model is reached through the qoder-i channel and nowhere else.
    assert [channel for channel, _row in router.account_queue("qoder-i/Ultimate", key)] == ["qoder-i"]
    with pytest.raises(HTTPException) as err:
        router.admit_model({"default_channel": "qoder"}, "qoder-i/Ultimate")
    assert err.value.status_code == 400
    assert err.value.detail["error"]["code"] == "model_not_allowed"


def test_qoder_encode_reorders_and_replaces_padding():
    encoded = encode_body(b"{}")
    assert b"{" not in encoded
    assert b"$" in encoded or len(encoded) == len(__import__("base64").b64encode(b"{}"))


def test_qoder_envelope_extracts_inner_content():
    from providers.qoder.chat import _texts_from_event

    line = 'data: {"statusCodeValue":200,"body":"{\\"choices\\":[{\\"delta\\":{\\"content\\":\\"好\\"}}]}"}'
    assert _texts_from_event(line) == ["好"]


def test_qoder_model_list_uses_chat_group():
    from providers.qoder.models import parse_supplier_models

    models = parse_supplier_models({
        "chat": [{"key": "qfmodel", "display_name": "Qwen3.8-Flash", "enable": True}],
        "quest": [{"key": "other", "display_name": "Other", "enable": True}],
    })
    assert [item["id"] for item in models] == ["Qwen3.8-Flash"]


def test_upstream_key_is_region_local():
    assert upstream_key("qoder", "Qwen3.8-Flash") == "qfmodel"
    assert upstream_key("qoder-i", "Ultimate") == "ultimate"


def test_campaign_list_is_top_level_and_claimed_is_not_empty():
    described = describe_campaigns({
        "showCampaign": True,
        "claimable": False,
        "campaigns": [
            {
                "actionType": "CLAIM_BENEFIT",
                "claimStatus": "CLAIMED",
                "campaignId": "act-1",
                "benefit": {"kind": "CREDITS", "amount": 100, "validity": {"days": 30}},
            },
            {"actionType": "VIEW_DETAILS", "claimStatus": "CLAIMED", "campaignId": "promo"},
        ],
    })
    assert described["state"] == "claimed"
    assert described["credit"] == 100
    assert "100" in described["message"]


def test_missing_campaign_is_not_marked_already_claimed():
    described = describe_campaigns({"campaigns": [{"actionType": "VIEW_DETAILS", "claimStatus": "CLAIMED"}]})
    assert described["state"] == "none"
    assert described["credit"] == 0


def test_usage_adds_plan_and_resource_pack():
    parsed = parse_usage({
        "userQuota": {"total": 300, "used": 0, "remaining": 300, "unit": "credits"},
        "addOnQuota": {"total": 100, "used": 0, "remaining": 100, "unit": "credits"},
        "orgResourcePackage": {"cap": 0, "remaining": 0, "available": False, "unit": "credits"},
    })
    assert parsed["remaining"] == 400
    assert [row["package_name"] for row in parsed["packages"]] == ["套餐额度", "个人资源包"]


def test_fetch_checkin_reads_claimed_campaign(isolated_db, monkeypatch):
    from providers.qoder import checkin

    account_id = db.add_account({
        "name": "qoder",
        "uid": "q-1",
        "provider": "qoder",
        "access_token": "dt-test",
        "refresh_token": "drt-test",
        "status": "active",
    })
    account = db.get_account(account_id)
    calls = []

    class FakeResponse:
        status_code = 200

        def json(self):
            return {
                "campaigns": [{
                    "actionType": "CLAIM_BENEFIT",
                    "claimStatus": "CLAIMED",
                    "campaignId": "act-1",
                    "benefit": {"amount": 100},
                }]
            }

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            calls.append(url)
            return FakeResponse()

    monkeypatch.setattr(checkin.httpx, "AsyncClient", FakeClient)
    result = asyncio.run(fetch_checkin(account, force=True))
    assert result["already_claimed"] is True
    assert result["no_campaign"] is False
    assert result["credit"] == 100
    assert calls[0].endswith("/sash/api/v1/me/campaigns?forceRefresh=true")
    cached = asyncio.run(fetch_checkin(account, force=False))
    assert cached["already_claimed"] is True
    assert len(calls) == 1


def test_chat_stream_keeps_reasoning_out_of_content():
    from providers.qoder.chat import _texts_from_event

    line = 'data: {"statusCodeValue":200,"body":"{\\"choices\\":[{\\"delta\\":{\\"reasoning_content\\":\\"think\\",\\"content\\":\\"pong\\"}}]}"}'
    assert _texts_from_event(line, include_reasoning=False) == ["pong"]
    thinking = 'data: {"statusCodeValue":200,"body":"{\\"choices\\":[{\\"delta\\":{\\"reasoning_content\\":\\"think\\"}}]}"}'
    assert _texts_from_event(thinking, include_reasoning=False) == []


def test_qoder_stream_forwards_tool_calls():
    from providers.qoder.chat import _parts_from_event

    inner = json.dumps({
        "choices": [{
            "delta": {
                "content": "我来查一下：",
                "tool_calls": [{
                    "index": 0,
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{\"path\":\"a.txt\"}"},
                }],
            }
        }]
    })
    line = "data: " + json.dumps({"statusCodeValue": 200, "body": inner})
    texts, calls = _parts_from_event(line, include_reasoning=False)
    assert texts == ["我来查一下："]
    assert calls[0]["id"] == "call-1"
    assert calls[0]["function"]["name"] == "read_file"


def test_qoder_build_body_keeps_tool_images_only_for_vision_models():
    from providers.qoder.chat import build_body

    messages = [
        {"role": "assistant", "content": "", "tool_calls": [{
            "id": "call-1", "type": "function",
            "function": {"name": "inspect", "arguments": "{}"},
        }]},
        {"role": "tool", "tool_call_id": "call-1", "content": [
            {"type": "text", "text": "before"},
            {"type": "image_url", "image_url": {"url": "https://example.test/a.png"}},
            {"type": "text", "text": "after"},
        ]},
    ]
    body, _, model = build_body("qoder", {"model": "Qwen3.8-Flash", "messages": messages})
    tool = body["messages"][1]
    assert model == "Qwen3.8-Flash"
    assert tool["role"] == "tool"
    assert [part.get("type") for part in tool["content"]] == ["text", "image_url", "text"]

    body, _, model = build_body("qoder", {
        "model": "Qwen3.7-Plus",
        "messages": messages,
    })
    tool = body["messages"][1]
    assert model == "Qwen3.7-Plus"
    assert tool["content"] == "before\n[image omitted]\nafter"
    assert "example.test" not in repr(body)


@pytest.mark.parametrize("vision", [False, True])
def test_qoder_direct_mixed_content_bounds_unsupported_parts(vision):
    from providers.qoder.chat import build_body

    image = {"type": "image_url", "image_url": {"url": "https://example.test/prompt.png"}}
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
    _, raw, _ = build_body("qoder", {
        "model": "Qwen3.8-Flash" if vision else "Qwen3.7-Plus",
        "messages": [{"role": "user", "content": content}],
    })

    actual = json.loads(raw)["messages"][0]["content"]
    texts = ["before", "[unsupported content]", "[unsupported content]", "after", long_text[:16 * 1024]]
    if vision:
        expected = [{"type": "text", "text": text} for text in texts]
        expected.insert(2, image)
        assert actual == expected
    else:
        texts.insert(2, "[image omitted]")
        assert actual == "\n".join(texts).strip()
        assert "example.test" not in raw
    assert "data:application" not in raw and "ZmFrZQ==" not in raw
    assert "not a text part" not in raw


@pytest.mark.parametrize("vision", [False, True])
def test_matched_assistant_images_keep_order_in_qoder_body(vision):
    from providers.qoder.chat import build_body

    url = "data:image/png;base64," + "a" * 10000
    content = [
        {"type": "text", "text": "before"},
        {"type": "image_url", "image_url": {"url": url, "detail": "high"}},
        {"type": "text", "text": "between"},
        {"type": "image_url", "image_url": {"url": "https://example.test/second.png"}},
        {"type": "text", "text": "after"},
    ]
    messages = [
        {"role": "assistant", "content": content, "tool_calls": [
            {"id": "call-1", "function": {"name": "inspect", "arguments": "{}"}},
        ]},
        {"role": "tool", "tool_call_id": "call-1", "content": "result"},
    ]
    _, raw, _ = build_body("qoder", {
        "model": "Qwen3.8-Flash" if vision else "Qwen3.7-Plus", "messages": messages,
    })

    assistant, tool = json.loads(raw)["messages"]
    assert tool["tool_call_id"] == assistant["tool_calls"][0]["id"] == "call-1"
    if vision:
        assert assistant["content"] == content
    else:
        assert assistant["content"] == "before\n[image omitted]\nbetween\n[image omitted]\nafter"
        assert "data:image" not in raw and "example.test" not in raw


def test_prepare_messages_gives_tool_only_assistant_visible_content():
    from providers.qoder.chat import prepare_messages

    prepared = prepare_messages([
        {"role": "user", "content": "查一下"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [{
                "id": "call-1",
                "type": "function",
                "function": {"name": "list_files", "arguments": {"path": "."}},
            }],
        },
        {"role": "user", "content": "继续"},
        {"role": "tool", "tool_call_id": "call-1", "content": "empty"},
    ])
    assistant = prepared[1]
    assert assistant["content"] == " "
    assert assistant["tool_calls"][0]["function"]["arguments"] == '{"path":"."}'
    assert prepared[2] == {"role": "tool", "tool_call_id": "call-1", "content": "empty"}
    assert prepared[3]["role"] == "user"


def test_prepare_messages_pairs_tool_results_and_keeps_orphans():
    from providers.qoder.chat import prepare_messages

    prepared = prepare_messages([
        {"role": "user", "content": "读文件"},
        {
            "role": "assistant",
            "content": "我来读。",
            "tool_calls": [{"id": "call-1", "type": "function", "function": {"name": "read", "arguments": "{}"}}],
        },
        {"role": "user", "content": "顺便说一下"},
        {"role": "tool", "toolCallId": "call-1", "content": [{"type": "text", "text": "file ok"}]},
        {"role": "tool", "tool_call_id": "missing", "content": "no pair"},
    ])
    assert [item["role"] for item in prepared] == ["user", "assistant", "tool", "user", "user"]
    assert prepared[2]["tool_call_id"] == "call-1"
    assert prepared[2]["content"] == "file ok"
    assert "no pair" in prepared[4]["content"]


@pytest.mark.parametrize("matched", [False, True])
@pytest.mark.parametrize("vision", [False, True])
def test_qoder_normalizes_messages_between_assistant_and_tool(matched, vision):
    from providers.qoder.chat import build_body

    image = {"type": "image_url", "image_url": {"url": "https://example.test/between.png"}}
    messages = [
        {"role": "assistant", "content": [
            {"type": "text", "text": "checking"}, image,
        ], "tool_calls": [{"id": "call-1", "function": {"name": "inspect", "arguments": {"path": "a"}}}]},
        {"role": "user", "content": [
            {"type": "input_text", "text": "before"}, image, {"type": "text", "text": "after"},
        ]},
    ]
    if matched:
        messages.append({"role": "tool", "tool_call_id": "call-1", "content": "result"})
    body, raw, _model = build_body("qoder", {
        "model": "Qwen3.8-Flash" if vision else "Qwen3.7-Plus", "messages": messages,
    })
    prepared = body["messages"]
    if matched:
        assert [item["role"] for item in prepared] == ["assistant", "tool", "user"]
        if vision:
            assert prepared[0]["content"] == [{"type": "text", "text": "checking"}, image]
        else:
            assert prepared[0]["content"] == "checking\n[image omitted]"
        assert prepared[0]["tool_calls"][0]["function"]["arguments"] == '{"path":"a"}'
        assert prepared[1] == {"role": "tool", "tool_call_id": "call-1", "content": "result"}
    else:
        assert [item["role"] for item in prepared] == ["assistant", "user"]
        assert "tool_calls" not in prepared[0]
    if vision:
        assert prepared[-1]["content"] == [{"type": "text", "text": "before"}, image, {"type": "text", "text": "after"}]
    else:
        assert prepared[-1]["content"] == "before\n[image omitted]\nafter"
        assert '"image_url"' not in raw and "example.test" not in raw


# Keep this list independent of the implementation so missing codes fail the tests.
_REQUEST_CODES = (
    "invalid_request_error", "authentication_error", "permission_error",
    "invalid_prompt", "invalid_api_key", "permission_denied",
    "invalid_parameter", "missing_required_parameter", "unsupported_parameter",
    "invalid_image", "invalid_image_format", "invalid_base64_image", "invalid_image_url",
    "image_too_large", "image_too_small", "image_parse_error", "image_content_policy_violation",
    "invalid_image_mode", "image_file_too_large", "unsupported_image_media_type",
    "empty_image_file", "failed_to_download_image", "image_file_not_found",
)


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("wire,status,code,error_type,retryable", [
    *(("http", 400, code, "server_error", False) for code in _REQUEST_CODES),
    *(("sse_flat", 400, code, None, False) for code in _REQUEST_CODES),
    *(("sse", 400, None, code, False) for code in _REQUEST_CODES),
    ("http", 400, None, "server_error", False),
    ("http", 422, None, "server_error", False),
    ("http_plain", 422, None, None, False),
    ("http_broken", 422, None, None, False),
    ("http_quota", 400, "112", None, True),
    ("sse_quota", 402, "112", None, True),
    ("http", 401, None, "server_error", True),
    ("http", 402, None, "server_error", True),
    ("http", 403, None, "server_error", True),
    ("http", 413, None, "server_error", False),
    ("http", 429, None, "server_error", True),
    ("http", 503, None, "server_error", True),
    ("http", 503, None, "invalid_request_error", True),
    ("http", 503, "invalid_parameter", "server_error", False),
    ("envelope", 503, "invalid_request_error", "server_error", False),
    ("http", 503, "112", "server_error", True),
    ("envelope", 503, "112", "server_error", True),
    ("http", 500, "image_parse_error", "server_error", False),
    ("http", 400, "invalid_image", "invalid_request_error", False),
    ("http", 500, "server_error", "server_error", True),
    ("http", 500, "invalid_prompt", "server_error", False),
    ("envelope", 400, "rejected", "invalid_prompt", False),
    ("envelope", 500, "server_error", "server_error", True),
    ("sse", 400, "invalid_image", "invalid_request_error", False),
    ("sse", 500, "server_error", "server_error", True),
    ("late_sse", 500, "server_error", "server_error", True),
    ("large_fields", 500, "x" * 200, "y" * 200, True),
    ("oversized_http", 500, None, "server_error", True),
])
def test_chat_preserves_bounded_upstream_errors(monkeypatch, stream, wire, status, code, error_type, retryable):
    import httpx
    from contextlib import asynccontextmanager
    from providers.qoder import chat

    token = "synthetic-account-secret"
    refresh_token = "synthetic-refresh-secret"
    other_token = "synthetic-bearer-secret"
    message = f"Upstream rejected {token} {refresh_token} Bearer {other_token}: " + "m" * 1024
    error = {"error": {"message": message, "code": code, "type": error_type, "debug": "private body"}}
    picks = []
    failures = []
    quota_reads = []
    logs = []

    async def note_quota(channel, account):
        quota_reads.append((channel, account["id"]))

    async def pick(channel, tried):
        picks.append(set(tried))
        return {"id": 2 if tried else 1, "access_token": token, "refresh_token": refresh_token}

    @asynccontextmanager
    async def slot(account):
        yield

    class BrokenBody(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"request"
            raise httpx.ReadError("body interrupted")

    def respond(request):
        if wire == "http_broken":
            return httpx.Response(status, stream=BrokenBody())
        if wire == "http_quota":
            return httpx.Response(status, json=error["error"])
        if wire in {"http", "large_fields"}:
            return httpx.Response(status, json=error)
        if wire == "oversized_http":
            return httpx.Response(status, text=token + "x" * (300 * 1024))
        if wire == "http_plain":
            return httpx.Response(status, text="request rejected")
        if wire == "sse_quota":
            event = {"code": "112", "message": message}
        elif wire == "sse_flat":
            event = {"body": json.dumps(error["error"]), "statusCodeValue": 200}
        elif wire == "envelope":
            event = {"statusCodeValue": status, "body": json.dumps(error), "headers": {"Authorization": token}}
        else:
            event = error  # Direct SSE error has no explicit status.
        prefix = ('data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
                  'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n') if wire == "late_sse" else ""
        return httpx.Response(200, text=prefix + "data: " + json.dumps(event) + "\n\n")

    original_client = httpx.AsyncClient
    monkeypatch.setattr(chat.httpx, "AsyncClient", lambda **kw: original_client(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat, "_signed_request", lambda *args: ("https://upstream.test/chat", {}, b"{}"))
    monkeypatch.setattr(chat.rate_limiter, "account_slot", slot)
    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", lambda channel: 2)
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda *args: failures.append(args))
    monkeypatch.setattr(chat.auth_manager, "mark_account_success", lambda *args: None)
    monkeypatch.setattr(chat.db, "record_request", logs.append)
    monkeypatch.setattr(chat, "mark_quota_exhausted", note_quota)

    async def run():
        kind, result = await chat.chat_completions("qoder", {"model": "auto", "stream": stream}, None)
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
    assert fields["type"] == (error_type or "invalid_request_error")[:80]
    if wire == "http_plain":
        assert fields["message"] == "request rejected"
    elif wire in {"http_broken", "oversized_http"}:
        assert fields["message"] == f"HTTP {status}"
    else:
        assert fields["message"].startswith("Upstream rejected [redacted] [redacted] [redacted]")
        assert len(fields["message"]) == 240
    assert set(fields) == ({"status", "type", "message"} | ({"code"} if code is not None else set()))
    rendered = repr((detail, logs))
    for secret in (token, refresh_token, other_token, "private body"):
        assert secret not in rendered
    assert router._responses_error_is_retryable(status, detail, channel="qoder") is retryable
    assert picks == ([set(), {1}] if retryable and not (stream and wire == "late_sse") else [set()])
    assert failures == ([(1, status), (2, status)] if retryable and wire in {
        "http", "http_quota", "sse_quota", "large_fields", "oversized_http",
    } else [])
    assert quota_reads == ([("qoder", 1), ("qoder", 2)] if wire in {"http_quota", "sse_quota"} else [])


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("wire,upstream_status,error_type,status,expected_code,is_quota", [
    ("http", 402, "invalid_image", 400, "invalid_image", False),
    ("sse", None, "invalid_image", 400, "invalid_image", False),
    ("sse", 402, "invalid_image", 400, "invalid_image", False),
    ("sse", 400, "invalid_image", 400, "invalid_image", False),
    ("http", 400, "invalid_image", 400, "invalid_image", False),
    ("http", 402, "invalid_request_error", 402, "112", True),
    ("sse", None, "invalid_request_error", 402, "112", True),
    ("sse", 402, "invalid_request_error", 402, "112", True),
    ("sse", 400, "invalid_request_error", 400, "112", True),
    ("http", 400, "invalid_request_error", 400, "112", True),
    ("http", 400, "server_error", 400, "112", True),
    ("sse", 400, "server_error", 400, "112", True),
    ("http", 503, "server_error", 503, "112", False),
    ("sse", 503, "server_error", 503, "112", False),
])
def test_quota_code_yields_to_specific_request_error(
    monkeypatch, stream, wire, upstream_status, error_type, status, expected_code, is_quota,
):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    import httpx
    from providers.qoder import chat

    picks, failures, quota_reads, quota_writes = [], [], [], []

    async def pick(channel, tried):
        picks.append(set(tried))
        return {"id": len(tried) + 1, "access_token": "synthetic-token"}

    async def fetch_quota(account):
        quota_reads.append(account["id"])
        return SimpleNamespace(ok=True, unsupported=False, unit="credit", remaining=0)

    def store_quota(account, **reading):
        quota_writes.append((account["id"], reading))

    @asynccontextmanager
    async def slot(account):
        yield

    def respond(request):
        error = {"error": {"code": "112", "type": error_type, "message": "Simulated rejection"}}
        if wire == "http":
            return httpx.Response(upstream_status, json=error)
        event = error if upstream_status is None else {"statusCodeValue": upstream_status, "body": error}
        return httpx.Response(200, text=f"data: {json.dumps(event)}\n\n")

    original_client = httpx.AsyncClient
    monkeypatch.setattr(chat.httpx, "AsyncClient", lambda **kw: original_client(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat, "_signed_request", lambda *args: ("https://upstream.test/chat", {}, b"{}"))
    monkeypatch.setattr(chat.rate_limiter, "account_slot", slot)
    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", lambda channel: 2)
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda *args: failures.append(args))
    monkeypatch.setattr(chat.qoder_quota, "fetch_quota", fetch_quota)
    monkeypatch.setattr(chat.resource_sync, "store_quota_reading", store_quota)
    monkeypatch.setattr(chat.db, "record_request", lambda record: None)

    async def run():
        kind, result = await chat.chat_completions("qoder", {"model": "auto", "stream": stream}, None)
        if stream:
            assert kind == "stream"
            peeked, detail, _, rest = await router._peek_stream(result)
            await rest.aclose()
            assert peeked
            return detail["error"]["status"], detail
        assert kind == "error"
        return result

    actual_status, detail = asyncio.run(run())
    assert (quota_reads, quota_writes) == (
        ([1, 2], [(i, {"remaining": 0, "source": "qoder-upstream-quota"}) for i in (1, 2)])
        if is_quota else ([], [])
    )
    retryable = is_quota or status == 503
    assert picks == ([set(), {1}] if retryable else [set()])
    failure_status = 402 if wire == "sse" and is_quota else status
    expected_failures = [(1, failure_status), (2, failure_status)] if retryable and (wire == "http" or is_quota) else []
    assert failures == expected_failures
    assert actual_status == status
    assert detail == {"error": {"status": status, "code": expected_code, "type": error_type,
                                "message": "Simulated rejection"}}
    assert router._responses_error_is_retryable(actual_status, detail, channel="qoder") is retryable


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status,code,error_type,rotate", [
    (400, None, None, True),
    (400, "new_quota_code", "server_error", True),
    (400, "112", None, True),
    (400, "112", "invalid_image", False),
    (400, "invalid_image", "server_error", False),
    (400, "new_quota_code", "invalid_request_error", False),
    (422, None, None, False),
])
def test_http_pricing_marker_rotation_is_safe(monkeypatch, stream, status, code, error_type, rotate):
    import httpx
    from contextlib import asynccontextmanager
    from providers.qoder import chat

    picks, failures, quota_reads, logs = [], [], [], []
    url = "https://private.example/pricing?token=synthetic-secret"

    async def pick(channel, tried):
        picks.append(set(tried))
        return {"id": len(tried) + 1, "access_token": "synthetic-secret"}

    async def note_quota(channel, account):
        quota_reads.append(account["id"])

    @asynccontextmanager
    async def slot(account):
        yield

    original_client = httpx.AsyncClient
    def respond(request):
        return httpx.Response(status, json={"code": code, "type": error_type,
                                            "message": json.dumps({"pricingUrl": url})})

    monkeypatch.setattr(chat.httpx, "AsyncClient", lambda **kw: original_client(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat, "_signed_request", lambda *args: ("https://upstream.test/chat", {}, b"{}"))
    monkeypatch.setattr(chat.rate_limiter, "account_slot", slot)
    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", lambda channel: 2)
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda *args: failures.append(args))
    monkeypatch.setattr(chat, "mark_quota_exhausted", note_quota)
    monkeypatch.setattr(chat.db, "record_request", logs.append)

    async def run():
        kind, result = await chat.chat_completions("qoder", {"model": "auto", "stream": stream}, None)
        if kind == "stream":
            _, detail, _, rest = await router._peek_stream(result)
            await rest.aclose()
            return detail
        return result[1]

    detail = asyncio.run(run())
    assert detail["error"]["status"] == status
    assert detail["error"].get("code") == ("112" if rotate else error_type if code == "112" else code)
    assert router._responses_error_is_retryable(status, detail, channel="qoder") is rotate
    assert picks == ([set(), {1}] if rotate else [set()])
    assert failures == ([(1, status), (2, status)] if rotate else [])
    assert quota_reads == ([1, 2] if rotate else [])
    assert url not in repr((detail, logs)) and "synthetic-secret" not in repr((detail, logs))


@pytest.mark.parametrize("account", [{}, {"id": 0}, {"id": True}, {"id": "bad"}])
def test_quota_refusal_without_valid_account_id_skips_fetch(monkeypatch, account):
    from providers.qoder import chat

    calls = []

    async def fetch(row):
        calls.append(row)

    monkeypatch.setattr(chat.qoder_quota, "fetch_quota", fetch)
    asyncio.run(chat.mark_quota_exhausted("qoder", account))
    assert calls == []


@pytest.mark.parametrize("stage", ["refresh", "sign", "transport"])
def test_account_test_redacts_and_bounds_generic_exceptions(monkeypatch, stage):
    from providers.qoder import chat

    account = {"access_token": "synthetic-access", "refresh_token": "synthetic-refresh"}

    def fail(*args, **kwargs):
        raise RuntimeError("failed with synthetic-access synthetic-refresh Bearer synthetic-bearer " + "x" * 300)

    async def fail_refresh(*args):
        fail()

    monkeypatch.setattr(chat, "is_token_expired", lambda _: stage == "refresh")
    monkeypatch.setattr(chat, "refresh_account", fail_refresh)
    monkeypatch.setattr(chat.cosy, "auth_headers", fail if stage == "sign" else lambda **_: {})
    monkeypatch.setattr(chat.httpx, "AsyncClient", fail)
    result = asyncio.run(chat.test_chat(account))

    assert result["ok"] is False
    assert result["status_code"] == 0
    assert result["message"].startswith("failed with [redacted] [redacted] [redacted] ")
    assert len(result["message"]) == 240



@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("stage", ["limit", "pick"])
def test_qoder_account_selection_errors_are_bounded(monkeypatch, stream, stage):
    from providers.qoder import chat

    picks = []
    failures = []
    message = "qoder-selection-secret https://private.qoder.test/accounts " + "x" * 10000

    def attempt_limit(channel):
        if stage == "limit":
            raise RuntimeError(message)
        return 2

    async def pick(channel, tried):
        picks.append(set(tried))
        raise RuntimeError(message)

    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", attempt_limit)
    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda *args: failures.append(args))

    kind, result = asyncio.run(chat.chat_completions("qoder", {"model": "auto", "stream": stream}, None))
    if stream:
        assert kind == "stream"
        error, done = asyncio.run(_collect_async(result))
        assert error.startswith(b"data: ") and error.endswith(b"\n\n")
        assert done == b"data: [DONE]\n\n"
        detail = json.loads(error[6:])
        rendered = error
    else:
        assert kind == "error"
        status, detail = result
        assert status == 503
        rendered = json.dumps(detail).encode()
    assert detail["error"]["status"] == 503
    assert detail["error"]["code"] == "channel_unavailable"
    assert detail["error"]["channel"] == "qoder"
    assert len(rendered) < 512
    assert b"qoder-selection-secret" not in rendered and b"private.qoder.test" not in rendered
    assert picks == ([] if stage == "limit" else [set(), set()])
    assert not failures


@pytest.mark.parametrize("stream", [False, True])
def test_qoder_signed_setup_exception_is_bounded_and_retried(monkeypatch, stream):
    from providers.qoder import chat

    token = "qoder-runtime-secret"
    picks = []
    failures = []

    async def pick(channel, tried):
        picks.append(set(tried))
        return {"id": 2 if tried else 1, "access_token": token}

    def fail_signed(*args):
        raise RuntimeError(f"Bearer {token} https://private.qoder.test/sign")

    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat, "_signed_request", fail_signed)
    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", lambda channel: 2)
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda *args: failures.append(args))

    kind, result = asyncio.run(chat.chat_completions("qoder", {"model": "auto", "stream": stream}, None))
    if stream:
        rendered = b"".join(asyncio.run(_collect_async(result)))
    else:
        assert kind == "error"
        rendered = repr(result).encode()
        assert result[0] == 503
    assert kind == "stream" if stream else True
    assert b"Upstream request failed" in rendered
    assert token.encode() not in rendered
    assert b"private.qoder.test" not in rendered
    assert picks == [set(), {1}]
    assert failures == [(1, 503), (2, 503)]


async def _collect_async(iterator):
    return [item async for item in iterator]


@pytest.mark.parametrize("failure_stage", ["after_delta", "after_finish"])
def test_qoder_partial_output_setup_failure_does_not_rotate(monkeypatch, failure_stage):
    from contextlib import asynccontextmanager
    from providers.qoder import chat

    account = {"id": 1, "access_token": "partial-secret"}
    picks = []

    async def pick(channel, tried):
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
            yield 'data: {"choices":[{"delta":{"content":"partial"}}]}'
            if failure_stage == "after_delta":
                fail()
            yield 'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}'

    def fail(*args):
        raise RuntimeError("Bearer partial-secret https://private.qoder.test/stream")

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, *args, **kwargs):
            return Response()

    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat, "_signed_request", lambda *args: ("https://upstream.test", {}, b"{}"))
    monkeypatch.setattr(chat.rate_limiter, "account_slot", slot)
    monkeypatch.setattr(chat.httpx, "AsyncClient", lambda **kwargs: Client())
    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", lambda channel: 2)
    if failure_stage == "after_finish":
        monkeypatch.setattr(chat.auth_manager, "mark_account_success", fail)

    _kind, result = asyncio.run(chat.chat_completions("qoder", {"model": "auto", "stream": True}, None))
    rendered = b"".join(asyncio.run(_collect_async(result)))
    if failure_stage == "after_delta":
        assert b'"content": "partial"' in rendered
    else:
        assert b'"finish_reason": "stop"' in rendered
    assert b'"status": 502' in rendered
    assert b"partial-secret" not in rendered
    assert b"private.qoder.test" not in rendered
    assert picks == [set()]


def test_account_test_reads_envelope_text(monkeypatch):
    from providers.qoder import chat

    class FakeResponse:
        status_code = 200

        async def aiter_lines(self):
            yield 'data: {"statusCodeValue":200,"body":"{\\"choices\\":[{\\"delta\\":{\\"content\\":\\"pong\\"}}]}"}'

        async def aread(self):
            return b""

    class FakeStream:
        def __init__(self):
            self.response = FakeResponse()

        async def __aenter__(self):
            return self.response

        async def __aexit__(self, *args):
            return False

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, headers=None, content=None):
            assert method == "POST"
            assert "agent_chat_generation" in url
            return FakeStream()

    monkeypatch.setattr(chat.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(chat.cosy, "auth_headers", lambda **kwargs: {"Authorization": "test"})
    result = asyncio.run(chat.test_chat({"provider": "qoder", "access_token": "dt-test", "uid": "u"}, "auto", "ping"))
    assert result["ok"] is True
    assert result["message"] == "pong"
    assert providers.get_provider("qoder").test_chat is not None


def test_claim_posts_only_claimable_benefit(isolated_db, monkeypatch):
    from providers.qoder import checkin

    account = {
        "id": db.add_account({
            "name": "qoder",
            "uid": "q-2",
            "provider": "qoder",
            "access_token": "dt-test",
            "refresh_token": "drt-test",
            "status": "active",
        }),
        "provider": "qoder",
        "access_token": "dt-test",
    }
    posts = []

    class Listed:
        status_code = 200

        def json(self):
            return {
                "campaigns": [{
                    "actionType": "CLAIM_BENEFIT",
                    "claimStatus": "CLAIMABLE",
                    "campaignId": "act-9",
                    "benefit": {"amount": 100},
                }]
            }

    class Claimed:
        status_code = 200
        text = ""

        def json(self):
            return {"status": "CLAIMED", "benefit": {"amount": 100, "validity": {"days": 30}}}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            return Listed()

        async def post(self, url, headers=None, json=None):
            posts.append((url, json))
            return Claimed()

    monkeypatch.setattr(checkin.httpx, "AsyncClient", FakeClient)
    result = asyncio.run(claim_checkin(account))
    assert result["claimed"] is True
    assert result["credit"] == 100
    assert posts[0][0].endswith("/sash/api/v1/me/campaigns/act-9/claim")
    assert posts[0][1] == {}


def test_campaign_validity_days_are_parsed():
    from providers.qoder.checkin import _benefit_valid_days

    assert _benefit_valid_days({"benefit": {"amount": 100, "validity": {"days": 30}}}) == 30
    assert _benefit_valid_days({"benefit": {"amount": 100, "validity": 7}}) == 7
    assert _benefit_valid_days({"benefit": {"amount": 100}}) is None
    assert _benefit_valid_days({"benefit": {"amount": 100, "validity": {"days": 0}}}) is None
    assert _benefit_valid_days({}) is None

    described = describe_campaigns(
        {
            "campaigns": [
                {
                    "actionType": "CLAIM_BENEFIT",
                    "claimStatus": "CLAIMED",
                    "campaignId": "act-1",
                    "benefit": {"kind": "CREDITS", "amount": 100, "validity": {"days": 30}},
                }
            ]
        }
    )
    assert described["state"] == "claimed"
    assert described["valid_days"] == 30


def test_claimed_campaign_caches_the_credits_deadline(isolated_db, monkeypatch):
    import control_plane
    import routing
    from providers.qoder import checkin

    account_id = db.add_account(
        {
            "name": "qoder",
            "uid": "q-deadline",
            "provider": "qoder",
            "access_token": "dt-test",
            "status": "active",
        }
    )
    account = db.get_account(account_id)

    class Listed:
        status_code = 200

        def json(self):
            return {
                "campaigns": [
                    {
                        "actionType": "CLAIM_BENEFIT",
                        "claimStatus": "CLAIMED",
                        "campaignId": "act-1",
                        "benefit": {"kind": "CREDITS", "amount": 100, "validity": {"days": 30}},
                    }
                ]
            }

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            return Listed()

    monkeypatch.setattr(checkin.httpx, "AsyncClient", FakeClient)

    result = asyncio.run(control_plane.checkin_status_one(account, force=True))
    assert result["already_claimed"] is True
    assert result["expire_source"] == checkin.CAMPAIGN_EXPIRE_SOURCE
    assert time.time() + 30 * 86400 - 60 <= float(result["next_expire_ts"]) <= time.time() + 30 * 86400 + 60

    fresh = db.get_account(account_id)
    snapshot = routing.resource_snapshot(fresh)
    assert snapshot["next_expire_days"] == 30
    assert snapshot["expires_at"] == snapshot["next_expire_ts"]
    assert routing.urgency_source(fresh, "qoder") == "quota"
    assert routing.urgency_days(fresh, "qoder") == 30.0


def test_claim_caches_the_not_granted_validity(isolated_db, monkeypatch):
    import control_plane
    import routing
    from providers.qoder import checkin

    account_id = db.add_account(
        {
            "name": "qoder",
            "uid": "q-claim-deadline",
            "provider": "qoder",
            "access_token": "dt-test",
            "status": "active",
        }
    )
    account = db.get_account(account_id)

    class Listed:
        status_code = 200

        def json(self):
            return {
                "campaigns": [
                    {
                        "actionType": "CLAIM_BENEFIT",
                        "claimStatus": "CLAIMABLE",
                        "campaignId": "act-9",
                        "benefit": {"amount": 100},
                    }
                ]
            }

    class Granted:
        status_code = 200
        text = ""

        def json(self):
            return {"status": "CLAIMED", "benefit": {"amount": 100, "validity": {"days": 15}}}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            return Listed()

        async def post(self, url, headers=None, json=None):
            return Granted()

    monkeypatch.setattr(checkin.httpx, "AsyncClient", FakeClient)

    result = asyncio.run(control_plane.claim_one(account))
    assert result["claimed"] is True
    assert "next_expire_ts" in result

    snapshot = routing.resource_snapshot(db.get_account(account_id))
    assert snapshot["next_expire_days"] == 15
    assert routing.urgency_days(db.get_account(account_id), "qoder") == 15.0

@pytest.mark.parametrize("stream", [False, True])
def test_qoder_failover_reaches_fifth_account(isolated_db, monkeypatch, stream):
    import httpx
    from providers.qoder import chat
    accounts = [db.add_account({"name": str(i), "uid": str(i), "provider": "qoder"}) for i in range(5)]
    visited = []

    async def pick(channel, excluded):
        return next((db.get_account(aid) for aid in accounts if aid not in excluded), None)

    def signed(account, channel, raw):
        return "https://upstream.test/chat", {"X-Account": str(account["id"])}, b"{}"

    def respond(request):
        aid = int(request.headers["X-Account"])
        visited.append(aid)
        if aid != accounts[-1]:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, text='data: {"choices":[{"delta":{"content":"fifth"}}]}\n\ndata: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n')

    original_client = httpx.AsyncClient
    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat, "_signed_request", signed)
    monkeypatch.setattr(chat.httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(respond)))
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda *args: None)
    monkeypatch.setattr(chat.auth_manager, "mark_account_success", lambda *args: None)

    async def run():
        result = await chat.chat_completions("qoder", {"model": "auto", "messages": [{"role": "user", "content": "ping"}], "stream": stream}, None)
        if stream:
            return b"".join([chunk async for chunk in result[1]]).decode()
        assert result[0] == "json"
        return result[1]["choices"][0]["message"]["content"]
    assert "fifth" in asyncio.run(run())
    assert visited == accounts
    logs = db.list_logs()
    assert len(logs) == 5
    assert all(row["stream"] == int(stream) for row in logs)
    assert logs[0]["status_code"] == 200


@pytest.mark.parametrize("channel", ["qoder", "qoder-i"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("credit", [None, 0, 1.25])
def test_qoder_envelope_usage_reaches_logs_and_client(isolated_db, monkeypatch, channel, stream, credit):
    import httpx
    from providers.qoder import chat
    aid = db.add_account({"name": "usage", "uid": "usage", "provider": channel})

    async def pick(channel, excluded):
        return db.get_account(aid) if aid not in excluded else None

    usage = {"prompt_tokens": 10, "completion_tokens": 2}
    if credit is not None:
        usage["points_consumed"] = credit
    body = '\n\n'.join('data: ' + json.dumps({"body": json.dumps(item)}) for item in [
        {"choices": [{"delta": {"content": "OK"}}]},
        {"choices": [], "usage": usage},
        {"choices": [], "usage": {"total_tokens": 12}},
    ]) + '\n\n'
    original_client = httpx.AsyncClient
    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat, "_signed_request", lambda *args: ("https://upstream.test/chat", {}, b"{}"))
    monkeypatch.setattr(chat.httpx, "AsyncClient", lambda **kw: original_client(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text=body))))
    monkeypatch.setattr(chat.auth_manager, "mark_account_success", lambda *args: None)

    async def run():
        kind, result = await chat.chat_completions(channel, {"model": "auto", "stream": stream}, None)
        if kind == "stream":
            chunks = []
            try:
                async for part in result:
                    chunks.append(part)
                    if b"data: [DONE]" in part:
                        break
            finally:
                await result.aclose()
            return b"".join(chunks).decode()
        assert result["usage"]["total_tokens"] == 12
        assert result["usage"].get("points_consumed") == credit
        return json.dumps(result)

    output = asyncio.run(run())
    assert '"usage"' in output
    log = db.list_logs()[0]
    assert log["credit"] == credit
    assert log["total_tokens"] == 12
    assert log["stream"] == int(stream)
    assert db.get_account(aid)["total_credits"] == (credit or 0)
