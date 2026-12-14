import asyncio
import json

import httpx
import pytest

import auth_manager
import proxy
import responses
import router


@pytest.mark.parametrize("cross_channel", [True, False])
@pytest.mark.parametrize("streaming", [True, False])
@pytest.mark.parametrize("wire", ["http", "sse", "json", "message"])
@pytest.mark.parametrize("recovery", ["no-history", "still-too-long"])
def test_workbuddy_context_error_does_not_rotate(monkeypatch, cross_channel, streaming, wire, recovery):
    accounts = [
        {"id": 1, "provider": "workbuddy"},
        {"id": 2, "provider": "workbuddy"},
        {"id": 3, "provider": "workbuddy-i"},
    ]
    attempts = []
    detail = {"error": {"code": 11115, "message": "context length exceeded"}}
    monkeypatch.setenv("CB_PRETRIM_CHANNELS", "workbuddy=0,workbuddy-i=0")
    monkeypatch.setenv("BUDDY_CROSS_CHANNEL_FAILOVER", "1" if cross_channel else "0")
    monkeypatch.setattr(proxy, "build_backend_body", lambda payload: payload)
    monkeypatch.setattr(proxy, "TOOL_STALL_BUFFER_STREAM", False)
    monkeypatch.setattr(proxy, "_log_request", lambda *args, **kwargs: None)
    monkeypatch.setattr(auth_manager, "request_timeout", lambda default: default)
    monkeypatch.setattr(auth_manager, "backend_url", lambda account: "https://example.test")

    async def pick(exclude, provider):
        pinned = auth_manager.pinned_for(provider)
        candidates = [pinned] if pinned else accounts
        return next((a for a in candidates if a["provider"] == provider and a["id"] not in exclude
                     and not auth_manager.account_is_cooling_down(a["id"])), None)

    async def headers(account):
        return {"X-Test-Account": str(account["id"])}

    async def no_delay(attempt):
        pass

    def upstream(request):
        attempts.append((int(request.headers["X-Test-Account"]), len(json.loads(request.content)["messages"])))
        if wire == "message":
            return httpx.Response(200, json={"message": "maximum context length exceeded"})
        if wire == "json":
            return httpx.Response(200, json={"code": 11115, "msg": "rejected"})
        if wire == "http":
            return httpx.Response(400, json=detail)
        return httpx.Response(200, content=b"data: " + json.dumps(detail).encode() + b"\n\ndata: [DONE]\n\n")

    monkeypatch.setattr(auth_manager, "pick_account_with_fallback", pick)
    monkeypatch.setattr(auth_manager, "get_valid_headers", headers)
    monkeypatch.setattr(proxy, "_retry_delay", no_delay)
    client = httpx.AsyncClient
    monkeypatch.setattr(proxy.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(upstream), **kw))

    messages = [{"role": "user", "content": "latest"}]
    if recovery != "no-history":
        messages[:0] = [{"role": "user", "content": "old " * 500}, {"role": "assistant", "content": "answer"}]

    async def run():
        result = await router._walk_account_queue(
            "auto", {"model": "auto", "messages": messages, "stream": streaming}, {},
            [(a["provider"], a) for a in accounts],
        )
        if streaming:
            assert result[0] == "stream"
            chunks = [chunk async for chunk in result[1]]
            assert chunks[-1] == b"data: [DONE]\n\n"
            return json.loads(chunks[0].splitlines()[0][5:])["error"]
        assert result[0] == "error"
        assert result[1][0] == 400
        return result[1][1]["error"]

    error = asyncio.run(run())
    assert error["code"] == "context_length_exceeded"
    expected = [(1, len(messages))]
    if recovery != "no-history" and cross_channel:
        assert attempts[1][0] == 1
        assert attempts[1][1] < len(messages)
        expected.append(attempts[1])
    assert attempts == expected
    assert not auth_manager.account_is_cooling_down(1)


def test_responses_stream_reports_context_error_as_invalid_prompt():
    async def chat(payload, info):
        async def stream():
            yield b'data: {"error":{"code":"context_length_exceeded","message":"Shorten input"}}\n\n'
            yield b'data: [DONE]\n\n'
        return ("stream", stream())

    async def run():
        _, stream = await responses.proxy_responses({"input": "hello", "stream": True}, {}, chat_handler=chat)
        events = [json.loads(line[6:]) async for chunk in stream
                  for line in chunk.splitlines() if line.startswith("data: ")]
        failed = next(event for event in events if event["type"] == "response.failed")
        assert failed["response"]["error"] == {"code": "invalid_prompt", "message": "Shorten input"}

    asyncio.run(run())


@pytest.mark.parametrize('mode', ['stream', 'buffer', 'json'])
@pytest.mark.parametrize('case', ['persistent', 'role', 'late', 'stall-first', 'stall-last', 'unsafe',
                                  '429', '503', 'retry429', 'retry503', 'final429', 'final503', 'finalSSE429', 'finalSSE503'])
def test_wire_budget(monkeypatch, mode, case):
    accounts = [{'id': 71, 'provider': 'workbuddy'}, {'id': 72, 'provider': 'workbuddy-i'}]
    monkeypatch.setattr(auth_manager, '_account_failures', {})
    monkeypatch.setenv('CB_PRETRIM_CHANNELS', 'workbuddy=0,workbuddy-i=0')
    monkeypatch.setenv('BUDDY_CROSS_CHANNEL_FAILOVER', '1')
    monkeypatch.setattr(proxy, 'TOOL_STALL_BUFFER_STREAM', mode == 'buffer')
    monkeypatch.setattr(proxy, 'TOOL_STALL_RETRY', True)
    monkeypatch.setattr(proxy, '_log_request', lambda *a, **kw: None)
    monkeypatch.setattr(auth_manager, 'backend_url', lambda a: 'https://' + a['provider'] + '.test')
    monkeypatch.setattr(auth_manager, 'request_timeout', lambda default: default)

    async def pick(exclude, provider):
        account = auth_manager.pinned_for(provider)
        return account if account['id'] not in exclude else None

    async def headers(account):
        return {'aid': str(account['id'])}

    async def delay(attempt):
        pass

    monkeypatch.setattr(auth_manager, 'pick_account_with_fallback', pick)
    monkeypatch.setattr(auth_manager, 'get_valid_headers', headers)
    monkeypatch.setattr(proxy, '_retry_delay', delay)
    attempts = []
    status = int(case[-3:]) if case[-3:].isdigit() else None
    failure = {'error': {'code': 'context_length_exceeded', 'message': 'limit'}}

    def event(obj):
        return b'data: ' + json.dumps(obj).encode() + b'\n\n'

    def upstream(req):
        aid = int(req.headers['aid'])
        attempts.append((aid, req.url.host, json.loads(req.content)))
        n = len(attempts)
        if aid == 71 and (case in ('429', '503') or (status and n == 2)):
            if 'SSE' in case:
                return httpx.Response(200, content=event({'error': {'code': status, 'message': 'queue too long'}}))
            return httpx.Response(status, json={'error': {'code': 'context_length_exceeded' if case.startswith('retry') else 'busy', 'message': 'queue too long; token limit per minute; maximum context length service busy'}})
        if aid == 72 or (case == 'stall-first' and n == 1) or (case == 'stall-last' and n == 2):
            data = event({'choices': [{'index': 0, 'delta': {'content': 'ok' * (500 if aid == 72 else 1)}, 'finish_reason': 'stop'}]})
        else:
            data = event(failure)
            if case == 'role':
                data = event({'choices': [{'index': 0, 'delta': {'role': 'assistant'}}]}) + data
            if case == 'late':
                data = event({'choices': [{'index': 0, 'delta': {'content': 'partial'}}]}) + data
        return httpx.Response(200, content=data + b'data: [DONE]\n\n')

    client = httpx.AsyncClient
    monkeypatch.setattr(proxy.httpx, 'AsyncClient', lambda **kw: client(transport=httpx.MockTransport(upstream), **kw))
    system = {'role': 'system', 'content': 'keep'}
    developer = {'role': 'developer', 'content': 'policy'}
    latest = [{'role': 'user', 'content': 'latest'},
              {'role': 'assistant', 'tool_calls': [{'id': 'x', 'type': 'function',
                                                    'function': {'name': 'f', 'arguments': '{}'}}]},
              {'role': 'tool', 'tool_call_id': 'x', 'content': 'answer'}]
    history = [] if case == 'unsafe' else [{'role': 'user', 'content': 'old ' * 600}]
    payload = {'model': 'auto', 'messages': [system, *history, developer, *latest],
               'stream': mode != 'json', 'tools': [{'type': 'function', 'function': {'name': 'f'}}]}

    async def run():
        queue = [(a['provider'], a) for a in accounts]
        result = await router._walk_account_queue('auto', payload, {}, queue[:1] if case.startswith('final') else queue)
        if result[0] == 'stream':
            return b''.join([c async for c in result[1]]).decode()
        if case.startswith('final'):
            assert result[1][0] == status
        return json.dumps(result)

    output = asyncio.run(run())
    expected = [71]
    if case == 'unsafe' or (case == 'late' and mode == 'stream') or (case == 'stall-first' and mode == 'stream'):
        pass
    elif case not in ('429', '503'):
        expected.append(71)
        retry = attempts[1][2]
        if case == 'stall-first':
            assert retry['tool_choice'] == 'required'
        else:
            assert retry['messages'] == proxy.build_backend_body({**payload, 'messages': [system, developer, *latest]})['messages']
            assert all(word in str(retry['messages']) for word in ('keep', 'policy', 'latest', 'answer'))
    if status and not case.startswith('final'):
        expected.append(72)
    assert [(a, h) for a, h, _ in attempts] == [(i, 'workbuddy.test' if i == 71 else 'workbuddy-i.test') for i in expected]
    assert auth_manager.account_is_cooling_down(71) == bool(status)
    assert not auth_manager.account_is_cooling_down(72)
    if status or case == 'stall-last' or (case == 'stall-first' and mode == 'stream'):
        assert 'context_length_exceeded' not in output
        assert ('queue too long' if case.startswith('final') else 'ok') in output
    else:
        assert 'context_length_exceeded' in output
    if case == 'late' and mode == 'stream':
        assert output.count('partial') == 1
