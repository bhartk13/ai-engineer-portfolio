"""Service rules, pinned as they behave today.

R-numbers refer to the rules list in FINDINGS.md. Tests named test_finding_*
pin behavior that contradicts the README: the one defect left open on purpose
(G1, infinite and NaN prices). They are the input for the next task.
"""
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

import service
from service import Conflict, Invalid, NotFound

FIELD = {"products": "name", "offerings": "name", "skus": "sku_code"}


@pytest.fixture
def offering():
    """Product 'Cloud Storage' with offering 'Business Plan': a parent for the tests."""
    product = service.create("products", {"name": "Cloud Storage"})
    return service.create("offerings", {"name": "Business Plan"}, product["id"])


def make(entity, value, offering):
    """Create a record at any level from just its identifying value."""
    parent_id = {"products": None, "offerings": offering["product_id"], "skus": offering["id"]}[entity]
    return service.create(entity, {FIELD[entity]: value}, parent_id)


# ---------- R1 trimming, R2 capitalization, R3 SKU codes as given ----------

@pytest.mark.parametrize("entity, typed, stored", [
    ("products",  "  Data Lake  ", "Data Lake"),   # R1
    ("offerings", "  Team Plan  ", "Team Plan"),   # R1
    ("skus",      "  CS-1  ",      "CS-1"),        # R1
    ("products",  "data lake",     "Data Lake"),   # R2
    ("offerings", "PRO max",       "PRO Max"),     # R2: rest of the word kept
    ("skus",      "cs-biz-1tb",    "cs-biz-1tb"),  # R3
])
def test_value_is_stored_as(offering, entity, typed, stored):
    assert make(entity, typed, offering)[FIELD[entity]] == stored


def test_rename_is_capitalized_too(offering):  # R2 on update
    renamed = service.update("products", offering["product_id"], {"name": "data lake"})
    assert renamed["name"] == "Data Lake"


# ---------- R4, R5, R6 uniqueness in three scopes ----------

@pytest.mark.parametrize("entity, first, second", [
    ("products",  "Data Lake", " data LAKE "),  # R4: across all products
    ("offerings", "Team Plan", " team PLAN "),  # R5: within one product
    ("skus",      "CS-1",      " cs-1 "),       # R6: across all SKUs
])
def test_duplicate_ignoring_case_is_rejected(offering, entity, first, second):
    make(entity, first, offering)
    with pytest.raises(Conflict):
        make(entity, second, offering)


def test_offering_name_can_repeat_in_another_product(offering):  # R5 scope
    other = service.create("products", {"name": "Database"})
    assert service.create("offerings", {"name": "business plan"}, other["id"])["name"] == "Business Plan"


def test_rename_cannot_collide(offering):  # R4 on update
    other = service.create("products", {"name": "Database"})
    with pytest.raises(Conflict):
        service.update("products", other["id"], {"name": "cloud STORAGE"})


# ---------- R7 negative values, R8 whole quantities ----------

@pytest.mark.parametrize("bad", [
    {"price": -1},       # R7
    {"price": -0.01},    # R7
    {"quantity": -1},    # R7
    {"quantity": 1.5},   # R8
])
def test_bad_number_is_rejected_on_create_and_update(offering, bad):
    with pytest.raises(Invalid):
        service.create("skus", {"sku_code": "CS-BAD", **bad}, offering["id"])
    sku = service.create("skus", {"sku_code": "CS-OK"}, offering["id"])
    with pytest.raises(Invalid):
        service.update("skus", sku["id"], bad)


# ---------- R9 exact-match lookup ----------

def test_find_ignores_case_and_spaces(offering):
    assert service.find("products", "  cloud STORAGE ")["id"] == offering["product_id"]


def test_find_needs_the_whole_name(offering):
    with pytest.raises(NotFound):
        service.find("products", "Cloud")


def test_find_refuses_to_guess_between_two_matches(offering):
    other = service.create("products", {"name": "Database"})
    service.create("offerings", {"name": "Business Plan"}, other["id"])
    with pytest.raises(Conflict):
        service.find("offerings", "business plan")
    assert service.find("offerings", "business plan", other["id"])["product_id"] == other["id"]


# ---------- R4 beyond ASCII, R4-R6 under concurrency (was G2) ----------

def test_accented_names_differing_only_in_case_are_duplicates():
    service.create("products", {"name": "CAFÉ"})
    with pytest.raises(Conflict):
        service.create("products", {"name": "Café"})
    assert service.find("products", "café")["name"] == "CAFÉ"


def test_concurrent_duplicate_creates_save_only_one():
    spellings = ["Race Probe", "race probe", "RACE PROBE", "rACE pROBE"] * 4
    start = threading.Barrier(len(spellings))

    def attempt(name):
        start.wait()
        try:
            service.create("products", {"name": name})
            return "created"
        except Conflict:
            return "conflict"

    for _ in range(5):  # a race needs a few rounds to show up
        with ThreadPoolExecutor(len(spellings)) as pool:
            outcomes = list(pool.map(attempt, spellings))
        assert outcomes.count("created") == 1, outcomes
        product = service.find("products", "race probe")  # exactly one, or find() raises
        service.delete("products", product["id"])
        start.reset()


# ---------- R10 cascade, R12 tree is one consistent read (were G3, G4) ----------

def test_delete_cascades_on_a_connection_without_the_foreign_key_pragma(offering, db):
    service.create("skus", {"sku_code": "CS-1"}, offering["id"])
    raw = sqlite3.connect(db / "inventory.db")  # not service.connect(): foreign_keys is OFF
    raw.execute("DELETE FROM products WHERE id = ?", (offering["product_id"],))
    raw.commit()
    raw.close()
    assert service.list_all("offerings") == []
    assert service.list_all("skus") == []


def test_tree_nests_offerings_and_skus(offering):
    empty = service.create("offerings", {"name": "Personal Plan"}, offering["product_id"])
    first = service.create("skus", {"sku_code": "CS-1", "price": 10, "quantity": 2}, offering["id"])
    second = service.create("skus", {"sku_code": "CS-2"}, offering["id"])
    assert service.tree(offering["product_id"]) == {
        "id": offering["product_id"], "name": "Cloud Storage", "description": "",
        "offerings": [{**offering, "skus": [first, second]}, {**empty, "skus": []}],
    }
    with pytest.raises(NotFound):
        service.tree(999)


def test_tree_is_read_in_one_query(offering, monkeypatch):
    service.create("skus", {"sku_code": "CS-1"}, offering["id"])
    statements = []
    real_connect = sqlite3.connect

    def traced(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(lambda sql: statements.append(sql) if "SELECT" in sql else None)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    service.tree(offering["product_id"])
    assert len(statements) == 1, statements


# ---------- findings: current behavior that contradicts the README (G1, open) ----------

def test_finding_infinite_price_is_accepted(offering):
    sku = service.create("skus", {"sku_code": "CS-INF", "price": float("inf")}, offering["id"])
    assert sku["price"] == float("inf")


def test_finding_nan_price_is_reported_as_conflict(offering):
    with pytest.raises(Conflict):
        service.create("skus", {"sku_code": "CS-NAN", "price": float("nan")}, offering["id"])
