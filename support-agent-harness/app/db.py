"""SQLite: the shop's data, conversation state, and the tool audit log.

One short-lived connection per operation keeps this safe to call from worker
threads. Swap for Postgres plus a pool when you outgrow a single node.
"""
from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, email TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS orders (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    item TEXT NOT NULL,
    total_cents INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('processing','shipped','delivered','cancelled')),
    placed_at TEXT NOT NULL,
    delivered_at TEXT
);
CREATE TABLE IF NOT EXISTS refunds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL REFERENCES orders(id),
    amount_cents INTEGER NOT NULL CHECK (amount_cents > 0),
    reason TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    customer_id TEXT NOT NULL,
    summary TEXT NOT NULL,
    priority TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kb_articles (
    id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    state_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tool_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    session_id TEXT NOT NULL,
    tool_use_id TEXT NOT NULL,
    tool TEXT NOT NULL,
    input_json TEXT NOT NULL,
    outcome TEXT NOT NULL,      -- ok | error | approved | denied
    duration_ms INTEGER
);
"""

KB = [
    ("returns", "Returns and refunds",
     "Delivered items can be refunded within 30 days of delivery. Refunds go back to the "
     "original payment method. Partial refunds are allowed. Refunds over $50 are reviewed "
     "by a supervisor before they are issued."),
    ("refund-timing", "How long refunds take",
     "Once issued, a refund reaches a card in 5 to 7 business days and a wallet in 1 to 2 "
     "business days."),
    ("shipping", "Shipping times",
     "Standard shipping takes 3 to 6 business days. Express takes 1 to 2 business days. "
     "Tracking updates can lag by up to 24 hours."),
    ("cancellations", "Cancelling an order",
     "An order can be cancelled free of charge while it is still processing. Once it has "
     "shipped it cannot be cancelled; wait for delivery and request a refund instead."),
    ("warranty", "Warranty",
     "Electronics carry a 12-month warranty against manufacturing defects. Accidental "
     "damage is not covered. Warranty claims are handled by a human specialist."),
]


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


@contextmanager
def connect(path: str):
    conn = sqlite3.connect(path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(path: str, seed: bool = True) -> None:
    with connect(path) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        if seed and conn.execute("SELECT COUNT(*) FROM customers").fetchone()[0] == 0:
            _seed(conn)


def _seed(conn: sqlite3.Connection) -> None:
    """Dates are relative to today so the demo scenarios never go stale."""
    now = now_utc()

    def ago(days: int) -> str:
        return iso(now - timedelta(days=days))

    conn.executemany(
        "INSERT INTO customers VALUES (?,?,?)",
        [("C-1001", "Asha Rao", "asha@example.com"),
         ("C-1002", "Ben Carter", "ben@example.com")],
    )
    conn.executemany(
        "INSERT INTO orders VALUES (?,?,?,?,?,?,?)",
        [
            ("ORD-5001", "C-1001", "Wireless headphones", 12900, "delivered", ago(9), ago(5)),
            ("ORD-5002", "C-1001", "USB-C cable (2 m)", 4250, "shipped", ago(3), None),
            ("ORD-5003", "C-1001", "Mechanical keyboard", 8999, "delivered", ago(52), ago(45)),
            ("ORD-5004", "C-1001", "Phone case", 2400, "processing", ago(1), None),
            ("ORD-5005", "C-1001", "Screen protector", 3500, "delivered", ago(14), ago(10)),
            ("ORD-6001", "C-1002", "4K monitor", 31000, "delivered", ago(8), ago(4)),
        ],
    )
    conn.executemany("INSERT INTO kb_articles VALUES (?,?,?)", KB)
