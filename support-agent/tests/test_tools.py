"""Tool schemas and the business rules enforced in code."""
import pytest

from app.db import connect
from app.tools import ToolContext, ToolError, build_registry
from app.tools.registry import _UNSUPPORTED

reg = build_registry()


def ctx(settings, customer="C-1001", key="toolu_1"):
    return ToolContext(customer, "sess", key, settings.db_path, settings)


def call(settings, name, raw, **kw):
    tool, args = reg.parse(name, raw)
    return tool.handler(args, ctx(settings, **kw))


def _walk(node):
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _walk(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk(v)


def test_definitions_are_strict_and_use_only_supported_schema():
    for d in reg.definitions(strict=True):
        assert d["strict"] is True and len(d["description"]) > 40
        schema = d["input_schema"]
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"])
        for node in _walk(schema["properties"]):
            assert not (_UNSUPPORTED & set(node)), (d["name"], node)
    assert "strict" not in reg.definitions(strict=False)[0]


def test_invalid_input_becomes_an_actionable_error():
    with pytest.raises(ToolError, match="amount_cents"):
        reg.parse("issue_refund", {"order_id": "ORD-5001", "amount_cents": -5, "reason": "broken"})
    with pytest.raises(ToolError, match="order_id"):
        reg.parse("get_order", {"order_id": "5001; DROP TABLE orders"})
    with pytest.raises(ToolError, match="Available tools"):
        reg.parse("delete_everything", {})


def test_customer_cannot_see_another_customers_order(settings):
    assert call(settings, "get_order", {"order_id": "ORD-5001"})["item"] == "Wireless headphones"
    with pytest.raises(ToolError, match="No order ORD-6001"):
        call(settings, "get_order", {"order_id": "ORD-6001"})
    with pytest.raises(ToolError):
        call(settings, "issue_refund", {"order_id": "ORD-6001", "amount_cents": 100, "reason": "test"})
    ids = {o["id"] for o in call(settings, "list_orders", {"status": "any", "limit": 20})["orders"]}
    assert "ORD-6001" not in ids and len(ids) == 5


def test_refund_eligibility_rules(settings):
    ok = call(settings, "check_refund_eligibility", {"order_id": "ORD-5001"})
    assert ok["eligible"] and ok["max_refundable_cents"] == 12900
    assert "outside" in call(settings, "check_refund_eligibility", {"order_id": "ORD-5003"})["reason"]
    assert not call(settings, "check_refund_eligibility", {"order_id": "ORD-5002"})["eligible"]


def test_refund_limits_are_enforced_in_code(settings):
    with pytest.raises(ToolError, match="exceeds"):
        call(settings, "issue_refund", {"order_id": "ORD-5005", "amount_cents": 99999, "reason": "greedy"})
    with pytest.raises(ToolError, match="refused"):
        call(settings, "issue_refund", {"order_id": "ORD-5003", "amount_cents": 100, "reason": "too late"})
    call(settings, "issue_refund", {"order_id": "ORD-5005", "amount_cents": 3000, "reason": "scratched"}, key="a")
    with pytest.raises(ToolError, match=r"\$5\.00"):  # only $5 left
        call(settings, "issue_refund", {"order_id": "ORD-5005", "amount_cents": 1000, "reason": "more"}, key="b")


def test_refund_is_idempotent_per_tool_call(settings):
    args = {"order_id": "ORD-5005", "amount_cents": 1000, "reason": "scratched"}
    first = call(settings, "issue_refund", args, key="toolu_same")
    again = call(settings, "issue_refund", args, key="toolu_same")
    assert first["status"] == "issued" and again["status"] == "already_issued"
    with connect(settings.db_path) as conn:
        assert conn.execute("SELECT COUNT(*), SUM(amount_cents) FROM refunds").fetchone()[:] == (1, 1000)


def test_cancel_only_while_processing(settings):
    assert call(settings, "cancel_order", {"order_id": "ORD-5004", "reason": "changed mind"})["status"] == "cancelled"
    with pytest.raises(ToolError, match="shipped"):
        call(settings, "cancel_order", {"order_id": "ORD-5002", "reason": "changed mind"})


def test_knowledge_base_search(settings):
    hits = call(settings, "search_knowledge_base", {"query": "how long refund card"})["articles"]
    assert hits and hits[0]["id"] in {"refund-timing", "returns"}
    assert call(settings, "search_knowledge_base", {"query": "zebra unicorn"})["note"]
