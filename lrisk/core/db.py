"""Domain-agnostic data model.

Five core entities (Item, Demand, Supply, Supplier, Action) plus supporting tables:
- supply_history: past orders per supplier and item class, used for lead-time forecasting
- inventory: stock on hand that could cover a demand (directly or as a substitute)
- external_signals: monthly market series fetched from approved internet sources (context only)
- imports: one row per data import, so every imported row can be traced to its source file

Nothing here knows about valves or pipe. Domain-specific attributes live in items.attrs_json,
and their meaning comes from the domain pack.
"""
import sqlite3
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
    item_id     TEXT PRIMARY KEY,
    pack        TEXT NOT NULL,          -- which domain pack interprets this item
    item_class  TEXT NOT NULL,          -- pack taxonomy class, e.g. VALVE_GATE
    description TEXT NOT NULL,
    attrs_json  TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS imports (
    import_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    source_id   TEXT NOT NULL,          -- id in lrisk/etl/sources.json
    mapping_sha TEXT NOT NULL,          -- which approved mapping turned raw rows into these rows
    raw_sha256  TEXT NOT NULL,          -- hash of the raw file as fetched
    raw_path    TEXT,
    fetched_at  TEXT NOT NULL,
    loaded_at   TEXT NOT NULL DEFAULT (datetime('now')),
    rows_read   INTEGER NOT NULL,
    rows_loaded INTEGER NOT NULL,
    approved_by TEXT
);

CREATE TABLE IF NOT EXISTS suppliers (
    supplier_id TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    country     TEXT,
    import_id   INTEGER REFERENCES imports(import_id)   -- NULL = not imported (e.g. generated)
);

CREATE TABLE IF NOT EXISTS demands (
    demand_id TEXT PRIMARY KEY,
    project   TEXT NOT NULL,
    area      TEXT,                     -- location / work area / store
    item_id   TEXT NOT NULL REFERENCES items(item_id),
    qty       REAL NOT NULL,
    uom       TEXT NOT NULL,
    need_by   TEXT NOT NULL,            -- ISO date
    notes     TEXT
);

CREATE TABLE IF NOT EXISTS supplies (
    supply_id     TEXT PRIMARY KEY,
    demand_id     TEXT NOT NULL REFERENCES demands(demand_id),
    item_id       TEXT NOT NULL REFERENCES items(item_id),
    supplier_id   TEXT NOT NULL REFERENCES suppliers(supplier_id),
    qty           REAL,                 -- qty on this PO; NULL = covers the whole demand. A demand may
                                        --   have several POs (split orders); any uncovered qty is unordered.
    po_date       TEXT NOT NULL,
    promised_date TEXT NOT NULL,
    eta           TEXT,                 -- latest supplier-reported ETA, if any
    status        TEXT NOT NULL,        -- ORDERED | IN_PRODUCTION | SHIPPED | DELIVERED
    notes         TEXT
);

CREATE TABLE IF NOT EXISTS supply_history (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    supplier_id        TEXT NOT NULL REFERENCES suppliers(supplier_id),
    item_class         TEXT NOT NULL,
    po_date            TEXT NOT NULL,
    promised_lead_days INTEGER NOT NULL,
    actual_lead_days   INTEGER NOT NULL,
    import_id          INTEGER REFERENCES imports(import_id),
    source_row         TEXT                -- row number in the raw file, for tracing back
);

CREATE TABLE IF NOT EXISTS external_signals (
    series_id  TEXT NOT NULL,              -- e.g. GSCPI, PCU332919332919
    period     TEXT NOT NULL,              -- ISO date, first day of the month
    value      REAL NOT NULL,
    import_id  INTEGER REFERENCES imports(import_id),
    source_row TEXT,
    PRIMARY KEY (series_id, period)
);

CREATE TABLE IF NOT EXISTS inventory (
    item_id       TEXT NOT NULL REFERENCES items(item_id),
    location      TEXT NOT NULL,
    qty_available REAL NOT NULL,
    PRIMARY KEY (item_id, location)
);

CREATE TABLE IF NOT EXISTS actions (
    action_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    demand_id   TEXT NOT NULL REFERENCES demands(demand_id),
    action_type TEXT NOT NULL,
    rationale   TEXT NOT NULL,
    details     TEXT,
    status      TEXT NOT NULL,          -- APPROVED (gate passed) | DONE | CANCELLED
    approved_by TEXT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE INDEX IF NOT EXISTS ix_demands_project ON demands(project, need_by);
CREATE INDEX IF NOT EXISTS ix_supplies_demand ON supplies(demand_id);
CREATE INDEX IF NOT EXISTS ix_hist ON supply_history(supplier_id, item_class);
"""


@contextmanager
def connect(path: str):
    # One connection per call: tools run in parallel threads, and sqlite connections
    # must not be shared across threads. Commits on success, rolls back on error, always closes.
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(path: str) -> None:
    with connect(path) as c:
        c.executescript(SCHEMA)


def require_schema(path: str) -> None:
    """Fail with an actionable message if the database is missing or was built by an older version."""
    if not Path(path).exists():
        raise SystemExit(f"No database at {path}. Run: python -m lrisk.cli init --db {path}")
    with connect(path) as c:
        cols = {r["name"] for r in c.execute("PRAGMA table_info(supplies)")}
        hist = {r["name"] for r in c.execute("PRAGMA table_info(supply_history)")}
    if "qty" not in cols or "import_id" not in hist:
        raise SystemExit(f"{path} was built with an older schema. Rebuild it: python -m lrisk.cli init --db {path}")


def get_meta(path: str, key: str, default=None):
    with connect(path) as c:
        row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default
