"""The real SDK adapter, run against a fake HTTP transport that speaks the
Messages streaming wire format. Checks what we send and how we read the reply."""
import json

import pytest

try:  # anthropic 2.x ships on httpx2; older releases use httpx
    import httpx2 as httpx
except ImportError:  # pragma: no cover
    import httpx

from app.agent import Agent
from app.llm import AnthropicLLM, FatalLLMError, TransientLLMError
from app.store import SessionStore
from app.tools import build_registry

from .conftest import collect, of_type


def sse(*events: tuple[str, dict]) -> bytes:
    return "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in events).encode()


STREAM = sse(
    ("message_start", {"type": "message_start", "message": {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 900, "output_tokens": 1, "cache_read_input_tokens": 700,
                  "cache_creation_input_tokens": 50}}}),
    ("content_block_start", {"type": "content_block_start", "index": 0,
                             "content_block": {"type": "text", "text": ""}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                             "delta": {"type": "text_delta", "text": "Checking "}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                             "delta": {"type": "text_delta", "text": "now."}}),
    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
    ("content_block_start", {"type": "content_block_start", "index": 1, "content_block": {
        "type": "tool_use", "id": "toolu_9", "name": "get_order", "input": {}}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 1,
                             "delta": {"type": "input_json_delta", "partial_json": '{"order_id": "ORD'}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 1,
                             "delta": {"type": "input_json_delta", "partial_json": '-5002"}'}}),
    ("content_block_stop", {"type": "content_block_stop", "index": 1}),
    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
                       "usage": {"output_tokens": 42}}),
    ("message_stop", {"type": "message_stop"}),
)
FINAL = sse(
    ("message_start", {"type": "message_start", "message": {
        "id": "msg_2", "type": "message", "role": "assistant", "model": "claude-sonnet-5-5",
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": 950, "output_tokens": 1}}}),
    ("content_block_start", {"type": "content_block_start", "index": 0,
                             "content_block": {"type": "text", "text": ""}}),
    ("content_block_delta", {"type": "content_block_delta", "index": 0,
                             "delta": {"type": "text_delta", "text": "It shipped."}}),
    ("content_block_stop", {"type": "content_block_stop", "index": 0}),
    ("message_delta", {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                       "usage": {"output_tokens": 5}}),
    ("message_stop", {"type": "message_stop"}),
)


def llm_with(handler) -> AnthropicLLM:
    return AnthropicLLM("sk-test", http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))


async def test_full_turn_through_the_sdk(settings):
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        body = STREAM if len(bodies) == 1 else FINAL
        return httpx.Response(200, content=body, headers={"content-type": "text/event-stream"})

    store = SessionStore(settings.db_path)
    agent = Agent(llm_with(handler), build_registry(), store, settings)
    sid = store.create("C-1001").id
    events = await collect(agent.send(sid, "Where is ORD-5002?"))

    assert "".join(e["text"] for e in of_type(events, "text_delta")) == "Checking now.It shipped."
    assert of_type(events, "tool_call")[0]["input"] == {"order_id": "ORD-5002"}
    assert events[-1] == {"type": "done", "stop_reason": "end_turn"}

    first, second = bodies
    assert first["stream"] is True and first["model"] == settings.model
    assert first["tools"][0]["strict"] is True
    assert first["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert second["messages"][1]["content"][1] == {
        "type": "tool_use", "id": "toolu_9", "name": "get_order", "input": {"order_id": "ORD-5002"}}
    assert second["messages"][2]["content"][0]["tool_use_id"] == "toolu_9"

    usage = store.get(sid).usage
    assert usage["cache_read_input_tokens"] == 700 and usage["output_tokens"] == 47
    # (900 + 950) in at $2 + 47 out at $10 + 50 cache-write at $2.50 + 700 cache-read at $0.10, per M
    assert usage["cost_usd"] == pytest.approx((1850 * 2 + 47 * 10 + 50 * 2.5 + 700 * 0.1) / 1e6, abs=1e-6)


@pytest.mark.parametrize("status,expected", [(529, TransientLLMError), (429, TransientLLMError),
                                             (500, TransientLLMError), (400, FatalLLMError),
                                             (401, FatalLLMError)])
async def test_http_errors_are_classified(status, expected):
    def handler(request):
        return httpx.Response(status, headers={"retry-after": "3"},
                              json={"type": "error", "error": {"type": "x", "message": "nope"}})

    with pytest.raises(expected) as info:
        async for _ in llm_with(handler).stream(model="m", max_tokens=5, messages=[
                {"role": "user", "content": "hi"}]):
            pass
    if status == 429:
        assert info.value.retry_after_s == 3.0


async def test_connection_failure_is_transient():
    def handler(request):
        raise httpx.ConnectError("boom")

    with pytest.raises(TransientLLMError):
        async for _ in llm_with(handler).stream(model="m", max_tokens=5, messages=[
                {"role": "user", "content": "hi"}]):
            pass
