# Rules

| ID  | Rule (from README)                                    | Enforced by |
|-----|-------------------------------------------------------|-------------|
| R1  | Names and SKU codes are trimmed                       | Python only |
| R2  | Product and offering names capitalized per word       | Python only |
| R3  | SKU codes stored as given                             | Python only |
| R4  | Product names unique, ignoring case                   | Python, under SQLite's write lock (SQLite's own UNIQUE: exact match only) |
| R5  | Offering names unique within a product, ignoring case | Python, under SQLite's write lock (SQLite's own UNIQUE: exact match only) |
| R6  | SKU codes unique, ignoring case                       | Python, under SQLite's write lock (SQLite's own UNIQUE: exact match only) |
| R7  | Price and quantity not negative                       | Python and SQLite |
| R8  | Quantity is a whole number                            | Python only |
| R9  | Lookup by name matches exactly one record             | Python only |
| R10 | Deleting a parent removes its children                | SQLite triggers (any connection) and foreign keys |
| R11 | Bulk create is all-or-nothing                         | Python transaction |
| R12 | A product tree is one consistent read                 | One SQL query |

# Gaps

| ID | Gap | Status |
|----|-----|--------|
| G1 | Infinity and NaN pass the price check (`value < 0` is the only test). Infinity is saved and then breaks every read of that SKU with a 500. NaN is refused, but by accident: 422 from the API's `ge=0`, and a misleading conflict error from the service. | **Open, on purpose**: the demo defect. Pinned by the two `test_finding_*` tests. Repro in the README. |
| G2 | Case-insensitive uniqueness was a SELECT then an INSERT with no lock between them, so two concurrent requests could both succeed. The comparison also used SQLite's `lower()`, which only folds A-Z, so "CAFÉ" and "Café" were both saved. | Fixed. Writes open with `BEGIN IMMEDIATE` (`connect(write=True)`), so check and insert are one step; names are compared with Python's `casefold()` through a `fold()` SQL function. |
| G3 | Cascades depended on a per-connection PRAGMA; a connection that skipped `connect()` left orphans. | Fixed. Delete triggers cascade on every connection. |
| G4 | `tree()` read the product, its offerings, and each offering's SKUs in separate queries on separate connections (1 + 1 + N), so a write landing in between could produce a tree that never existed. | Fixed. One LEFT JOIN query. |

# Left over in an existing database

The fixes stop new bad data; they do not clean up what an older run already
saved. A database used for the earlier race experiments can still hold
case-insensitive duplicates, and `find` (and the agents' `find_record`) will
refuse to pick between them. Delete `inventory.db` to start clean.
