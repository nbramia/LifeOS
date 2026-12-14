"""Usage parsing on the OpenAI-compatible client (LocalLLMClient).

A provider may send token usage on the finish chunk or in a later chunk with
no choices, and may send `"usage": null` where it has none. Fireworks streams
the null-then-separate-chunk shape; reading usage off the finish chunk alone
crashed every remote turn. Synthetic chunks only; nothing leaves the process.
"""
import json

import pytest

pytestmark = pytest.mark.unit

USAGE = {"prompt_tokens": 11, "completion_tokens": 7, "total_tokens": 18}


class _SSE:
    def __init__(self, chunks):
        self._lines = [f"data: {json.dumps(c)}" for c in chunks] + ["data: [DONE]"]

    def raise_for_status(self):
        pass

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _Ctx:
    def __init__(self, resp):
        self._resp = resp

    async def __aenter__(self):
        return self._resp

    async def __aexit__(self, *exc):
        return False


class _Client:
    is_closed = False

    def __init__(self, resp):
        self._resp = resp

    def stream(self, method, url, **kwargs):
        return _Ctx(self._resp)


async def _events(chunks):
    from api.services.llm_client import LocalLLMClient
    client = LocalLLMClient(base_url="http://fake:8080")
    client._async_client = _Client(_SSE(chunks))
    return [ev async for ev in client.astream([{"role": "user", "content": "hi"}])]


def _tool_delta():
    return {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_1", "function": {"name": "calendar_search", "arguments": "{\"query\":\"thu\"}"}}]}, "finish_reason": None}]}


@pytest.mark.asyncio
async def test_usage_in_a_later_chunk_after_a_null_usage_finish_chunk():
    events = await _events([
        _tool_delta(),
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "usage": None},
        {"choices": [], "usage": USAGE},
    ])
    kinds = [ev["type"] for ev in events]
    assert kinds[-2:] == ["tool_calls", "done"]
    assert events[-2]["calls"][0]["function"]["name"] == "calendar_search"
    done = events[-1]
    assert done["finish_reason"] == "tool_calls"
    assert (done["usage"].input_tokens, done["usage"].output_tokens, done["usage"].total_tokens) == (11, 7, 18)


@pytest.mark.asyncio
async def test_usage_on_the_finish_chunk_still_counts():
    events = await _events([
        {"choices": [{"delta": {"content": "ok"}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}], "usage": USAGE},
    ])
    assert [ev["type"] for ev in events] == ["text", "done"]
    assert events[-1]["usage"].output_tokens == 7


@pytest.mark.asyncio
async def test_no_usage_anywhere_reports_zero_instead_of_crashing():
    events = await _events([
        {"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}], "usage": None},
    ])
    assert events[-1]["type"] == "done" and events[-1]["usage"].total_tokens == 0


def test_non_streaming_null_usage_reports_zero():
    from api.services.llm_client import LocalLLMClient
    resp = LocalLLMClient(base_url="http://fake:8080")._parse_response(
        {"model": "m", "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}], "usage": None}
    )
    assert resp.text == "ok" and resp.usage.total_tokens == 0


class _DroppingSSE(_SSE):
    """Streams its chunks, then the connection fails instead of sending [DONE]."""

    async def aiter_lines(self):
        import httpx
        for line in self._lines[:-1]:
            yield line
        raise httpx.ReadTimeout("stalled")


@pytest.mark.asyncio
async def test_a_drop_after_the_finish_chunk_keeps_the_tool_call():
    from api.services.llm_client import LocalLLMClient
    client = LocalLLMClient(base_url="http://fake:8080")
    client._async_client = _Client(_DroppingSSE([
        _tool_delta(),
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}], "usage": None},
    ]))
    events = [ev async for ev in client.astream([{"role": "user", "content": "hi"}])]
    assert [ev["type"] for ev in events] == ["tool_calls", "done"]


@pytest.mark.asyncio
async def test_a_drop_before_any_finish_still_raises():
    import httpx
    from api.services.llm_client import LocalLLMClient
    client = LocalLLMClient(base_url="http://fake:8080")
    client._async_client = _Client(_DroppingSSE([_tool_delta()]))
    with pytest.raises(httpx.ReadTimeout):
        [ev async for ev in client.astream([{"role": "user", "content": "hi"}])]
