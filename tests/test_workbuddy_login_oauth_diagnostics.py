"""Offline ASGI tests. Run with --noconftest to bypass shared DB fixtures/imports."""

import asyncio
import importlib.util
import json
import logging
import re
import socket
import sqlite3
import sys
from collections import deque
from pathlib import Path
from threading import Event
from types import ModuleType, SimpleNamespace
from uuid import UUID

import httpx
import pytest
import uvicorn
from httpcore._trace import Trace

import workbuddy_login_diagnostics as diagnostics
import workbuddy_login_log_privacy as privacy


ROOT = Path(__file__).resolve().parents[1]
START = "/admin/workbuddy/login/start"
POLL = "/admin/workbuddy/login/poll"
STATE = "synthetic-private-state"
AUTH_URL = "https://www.codebuddy.cn/browser?secret=synthetic-auth-url"
ADMIN = "Bearer synthetic-admin-header"
ACCESS = "synthetic-access-secret"
TOKEN = {"code": "0", "data": {"accessToken": ACCESS, "refreshToken": "synthetic-refresh-secret"}}
UID = "synthetic_uid_private"
ACCOUNT = {"code": 0, "data": {"uid": UID, "nickname": "synthetic-account-name"}}


def forbidden(*args, **kwargs):
    pytest.fail("attempted to use an unstubbed external dependency")


@pytest.fixture
def rig(monkeypatch, tmp_path):
    def stub(name, **attrs):
        module = ModuleType(name)
        vars(module).update(attrs)
        monkeypatch.setitem(sys.modules, name, module)
        return module

    # Exercise the real queue and serialized bytes, not host filesystem ACLs
    # or rotation. The worker writes only to this temporary file.
    log = tmp_path / "events.jsonl"
    monkeypatch.setattr(diagnostics, "_log_dir", forbidden)

    def append(line):
        with log.open("ab") as handle:
            handle.write(line)

    monkeypatch.setattr(diagnostics, "_append", append)

    # Replace config/DB and unrelated application dependencies BEFORE server.py
    # executes. Keep both real routes and the production WorkBuddy facade/OAuth.
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setenv("CB_GATEWAY_ADMIN_TOKEN", "synthetic-unused-default")
    monkeypatch.setenv("CB_GATEWAY_CORS_ORIGINS", "http://localhost")
    monkeypatch.setenv("WEB_CONCURRENCY", "1")
    for name in (*privacy._UPSTREAM_NAMES, "uvicorn.access"):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "filters", logger.filters.copy())
    monkeypatch.setenv("CB_GATEWAY_ALLOW_UNAUTHENTICATED_API", "false")
    monkeypatch.setenv("CB_GATEWAY_MAX_BODY_BYTES", "1024")
    stub("dotenv", load_dotenv=forbidden, find_dotenv=forbidden, dotenv_values=forbidden)
    stub("database", get_setting=forbidden, list_accounts=forbidden)
    for name in ("catalog", "proxy", "responses", "router", "routing", "rate_limiter", "resource_sync", "self_update"):
        stub(name)
    stub("tls_context", TLS_CONTEXT=None)
    stub("fingerprint", user_agent=lambda: "synthetic-user-agent")
    keepalive = []
    stub("context_budget", load_saved_channel_budgets=lambda: keepalive.append("budgets"))

    async def stop():
        keepalive.append("stop")

    stub("control_plane", start_keepalive=lambda: keepalive.append("start"), stop_keepalive=stop)
    stub("providers.qclaw", __path__=[])
    stub("providers.qclaw.store", default_guid=forbidden, upsert_account=forbidden)
    providers = stub("providers", __path__=[str(ROOT / "providers")])
    for name in ("providers.workbuddy", "providers.workbuddy.oauth", "providers.protocol"):
        # Record the old entry (or its absence) for fixture teardown.
        monkeypatch.setitem(sys.modules, name, None)
        del sys.modules[name]

    writes = []
    outcome = {"id": 731992, "updated": False}

    def upsert(parsed):
        writes.append(parsed)
        if isinstance(outcome["id"], Exception):
            raise outcome["id"]
        return outcome

    stub("auth_manager", backend_url=lambda: "https://copilot.tencent.com", upsert_login_account=upsert,
         epoch_ms=lambda *args, **kwargs: 0)
    from providers.workbuddy import INTL, PROVIDER, oauth

    enabled = {"workbuddy": PROVIDER, "workbuddy-i": INTL}
    providers.get_provider = enabled.get
    spec = importlib.util.spec_from_file_location("_isolated_login_server", ROOT / "server.py")
    server = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(server)
    server.ADMIN_TOKEN = ADMIN.split()[1]

    calls, scripted = [], deque()

    async def upstream(request):
        calls.append((request.method, str(request.url), request.headers.get("authorization")))
        assert scripted, "unscripted upstream call"
        step = scripted.popleft()
        if isinstance(step, Exception):
            raise step
        if callable(step):
            return await step(request)
        status, body = step
        if isinstance(body, bytes):
            return httpx.Response(status, content=body)
        return httpx.Response(status, json=body)

    def client_factory(**kwargs):
        return httpx.AsyncClient(transport=httpx.MockTransport(upstream), trust_env=False, **kwargs)

    monkeypatch.setattr(oauth, "httpx", SimpleNamespace(AsyncClient=client_factory, HTTPError=httpx.HTTPError))
    def events():
        assert diagnostics._wait_for_writer()
        if not log.exists():
            return []
        raw = log.read_bytes()
        for secret in (STATE, AUTH_URL, ADMIN, ACCESS, UID, "synthetic-refresh-secret", "synthetic-account-name",
                       "synthetic-upstream-text", "synthetic-exception-text", "copilot.tencent.com"):
            assert secret.encode() not in raw
        items = [json.loads(line) for line in raw.splitlines()]
        for item in items:
            assert {"timestamp", "trace_id", "phase", "result", "disposition", "elapsed_ms"} <= item.keys()
            assert item.keys() <= {"timestamp", "trace_id", "phase", "result", "disposition", "elapsed_ms",
                                   "http_status", "business_code", "write_result"}
            assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", item["timestamp"])
            assert str(UUID(item["trace_id"])) == item["trace_id"] and UUID(item["trace_id"]).version == 4
            assert type(item["elapsed_ms"]) is int and 0 <= item["elapsed_ms"] <= 86_400_000
            diagnostics.Phase(item["phase"])
            diagnostics.Result(item["result"])
            diagnostics.Disposition(item["disposition"])
            if "business_code" in item:
                assert type(item["business_code"]) is int and item["business_code"] == 0
        return items

    async def request(method, path, *, headers=None, raise_errors=False, **kwargs):
        transport = httpx.ASGITransport(app=server.app, raise_app_exceptions=raise_errors)
        async with httpx.AsyncClient(transport=transport, base_url="http://test.invalid", trust_env=False) as client:
            return await client.request(method, path, headers={"Authorization": ADMIN} if headers is None else headers,
                                        **kwargs)

    async def start(realm="cn"):
        scripted.append((200, {"code": 0, "data": {"state": STATE, "authUrl": AUTH_URL}}))
        resp = await request("POST", START, json={"realm": realm})
        assert resp.status_code == 200
        assert resp.json() == {"ok": True, "realm": realm, "state": STATE, "url": AUTH_URL}
        return resp

    async def poll(state=STATE, **kwargs):
        return await request("GET", POLL, params={"state": state}, **kwargs)

    yield SimpleNamespace(server=server, oauth=oauth, enabled=enabled, calls=calls, scripted=scripted, writes=writes,
                          outcome=outcome, keepalive=keepalive, events=events, request=request, start=start, poll=poll)
    assert diagnostics._wait_for_writer()  # Drain before monkeypatch restores the real sink.


def check(events, expected):
    """Assert exact categorical fields and optional-field presence/order."""
    assert [(e["phase"], e["result"], e["disposition"], e.get("http_status"), e.get("business_code"),
             e.get("write_result")) for e in events] == expected


@pytest.mark.parametrize("updated,realm", [(False, "cn"), (True, "global")])
def test_complete_and_cached(rig, updated, realm):
    rig.outcome["updated"] = updated

    async def run():
        await rig.start(realm)
        rig.scripted.append((200, {"code": "0", "msg": "synthetic-upstream-text"}))
        pending = await rig.poll()
        assert pending.status_code == 200 and pending.headers["cache-control"] == "no-store"
        assert pending.json() == {"done": False, "message": "synthetic-upstream-text"}
        rig.scripted.extend([(200, TOKEN), (200, ACCOUNT)])
        saved = await rig.poll()
        assert saved.status_code == 200 and saved.headers["cache-control"] == "no-store"
        assert saved.json() == {"done": True, "id": 731992, "updated": updated, "provider": "workbuddy",
                                "nickname": ACCOUNT["data"]["nickname"], "uid_masked": UID[:8] + "\u2026", "status": "ok"}
        cached = await rig.poll()
        assert cached.status_code == 200 and cached.json() == saved.json()

    asyncio.run(run())
    events = rig.events()
    check(events, [
        ("UPSTREAM_STATE", "ACCEPTED", "CONTINUING", 200, 0, None),
        ("START", "ACCEPTED", "CONTINUING", 200, None, None),
        ("UPSTREAM_TOKEN", "MISSING_ACCESS", "PENDING", 200, 0, None),
        ("POLL", "WAITING", "PENDING", 200, None, None),
        ("UPSTREAM_TOKEN", "ACCEPTED", "CONTINUING", 200, 0, None),
        ("UPSTREAM_ACCOUNT", "ACCEPTED", "CONTINUING", 200, 0, None),
        ("UPSERT", "SAVED", "TERMINAL", None, None, "UPDATED" if updated else "INSERTED"),
        ("POLL", "SAVED", "TERMINAL", 200, None, None),
        ("POLL", "CACHED", "TERMINAL", 200, None, None),
    ])
    assert {e["trace_id"] for e in events} == {rig.oauth._sessions[STATE]["trace_id"]}
    base = "https://www.workbuddy.ai" if realm == "global" else "https://copilot.tencent.com"
    assert rig.calls == [
        ("POST", base + "/v2/plugin/auth/state?platform=CLI", None),
        ("GET", base + "/v2/plugin/auth/token?state=" + STATE, None),
        ("GET", base + "/v2/plugin/auth/token?state=" + STATE, None),
        ("GET", base + "/v2/plugin/login/account?state=" + STATE, "Bearer " + ACCESS),
    ]
    assert len(rig.writes) == 1 and rig.writes[0]["access_token"] == ACCESS and rig.writes[0]["uid"] == UID
    assert not rig.scripted


@pytest.mark.parametrize("phase,reply,result,status,business", [
    ("STATE", (503, b"invalid"), "HTTP_ERROR", 503, None),
    ("STATE", (403, {"code": ["synthetic-upstream-text"]}), "HTTP_ERROR", 403, None),
    ("STATE", (200, b"invalid"), "INVALID_RESPONSE", 200, None),
    ("STATE", (200, {"code": "synthetic-upstream-text"}), "BUSINESS_REJECTED", 200, None),
    ("STATE", (200, {"code": 0}), "INVALID_STATE", 200, 0),
    ("STATE", (200, {"code": 0, "state": STATE, "url": "http://invalid.invalid"}), "INVALID_AUTH_URL", 200, 0),
    ("STATE", httpx.ConnectError("synthetic-exception-text"), "NETWORK_ERROR", None, None),
    ("TOKEN", (401, b"invalid"), "HTTP_ERROR", 401, None),
    ("TOKEN", (403, {"code": ["synthetic-upstream-text"]}), "HTTP_ERROR", 403, None),
    ("TOKEN", (503, {"code": 0}), "HTTP_ERROR", 503, 0),
    ("TOKEN", (200, b"[]"), "INVALID_RESPONSE", 200, None),
    ("TOKEN", (200, {"code": 143223, "msg": "synthetic-upstream-text"}), "BUSINESS_REJECTED", 200, None),
    ("TOKEN", (200, {"code": False}), "MISSING_ACCESS", 200, None),
    ("TOKEN", (200, {}), "MISSING_ACCESS", 200, None),
    ("TOKEN", httpx.ReadTimeout("synthetic-exception-text"), "NETWORK_ERROR", None, None),
    ("ACCOUNT", (403, {"code": 0}), "HTTP_ERROR", 403, 0),
    ("ACCOUNT", (403, {"code": ["synthetic-upstream-text"]}), "HTTP_ERROR", 403, None),
    ("ACCOUNT", (200, b"invalid"), "INVALID_RESPONSE", 200, None),
    ("ACCOUNT", (200, {"code": 143223, **ACCOUNT["data"]}), "BUSINESS_REJECTED", 200, None),
    ("ACCOUNT", (200, {"code": None, "uid": "bad/uid"}), "INVALID_ACCOUNT", 200, None),
    ("ACCOUNT", (200, {"code": "0"}), "INVALID_ACCOUNT", 200, 0),
    ("ACCOUNT", httpx.ConnectError("synthetic-exception-text"), "NETWORK_ERROR", None, None),
])
def test_upstream_rejections(rig, phase, reply, result, status, business):
    async def run():
        if phase == "STATE":
            rig.scripted.append(reply)
            return await rig.request("POST", START)
        await rig.start()
        if phase == "ACCOUNT":
            rig.scripted.append((200, TOKEN))
        rig.scripted.append(reply)
        return await rig.poll()

    response = asyncio.run(run())
    events = rig.events()
    if phase == "STATE":
        assert response.status_code == 400 and not rig.oauth._sessions
        check(events, [("UPSTREAM_STATE", result, "TERMINAL", status, business, None),
                       ("START", result, "TERMINAL", 400, None, None)])
    elif phase == "TOKEN":
        assert response.status_code == 200 and response.json()["done"] is False
        check(events[2:], [("UPSTREAM_TOKEN", result, "PENDING", status, business, None),
                           ("POLL", "WAITING", "PENDING", 200, None, None)])
    else:
        assert response.status_code == 400 and response.json() == {"detail": "login finished but account id was rejected"}
        check(events[2:], [("UPSTREAM_TOKEN", "ACCEPTED", "CONTINUING", 200, 0, None),
                           ("UPSTREAM_ACCOUNT", result, "TERMINAL", status, business, None),
                           ("POLL", "INVALID_ACCOUNT", "TERMINAL", 400, None, None)])
    assert len({e["trace_id"] for e in events}) == 1
    assert len(rig.calls) == {"STATE": 1, "TOKEN": 2, "ACCOUNT": 3}[phase]
    assert not rig.writes and not rig.scripted


@pytest.mark.parametrize("phase,case,status", [
    ("START", "auth", 401), ("POLL", "auth", 401), ("POLL", "local", 403),
    ("START", "invalid-json", 400), ("START", "non-object", 400), ("START", "oversize", 413),
    ("START", "realm", 400), ("START", "disabled", 400), ("POLL", "disabled", 400),
    ("POLL", "missing", 400),
])
def test_preflight_rejection(rig, phase, case, status):
    if case == "local":
        rig.server.LOCAL_MODE = True
    args = {
        "auth": {"headers": {}}, "invalid-json": {"content": b"{"}, "non-object": {"json": []},
        "oversize": {"content": b"x" * 1025}, "realm": {"json": {"realm": "synthetic-upstream-text"}},
    }.get(case, {})
    if case == "disabled":
        if phase == "START":
            rig.enabled.pop("workbuddy-i")
            args = {"json": {"realm": "global"}}
        else:
            rig.enabled.pop("workbuddy")
    elif phase == "POLL" and case != "missing":
        args["params"] = {"state": STATE}
    method, path = ("POST", START) if phase == "START" else ("GET", POLL)
    response = asyncio.run(rig.request(method, path, **args))
    assert response.status_code == status
    check(rig.events(), [(phase, "REQUEST_REJECTED", "TERMINAL", status, None, None)])
    assert not rig.calls and not rig.writes


def test_unknown_and_expired_states_do_not_reuse_trace(rig):
    async def run():
        await rig.start()
        rig.oauth._sessions[STATE]["created"] -= rig.oauth.LOGIN_TTL_SEC + 1
        for state in (STATE, STATE, "too!short"):
            response = await rig.poll(state)
            assert response.status_code == 404
            assert response.json() == {"detail": "\u767b\u5f55\u5df2\u8d85\u65f6\uff0c\u8bf7\u91cd\u65b0\u5f00\u59cb"}

    asyncio.run(run())
    events = rig.events()
    check(events[2:], [("POLL", "UNKNOWN_SESSION", "TERMINAL", 404, None, None)] * 3)
    assert len({e["trace_id"] for e in events[1:]}) == 4
    assert len(rig.calls) == 1 and not rig.writes and not rig.oauth._sessions


def test_unknown_errors_propagate_and_match_500(rig):
    error = RuntimeError("synthetic-exception-text")
    rig.outcome["id"] = error

    async def run():
        await rig.start()
        for raise_errors in (False, True):
            rig.scripted.extend([(200, TOKEN), (200, ACCOUNT)])
            if raise_errors:
                with pytest.raises(RuntimeError) as caught:
                    await rig.poll(raise_errors=True)
                assert caught.value is error
            else:
                assert (await rig.poll()).status_code == 500

    asyncio.run(run())
    check(rig.events()[2:], [
        ("UPSTREAM_TOKEN", "ACCEPTED", "CONTINUING", 200, 0, None),
        ("UPSTREAM_ACCOUNT", "ACCEPTED", "CONTINUING", 200, 0, None),
        ("UPSERT", "INTERNAL_ERROR", "TERMINAL", None, None, None),
        ("POLL", "INTERNAL_ERROR", "TERMINAL", 500, None, None),
    ] * 2)
    assert len(rig.writes) == 2 and rig.oauth._sessions[STATE]["result"] is None


@pytest.mark.parametrize("stage", ["STATE", "TOKEN", "ACCOUNT"])
@pytest.mark.parametrize("cause", ["unhashable", "parse"])
def test_unexpected_upstream_errors_keep_stage_status_and_exception(rig, monkeypatch, stage, cause):
    error = RuntimeError("synthetic-exception-text")

    def parse(response):
        if response.status_code == 202:
            raise error
        return original_parse(response)

    original_parse = rig.oauth._loads
    if cause == "parse":
        monkeypatch.setattr(rig.oauth, "_loads", parse)

    async def run():
        if stage != "STATE":
            await rig.start()
        request = rig.poll if stage != "STATE" else lambda **kw: rig.request("POST", START, **kw)
        for raise_errors in (False, True):
            if stage == "ACCOUNT":
                rig.scripted.append((200, TOKEN))
            rig.scripted.append((202, {"code": ["synthetic-upstream-text"]}))
            if not raise_errors:
                assert (await request()).status_code == 500
            elif cause == "parse":
                with pytest.raises(RuntimeError) as caught:
                    await request(raise_errors=True)
                assert caught.value is error
            else:
                with pytest.raises(TypeError, match="unhashable type: 'list'"):
                    await request(raise_errors=True)

    asyncio.run(run())
    expected = [("UPSTREAM_TOKEN", "ACCEPTED", "CONTINUING", 200, 0, None)] if stage == "ACCOUNT" else []
    expected += [("UPSTREAM_" + stage, "INTERNAL_ERROR", "TERMINAL", 202, None, None),
                 ("START" if stage == "STATE" else "POLL", "INTERNAL_ERROR", "TERMINAL", 500, None, None)]
    check(rig.events()[0 if stage == "STATE" else 2:], expected * 2)
    assert not rig.writes and not rig.scripted


def test_request_cancellation_propagates(rig):
    async def run():
        await rig.start()
        entered = asyncio.Event()

        async def wait_forever(request):
            entered.set()
            await asyncio.Event().wait()

        rig.scripted.append(wait_forever)
        task = asyncio.create_task(rig.poll(raise_errors=True))
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())
    events = rig.events()
    check(events[2:], [("POLL", "CANCELLED", "TERMINAL", None, None, None)])
    assert events[1]["trace_id"] == events[2]["trace_id"]
    assert len(rig.calls) == 2 and not rig.writes


@pytest.mark.parametrize("mode", ["working", "discard", "broken-append", "broken-probe-and-emit", "blocked"])
def test_startup_and_sink_failure_do_not_change_login(rig, monkeypatch, mode):
    def broken(*args, **kwargs):
        raise OSError("synthetic-exception-text")

    entered, release, timed_out = Event(), Event(), Event()
    if mode == "blocked":
        append = diagnostics._append

        def blocked(line):
            entered.set()
            if not release.wait(timeout=10):
                timed_out.set()
                return
            append(line)

        monkeypatch.setattr(diagnostics, "_append", blocked)
    elif mode == "discard":
        monkeypatch.setattr(diagnostics, "_append", lambda _line: None)
    elif mode == "broken-append":
        monkeypatch.setattr(diagnostics, "_append", broken)
    elif mode == "broken-probe-and-emit":
        monkeypatch.setattr(diagnostics, "startup_probe", broken)
        monkeypatch.setattr(diagnostics, "emit", broken)
        monkeypatch.setattr(diagnostics, "new_id", broken)
        monkeypatch.setattr(diagnostics, "start_timer", broken)

    async def run():
        async with rig.server.app.router.lifespan_context(rig.server.app):
            assert rig.keepalive == ["budgets", "start"]
            assert not rig.calls and not rig.writes and not rig.oauth._sessions
            if mode == "blocked":
                # Observe a blocked startup write, but do not drain while the
                # app completes login and exits its lifespan.
                assert await asyncio.to_thread(entered.wait, 5)
            else:
                check(rig.events(), [("STARTUP", "READY", "TERMINAL", None, None, None)] if mode == "working" else [])
            await rig.start()
            rig.scripted.extend([(200, TOKEN), (200, ACCOUNT)])
            response = await rig.poll()
            assert response.status_code == 200 and response.json()["done"] is True
            assert (await rig.poll()).json() == response.json()
        assert rig.keepalive == ["budgets", "start", "stop"]

    try:
        asyncio.run(run())
    finally:
        release.set()
    assert [method for method, _, _ in rig.calls] == ["POST", "GET", "GET"]
    assert len(rig.writes) == 1 and not rig.scripted
    events = rig.events()
    assert not timed_out.is_set()
    assert len(events) == (8 if mode in ("working", "blocked") else 0)
    if events:
        assert [event["phase"] for event in events] == [
            "STARTUP", "UPSTREAM_STATE", "START", "UPSTREAM_TOKEN", "UPSTREAM_ACCOUNT", "UPSERT", "POLL", "POLL",
        ]


def test_exchange_log_privacy_is_task_local(rig, caplog):
    core = logging.getLogger("httpcore.http11")
    caplog.set_level(logging.DEBUG, logger=core.name)
    caplog.set_level(logging.INFO, logger="httpx")
    caplog.set_level(logging.DEBUG, logger="httpcore.http11.unrelated")
    caplog.set_level(logging.DEBUG, logger="httpx.unrelated")
    private_header = "synthetic-private-response-header"
    public_url = "https://offline.invalid/unrelated?query=synthetic-public-url"
    public_header = "synthetic-public-response-header"

    async def response_with_core_trace(value, payload=None):
        # MockTransport bypasses HTTPCore; reproduce its actual async trace
        # event with the same logger and return-value shape as _async/http11.py.
        headers = [(b"x-example", value.encode())]
        async with Trace("receive_response_headers", core) as trace:
            trace.return_value = (b"HTTP/1.1", 200, b"OK", headers)
        return httpx.Response(200, headers=headers, json=payload)

    async def run():
        entered, resume = asyncio.Event(), asyncio.Event()

        async def login_state(request):
            entered.set()
            await resume.wait()
            # Parent logger filters must not alter child loggers' records.
            logging.getLogger("httpx.unrelated").debug("httpx child still logged")
            logging.getLogger("httpcore.http11.unrelated").debug("httpcore child still logged")
            return await response_with_core_trace(private_header, {"state": STATE, "authUrl": AUTH_URL})

        async def public(request):
            return await response_with_core_trace(public_header)

        async def login_token(request):
            return await response_with_core_trace(private_header, TOKEN)

        async def login_account(request):
            assert request.headers["authorization"] == "Bearer " + ACCESS
            return await response_with_core_trace(private_header, ACCOUNT)

        rig.scripted.extend([login_state, login_token, login_account])
        # Use direct OAuth calls to avoid the test's own ASGI client logging
        # a synthetic login URL. The production HTTPX client is real.
        task = asyncio.create_task(rig.oauth.start_login("cn"))
        await asyncio.wait_for(entered.wait(), timeout=5)
        async with httpx.AsyncClient(transport=httpx.MockTransport(public), trust_env=False) as client:
            try:
                assert (await client.get(public_url)).status_code == 200
            finally:
                resume.set()
            assert (await task)["state"] == STATE
            assert (await rig.oauth.poll_login(STATE))["done"] is True
            # Verify restoration in the same task too.
            assert (await client.get(public_url)).status_code == 200
            rig.scripted.append(RuntimeError("synthetic-exception-text"))
            with pytest.raises(RuntimeError, match="synthetic-exception-text"):
                await rig.oauth.start_login("cn")
            assert (await client.get(public_url)).status_code == 200

    asyncio.run(run())
    records = caplog.records
    assert sum(r.name == "httpx" and public_url in r.getMessage() for r in records) == 3
    assert sum(r.name == core.name and public_header in r.getMessage() for r in records) == 3
    assert {r.name for r in records} >= {"httpx.unrelated", "httpcore.http11.unrelated"}
    assert not any(secret in caplog.text for secret in (STATE, ACCESS, private_header, "/v2/plugin/"))


def test_program_entry_disables_uvicorn_access_log(rig, monkeypatch):
    access = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(access, "handlers", [logging.NullHandler()])
    monkeypatch.setattr(access, "propagate", True)
    for name in ("uvicorn.error", "uvicorn.access", "uvicorn.asgi"):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "level", logger.level)
    monkeypatch.setattr(sys, "argv", ["server.py", "--port", "18081", "--admin-token", "synthetic", "--no-browser"])
    listener = SimpleNamespace(setsockopt=lambda *a: None, bind=lambda *a: None, listen=lambda *a: None,
                               close=lambda: None)
    monkeypatch.setattr(rig.server, "socket", SimpleNamespace(socket=lambda *a: listener, AF_INET=0,
                        SOCK_STREAM=0, SOL_SOCKET=0, SO_EXCLUSIVEADDRUSE=0, SO_REUSEADDR=0))
    monkeypatch.setattr(rig.server, "_lock_database", lambda: SimpleNamespace(close=lambda: None))
    for module, values in (
        (rig.server.db, {"init_db": lambda: None, "list_accounts": lambda: []}),
        (rig.server.providers, {"enabled_provider_ids": lambda: [], "ignored_retired_ids": lambda: []}),
        (rig.server.control_plane, {"startup_scan": lambda: {}, "auto_import_enabled": lambda: False,
                                    "keepalive_enabled": lambda: False, "keepalive_hour": lambda: 0,
                                    "auto_checkin_enabled": lambda: False, "auto_checkin_hour": lambda: 0}),
    ):
        for name, value in values.items():
            monkeypatch.setattr(module, name, value, raising=False)
    config = uvicorn.Config
    built = []

    def configure(*args, **kwargs):
        assert privacy._access_filter in access.filters  # before main() configures logging
        assert kwargs["access_log"] is False
        result = config(*args, log_config=None, forwarded_allow_ips="", **kwargs)
        assert not access.hasHandlers() and privacy._access_filter in access.filters
        built.append(result)
        return result

    monkeypatch.setattr(rig.server, "uvicorn", SimpleNamespace(
        Config=configure, Server=lambda cfg: SimpleNamespace(run=lambda **kwargs: None)))
    monkeypatch.setattr(rig.server, "bind_runtime_server", lambda server: None)
    monkeypatch.setattr(rig.server, "_debugger_replaced_asyncio_run", lambda: False)
    rig.server.main()
    assert len(built) == 1


@pytest.mark.parametrize("root_path", ["", "/synthetic-prefix"])
def test_uvicorn_cli_import_filters_only_login_paths(rig, monkeypatch, caplog, root_path):
    from uvicorn.server import ServerState

    access = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(access, "filters", [f for f in access.filters if f is not privacy._access_filter])
    monkeypatch.setattr(access, "handlers", [caplog.handler])
    monkeypatch.setattr(access, "propagate", False)
    caplog.set_level(logging.INFO, logger=access.name)
    for name in ("uvicorn.error", "uvicorn.asgi"):
        logger = logging.getLogger(name)
        monkeypatch.setattr(logger, "level", logger.level)
    monkeypatch.delitem(sys.modules, "server", raising=False)
    # Same Config -> 'server:app' import order as the CLI, with an isolated
    # log handler and an in-memory HTTP protocol (no listener or network).
    config = uvicorn.Config("server:app", http="h11", ws="none", lifespan="off", log_config=None,
                            log_level="info", root_path=root_path, proxy_headers=False, forwarded_allow_ips="")
    assert privacy._access_filter not in access.filters
    try:
        config.load()
        assert privacy._access_filter in access.filters
        assert access.handlers == [caplog.handler] and not access.propagate
        sys.modules["server"].ADMIN_TOKEN = ADMIN.split()[1]

        async def request(method, target):
            output = []
            transport = SimpleNamespace(get_extra_info=lambda *a: None, write=output.append,
                                        close=lambda: None, is_closing=lambda: False)
            state = ServerState()
            proto = config.http_protocol_class(config=config, server_state=state, app_state={})
            proto.connection_made(transport)
            try:
                proto.data_received(f"{method} {target} HTTP/1.1\r\nHost: test.invalid\r\n"
                                    f"Authorization: {ADMIN}\r\nConnection: close\r\n\r\n".encode())
                await asyncio.gather(*state.tasks)
                return b"".join(output).split(b"\r\n", 1)[0]
            finally:
                proto.connection_lost(None)

        async def run():
            rig.scripted.append((200, {"state": STATE, "authUrl": AUTH_URL}))
            assert b" 200 " in await request("POST", START + "?synthetic=" + STATE)
            rig.scripted.append((200, {"code": 0}))
            assert b" 200 " in await request("GET", POLL + "?state=" + STATE)
            rig.scripted.append((202, {"code": ["synthetic-upstream-text"]}))
            assert b" 500 " in await request("GET", POLL + "?state=" + STATE)
            await request("GET", POLL + "/?state=" + STATE)
            await request("GET", POLL + "/nested?state=" + STATE)
            await request("GET", POLL + "ing?public=visible")
            await request("GET", "/other" + POLL + "?public=visible")
            await request("GET", "/not-a-login?public=visible")

        asyncio.run(run())
        check(rig.events(), [
            ("UPSTREAM_STATE", "ACCEPTED", "CONTINUING", 200, None, None),
            ("START", "ACCEPTED", "CONTINUING", 200, None, None),
            ("UPSTREAM_TOKEN", "MISSING_ACCESS", "PENDING", 200, 0, None),
            ("POLL", "WAITING", "PENDING", 200, None, None),
            ("UPSTREAM_TOKEN", "INTERNAL_ERROR", "TERMINAL", 202, None, None),
            ("POLL", "INTERNAL_ERROR", "TERMINAL", 500, None, None),
        ])
        assert [r.args[2] for r in caplog.records if r.name == "uvicorn.access"] == [
            root_path + path + "?public=visible" for path in (POLL + "ing", "/not-a-login")
        ]
        assert STATE not in caplog.text
    finally:
        sys.modules.pop("server", None)


def test_uvicorn_rejection_before_app_filters_prefixed_login(rig, monkeypatch, caplog):
    from uvicorn.server import ServerState

    access = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(access, "handlers", [caplog.handler])
    monkeypatch.setattr(access, "propagate", False)
    caplog.set_level(logging.INFO, logger=access.name)
    config = uvicorn.Config(rig.server.app, http="h11", ws="none", lifespan="off", log_config=None,
                            root_path="/synthetic/multi-prefix", limit_concurrency=1,
                            proxy_headers=False, forwarded_allow_ips="")
    config.load()

    async def app_not_entered(*args):
        pytest.fail("protocol rejection unexpectedly entered the app")

    config.loaded_app = app_not_entered

    async def request(target):
        output = []
        transport = SimpleNamespace(get_extra_info=lambda *a: None, write=output.append,
                                    close=lambda: None, is_closing=lambda: False)
        state = ServerState()
        proto = config.http_protocol_class(config=config, server_state=state, app_state={})
        proto.connection_made(transport)
        try:
            proto.data_received(f"GET {target} HTTP/1.1\r\nHost: test.invalid\r\n"
                                "Connection: close\r\n\r\n".encode())
            await asyncio.gather(*state.tasks)
            assert b" 503 " in b"".join(output).split(b"\r\n", 1)[0]
        finally:
            proto.connection_lost(None)

    async def run():
        for path in (START, POLL, POLL + "/nested", POLL + "ing",
                     "/admin/workbuddy/login/pollution", "/xadmin/workbuddy/login/poll", "/unrelated"):
            await request(path + "?synthetic=" + STATE)

    asyncio.run(run())
    assert [r.args[2] for r in caplog.records if r.name == "uvicorn.access"] == [
        "/synthetic/multi-prefix" + path + "?synthetic=" + STATE
        for path in (POLL + "ing", "/admin/workbuddy/login/pollution", "/xadmin/workbuddy/login/poll", "/unrelated")
    ]
