"""The support agent's tools.

Rules that matter are enforced here in code, not in the prompt:
  * every query is scoped to ctx.customer_id, which comes from the session,
    so the model cannot read or refund another customer's order;
  * refund limits and the refund window are checked on every call;
  * writes carry an idempotency key (the tool_use id) so a retried or
    replayed call cannot move money twice.
"""
from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from ..db import connect, iso, now_utc
from .registry import Tool, ToolContext, ToolError, ToolRegistry

OrderId = Field(pattern=r"^ORD-\d{4,}$", description="Order id, for example ORD-5001.")


def _money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def _order_or_error(conn: sqlite3.Connection, order_id: str, ctx: ToolContext) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM orders WHERE id = ? AND customer_id = ?", (order_id, ctx.customer_id)
    ).fetchone()
    if row is None:
        # Same message whether the order is missing or belongs to someone else.
        raise ToolError(
            f"No order {order_id} on this customer's account. Ask the customer to confirm the id, "
            "or call list_orders."
        )
    return row


def _refunded(conn: sqlite3.Connection, order_id: str) -> int:
    return conn.execute(
        "SELECT COALESCE(SUM(amount_cents), 0) FROM refunds WHERE order_id = ?", (order_id,)
    ).fetchone()[0]


def _eligibility(conn: sqlite3.Connection, order: sqlite3.Row, ctx: ToolContext) -> dict:
    refunded = _refunded(conn, order["id"])
    remaining = order["total_cents"] - refunded
    base = {
        "order_id": order["id"],
        "order_total_cents": order["total_cents"],
        "already_refunded_cents": refunded,
        "max_refundable_cents": 0,
    }
    if order["status"] != "delivered":
        hint = (" It is still processing, so it can be cancelled instead."
                if order["status"] == "processing" else "")
        return base | {"eligible": False,
                       "reason": f"Order status is '{order['status']}'; only delivered orders can be refunded.{hint}"}
    days = (now_utc() - datetime.fromisoformat(order["delivered_at"])).days
    window = ctx.settings.refund_window_days
    if days > window:
        return base | {"eligible": False,
                       "reason": f"Delivered {days} days ago, outside the {window}-day refund window."}
    if remaining <= 0:
        return base | {"eligible": False, "reason": "Order has already been fully refunded."}
    threshold = ctx.settings.refund_approval_threshold_cents
    return base | {
        "eligible": True,
        "max_refundable_cents": remaining,
        "days_since_delivery": days,
        "needs_supervisor_approval_above_cents": threshold,
        "reason": f"Within the {window}-day window. Up to {_money(remaining)} can be refunded.",
    }


# --- read tools -------------------------------------------------------------

class GetOrderArgs(BaseModel):
    order_id: str = OrderId


def get_order(args: GetOrderArgs, ctx: ToolContext) -> dict:
    with connect(ctx.db_path) as conn:
        order = _order_or_error(conn, args.order_id, ctx)
        return dict(order) | {"refunded_cents": _refunded(conn, order["id"])}


class ListOrdersArgs(BaseModel):
    status: Literal["any", "processing", "shipped", "delivered", "cancelled"] = Field(
        description="Filter by status. Use 'any' for all orders.")
    limit: int = Field(ge=1, le=20, description="How many orders to return, 1 to 20. Newest first.")


def list_orders(args: ListOrdersArgs, ctx: ToolContext) -> dict:
    sql = "SELECT id, item, total_cents, status, placed_at FROM orders WHERE customer_id = ?"
    params: list = [ctx.customer_id]
    if args.status != "any":
        sql += " AND status = ?"
        params.append(args.status)
    sql += " ORDER BY placed_at DESC LIMIT ?"
    params.append(args.limit)
    with connect(ctx.db_path) as conn:
        return {"orders": [dict(r) for r in conn.execute(sql, params)]}


class SearchKbArgs(BaseModel):
    query: str = Field(min_length=2, max_length=200,
                       description="Keywords describing the policy question, e.g. 'refund timing card'.")


def search_knowledge_base(args: SearchKbArgs, ctx: ToolContext) -> dict:
    words = {w for w in args.query.lower().split() if len(w) > 2}
    with connect(ctx.db_path) as conn:
        articles = [dict(r) for r in conn.execute("SELECT * FROM kb_articles")]
    scored = []
    for a in articles:
        text = f"{a['title']} {a['body']}".lower()
        score = sum(text.count(w) for w in words)
        if score:
            scored.append((score, a))
    scored.sort(key=lambda s: -s[0])
    return {"articles": [a for _, a in scored[:3]],
            "note": None if scored else "No matching article. Do not guess policy; escalate instead."}


class EligibilityArgs(BaseModel):
    order_id: str = OrderId


def check_refund_eligibility(args: EligibilityArgs, ctx: ToolContext) -> dict:
    with connect(ctx.db_path) as conn:
        return _eligibility(conn, _order_or_error(conn, args.order_id, ctx), ctx)


# --- write tools ------------------------------------------------------------

class IssueRefundArgs(BaseModel):
    order_id: str = OrderId
    amount_cents: int = Field(gt=0, description="Refund amount in cents. Must be greater than 0 "
                              "and no more than max_refundable_cents from check_refund_eligibility.")
    reason: str = Field(min_length=3, max_length=300, description="The customer's reason, in one sentence.")


def issue_refund(args: IssueRefundArgs, ctx: ToolContext) -> dict:
    with connect(ctx.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")  # serialise concurrent refunds on the same order
        prior = conn.execute(
            "SELECT id, amount_cents FROM refunds WHERE idempotency_key = ?", (ctx.tool_use_id,)
        ).fetchone()
        if prior:
            return {"refund_id": prior["id"], "amount_cents": prior["amount_cents"],
                    "status": "already_issued"}
        order = _order_or_error(conn, args.order_id, ctx)
        check = _eligibility(conn, order, ctx)
        if not check["eligible"]:
            raise ToolError(f"Refund refused: {check['reason']} Do not retry.")
        if args.amount_cents > check["max_refundable_cents"]:
            raise ToolError(
                f"Refund refused: {_money(args.amount_cents)} exceeds the refundable balance of "
                f"{_money(check['max_refundable_cents'])}. Retry with a smaller amount only if the "
                "customer agrees."
            )
        cur = conn.execute(
            "INSERT INTO refunds (order_id, amount_cents, reason, idempotency_key, created_at) "
            "VALUES (?,?,?,?,?)",
            (order["id"], args.amount_cents, args.reason, ctx.tool_use_id, iso(now_utc())),
        )
        return {"refund_id": cur.lastrowid, "order_id": order["id"],
                "amount_cents": args.amount_cents, "status": "issued"}


def refund_approval_reason(args: IssueRefundArgs, ctx: ToolContext) -> str | None:
    threshold = ctx.settings.refund_approval_threshold_cents
    if args.amount_cents > threshold:
        return f"Refund of {_money(args.amount_cents)} is above the {_money(threshold)} auto-approval limit."
    return None


class CancelOrderArgs(BaseModel):
    order_id: str = OrderId
    reason: str = Field(min_length=3, max_length=300, description="Why the customer is cancelling.")


def cancel_order(args: CancelOrderArgs, ctx: ToolContext) -> dict:
    with connect(ctx.db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        order = _order_or_error(conn, args.order_id, ctx)
        if order["status"] == "cancelled":
            return {"order_id": order["id"], "status": "cancelled", "note": "Already cancelled."}
        if order["status"] != "processing":
            raise ToolError(
                f"Cannot cancel: order is '{order['status']}'. Only processing orders can be "
                "cancelled. For a delivered order, check refund eligibility instead."
            )
        conn.execute("UPDATE orders SET status = 'cancelled' WHERE id = ?", (order["id"],))
        return {"order_id": order["id"], "status": "cancelled"}


class EscalateArgs(BaseModel):
    summary: str = Field(min_length=10, max_length=600,
                         description="What the customer needs and what you already tried, so the "
                         "human does not have to ask again.")
    priority: Literal["low", "normal", "urgent"] = Field(
        description="'urgent' only for safety issues or a customer who was charged incorrectly.")


def escalate_to_human(args: EscalateArgs, ctx: ToolContext) -> dict:
    with connect(ctx.db_path) as conn:
        prior = conn.execute(
            "SELECT id FROM tickets WHERE idempotency_key = ?", (ctx.tool_use_id,)).fetchone()
        if prior:
            return {"ticket_id": prior["id"], "status": "already_open"}
        cur = conn.execute(
            "INSERT INTO tickets (customer_id, summary, priority, idempotency_key, created_at) "
            "VALUES (?,?,?,?,?)",
            (ctx.customer_id, args.summary, args.priority, ctx.tool_use_id, iso(now_utc())),
        )
        return {"ticket_id": cur.lastrowid, "status": "open",
                "expected_response": "within 4 hours" if args.priority == "urgent" else "within 1 business day"}


def build_registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(Tool(
        "get_order",
        "Look up one order on the signed-in customer's account: item, total, status, dates and "
        "amount already refunded. Use when the customer mentions a specific order id.",
        GetOrderArgs, get_order))
    reg.register(Tool(
        "list_orders",
        "List the signed-in customer's recent orders. Use when the customer refers to an order "
        "without giving its id (\"my last order\", \"the headphones\").",
        ListOrdersArgs, list_orders))
    reg.register(Tool(
        "search_knowledge_base",
        "Search the store's policy articles (returns, refund timing, shipping, cancellations, "
        "warranty). Always use this before stating a policy; do not answer policy from memory.",
        SearchKbArgs, search_knowledge_base))
    reg.register(Tool(
        "check_refund_eligibility",
        "Check whether an order can be refunded and the maximum refundable amount. Always call "
        "this before issue_refund.",
        EligibilityArgs, check_refund_eligibility))
    reg.register(Tool(
        "issue_refund",
        "Refund money to the customer for a delivered order. Only call after "
        "check_refund_eligibility says the order is eligible and the customer has clearly asked "
        "for the refund. Large refunds pause for supervisor approval; the result tells you "
        "whether the refund was issued or denied.",
        IssueRefundArgs, issue_refund, read_only=False, approval_reason=refund_approval_reason))
    reg.register(Tool(
        "cancel_order",
        "Cancel an order that is still processing. Only call when the customer has clearly asked "
        "to cancel that order.",
        CancelOrderArgs, cancel_order, read_only=False))
    reg.register(Tool(
        "escalate_to_human",
        "Open a ticket for a human agent. Use for warranty claims, anything the other tools "
        "cannot do, or when the customer asks for a person.",
        EscalateArgs, escalate_to_human, read_only=False))
    return reg
