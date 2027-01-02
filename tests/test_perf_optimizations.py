"""Targeted regression tests for hot-path performance optimizations.

Covers:
- database.py: thread-local connection pooling, cache invalidation on writes,
  external sqlite3.connect writes (PRAGMA data_version), DB_PATH switching,
  returned-copy isolation, has_api_keys(), single-pass get_stats(),
  close_cached_connections(), and concurrent read/write safety.
- control_plane.py: daily prune_logs() scheduling and error retry in keepalive_loop.
- http_pool.py: persistent client reuse, trust_env/proxy separation,
  per-request timeout proxy & overrides, cookie isolation, monkeypatch
  compatibility (including httpx.AsyncClient module-level/global mocks),
  dynamic tls_context reload, close_all(), and server lifespan.
- router.py: fast _estimate_text_tokens equivalence across Unicode boundaries,
  O(N) _trim_history equivalence (including tool-ID spans and Responses images),
  _quota_exempt_channels deduplication, _rewrite_stream_model_chunks fast
  pass-through vs rewrite, and Responses payload non-mutation.
- context_budget.py: lazy prompt_tokens evaluation in dispatch_with_context_policy
  and backwards-compatible is_context_rejection().
- workbuddy_outbound.py: copy-on-write non-mutation in prepare() and
  case-insensitive / Unicode equivalence in _looks_marked() / _sanitize_text().
- proxy.py, responses.py, request_logging.py: fast _SSEEventDecoder and
  _iter_chat_sse_data CR/LF/CRLF/split-chunk/8 MiB edge cases,
  _ChatStreamObserver mutation tracking, tool-argument list accumulation, and
  bounded content retention, Responses bridge stream materialization and
  reasoning dedup, and FailureLogMiddleware pre-filter + split-chunk errors.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import copy
from datetime import date, datetime
import json
import sqlite3
import time
from types import SimpleNamespace

import httpx
import pytest

import context_budget
import control_plane
import credential_crypto
import database as db
import http_pool
import proxy
import request_logging
import responses
import router
import server
import tls_context
import workbuddy_outbound


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "perf.db")
    monkeypatch.setenv("CB_GATEWAY_MASTER_KEY", "perf-test-master-key")
    credential_crypto.reset_cache()
    db.init_db()
    yield tmp_path / "perf.db"
    db.close_cached_connections()
    db.invalidate_cache()
    credential_crypto.reset_cache()


# ============================================================================
# 1. Database pooling, caching, invalidation, stats, and daily log pruning
# ============================================================================


def test_db_connection_reuse_and_internal_write_invalidation(isolated_db, monkeypatch):
    # Warm the thread-local connection once.
    db.set_setting("k_str", "v1")
    db.set_setting("k_obj", {"a": [1, 2]})
    aid = db.add_account({
        "name": "acc-1",
        "uid": "uid-1",
        "access_token": "tok-1",
        "refresh_token": "ref-1",
        "provider": "workbuddy",
        "status": "active",
        "priority": 5,
        "extra": {"note": "orig"},
    })
    db.upsert_account_resource_cache(aid, {
        "ok": True,
        "remaining": 500.0,
        "packages": [{"id": "p1", "left": 500}],
    })
    kid = db.add_api_key("sk-perf-test-key-0001", "perf-key", allowed_models=["glm-5.2"])

    orig_connect = sqlite3.connect
    connect_calls = 0

    def counting_connect(*args, **kwargs):
        nonlocal connect_calls
        connect_calls += 1
        return orig_connect(*args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", counting_connect)

    # Reads and internal writes should reuse the thread-local connection (0 connects).
    assert db.get_setting("k_str") == "v1"
    assert db.get_setting("k_obj") == {"a": [1, 2]}
    assert db.has_api_keys() is True
    assert db.get_api_key_by_key("sk-perf-test-key-0001")["id"] == kid
    assert db.get_account(aid)["name"] == "acc-1"
    assert len(db.get_active_accounts("workbuddy")) == 1
    assert db.get_account_resource_cache(aid)["remaining"] == 500.0

    # Returned copies must be isolated from cached state.
    obj_copy = db.get_setting("k_obj")
    obj_copy["a"].append(999)
    assert db.get_setting("k_obj") == {"a": [1, 2]}

    acc_copy = db.get_account(aid)
    acc_copy["extra"]["note"] = "mutated"
    assert db.get_account(aid)["extra"]["note"] == "orig"

    res_copy = db.get_account_resource_cache(aid)
    res_copy["packages"][0]["left"] = -1
    assert db.get_account_resource_cache(aid)["packages"][0]["left"] == 500

    key_copy = db.get_api_key_by_key("sk-perf-test-key-0001")
    key_copy["allowed_models"].append("evil-model")
    assert db.get_api_key_by_key("sk-perf-test-key-0001")["allowed_models"] == ["glm-5.2"]

    # Internal writes update / invalidate cache immediately.
    db.set_setting("k_str", "v2")
    assert db.get_setting("k_str") == "v2"

    db.update_account(aid, {"name": "acc-1-updated", "priority": 9})
    assert db.get_account(aid)["name"] == "acc-1-updated"
    assert db.get_active_accounts("workbuddy")[0]["priority"] == 9

    db.merge_account_resource_cache(aid, {"next_expire_days": 14})
    merged = db.get_account_resource_cache(aid)
    assert merged["remaining"] == 500.0
    assert merged["next_expire_days"] == 14

    db.record_request({
        "api_key_id": kid,
        "api_key_name": "perf-key",
        "account_id": aid,
        "account_name": "acc-1-updated",
        "model": "glm-5.2",
        "total_tokens": 123,
        "credit": 1.5,
        "status_code": 200,
        "finish_reason": "stop",
        "duration_ms": 50,
    })
    assert db.get_account(aid)["total_requests"] == 1
    assert db.get_account(aid)["total_tokens"] == 123
    assert db.get_api_key_by_key("sk-perf-test-key-0001")["total_requests"] == 1
    assert db.get_api_key_by_key("sk-perf-test-key-0001")["total_tokens"] == 123

    db.delete_api_key(kid)
    assert db.has_api_keys() is False
    assert db.get_api_key_by_key("sk-perf-test-key-0001") is None

    db.delete_account(aid)
    assert db.get_account(aid) is None
    assert db.get_account_resource_cache(aid) is None

    assert connect_calls == 0


def test_db_external_sqlite_write_invalidates_cache(isolated_db):
    db.set_setting("ext_key", "before")
    aid = db.add_account({
        "name": "before-acc",
        "uid": "uid-ext",
        "access_token": "tok",
        "refresh_token": "ref",
        "provider": "workbuddy",
        "status": "active",
    })
    db.upsert_account_resource_cache(aid, {"ok": True, "remaining": 10.0})
    kid = db.add_api_key("sk-ext-check-key-0001", "ext-key")

    # Populate all read caches.
    assert db.get_setting("ext_key") == "before"
    assert db.get_account(aid)["name"] == "before-acc"
    assert db.get_account_resource_cache(aid)["remaining"] == 10.0
    assert db.get_api_key_by_key("sk-ext-check-key-0001")["name"] == "ext-key"
    assert db.has_api_keys() is True

    # Mutate the SQLite file via an external connection (bypassing database.py).
    ext = sqlite3.connect(str(isolated_db))
    try:
        ext.execute("UPDATE settings SET value=? WHERE key=?", ("after", "ext_key"))
        ext.execute("UPDATE accounts SET name=? WHERE id=?", ("after-acc", aid))
        ext.execute(
            "UPDATE account_resource_cache SET payload=? WHERE account_id=?",
            (json.dumps({"ok": True, "remaining": 99.0}), aid),
        )
        ext.execute("UPDATE api_keys SET name=? WHERE id=?", ("ext-key-v2", kid))
        ext.commit()
    finally:
        ext.close()

    # PRAGMA data_version change must invalidate every cached entry transparently.
    assert db.get_setting("ext_key") == "after"
    assert db.get_account(aid)["name"] == "after-acc"
    assert db.get_account_resource_cache(aid)["remaining"] == 99.0
    assert db.get_api_key_by_key("sk-ext-check-key-0001")["name"] == "ext-key-v2"


def test_db_path_switch_without_reinit_and_close_cached_connections(tmp_path, monkeypatch):
    db_a = tmp_path / "a.db"
    db_b = tmp_path / "b.db"
    monkeypatch.setenv("CB_GATEWAY_MASTER_KEY", "switch-test-key")
    credential_crypto.reset_cache()

    monkeypatch.setattr(db, "DB_PATH", db_a)
    db.init_db()
    db.set_setting("which", "A")
    db.add_api_key("sk-only-in-a-123456", "key-a")

    monkeypatch.setattr(db, "DB_PATH", db_b)
    db.init_db()
    db.set_setting("which", "B")

    try:
        # Populate cache for B, then switch DB_PATH back to A WITHOUT calling init_db().
        assert db.get_setting("which") == "B"
        assert db.has_api_keys() is False

        monkeypatch.setattr(db, "DB_PATH", db_a)
        assert db.get_setting("which") == "A"
        assert db.has_api_keys() is True
        assert db.get_api_key_by_key("sk-only-in-a-123456")["name"] == "key-a"

        # Switch back to B without init_db().
        monkeypatch.setattr(db, "DB_PATH", db_b)
        assert db.get_setting("which") == "B"
        assert db.has_api_keys() is False

        # close_cached_connections closes pooled connections; subsequent reads recover cleanly.
        db.close_cached_connections()
        assert db.get_setting("which") == "B"
    finally:
        db.close_cached_connections()
        db.invalidate_cache()
        credential_crypto.reset_cache()


def test_db_has_api_keys_respects_monkeypatched_list_api_keys(isolated_db, monkeypatch):
    assert db.has_api_keys() is False
    monkeypatch.setattr(db, "list_api_keys", lambda *a, **kw: [{"id": 1}])
    assert db.has_api_keys() is True
    monkeypatch.setattr(db, "list_api_keys", lambda *a, **kw: [])
    assert db.has_api_keys() is False


def test_db_get_stats_single_pass_matches_exact_counts(isolated_db):
    db.add_account({
        "name": "active-1", "uid": "u1", "access_token": "t", "refresh_token": "r",
        "provider": "workbuddy", "status": "active",
    })
    db.add_account({
        "name": "expired-1", "uid": "u2", "access_token": "t", "refresh_token": "r",
        "provider": "workbuddy", "status": "expired",
    })
    kid = db.add_api_key("sk-stats-key-12345678", "stats-key")
    kid2 = db.add_api_key("sk-stats-key-87654321", "stats-key-disabled")
    db.update_api_key(kid2, {"status": "disabled"})

    db.add_log({"api_key_id": kid, "model": "m1", "total_tokens": 100, "credit": 0.25,
                "status_code": 200, "finish_reason": "stop", "duration_ms": 100})
    db.add_log({"api_key_id": kid, "model": "m1", "total_tokens": 200, "credit": 0.5,
                "status_code": 200, "finish_reason": "content_filter", "duration_ms": 200})
    db.add_log({"api_key_id": kid, "model": "m1", "total_tokens": 50, "credit": 0.0,
                "status_code": 429, "finish_reason": "error", "duration_ms": 300})
    db.add_log({"api_key_id": kid, "model": "m1", "total_tokens": 30, "credit": 0.0,
                "status_code": 200, "finish_reason": "error", "duration_ms": 400})

    st = db.get_stats("today")
    assert st["total_requests"] == 4
    assert st["total_tokens"] == 380
    assert st["total_credit"] == pytest.approx(0.75)
    assert st["success_requests"] == 1
    assert st["filtered_requests"] == 1
    assert st["error_requests"] == 2
    assert st["avg_duration_ms"] == 250
    assert st["active_accounts"] == 1
    assert st["total_accounts"] == 2
    assert st["active_keys"] == 1
    assert st["total_keys"] == 2


def test_db_multithreaded_read_write_consistency(isolated_db):
    aid = db.add_account({
        "name": "mt-acc", "uid": "mt-u1", "access_token": "tok", "refresh_token": "ref",
        "provider": "workbuddy", "status": "active",
    })

    def worker(idx: int):
        for step in range(15):
            db.set_setting(f"mt_{idx}", step)
            assert db.get_setting(f"mt_{idx}") == step
            db.account_increment_usage(aid, 10, 0.1)
            acc = db.get_account(aid)
            assert acc is not None and acc["id"] == aid

    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [pool.submit(worker, i) for i in range(4)]
        for f in futs:
            f.result()

    assert db.get_account(aid)["total_requests"] == 60
    assert db.get_account(aid)["total_tokens"] == 600


def test_keepalive_loop_prunes_logs_once_per_day_and_retries_on_error(monkeypatch):
    days = iter([
        datetime(2026, 5, 1, 10, 0, 0),
        datetime(2026, 5, 1, 10, 1, 0),
        datetime(2026, 5, 1, 10, 2, 0),
        datetime(2026, 5, 2, 0, 1, 0),
    ])
    prune_calls: list[int] = []
    stop = asyncio.Event()

    class FakeDatetime:
        @staticmethod
        def now():
            return next(days)

    def fake_prune():
        prune_calls.append(len(prune_calls) + 1)
        if len(prune_calls) == 1:
            raise RuntimeError("transient sqlite busy")
        return 0

    ticks = 0

    async def fake_wait_for(awaitable, timeout):
        nonlocal ticks
        # Close coroutine passed to wait_for to avoid unawaited warning.
        if hasattr(awaitable, "close"):
            awaitable.close()
        ticks += 1
        if ticks >= 4:
            stop.set()
            return True
        raise asyncio.TimeoutError

    monkeypatch.setattr(control_plane, "datetime", FakeDatetime)
    monkeypatch.setattr(control_plane, "keepalive_enabled", lambda: False)
    monkeypatch.setattr(control_plane, "auto_checkin_enabled", lambda: False)
    monkeypatch.setattr(control_plane.db, "prune_logs", fake_prune)
    monkeypatch.setattr(control_plane.asyncio, "wait_for", fake_wait_for)

    asyncio.run(control_plane.keepalive_loop(stop))

    # Call 1 (May 1) failed -> retried on tick 2 (May 1, succeeded) -> skipped on tick 3 (May 1) -> ran on tick 4 (May 2).
    assert prune_calls == [1, 2, 3]


# ============================================================================
# 2. HTTP connection pooling & server lifespan cleanup
# ============================================================================


def test_http_pool_reuse_isolation_timeout_tls_and_close_all(monkeypatch):
    async def scenario():
        await http_pool.close_all()
        try:
            async with http_pool.async_client(timeout=15.0) as c1:
                async with http_pool.async_client(timeout=30.0) as c2:
                    assert c1._client is c2._client
                    assert c1.timeout == httpx.Timeout(15.0)
                    assert c2.timeout == httpx.Timeout(30.0)
                    # Cookie jar blocks Set-Cookie retention across requests.
                    policy = c1._client.cookies.jar._policy
                    assert tuple(policy.allowed_domains()) == ()

            # trust_env=False gets a separate pooled client.
            async with http_pool.async_client(timeout=15.0, trust_env=True) as c_env:
                async with http_pool.async_client(timeout=15.0, trust_env=False) as c_no_env:
                    assert c_env._client is not c_no_env._client

            # Changing proxy env creates a separate pooled client for trust_env=True.
            monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:18080")
            async with http_pool.async_client(timeout=15.0, trust_env=True) as c_proxy:
                assert c_proxy._client is not c_env._client
            monkeypatch.delenv("HTTPS_PROXY", raising=False)

            # Per-call timeout override does not overwrite proxy default.
            captured_timeouts = []
            async with http_pool.async_client(timeout=12.0) as proxy_client:
                orig_get = proxy_client._client.get

                async def fake_get(url, **kw):
                    captured_timeouts.append(kw.get("timeout"))
                    return httpx.Response(200)

                monkeypatch.setattr(proxy_client._client, "get", fake_get)
                await proxy_client.get("http://example.invalid/a")
                await proxy_client.get("http://example.invalid/b", timeout=99.0)
                await proxy_client.get("http://example.invalid/c")
                monkeypatch.setattr(proxy_client._client, "get", orig_get)
            assert captured_timeouts == [12.0, 99.0, 12.0]

            # Dynamic tls_context change retires old pooled client and allocates a new one.
            orig_ctx = tls_context.TLS_CONTEXT
            async with http_pool.async_client(timeout=10.0) as before_reload:
                before_underlying = before_reload._client
            monkeypatch.setattr(tls_context, "TLS_CONTEXT", object())
            # We only check that pool detects ctx mismatch without touching network;
            # httpx.AsyncClient accepts bool/SSLContext for verify, so use False.
            monkeypatch.setattr(tls_context, "TLS_CONTEXT", False)
            async with http_pool.async_client(timeout=10.0) as after_reload:
                assert after_reload._client is not before_underlying
            monkeypatch.setattr(tls_context, "TLS_CONTEXT", orig_ctx)

            # close_all() closes all pooled clients and subsequent calls allocate a fresh open client.
            async with http_pool.async_client(timeout=10.0) as before_close:
                old_client = before_close._client
                assert not old_client.is_closed
            await http_pool.close_all()
            assert old_client.is_closed

            async with http_pool.async_client(timeout=10.0) as after_close:
                assert not after_close._client.is_closed
                assert after_close._client is not old_client
        finally:
            await http_pool.close_all()

    asyncio.run(scenario())


def test_http_pool_monkeypatch_and_custom_kwargs_fallback():
    recorded: list[dict] = []

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            recorded.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    async def scenario():
        async with http_pool.async_client(timeout=20.0, client_cls=FakeAsyncClient) as c:
            assert isinstance(c, FakeAsyncClient)
        async with http_pool.async_client(
            timeout=15.0,
            trust_env=False,
            client_cls=FakeAsyncClient,
            follow_redirects=True,
            headers={"X-Test": "1"},
        ) as c2:
            assert isinstance(c2, FakeAsyncClient)

    asyncio.run(scenario())
    assert recorded[0] == {"verify": tls_context.TLS_CONTEXT, "timeout": 20.0}
    assert recorded[1] == {
        "verify": tls_context.TLS_CONTEXT_NO_ENV,
        "timeout": 15.0,
        "trust_env": False,
        "follow_redirects": True,
        "headers": {"X-Test": "1"},
    }

def test_http_pool_respects_global_and_module_level_async_client_mocks(monkeypatch):
    """Call sites pass httpx.AsyncClient; a monkeypatched class must win over the pool."""
    recorded: list[dict] = []
    closed: list[int] = []

    class MockAsyncClient:
        def __init__(self, **kwargs):
            recorded.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            closed.append(1)
            return False

    async def scenario(client_cls):
        async with http_pool.async_client(timeout=7.0, client_cls=client_cls) as c:
            assert isinstance(c, MockAsyncClient)

    # Simulate tests that patch httpx.AsyncClient globally, and callers that
    # pass the patched symbol as client_cls via `from httpx import AsyncClient`.
    monkeypatch.setattr(httpx, "AsyncClient", MockAsyncClient)
    asyncio.run(scenario(httpx.AsyncClient))
    assert recorded == [{"verify": tls_context.TLS_CONTEXT, "timeout": 7.0}]
    assert closed == [1]
    assert http_pool._pool == {}

    # A patched module-level symbol in the call-site module is also honored.
    recorded.clear()
    closed.clear()
    monkeypatch.setattr(proxy.httpx, "AsyncClient", MockAsyncClient)
    asyncio.run(scenario(proxy.httpx.AsyncClient))
    assert recorded == [{"verify": tls_context.TLS_CONTEXT, "timeout": 7.0}]
    assert closed == [1]
    assert http_pool._pool == {}


def test_http_pool_mock_fallback_preserves_custom_kwargs():
    """Mock fallback keeps trust_env/redirect/header options and always closes."""
    recorded: list[dict] = []
    closed: list[int] = []

    class MockAsyncClient:
        def __init__(self, **kwargs):
            recorded.append(kwargs)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            closed.append(1)
            return False

    async def scenario():
        async with http_pool.async_client(
            timeout=3.0, trust_env=False, client_cls=MockAsyncClient,
            follow_redirects=True, headers={"X-Mock": "1"},
        ) as c:
            assert isinstance(c, MockAsyncClient)

    asyncio.run(scenario())
    assert recorded == [{
        "verify": tls_context.TLS_CONTEXT_NO_ENV,
        "timeout": 3.0,
        "trust_env": False,
        "follow_redirects": True,
        "headers": {"X-Mock": "1"},
    }]
    assert closed == [1]
    assert http_pool._pool == {}


def test_server_lifespan_closes_pools_and_tolerates_stub_db(monkeypatch):
    closed = {"http": 0, "keepalive": 0}

    def fake_start_keepalive():
        return None

    async def fake_stop_keepalive():
        closed["keepalive"] += 1

    async def fake_close_all():
        closed["http"] += 1

    monkeypatch.setattr(control_plane, "start_keepalive", fake_start_keepalive)
    monkeypatch.setattr(control_plane, "stop_keepalive", fake_stop_keepalive)
    monkeypatch.setattr(http_pool, "close_all", fake_close_all)
    # Stub db without close_cached_connections (mirrors oauth diagnostics test stubs).
    monkeypatch.setattr(server, "db", SimpleNamespace(get_setting=lambda *_a, **_kw: None))

    async def run():
        async with server._lifespan(server.app):
            pass

    asyncio.run(run())
    assert closed == {"http": 1, "keepalive": 1}


# ============================================================================
# 3. Prompt estimation, _trim_history, routing dedup, context_budget, outbound
# ============================================================================


def _reference_estimate_text_tokens(text: str) -> int:
    cjk = 0
    other = 0
    for char in text:
        code = ord(char)
        if (
            0x3400 <= code <= 0x9FFF
            or 0xF900 <= code <= 0xFAFF
            or 0x3000 <= code <= 0x303F
            or 0xFF00 <= code <= 0xFFEF
        ):
            cjk += 1
        else:
            other += 1
    return cjk + (other + 3) // 4


def test_estimate_text_tokens_exact_unicode_equivalence():
    samples = [
        "",
        "a",
        "abcd",
        "abcde",
        "Hello, world! 1234567890",
        "你好世界，这是一个测试。",
        "def foo(x): # 中文注释\n    return x + 1\n" * 25,
        "😀🎉🚀 café naïve résumé",
        # Exact boundary codepoints around every CJK/fullwidth range:
        "".join(chr(cp) for cp in (
            0x2FFF, 0x3000, 0x303F, 0x3040,
            0x33FF, 0x3400, 0x9FFF, 0xA000,
            0xF8FF, 0xF900, 0xFAFF, 0xFB00,
            0xFEFF, 0xFF00, 0xFFEF, 0xFFF0,
        )),
    ]
    for sample in samples:
        assert router._estimate_text_tokens(sample) == _reference_estimate_text_tokens(sample)


def _reference_trim_history(payload: dict, key: str, limit: int, *, estimate=router.estimate_prompt_tokens) -> list:
    items = payload[key]
    removed_ids = set()
    instructions = []
    for index, item in enumerate(items):
        if isinstance(item, dict) and item.get("role") == "user" and index > len(instructions):
            tail = items[index:]
            if not any(removed_ids & router._tool_ids(entry) for entry in tail):
                payload[key] = instructions + tail
                if estimate(payload) <= limit:
                    break
        if router._is_system_item(item):
            instructions.append(item)
        else:
            removed_ids.update(router._tool_ids(item))
    return payload[key]


def test_trim_history_fast_path_matches_reference_with_tool_spans_and_images():
    # Case 1: interleaved system, tool-call spans across user messages, various limits.
    base_payload = {
        "model": "glm-5.2",
        "tools": [{"type": "function", "function": {"name": "read", "parameters": {"type": "object"}}}],
        "messages": [
            {"role": "system", "content": "sys-0"},
            {"role": "user", "content": "u0 " + ("x" * 120)},
            {"role": "assistant", "content": None, "tool_calls": [{"id": "call_span", "type": "function", "function": {"name": "read", "arguments": "{}"}}]},
            {"role": "user", "content": "interleaved user during open tool span"},
            {"role": "tool", "tool_call_id": "call_span", "content": "result " + ("y" * 160)},
            {"role": "developer", "content": "dev-mid"},
            {"role": "user", "content": "u2 " + ("z" * 120)},
            {"role": "assistant", "content": "a2 " + ("w" * 120)},
            {"role": "user", "content": "u3 final question"},
        ],
    }
    for limit in (1, 50, 120, 220, 10000):
        p_fast = copy.deepcopy(base_payload)
        p_ref = copy.deepcopy(base_payload)
        assert router._trim_history(p_fast, "messages", limit) == _reference_trim_history(p_ref, "messages", limit)
        assert p_fast == p_ref

    # Case 2: Responses chat estimator with image_url parts.
    img_payload = {
        "model": "glm-5.2",
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": [{"type": "text", "text": "old"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "A" * 5000, "detail": "high"}}]},
            {"role": "assistant", "content": "saw image"},
            {"role": "user", "content": [{"type": "text", "text": "new"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64," + "B" * 5000, "detail": "low"}}]},
        ],
    }
    for limit in (100, 400, 1500, 5000):
        p_fast = copy.deepcopy(img_payload)
        p_ref = copy.deepcopy(img_payload)
        assert (
            router._trim_history(p_fast, "messages", limit, estimate=router._estimate_responses_chat_prompt)
            == _reference_trim_history(p_ref, "messages", limit, estimate=router._estimate_responses_chat_prompt)
        )

    # Case 3: Custom estimator still invokes the provided callable.
    calls = 0

    def custom_est(p):
        nonlocal calls
        calls += 1
        return len(p["messages"])

    p_custom = copy.deepcopy(base_payload)
    p_custom_ref = copy.deepcopy(base_payload)
    assert router._trim_history(p_custom, "messages", 4, estimate=custom_est) == _reference_trim_history(p_custom_ref, "messages", 4, estimate=lambda p: len(p["messages"]))
    assert calls > 0


def test_quota_exempt_channels_deduplicated_in_chat_dispatch(isolated_db, monkeypatch):
    db.add_account({
        "name": "w1", "uid": "u1", "access_token": "tok", "refresh_token": "ref",
        "provider": "workbuddy", "status": "active",
    })
    exempt_calls = 0
    orig_exempt = router._quota_exempt_channels

    def counted_exempt(base):
        nonlocal exempt_calls
        exempt_calls += 1
        return orig_exempt(base)

    async def fake_walk(*_args, **_kwargs):
        return "json", {"id": "1", "choices": [{"message": {"content": "ok"}}]}

    monkeypatch.setattr(router, "_quota_exempt_channels", counted_exempt)
    monkeypatch.setattr(router, "_walk_account_queue", fake_walk)

    kind, body = asyncio.run(router.chat_after_name("glm-5.2", {"model": "glm-5.2", "messages": []}, None))
    assert kind == "json"
    assert exempt_calls == 1


def test_rewrite_stream_model_chunks_fast_passthrough_and_rewrite(monkeypatch):
    orig_loads = json.loads
    loads_count = 0

    def counted_loads(*args, **kwargs):
        nonlocal loads_count
        loads_count += 1
        return orig_loads(*args, **kwargs)

    monkeypatch.setattr(json, "loads", counted_loads)

    async def run(chunks, original):
        async def gen():
            for c in chunks:
                yield c

        return [c async for c in router._rewrite_stream_model_chunks(gen(), original)]

    # Fast pass-through: matching compact/spaced model & no nested "response" -> 0 json.loads.
    passthrough_chunks = [
        b'data: {"id":"1","model":"my-alias","choices":[{"delta":{"content":"hi"}}]}\n\n',
        b'data: {"id":"2","model": "my-alias","choices":[{"delta":{"content":"ok"}}]}\n\n',
        b'data: {"type":"response.output_text.delta","delta":"hello"}\n\n',
        b'data: [DONE]\n\n',
    ]
    out = asyncio.run(run(passthrough_chunks, "my-alias"))
    assert out == passthrough_chunks
    assert loads_count == 0

    # Mismatched model and nested "response" must still rewrite and compact.
    rewrite_chunks = [
        b'data: {"id":"1","model":"backend-model","choices":[]}\n\n',
        b'data: {"type": "response.created", "response": {"id": "r1", "model": "backend-model"}}\n\n',
        b'data: {"type": "response.completed", "response": {"id": "r1", "model": "my-alias"}}\n\n',
    ]
    out2 = asyncio.run(run(rewrite_chunks, "my-alias"))
    assert b'"model":"my-alias"' in out2[0]
    assert b'"model":"my-alias"' in out2[1]
    assert b'"model":"my-alias"' in out2[2]
    assert loads_count == 3


def test_context_budget_lazy_prompt_tokens(monkeypatch):
    est_calls = 0

    def counted_est(payload):
        nonlocal est_calls
        est_calls += 1
        return context_budget.HUGE_PROMPT_TOKENS + 1

    monkeypatch.setattr(router, "estimate_prompt_tokens", counted_est)
    monkeypatch.setattr(context_budget, "channel_input_budget", lambda _ch: 0)

    class OkProvider:
        async def chat_completions(self, payload, info):
            return "json", {"choices": [{"message": {"content": "ok"}}]}

    # Normal 200 response never computes prompt_tokens.
    kind, _ = asyncio.run(
        context_budget.dispatch_with_context_policy(
            OkProvider(), "workbuddy", {"model": "glm-5.2", "messages": [{"role": "user", "content": "hi"}]}, {}
        )
    )
    assert kind == "json"
    assert est_calls == 0

    # 429 and explicit context-code errors short-circuit before calling lazy prompt_tokens.
    lazy = context_budget._lazy_prompt_tokens({"messages": []})
    assert context_budget.is_context_rejection(429, {"error": {"message": "rate limit"}}, prompt_tokens=lazy) is False
    assert context_budget.is_context_rejection(400, {"error": {"code": "context_length_exceeded"}}, prompt_tokens=lazy) is True
    assert est_calls == 0

    # Huge-body code (11133) and 502 HTML evaluate lazy prompt_tokens once and cache the result.
    assert context_budget.is_context_rejection(400, {"code": 11133}, prompt_tokens=lazy) is True
    assert context_budget.is_context_rejection(502, "<html>Bad Gateway</html>", prompt_tokens=lazy) is True
    assert est_calls == 1

    # Direct int argument stays backwards-compatible.
    assert context_budget.is_context_rejection(400, {"code": 11133}, prompt_tokens=10) is False
    assert context_budget.is_context_rejection(400, {"code": 11133}, prompt_tokens=context_budget.HUGE_PROMPT_TOKENS) is True


def test_workbuddy_outbound_cow_non_mutation_and_case_insensitive_sanitize():
    original_messages = [
        {"role": "system", "content": "You are Claude Code. x-ANTHROPIC-bIlLiNg-HeAdEr: cc_entrypoint=cli;"},
        {"role": "user", "content": [{"type": "text", "text": "Powered By DEEPSEEK   HaRnEsS."}]},
        {
            "role": "assistant",
            "content": "clean text",
            "reasoning": "thought with Anthropic inside",
            "tool_calls": [
                {"id": "call_ok", "type": "function", "function": {"name": "f", "arguments": '{"msg":"11128"}'}},
                {"id": "call_orphan", "type": "function", "function": {"name": "g", "arguments": "{}"}},
            ],
        },
        {"role": "tool", "tool_call_id": "call_ok", "content": "tool out"},
        {"role": "tool", "tool_call_id": "call_dangling", "content": "orphan out"},
    ]
    snapshot = copy.deepcopy(original_messages)
    body = {
        "model": "deepseek-v4.1-flash",
        "reasoning_effort": "high",
        "messages": original_messages,
    }

    prepared = workbuddy_outbound.prepare(body)

    # Caller's original nested structures must be completely untouched.
    assert original_messages == snapshot
    assert prepared["messages"] is not original_messages

    # Sanitization, reasoning backfill, and orphan-tool cleanup all took effect.
    assert "Claude Code" not in prepared["messages"][0]["content"]
    assert "billing-header" not in prepared["messages"][0]["content"].lower()
    assert "the AI assistant" in prepared["messages"][1]["content"][0]["text"]
    assert prepared["messages"][2]["reasoning_content"] == "thought with the provider inside"
    assert len(prepared["messages"][2]["tool_calls"]) == 1
    assert "11-128" in prepared["messages"][2]["tool_calls"][0]["function"]["arguments"]
    assert all(m.get("tool_call_id") != "call_dangling" for m in prepared["messages"])

    # Case-insensitive & Unicode case-folding equivalence against regexes directly.
    cases = [
        "X-ANTHROPIC-BILLING-HEADER: foo=1; keep",
        "x-AnThRoPiC-bIlLiNg-HeAdEr: bar\nnext",
        "YOU ARE DEEPSEEK HARNESS.",
        "I am DeepSeek\tHARNESS",
        "This is deepseek harness",
        "The DeepSeek Harness model is fast.",  # innocent mention: untouched
        "you are deep\u017fee\u212a harne\u017f\u017f",  # Unicode ſ / K case-folding
        "plain clean prompt without any markers",
    ]
    for sample in cases:
        expected_marked = (
            any(n in sample for n in workbuddy_outbound._NEEDLES)
            or workbuddy_outbound._HEADER_RE.search(sample) is not None
            or workbuddy_outbound._DS_IDENTITY_RE.search(sample) is not None
        )
        assert workbuddy_outbound._looks_marked(sample) is expected_marked


# ============================================================================
# 4. SSE decoding, _ChatStreamObserver, Responses bridge, FailureLogMiddleware
# ============================================================================


def _reference_decode_sse(chunks: list[bytes]) -> list[bytes]:
    buf = b""
    data_lines: list[bytes] = []
    events: list[bytes] = []

    def take_line(final: bool = False):
        nonlocal buf
        for i, v in enumerate(buf):
            if v == 0x0A:
                line = buf[:i]
                buf = buf[i + 1:]
                return line[:-1] if line.endswith(b"\r") else line
            if v == 0x0D:
                if i + 1 == len(buf) and not final:
                    return None
                end = i + 2 if buf[i + 1:i + 2] == b"\n" else i + 1
                line = buf[:i]
                buf = buf[end:]
                return line
        if final and buf:
            line = buf
            buf = b""
            return line
        return None

    def consume(line: bytes):
        nonlocal data_lines
        if not line:
            if not data_lines:
                return None
            ev = b"\n".join(data_lines)
            data_lines = []
            return ev
        if not line.startswith(b"data:"):
            return None
        d = line[5:]
        if d.startswith(b" "):
            d = d[1:]
        data_lines.append(d)
        return None

    for ch in chunks:
        buf += ch
        while True:
            ln = take_line()
            if ln is None:
                break
            ev = consume(ln)
            if ev is not None:
                events.append(ev)
    while True:
        ln = take_line(final=True)
        if ln is None:
            break
        ev = consume(ln)
        if ev is not None:
            events.append(ev)
    if data_lines:
        events.append(b"\n".join(data_lines))
    return events


def test_sse_decoder_and_responses_iter_cr_lf_split_and_size_limits():
    payload = (
        b": comment line\n"
        b"event: message\r\n"
        b"data: line1\r\n"
        b"data:line2\r\n"
        b"\r\n"
        b"data:  leading-space\r"
        b"\r"
        b"data: pure-lf\n\n"
        b"data: trailing-no-newline"
    )
    for step in (1, 2, 3, 7, 19, len(payload)):
        chunks = [payload[i:i + step] for i in range(0, len(payload), step)]
        expected = _reference_decode_sse(chunks)

        dec = proxy._SSEEventDecoder()
        got_proxy: list[bytes] = []
        for ch in chunks:
            got_proxy.extend(dec.feed(ch))
        got_proxy.extend(dec.finish())
        assert dec.parser_error is None
        assert got_proxy == expected

        async def collect_responses():
            async def gen():
                for ch in chunks:
                    yield ch

            return [ev.encode("utf-8") async for ev in responses._iter_chat_sse_data(gen())]

        assert asyncio.run(collect_responses()) == expected

    # Explicit split CRLF across chunk boundary (`\r` at end of chunk 1, `\n` at start of chunk 2).
    split_chunks = [b"data: hello\r", b"\n\r", b"\ndata: world\r"]
    expected_split = _reference_decode_sse(split_chunks)
    dec = proxy._SSEEventDecoder()
    got = dec.feed(split_chunks[0]) + dec.feed(split_chunks[1]) + dec.feed(split_chunks[2]) + dec.finish()
    assert got == expected_split == [b"hello", b"world"]

    # 8 MiB line & event limits still trigger errors cleanly.
    dec_line = proxy._SSEEventDecoder()
    dec_line.feed(b"a" * (proxy._MAX_SSE_EVENT_BYTES + 1))
    assert dec_line.parser_error is not None

    dec_ev = proxy._SSEEventDecoder()
    half = b"data: " + (b"x" * (proxy._MAX_SSE_EVENT_BYTES // 2 + 10)) + b"\n"
    dec_ev.feed(half)
    assert dec_ev.parser_error is None
    dec_ev.feed(half)
    assert dec_ev.parser_error is not None


def test_chat_stream_observer_mutation_flag_tool_args_and_bounded_content():
    # Clean chunk -> last_event_mutated is False; normalized empty finish_reason/tool fields -> True.
    obs = proxy._ChatStreamObserver("glm-5.2", collect_full_content=False)
    clean = b'{"id":"1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"content":"hello"},"finish_reason":null}]}'
    assert obs.observe_event(clean) is not None
    assert obs.last_event_mutated is False

    dirty = b'{"id":"1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"","type":"","function":{"name":"","arguments":"{\\"a\\":"}}]},"finish_reason":""}]}'
    norm = obs.observe_event(dirty)
    assert norm is not None
    assert obs.last_event_mutated is True
    assert norm["choices"][0]["finish_reason"] is None
    assert "id" not in norm["choices"][0]["delta"]["tool_calls"][0]
    assert "type" not in norm["choices"][0]["delta"]["tool_calls"][0]
    assert "name" not in norm["choices"][0]["delta"]["tool_calls"][0]["function"]

    # Tool argument list accumulation validates complete JSON.
    obs_tool = proxy._ChatStreamObserver("glm-5.2", collect_full_content=True)
    for ev in (
        b'{"id":"1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"f","arguments":"{\\"x\\":"}}]},"finish_reason":null}]}',
        b'{"id":"1","object":"chat.completion.chunk","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"function":{"arguments":"1}"}}]},"finish_reason":"tool_calls"}]}',
        b"[DONE]",
    ):
        obs_tool.observe_event(ev)
    assert obs_tool.eof_error() is None

    # Bounded content: >300 chars of leading whitespace must NOT hide a short audit block.
    obs_ws = proxy._ChatStreamObserver("glm-5.2", collect_full_content=False)
    obs_ws.observe_event(
        json.dumps({"id": "1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": " " * 350}, "finish_reason": None}]}).encode()
    )
    obs_ws.observe_event(
        json.dumps({"id": "1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": "Sorry, I cannot assist with that."}, "finish_reason": "stop"}]}).encode()
    )
    assert obs_ws.content_truncated is False
    assert "Sorry, I cannot assist with that." in "".join(obs_ws.content_parts)

    # Bounded content: >240 collapsed chars clears content_parts and sets content_truncated=True.
    obs_big = proxy._ChatStreamObserver("glm-5.2", collect_full_content=False)
    for _ in range(20):
        obs_big.observe_event(
            json.dumps({"id": "1", "object": "chat.completion.chunk", "choices": [{"index": 0, "delta": {"content": "word " * 10}, "finish_reason": None}]}).encode()
        )
    assert obs_big.content_truncated is True
    assert obs_big.content_parts == []


def test_responses_stream_materialization_and_reasoning_dedup():
    chunks = [
        {"id": "c1", "choices": [{"index": 0, "delta": {"reasoning_content": "step 1 "}, "finish_reason": None}]},
        {"id": "c1", "choices": [{"index": 0, "delta": {"reasoning_content": "step 2"}, "finish_reason": None}]},
        # Duplicate content matching accumulated reasoning must be suppressed.
        {"id": "c1", "choices": [{"index": 0, "delta": {"content": "step 1 step 2"}, "finish_reason": None}]},
        {"id": "c1", "choices": [{"index": 0, "delta": {"content": "final "}, "finish_reason": None}]},
        {"id": "c1", "choices": [{"index": 0, "delta": {"content": "answer"}, "finish_reason": None}]},
        {"id": "c1", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "id": "call_1", "type": "function", "function": {"name": "calc", "arguments": '{"k":'}}]}, "finish_reason": None}]},
        {"id": "c1", "choices": [{"index": 0, "delta": {"tool_calls": [{"index": 0, "function": {"arguments": "42}"}}]}, "finish_reason": "tool_calls"}]},
    ]

    async def run():
        async def data_stream():
            for obj in chunks:
                yield json.dumps(obj)
            yield "[DONE]"

        out = []
        async for raw in responses._chat_stream_to_responses_stream(data_stream(), "glm-5.2", {"model": "glm-5.2"}):
            for line in raw.splitlines():
                if line.startswith("data: "):
                    out.append(json.loads(line[6:]))
        return out

    events = asyncio.run(run())
    completed = [e for e in events if e.get("type") == "response.completed"]
    assert len(completed) == 1
    output = completed[0]["response"]["output"]
    assert output[0]["type"] == "reasoning"
    assert output[0]["summary"] == [{"type": "summary_text", "text": "step 1 step 2"}]
    assert output[1]["type"] == "message"
    assert output[1]["content"][0]["text"] == "final answer"
    assert output[2]["type"] == "function_call"
    assert output[2]["arguments"] == '{"k":42}'


def test_failure_log_middleware_prefilter_skips_clean_sse_and_catches_split_errors(isolated_db, monkeypatch):
    logged: list[dict] = []
    monkeypatch.setattr(db, "record_request", lambda row: logged.append(row))

    orig_loads = json.loads
    loads_calls = 0

    def counted_loads(*args, **kwargs):
        nonlocal loads_calls
        loads_calls += 1
        return orig_loads(*args, **kwargs)

    monkeypatch.setattr(request_logging.json, "loads", counted_loads)

    async def run_middleware(chunks: list[bytes]):
        async def app(scope, receive, send):
            request_logging.bind_request({"id": 1, "name": "k", "default_channel": "workbuddy"}, {"model": "m", "stream": True})
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"text/event-stream; charset=utf-8")],
            })
            for idx, body in enumerate(chunks):
                await send({
                    "type": "http.response.body",
                    "body": body,
                    "more_body": idx < len(chunks) - 1,
                })

        mw = request_logging.FailureLogMiddleware(app)
        scope = {"type": "http", "method": "POST", "path": "/v1/chat/completions", "headers": []}
        sent = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            sent.append(msg)

        await mw(scope, receive, send)
        return sent

    # 1. Clean 200 OK SSE stream: zero json.loads calls, zero failure logs.
    clean_chunks = [
        b'data: {"id":"1","choices":[{"delta":{"content":"hello"}}]}\n\n',
        b'data: {"id":"1","choices":[{"delta":{"content":"world"}}]}\n\n',
        b"data: [DONE]\n\n",
    ]
    asyncio.run(run_middleware(clean_chunks))
    assert loads_calls == 0
    assert logged == []

    # 2. Error frame split mid-keyword across chunks (`"err` + `or"`) is still caught & logged.
    split_error_chunks = [
        b'data: {"id":"1","choices":[{"delta":{"content":"ok"}}]}\n\n',
        b'data: {"err',
        b'or":{"message":"split boom"}}\n\n',
    ]
    asyncio.run(run_middleware(split_error_chunks))
    assert loads_calls == 1
    assert len(logged) == 1
    assert "split boom" in logged[0]["error_msg"]

    # 3. Responses API `response.failed` frame is also caught & logged.
    logged.clear()
    loads_calls = 0
    failed_chunks = [
        b'data: {"type":"response.failed","response":{"status":"failed","error":{"message":"resp fail"}}}\n\n',
    ]
    asyncio.run(run_middleware(failed_chunks))
    assert loads_calls == 1
    assert len(logged) == 1
    assert "resp fail" in logged[0]["error_msg"]


def test_log_retention_defaults_and_max_rows_pruning(isolated_db, monkeypatch):
    monkeypatch.delenv("CB_GATEWAY_LOG_RETENTION_DAYS", raising=False)
    monkeypatch.delenv("CB_GATEWAY_LOG_MAX_ROWS", raising=False)
    assert db._log_retention_days() == 30
    assert db._log_max_rows() == 10000

    # Invalid env values fall back safely; 0 disables row cap.
    monkeypatch.setenv("CB_GATEWAY_LOG_RETENTION_DAYS", "bad")
    monkeypatch.setenv("CB_GATEWAY_LOG_MAX_ROWS", "bad")
    assert db._log_retention_days() == 30
    assert db._log_max_rows() == 10000
    monkeypatch.setenv("CB_GATEWAY_LOG_MAX_ROWS", "0")
    assert db._log_max_rows() == 0

    aid = db.add_account({
        "uid": "u-log-cap",
        "email": "logcap@example.com",
        "access_token": "tok",
        "refresh_token": "ref",
        "provider": "workbuddy",
        "status": "active",
    })
    kid = db.add_api_key("sk-log-cap-0001", "log-cap-key")

    # Online trimming with small cap via record_request & add_log preserves account/key totals.
    monkeypatch.setenv("CB_GATEWAY_LOG_MAX_ROWS", "5")
    for i in range(8):
        db.record_request({
            "api_key_id": kid,
            "api_key_name": "log-cap-key",
            "account_id": aid,
            "account_name": "acc",
            "model": f"m-{i}",
            "total_tokens": 10,
            "credit": 1.0,
            "status_code": 200,
            "finish_reason": "stop",
            "duration_ms": 12,
        })
    rows = db.list_logs(limit=20)
    assert len(rows) == 5
    assert [r["model"] for r in rows] == ["m-7", "m-6", "m-5", "m-4", "m-3"]
    # Cumulative account/key counters remain untouched by log pruning.
    assert db.get_account(aid)["total_requests"] == 8
    assert db.get_account(aid)["total_tokens"] == 80
    assert db.get_api_key_by_key("sk-log-cap-0001")["total_requests"] == 8

    # add_log also trims online.
    db.add_log({"model": "m-add", "status_code": 200})
    rows = db.list_logs(limit=20)
    assert len(rows) == 5
    assert rows[0]["model"] == "m-add"

    # Age-based + row-based prune_logs and startup init_db enforcement.
    old_ts = int(time.time()) - 31 * 86400
    with db.get_conn() as conn:
        conn.execute("UPDATE logs SET created_at = ? WHERE id = ?", (old_ts, rows[-1]["id"]))
        conn.commit()
    removed = db.prune_logs(retention_days=30, max_rows=3)
    assert removed == 2  # 1 expired (>30d) + 1 excess to reach 3 rows
    assert len(db.list_logs(limit=20)) == 3

    # Amortized trimming for larger caps (> 200) triggers every 100 writes.
    monkeypatch.setenv("CB_GATEWAY_LOG_MAX_ROWS", "250")
    db.invalidate_cache()
    for i in range(310):
        db.add_log({"model": f"bulk-{i}", "status_code": 200})
    with db.get_conn() as conn:
        count_after_bulk = conn.execute("SELECT COUNT(*) FROM logs").fetchone()[0]
    assert 250 <= count_after_bulk < 350
    removed_exact = db.prune_logs()
    assert removed_exact == count_after_bulk - 250
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM logs").fetchone()[0] == 250

    # Startup init_db enforces cap on pre-existing excess rows.
    monkeypatch.setenv("CB_GATEWAY_LOG_MAX_ROWS", "120")
    db.init_db()
    with db.get_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM logs").fetchone()[0] == 120
