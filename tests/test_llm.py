import json

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from calendarbot.llm import (LLMError, OpenAICompatBackend, ToolsUnsupportedError, make_backend)

KEY = "sk-SECRET-123"
TOOLS = [{"type": "function", "function": {"name": "t", "parameters": {"type": "object"}}}]
MSGS = [{"role": "user", "content": "hi"}]


async def _serve(handler):
    app = web.Application()
    app.router.add_post("/v1/chat/completions", handler)
    server = TestServer(app)
    await server.start_server()
    return server


def _cfg(server, **kw):
    return {"type": "openai_compat", "base_url": str(server.make_url("/v1")) + "/",
            "api_key": KEY, "model": "m1", **kw}


def _ok(message, **extra):
    return web.json_response({"choices": [{"message": message, "finish_reason": "stop"}],
                              "usage": {"completion_tokens": 3}, **extra})


async def _chat(handler, tools=TOOLS, **kw):
    server = await _serve(handler)
    try:
        async with aiohttp.ClientSession() as http:
            return await make_backend(_cfg(server, **kw)).chat(http, MSGS, tools)
    finally:
        await server.close()


async def test_request_shape_and_content():
    seen = {}

    async def h(req):
        seen["auth"] = req.headers["Authorization"]
        seen["body"] = await req.json()
        return _ok({"role": "assistant", "content": "hello"})

    turn = await _chat(h, temperature=0.2, max_tokens=50)
    b = seen["body"]
    assert seen["auth"] == f"Bearer {KEY}"
    assert b["model"] == "m1" and b["messages"] == MSGS and b["tools"] == TOOLS
    assert b["tool_choice"] == "auto" and b["temperature"] == 0.2 and b["max_tokens"] == 50
    assert turn.content == "hello" and turn.tool_calls == []
    assert turn.finish_reason == "stop" and turn.usage == {"completion_tokens": 3}


async def test_optional_fields_omitted_and_no_tools():
    seen = {}

    async def h(req):
        seen["body"] = await req.json()
        return _ok({"role": "assistant", "content": "x"})

    await _chat(h, tools=[])
    assert "tools" not in seen["body"] and "tool_choice" not in seen["body"]
    assert "temperature" not in seen["body"] and "max_tokens" not in seen["body"]


async def test_tool_call_parsing_and_raw_message():
    msg = {"role": "assistant", "content": None, "reasoning_content": "thinking",
           "tool_calls": [
               {"id": "c1", "type": "function",
                "function": {"name": "propose_event", "arguments": '{"title": "A"}'}},
               {"id": "c2", "type": "function",
                "function": {"name": "find_events", "arguments": ""}}]}

    async def h(req):
        return _ok(msg)

    turn = await _chat(h)
    assert [(c.id, c.name, c.arguments) for c in turn.tool_calls] == [
        ("c1", "propose_event", {"title": "A"}), ("c2", "find_events", {})]
    assert turn.raw_message["tool_calls"] == msg["tool_calls"]
    assert turn.raw_message["role"] == "assistant"
    assert "reasoning_content" not in turn.raw_message


async def test_bad_json_arguments():
    async def h(req):
        return _ok({"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "x", "arguments": "{nope"}},
            {"id": "c2", "type": "function", "function": {"name": "x", "arguments": "[1]"}}]})

    turn = await _chat(h)
    for c in turn.tool_calls:
        assert "_error" in c.arguments
    assert turn.tool_calls[0].arguments["_raw"] == "{nope"


@pytest.mark.parametrize("status,body,exc", [
    (400, {"error": {"message": "tools are not supported by this model"}}, ToolsUnsupportedError),
    (422, {"error": {"message": "unknown field tool_choice"}}, LLMError),
    (422, {"error": {"message": "this model does not support tool_choice"}}, ToolsUnsupportedError),
    (400, {"error": {"message": "function calling is unsupported"}}, ToolsUnsupportedError),
    (400, {"error": {"message": "tool_calls[0].id is required"}}, LLMError),
    (400, {"error": {"message": "invalid temperature"}}, LLMError),
    (401, {"error": {"message": f"bad key {KEY}"}}, LLMError),
    (429, {"error": {"message": "slow down"}}, LLMError),
    (500, {"error": {"message": f"boom {KEY}"}}, LLMError),
])
async def test_error_mapping_hides_key(status, body, exc):
    async def h(req):
        return web.json_response(body, status=status)

    with pytest.raises(exc) as ei:
        await _chat(h)
    assert KEY not in str(ei.value)
    assert str(ei.value)
    if exc is LLMError:
        assert not isinstance(ei.value, ToolsUnsupportedError)


async def test_tools_error_without_tools_is_generic():
    async def h(req):
        return web.json_response({"error": "tool stuff"}, status=400)

    with pytest.raises(LLMError) as ei:
        await _chat(h, tools=[])
    assert not isinstance(ei.value, ToolsUnsupportedError)


async def test_malformed_response():
    async def h(req):
        return web.json_response({"nope": 1})

    with pytest.raises(LLMError):
        await _chat(h)


async def test_timeout_and_connection_error():
    import asyncio

    async def h(req):
        await asyncio.sleep(2)
        return _ok({"role": "assistant", "content": "late"})

    with pytest.raises(LLMError, match="timed out"):
        await _chat(h, timeout=0.2)

    cfg = {"base_url": "http://127.0.0.1:1/v1", "api_key": KEY, "model": "m"}
    async with aiohttp.ClientSession() as http:
        with pytest.raises(LLMError) as ei:
            await OpenAICompatBackend(cfg).chat(http, MSGS, TOOLS)
    assert KEY not in str(ei.value)


def test_make_backend():
    assert isinstance(make_backend({"type": "openai_compat"}), OpenAICompatBackend)
    with pytest.raises(LLMError):
        make_backend({"type": "carrier-pigeon"})
