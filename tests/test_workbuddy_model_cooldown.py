"""Offline regression for #163 through the real router and WorkBuddy proxy."""

import asyncio
import json
from contextlib import asynccontextmanager
from email.utils import formatdate
from types import SimpleNamespace

import httpx
import pytest

import auth_manager
import proxy
import rate_limiter
import router
import workbuddy_outbound


HY = "hy4.1-flash"
DS = "deepseek-v4.1-flash"
LIMIT = {"code": 11140, "msg": "The model provider is rate-limiting requests."}


@pytest.fixture
def upstream(monkeypatch):
    rows = [{"id": 1, "provider": "workbuddy", "status": "active", "priority": 100}]
    calls = []
    delays = []
    now = [1000.0]
    aliases = {"workbuddy": {"custom": HY}, "workbuddy-i": {"custom": DS}}
    config = {"reply": LIMIT, "wire": "http", "retry_after": "90", "limited": True}
    monkeypatch.setenv("CB_GATEWAY_PROVIDERS", "workbuddy,workbuddy-i")
    monkeypatch.setattr(auth_manager, "_now", lambda: now[0])
    settings = {"model_aliases": aliases, "channel_catalogs": {
        "workbuddy": [{"id": HY}, {"id": DS}], "workbuddy-i": [{"id": DS}],
    }}
    monkeypatch.setattr(auth_manager.db, "get_setting", settings.get)
    monkeypatch.setattr(auth_manager.db, "get_account_resource_cache", lambda _aid: None)

    def accounts(provider=None):
        return [row for row in rows if provider is None or row["provider"] == provider]

    monkeypatch.setattr(auth_manager.db, "get_active_accounts", accounts)
    monkeypatch.setattr(auth_manager.db, "list_accounts", accounts)
    monkeypatch.setattr(auth_manager.db, "get_account", lambda aid: next(row for row in rows if row["id"] == aid))
    monkeypatch.setattr(auth_manager, "backend_url", lambda _account: "http://127.0.0.1")

    async def headers(account):
        return {"X-Synthetic-Account": str(account["id"])}

    async def retry_delay(attempt):
        delays.append(attempt)

    monkeypatch.setattr(auth_manager, "get_valid_headers", headers)
    monkeypatch.setattr(proxy, "_retry_delay", retry_delay)
    monkeypatch.setattr(proxy, "_log_request", lambda *_args, **_kwargs: None)

    async def handler(request):
        aid = int(request.headers["X-Synthetic-Account"])
        model = json.loads(request.content).get("model")
        calls.append((aid, model))
        if aid == 1 and model == config.get("limited_model", HY) and config["limited"]:
            if gate := config.get("limit_gate"):
                await gate()
            headers = {"Retry-After": config["retry_after"]}
            if config["wire"] == "sse":
                reply = config["reply"]
                detail = {**reply, "error": {"message": "Rate limited", **reply.get("error", {}), "status": 429}}
                return httpx.Response(200, headers=headers, text=f"data: {json.dumps(detail)}\n\n")
            if config["wire"] == "bare_sse":
                return httpx.Response(200, headers=headers, text=f"data: {json.dumps(config['reply'])}\n\n")
            return httpx.Response(429, headers=headers, json=config["reply"])
        return httpx.Response(200, text=(
            'data: {"choices":[{"index":0,"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
            'data: [DONE]\n\n'
        ))

    client = httpx.AsyncClient
    monkeypatch.setattr(proxy.httpx, "AsyncClient", lambda **kw: client(
        **kw, transport=httpx.MockTransport(handler), trust_env=False,
    ))

    async def chat(name, *, stream=False):
        payload = {"model": name, "stream": stream, "messages": [{"role": "user", "content": "test"}]}
        kind, data = await router.chat_after_name(name, payload, None)
        if kind == "stream":
            events = [json.loads(line[5:]) async for chunk in data for line in chunk.decode().splitlines()
                      if line.startswith("data:") and line[5:].strip() != "[DONE]"]
            if any(event.get("choices") for event in events):
                return 200, events
            event = events[0]
            return event.get("error", {}).get("status"), event
        return (200, data) if kind == "json" else data

    return chat, rows, calls, delays, now, aliases, config


@pytest.mark.parametrize("cross", ["0", "1"])
@pytest.mark.parametrize("wire", ["http", "sse", "bare_sse"])
@pytest.mark.parametrize("stream", [False, True])
def test_model_limit_does_not_return_503_for_other_model(upstream, monkeypatch, cross, wire, stream):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", cross)
    chat, rows, calls, _, now, aliases, config = upstream
    config["wire"] = wire

    async def scenario():
        status, detail = await chat(HY, stream=stream)
        assert status == detail["error"]["status"] == 429
        assert {key: detail[key] for key in LIMIT} == LIMIT
        assert auth_manager.model_cooldowns("workbuddy", HY) == {1: 90.0}
        assert auth_manager.model_cooldowns("workbuddy-i", HY) == {}
        assert (await chat(DS))[0] == 200, "HY 429 must not produce a cross-model 503 on the same account"
        assert calls == [(1, HY), (1, DS)]
        assert not auth_manager.account_is_cooling_down(1)

        # A new name for the same wire model, even after DS succeeded and the
        # normal 30s backoff elapsed, must not retry before Retry-After expires.
        aliases["workbuddy"]["new-alias"] = HY
        now[0] += 89
        status, detail = await chat("new-alias", stream=stream)
        assert (status, detail["error"]["code"]) == (429, "model_cooldown")
        assert detail["error"]["message"].endswith("Retry in 1 seconds.")
        assert calls == [(1, HY), (1, DS)]
        rows.append({"id": 2, "provider": "workbuddy", "status": "active"})
        assert (await chat("new-alias"))[0] == 200
        assert calls[-1] == (2, HY)
        config["limited"] = False
        now[0] += 1
        assert (await chat("new-alias"))[0] == 200
        assert calls[-1] == (1, HY)

    asyncio.run(scenario())


def test_custom_name_only_skips_the_limited_wire_model(upstream, monkeypatch):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "1")
    chat, rows, calls, _, _, aliases, _ = upstream
    rows.append({"id": 2, "provider": "workbuddy-i", "status": "active"})

    async def scenario():
        assert (await chat("custom"))[0] == 200
        assert calls == [(1, HY), (2, DS)]
        assert (await chat("custom"))[0] == 200
        assert calls == [(1, HY), (2, DS), (2, DS)]
        aliases["workbuddy"]["custom"] = DS
        assert (await chat("custom"))[0] == 200
        assert calls[-1] == (1, DS)

    asyncio.run(scenario())


@pytest.mark.parametrize("reply", [
    {"code": 11140, "msg": "Account rate limit exceeded."},
    {"error": {"message": "Too many requests", "type": "rate_limit_error"}},
    {"code": 6004, "msg": "Account quota exhausted."},
])
@pytest.mark.parametrize("wire", ["http", "sse"])
def test_ambiguous_or_account_429_keeps_account_cooldown(upstream, monkeypatch, reply, wire):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "0")
    chat, _, calls, delays, _, _, config = upstream
    config.update(reply=reply, wire=wire)

    async def scenario():
        status, detail = await chat(HY)
        assert status == 429 and detail
        assert auth_manager.model_cooldowns("workbuddy", HY) == {}
        assert auth_manager.account_is_cooling_down(1)
        assert (await chat(DS))[0] == 503
        assert calls == [(1, HY)]
        assert delays == [0]

    asyncio.run(scenario())


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("body_status", [503, 429], ids=["conflict", "agree"])
def test_http_status_signals_preserve_cooldown_scope(upstream, monkeypatch, stream, body_status):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "0")
    chat, _, calls, _, now, _, config = upstream
    reply = {"status": body_status, **LIMIT}
    config.update(reply=reply, retry_after="90")

    async def scenario():
        status, detail = await chat(HY, stream=stream)
        assert status == 429
        assert {key: detail[key] for key in reply} == reply
        model_cooldowns = auth_manager.model_cooldowns("workbuddy", HY)
        account_cooling = auth_manager.account_is_cooling_down(1)
        other_status, _ = await chat(DS, stream=stream)
        if body_status == 503:
            assert (model_cooldowns, account_cooling, other_status) == ({}, True, 503)
            config["limited"] = False
            now[0] += 89
            assert (await chat(HY, stream=stream))[0] == 503
            assert (await chat(DS, stream=stream))[0] == 503
            assert calls == [(1, HY)]
            now[0] += 1
            assert (await chat(HY, stream=stream))[0] == 200
            assert calls == [(1, HY), (1, HY)]
        else:
            assert (model_cooldowns, account_cooling, other_status) == ({1: 90.0}, False, 200)
            assert calls == [(1, HY), (1, DS)]

    asyncio.run(scenario())


@pytest.mark.parametrize("wire", ["http", "sse"])
def test_upstream_model_cooldown_code_keeps_account_backoff(upstream, monkeypatch, wire):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "0")
    chat, _, calls, _, _, _, config = upstream
    config.update(wire=wire, reply={"error": {"code": "model_cooldown", "message": "Too many requests"}})

    async def scenario():
        status, detail = await chat(HY)
        assert status == 429 and detail["error"]["code"] == "model_cooldown"
        assert auth_manager.account_is_cooling_down(1)
        assert auth_manager.model_cooldowns("workbuddy", HY) == {}
        assert (await chat(DS))[0] == 503
        assert calls == [(1, HY)]

    asyncio.run(scenario())


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reply, embedded_status, legacy_status", [
    ({**LIMIT, "status": 503}, None, 503),
    ({**LIMIT, "status": 400}, None, 502),
    ({**LIMIT, "error": {"status": "503"}}, 503, 503),
    ({**LIMIT, "error": {"status": 400}}, 400, 502),
    ({**LIMIT, "error": {"status": "unknown"}}, "unknown", 502),
    ({**LIMIT, "msg": LIMIT["msg"] + " Please retry."}, None, 502),
    ({**LIMIT, "code": 11141}, None, 502),
    ({"code": 6004, "msg": "Account quota exhausted."}, None, 502),
])
def test_sse_does_not_guess_model_limit_status(upstream, monkeypatch, stream, reply, embedded_status, legacy_status):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "0")
    chat, _, calls, _, _, _, config = upstream
    config.update(wire="bare_sse", reply=reply)

    async def scenario():
        status, detail = await chat(HY, stream=stream)
        assert status == (embedded_status if stream else legacy_status)
        for key in reply.keys() - {"error"}:
            assert detail[key] == reply[key]
        assert auth_manager.model_cooldowns("workbuddy", HY) == {}
        assert auth_manager.account_is_cooling_down(1)
        assert (await chat(DS))[0] == 503
        assert calls == [(1, HY)]

    asyncio.run(scenario())


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("outer, inner", [(503, "429"), (429, "503"), (429, "429")])
def test_sse_explicit_statuses_preserve_cooldown_scope(upstream, monkeypatch, stream, outer, inner):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "0")
    chat, _, calls, _, _, _, config = upstream
    config.update(wire="bare_sse", reply={**LIMIT, "status": outer, "error": {"status": inner}})

    async def scenario():
        status, detail = await chat(HY, stream=stream)
        assert status == int(inner)
        assert detail["status"] == outer and detail["code"] == LIMIT["code"]
        if outer != int(inner):
            assert auth_manager.model_cooldowns("workbuddy", HY) == {}
            assert auth_manager.account_is_cooling_down(1)
            assert (await chat(DS, stream=stream))[0] == 503
            assert calls == [(1, HY)]
        else:
            assert auth_manager.model_cooldowns("workbuddy", HY) == {1: 90.0}
            assert not auth_manager.account_is_cooling_down(1)
            assert (await chat(DS, stream=stream))[0] == 200
            assert calls == [(1, HY), (1, DS)]

    asyncio.run(scenario())


@pytest.mark.parametrize("body", [{}, {"model": None}, {"model": ""}])
@pytest.mark.parametrize("wire", ["http", "bare_sse"])
def test_collector_without_wire_model_keeps_account_slot(upstream, monkeypatch, body, wire):
    _, rows, calls, _, now, _, config = upstream
    config.update(wire=wire, limited_model=body.get("model"))
    slots = []
    real_slot = rate_limiter.account_slot

    @asynccontextmanager
    async def observe_slot(account):
        slots.append(account["id"])
        async with real_slot(account):
            yield

    def unexpected_model_cooldown(*args):
        pytest.fail(f"Unexpected model cooldown operation: {args!r}")

    monkeypatch.setattr(rate_limiter, "account_slot", observe_slot)
    monkeypatch.setattr(auth_manager, "model_cooldown_remaining", unexpected_model_cooldown)
    monkeypatch.setattr(auth_manager, "mark_model_rate_limit", unexpected_model_cooldown)
    result = asyncio.run(proxy._collect_stream(
        "http://127.0.0.1", {"X-Synthetic-Account": "1"}, body, rows[0], None, HY, now[0],
    ))
    assert result == ("error", (429, LIMIT))
    assert slots == [1]
    assert calls == [(1, body.get("model"))]


@pytest.mark.parametrize("header, seconds", [
    (formatdate(1_800_000_000 + 7200, usegmt=True), 7200),
    ("9" * 512, 30),  # converts to infinity as a float
    ("NaN", 30),
    (formatdate(1_800_000_000 - 60, usegmt=True), 30),
])
def test_retry_after_header_sets_finite_cooldown(upstream, monkeypatch, header, seconds):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "0")
    monkeypatch.setattr(workbuddy_outbound, "time", SimpleNamespace(time=lambda: 1_800_000_000))
    chat, _, calls, _, now, _, config = upstream
    config["retry_after"] = header

    async def scenario():
        assert (await chat(HY))[0] == 429
        status, detail = await chat(HY)
        assert (status, detail["error"]["code"]) == (429, "model_cooldown")
        assert detail["error"]["message"].endswith(f"Retry in {seconds} seconds.")
        now[0] += seconds - 1
        config["limited"] = False
        assert (await chat(HY))[0] == 429
        assert calls == [(1, HY)]
        now[0] += 1
        assert (await chat(HY))[0] == 200

    asyncio.run(scenario())


def test_invalid_retry_after_does_not_shorten_saved_floor(upstream):
    _, _, _, _, now, _, _ = upstream
    auth_manager.mark_model_rate_limit("workbuddy", 1, HY, 600.0)
    now[0] += 1
    auth_manager.mark_model_rate_limit("workbuddy", 1, HY, workbuddy_outbound.retry_after_seconds("9" * 512))
    assert auth_manager.model_cooldown_remaining("workbuddy", 1, HY) == 599.0


@pytest.mark.parametrize("wire", ["http", "bare_sse"])
@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
def test_model_cooldown_entered_while_waiting_for_account_slot(upstream, monkeypatch, stream, wire):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "0")
    chat, _, calls, _, now, _, config = upstream
    monkeypatch.setattr(rate_limiter, "settings", lambda: {
        **rate_limiter.DEFAULT_SETTINGS, "rate_limit_max_concurrent": 1,
    })
    real_slot = rate_limiter.account_slot
    real_mark = auth_manager.mark_model_rate_limit
    writes = []

    async def scenario():
        outbound = asyncio.Event()
        release_response = asyncio.Event()
        waiter_entered = asyncio.Event()
        waiter_finished = asyncio.Event()
        slot_owner = None

        async def limit_gate():
            outbound.set()
            await release_response.wait()

        @asynccontextmanager
        async def observe_slot(account):
            nonlocal slot_owner
            first = not outbound.is_set()
            if outbound.is_set() and not release_response.is_set():
                # The real limiter enqueues this task before it next suspends.
                waiter_entered.set()
            async with real_slot(account):
                slot_owner = asyncio.current_task()
                try:
                    yield
                finally:
                    slot_owner = None
            if first:
                # Force a handoff before the old holder can run post-slot code.
                await waiter_finished.wait()

        def record_mark(channel, account_id, model, seconds):
            writes.append((slot_owner is asyncio.current_task(), channel, account_id, model, seconds))
            return real_mark(channel, account_id, model, seconds)

        async def queued_chat():
            try:
                return await chat(HY, stream=not stream)
            finally:
                waiter_finished.set()

        config.update(wire=wire, limit_gate=limit_gate)
        monkeypatch.setattr(rate_limiter, "account_slot", observe_slot)
        monkeypatch.setattr(auth_manager, "mark_model_rate_limit", record_mark)
        holder = asyncio.create_task(chat(HY, stream=stream))
        await asyncio.wait_for(outbound.wait(), timeout=2)
        waiter = asyncio.create_task(queued_chat())
        await asyncio.wait_for(waiter_entered.wait(), timeout=2)
        assert calls == [(1, HY)] and not holder.done() and not waiter.done()
        release_response.set()
        (first_status, _), (status, detail) = await asyncio.wait_for(
            asyncio.gather(holder, waiter), timeout=2,
        )

        assert calls == [(1, HY)]
        assert first_status == status == 429
        assert detail == {"error": {"status": 429, "type": "rate_limit_error", "code": "model_cooldown",
                                    "message": "Upstream model is cooling down. Retry in 90 seconds."}}
        assert writes == [(True, "workbuddy", 1, HY, 90.0)]
        assert not auth_manager.account_is_cooling_down(1)
        assert (await chat(DS, stream=stream))[0] == 200
        now[0] += 89
        config["limited"] = False
        assert (await chat(HY, stream=stream))[0] == 429
        assert calls == [(1, HY), (1, DS)]
        now[0] += 1
        assert (await chat(HY, stream=stream))[0] == 200
        assert calls == [(1, HY), (1, DS), (1, HY)]

    asyncio.run(scenario())


@pytest.mark.parametrize("wire", ["http", "sse", "bare_sse"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("msg", [
    "您的使用量已超出频率限制，将在 2027-01-02 08:00:00 UTC+8 重置，您也可以切换其他模型继续使用。",
    "Rate limit exceeded, resets at 2027-01-02 08:00:00 UTC+8. You can switch to another model to continue.",
], ids=["zh", "en"])
def test_code_6004_switch_model_message_uses_model_cooldown(upstream, monkeypatch, wire, stream, msg):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "0")
    # 2027-01-01 16:00:00 UTC+8 -> reset at 2027-01-02 08:00:00 UTC+8 is 57600s away
    monkeypatch.setattr(workbuddy_outbound, "time", SimpleNamespace(time=lambda: 1798790400.0))
    chat, _, calls, _, _, _, config = upstream
    reply_6004 = {"code": 6004, "msg": msg, "requestId": "req-6004-model"}
    config.update(reply=reply_6004, wire=wire, retry_after="0", limited_model=DS)

    async def scenario():
        status, detail = await chat(DS, stream=stream)
        assert status == 429
        assert detail.get("code") == 6004
        assert not auth_manager.account_is_cooling_down(1)
        assert auth_manager.model_cooldowns("workbuddy", DS) == {1: 57600.0}
        assert auth_manager.model_cooldowns("workbuddy", HY) == {}
        # Switching to another model on the same account succeeds immediately.
        assert (await chat(HY, stream=stream))[0] == 200
        assert calls == [(1, DS), (1, HY)]
        # Subsequent DS request returns local 429 model_cooldown without hitting upstream.
        status2, detail2 = await chat(DS, stream=stream)
        assert (status2, detail2["error"]["code"]) == (429, "model_cooldown")
        assert calls == [(1, DS), (1, HY)]

    asyncio.run(scenario())
