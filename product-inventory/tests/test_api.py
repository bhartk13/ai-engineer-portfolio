"""The REST layer and the agents' tools, without calling a model."""
import asyncio
from types import SimpleNamespace

import pytest

import service

JSON = {"Content-Type": "application/json"}


@pytest.fixture
def offering(client):
    tree = client.post("/products/bulk", json={
        "name": "Cloud Storage", "offerings": [{"name": "Business Plan"}]}).json()
    return tree["offerings"][0]


@pytest.mark.parametrize("price", ["-1", "NaN", '"ten"'])
def test_bad_price_answers_422_and_saves_nothing(client, offering, price):
    body = '{"sku_code": "CS-BAD", "price": %s}' % price
    response = client.post(f"/offerings/{offering['id']}/skus", content=body, headers=JSON)
    assert response.status_code == 422
    assert response.json()["detail"][0]["loc"] == ["body", "price"]
    assert service.list_all("skus") == []


def test_finding_infinite_price_is_saved_and_breaks_reads(client, offering):  # G1, open
    body = '{"sku_code": "CS-INF", "price": Infinity}'
    with pytest.raises(ValueError, match="not JSON compliant"):  # what the server turns into a 500
        client.post(f"/offerings/{offering['id']}/skus", content=body, headers=JSON)
    assert [s["price"] for s in service.list_all("skus")] == [float("inf")]
    with pytest.raises(ValueError, match="not JSON compliant"):
        client.get(f"/products/{offering['product_id']}/tree")


@pytest.fixture
def agents(monkeypatch):
    pytest.importorskip("anthropic")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "not-a-real-key")  # importing builds a client; nothing is sent
    import agents
    return agents


def test_read_source_returns_numbered_lines(agents):
    assert agents.read_source("service.py").splitlines()[0] == '   1  """Product Inventory: data layer and business rules.'


@pytest.mark.parametrize("file", [".env", "agents.py", "../README.md", "/etc/passwd"])
def test_read_source_refuses_other_files(agents, file):
    with pytest.raises(service.Invalid):
        agents.read_source(file)


def test_only_the_reviewer_reads_source_and_no_one_but_the_editor_deletes(agents):
    assert [w for w, spec in agents.WORKERS.items() if "read_source" in spec["tools"]] == ["reviewer"]
    assert [w for w, spec in agents.WORKERS.items() if "delete_record" in spec["tools"]] == ["editor"]
    assert not set(agents.WORKERS["analyst"]["tools"]) & set(agents.WRITE_TOOLS)


# ---------- trajectory: a scripted model in place of the real one ----------

def says(text):
    return SimpleNamespace(type="text", text=text)


def calls(name, **arguments):
    return SimpleNamespace(type="tool_use", id=f"call-{name}", name=name, input=arguments)


def test_a_request_leaves_a_trajectory_of_every_step(agents, tmp_path, monkeypatch, capsys):
    script = iter([
        [says("I will ask the reviewer."), calls("delegate_task", worker="reviewer", task="Audit every SKU.")],
        [calls("list_records", entity="skus"), calls("find_record", entity="skus", value="NOPE")],
        [says("No issues.")],
        [says("Nothing needs changing.")],
    ])

    async def create(**request):
        return SimpleNamespace(content=next(script))

    monkeypatch.setattr(agents, "client", SimpleNamespace(messages=SimpleNamespace(create=create)))
    monkeypatch.setenv("TRAJECTORY_DIR", str(tmp_path / "logs"))

    reply = asyncio.run(agents.orchestrate("Double-check the values of every SKU", on_event=lambda event: None))

    assert reply == "Nothing needs changing."
    [log] = (tmp_path / "logs").glob("*_double-check-the-values-of-every-sku.md")
    assert str(log) in capsys.readouterr().err
    steps = [line.split(" ", 2)[2] for line in log.read_text().splitlines() if line.startswith("## ")]
    assert steps == [
        "user: request",
        "orchestrator: says",
        "orchestrator: delegates to reviewer",
        "reviewer: tool list_records",
        "reviewer: tool find_record (failed)",
        "reviewer: reports back",
        "orchestrator: final answer",
    ]
    assert "Error: no sku with sku_code 'NOPE'" in log.read_text()
