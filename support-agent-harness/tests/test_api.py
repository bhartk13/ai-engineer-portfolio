"""HTTP layer, end to end, using the keyword-driven demo model."""
import json

import pytest
from fastapi.testclient import TestClient

from app.db import connect
from app.server import create_app


@pytest.fixture
def client(settings):
    with TestClient(create_app(settings)) as c:
        yield c


def sse(response) -> list[dict]:
    assert response.status_code == 200, response.text
    return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]


def start(client, customer="C-1001") -> str:
    return client.post("/api/sessions", json={"customer_id": customer}).json()["session_id"]


def test_config_and_health(client):
    assert client.get("/healthz").json() == {"ok": True}
    cfg = client.get("/api/config").json()
    assert cfg["demo_mode"] is True and len(cfg["customers"]) == 2
    assert "<title>" in client.get("/").text


def test_order_lookup_streams_events(client):
    sid = start(client)
    events = sse(client.post(f"/api/sessions/{sid}/messages", json={"text": "Where is ORD-5002?"}))
    kinds = [e["type"] for e in events]
    assert "tool_call" in kinds and "tool_result" in kinds and kinds[-1] == "done"


def test_refund_approval_flow_over_http(client, settings):
    sid = start(client)
    events = sse(client.post(f"/api/sessions/{sid}/messages", json={"text": "Please refund ORD-5001"}))
    pending = events[-1]
    assert pending["type"] == "approval_required"
    assert client.get(f"/api/sessions/{sid}").json()["pending"][0]["name"] == "issue_refund"

    call_id = pending["calls"][0]["id"]
    events = sse(client.post(f"/api/sessions/{sid}/approvals", json={"decisions": {call_id: True}}))
    assert events[-1]["type"] == "done"
    with connect(settings.db_path) as conn:
        assert conn.execute("SELECT SUM(amount_cents) FROM refunds").fetchone()[0] == 12900
    assert client.post(f"/api/sessions/{sid}/approvals", json={"decisions": {}}).status_code == 409


def test_errors(client):
    assert client.post("/api/sessions", json={"customer_id": "nope"}).status_code == 404
    assert client.post("/api/sessions/missing/messages", json={"text": "hi"}).status_code == 404
    sid = start(client)
    assert client.post(f"/api/sessions/{sid}/messages", json={"text": ""}).status_code == 422
    assert client.post(f"/api/sessions/{sid}/messages", json={"text": "x" * 5000}).status_code == 413
