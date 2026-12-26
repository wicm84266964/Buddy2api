import asyncio
import json
from contextlib import nullcontext
from pathlib import Path

import httpx
import pytest
from fastapi import HTTPException

import credential_crypto
import database as db
import providers
import router
from providers.traework.chat import (
    _stream_once,
    conversation_prompt,
    extract_assistant_text,
    extract_assistant_turn,
    translate_model,
)
from providers.traework.crypto import decrypt_tc_b64, encrypt_tc_b64
from providers.traework.store import parse_credentials, traework_auth_dirs, traework_user_data_dir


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
def traework_enabled(monkeypatch):
    monkeypatch.setenv("CB_GATEWAY_PROVIDERS", "workbuddy,traework")
    yield
    monkeypatch.delenv("CB_GATEWAY_PROVIDERS", raising=False)


def test_traework_in_default_registry(monkeypatch):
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
    assert providers.get_provider("traework") is not None
    assert "traework" in providers._LOADED


def test_parse_credentials_official_shape():
    parsed = parse_credentials(
        {
            "token": "jwt-access",
            "refreshToken": "rt-1",
            "userId": "3577",
            "expiredAt": "2026-09-09T08:55:19.325Z",
            "host": "https://api.trae.cn",
            "account": {"username": "书虫"},
            "device_id": "3446",
        }
    )
    assert parsed["provider"] == "traework"
    assert parsed["access_token"] == "jwt-access"
    assert parsed["refresh_token"] == "rt-1"
    assert parsed["uid"] == "3577"
    assert parsed["extra"]["device_id"] == "3446"
    assert parsed["expires_at"] > 10_000_000_000


def test_parse_credentials_requires_token():
    with pytest.raises(ValueError):
        parse_credentials({"account": {"username": "x"}})


def test_bind_traework_when_enabled(isolated_db, traework_enabled):
    key = {"default_channel": "traework"}
    assert router.admit_model(key, "auto") == "auto"
    assert router.admit_model(key, "traework/qwen-3.7-plus") == "qwen-3.7-plus"
    with pytest.raises(HTTPException) as err:
        router.admit_model(key, "glm-5.2")
    assert err.value.status_code == 400
    assert err.value.detail["error"]["code"] == "unknown_model"


def test_parse_supplier_models_official_grouped_list():
    from providers.traework.models import parse_supplier_models

    parsed = parse_supplier_models(
        {
            "code": 0,
            "message": "success",
            "data": {
                "list": [
                    {
                        "function": "solo_coder",
                        "models": [
                            {
                                "name": "Doubao-Seed-2.0-Code",
                                "display_name": "Doubao-Seed-2.0-Code",
                                "is_default": False,
                            },
                            {
                                "name": "Doubao-Seed-Code",
                                "display_name": "Doubao-Seed-Code",
                            },
                            {
                                "name": "qwen-3.6-plus",
                                "display_name": "qwen-3.6-plus",
                            },
                        ],
                    }
                ]
            },
        }
    )
    ids = [item["id"] for item in parsed]
    assert ids == ["Doubao-Seed-2.0-Code", "Doubao-Seed-Code", "qwen-3.6-plus"]
    assert "function" not in ids


def test_translate_auto():
    assert translate_model("auto") == "qwen-3.7-plus"


def test_llm_body_renames_tool_calls_and_stringifies_parameters():
    from providers.traework.llm_chat import build_llm_body

    body = build_llm_body(
        {
            "model": "traework/glm-5.3-flash",
            "messages": [
                {"role": "developer", "content": "be brief"},
                {"role": "user", "content": "read a.txt"},
                {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [{"id": "call-1", "function": {"name": "read_file", "arguments": "{\"path\":\"a.txt\"}"}}],
                },
                {"role": "tool", "tool_call_id": "call-1", "content": "hello"},
                {"role": "tool", "tool_call_id": "missing", "content": "drop me"},
            ],
            "tools": [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}],
            "tool_choice": {"type": "auto"},
        },
        "glm-5.3-flash",
    )
    assert body["function"] == "solo_work_lite"
    assert body["config_name"] == "glm-5.3-flash"
    assert body["tool_choice"] == "auto"
    assert body["tools"][0]["function"]["parameters"] == '{"type":"object"}'
    roles = [item["role"] for item in body["messages"]]
    assert roles == ["system", "user", "assistant", "tool"]
    assert "function_call" in body["messages"][2]["tool_calls"][0]
    assert "function" not in body["messages"][2]["tool_calls"][0]
    assert body["messages"][3]["content"] == [{"type": "text", "text": "hello"}]


def test_llm_output_event_restores_function_field():
    from providers.traework.llm_chat import parse_event

    parsed = parse_event(
        "output",
        json.dumps({"response": "查一下", "tool_calls": [{"index": 0, "id": "call-1", "function_call": {"name": "read_file", "arguments": "{}", "namespace": "solo"}}]}),
    )
    assert parsed["text"] == "查一下"
    assert parsed["tool_calls"][0]["function"]["name"] == "read_file"
    assert "namespace" not in parsed["tool_calls"][0]["function"]


def test_conversation_prompt_keeps_a_single_user_turn():
    assert conversation_prompt({"messages": [{"role": "user", "content": "hi"}]}) == "hi"


def test_conversation_prompt_includes_prior_turns_and_tool_results():
    prompt = conversation_prompt({
        "messages": [
            {"role": "system", "content": "你在 E:\\test-project 工作"},
            {"role": "user", "content": "测试写入"},
            {
                "role": "assistant",
                "content": [{"type": "text", "text": "我先写一个测试文件。"}],
                "tool_calls": [{"function": {"name": "write_file", "arguments": "{\"path\":\"a.txt\"}"}}],
            },
            {"role": "tool", "name": "write_file", "content": "created=true"},
            {"role": "user", "content": "继续"},
        ]
    })
    assert "E:\\test-project" in prompt
    assert "测试写入" in prompt
    assert "write_file" in prompt
    assert "created=true" in prompt
    assert prompt.rstrip().endswith("继续")


def test_extract_assistant_text_from_task():
    items = [
        {"role": "user", "content": "[]"},
        {
            "role": "assistant",
            "message_type": "task",
            "content": json.dumps(
                {
                    "task_id": "t1",
                    "messages": [
                        {"type": "text", "text_content": "pong"},
                    ],
                },
                ensure_ascii=False,
            ),
        },
    ]
    assert extract_assistant_text(items) == "pong"


def _finish_task_item(*, summary: str, reasoning: str = "", usage: dict | None = None) -> dict:
    item = {
        "role": "assistant",
        "message_type": "task",
        "content": json.dumps(
            {
                "task_id": "t1",
                "messages": [
                    {
                        "type": "plan_item",
                        "plan_item": {
                            "thought": "",
                            "reasoning_content": reasoning,
                            "tool_call_info": {
                                "name": "finish",
                                "params": {"summary": summary},
                                "result": {"data": {"summary": ""}, "status": "success"},
                            },
                        },
                    }
                ],
            },
            ensure_ascii=False,
        ),
    }
    if usage is not None:
        item["token_usage"] = json.dumps(usage, ensure_ascii=False)
    return item


def test_extract_finish_summary_not_reasoning():
    items = [
        {"role": "user", "content": "[]"},
        _finish_task_item(
            summary="pong",
            reasoning='The user wants me to reply with exactly "pong".',
            usage={"prompt_tokens": 26490, "completion_tokens": 16, "total_tokens": 26506, "reasoning_tokens": 11},
        ),
    ]
    turn = extract_assistant_turn(items)
    assert turn["text"] == "pong"
    assert "user wants me to reply" in turn["reasoning"]
    assert turn["usage"]["prompt_tokens"] == 26490
    assert turn["usage"]["completion_tokens"] == 16
    assert turn["usage"]["total_tokens"] == 26506


def test_extract_deepseek_finish_without_reasoning():
    items = [_finish_task_item(summary="pong", reasoning="")]
    turn = extract_assistant_turn(items)
    assert turn["text"] == "pong"
    assert turn["reasoning"] == ""


def test_parse_credit_usage_from_entitlement_packs():
    from providers.traework.quota import parse_credit_usage

    remaining, used, limit, unlimited = parse_credit_usage(
        {
            "code": 0,
            "user_entitlement_pack_list": [
                {
                    "entitlement_base_info": {"quota": {"credits_limit": 100}},
                    "usage": {"credits_amount": 40},
                },
                {
                    "entitlement_base_info": {"quota": {"credits_limit": 30}},
                    "usage": {"credits_amount": 10},
                },
            ],
            "usage_summary": {},
        }
    )
    assert remaining == 80
    assert used == 50
    assert limit == 130
    assert unlimited is False


def test_parse_credit_usage_falls_back_to_usage_summary():
    from providers.traework.quota import parse_credit_usage

    remaining, used, limit, unlimited = parse_credit_usage(
        {"usage_summary": {"total_amount": 12, "consumed_amount": 5}}
    )
    assert (remaining, used, limit, unlimited) == (7, 5, 12, False)


class _JsonResponse:
    def __init__(self, status_code, payload):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def test_fetch_checkin_refreshes_expired_token_before_status(monkeypatch):
    from providers.traework import quota

    calls = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append((url, headers.get("Authorization")))
            return _JsonResponse(200, {"code": 0, "enable": True, "checked_in": False, "credits": 15})

    async def refresh(account):
        return {**account, "access_token": "fresh-token", "expires_at": 9_999_999_999_999}

    monkeypatch.setattr(quota.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(quota, "refresh_account", refresh)
    account = {
        "id": 7,
        "name": "tw",
        "access_token": "stale-token",
        "expires_at": 1,
        "extra": {"host": "https://api.trae.cn"},
    }
    row = asyncio.run(quota.fetch_checkin(account, force=True))
    assert row["ok"] is True
    assert row["already_claimed"] is False
    assert row["credit"] == 15
    assert calls == [
        ("https://api.trae.cn/trae/api/v2/ug/checkin_credits/status", "Cloud-IDE-JWT fresh-token")
    ]


def test_fetch_quota_retries_auth_failure_and_reads_packs(monkeypatch):
    from providers.traework import quota

    calls = []
    refreshed = {"n": 0}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            token = headers.get("Authorization")
            calls.append(token)
            if token.endswith("stale-token"):
                return _JsonResponse(
                    200,
                    {
                        "code": 1001,
                        "message": "We're sorry, but we are not able to authenticate you.",
                        "usage_summary": {},
                        "user_entitlement_pack_list": [],
                    },
                )
            return _JsonResponse(
                200,
                {
                    "code": 0,
                    "user_entitlement_pack_list": [
                        {
                            "entitlement_base_info": {"quota": {"credits_limit": 200}},
                            "usage": {"credits_amount": 25},
                        }
                    ],
                },
            )

    async def refresh(account):
        refreshed["n"] += 1
        return {**account, "access_token": "fresh-token", "expires_at": 9_999_999_999_999}

    monkeypatch.setattr(quota.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(quota, "refresh_account", refresh)
    snapshot = asyncio.run(
        quota.fetch_quota(
            {
                "id": 8,
                "access_token": "stale-token",
                "expires_at": 9_999_999_999_999,
                "extra": {"host": "https://api.trae.cn"},
            }
        )
    )
    assert refreshed["n"] == 1
    assert calls == ["Cloud-IDE-JWT stale-token", "Cloud-IDE-JWT fresh-token"]
    assert snapshot.ok is True
    assert snapshot.remaining == 175
    assert snapshot.unsupported is False


def test_exchange_401_says_relogin(isolated_db, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from providers.traework import token

    key = ec.generate_private_key(ec.SECP256R1())
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    account_id = db.add_account(
        {
            "name": "tw",
            "uid": "tw-1",
            "provider": "traework",
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "expires_at": 9_999_999_999_999,
            "extra": {
                "host": "https://api.trae.cn",
                "device_id": "device",
                "machine_id": "machine",
                "public_key_pem": public_pem,
                "private_key_pem": private_pem,
            },
        }
    )

    class FakeResponse:
        status_code = 401

        def json(self):
            return {"ResponseMetadata": {"Error": {"Code": "20101", "Message": "refresh token is invalid."}}}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            assert json["RefreshToken"] == "old-refresh"
            assert "x-cloudide-token" in headers
            return FakeResponse()

    monkeypatch.setattr(token.httpx, "AsyncClient", FakeClient)
    with pytest.raises(token.TraeWorkAuthError) as caught:
        asyncio.run(token.refresh_account(db.get_account(account_id)))
    assert "HTTP 401" in str(caught.value)
    assert "重新登录" in str(caught.value)
    saved = db.get_account(account_id)
    assert saved["refresh_token"] == "old-refresh"


@pytest.fixture
def mock_trae_http(monkeypatch):
    client_class = httpx.AsyncClient

    def install(handler):
        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(httpx, "AsyncClient", lambda **kwargs: client_class(transport=transport, **kwargs))

    return install


_SECRET_CODE = "eyJhbGciOiJIUzI1NiJ9.eyJzZWNyZXQiOiJzeW50aGV0aWMifQ.fake-signature"
_SECRET_MESSAGE = "synthetic-secret device-id private-PEM nonce https://secret.invalid"


def _exchange_payload(code, message=_SECRET_MESSAGE, nested=None):
    return {"ResponseMetadata": {"Error": {
        "Code": code, "Message": message, "Data": {"__Message": {"error": nested}},
    }}}


@pytest.mark.parametrize("status,body,category,code,reauth", [
    pytest.param(400, {"ResponseMetadata": {"Error": {
        "Code": "10101", "StandardCode": "040004", "Message": "无效参数：{__Message.field}.",
        "Data": {"__Message.error": "refresh token is not matched to the client"},
    }}}, "refresh_token_client_mismatch", "10101", False, id="issue-158-flat-key"),
    pytest.param(400, _exchange_payload(10101), "request_error", "10101", False, id="generic-10101"),
    pytest.param(400, _exchange_payload(_SECRET_CODE), "request_error", None, False, id="unknown-code"),
    pytest.param(400, _SECRET_MESSAGE, "request_error", None, False, id="non-json"),
    pytest.param(400, _exchange_payload("InvalidParameter", "{__Message.field}."),
                 "invalid_parameter", "InvalidParameter", False, id="placeholder"),
    pytest.param(400, _exchange_payload("InvalidParameter", "{__Message.field}.", _SECRET_MESSAGE),
                 "invalid_parameter", "InvalidParameter", False, id="unknown-nested-message"),
    pytest.param(400, _exchange_payload("InvalidParameter", "{__Message.field}.",
                                       "refresh token and client not match"),
                 "refresh_token_client_mismatch", "InvalidParameter", False, id="nested-client-mismatch"),
    pytest.param(400, _exchange_payload(_SECRET_CODE, "Refresh token does not match the client."),
                 "refresh_token_client_mismatch", None, False, id="text-client-mismatch"),
    pytest.param(400, _exchange_payload("invalid_token"), "auth", "invalid_token", True, id="invalid-token"),
    pytest.param(401, _SECRET_MESSAGE, "auth", None, True, id="bare-401"),
    pytest.param(403, _SECRET_MESSAGE, "forbidden", None, False, id="bare-403"),
    pytest.param(429, _exchange_payload("invalid_token"), "rate_limit", None, False, id="status-over-auth-429"),
    pytest.param(503, _exchange_payload("InvalidParameter", nested="refresh token and client not match"),
                 "upstream", None, False, id="status-over-mismatch-503"),
])
def test_exchange_failure_is_classified_without_persisting(
    isolated_db, monkeypatch, tmp_path, mock_trae_http, status, body, category, code, reauth,
):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from providers.traework import quota, token

    private_pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ).decode("ascii")
    monkeypatch.setenv("CB_TRAEWORK_AUTH_DIR", str(tmp_path))
    auth_path = _storage_file(tmp_path, {"token": "old-access", "refreshToken": "old-refresh", "userId": "tw"})
    before = auth_path.read_bytes()
    account_id = db.add_account({
        "name": "tw", "uid": "tw", "provider": "traework",
        "access_token": "old-access", "refresh_token": "old-refresh", "expires_at": 1,
        "extra": {"host": "https://mock.invalid", "auth_path": str(auth_path), "private_key_pem": private_pem},
    })
    account = db.get_account(account_id)
    calls = []
    writes = []

    def respond(request):
        calls.append(request.url.path)
        assert request.url.path == token.EXCHANGE_PATH
        assert json.loads(request.content)["RefreshToken"] == "old-refresh"
        return httpx.Response(status, **({"json": body} if isinstance(body, dict) else {"text": body}))

    mock_trae_http(respond)
    monkeypatch.setattr(db, "update_account", lambda *args: writes.append("db"))
    monkeypatch.setattr(token, "write_refreshed_session", lambda *args: writes.append("storage"))
    with pytest.raises(token.TraeWorkAuthError) as caught:
        asyncio.run(token.refresh_account(account))
    error = caught.value
    assert (error.status, error.category, error.code, error.reauth) == (status, category, code, reauth)
    assert str(error).startswith(f"ExchangeToken failed: HTTP {status} ({category})")

    row = asyncio.run(quota.fetch_checkin(account))
    snapshot = asyncio.run(quota.fetch_quota(account))
    assert not row["ok"] and row["status_code"] == status
    assert not snapshot.ok and snapshot.message == row["message"]
    for diagnostic in (str(error), row["message"]):
        assert ("重新登录" in diagnostic) is reauth
        for private in (_SECRET_CODE, _SECRET_MESSAGE, "{__Message.field}", "old-refresh", "old-access",
                        "refresh token and client not match", "Refresh token does not match the client."):
            assert private not in diagnostic
    if not reauth:
        assert row["message"] == str(error)
    assert calls == [token.EXCHANGE_PATH] * 3
    assert writes == []
    assert db.get_account(account_id) == account
    assert auth_path.read_bytes() == before
    assert not auth_path.with_name("storage.json.buddy2api.bak").exists()


@pytest.mark.parametrize("status,diagnostic", [
    (400, "HTTP 400"), (403, "HTTP 403"), (429, "HTTP 429 (rate_limit)"), (503, "HTTP 503 (upstream)"),
])
def test_quota_wire_status_is_not_hidden_by_auth_looking_body(mock_trae_http, status, diagnostic):
    from providers.traework import quota

    def respond(request):
        assert request.url.path == quota.USAGE_PATH
        return httpx.Response(status, json={"code": 1001 if status >= 429 else _SECRET_CODE,
                                           "message": "authenticate you: " + _SECRET_MESSAGE})

    mock_trae_http(respond)
    snapshot = asyncio.run(quota.fetch_quota({"id": 1, "expires_at": 9_999_999_999_999}))
    assert not snapshot.ok
    assert snapshot.message == diagnostic


def test_auth_failure_after_refresh_says_login_expired(monkeypatch):
    from providers.traework import quota

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            return _JsonResponse(
                200,
                {"code": 1001, "enable": False, "checked_in": False, "message": "authenticate you"},
            )

    async def refresh(account):
        raise quota.TraeWorkAuthError("ExchangeToken failed: HTTP 401", status=401, reauth=True)

    monkeypatch.setattr(quota.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(quota, "refresh_account", refresh)
    row = asyncio.run(
        quota.fetch_checkin(
            {
                "id": 9,
                "name": "tw",
                "access_token": "stale-token",
                "expires_at": 9_999_999_999_999,
            }
        )
    )
    assert row["ok"] is False
    assert row["status_code"] == 401
    assert "重新登录" in row["message"]
    assert "authenticate you" not in row["message"]


def test_traework_sources_do_not_touch_workbuddy_stack():
    root = Path(__file__).resolve().parents[1] / "providers" / "traework"
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "copilot.tencent.com" not in text
        assert "import fingerprint" not in text
        assert "from fingerprint" not in text
        assert "X-IDE-Type" not in text


def test_traework_auth_dirs_ignore_workbuddy_cb_auth_dir(monkeypatch, tmp_path):
    tdir = tmp_path / "trae-auth"
    tdir.mkdir()
    wb = tmp_path / "workbuddy-auth"
    wb.mkdir()
    monkeypatch.setenv("CB_TRAEWORK_AUTH_DIR", str(tdir))
    monkeypatch.setenv("CB_AUTH_DIR", str(wb))
    dirs = [path.resolve() for path in traework_auth_dirs()]
    assert tdir.resolve() in dirs
    assert wb.resolve() not in dirs


@pytest.mark.parametrize("folder", ["Trae CN", "TRAE SOLO CN", "Trae SOLO CN", "TRAE CN"])
def test_traework_user_data_dir_finds_renamed_install(monkeypatch, tmp_path, folder):
    """The installer folder name changed across versions. Discovery must not
    report exists=False on a machine that is actually logged in."""
    appdata = tmp_path / "Roaming"
    appdata.mkdir()
    monkeypatch.delenv("CB_TRAEWORK_USER_DATA_DIR", raising=False)
    monkeypatch.setenv("APPDATA", str(appdata))
    (appdata / folder / "User" / "globalStorage").mkdir(parents=True)
    (appdata / folder / "User" / "globalStorage" / "storage.json").write_text("{}", encoding="utf-8")

    assert traework_user_data_dir() == appdata / folder
    dirs = [path for path in traework_auth_dirs()]
    assert (appdata / folder / "User" / "globalStorage" / "storage.json").is_file()
    assert any(path.name == "globalStorage" for path in dirs)


def test_traework_user_data_dir_falls_back_when_absent(monkeypatch, tmp_path):
    appdata = tmp_path / "Roaming"
    appdata.mkdir()
    monkeypatch.delenv("CB_TRAEWORK_USER_DATA_DIR", raising=False)
    monkeypatch.setenv("APPDATA", str(appdata))
    assert traework_user_data_dir() == appdata / "TRAE SOLO CN"


def test_traework_user_data_dir_honours_override(monkeypatch, tmp_path):
    custom = tmp_path / "custom-trae"
    custom.mkdir()
    monkeypatch.setenv("CB_TRAEWORK_USER_DATA_DIR", str(custom))
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    assert traework_user_data_dir() == custom


def test_traework_auth_dirs_include_newer_trae_cn(monkeypatch, tmp_path):
    monkeypatch.delenv("CB_TRAEWORK_AUTH_DIR", raising=False)
    monkeypatch.delenv("CB_TRAEWORK_USER_DATA_DIR", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    dirs = traework_auth_dirs()
    assert tmp_path / "TRAE SOLO CN" / "User" / "globalStorage" in dirs
    assert tmp_path / "Trae CN" / "User" / "globalStorage" in dirs


def test_traework_user_data_override_does_not_add_default_dirs(monkeypatch, tmp_path):
    custom = tmp_path / "custom-trae"
    monkeypatch.setenv("CB_TRAEWORK_USER_DATA_DIR", str(custom))
    monkeypatch.delenv("CB_TRAEWORK_AUTH_DIR", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    dirs = traework_auth_dirs()
    assert dirs == [custom / "User" / "globalStorage"]


def test_decrypt_tc_roundtrip_rejects_garbage():
    with pytest.raises(Exception):
        decrypt_tc_b64("not-base64-$$$")


def test_encrypt_tc_roundtrip():
    plain = json.dumps({"token": "access", "refreshToken": "refresh", "userId": "u1"}, separators=(",", ":"))
    assert decrypt_tc_b64(encrypt_tc_b64(plain)) == plain


def _storage_file(folder: Path, document: dict) -> Path:
    path = folder / "storage.json"
    blob = encrypt_tc_b64(json.dumps(document, separators=(",", ":")))
    path.write_text(
        json.dumps({"telemetry.machineId": "m1", "iCubeAuthInfo://icube.cloudide": blob}, indent=4),
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize("folder,edition", [("Trae CN", "TRAE"), ("TRAE SOLO CN", "SOLO")])
def test_renewal_uses_source_product_for_request_and_proof(folder, edition, tmp_path, monkeypatch, mock_trae_http):
    import base64
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from providers.traework import token

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    product = tmp_path / "Programs" / folder / "resources" / "app" / "product.json"
    product.parent.mkdir(parents=True)
    product.write_text(json.dumps({"appVersion": "3.4.38", "iCubeApp": {"authConfig": {
        "TRAE": {"stable": "example-TRAE"}, "SOLO": {"stable": "example-SOLO"},
    }}}), encoding="utf-8")
    key = ec.generate_private_key(ec.SECP256R1())
    account = {"id": 1, "refresh_token": "synthetic", "extra": {
        "host": "https://mock.invalid",
        "auth_path": str(tmp_path / folder / "User" / "globalStorage" / "storage.json"),
        "client_version": "0.1.56",
        "private_key_pem": key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
        ).decode(),
    }}
    calls = []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body["ClientID"])
        assert body["ClientID"] == "example-" + edition
        assert body["DeviceInfo"]["PlatformCode"] == ("IDE_PC" if edition == "TRAE" else "SOLO_PC")
        assert body["IDEVersion"] == body["DeviceInfo"]["ClientVersion"] == "3.4.38"
        proof = body["DeviceProof"]
        material = "\n".join(["POST", token.EXCHANGE_PATH, body["ClientID"], body["RefreshToken"],
                             str(proof["Timestamp"]), proof["Nonce"]])
        key.public_key().verify(base64.b64decode(proof["Signature"]), material.encode(), ec.ECDSA(hashes.SHA256()))
        return httpx.Response(400, json={"ResponseMetadata": {"Error": {"Code": "10101", "Data": {
            "__Message.error": "refresh token is not matched to the client",
        }}}})

    mock_trae_http(respond)
    import control_plane

    account["provider"] = "traework"
    monkeypatch.setattr(control_plane.providers, "get_provider", lambda _: type("Provider", (), {
        "refresh": staticmethod(token.refresh_account),
    })())
    result = asyncio.run(control_plane.refresh_one(account))
    assert not result["ok"] and "续期令牌与客户端不匹配" in result["message"]
    assert calls == ["example-" + edition]


@pytest.mark.parametrize("config", [None, "{", "[]", '{"iCubeApp": null}', '{"iCubeApp":{"authConfig":{"SOLO":{"stable":"wrong"}}}}'])
def test_trae_cn_fallback_with_legacy_solo_defaults(config, monkeypatch, tmp_path):
    from providers.traework import constants, store

    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.delenv("ProgramFiles", raising=False)
    product = tmp_path / "Programs" / "Trae CN" / "resources" / "app" / "product.json"
    if config is not None:
        product.parent.mkdir(parents=True)
        product.write_text(config, encoding="utf-8")
    extra = {
        "auth_path": r"C:\Example\Trae CN\User\globalStorage\storage.json",
        "client_version": constants.IDE_VERSION, "client_id": constants.CLIENT_ID,
    }
    assert store.renewal_client(extra) == (constants.TRAE_CLIENT_ID, "3.4.38", "IDE_PC")
    extra.update(client_version="3.5.1", client_id="stored-trae-id")
    assert store.renewal_client(extra) == ("stored-trae-id", "3.5.1", "IDE_PC")
    assert store.renewal_client({}) == (constants.CLIENT_ID, constants.IDE_VERSION, "SOLO_PC")


def test_trae_paste_preserves_edition_and_version():
    from providers.traework import constants, store

    account = store.parse_credentials({"token": "fixture", "clientId": constants.TRAE_CLIENT_ID,
                                       "clientVersion": "3.6.2"})
    assert store.renewal_client(account["extra"]) == (constants.TRAE_CLIENT_ID, "3.6.2", "IDE_PC")


def test_refresh_writes_storage_so_reimport_keeps_new_token(isolated_db, monkeypatch, tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from providers.traework import token
    from providers.traework.store import import_discovered

    key = ec.generate_private_key(ec.SECP256R1())
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    folder = tmp_path / "trae-auth"
    folder.mkdir()
    monkeypatch.setenv("CB_TRAEWORK_AUTH_DIR", str(folder))
    auth_path = _storage_file(
        folder,
        {
            "token": "old-access",
            "refreshToken": "old-refresh",
            "userId": "tw-write",
            "expiredAt": "2026-10-01T00:00:00.000Z",
            "host": "https://api.trae.cn",
            "account": {"username": "kept"},
        },
    )
    account_id = db.add_account(
        {
            "name": "tw",
            "uid": "tw-write",
            "provider": "traework",
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "expires_at": 1_700_000_000_000,
            "extra": {
                "host": "https://api.trae.cn",
                "device_id": "device",
                "private_key_pem": private_pem,
                "auth_path": str(auth_path),
            },
        }
    )

    class FakeResponse:
        status_code = 200

        def json(self):
            return {
                "Result": {
                    "Token": "new-access",
                    "RefreshToken": "new-refresh",
                    "TokenExpireAt": "2026-10-20T12:13:58.000Z",
                    "RefreshExpireAt": "2027-04-04T12:13:58.000Z",
                }
            }

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            return FakeResponse()

    monkeypatch.setattr(token.httpx, "AsyncClient", FakeClient)
    fresh = asyncio.run(token.refresh_account(db.get_account(account_id)))
    assert fresh["access_token"] == "new-access"
    assert fresh["refresh_token"] == "new-refresh"
    reimported = import_discovered(str(auth_path))
    assert reimported["access_token"] == "new-access"
    assert reimported["refresh_token"] == "new-refresh"
    assert reimported["nickname"] == "kept"
    backup = auth_path.with_name("storage.json.buddy2api.bak")
    assert backup.is_file()
    assert "old-refresh" in decrypt_tc_b64(json.loads(backup.read_text(encoding="utf-8"))["iCubeAuthInfo://icube.cloudide"])


def test_refresh_does_not_write_outside_auth_dir(monkeypatch, tmp_path):
    from providers.traework.store import write_refreshed_session

    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.setenv("CB_TRAEWORK_AUTH_DIR", str(allowed))
    target = _storage_file(outside, {"token": "old", "refreshToken": "old", "userId": "u"})
    before = target.read_text(encoding="utf-8")
    write_refreshed_session(
        {"uid": "u", "extra": {"auth_path": str(target)}},
        {"access_token": "new", "refresh_token": "new", "expires_at": 1_800_000_000_000},
    )
    assert target.read_text(encoding="utf-8") == before


def test_refresh_skips_mismatched_uid(monkeypatch, tmp_path):
    from providers.traework.store import write_refreshed_session

    folder = tmp_path / "trae-auth"
    folder.mkdir()
    monkeypatch.setenv("CB_TRAEWORK_AUTH_DIR", str(folder))
    target = _storage_file(folder, {"token": "old", "refreshToken": "old", "userId": "owner"})
    write_refreshed_session(
        {"uid": "other", "extra": {"auth_path": str(target)}},
        {"access_token": "new", "refresh_token": "new", "expires_at": 1_800_000_000_000},
    )
    document = json.loads(decrypt_tc_b64(json.loads(target.read_text(encoding="utf-8"))["iCubeAuthInfo://icube.cloudide"]))
    assert document["token"] == "old"
    assert document["refreshToken"] == "old"


def test_stream_once_yields_bytes():
    async def collect():
        return [chunk async for chunk in _stream_once("pong", "glm-5.3")]

    chunks = asyncio.run(collect())
    assert chunks
    assert all(isinstance(chunk, (bytes, bytearray)) for chunk in chunks)
    assert chunks[-1] == b"data: [DONE]\n\n"
    payload = json.loads(chunks[0].decode("utf-8").split("data:", 1)[1].strip())
    assert payload["choices"][0]["delta"]["content"] == "pong"


def test_responses_bridge_accepts_traework_text_sse(isolated_db, traework_enabled, monkeypatch):
    async def string_stream(payload, api_key_info):
        async def chunks():
            yield (
                'data: {"id":"traework-stub","model":"glm-5.3",'
                '"choices":[{"index":0,"delta":{"role":"assistant","content":"pong"},'
                '"finish_reason":null}]}\n\n'
            )
            yield (
                'data: {"id":"traework-stub","model":"glm-5.3",'
                '"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
            )
            yield "data: [DONE]\n\n"

        return ("stream", chunks())

    provider = providers.get_provider("traework")
    monkeypatch.setattr(provider, "chat_completions", string_stream)
    original = "traework/qwen-3.7-plus"
    db.add_account({"name": "tw", "uid": "tw", "provider": "traework", "priority": 0})

    async def collect_events():
        result = await router.responses_after_name(
            original,
            {"model": original, "input": "hi", "stream": True},
            {"id": 1, "name": "dsh-key", "default_channel": "traework"},
        )
        assert result[0] == "stream"
        return [chunk async for chunk in result[1]]

    raw = asyncio.run(collect_events())
    events = [
        json.loads(line[6:])
        for chunk in raw
        for line in (
            chunk.decode() if isinstance(chunk, (bytes, bytearray)) else chunk
        ).splitlines()
        if line.startswith("data: {")
    ]
    failed = [event for event in events if event.get("type") == "response.failed"]
    completed = [event for event in events if event.get("type") == "response.completed"]
    assert not failed
    assert completed
    assert completed[0]["response"]["output"][0]["content"][0]["text"] == "pong"

def test_refresh_derives_missing_device_public_key(isolated_db, monkeypatch):
    """ExchangeToken receives the standard public key derived from its private key."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from providers.traework import token

    key = ec.generate_private_key(ec.SECP256R1())
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    expected_public_pem = key.public_key().public_bytes(
        serialization.Encoding.PEM,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("ascii")
    account_id = db.add_account(
        {
            "name": "tw",
            "uid": "tw-key",
            "provider": "traework",
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "expires_at": 9_999_999_999_999,
            "extra": {
                "host": "https://api.trae.cn",
                "device_id": "device",
                "machine_id": "machine",
                "public_key_pem": "",
                "private_key_pem": private_pem,
            },
        }
    )

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            assert json["ClientID"] == token.CLIENT_ID
            assert json["RefreshToken"] == "old-refresh"
            assert json["IDEVersion"] == token.IDE_VERSION
            public_pem = json["DeviceInfo"]["DevicePublicKey"]
            if public_pem != expected_public_pem:
                return _JsonResponse(
                    400,
                    {"ResponseMetadata": {"Error": {"Message": "{__Message.field}."}}},
                )
            loaded_public = serialization.load_pem_public_key(public_pem.encode("ascii"))
            assert isinstance(loaded_public, ec.EllipticCurvePublicKey)
            assert loaded_public.public_numbers() == key.public_key().public_numbers()
            assert set(json["DeviceProof"]) == {"Signature", "Timestamp", "Nonce"}
            return _JsonResponse(
                200,
                {"Result": {"Token": "new-access", "RefreshToken": "new-refresh"}},
            )

    monkeypatch.setattr(token.httpx, "AsyncClient", FakeClient)
    fresh = asyncio.run(token.refresh_account(db.get_account(account_id)))
    assert fresh["access_token"] == "new-access"
    assert fresh["refresh_token"] == "new-refresh"


def test_refresh_preserves_existing_device_public_key(isolated_db, monkeypatch):
    """An imported non-empty public key is passed through unchanged."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from providers.traework import token

    key = ec.generate_private_key(ec.SECP256R1())
    private_pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
    supplied_public_pem = "-----BEGIN PUBLIC KEY-----\nsynthetic-existing-key\n-----END PUBLIC KEY-----\n"
    account_id = db.add_account(
        {
            "name": "tw",
            "uid": "tw-existing-key",
            "provider": "traework",
            "access_token": "old-access",
            "refresh_token": "old-refresh",
            "expires_at": 9_999_999_999_999,
            "extra": {"host": "https://api.trae.cn", "public_key_pem": supplied_public_pem, "private_key_pem": private_pem},
        }
    )

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            assert json["DeviceInfo"]["DevicePublicKey"] == supplied_public_pem
            return _JsonResponse(200, {"Result": {"Token": "new-access"}})

    monkeypatch.setattr(token.httpx, "AsyncClient", FakeClient)
    fresh = asyncio.run(token.refresh_account(db.get_account(account_id)))
    assert fresh["access_token"] == "new-access"


def test_llm_deterministic_400_is_request_error_not_auth_retry():
    from providers.traework.llm_chat import TraeWorkChatError, build_llm_body

    with pytest.raises(TraeWorkChatError) as caught:
        build_llm_body({"messages": [{"role": "system", "content": "no user"}]}, "glm-5.3")
    error = caught.value
    assert error.status_code == 400
    assert error.category == "request_error"
    assert error.request_error is True
    assert error.retry_auth is False


class _MockTraeStream(httpx.AsyncByteStream):
    def __init__(self, data, error=None):
        self.data = data
        self.error = error
        self.closes = 0

    async def __aiter__(self):
        # Exercise actual SSE framing across transport chunks, including UTF-8.
        for i in range(0, len(self.data), 7):
            yield self.data[i:i + 7]
        if self.error:
            raise self.error

    async def aclose(self):
        self.closes += 1


def _trae_frame(name, payload):
    return f"event: {name}\r\ndata: {json.dumps(payload, ensure_ascii=False)}\r\n\r\n".encode()


_TRAE_USAGE = {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9}
_TRAE_PRELUDE = (
    b": heartbeat\r\n\r\n" + _trae_frame("token_usage", _TRAE_USAGE)
    + _trae_frame("output", {"response": "", "tool_calls": [{}]})
)
_TRAE_OUTPUT = 'event: output\r\ndata: {\r\ndata: "response": "partial-流"}\r\n\r\n'.encode()
_TRAE_DONE = _trae_frame("done", {"finish_reason": "stop"})
_TRAE_MODEL = "traework/qwen-3.7-plus"


@pytest.fixture
def trae_stream_route(isolated_db, traework_enabled, monkeypatch, mock_trae_http):
    from providers.traework import chat, llm_chat

    first, second = [db.add_account({
        "name": name, "uid": name, "provider": "traework", "access_token": name,
        "priority": priority, "expires_at": 9_999_999_999_999,
    }) for name, priority in [("first", 1), ("second", 0)]]
    marks, logs, calls = [], [], []
    monkeypatch.setattr(chat.auth_manager, "account_is_cooling_down", lambda aid: False)
    monkeypatch.setattr(chat.auth_manager, "mark_account_success", lambda aid: marks.append((aid, 200)))
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda aid, status: marks.append((aid, status)))
    monkeypatch.setattr(chat, "_log", lambda *args: logs.append(args))

    def install(first_stream, cross=False):
        monkeypatch.setattr(router, "_cross_channel_failover_enabled", lambda: cross)
        second_stream = _MockTraeStream(_trae_frame("output", {"response": "from-second"}) + _TRAE_DONE)

        def respond(request):
            assert request.url.path == llm_chat.LLM_CHAT_PATH
            token = request.headers["x-ide-token"]
            calls.append(token)
            assert token in {"first", "second"}
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                  stream=first_stream if token == "first" else second_stream)

        mock_trae_http(respond)
        return first, second, marks, logs, calls, second_stream

    return install


async def _dispatch_trae(responses=False):
    info = {"id": 1, "name": "test", "default_channel": "traework"}
    payload = {"model": _TRAE_MODEL, "stream": True}
    if responses:
        return await router.responses_after_name(_TRAE_MODEL, {**payload, "input": "hi"}, info)
    return await router.chat_after_name(
        _TRAE_MODEL, {**payload, "messages": [{"role": "user", "content": "hi"}]}, info,
    )


def _trae_stream_result(responses=False):
    async def collect():
        kind, stream = await _dispatch_trae(responses)
        assert kind == "stream", (kind, stream)
        return [chunk.decode() if isinstance(chunk, bytes) else chunk async for chunk in stream]

    raw = "".join(asyncio.run(collect()))
    frames = [json.loads(line[6:]) for line in raw.splitlines() if line.startswith("data: {")]
    return raw, frames


@pytest.fixture
def single_trae_chat(isolated_db, monkeypatch, mock_trae_http):
    from providers.traework import chat, llm_chat

    account_id = db.add_account({
        "name": "tw", "uid": "tw", "provider": "traework", "access_token": "synthetic",
        "expires_at": 9_999_999_999_999,
    })
    marks, logs = [], []
    monkeypatch.setattr(chat.auth_manager, "mark_account_success", lambda aid: marks.append((aid, 200)))
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda aid, status: marks.append((aid, status)))
    monkeypatch.setattr(db, "record_request", logs.append)

    def run(body, *, stream=False):
        upstream = _MockTraeStream(body)
        requests = []

        def respond(request):
            requests.append(request.url.path)
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=upstream)

        mock_trae_http(respond)

        async def request():
            kind, result = await chat.chat_completions({
                "model": "auto", "stream": stream, "messages": [{"role": "user", "content": "hi"}],
            }, None)
            if kind == "stream":
                result = b"".join([chunk async for chunk in result])
            return kind, result

        kind, result = asyncio.run(request())
        assert requests == [llm_chat.LLM_CHAT_PATH] and upstream.closes == 1
        return kind, result, marks, logs, account_id

    return run


@pytest.mark.parametrize("stream,after_output,status", [
    pytest.param(False, False, 403, id="json-pre-output-403"),
    pytest.param(False, True, 403, id="json-buffered-output-403"),
    pytest.param(True, False, 403, id="sse-pre-output-403"),
    pytest.param(True, True, 403, id="sse-post-output-403"),
    pytest.param(True, True, 401, id="sse-post-output-401"),
])
def test_trae_sse_error_account_state(isolated_db, mock_trae_http, stream, after_output, status):
    from providers.traework import chat, llm_chat

    aid = db.add_account({
        "name": "tw", "uid": "tw", "provider": "traework", "priority": 1,
        "access_token": "synthetic", "refresh_token": "synthetic-refresh", "expires_at": 9_999_999_999_999,
    })
    before = db.get_account(aid)
    committed = stream and after_output
    if committed:
        # An eligible sibling must not be used after business output is visible.
        sibling = db.add_account({
            "name": "other", "uid": "other", "provider": "traework", "access_token": "other",
        })
    body = (_TRAE_OUTPUT if after_output else b"") + _trae_frame("error", {"code": status, "message": _SECRET_MESSAGE})
    upstream = _MockTraeStream(_TRAE_PRELUDE + body)
    calls = []

    def respond(request):
        calls.append((request.url.path, request.headers["x-ide-token"]))
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=upstream)

    mock_trae_http(respond)

    async def run():
        kind, result = await chat.chat_completions({
            "model": "auto", "stream": stream, "messages": [{"role": "user", "content": "hi"}],
        }, None)
        if committed:
            assert kind == "stream"
            output, failed, done = [chunk async for chunk in result]
            assert json.loads(output[6:])["choices"][0] == {
                "index": 0, "delta": {"content": "partial-流"}, "finish_reason": None,
            }
            assert done == b"data: [DONE]\n\n"
            return json.loads(failed[6:])["error"]
        assert kind == "error" and result[0] == status
        return result[1]["error"]

    error = asyncio.run(run())
    assert calls == [(llm_chat.LLM_CHAT_PATH, "synthetic")] and upstream.closes == 1
    error_type = "authentication_error" if status == 401 else "server_error"
    diagnostic = f"TraeWork upstream SSE {status} ({'auth' if status == 401 else 'upstream'})"
    expected = {"message": diagnostic, "type": error_type}
    if committed:
        expected.update(status=status, code=error_type if status == 401 else "upstream_stream_error")
        assert db.get_account(sibling)["total_requests"] == 0
    assert error == expected
    assert chat.auth_manager.account_is_cooling_down(aid)
    assert chat.auth_manager._failure_state(aid)[0] == 1
    with db.connection() as conn:
        assert [tuple(row) for row in conn.execute(
            "SELECT account_id, status_code, finish_reason, error_msg, total_tokens FROM logs"
        )] == [(aid, status, "error", diagnostic, _TRAE_USAGE["total_tokens"] if committed else 0)]
    saved = db.get_account(aid)
    assert saved["total_requests"] == before["total_requests"] + 1
    assert saved["status"] == ("expired" if status == 401 else "active")
    for field in ("access_token", "refresh_token", "expires_at", "refresh_expires_at", "extra"):
        assert saved[field] == before[field]


@pytest.mark.parametrize("body,status", [
    pytest.param(b"", 503, id="empty-eof"),
    pytest.param(_trae_frame("done", {}), 503, id="done-only"),
    pytest.param(_TRAE_PRELUDE + _TRAE_DONE, 503, id="usage-and-empty-placeholder"),
    pytest.param(_TRAE_OUTPUT, 502, id="partial-eof"),
    pytest.param(_TRAE_OUTPUT + b"event: done\r\ndata: {\r\n\r\n", 502, id="malformed-terminal"),
])
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
def test_trae_chat_requires_output_and_terminal(single_trae_chat, body, status, stream):
    kind, result, marks, logs, aid = single_trae_chat(body, stream=stream)
    if stream and status == 502:
        assert kind == "stream" and result.endswith(b"data: [DONE]\n\n")
        output, failed = [json.loads(line[6:]) for line in result.splitlines() if line.startswith(b"data: {")]
        assert output["choices"][0]["delta"]["content"].startswith("partial-")
        assert output["choices"][0]["finish_reason"] is None
        assert set(failed) == {"error"} and failed["error"]["status"] == status
    else:
        assert kind == "error" and result[0] == status
        failed = result[1]
    assert failed["error"]["type"] == "server_error"
    assert marks == [(aid, status)]
    assert [(row["finish_reason"], row["status_code"]) for row in logs] == [("error", status)]


def test_trae_json_early_done_does_not_complete_later_output(single_trae_chat):
    kind, result, marks, logs, aid = single_trae_chat(_TRAE_DONE + _TRAE_OUTPUT)
    assert kind == "error" and result[0] == 502
    assert result[1]["error"]["type"] == "server_error"
    assert marks == [(aid, 502)] and logs[0]["finish_reason"] == "error"


@pytest.mark.parametrize("terminal,finish", [
    pytest.param(_trae_frame("done", {"finish_reason": "length"}), "length", id="explicit-reason"),
    pytest.param(_trae_frame("done", {}), "stop", id="empty-object"),
    pytest.param(b"event: done\n\n", "stop", id="event-only"),
    pytest.param(b"data: [DONE]\n\n", "stop", id="sentinel"),
    pytest.param(b"event: done\ndata: [DONE]\n\n", "stop", id="named-sentinel"),
])
def test_trae_json_keeps_existing_terminal_shapes(single_trae_chat, terminal, finish):
    body = _trae_frame("output", {"response": "hello", "reasoning_content": "think"}) + terminal
    # The JSON collector has always retained usage sent after the terminal.
    kind, result, marks, logs, aid = single_trae_chat(body + _trae_frame("token_usage", _TRAE_USAGE))
    assert kind == "json" and result["usage"] == _TRAE_USAGE
    choice = result["choices"][0]
    assert choice["message"]["content"] == "hello" and choice["message"]["reasoning_content"] == "think"
    assert choice["finish_reason"] == finish
    assert marks == [(aid, 200)] and [(row["finish_reason"], row["status_code"]) for row in logs] == [(finish, 200)]


def test_trae_json_keeps_tool_only_output(single_trae_chat):
    first = _trae_frame("output", {"tool_calls": [{
        "index": 0, "id": "call-1", "function_call": {"name": "lookup", "arguments": '{"key":'},
    }]})
    second = _trae_frame("output", {"tool_calls": [{
        "index": 0, "function_call": {"arguments": '"value"}'},
    }]})
    kind, result, marks, _, aid = single_trae_chat(first + second + _TRAE_DONE)
    assert kind == "json"
    choice = result["choices"][0]
    assert choice["message"]["tool_calls"] == [{
        "id": "call-1", "type": "function", "function": {"name": "lookup", "arguments": '{"key":"value"}'},
    }]
    assert choice["finish_reason"] == "tool_calls" and marks == [(aid, 200)]


@pytest.mark.parametrize("code,status", [(400, 400), (413, 413), (422, 422), (4001, 404)])
@pytest.mark.parametrize("cross", [False, True])
def test_trae_prelude_deterministic_error_does_not_switch(trae_stream_route, cross, code, status):
    stream = _MockTraeStream(_TRAE_PRELUDE + _trae_frame("error", {"code": code, "message": _SECRET_MESSAGE}))
    first, _, marks, _, calls, other = trae_stream_route(stream, cross)
    kind, (actual, detail) = asyncio.run(_dispatch_trae())
    assert kind == "error" and actual == status
    assert _SECRET_MESSAGE not in str(detail)
    assert calls == ["first"]
    assert detail["error"]["type"] == "invalid_request_error"
    assert marks == []
    assert stream.closes == 1 and other.closes == 0


@pytest.mark.parametrize("cross", [False, True])
@pytest.mark.parametrize("tail,expected_status", [
    (_TRAE_DONE, 503), (b"", 503), (_trae_frame("error", {"code": 503, "msg": _SECRET_MESSAGE}), 503),
    (_trae_frame("error", {"code": 429, "message": _SECRET_MESSAGE}), 429),
])
def test_trae_prelude_empty_or_transient_can_switch(trae_stream_route, cross, tail, expected_status):
    stream = _MockTraeStream(_TRAE_PRELUDE + tail)
    first, second, marks, _, calls, other = trae_stream_route(stream, cross)
    raw, frames = _trae_stream_result()
    assert "from-second" in raw and _SECRET_MESSAGE not in raw
    assert "usage" not in frames[-1]  # Failed account's prelude is not attributed to the next account.
    assert calls == ["first", "second"]
    assert marks == [(first, expected_status), (second, 200)]
    assert stream.closes == other.closes == 1


@pytest.mark.parametrize("output,field", [
    (_TRAE_OUTPUT, "content"), (_trae_frame("output", {"reasoning_content": "think"}), "reasoning_content"),
    (_trae_frame("output", {"tool_calls": [{"id": "call-1", "function_call": {"name": "lookup"}}]}), "tool_calls"),
])
def test_trae_keeps_prelude_usage_on_success(trae_stream_route, output, field):
    stream = _MockTraeStream(_TRAE_PRELUDE + output + _TRAE_DONE)
    first, _, marks, _, calls, _ = trae_stream_route(stream)
    raw, frames = _trae_stream_result()
    assert frames[0]["choices"][0]["delta"][field]
    assert frames[-1]["usage"] == _TRAE_USAGE
    assert frames[-1]["choices"][0]["finish_reason"] == ("tool_calls" if field == "tool_calls" else "stop")
    assert raw.endswith("data: [DONE]\n\n")
    assert calls == ["first"] and marks == [(first, 200)] and stream.closes == 1


@pytest.mark.parametrize("tail,exception,expected_status,error_code", [
    (_trae_frame("error", {"code": 503, "message": _SECRET_MESSAGE}), None, 503, "upstream_stream_error"),
    (b"", httpx.ReadError, 503, "upstream_stream_error"),
    (b"", httpx.ReadTimeout, 504, "upstream_stream_error"),
    (b"", TimeoutError, 504, "upstream_stream_error"),
    (_trae_frame("error", {"code": 429, "message": _SECRET_MESSAGE}), None, 429, "rate_limit_error"),
    (_trae_frame("error", {"code": 422, "message": _SECRET_MESSAGE}), None, 422, "invalid_request_error"),
    (b"", None, 502, "upstream_stream_error"),
])
@pytest.mark.parametrize("responses", [False, True])
def test_trae_post_commit_failure_does_not_splice_or_succeed(
    trae_stream_route, responses, tail, exception, expected_status, error_code,
):
    stream = _MockTraeStream(_TRAE_PRELUDE + _TRAE_OUTPUT + tail, exception(_SECRET_MESSAGE) if exception else None)
    first, _, marks, logs, calls, other = trae_stream_route(stream, cross=True)
    raw, frames = _trae_stream_result(responses)
    assert "from-second" not in raw and _SECRET_MESSAGE not in raw
    if responses:
        assert [frame["delta"] for frame in frames if frame["type"] == "response.output_text.delta"] == ["partial-流"]
        assert not any(frame["type"] == "response.completed" for frame in frames)
        assert frames[-1]["type"] == "response.failed"
        # The Responses bridge normalizes Chat error codes to its supported vocabulary.
        assert frames[-1]["response"]["error"]["code"] == "server_error"
        assert frames[-1]["response"]["status"] == "failed"
    else:
        assert frames[0]["choices"][0]["delta"]["content"] == "partial-流"
        assert frames[0]["choices"][0]["finish_reason"] is None
        assert len(frames) == 2 and set(frames[-1]) == {"error"}
        error = frames[-1]["error"]
        assert set(error) == {"code", "type", "message", "status"}
        assert error["status"] == expected_status and type(error["status"]) is int
        assert error["code"] == error_code
        assert raw.endswith("data: [DONE]\n\n")
    assert calls == ["first"]
    assert marks == ([] if expected_status == 422 else [(first, expected_status)])
    assert logs[-1][4:6] == ("error", expected_status) and logs[-1][-1] == _TRAE_USAGE
    assert stream.closes == 1 and other.closes == 0


def test_trae_closes_primed_stream_without_iteration(trae_stream_route):
    from providers.traework import chat

    stream = _MockTraeStream(_TRAE_PRELUDE + _TRAE_OUTPUT + _TRAE_DONE)
    _, _, marks, _, calls, _ = trae_stream_route(stream)

    async def close():
        kind, opened = await chat.chat_completions(
            {"model": "qwen-3.7-plus", "messages": [{"role": "user", "content": "hi"}], "stream": True}, None,
        )
        assert kind == "stream" and stream.closes == 0
        await opened.aclose()
        await opened.aclose()

    asyncio.run(close())
    assert calls == ["first"] and stream.closes == 1 and marks == []


@pytest.mark.parametrize("expires_at", [1, 9_999_999_999_999], ids=["stale-token", "fresh-token"])
def test_trae_pinned_pick_respects_existing_cooldown(isolated_db, monkeypatch, mock_trae_http, expires_at):
    from providers.traework import chat

    def unexpected_request(request):
        pytest.fail(f"Cooling pinned hop must not make a request: {request.url.path}")

    mock_trae_http(unexpected_request)
    pinned_id = db.add_account({
        "name": "pinned", "uid": "pinned", "provider": "traework", "expires_at": expires_at,
    })
    db.add_account({"name": "sibling", "uid": "sibling", "provider": "traework"})
    monkeypatch.setattr(chat.auth_manager, "_now", lambda: 100.0)
    chat.auth_manager.mark_account_failure(pinned_id, 429)
    with chat.auth_manager.pinned_account(db.get_account(pinned_id)):
        assert asyncio.run(chat._pick(set())) is None
    assert chat.auth_manager._failure_state(pinned_id) == (1, 130.0, 100.0)


def test_trae_pinned_refresh_failure_stays_on_pinned_account(monkeypatch):
    from providers.traework import chat
    from providers.traework.token import TraeWorkAuthError

    pinned = {"id": 17, "provider": "traework", "status": "expired", "expires_at": 1}
    sibling = {"id": 18, "provider": "traework", "status": "expired"}
    refresh_calls = []

    monkeypatch.setattr(chat.auth_manager, "pinned_for", lambda provider: pinned)
    monkeypatch.setattr(chat.db, "get_account", lambda account_id: pinned if account_id == 17 else sibling)

    async def refresh(account):
        refresh_calls.append(account["id"])
        raise TraeWorkAuthError("ExchangeToken failed: HTTP 429 (rate_limit)", status=429, category="rate_limit")

    monkeypatch.setattr(chat, "refresh_account", refresh)

    with pytest.raises(TraeWorkAuthError) as caught:
        asyncio.run(chat._pick(set()))
    error = caught.value
    assert error.status_code == 429
    assert error.code == "account_unavailable"
    assert error.category == "account_unavailable"
    assert refresh_calls == [17]
    assert "payload" not in str(error)


def test_trae_auth_rejection_retries_refreshed_same_account(monkeypatch):
    from providers.traework import chat
    from providers.traework.llm_chat import TraeWorkChatError

    account = {"id": 21, "provider": "traework", "access_token": "stale"}
    fresh = {**account, "access_token": "fresh"}
    picks = []
    marks = []
    refreshes = []
    collects = []

    async def pick(tried):
        picks.append(set(tried))
        return account

    async def refresh(row):
        refreshes.append(row["access_token"])
        return fresh

    async def collect(row, payload, model):
        collects.append(row["access_token"])
        if len(collects) == 1:
            raise TraeWorkChatError("authentication failed", status_code=401, category="auth", retry_auth=True)
        return {"text": "ok", "reasoning": "", "tool_calls": [], "usage": None, "finish": "stop"}

    monkeypatch.setattr(chat, "_pick", pick)
    monkeypatch.setattr(chat, "refresh_account", refresh)
    monkeypatch.setattr(chat, "_collect_llm", collect)
    monkeypatch.setattr(chat.auth_manager, "account_attempt_limit", lambda *args, **kwargs: 2)
    monkeypatch.setattr(chat.auth_manager, "mark_account_failure", lambda aid, status: marks.append((aid, status)))
    monkeypatch.setattr(chat.auth_manager, "mark_account_success", lambda aid: marks.append((aid, 200)))
    monkeypatch.setattr(chat, "_log", lambda *args: None)

    kind, body = asyncio.run(chat.chat_completions({"model": "auto", "messages": [{"role": "user", "content": "hi"}]}, None))
    assert kind == "json"
    assert body["choices"][0]["message"]["content"] == "ok"
    assert picks == [set()]
    assert refreshes == ["stale"]
    assert collects == ["stale", "fresh"]
    assert marks == [(21, 200)]


@pytest.mark.parametrize("stream", [False, True], ids=["json", "stream"])
@pytest.mark.parametrize("phase,pinned", [
    pytest.param("preemptive", False, id="preemptive"),
    pytest.param("preemptive-expired-row", False, id="preemptive-expired-row"),
    pytest.param("preemptive-expired-row", True, id="preemptive-pinned-expired-row"),
    pytest.param("after-rejection", False, id="after-rejection"),
    pytest.param("after-rejection", True, id="after-rejection-pinned"),
])
@pytest.mark.parametrize("status,body,category,cooldown", [
    pytest.param(400, _exchange_payload("InvalidParameter", nested="refresh token and client not match"),
                 "refresh_token_client_mismatch", 5, id="client-mismatch"),
    pytest.param(400, _exchange_payload("invalid_token"), "auth", 30, id="confirmed-auth-400"),
    pytest.param(429, _exchange_payload("invalid_token"), "rate_limit", 30, id="rate-limit"),
    pytest.param(503, _exchange_payload("invalid_token"), "upstream", 5, id="upstream-error"),
    pytest.param(403, "", "forbidden", 30, id="bare-403"),
    pytest.param(403, _exchange_payload("invalid_token"), "auth", 30, id="confirmed-auth-403"),
    pytest.param(401, "", "auth", 30, id="confirmed-auth-401"),
])
def test_trae_refresh_failure_keeps_wire_status_without_token_writeback(
    isolated_db, monkeypatch, tmp_path, mock_trae_http, stream, phase, pinned, status, body, category, cooldown,
):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from providers.traework import chat, llm_chat, token

    private_pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ).decode("ascii")
    monkeypatch.setenv("CB_TRAEWORK_AUTH_DIR", str(tmp_path))
    auth_path = _storage_file(tmp_path, {"token": "old-access", "refreshToken": "old-refresh", "userId": "tw"})
    before = auth_path.read_bytes()
    account_id = db.add_account({
        "name": "tw", "uid": "tw", "provider": "traework",
        "access_token": "old-access", "refresh_token": "old-refresh",
        "expires_at": 9_999_999_999_999 if phase == "after-rejection" or pinned else 1,
        "status": "expired" if phase == "preemptive-expired-row" else "active",
        "extra": {"host": "https://mock.invalid", "auth_path": str(auth_path), "private_key_pem": private_pem},
    })
    account = db.get_account(account_id)
    if pinned:
        sibling_id = db.add_account({
            "name": "sibling", "uid": "sibling", "provider": "traework", "access_token": "sibling-access",
        })
    monkeypatch.setattr(chat.auth_manager, "_now", lambda: 100.0)
    calls = []

    def respond(request):
        calls.append(request.url.path)
        assert request.method == "POST"
        assert request.headers["x-cloudide-token"] == "old-access"
        if request.url.path == llm_chat.LLM_CHAT_PATH:
            return httpx.Response(401, text=_SECRET_MESSAGE)
        assert request.url.path == token.EXCHANGE_PATH
        assert request.url.host == "mock.invalid"
        assert json.loads(request.content)["RefreshToken"] == "old-refresh"
        return httpx.Response(status, **({"json": body} if isinstance(body, dict) else {"text": body}))

    mock_trae_http(respond)
    with chat.auth_manager.pinned_account(account) if pinned else nullcontext():
        result = asyncio.run(chat.chat_completions({
            "model": "auto", "messages": [{"role": "user", "content": "hi"}], "stream": stream,
        }, None))
        assert chat.auth_manager.account_is_cooling_down(account_id)
        assert asyncio.run(chat._pick(set())) is None
    if pinned:
        assert db.get_account(sibling_id)["total_requests"] == 0
        assert chat.auth_manager._failure_state(sibling_id)[0] == 0

    diagnostic = f"ExchangeToken failed: HTTP {status} ({category})"
    if category == "auth":
        diagnostic += "；请打开 TraeWork 重新登录后再导入"
    assert result == ("error", (status, {"error": {
        "message": diagnostic, "type": "server_error", "code": "account_unavailable",
    }}))
    expected_calls = [llm_chat.LLM_CHAT_PATH] if phase == "after-rejection" else []
    expected_calls.append(token.EXCHANGE_PATH)
    assert calls == expected_calls
    assert chat.auth_manager._failure_state(account_id) == (1, 100.0 + cooldown, 100.0)
    if phase == "after-rejection":
        with db.connection() as conn:
            assert [tuple(row) for row in conn.execute(
                "SELECT account_id, status_code, finish_reason, error_msg FROM logs"
            )] == [(account_id, status, "error", diagnostic)]
    saved = db.get_account(account_id)
    assert saved["total_requests"] == account["total_requests"] + int(phase == "after-rejection")
    assert saved["status"] == ("expired" if category == "auth" else account["status"])
    for field in ("access_token", "refresh_token", "expires_at", "refresh_expires_at", "extra"):
        assert saved[field] == account[field]
    assert auth_path.read_bytes() == before
    assert not auth_path.with_name("storage.json.buddy2api.bak").exists()


@pytest.fixture
def trae_fallback_account(isolated_db, monkeypatch, tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from providers.traework import chat

    private_pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ).decode("ascii")
    monkeypatch.setenv("CB_TRAEWORK_AUTH_DIR", str(tmp_path))
    monkeypatch.setattr(chat.auth_manager, "_now", lambda: 100.0)
    auth_path = _storage_file(tmp_path, {"token": "old-access", "refreshToken": "old-refresh", "userId": "tw"})

    def add(status):
        account_id = db.add_account({
            "name": "tw", "uid": "tw", "provider": "traework", "status": status,
            "access_token": "old-access", "refresh_token": "old-refresh", "expires_at": 1,
            "extra": {"host": "https://mock.invalid", "auth_path": str(auth_path), "private_key_pem": private_pem},
        })
        return db.get_account(account_id), auth_path

    return add


@pytest.mark.parametrize("entry", ["provider", "chat"])
@pytest.mark.parametrize("healthy_gate", ["eligible", "excluded", "cooling"])
def test_trae_unpinned_pickers_exhaust_active_before_expired(
    isolated_db, monkeypatch, entry, healthy_gate,
):
    from providers.traework import PROVIDER, chat
    from providers.traework.token import TraeWorkAuthError

    def add(uid, *, status="active", priority=0, expires_at=1):
        return db.add_account({
            "name": uid, "uid": uid, "provider": "traework", "status": status,
            "priority": priority, "expires_at": expires_at,
        })

    stale = add("stale", priority=10)
    healthy = add("healthy", expires_at=9_999_999_999_999)
    excluded_expired = add("excluded-expired", status="expired")
    cooling_expired = add("cooling-expired", status="expired")
    expired = add("expired", status="expired")
    exclude = {excluded_expired}
    chat.auth_manager.mark_account_failure(cooling_expired, 429)
    if healthy_gate == "excluded":
        exclude.add(healthy)
    elif healthy_gate == "cooling":
        chat.auth_manager.mark_account_failure(healthy, 429)
    original_exclude = set(exclude)
    renewed = []

    async def renew(account):
        account_id = account["id"]
        renewed.append(account_id)
        if account_id == stale:
            # Only the local exclusion prevents a second attempt in the
            # expired sweep: the mocked failure does not record cooldown.
            db.update_account(stale, {"status": "expired"})
            raise TraeWorkAuthError("synthetic renewal failure", status=401, reauth=True)
        assert account_id == expired
        return {**account, "status": "active", "expires_at": 9_999_999_999_999}

    monkeypatch.setattr(chat, "renew_account", renew)
    pick = PROVIDER.pick_account_with_fallback if entry == "provider" else chat._pick
    chosen = asyncio.run(pick(exclude))
    assert chosen["id"] == (healthy if healthy_gate == "eligible" else expired)
    assert renewed == ([stale] if healthy_gate == "eligible" else [stale, expired])
    assert exclude == original_exclude


@pytest.mark.parametrize("initial_status", ["active", "expired"])
@pytest.mark.parametrize("status,body,category,cooldown", [
    pytest.param(400, _exchange_payload("invalid_token"), "auth", 30, id="confirmed-auth-400"),
    pytest.param(403, _SECRET_MESSAGE, "forbidden", 30, id="bare-403"),
    pytest.param(429, _exchange_payload("invalid_token"), "rate_limit", 30, id="rate-limit"),
    pytest.param(503, _exchange_payload("invalid_token"), "upstream", 5, id="upstream-error"),
    pytest.param(400, _exchange_payload("InvalidParameter", nested="refresh token and client not match"),
                 "refresh_token_client_mismatch", 5, id="client-mismatch"),
])
def test_trae_provider_fallback_classifies_refresh_failure(
    traework_enabled, trae_fallback_account, mock_trae_http, caplog, initial_status, status, body, category, cooldown,
):
    from providers.traework import chat, token

    account, auth_path = trae_fallback_account(initial_status)
    account_id = account["id"]
    before = auth_path.read_bytes()
    calls = []

    def respond(request):
        calls.append(request.url.path)
        assert request.method == "POST" and request.url.host == "mock.invalid"
        assert request.url.path == token.EXCHANGE_PATH
        assert request.headers["x-cloudide-token"] == "old-access"
        assert json.loads(request.content)["RefreshToken"] == "old-refresh"
        return httpx.Response(status, **({"json": body} if isinstance(body, dict) else {"text": body}))

    mock_trae_http(respond)
    provider = providers.get_provider("traework")
    excluded = {account_id + 1}
    assert asyncio.run(provider.pick_account_with_fallback(excluded)) is None
    assert asyncio.run(provider.pick_account_with_fallback(excluded)) is None
    assert excluded == {account_id + 1}
    assert calls == [token.EXCHANGE_PATH]
    assert chat.auth_manager._failure_state(account_id) == (1, 100.0 + cooldown, 100.0)
    saved = db.get_account(account_id)
    assert saved["status"] == ("expired" if category == "auth" else initial_status)
    for field in ("access_token", "refresh_token", "expires_at", "refresh_expires_at", "extra", "total_requests"):
        assert saved[field] == account[field]
    assert auth_path.read_bytes() == before
    assert not auth_path.with_name("storage.json.buddy2api.bak").exists()
    diagnostic = f"ExchangeToken failed: HTTP {status} ({category})"
    if category == "auth":
        diagnostic += "；请打开 TraeWork 重新登录后再导入"
    assert diagnostic in caplog.text and _SECRET_MESSAGE not in caplog.text


def test_trae_router_empty_queue_fallback_obeys_cooldown(
    traework_enabled, trae_fallback_account, monkeypatch, mock_trae_http,
):
    from providers.traework import chat, token

    account, _ = trae_fallback_account("expired")
    calls = []

    def respond(request):
        assert request.method == "POST" and request.url.host == "mock.invalid"
        assert request.url.path == token.EXCHANGE_PATH
        calls.append(request.url.path)
        if len(calls) == 1:
            return httpx.Response(429, json=_exchange_payload("invalid_token"))
        return httpx.Response(200, json={"Result": {
            "Token": "new-access", "RefreshToken": "new-refresh", "TokenExpireAt": "2099-01-01T00:00:00Z",
        }})

    mock_trae_http(respond)
    name, key = "traework/qwen-3.7-plus", {"default_channel": "traework"}
    assert router.account_queue(name, key) == []
    assert asyncio.run(router._request_queue(name, key)) == []
    assert calls == [token.EXCHANGE_PATH]  # The real router tried the registered provider.
    assert asyncio.run(router._request_queue(name, key)) == []
    assert calls == [token.EXCHANGE_PATH]  # A cooling expired row must not be exchanged again.
    monkeypatch.setattr(chat.auth_manager, "_now", lambda: 131.0)
    [(channel, fresh)] = asyncio.run(router._request_queue(name, key))
    assert channel == "traework" and fresh["id"] == account["id"] and fresh["status"] == "active"
    assert fresh["access_token"] == "new-access"
    assert calls == [token.EXCHANGE_PATH, token.EXCHANGE_PATH]


def test_trae_provider_fallback_keeps_pin_and_exclusions(
    traework_enabled, trae_fallback_account, mock_trae_http,
):
    from providers.traework import chat

    def unexpected_request(request):
        pytest.fail(f"Pinned fallback must not renew or try a sibling: {request.url.path}")

    mock_trae_http(unexpected_request)
    pinned, _ = trae_fallback_account("expired")
    db.add_account({"name": "sibling", "uid": "sibling", "provider": "traework", "status": "expired"})
    provider = providers.get_provider("traework")
    with chat.auth_manager.pinned_account(pinned):
        assert asyncio.run(provider.pick_account_with_fallback())["id"] == pinned["id"]
        assert asyncio.run(provider.pick_account_with_fallback({pinned["id"]})) is None
        chat.auth_manager.mark_account_failure(pinned["id"], 429)
        assert asyncio.run(provider.pick_account_with_fallback()) is None


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("status,expected_status", [(403, "active"), (401, "expired")])
def test_trae_http_rejection_after_successful_refresh(
    isolated_db, monkeypatch, mock_trae_http, stream, status, expected_status,
):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    from providers.traework import chat, llm_chat, token

    private_pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ).decode("ascii")
    account_id = db.add_account({
        "name": "tw", "uid": "tw", "provider": "traework",
        "access_token": "old-access", "refresh_token": "old-refresh", "expires_at": 9_999_999_999_999,
        "extra": {"host": "https://mock.invalid", "private_key_pem": private_pem},
    })
    monkeypatch.setattr(chat.auth_manager, "_now", lambda: 100.0)
    calls = []

    def respond(request):
        path = request.url.path
        calls.append((path, request.headers["x-cloudide-token"]))
        assert request.method == "POST"
        if path == llm_chat.LLM_CHAT_PATH:
            return httpx.Response(status)
        assert path == token.EXCHANGE_PATH and request.url.host == "mock.invalid"
        assert json.loads(request.content)["RefreshToken"] == "old-refresh"
        assert db.get_account(account_id)["status"] == "active"
        assert chat.auth_manager._failure_state(account_id)[0] == 0
        return httpx.Response(200, json={"Result": {
            "Token": "new-access", "RefreshToken": "new-refresh", "TokenExpireAt": "2099-01-01T00:00:00Z",
        }})

    mock_trae_http(respond)
    result = asyncio.run(chat.chat_completions({
        "model": "auto", "messages": [{"role": "user", "content": "hi"}], "stream": stream,
    }, None))

    diagnostic = f"TraeWork upstream HTTP {status} (auth)"
    assert result == ("error", (status, {"error": {"message": diagnostic, "type": "server_error"}}))
    assert calls == [
        (llm_chat.LLM_CHAT_PATH, "old-access"), (token.EXCHANGE_PATH, "old-access"),
        (llm_chat.LLM_CHAT_PATH, "new-access"),
    ]
    assert chat.auth_manager._failure_state(account_id) == (1, 130.0, 100.0)
    assert chat.auth_manager.account_is_cooling_down(account_id)
    with db.connection() as conn:
        assert [tuple(row) for row in conn.execute(
            "SELECT account_id, stream, status_code, finish_reason, error_msg FROM logs"
        )] == [(account_id, int(stream), status, "error", diagnostic)]
    saved = db.get_account(account_id)
    assert saved["total_requests"] == 1
    assert saved["access_token"] == "new-access" and saved["refresh_token"] == "new-refresh"
    assert saved["status"] == expected_status


@pytest.mark.parametrize("endpoint", ["chat-json", "chat-stream", "quota", "checkin", "claim"])
@pytest.mark.parametrize("wire_status,wire_body,renewal_fails", [
    pytest.param(403, {}, False, id="bare-403"),
    pytest.param(403, {"code": 1001}, False, id="403-with-quota-auth-code"),
    pytest.param(401, {}, False, id="confirmed-expiry"),
    pytest.param(429, {"code": 1001}, False, id="rate-limit"),
    pytest.param(401, {}, True, id="renewal-failure"),
])
def test_trae_endpoint_auth_classification(
    isolated_db, monkeypatch, mock_trae_http, endpoint, wire_status, wire_body, renewal_fails,
):
    from providers.traework import chat, llm_chat, quota, token

    aid = db.add_account({
        "name": "synthetic", "uid": "synthetic", "provider": "traework",
        "access_token": "old", "expires_at": 9_999_999_999_999,
        "extra": {"host": "https://mock.invalid"},
    })
    account = db.get_account(aid)
    monkeypatch.setattr(chat.auth_manager, "_now", lambda: 100.0)
    is_chat = endpoint.startswith("chat-")
    path = {
        "chat-json": llm_chat.LLM_CHAT_PATH, "chat-stream": llm_chat.LLM_CHAT_PATH,
        "quota": quota.USAGE_PATH, "checkin": quota.CHECKIN_STATUS_PATH,
        "claim": quota.CHECKIN_CLAIM_PATH,
    }[endpoint]
    calls = []
    renewal_error = "ExchangeToken failed: HTTP 503 (upstream)"

    async def refresh(row):
        assert row["id"] == aid and row["access_token"] == "old"
        calls.append("refresh")
        if renewal_fails:
            raise token.TraeWorkAuthError(renewal_error, status=503, category="upstream")
        db.update_account(aid, {"access_token": "new"})
        return db.get_account(aid)

    def respond(request):
        assert request.method == "POST"
        actual = request.url.path
        calls.append((actual, request.headers["authorization"]))
        if endpoint == "claim" and actual == quota.CHECKIN_STATUS_PATH:
            return httpx.Response(200, json={"checked_in": False})
        assert actual == path
        # 429 must win over even an auth-looking quota/check-in envelope.
        return httpx.Response(wire_status, json=wire_body)

    monkeypatch.setattr(chat, "refresh_account", refresh)
    monkeypatch.setattr(quota, "refresh_account", refresh)
    mock_trae_http(respond)
    result_status = 503 if renewal_fails else wire_status
    if is_chat:
        kind, (status, body) = asyncio.run(chat.chat_completions({
            "model": "auto", "messages": [{"role": "user", "content": "hi"}],
            "stream": endpoint == "chat-stream",
        }, None))
        assert kind == "error" and status == result_status
        if renewal_fails:
            assert body["error"]["code"] == "account_unavailable"
            assert body["error"]["message"] == renewal_error
        else:
            category = "rate_limit" if wire_status == 429 else "auth"
            assert body["error"]["message"] == f"TraeWork upstream HTTP {wire_status} ({category})"
        expected_state = (1, 105.0 if renewal_fails else 130.0, 100.0)
        expected_status = "expired" if wire_status == 401 and not renewal_fails else "active"
    else:
        operation = {"quota": quota.fetch_quota, "checkin": quota.fetch_checkin, "claim": quota.claim_checkin}
        result = asyncio.run(operation[endpoint](account))
        diagnostic = renewal_error if renewal_fails else {
            401: quota.LOGIN_EXPIRED,
            403: quota.LOGIN_EXPIRED if wire_body else "HTTP 403",
            429: "HTTP 429 (rate_limit)",
        }[wire_status]
        if endpoint == "quota":
            assert not result.ok and result.account_id == aid and result.message == diagnostic
        else:
            assert not result["ok"] and result["account_id"] == aid
            assert result["status_code"] == result_status and result["message"] == diagnostic
        expected_state, expected_status = (0, 0.0, 0.0), "active"

    expected_calls = [(quota.CHECKIN_STATUS_PATH, "Cloud-IDE-JWT old")] if endpoint == "claim" else []
    expected_calls.append((path, "Cloud-IDE-JWT old"))
    attempts_refresh = wire_status == 401 or (wire_status == 403 and (is_chat or bool(wire_body)))
    if attempts_refresh:
        expected_calls.append("refresh")
        if not renewal_fails:
            expected_calls.append((path, "Cloud-IDE-JWT new"))
    assert calls == expected_calls
    assert chat.auth_manager._failure_state(aid) == expected_state
    saved = db.get_account(aid)
    assert saved["status"] == expected_status
    assert saved["access_token"] == ("new" if attempts_refresh and not renewal_fails else "old")


@pytest.mark.parametrize("endpoint", ["quota", "checkin", "claim"])
def test_trae_message_only_auth_rejection_after_refresh(monkeypatch, mock_trae_http, endpoint):
    from providers.traework import quota

    account = {"id": 99, "access_token": "old", "extra": {"host": "https://mock.invalid"}}
    path = quota.USAGE_PATH if endpoint == "quota" else quota.CHECKIN_STATUS_PATH
    attempts = []
    renewals = []

    def respond(request):
        assert request.method == "POST" and request.url.host == "mock.invalid"
        actual = request.url.path
        attempts.append((actual, request.headers["authorization"]))
        if endpoint == "claim" and actual == quota.CHECKIN_CLAIM_PATH:
            return httpx.Response(200, json={"code": 0})
        assert actual == path
        return httpx.Response(200, json={"message": "not able to authenticate you"})

    async def refresh(row):
        renewals.append((row["id"], row["access_token"]))
        return {**row, "access_token": "new"}

    monkeypatch.setattr(quota, "refresh_account", refresh)
    mock_trae_http(respond)
    operation = {"quota": quota.fetch_quota, "checkin": quota.fetch_checkin, "claim": quota.claim_checkin}
    result = asyncio.run(operation[endpoint](account))

    assert renewals == [(99, "old")]
    if endpoint == "claim":
        assert quota.CHECKIN_CLAIM_PATH not in [request_path for request_path, _ in attempts]
    assert attempts == [(path, "Cloud-IDE-JWT old"), (path, "Cloud-IDE-JWT new")]
    if endpoint == "quota":
        assert (result.ok, result.account_id, result.message) == (False, 99, quota.LOGIN_EXPIRED)
    else:
        assert (result["ok"], result["status_code"], result["message"]) == (False, 200, quota.LOGIN_EXPIRED)
        assert result["account_id"] == 99
        assert not result["claimed"]


def test_exchange_2xx_non_dict_json_is_bounded_error(monkeypatch):
    from providers.traework import token

    class FakeResponse:
        status_code = 200

        def json(self):
            return ["not", "an", "exchange", "payload"]

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            return FakeResponse()

    monkeypatch.setattr(token.httpx, "AsyncClient", FakeClient)
    monkeypatch.setattr(token, "_load_device_key", lambda value: object())
    monkeypatch.setattr(token, "_device_proof", lambda refresh, key, client_id: {})
    account = {
        "id": 22,
        "access_token": "access",
        "refresh_token": "refresh",
        "extra": {"private_key_pem": "synthetic", "public_key_pem": "synthetic-public"},
    }

    with pytest.raises(token.TraeWorkAuthError) as caught:
        asyncio.run(token.refresh_account(account))
    error = caught.value
    assert error.status_code == 502
    assert str(error) == "ExchangeToken response missing Token"
    assert "not an exchange payload" not in str(error)
