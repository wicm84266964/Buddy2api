"""Shared provider failure policy, exercised without upstream connections."""

import asyncio
import json
from types import SimpleNamespace

import pytest

import auth_manager
import router


_DONE = b"data: [DONE]\n\n"


def _sse(frame):
    return b"data: " + json.dumps(frame).encode() + b"\n\n"


def _delta(**fields):
    return _sse({"model": "backend", "choices": [{"index": 0, "delta": fields}]})


@pytest.fixture
def route(monkeypatch):
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "1")
    calls, closed, dispatched = [], [], []
    monkeypatch.setattr(auth_manager, "note_dispatched_account", lambda account: dispatched.append(account["id"]))

    async def run(*outcomes):
        queue = []
        providers = {}

        def provider(channel, account_id, outcome):
            async def chat(payload, info):
                def check_pin():
                    pinned = auth_manager.pinned_for(channel)
                    if router._cross_channel_failover_enabled():
                        assert pinned["id"] == account_id
                    else:
                        assert pinned is None

                check_pin()
                calls.append(account_id)
                if outcome[0] != "stream":
                    return outcome

                async def chunks():
                    try:
                        for chunk in outcome[1]:
                            check_pin()
                            if isinstance(chunk, Exception):
                                raise chunk
                            yield chunk
                    finally:
                        check_pin()
                        closed.append(account_id)

                return "stream", chunks()

            return SimpleNamespace(translate_model=lambda model: "backend", list_models=lambda: [],
                                   chat_completions=chat)

        for account_id, outcome in enumerate(outcomes, 1):
            channel = f"stub-{account_id}"
            queue.append((channel, {"provider": channel, "id": account_id}))
            providers[channel] = provider(channel, account_id, outcome)
        monkeypatch.setattr(router.providers, "get_provider", providers.get)
        result = await router._walk_account_queue("alias", {"messages": []}, None, queue)
        if result[0] == "stream":
            result = "stream", [chunk async for chunk in result[1]]
        return result

    return run, calls, closed, dispatched


@pytest.mark.parametrize("status,fields,expected", [
    (400, {"type": "server_error"}, (400, False)),
    (422, {"type": "upstream_error"}, (422, False)),
    (503, {"code": "invalid_parameter", "type": "server_error"}, (503, False)),
    (503, {"code": "invalid_request_error"}, (503, False)),
    (503, {"type": "invalid_request_error"}, (503, True)),
    (429, {"type": "invalid_request_error"}, (429, True)),
    (402, {}, (402, True)),
    (400, {"code": "upstream_error", "type": "invalid_request_error"}, (400, False)),
    (400, {"code": "insufficient_quota", "type": "invalid_request_error"}, (400, True)),
    (400, {"code": "insufficient_balance"}, (400, True)),
    (400, {"code": "invalid_api_key"}, (400, False)),
    (401, {}, (401, True)),
    (403, {"type": "upstream_error"}, (403, True)),
    (429, {}, (429, True)),
    (500, {}, (500, True)),
    (502, {}, (502, True)),
    (503, {}, (503, True)),
    (504, {}, (504, True)),
    (None, {"code": "upstream_timeout"}, (504, True)),
    (None, {"code": "timeout"}, (504, True)),
    (None, {"code": "channel_unavailable"}, (503, True)),
    (None, {"type": "permission_error"}, (403, True)),
    (None, {"status": "422", "type": "server_error"}, (422, False)),
    (None, {"code": "503"}, (503, True)),
    (None, {"code": "invalid_image_custom"}, (400, False)),
    (None, {"type": "invalid_prompt"}, (400, False)),
    (None, {"code": "unsupported_parameter"}, (400, False)),
    (None, {"code": "context_length_exceeded"}, (400, False)),
    (503, {"code": "context_length_exceeded"}, (503, False)),
    (503, {"code": "local_rate_limit"}, (429, True)),
])
def test_classify_error(status, fields, expected):
    assert router._classify_error(status, {"error": fields}) == expected


@pytest.mark.parametrize("envelope", ["error", "json"])
@pytest.mark.parametrize("status", [400, 401, 403, 429, 503])
def test_nonstream_failure_matrix(route, status, envelope):
    run, calls, _, dispatched = route
    detail = {"error": {"status": status, "message": "upstream detail", "type": "server_error"}}
    failure = ("error", (status, detail)) if envelope == "error" else ("json", detail)
    success = ("json", {"model": "backend", "choices": []})
    result = asyncio.run(run(failure, success))
    if status == 400:
        assert result == ("error", (400, detail))
        assert calls == [1]
        assert dispatched == []
    else:
        assert result == ("json", {"model": "alias", "choices": []})
        assert calls == [1, 2]
        assert dispatched == [2]


@pytest.mark.parametrize("status", [400, 503])
@pytest.mark.parametrize("prelude", [(), (b": ping\n\n", _delta(role="assistant"), _sse({"choices": []}))])
@pytest.mark.parametrize("split_done", [False, True])
def test_first_sse_error(route, status, prelude, split_done):
    run, calls, closed, dispatched = route
    detail = {"error": {"status": status, "type": "server_error", "message": "upstream detail"}}
    error_chunks = [_sse(detail), _DONE] if split_done else [_sse(detail) + _DONE]
    result = asyncio.run(run(
        ("stream", [*prelude, *error_chunks]),
        ("stream", [_delta(content="fallback"), _DONE]),
    ))
    assert result[0] == "stream"
    assert result[1][-1] == _DONE
    if status == 400:
        assert result[1] == [_sse(detail), _DONE]
        assert calls == closed == [1]
        assert dispatched == []
    else:
        assert b"fallback" in result[1][0]
        assert b"upstream detail" not in b"".join(result[1])
        assert calls == closed == [1, 2]
        assert dispatched == [2]


@pytest.mark.parametrize("wire", ["error", "json", "sse"])
@pytest.mark.parametrize("explicit", [True, False])
def test_503_only_generic_type_can_fail_over(route, wire, explicit):
    run, calls, closed, dispatched = route
    fields = {"status": 503, "type": "invalid_request_error", "message": "rejected"}
    if explicit:
        fields["code"] = "invalid_parameter"
    detail = {"error": fields}
    if wire == "sse":
        failure = ("stream", [_sse(detail), _DONE])
    elif wire == "json":
        failure = ("json", detail)
    else:
        failure = ("error", (503, detail))
    result = asyncio.run(run(failure, ("json", {"model": "backend", "choices": []})))
    assert closed == ([1] if wire == "sse" else [])
    if explicit:
        assert calls == [1] and dispatched == []
        assert result == (("stream", [_sse(detail), _DONE]) if wire == "sse" else ("error", (503, detail)))
    else:
        assert calls == [1, 2] and dispatched == [2]
        assert result == ("json", {"model": "alias", "choices": []})


@pytest.mark.parametrize("status,code,expected_status", [
    (502, "upstream_error", 502), (504, "upstream_timeout", 504),
    (None, "local_rate_limit", 429), (None, "channel_unavailable", 503),
])
def test_exhausted_sse_keeps_status_and_detail(route, status, code, expected_status):
    run, calls, closed, _ = route
    detail = {"error": {"status": status, "code": code, "message": "last upstream error", "extra": "keep"}}
    result = asyncio.run(run(("stream", []), ("stream", [_sse(detail), _DONE])))
    assert result == ("error", (expected_status, detail))
    assert calls == closed == [1, 2]


@pytest.mark.parametrize("prelude", [[], [_DONE], [_delta(role="assistant"), _DONE]])
def test_empty_stream_falls_through(route, prelude):
    run, calls, closed, dispatched = route
    result = asyncio.run(run(("stream", prelude), ("stream", [_delta(content="fallback"), _DONE])))
    assert result[0] == "stream"
    assert b"fallback" in result[1][0]
    assert result[1][-1] == _DONE
    assert calls == closed == [1, 2]
    assert dispatched == [2]


def test_prelude_peek_is_bounded(route):
    run, calls, closed, dispatched = route
    prelude = [b": ping\n\n"] * router._STREAM_PEEK_CHUNKS
    result = asyncio.run(run(("stream", [*prelude, AssertionError("peek exceeded its limit")])))
    assert result[0] == "error"
    assert result[1][0] == 503
    assert result[1][1]["error"]["code"] == "upstream_error"
    assert calls == closed == [1]
    assert dispatched == []


def test_failover_off_does_not_move_to_second_hop(route, monkeypatch):
    run, calls, closed, dispatched = route
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "0")
    result = asyncio.run(run(("stream", []), ("stream", [_delta(content="forbidden"), _DONE])))
    assert result[0] == "error"
    assert result[1][0] == 503
    assert calls == closed == [1]
    assert dispatched == []


def test_status_metadata_is_not_an_error_frame(route):
    run, calls, closed, dispatched = route
    metadata = _sse({"type": "ping", "status": 503, "code": "upstream_error"})
    result = asyncio.run(run(("stream", [metadata, _delta(content="same hop"), _DONE]), ("stream", [])))
    assert result[0] == "stream"
    assert json.loads(result[1][0][5:]) == json.loads(metadata[5:])
    assert b"same hop" in result[1][1]
    assert result[1][-1] == _DONE
    assert calls == closed == dispatched == [1]


def test_explicit_error_event_is_classified(route):
    run, calls, closed, _ = route
    detail = {"status": 422, "message": "invalid prompt", "code": "invalid_prompt"}
    result = asyncio.run(run(("stream", [b"event: error\n" + _sse(detail) + _DONE]), ("stream", [])))
    assert result[0] == "stream"
    assert json.loads(result[1][0][5:]) == {"error": detail}
    assert result[1][-1] == _DONE
    assert calls == closed == [1]


@pytest.mark.parametrize("fields", [
    {"content": "partial"}, {"reasoning_content": "partial"},
    {"tool_calls": [{"index": 0, "function": {"name": "partial"}}]},
    {"tool_calls": [{"index": 0, "function": {"arguments": "partial"}}]},
    {"function_call": {"name": "partial"}},
])
@pytest.mark.parametrize("same_chunk", [True, False])
def test_partial_output_never_calls_second_hop(route, fields, same_chunk):
    run, calls, closed, dispatched = route
    output = _delta(**fields)
    error = _sse({"error": {"status": 503, "message": "failed after output"}})
    chunks = [output + error] if same_chunk else [output, error]
    result = asyncio.run(run(("stream", [*chunks, _DONE]), ("stream", [_delta(content="forbidden"), _DONE])))
    assert result[0] == "stream"
    assert result[1][-1] == _DONE
    body = b"".join(result[1])
    assert body.count(b"partial") == 1
    assert body.index(b"partial") < body.index(b"failed after output")
    assert b"forbidden" not in body
    assert calls == closed == dispatched == [1]


def test_fragmented_sse_output_commits_before_error(route):
    run, calls, _, dispatched = route
    output = _delta(content="中文")
    # A network read can split the JSON line, including inside a UTF-8 scalar.
    output = output.replace(b"\\u4e2d\\u6587", "中文".encode())
    cut = output.index("中".encode()) + 1
    error = _sse({"error": {"status": 503, "message": "failed after output"}})
    result = asyncio.run(run(("stream", [output[:cut], output[cut:] + error, _DONE]), ("stream", [])))
    assert result[0] == "stream"
    assert "中文".encode() in b"".join(result[1])
    assert b"failed after output" in b"".join(result[1])
    assert calls == dispatched == [1]


@pytest.mark.parametrize("fields", [
    {"tool_calls": [{"index": 0}]},
    {"tool_calls": [{"index": 0, "type": "function", "function": {"name": "", "arguments": ""}}]},
    {"function_call": {"name": "", "arguments": ""}},
])
def test_empty_tool_placeholder_does_not_commit(route, fields):
    run, calls, closed, dispatched = route
    error = _sse({"error": {"status": 503, "message": "retry"}})
    result = asyncio.run(run(
        ("stream", [_delta(**fields) + error, _DONE]),
        ("stream", [_delta(content="fallback"), _DONE]),
    ))
    assert result[0] == "stream" and b"fallback" in result[1][0]
    assert calls == closed == [1, 2]
    assert dispatched == [2]


@pytest.mark.parametrize("eol", [b"\n", b"\r\n", b"\r"])
@pytest.mark.parametrize("fragmented", [False, True])
def test_multiline_sse_output_commits_before_error(route, eol, fragmented):
    run, calls, closed, dispatched = route
    output = eol.join([b'data: {"choices": [', b": keepalive", b'data: {"delta": {"content": "partial"}}]}', b"", b""])
    error = _sse({"error": {"status": 503, "message": "late error"}})
    cut = output.index(eol) + 1
    chunks = [output[:cut], output[cut:] + error] if fragmented else [output + error]
    result = asyncio.run(run(("stream", [*chunks, _DONE]), ("stream", [])))
    assert result[0] == "stream"
    body = b"".join(result[1])
    assert body.count(b"partial") == 1 and body.index(b"partial") < body.index(b"late error")
    assert calls == closed == dispatched == [1]


def test_multiline_named_sse_error_replayed_as_complete_json(route):
    run, calls, closed, dispatched = route
    error = b'event: error\r\ndata: {"status": 503,\r\ndata: "code": "invalid_prompt"}\r\n\r\n'
    result = asyncio.run(run(("stream", [error, _DONE]), ("stream", [])))
    assert result[0] == "stream" and result[1][-1] == _DONE
    assert json.loads(result[1][0][5:]) == {"error": {"status": 503, "code": "invalid_prompt"}}
    assert calls == closed == [1] and dispatched == []
