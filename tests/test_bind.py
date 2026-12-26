"""Admission and the routing queue, the two halves of the old binder.

The binder is gone, split into one name-only gate and one queue:

* ``router.admit_model(key, name)`` judges the *name* and hands back the bare
  inner id, or rejects with 400. It never looks at accounts, so a model stays
  admitted even when every pool is empty. There is no 403 any more 鈥?that code
  was the old channel-mismatch rejection and nothing answers with it now.
* ``router.account_queue(name, key)`` is the ordered list of accounts a request
  would spend, one flat cross-channel order (priority, channel order, id),
  narrowed by the name's prefix and by the key's channel.

``router.chat_after_name`` / ``router.responses_after_name`` walk that queue.
"""

import asyncio
import copy
import json

import httpx
import pytest
from fastapi import HTTPException

import credential_crypto
import database as db
import providers
import router
import routing
import server


class _QwenStub:
    id = "qwenwork"
    display_name = "QwenWork"
    checkin_supported = False

    def __init__(self):
        self.last_payload = None
        self.last_api_key_info = None

    def list_models(self):
        return [{"id": "auto"}, {"id": "qwork-advanced"}]

    def alias_map(self):
        return {}

    def accepts_model(self, inner):
        return inner in {"auto", "qwork-advanced"}

    def translate_model(self, model):
        return model

    def pick_account(self, exclude_ids=None):
        return None

    async def pick_account_with_fallback(self, exclude_ids=None):
        return None

    async def has_usable_account(self):
        return False

    async def chat_completions(self, payload, api_key_info):
        self.last_payload = payload
        self.last_api_key_info = api_key_info
        return (
            "json",
            {
                "id": "chatcmpl-stub",
                "object": "chat.completion",
                "model": payload.get("model"),
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )


@pytest.fixture()
def qwen_enabled(monkeypatch):
    monkeypatch.setenv("CB_GATEWAY_PROVIDERS", "workbuddy,qwenwork")
    stub = _QwenStub()
    previous = providers._LOADED.get("qwenwork")
    providers.register_provider(stub)
    yield stub
    if previous is not None:
        providers._LOADED["qwenwork"] = previous
    else:
        providers._LOADED.pop("qwenwork", None)


def _pool(monkeypatch, **pools):
    """Give named channels a literal pool, so a queue never reads the real table."""
    table = {channel: [dict(row) for row in rows] for channel, rows in pools.items()}

    def fake_pool(channel):
        return [dict(row) for row in table.get(channel, [])]

    monkeypatch.setattr(routing, "channel_pool", fake_pool)
    return table


def _account(channel, account_id, priority=0, **extra):
    row = {
        "id": account_id,
        "provider": channel,
        "status": "active",
        "priority": priority,
    }
    row.update(extra)
    return row


def _channels(name=None, key=None):
    """The distinct channels of the queue, in the order the walk would try them."""
    seen = []
    for channel, _account_row in router.account_queue(name, key):
        if channel not in seen:
            seen.append(channel)
    return seen


def _rejected(key, name) -> dict:
    """Run admission and return its error body; a 403 here is a contract break."""
    with pytest.raises(HTTPException) as err:
        router.admit_model(key, name)
    error = err.value
    assert error.status_code == 400, error.detail
    assert error.status_code != 403, "admission must never answer 403 again"
    return error.detail["error"]


# --------------------------------------------------------------- admission


def test_unprefixed_auto_on_workbuddy_key():
    assert router.admit_model({"default_channel": "workbuddy"}, "auto") == "auto"


def test_namespaced_workbuddy_strips_inner():
    assert router.admit_model({"default_channel": "workbuddy"}, "workbuddy/glm-5.2") == "glm-5.2"


def test_workbuddy_gpt_alias_accepted():
    assert router.admit_model({"default_channel": "workbuddy"}, "workbuddy/gpt-5.5") == "gpt-5.5"


def test_bare_qwork_advanced_on_workbuddy_key_rejected():
    error = _rejected({"default_channel": "workbuddy"}, "qwork-advanced")
    assert error["code"] == "unknown_model"
    assert error["type"] == "invalid_request_error"


def test_any_channel_prefix_selects_that_channel(qwen_enabled, monkeypatch):
    _pool(monkeypatch, qwenwork=[_account("qwenwork", 11)])
    assert router.admit_model({"default_channel": "*"}, "qwenwork/qwork-advanced") == "qwork-advanced"
    assert _channels("qwenwork/qwork-advanced", {"default_channel": "*"}) == ["qwenwork"]


def test_any_channel_auto_uses_first_channel_with_an_account(qwen_enabled, monkeypatch):
    _pool(monkeypatch, qwenwork=[_account("qwenwork", 11)])
    assert router.admit_model({"default_channel": "*"}, "auto") == "auto"
    assert _channels("auto", {"default_channel": "*"}) == ["qwenwork"]


def test_any_channel_auto_stays_on_first_active_account_even_if_later_channels_exist(
    qwen_enabled, monkeypatch
):
    _pool(
        monkeypatch,
        workbuddy=[_account("workbuddy", 1)],
        qwenwork=[_account("qwenwork", 2)],
    )
    # An equal priority leaves the configured channel order to decide, and
    # workbuddy comes first there.
    assert _channels("auto", {"default_channel": "*"})[0] == "workbuddy"


def test_any_channel_bare_model_uses_the_channel_that_accepts_it(qwen_enabled, monkeypatch):
    _pool(monkeypatch, qwenwork=[_account("qwenwork", 11)])
    assert _channels("qwork-advanced", {"default_channel": "*"}) == ["qwenwork"]


def test_any_channel_unknown_bare_model_is_rejected(qwen_enabled):
    error = _rejected({"default_channel": "*"}, "not-a-real-model")
    assert error["code"] == "unknown_model"


def test_specific_key_still_rejects_another_channel_prefix(qwen_enabled):
    error = _rejected({"default_channel": "workbuddy"}, "qwenwork/qwork-advanced")
    assert error["code"] == "model_not_allowed"


def test_prefix_mismatch_is_400_not_403(qwen_enabled):
    """The old binder answered 403 here; the gate answers 400 model_not_allowed."""
    error = _rejected({"default_channel": "qwenwork"}, "workbuddy/auto")
    assert error["code"] == "model_not_allowed"
    assert "not available for this API key" in error["message"]


def test_every_rejection_code_is_a_400_and_never_a_403(monkeypatch):
    monkeypatch.setenv("CB_GATEWAY_PROVIDERS", "workbuddy,qwenwork")
    cases = [
        ({"default_channel": "workbuddy"}, "workbuddy/", "invalid_model"),
        ({"default_channel": "workbuddy"}, 123, "invalid_model"),
        ({"default_channel": "workbuddy"}, "qclaw/default", "channel_retired"),
        # traework is a known channel id that this run does not enable.
        ({"default_channel": "workbuddy"}, "traework/auto", "unknown_channel"),
        ({"default_channel": "workbuddy"}, "qwenwork/qwork-advanced", "model_not_allowed"),
        ({"default_channel": "workbuddy"}, "not-a-real-model", "unknown_model"),
    ]
    for key, name, code in cases:
        error = _rejected(key, name)
        assert error["code"] == code, (name, error)
        assert error["type"] == "invalid_request_error"
        assert sorted(error) == ["code", "message", "type"]


def test_allowed_models_whitelist_accepts_a_translation_of_the_inner_id(monkeypatch):
    # The whitelist is matched against every legal spelling of the request, so a
    # key that stores the channel's translated id is not rejected.
    monkeypatch.setenv("CB_GATEWAY_PROVIDERS", "workbuddy,qwenwork")
    key = {"default_channel": "qwenwork", "allowed_models": ["qwork-advanced"]}
    assert router.admit_model(key, "qwenwork/qwork-advanced") == "qwork-advanced"
    assert router.admit_model({"default_channel": "qwenwork", "allowed_models": ["qwenwork/qwork-advanced"]}, "qwenwork/qwork-advanced") == "qwork-advanced"
    error = _rejected({"default_channel": "qwenwork", "allowed_models": ["glm-5.2"]}, "qwenwork/qwork-advanced")
    assert error["code"] == "model_not_allowed"


def test_unprefixed_auto_on_qwenwork_key(qwen_enabled, monkeypatch):
    _pool(monkeypatch, qwenwork=[_account("qwenwork", 11)])
    assert router.admit_model({"default_channel": "qwenwork"}, "auto") == "auto"
    assert _channels("auto", {"default_channel": "qwenwork"}) == ["qwenwork"]


def test_unprefixed_auto_on_disabled_qwenwork_key(monkeypatch):
    monkeypatch.setenv("CB_GATEWAY_PROVIDERS", "workbuddy")
    # The pin, not the model, is the reason: the key's own channel is switched
    # off, and that is what the caller has to fix. (Same answer the pre-refactor
    # binder gave for this exact case: auto + qwenwork key + qwenwork off.)
    error = _rejected({"default_channel": "qwenwork"}, "auto")
    assert error["code"] == "unknown_channel"


def test_glm_on_qwenwork_key_rejected(qwen_enabled):
    error = _rejected({"default_channel": "qwenwork"}, "glm-5.2")
    assert error["code"] == "unknown_model"


def test_qwenwork_flag_off_namespaced(monkeypatch):
    monkeypatch.setenv("CB_GATEWAY_PROVIDERS", "workbuddy")
    error = _rejected({"default_channel": "qwenwork"}, "qwenwork/qwork-advanced")
    assert error["code"] == "unknown_channel"
    assert "Unknown or disabled channel 'qwenwork'" in error["message"]


def test_qwenwork_namespaced_ok(qwen_enabled):
    assert router.admit_model({"default_channel": "qwenwork"}, "qwenwork/qwork-advanced") == "qwork-advanced"


def test_qwenwork_glm_inner_invalid(qwen_enabled):
    error = _rejected({"default_channel": "qwenwork"}, "qwenwork/glm-5.2")
    assert error["code"] == "unknown_model"
    assert error["message"] == "Unknown model 'qwenwork/glm-5.2'"


# ------------------------------------------------------------------- queue


def test_queue_orders_by_account_priority_across_channels(monkeypatch):
    """One flat order: the best account wins, not the channel's best account."""
    monkeypatch.setenv("CB_GATEWAY_PROVIDERS", "workbuddy,loomy")
    _pool(
        monkeypatch,
        workbuddy=[_account("workbuddy", 1, priority=0), _account("workbuddy", 2, priority=0)],
        loomy=[_account("loomy", 3, priority=9)],
    )
    assert router.admit_model({"default_channel": "*"}, "auto") == "auto"
    # loomy's single account outranks both workbuddy accounts, so the walk enters
    # loomy first even though workbuddy leads the configured channel order.
    assert [channel for channel, _row in router.account_queue("auto", {"default_channel": "*"})] == [
        "loomy",
        "workbuddy",
        "workbuddy",
    ]


def test_a_leftover_factor_setting_cannot_move_the_queue(qwen_enabled, monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "gateway.db")
    db.init_db()
    """The switches are gone; their settings row must be dead data."""
    _pool(
        monkeypatch,
        workbuddy=[_account("workbuddy", 1, priority=0)],
        qwenwork=[_account("qwenwork", 2, priority=9)],
    )
    # Priority decides: qwenwork's 9 beats workbuddy's 0.
    assert _channels("auto", {"default_channel": "*"})[0] == "qwenwork"
    db.set_setting("routing_factors", {"priority": False, "channel_order": False})
    assert _channels("auto", {"default_channel": "*"})[0] == "qwenwork"


def test_queue_is_empty_without_a_pool(qwen_enabled, monkeypatch):
    _pool(monkeypatch)
    assert router.account_queue("qwenwork/qwork-advanced", {"default_channel": "qwenwork"}) == []
    assert router.account_queue(None, None) == []


def test_queue_keeps_the_whole_pool_when_no_model_is_named(qwen_enabled, monkeypatch):
    _pool(
        monkeypatch,
        workbuddy=[_account("workbuddy", 1)],
        qwenwork=[_account("qwenwork", 2)],
    )
    # name=None is the admin page's view: every channel, no model filter.
    assert sorted(_channels(None, None)) == ["qwenwork", "workbuddy"]


def test_a_bound_key_never_leaves_its_channel(qwen_enabled, monkeypatch):
    _pool(
        monkeypatch,
        workbuddy=[_account("workbuddy", 1)],
        qwenwork=[_account("qwenwork", 2)],
    )
    assert _channels("auto", {"default_channel": "qwenwork"}) == ["qwenwork"]
    # "*" is the only value that unlocks the whole pool.
    assert _channels("auto", {"default_channel": "*"}) == ["workbuddy", "qwenwork"]


# --------------------------------------------------------------- dispatch


def test_empty_queue_is_503_channel_unavailable(qwen_enabled, monkeypatch):
    _pool(monkeypatch)
    result = asyncio.run(
        router.chat_after_name(
            "qwenwork/qwork-advanced",
            {"model": "qwenwork/qwork-advanced", "messages": []},
            {"default_channel": "qwenwork"},
        )
    )
    assert result[0] == "error"
    status, body = result[1]
    assert status == 503
    assert body["error"]["code"] == "channel_unavailable"
    assert qwen_enabled.last_payload is None


def test_after_queue_is_awaited_once_only_when_the_queue_is_not_empty(
    qwen_enabled, monkeypatch
):
    _pool(monkeypatch, qwenwork=[_account("qwenwork", 11)])
    seen = []

    async def after_queue(queue):
        seen.append(queue)

    result = asyncio.run(
        router.chat_after_name(
            "qwenwork/qwork-advanced",
            {"model": "qwenwork/qwork-advanced", "messages": []},
            {"default_channel": "qwenwork"},
            after_queue=after_queue,
        )
    )
    assert result[0] == "json"
    assert len(seen) == 1
    assert [(channel, row["id"]) for channel, row in seen[0]] == [("qwenwork", 11)]

    # An empty queue is never counted against the key's daily quota.
    _pool(monkeypatch)
    empty_seen = []

    async def empty_after(queue):
        empty_seen.append(queue)

    result = asyncio.run(
        router.chat_after_name(
            "qwenwork/qwork-advanced",
            {"model": "qwenwork/qwork-advanced", "messages": []},
            {"default_channel": "qwenwork"},
            after_queue=empty_after,
        )
    )
    assert result[0] == "error"
    assert empty_seen == []


def test_responses_after_name_dispatches_to_selected_provider(qwen_enabled, monkeypatch):
    _pool(monkeypatch, qwenwork=[_account("qwenwork", 11)])

    async def fail_workbuddy(*_args, **_kwargs):
        raise AssertionError("Responses bypassed the selected provider")

    monkeypatch.setattr("proxy.proxy_chat_completions", fail_workbuddy)

    result = asyncio.run(router.responses_after_name(
        "qwenwork/qwork-advanced",
        {
            "model": "qwenwork/qwork-advanced",
            "input": "hello",
            "reasoning": {"effort": "low"},
        },
        {"id": 7, "name": "qwen-key", "default_channel": "qwenwork"},
    ))

    assert result[0] == "json"
    assert result[1]["model"] == "qwenwork/qwork-advanced"
    assert result[1]["output"][0]["content"][0]["text"] == "ok"
    assert qwen_enabled.last_payload["model"] == "qwork-advanced"
    assert qwen_enabled.last_payload["reasoning_effort"] == "low"
    assert qwen_enabled.last_api_key_info["_bind_channel"] == "qwenwork"


def test_responses_after_name_rewrites_nested_stream_model(qwen_enabled, monkeypatch):
    _pool(monkeypatch, qwenwork=[_account("qwenwork", 11)])

    async def stream_response(payload, api_key_info):
        qwen_enabled.last_payload = payload
        qwen_enabled.last_api_key_info = api_key_info

        async def chunks():
            yield (
                'data: {"id":"chatcmpl-stub","model":"qwork-advanced",'
                '"choices":[{"index":0,"delta":{"content":"ok"},'
                '"finish_reason":null}]}\n\n'
            ).encode()
            yield (
                'data: {"id":"chatcmpl-stub","model":"qwork-advanced",'
                '"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\n'
            ).encode()
            yield b"data: [DONE]\n\n"

        return ("stream", chunks())

    monkeypatch.setattr(qwen_enabled, "chat_completions", stream_response)
    original = "qwenwork/qwork-advanced"

    async def collect_events():
        result = await router.responses_after_name(
            original,
            {"model": original, "input": "hello", "stream": True},
            {"id": 7, "name": "qwen-key", "default_channel": "qwenwork"},
        )
        assert result[0] == "stream"
        return [chunk async for chunk in result[1]]

    chunks = asyncio.run(collect_events())
    events = [
        json.loads(line[6:])
        for chunk in chunks
        for line in (
            chunk.decode() if isinstance(chunk, (bytes, bytearray)) else chunk
        ).splitlines()
        if line.startswith("data: {")
    ]
    snapshots = [event["response"] for event in events if "response" in event]

    assert snapshots
    assert all(snapshot["model"] == original for snapshot in snapshots)
    assert all(event.get("model", original) == original for event in events)


def test_responses_after_name_preserves_provider_error(qwen_enabled, monkeypatch):
    _pool(monkeypatch, qwenwork=[_account("qwenwork", 11)])
    expected = (429, {"error": {"message": "busy", "type": "rate_limit_error"}})

    async def fail_response(_payload, _api_key_info):
        return ("error", expected)

    monkeypatch.setattr(qwen_enabled, "chat_completions", fail_response)
    original = "qwenwork/qwork-advanced"

    result = asyncio.run(router.responses_after_name(
        original,
        {"model": original, "input": "hello"},
        {"id": 7, "name": "qwen-key", "default_channel": "qwenwork"},
    ))

    assert result == ("error", expected)


class _FailChanStub:
    id = "xcfail"
    display_name = "XCFail"

    def __init__(self):
        self.calls = 0

    def list_models(self):
        return [{"id": "auto"}]

    def alias_map(self):
        return {}

    def accepts_model(self, inner):
        return inner in {"auto", "xchat"}

    def translate_model(self, model):
        return model

    def pick_account(self, exclude_ids=None):
        return None

    async def pick_account_with_fallback(self, exclude_ids=None):
        return None

    async def has_usable_account(self):
        return True

    async def chat_completions(self, payload, api_key_info):
        self.calls += 1
        return ("error", (500, {"error": {"message": "xcfail down", "type": "server_error"}}))


class _OkChanStub:
    id = "xcok"
    display_name = "XCOk"

    def __init__(self):
        self.last_payload = None
        self.calls = 0

    def list_models(self):
        return [{"id": "auto"}]

    def alias_map(self):
        return {}

    def accepts_model(self, inner):
        return inner in {"auto", "xchat"}

    def translate_model(self, model):
        return model

    def pick_account(self, exclude_ids=None):
        return None

    async def pick_account_with_fallback(self, exclude_ids=None):
        return None

    async def has_usable_account(self):
        return True

    async def chat_completions(self, payload, api_key_info):
        self.last_payload = payload
        self.last_api_key_info = api_key_info
        self.calls += 1
        return (
            "json",
            {
                "id": "chatcmpl-xcok",
                "object": "chat.completion",
                "model": payload.get("model"),
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }],
            },
        )


@pytest.fixture()
def two_cross_channels(monkeypatch):
    fail = _FailChanStub()
    ok = _OkChanStub()
    providers.register_provider(fail)
    providers.register_provider(ok)
    monkeypatch.setattr(
        providers, "enabled_provider_ids",
        lambda: ["workbuddy", "xcfail", "xcok"],
    )
    # The stub channels have no rows in the accounts table, but a channel is only
    # tried when it has something to spend (routing.channel_pool). Give the stubs
    # a pool so the cross-channel walk itself is what gets exercised.
    _pool(
        monkeypatch,
        xcfail=[_account("xcfail", 9001, priority=10)],
        xcok=[_account("xcok", 9002, priority=9)],
    )
    yield fail, ok
    providers._LOADED.pop("xcfail", None)
    providers._LOADED.pop("xcok", None)


def test_cross_channel_failover_falls_through_to_working_channel(two_cross_channels):
    fail, ok = two_cross_channels
    # "xchat" is only served by the two stub channels, so the real workbuddy
    # channel (which would otherwise answer "auto") is never a candidate.
    result = asyncio.run(router.chat_after_name(
        "xchat", {"model": "xchat", "messages": [{"role": "user", "content": "hi"}]},
        {"id": 7, "name": "k", "default_channel": "*"},
    ))
    assert result[0] == "json"
    assert ok.calls == 1
    assert fail.calls == 1


def test_cross_channel_failover_writes_no_pseudo_rows(two_cross_channels, monkeypatch):
    # The walk is visible through the providers' own per-account rows; the old
    # "failover" summary row (account_name=failover, no account) is gone.
    fail, ok = two_cross_channels
    captured = []
    monkeypatch.setattr(router.db, "record_request", lambda data: captured.append(data))
    result = asyncio.run(router.chat_after_name(
        "xchat", {"model": "xchat", "messages": [{"role": "user", "content": "hi"}]},
        {"id": 7, "name": "k", "default_channel": "*"},
    ))
    assert result[0] == "json"
    assert not [c for c in captured if c.get("finish_reason") == "failover"]


def test_cross_channel_failover_stream_detects_exhausted_channel(two_cross_channels, monkeypatch):
    fail, ok = two_cross_channels

    async def fail_stream(payload, api_key_info):
        err = json.dumps({"error": {"message": "all accounts down", "type": "channel_unavailable"}})
        async def chunks():
            yield f"data: {err}\n\n".encode()
            yield b"data: [DONE]\n\n"
        return ("stream", chunks())

    fail.chat_completions = fail_stream
    result = asyncio.run(router.chat_after_name(
        "xchat", {"model": "xchat", "messages": [{"role": "user", "content": "hi"}], "stream": True},
        {"id": 7, "name": "k", "default_channel": "*"},
    ))
    assert result[0] == "json"
    assert ok.calls == 1


def test_cross_channel_failover_disabled_returns_first_channel_error(two_cross_channels, monkeypatch):
    fail, ok = two_cross_channels
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "0")
    result = asyncio.run(router.chat_after_name(
        "xchat", {"model": "xchat", "messages": [{"role": "user", "content": "hi"}]},
        {"id": 7, "name": "k", "default_channel": "*"},
    ))
    assert result[0] == "error"
    assert ok.calls == 0


# ---------------------------------------------------------------------------
# On the wire: a rejected name is a 400, and nothing answers 403 any more.
# ---------------------------------------------------------------------------


@pytest.fixture()
def client_db(tmp_path, monkeypatch):
    """An empty gateway database with a master key, so a real key can be made."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "gateway.db")
    monkeypatch.setenv("CB_GATEWAY_MASTER_KEY", "pytest-master-key")
    credential_crypto.reset_cache()
    db.init_db()
    yield
    credential_crypto.reset_cache()


def _post_chat(payload, key="sk-admission-test"):
    async def run():
        transport = httpx.ASGITransport(app=server.app, client=("127.0.0.1", 12345))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8787") as client:
            return await client.post(
                "/v1/chat/completions",
                json=payload,
                headers={"Authorization": f"Bearer {key}"},
            )

    return asyncio.run(run())


def test_a_rejected_model_is_a_400_on_the_wire_and_never_a_403(client_db, monkeypatch):
    monkeypatch.setenv("CB_GATEWAY_PROVIDERS", "workbuddy,qwenwork")
    db.add_api_key("sk-admission-test", "test", default_channel="workbuddy")

    response = _post_chat({
        "model": "qwenwork/qwork-advanced",
        "messages": [{"role": "user", "content": "hi"}],
    })

    assert response.status_code == 400
    assert response.status_code != 403
    assert response.json()["detail"]["error"]["code"] == "model_not_allowed"


def test_admission_passes_before_the_pool_is_asked(client_db, monkeypatch):
    """A name the key may use is admitted even when no account can serve it."""
    monkeypatch.setenv("CB_GATEWAY_PROVIDERS", "workbuddy,qwenwork")
    db.add_api_key("sk-admission-test", "test", default_channel="workbuddy")

    response = _post_chat({
        "model": "workbuddy/glm-5.2",
        "messages": [{"role": "user", "content": "hi"}],
    })

    assert response.status_code == 503
    assert response.status_code != 403
    assert response.json()["error"]["code"] == "channel_unavailable"

@pytest.mark.parametrize("fallback", [False, True])
@pytest.mark.parametrize("responses_path", [False, True])
def test_dispatch_exception_hides_details_and_preserves_failover(monkeypatch, fallback, responses_path):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "1")
    monkeypatch.setattr(providers, "get_provider", lambda _: object())
    queue = [("xcfail", _account("xcfail", 1))]
    if fallback:
        queue.append(("xcok", _account("xcok", 2)))
    token = "synthetic-dispatch-token"
    url = "https://upstream.test/private/chat"
    calls = []

    async def dispatch(bound, _payload, _info):
        calls.append(bound.channel)
        if bound.channel == "xcfail":
            raise RuntimeError(f"Bearer {token} while calling {url}")
        return ("json", {"model": "auto", "choices": []})

    monkeypatch.setattr(router, "_chat_after_bind_no_echo", dispatch)
    payload_factory = (lambda _channel, _model: {}) if responses_path else None
    result = asyncio.run(router._walk_account_queue("auto", {}, None, queue, payload_factory=payload_factory))

    if fallback:
        assert calls == ["xcfail", "xcok"]
        assert result[0] == "json"
    else:
        assert calls == ["xcfail"]
        kind, (status, detail) = result
        assert kind == "error"
        assert status == 502
        rendered = json.dumps(detail)
        assert token not in rendered
        assert url not in rendered
        assert detail == {"error": {
            "message": "dispatch failed",
            "type": "upstream_error",
            "code": "upstream_error",
            "channel": "xcfail",
        }}


def _responses_image_payload(model="xchat", stream=False):
    return {
        "model": model,
        "stream": stream,
        "input": [{"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "inspect"},
            {"type": "input_image", "image_url": {
                "url": "https://example.test/image.png",
            }},
        ]}],
    }


@pytest.mark.parametrize(('status', 'code', 'error_type'), [
    (400, 'invalid_image', 'invalid_request_error'),
    (422, 'invalid_parameter', 'invalid_request_error'),
    (422, None, 'server_error'),
    (500, 'image_content_policy_violation', 'server_error'),
    (500, None, 'failed_to_download_image'),
])
def test_responses_cross_channel_stops_on_request_error(
    two_cross_channels, monkeypatch, status, code, error_type
):
    fail, ok = two_cross_channels
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "1")
    monkeypatch.setattr(router, "supports_images", lambda channel, _model: channel == "xcfail")
    error = {"message": "request rejected", "type": error_type, "code": code}
    expected = ("error", (status, {"error": error}))

    async def fail_response(_payload, _api_key_info):
        fail.calls += 1
        return expected

    monkeypatch.setattr(fail, "chat_completions", fail_response)
    result = asyncio.run(router.responses_after_name(
        "xchat", _responses_image_payload(),
        {"id": 7, "name": "k", "default_channel": "*"},
    ))

    assert fail.calls == 1
    assert ok.calls == 0
    assert result == expected


@pytest.mark.parametrize("status,code,kind", [
    (401, "invalid_api_key", "authentication_error"), (403, None, "upstream_error"),
])
def test_responses_rotates_on_upstream_account_auth(two_cross_channels, monkeypatch, status, code, kind):
    fail, ok = two_cross_channels
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "1")

    async def reject(_payload, _info):
        fail.calls += 1
        return "error", (status, {"error": {"code": code, "type": kind}})

    monkeypatch.setattr(fail, "chat_completions", reject)
    result = asyncio.run(router.responses_after_name(
        "xchat", {"input": "hello"}, {"default_channel": "*"},
    ))
    assert result[0] == "json"
    assert fail.calls == ok.calls == 1


@pytest.mark.parametrize("fields", [
    {"code": "invalid_image"},
    {"code": "invalid_prompt"},
    {"code": "image_file_not_found", "status": 500, "type": "server_error"},
    {"type": "unsupported_image_media_type"},
    {"status": 422, "type": "server_error"},
])
def test_responses_cross_channel_replays_terminal_stream_error(two_cross_channels, monkeypatch, fields):
    fail, ok = two_cross_channels
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "1")
    monkeypatch.setattr(router, "supports_images", lambda channel, _model: channel == "xcfail")
    error = {"message": "request rejected", **fields}
    closed = []

    async def fail_stream(_payload, _api_key_info):
        async def chunks():
            try:
                yield f"data: {json.dumps({'error': error})}\n\n".encode()
                pytest.fail("The terminal upstream stream should not be advanced again")
            finally:
                closed.append(True)

        return ("stream", chunks())

    monkeypatch.setattr(fail, "chat_completions", fail_stream)

    async def run():
        kind, stream = await router.responses_after_name(
            "xchat", _responses_image_payload(stream=True),
            {"id": 7, "name": "k", "default_channel": "*"},
        )
        assert closed == [True]  # Closed before the client starts consuming the replay.
        assert ok.calls == 0
        assert kind == "stream"
        return [json.loads(line[6:]) async for chunk in stream
                for line in chunk.splitlines() if line.startswith("data: ")]

    events = asyncio.run(run())
    assert events[-1]["type"] == "response.failed"
    assert events[-1]["response"]["error"] == {
        "message": "request rejected",
        "code": fields.get("code") or fields["type"],
    }


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("status,fields,retryable", [
    (400, {"type": "server_error"}, False),
    (422, {"type": "server_error"}, False),
    (500, {"code": "image_parse_error", "type": "server_error"}, False),
    (500, {"type": "invalid_request_error"}, False),
    (500, {"type": "server_error"}, True),
])
def test_chat_qoder_queue_only_retries_transient_errors(monkeypatch, stream, status, fields, retryable):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "1")
    monkeypatch.setattr(providers, "get_provider", lambda _: object())
    queue = [("qoder", _account("qoder", 1)), ("qoder-i", _account("qoder-i", 2))]
    error = {"error": {"message": "request rejected", "status": status, **fields}}
    calls = []
    closed = []

    async def dispatch(bound, payload, info):
        calls.append(bound.channel)
        if bound.channel == "qoder-i":
            return ("json", {"model": "auto", "choices": []})
        if not stream:
            return ("error", (status, error))

        async def chunks():
            try:
                yield f"data: {json.dumps(error)}\n\n".encode()
                pytest.fail("The rejected upstream stream should not be advanced again")
            finally:
                closed.append(True)

        return ("stream", chunks())

    monkeypatch.setattr(router, "_chat_after_bind_no_echo", dispatch)

    async def run():
        kind, result = await router._walk_account_queue("auto", {"stream": stream}, None, queue)
        if stream:
            assert closed == [True]
        if retryable:
            assert kind == "json"
        elif stream:
            assert kind == "stream"
            chunks = [chunk async for chunk in result]
            assert json.loads(chunks[0].decode()[6:]) == error
            assert chunks[1:] == [b"data: [DONE]" + bytes([10, 10])]
        else:
            assert (kind, result) == ("error", (status, error))

    asyncio.run(run())
    assert calls == (["qoder", "qoder-i"] if retryable else ["qoder"])


@pytest.mark.parametrize("cross_channel", [False, True])
def test_codex_responses_nonvision_budgets_after_image_downgrade(qwen_enabled, monkeypatch, cross_channel):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", str(int(cross_channel)))
    monkeypatch.setattr(router, "supports_images", lambda _channel, _model: False)
    monkeypatch.setattr(router, "codex_prompt_limit", lambda _channel, _model: (256, 33024))
    _pool(monkeypatch, qwenwork=[_account("qwenwork", 11)])
    model = "qwenwork/qwork-advanced"
    payload = _responses_image_payload(model)
    payload["input"][0]["content"][1]["image_url"]["url"] = "data:image/png;base64," + "a" * 2_000_000
    original = copy.deepcopy(payload)

    result = asyncio.run(router.responses_after_name(
        model, payload, {"default_channel": "qwenwork", "client_type": "codex"},
    ))

    assert result[0] == "json"
    assert qwen_enabled.last_payload["messages"] == [{"role": "user", "content": "inspect\n[image omitted]"}]
    assert payload == original


@pytest.mark.parametrize("limit, succeeds", [(4096, True), (64, False)])
def test_codex_responses_vision_budgets_structured_images(qwen_enabled, monkeypatch, limit, succeeds):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "1")
    monkeypatch.setattr(router, "supports_images", lambda channel, model: (channel, model) == ("qwenwork", "qwork-advanced"))
    monkeypatch.setattr(router, "codex_prompt_limit", lambda _channel, _model: (limit, limit + 32768))
    _pool(monkeypatch, qwenwork=[_account("qwenwork", 11)])
    model = "qwenwork/qwork-advanced"
    payload = _responses_image_payload(model)
    url = "data:image/png;base64," + "a" * 2_000_000
    payload["input"][0]["content"][1]["image_url"]["url"] = url

    result = asyncio.run(router.responses_after_name(
        model, payload, {"default_channel": "qwenwork", "client_type": "codex"},
    ))

    if succeeds:
        assert result[0] == "json"
        assert qwen_enabled.last_payload["messages"][0]["content"][1] == {
            "type": "image_url", "image_url": {"url": url},
        }
    else:
        assert result[0] == "error"
        assert result[1][0] == 400
        assert result[1][1]["error"]["code"] == "prompt_too_long"
        assert qwen_enabled.last_payload is None


def test_codex_responses_cross_channel_skips_hop_that_cannot_fit(two_cross_channels, monkeypatch):
    fail, ok = two_cross_channels
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "1")
    monkeypatch.setattr(router, "supports_images", lambda channel, _model: channel == "xcfail")
    monkeypatch.setattr(router, "codex_prompt_limit", lambda _channel, _model: (256, 33024))
    payload = _responses_image_payload()
    payload["input"][0]["content"][1]["image_url"]["url"] = "data:image/png;base64," + "a" * 100_000

    result = asyncio.run(router.responses_after_name(
        "xchat", payload, {"default_channel": "*", "client_type": "codex"},
    ))

    assert result[0] == "json"
    assert fail.calls == 0
    assert ok.calls == 1
    assert ok.last_payload["messages"][0]["content"] == "inspect\n[image omitted]"


def test_codex_responses_cross_channel_trims_each_hop_from_canonical_payload(two_cross_channels, monkeypatch):
    fail, ok = two_cross_channels
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "1")
    monkeypatch.setattr(router, "supports_images", lambda channel, _model: channel == "xcok")
    monkeypatch.setattr(router, "codex_prompt_limit", lambda channel, _model: (256 if channel == "xcfail" else 4096, 40000))
    payload = _responses_image_payload()
    url = "data:image/png;base64," + "a" * 100_000
    payload["input"][0]["content"][1]["image_url"]["url"] = url
    payload["instructions"] = "Keep me"
    payload["input"] = [
        {"type": "message", "role": "user", "content": "old text " * 256},
        {"type": "function_call", "name": "first", "call_id": "old", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "old", "output": "old result"},
        *payload["input"],
        {"type": "function_call", "name": "first", "call_id": "one", "arguments": "{}"},
        {"type": "function_call", "name": "second", "call_id": "two", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "one", "output": "first result"},
        {"type": "function_call_output", "call_id": "two", "output": "second result"},
    ]
    original = copy.deepcopy(payload)
    renders = []
    convert = router.responses.responses_to_chat

    def convert_once(source, *, supports_images):
        assert source == original
        renders.append(supports_images)
        return convert(source, supports_images=supports_images)

    async def fail_response(payload, _api_key_info):
        fail.last_payload = payload
        return ("error", (503, {"error": {"code": "channel_unavailable"}}))

    monkeypatch.setattr(fail, "chat_completions", fail_response)
    monkeypatch.setattr(router.responses, "responses_to_chat", convert_once)
    result = asyncio.run(router.responses_after_name(
        "xchat", payload, {"default_channel": "*", "client_type": "codex"},
    ))

    assert result[0] == "json"
    assert renders == [False, True]
    assert payload == original
    first, second = (stub.last_payload["messages"] for stub in (fail, ok))
    assert [msg["role"] for msg in first] == ["system", "user", "assistant", "tool", "tool"]
    assert first[0]["content"] == second[0]["content"] == "Keep me"
    assert first[1]["content"] == "inspect\n[image omitted]"
    assert second[1]["content"] == "old text " * 256
    assert second[3]["tool_call_id"] == second[2]["tool_calls"][0]["id"] == "old"
    assert second[4]["content"][1]["image_url"]["url"] == url
    assert first[2:] == second[5:]
    assert [call["id"] for call in first[2]["tool_calls"]] == [msg["tool_call_id"] for msg in first[3:]] == ["one", "two"]


def test_responses_cross_channel_failover_renders_each_hop_capability(two_cross_channels, monkeypatch):
    fail, ok = two_cross_channels
    monkeypatch.setattr(router, "supports_images", lambda channel, _model: channel == "xcfail")

    async def fail_response(payload, _api_key_info):
        fail.last_payload = payload
        return ("error", (503, {"error": {
            "message": "channel unavailable", "type": "server_error",
            "code": "channel_unavailable",
        }}))

    fail.chat_completions = fail_response
    result = asyncio.run(router.responses_after_name(
        "xchat", _responses_image_payload(),
        {"id": 7, "name": "k", "default_channel": "*"},
    ))

    assert result[0] == "json"
    assert fail.last_payload["messages"][0]["content"][1]["type"] == "image_url"
    assert ok.last_payload["messages"][0]["content"] == "inspect\n[image omitted]"
    assert result[1]["model"] == "xchat"


def test_responses_cross_channel_failover_renders_mixed_tool_output(two_cross_channels, monkeypatch):
    fail, ok = two_cross_channels
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "1")
    monkeypatch.setattr(router, "supports_images", lambda channel, _model: channel == "xcok")
    image_blob = "Aa9+/Zb8" * 128
    file_blob = "Bb8+/Yc7" * 128
    data_url = "data:image/png;base64," + image_blob
    http_url = "https://example.test/tool-image.png"
    payload = {"model": "xchat", "input": [{
        "type": "function_call_output",
        "call_id": "inspect",
        "output": [
            {"type": "output_text", "text": "before"},
            {"type": "input_image", "image_url": data_url},
            {"type": "input_file", "file_data": "data:application/pdf;base64," + file_blob},
            {"type": "input_image", "image_url": http_url},
            {"type": "output_text", "text": "after"},
        ],
    }]}
    original = copy.deepcopy(payload)

    async def fail_response(chat_payload, _api_key_info):
        fail.last_payload = chat_payload
        return ("error", (503, {"error": {"code": "channel_unavailable"}}))

    monkeypatch.setattr(fail, "chat_completions", fail_response)
    result = asyncio.run(router.responses_after_name(
        "xchat", payload, {"default_channel": "*"},
    ))

    assert result[0] == "json"
    assert fail.last_payload["messages"] == [{
        "role": "tool", "tool_call_id": "inspect",
        "content": "before\n[image omitted]\n[unsupported content]\n[image omitted]\nafter",
    }]
    assert ok.last_payload["messages"] == [{
        "role": "tool", "tool_call_id": "inspect",
        "content": [
            {"type": "text", "text": "before"},
            {"type": "image_url", "image_url": {"url": data_url}},
            {"type": "text", "text": "[unsupported content]"},
            {"type": "image_url", "image_url": {"url": http_url}},
            {"type": "text", "text": "after"},
        ],
    }]
    assert payload == original
    rendered = json.dumps(fail.last_payload)
    assert "data:" not in rendered and http_url not in rendered
    assert image_blob[:64] not in rendered and file_blob[:64] not in rendered
    assert file_blob[:64] not in json.dumps(ok.last_payload)


def test_responses_cross_channel_failover_stream_closes_failed_hop(two_cross_channels, monkeypatch):
    fail, ok = two_cross_channels
    monkeypatch.setattr(router, "supports_images", lambda channel, _model: channel == "xcfail")
    closed = []

    async def fail_stream(payload, _api_key_info):
        fail.last_payload = payload

        async def chunks():
            try:
                yield b'data: {"error":{"message":"down","type":"server_error","code":"channel_unavailable"}}\n\n'
            finally:
                closed.append("failed")

        return ("stream", chunks())

    async def ok_stream(payload, _api_key_info):
        ok.last_payload = payload

        async def chunks():
            yield b'data: {"id":"ok","model":"xchat","choices":[{"delta":{"content":"ok"},"finish_reason":null}]}\n\n'
            yield b'data: {"id":"ok","model":"xchat","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            yield b'data: [DONE]\n\n'

        return ("stream", chunks())

    fail.chat_completions = fail_stream
    ok.chat_completions = ok_stream
    result = asyncio.run(router.responses_after_name(
        "xchat", _responses_image_payload(stream=True),
        {"id": 7, "name": "k", "default_channel": "*"},
    ))
    assert result[0] == "stream"

    async def collect(stream):
        return [chunk async for chunk in stream]

    output = asyncio.run(collect(result[1]))
    assert output
    assert closed == ["failed"]
    assert fail.last_payload["messages"][0]["content"][1]["type"] == "image_url"
    assert ok.last_payload["messages"][0]["content"] == "inspect\n[image omitted]"
    assert b'"model":"xchat"' in b"".join(
        chunk if isinstance(chunk, bytes) else chunk.encode() for chunk in output
    )
