import pytest
from fastapi.testclient import TestClient
import service

@pytest.fixture(autouse=True)
def db(tmp_path, monkeypatch):
    monkeypatch.setenv("INVENTORY_DB", str(tmp_path / "inventory.db"))
    service.init_db()
    return tmp_path


@pytest.fixture
def client(db):
    import main
    return TestClient(main.app)

@pytest.fixture
def counts():
    def _counts():
        with service.connect() as conn:
            return {
                "products": conn.execute("SELECT COUNT(*) FROM products").fetchone()[0],
                "offerings": conn.execute("SELECT COUNT(*) FROM offerings").fetchone()[0],
            }
    return _counts