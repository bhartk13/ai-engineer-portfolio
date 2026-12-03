"""The agent loop, driven by a scripted model."""
import json

from app.db import connect
from app.llm import FatalLLMError, TransientLLMError

from .conftest import collect, of_type, reply, text, tool_use


def refunds(store):
    with connect(store.db_path) as conn:
        return [dict(r) for r in conn.execute("SELECT order_id, amount_cents FROM refunds")]


async def test_plain_answer_streams_text_and_finishes(make_agent):
    agent, llm, store, sid = make_agent(reply(text("Hello Asha!")))
    events = await collect(agent.send(sid, "hi"))
    assert of_type(events, "text_delta")[0]["text"] == "Hello Asha!"
    assert events[-1] == {"type": "done", "stop_reason": "end_turn"}
    assert [m["role"] for m in store.get(sid).messages] == ["user", "assistant"]


async def test_tool_round_trip_sends_matching_result_back(make_agent):
    agent, llm, store, sid = make_agent(
        reply(text("Let me check."), tool_use("toolu_1", "get_order", order_id="ORD-5002")),
        reply(text("It has shipped.")),
    )
    events = await collect(agent.send(sid, "Where is ORD-5002?"))
    assert of_type(events, "tool_result")[0]["is_error"] is False

    second = llm.requests[1]["messages"]
    assert [m["role"] for m in second] == ["user", "assistant", "user"]
    assert second[1]["content"][1]["id"] == "toolu_1"          # assistant turn echoed unchanged
    result = second[2]["content"][0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "toolu_1"
    assert json.loads(result["content"])["status"] == "shipped"
    assert llm.requests[0]["tools"] == llm.requests[1]["tools"]  # same tools on every request


async def test_parallel_calls_are_all_answered_in_one_message_in_order(make_agent):
    agent, llm, store, sid = make_agent(
        reply(tool_use("a", "get_order", order_id="ORD-5001"),
              tool_use("b", "check_refund_eligibility", order_id="ORD-5001"),
              tool_use("c", "list_orders", status="any", limit=3)),
        reply(text("Done.")),
    )
    await collect(agent.send(sid, "Tell me everything about ORD-5001"))
    results = llm.requests[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in results] == ["a", "b", "c"]
    assert store.get(sid).usage["tool_calls"] == 3


async def test_bad_calls_return_is_error_and_the_model_can_recover(make_agent):
    agent, llm, store, sid = make_agent(
        reply(tool_use("a", "no_such_tool"),
              tool_use("b", "get_order", order_id="banana"),
              tool_use("c", "get_order", order_id="ORD-6001")),   # another customer's order
        reply(tool_use("d", "get_order", order_id="ORD-5001")),
        reply(text("Found it.")),
    )
    events = await collect(agent.send(sid, "check my order"))
    first = llm.requests[1]["messages"][-1]["content"]
    assert all(r.get("is_error") for r in first) and len(first) == 3
    assert "Available tools" in first[0]["content"] and "order_id" in first[1]["content"]
    assert events[-1]["type"] == "done"


async def test_crashing_tool_does_not_leak_internals(make_agent, monkeypatch):
    agent, llm, store, sid = make_agent(
        reply(tool_use("a", "get_order", order_id="ORD-5001")), reply(text("Sorry.")))
    tool = agent.registry._tools["get_order"]

    def boom(args, ctx):
        raise RuntimeError("password=hunter2 at 10.0.0.5")

    monkeypatch.setitem(agent.registry._tools, "get_order", tool.__class__(
        tool.name, tool.description, tool.args_model, boom))
    await collect(agent.send(sid, "ORD-5001?"))
    result = llm.requests[1]["messages"][-1]["content"][0]
    assert result["is_error"] and "hunter2" not in result["content"]


async def test_small_refund_runs_without_approval(make_agent):
    agent, llm, store, sid = make_agent(
        reply(tool_use("r1", "issue_refund", order_id="ORD-5005", amount_cents=3500, reason="scratched")),
        reply(text("Refunded.")),
    )
    events = await collect(agent.send(sid, "refund ORD-5005 please"))
    assert not of_type(events, "approval_required")
    assert refunds(store) == [{"order_id": "ORD-5005", "amount_cents": 3500}]


async def test_large_refund_pauses_then_runs_when_approved(make_agent):
    agent, llm, store, sid = make_agent(
        reply(tool_use("g1", "get_order", order_id="ORD-5001"),
              tool_use("r1", "issue_refund", order_id="ORD-5001", amount_cents=12900, reason="faulty")),
        reply(text("Your refund has been issued.")),
    )
    events = await collect(agent.send(sid, "refund ORD-5001"))
    assert events[-1]["type"] == "approval_required"
    assert events[-1]["calls"][0]["id"] == "r1" and "$129.00" in events[-1]["calls"][0]["reason"]
    assert refunds(store) == [] and len(llm.requests) == 1       # nothing moved, model not re-called
    assert store.get(sid).pending is not None                     # survives a restart

    events = await collect(agent.resolve(sid, {"r1": True}))
    assert events[-1]["type"] == "done"
    assert refunds(store) == [{"order_id": "ORD-5001", "amount_cents": 12900}]
    sent = llm.requests[1]["messages"][-1]["content"]
    assert [r["tool_use_id"] for r in sent] == ["g1", "r1"]      # early result held, sent together
    assert store.get(sid).pending is None


async def test_denied_refund_moves_no_money_and_tells_the_model(make_agent):
    agent, llm, store, sid = make_agent(
        reply(tool_use("r1", "issue_refund", order_id="ORD-5001", amount_cents=12900, reason="faulty")),
        reply(text("A supervisor declined the refund.")),
    )
    await collect(agent.send(sid, "refund ORD-5001"))
    await collect(agent.resolve(sid, {"r1": False}))
    assert refunds(store) == []
    assert "DENIED" in llm.requests[1]["messages"][-1]["content"][0]["content"]
    with connect(store.db_path) as conn:
        assert conn.execute("SELECT outcome FROM tool_audit WHERE tool_use_id='r1'").fetchone()[0] == "denied"


async def test_approval_requires_a_decision_for_every_call(make_agent):
    agent, llm, store, sid = make_agent(
        reply(tool_use("r1", "issue_refund", order_id="ORD-5001", amount_cents=12900, reason="faulty")))
    await collect(agent.send(sid, "refund ORD-5001"))
    events = await collect(agent.resolve(sid, {}))
    assert events[-1]["type"] == "error" and store.get(sid).pending


async def test_new_message_while_waiting_cancels_the_pending_action(make_agent):
    agent, llm, store, sid = make_agent(
        reply(tool_use("r1", "issue_refund", order_id="ORD-5001", amount_cents=12900, reason="faulty")),
        reply(text("No problem, I've left the order as it is.")),
    )
    await collect(agent.send(sid, "refund ORD-5001"))
    await collect(agent.send(sid, "actually never mind"))
    last = llm.requests[1]["messages"][-1]["content"]
    assert [b["type"] for b in last] == ["tool_result", "text"]  # results first, then text
    assert refunds(store) == [] and store.get(sid).pending is None


async def test_step_limit_stops_a_looping_model(make_agent):
    loop = [reply(tool_use(f"t{i}", "list_orders", status="any", limit=1)) for i in range(10)]
    agent, llm, store, sid = make_agent(*loop, max_iterations=3)
    events = await collect(agent.send(sid, "loop"))
    assert len(llm.requests) == 3 and events[-1]["type"] == "error"
    assert store.get(sid).messages[-1]["content"][0]["type"] == "tool_result"  # history still valid


async def test_transient_errors_are_retried_then_surface_cleanly(make_agent):
    agent, llm, store, sid = make_agent(
        TransientLLMError("overloaded"), TransientLLMError("429", retry_after_s=1), reply(text("Hi")))
    events = await collect(agent.send(sid, "hi"))
    assert len(of_type(events, "retry")) == 2 and events[-1]["type"] == "done"

    agent, llm, store, sid = make_agent(*[TransientLLMError("down")] * 4)
    events = await collect(agent.send(sid, "hi"))
    assert len(llm.requests) == 4 and events[-1]["type"] == "error"
    assert "down" not in events[-1]["message"]

    agent, llm, store, sid = make_agent(FatalLLMError("HTTP 401"), reply(text("unused")))
    events = await collect(agent.send(sid, "hi"))
    assert len(llm.requests) == 1 and events[-1]["type"] == "error"


async def test_truncated_tool_call_is_dropped_from_history(make_agent):
    agent, llm, store, sid = make_agent(
        reply(text("Let me"), tool_use("cut", "get_order"), stop="max_tokens"))
    events = await collect(agent.send(sid, "ORD-5001?"))
    assert events[-1] == {"type": "done", "stop_reason": "max_tokens"}
    assert store.get(sid).messages[-1]["content"] == [text("Let me")]


async def test_usage_cost_and_budget_cap(make_agent):
    agent, llm, store, sid = make_agent(reply(text("one")), reply(text("two")),
                                        max_session_cost_usd=0.003)
    await collect(agent.send(sid, "first"))
    usage = store.get(sid).usage
    assert usage["input_tokens"] == 1000 and usage["model_calls"] == 1
    assert usage["cost_usd"] == 0.003                    # 1000 in at $2/M + 100 out at $10/M
    events = await collect(agent.send(sid, "second"))
    assert events[-1]["type"] == "error" and len(llm.requests) == 1


async def test_request_shape_caching_and_strict_tools(make_agent):
    agent, llm, store, sid = make_agent(reply(text("ok")))
    await collect(agent.send(sid, "hi"))
    req = llm.requests[0]
    assert req["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert "cache_control" not in req["system"][1] and "Asha Rao" in req["system"][1]["text"]
    assert req["tools"][-1]["cache_control"] and all(t["strict"] for t in req["tools"])
    assert req["messages"][-1]["content"][-1]["cache_control"]
    assert "tool_choice" not in req
    assert "cache_control" not in json.dumps(store.get(sid).messages)  # breakpoints are not persisted


async def test_oversized_tool_output_is_truncated(make_agent):
    agent, llm, store, sid = make_agent(
        reply(tool_use("a", "list_orders", status="any", limit=20)), reply(text("ok")),
        tool_result_max_chars=80)
    await collect(agent.send(sid, "orders"))
    assert "[truncated" in llm.requests[1]["messages"][-1]["content"][0]["content"]
