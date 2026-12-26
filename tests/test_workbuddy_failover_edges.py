import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

import auth_manager
import proxy
import router


DONE = b"data: [DONE]\n\n"


def _sse(frame):
    return b"data: " + json.dumps(frame).encode() + b"\n\n"


def _delta(finish_reason=None, **fields):
    return {"choices": [{"index": 0, "delta": fields, "finish_reason": finish_reason}]}


@pytest.fixture(params=[False, True], ids=["provider-pool", "router-pinned"])
def workbuddy(monkeypatch, request):
    accounts = [{"id": i, "provider": "workbuddy"} for i in (1, 2)]
    attempts, successes, failures, logs = [], [], [], []
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", str(int(request.param)))
    monkeypatch.setenv("CB_PRETRIM_CHANNELS", "workbuddy=0")
    monkeypatch.setattr(proxy, "MAX_ACCOUNT_FAILOVER", 0)
    monkeypatch.setattr(proxy, "TOOL_STALL_RETRY", False)
    monkeypatch.setattr(proxy, "_log_request", lambda *a, **kw: logs.append((a[1]["id"], a[8], a[9])))
    monkeypatch.setattr(auth_manager, "backend_url", lambda account: "https://workbuddy.invalid")
    monkeypatch.setattr(auth_manager, "request_timeout", lambda default: default)
    monkeypatch.setattr(auth_manager, "mark_account_success", successes.append)
    monkeypatch.setattr(auth_manager, "mark_account_failure", lambda aid, status, **kw: failures.append((aid, status)))
    monkeypatch.setattr(router, "account_queue", lambda *a: [("workbuddy", account) for account in accounts])

    async def pick(exclude, provider):
        pinned = auth_manager.pinned_for(provider)
        return next((a for a in ([pinned] if pinned else accounts) if a["id"] not in exclude), None)

    async def headers(account):
        return {"X-Test-Account": str(account["id"])}

    async def no_delay(attempt):
        pass

    monkeypatch.setattr(auth_manager, "pick_account_with_fallback", pick)
    monkeypatch.setattr(auth_manager, "get_valid_headers", headers)
    monkeypatch.setattr(proxy, "_retry_delay", no_delay)

    def run(first, *, stream):
        def upstream(req):
            assert req.url.path == "/v2/chat/completions"
            aid = int(req.headers["X-Test-Account"])
            attempts.append(aid)
            return first if aid == 1 else httpx.Response(200, content=_sse(_delta("stop", content="fallback")) + DONE)

        client = httpx.AsyncClient
        monkeypatch.setattr(proxy.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(upstream), **kw))

        async def dispatch():
            payload = {"model": "auto", "stream": stream, "messages": [{"role": "user", "content": "ping"}]}
            kind, result = await router.chat_after_name("auto", payload, {})
            if kind == "stream":
                result = b"".join([chunk async for chunk in result])
                assert result.endswith(DONE) and result.count(DONE) == 1
            return kind, result

        return asyncio.run(dispatch())

    return run, attempts, successes, failures, logs


@pytest.mark.parametrize("prefix", [
    _sse({**_delta(role="assistant"), "id": "failed-hop"}),
    _sse({"choices": [], "usage": {"prompt_tokens": 138}, "id": "failed-hop"}),
], ids=["role", "usage"])
def test_pre_output_metadata_is_discarded_on_failover(workbuddy, prefix):
    run, attempts, successes, failures, _ = workbuddy
    first = httpx.Response(200, content=prefix * 32 + _sse({"error": {"status": 503, "message": "busy"}}) + DONE)
    kind, result = run(first, stream=True)
    assert attempts == [1, 2] and successes == [2] and failures == [(1, 503)]
    assert kind == "stream" and b"fallback" in result
    assert b"failed-hop" not in result and b"busy" not in result


def test_successful_prelude_is_bounded_and_replayed_in_order(workbuddy):
    run, attempts, successes, failures, _ = workbuddy
    role = _sse({**_delta(role="assistant"), "id": "initial-role"})
    oversized = _sse({"choices": [], "id": "oversized" + "x" * (1024 * 1024)})
    usage = _sse({"choices": [], "usage": {"prompt_tokens": 2}})
    first = httpx.Response(200, content=role + oversized + usage * 32 + _sse(_delta("stop", content="answer")) + DONE)
    kind, result = run(first, stream=True)
    assert kind == "stream" and attempts == successes == [1] and failures == []
    assert 0 < result.count(b'"usage"') < 32 and b"oversized" not in result
    assert result.index(b"initial-role") < result.index(b'"usage"') < result.index(b"answer")


@pytest.mark.parametrize("stream", [False, True], ids=["json", "sse"])
@pytest.mark.parametrize("http, fields, expected, retry", [
    (402, {"type": "invalid_request_error"}, 402, True),
    (401, {"type": "invalid_request_error"}, 401, True),
    (200, {"status": 402, "type": "invalid_request_error"}, 402, True),
    (200, {"code": "insufficient_quota", "type": "invalid_request_error"}, 429, True),
    (200, {"code": "insufficient_balance", "type": "invalid_request_error"}, 402, True),
    (400, {"code": "insufficient_quota", "type": "invalid_request_error"}, 400, True),
    (200, {"code": "invalid_prompt", "type": "rate_limit_error"}, 400, False),
    (502, {"code": "invalid_image_url"}, 502, False),
    (409, {}, 409, True),
    (425, {}, 425, True),
    (409, {"code": "invalid_prompt"}, 409, False),
    (425, {"code": "invalid_prompt"}, 425, False),
    (409, {"code": "invalid_image_url"}, 409, False),
    (425, {"code": "invalid_image_url"}, 425, False),
], ids=["http-402", "http-401", "in-band-402", "quota", "balance", "quota-http-400", "invalid-prompt", "invalid-image", "http-409", "http-425", "409-invalid-prompt", "425-invalid-prompt", "409-invalid-image", "425-invalid-image"])
def test_workbuddy_error_precedence(workbuddy, stream, http, fields, expected, retry):
    run, attempts, successes, failures, logs = workbuddy
    detail = {"error": {**fields, "message": "synthetic failure"}}
    first = httpx.Response(http, content=_sse(detail) + DONE) if http == 200 else httpx.Response(http, json=detail)
    kind, result = run(first, stream=stream)
    assert attempts == ([1, 2] if retry else [1])
    assert successes == ([2] if retry else [])
    assert failures == ([(1, expected)] if retry else [])
    assert logs[0][0] == 1 and logs[0][2] == expected
    if retry and stream:
        assert kind == "stream" and b"fallback" in result and b"synthetic failure" not in result
    elif retry:
        assert kind == "json" and result["choices"][0]["message"]["content"] == "fallback"
    elif stream:
        assert kind == "stream" and json.loads(result.splitlines()[0][6:])["error"]["status"] == expected
    else:
        assert kind == "error" and result == (expected, (detail if http == 200 else {
            "error": {"type": "upstream_error", **detail["error"]},
        }))


@pytest.mark.parametrize("status", [409, 425])
@pytest.mark.parametrize("api", ["chat", "responses"])
def test_non_workbuddy_status_does_not_rotate(monkeypatch, status, api):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "1")
    accounts = [{"id": i, "provider": "qoder"} for i in (1, 2)]
    monkeypatch.setattr(router, "account_queue", lambda *a: [("qoder", account) for account in accounts])
    attempts = []
    detail = {"error": {"message": "synthetic failure"}}

    async def chat(payload, info):
        attempts.append(auth_manager.pinned_for("qoder")["id"])
        return "error", (status, detail)

    provider = SimpleNamespace(translate_model=lambda model: model, list_models=lambda: [], chat_completions=chat)
    monkeypatch.setattr(router.providers, "get_provider", lambda channel: provider)
    if api == "chat":
        result = asyncio.run(router.chat_after_name("auto", {"messages": []}, {}))
    else:
        result = asyncio.run(router.responses_after_name("auto", {"input": "ping"}, {}))
    assert attempts == [1]
    assert result == ("error", (status, detail))


@pytest.mark.parametrize("fields", [
    {"content": "partial-text"},
    {"reasoning_content": "partial-reasoning"},
    {"tool_calls": [{"index": 0, "id": "call_partial", "function": {"name": "lookup", "arguments": "{}"}}]},
], ids=["text", "reasoning", "tool"])
def test_post_output_error_never_rotates_or_marks_success(workbuddy, fields):
    run, attempts, successes, failures, logs = workbuddy
    first = httpx.Response(200, content=(
        _sse(_delta(role="assistant")) + _sse(_delta(**fields))
        + _sse({"error": {"status": 503, "message": "late failure"}}) + DONE
    ))
    kind, result = run(first, stream=True)
    assert kind == "stream" and attempts == [1] and successes == []
    assert failures == [(1, 503)] and logs == [(1, "upstream_http", 503)]
    frames = [json.loads(line[6:]) for line in result.splitlines() if line.startswith(b"data: {")]
    assert frames[0]["choices"][0]["delta"] == {"role": "assistant"}
    assert frames[1]["choices"][0]["delta"] == fields
    assert frames[2]["error"]["message"] == "late failure"
    assert len(frames) == 3 and b"fallback" not in result


@pytest.mark.parametrize("emitted", [False, True], ids=["pre-output", "post-output"])
@pytest.mark.parametrize("statuses", [None, (503, 429), (429, 503)], ids=["bare", "inner-429", "inner-503"])
def test_model_throttle_respects_output_barrier(workbuddy, monkeypatch, emitted, statuses):
    run, attempts, successes, failures, _ = workbuddy
    limits = []
    monkeypatch.setattr(auth_manager, "mark_model_rate_limit", lambda *args: limits.append(args))
    envelope = {"code": 11140, "msg": "The model provider is rate-limiting requests."}
    if statuses is not None:
        outer, inner = statuses
        envelope.update(status=outer, error={"status": inner})
    body = _sse({**_delta(role="assistant"), "id": "first-hop"}) * 32
    if emitted:
        body += _sse(_delta(content="partial-output"))
    first = httpx.Response(200, content=body + _sse(envelope) + DONE, headers={"Retry-After": "90"})

    kind, result = run(first, stream=True)

    assert kind == "stream"
    if statuses is None:
        assert limits == [("workbuddy", 1, "auto", 90.0)] and failures == []
    else:
        assert limits == [] and failures == [(1, 429)]
    if emitted:
        assert attempts == [1] and successes == []
        assert b"partial-output" in result and b"fallback" not in result
        frames = [json.loads(line[6:]) for line in result.splitlines() if line.startswith(b"data: {")]
        assert frames[-1]["error"]["status"] == (statuses[1] if statuses else 429)
        assert frames[-1]["code"] == envelope["code"]
    else:
        assert attempts == [1, 2] and successes == [2]
        assert b"first-hop" not in result and b"fallback" in result
