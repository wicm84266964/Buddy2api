import asyncio
import copy
import json

import pytest

import provider_capabilities
import responses


@pytest.mark.parametrize("vision", [False, True])
def test_mixed_message_parts_preserve_text_and_handle_images_and_unknown_parts(vision):
    url = "data:image/png;base64," + "a" * 10000
    payload = {
        "model": "Qwen3.8-Flash",
        "input": [{"type": "message", "role": "user", "content": [
            {"type": "input_text", "text": "before"},
            {"type": "input_image", "image_url": {"url": url, "detail": "high"}},
            {"type": "input_file", "file_data": "data:application/pdf;base64," + "b" * 10000},
            {"type": "input_text", "text": "after"},
        ]}],
    }
    original = copy.deepcopy(payload)

    result = responses.responses_to_chat(payload, supports_images=vision)

    assert result["messages"][0]["content"] == ([
        {"type": "text", "text": "before"},
        {"type": "image_url", "image_url": {"url": url, "detail": "high"}},
        {"type": "text", "text": "[unsupported content]"},
        {"type": "text", "text": "after"},
    ] if vision else "before\n[image omitted]\n[unsupported content]\nafter")
    assert payload == original


def test_function_call_output_images_preserve_order_and_input():
    payload = {"input": [
        {"type": "function_call_output", "call_id": "one", "output": [
            {"type": "output_text", "text": "before"},
            {"type": "input_image", "image_url": {"url": "https://example.test/one.png"}},
            {"type": "output_text", "text": "after"},
        ]},
        {"type": "function_call_output", "call_id": "two", "output": [
            {"type": "input_image", "image_url": {"url": "https://example.test/a.png"}},
            {"type": "input_image", "image_url": {"url": "https://example.test/b.png"}},
        ]},
    ]}
    original = copy.deepcopy(payload)

    result = responses.responses_to_chat(payload, supports_images=True)

    assert result["messages"][0]["content"] == [
        {"type": "text", "text": "before"},
        {"type": "image_url", "image_url": {"url": "https://example.test/one.png"}},
        {"type": "text", "text": "after"},
    ]
    assert [part["image_url"]["url"] for part in result["messages"][1]["content"]] == [
        "https://example.test/a.png", "https://example.test/b.png",
    ]
    assert payload == original


def test_proxy_responses_direct_path_uses_explicit_image_capability():
    payload = {"model": "vision", "input": [{"type": "message", "role": "user", "content": [
        {"type": "input_text", "text": "look"},
        {"type": "input_image", "image_url": {"url": "data:image/png;base64," + "a" * 10000}},
    ]}]}
    seen = []

    async def handler(chat_payload, _info):
        seen.append(chat_payload)
        return ("json", {"id": "chat-1", "choices": [{
            "message": {"role": "assistant", "content": "ok"}, "finish_reason": "stop",
        }]})

    result = asyncio.run(responses.proxy_responses(payload, {}, chat_handler=handler, supports_images=False))
    assert result[0] == "json"
    assert seen[0]["messages"][0]["content"] == "look\n[image omitted]"
    assert len(repr(seen[0])) < 1000
    assert "data:image" not in repr(seen[0])

    seen.clear()
    result = asyncio.run(responses.proxy_responses(payload, {}, chat_handler=handler, supports_images=True))
    assert result[0] == "json"
    assert seen[0]["messages"][0]["content"][1]["type"] == "image_url"


def test_unsupported_images_and_unknown_function_output_are_bounded():
    result = responses.responses_to_chat({"input": [
        {"type": "message", "role": "user", "content": [
            {"type": "input_image", "image_url": "data:image/png;base64," + "a" * 10000},
        ]},
        {"type": "function_call_output", "call_id": "call_1", "output": {"url": "data:image/png;base64," + "b" * 10000}},
    ]})

    assert result["messages"][0]["content"] == "[image omitted]"
    assert result["messages"][1]["content"].startswith('{"url":"[data omitted]"}')
    assert "data:image" not in repr(result)
    assert len(repr(result)) < 1000


@pytest.mark.parametrize("vision", [False, True])
def test_function_call_output_ordinary_json_keeps_json_text_semantics(vision):
    result = responses.responses_to_chat({"input": [
        {"type": "function_call_output", "call_id": "dict", "output": {"ok": True}},
        {"type": "function_call_output", "call_id": "list", "output": [1, "two"]},
        {"type": "function_call_output", "call_id": "typed", "output": {"type": "text", "value": 42}},
        {"type": "function_call_output", "call_id": "typed_list", "output": [
            {"type": "text", "value": 42}, {"type": "image_url", "image_url": {}},
        ]},
    ]}, supports_images=vision)

    assert [item["content"] for item in result["messages"]] == [
        '{"ok":true}', '[1,"two"]', '{"type":"text","value":42}',
        '[{"type":"text","value":42},{"type":"image_url","image_url":{}}]',
    ]


def test_function_call_output_mixed_parts_preserve_order_without_leaking_image_data():
    image_url = "data:image/png;base64," + "a" * 10000
    payload = {"input": [{
        "type": "function_call_output",
        "call_id": "mixed",
        "output": [
            {"type": "output_text", "text": "before"},
            {"type": "input_image", "image_url": {"url": image_url, "detail": "high"}},
            {"type": "input_file", "file_data": "data:application/pdf;base64," + "b" * 10000},
            {"type": "text", "value": 42},
            {"type": "output_text", "text": "after"},
        ],
    }]}
    original = copy.deepcopy(payload)

    vision = responses.responses_to_chat(payload, supports_images=True)
    assert vision["messages"][0]["content"] == [
        {"type": "text", "text": "before"},
        {"type": "image_url", "image_url": {"url": image_url, "detail": "high"}},
        {"type": "text", "text": "[unsupported content]"},
        {"type": "text", "text": "[unsupported content]"},
        {"type": "text", "text": "after"},
    ]

    nonvision = responses.responses_to_chat(payload, supports_images=False)
    assert nonvision["messages"][0]["content"] == (
        "before\n[image omitted]\n[unsupported content]\n"
        "[unsupported content]\nafter"
    )
    assert payload == original
    rendered = json.dumps(nonvision, ensure_ascii=False)
    assert "data:image" not in rendered
    assert "base64" not in rendered


def test_function_call_output_text_and_structured_list():
    result = responses.responses_to_chat({"input": [
        {"type": "function_call_output", "call_id": "one", "output": "done"},
        {"type": "function_call_output", "call_id": "two", "output": [
            {"type": "output_text", "text": "first"},
            {"type": "output_text", "text": "second"},
        ]},
    ]})

    assert [item["content"] for item in result["messages"]] == ["done", "first\nsecond"]


@pytest.mark.parametrize("stream", [False, True])
def test_proxy_responses_scrubs_tool_text_before_forwarding(stream):
    blob = "Aa9+/Zb8" * 2000
    data_url = "data:image/png;base64," + blob
    prose = "ordinary text " * 1000
    outputs = [
        data_url,
        blob,
        {"items": ["before " + data_url.upper() + " after", {"url": data_url, "blob": blob}],
         "note": "鍙", "ok": True},
        [{"type": "output_text", "text": "result " + data_url},
         {"type": "input_image", "image_url": data_url},
         {"type": "text", "text": blob}],
        prose,
    ]
    payload = {"stream": stream, "input": [
        {"type": "function_call_output", "call_id": f"call_{i}", "output": output}
        for i, output in enumerate(outputs)
    ]}
    original = copy.deepcopy(payload)
    seen = []

    async def chunks():
        yield b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\n'
        yield b"data: [DONE]\n\n"

    async def handler(chat_payload, _info):
        seen.append(chat_payload)
        if chat_payload["stream"]:
            return ("stream", chunks())
        return ("json", {"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})

    async def run():
        kind, result = await responses.proxy_responses(payload, chat_handler=handler, supports_images=False)
        if stream:
            assert kind == "stream"
            events = [event async for event in result]
            assert any("response.completed" in event for event in events)
        else:
            assert kind == "json"
            assert result["status"] == "completed"

    asyncio.run(run())
    assert payload == original
    (forwarded,) = seen
    texts = [message["content"] for message in forwarded["messages"]]
    assert texts[:4] == [
        "[data omitted]", "[base64 omitted]",
        '{"items":["before [data omitted] after",{"url":"[data omitted]","blob":"[base64 omitted]"}],'
        '"note":"鍙","ok":true}',
        "result [data omitted]\n[image omitted]\n[base64 omitted]",
    ]
    assert texts[4].endswith("\u2026") and prose.startswith(texts[4][:-1])
    raw = json.dumps(forwarded)
    assert "data:image" not in raw.lower()
    assert blob[:256] not in raw
    assert len(raw.encode("utf-8")) < 5000


@pytest.mark.parametrize("length", [128, 252, 256])
def test_function_call_output_scrubs_short_bare_base64_tokens(length):
    token = ("Aa9+/Zb8" * ((length + 7) // 8))[:length]
    result = responses.responses_to_chat({"input": [{
        "type": "function_call_output", "output": token,
    }]})

    assert result["messages"][0]["content"] == "[base64 omitted]"


def test_function_call_output_keeps_short_plain_text():
    text = "ordinary text with a short identifier Aa9+/Zb8"
    result = responses.responses_to_chat({"input": [{
        "type": "function_call_output", "output": text,
    }]})

    assert result["messages"][0]["content"] == text


def test_function_call_output_scrubs_wrapped_base64_and_non_image_data_url():
    wrapped = "\r\n".join(["Aa9-_Zb8" * 8] * 10 + ["YQ=="])
    output = {"lines": [wrapped, "download: data:text/plain,hello%20world"]}
    result = responses.responses_to_chat({"input": [{"type": "function_call_output", "output": output}]})

    assert json.loads(result["messages"][0]["content"]) == {
        "lines": ["[base64 omitted]", "download: [data omitted]"],
    }


def test_function_call_output_single_image_part_uses_capability():
    url = "data:image/png;base64," + "a" * 10000
    payload = {"input": [{"type": "function_call_output", "output": {
        "type": "input_image", "image_url": {"url": url, "detail": "high"},
    }}]}

    assert responses.responses_to_chat(payload)["messages"][0]["content"] == "[image omitted]"
    assert responses.responses_to_chat(payload, supports_images=True)["messages"][0]["content"] == [
        {"type": "image_url", "image_url": {"url": url, "detail": "high"}},
    ]


@pytest.mark.parametrize("output", [list(range(20000)), [{"type": "output_text", "text": "ok"}] * 20000])
def test_function_call_output_bounds_total_text(output):
    result = responses.responses_to_chat({"input": [{"type": "function_call_output", "output": output}]})
    assert len(result["messages"][0]["content"]) <= 16 * 1024


def test_provider_capability_resolver_is_conservative_and_model_aware():
    assert provider_capabilities.supports_images("qoder", "Qwen3.8-Flash")
    assert provider_capabilities.supports_images("qoder", "qfmodel")
    assert not provider_capabilities.supports_images("qoder", "Qwen3.7-Plus")
    assert provider_capabilities.supports_images("qwenwork", "pro")
    assert provider_capabilities.supports_images("qwenwork", "flash")
    assert provider_capabilities.supports_images("qwenwork", "qwen3.8-max-preview")
    assert not provider_capabilities.supports_images("traework", "qwen-3.7-plus")
    assert not provider_capabilities.supports_images("unknown", "anything")
