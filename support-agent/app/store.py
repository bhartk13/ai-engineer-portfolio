"""Conversation state, persisted so a turn paused for approval survives a restart."""
from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field

from .db import connect, iso, now_utc


def _empty_usage() -> dict:
    return {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 0,
            "cache_read_input_tokens": 0, "cost_usd": 0.0, "model_calls": 0, "tool_calls": 0}


@dataclass
class Session:
    id: str
    customer_id: str
    customer_name: str
    messages: list[dict] = field(default_factory=list)
    # Set while a turn is paused: {"order": [tool_use ids], "results": {id: block},
    #                             "calls": [{id, name, input, reason}]}
    pending: dict | None = None
    usage: dict = field(default_factory=_empty_usage)


class SessionStore:
    def __init__(self, db_path: str):
        self.db_path = db_path

    def create(self, customer_id: str) -> Session:
        with connect(self.db_path) as conn:
            row = conn.execute("SELECT name FROM customers WHERE id = ?", (customer_id,)).fetchone()
        if row is None:
            raise KeyError(customer_id)
        session = Session(id=uuid.uuid4().hex, customer_id=customer_id, customer_name=row["name"])
        self.save(session)
        return session

    def get(self, session_id: str) -> Session | None:
        with connect(self.db_path) as conn:
            row = conn.execute("SELECT state_json FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return Session(**json.loads(row["state_json"])) if row else None

    def save(self, session: Session) -> None:
        with connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO sessions (id, customer_id, state_json, updated_at) VALUES (?,?,?,?) "
                "ON CONFLICT(id) DO UPDATE SET state_json = excluded.state_json, "
                "updated_at = excluded.updated_at",
                (session.id, session.customer_id, json.dumps(asdict(session)), iso(now_utc())),
            )

    def audit(self, session_id: str, tool_use_id: str, tool: str, tool_input: dict,
              outcome: str, duration_ms: int | None = None) -> None:
        with connect(self.db_path) as conn:
            conn.execute(
                "INSERT INTO tool_audit (at, session_id, tool_use_id, tool, input_json, outcome, "
                "duration_ms) VALUES (?,?,?,?,?,?,?)",
                (iso(now_utc()), session_id, tool_use_id, tool, json.dumps(tool_input), outcome,
                 duration_ms),
            )
