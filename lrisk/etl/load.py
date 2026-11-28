"""Load: write checked records into the database in one transaction.

- All or nothing: if any check fails, the transaction rolls back and the database is unchanged.
- Re-importing a source replaces that source's earlier rows, so imports never duplicate.
- Every row keeps import_id and source_row, and the imports table keeps the raw file's hash.
"""
from __future__ import annotations

import os
from pathlib import Path

from lrisk.core.db import connect, init_db
from lrisk.etl.sources import Raw


class LoadError(Exception):
    pass


def ensure_db(db: str, history_only: bool) -> None:
    """Create a history-only database (for test datasets) if it does not exist yet."""
    if Path(db).exists():
        return
    if not history_only:
        raise LoadError(f"No database at {db}. Run: python -m lrisk.cli init --db {db}")
    Path(db).parent.mkdir(parents=True, exist_ok=True)
    init_db(db)
    with connect(db) as c:
        c.execute("INSERT OR REPLACE INTO meta VALUES ('contents', 'history-only')")


def allowed_classes(db: str) -> set[str] | None:
    """Item classes the database already knows. None means any class is accepted (history-only database)."""
    with connect(db) as c:
        row = c.execute("SELECT value FROM meta WHERE key='contents'").fetchone()
        if row and row["value"] == "history-only":
            return None
        classes = {r[0] for r in c.execute("SELECT DISTINCT item_class FROM items")}
    if not classes:
        return None
    try:
        from lrisk.core.db import get_meta
        from lrisk.packs.base import load_pack
        classes |= set(load_pack(get_meta(db, "pack", "piping")).taxonomy())
    except Exception:
        pass
    return classes


def load(db: str, raw: Raw, target: str, records: list[dict], mapping_sha: str, approved_by: str) -> dict:
    if not records:
        raise LoadError("Nothing to load: every row was filtered out or rejected.")
    with connect(db) as c:
        cur = c.execute(
            "INSERT INTO imports(source_id, mapping_sha, raw_sha256, raw_path, fetched_at, rows_read, rows_loaded, approved_by) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (raw.source_id, mapping_sha, raw.sha256, os.path.relpath(raw.path), raw.fetched_at, len(raw.rows),
             len(records), approved_by))
        import_id = cur.lastrowid
        prior = [r[0] for r in c.execute("SELECT import_id FROM imports WHERE source_id=? AND import_id<>?",
                                         (raw.source_id, import_id))]
        replaced = 0
        if target == "supply_history":
            if prior:
                q = ",".join("?" * len(prior))
                replaced = c.execute(f"DELETE FROM supply_history WHERE import_id IN ({q})", prior).rowcount
            seen = {}
            for r in records:
                seen[r["supplier_id"]] = (r["supplier_name"], r.get("supplier_country"))
            for sid, (name, country) in seen.items():
                c.execute("""INSERT INTO suppliers(supplier_id, name, country, import_id) VALUES (?,?,?,?)
                             ON CONFLICT(supplier_id) DO UPDATE SET name=excluded.name,
                               country=COALESCE(excluded.country, suppliers.country), import_id=excluded.import_id""",
                          (sid, name, country, import_id))
            c.executemany(
                "INSERT INTO supply_history(supplier_id, item_class, po_date, promised_lead_days, actual_lead_days, "
                "import_id, source_row) VALUES (?,?,?,?,?,?,?)",
                [(r["supplier_id"], r["item_class"], r["po_date"], r["promised_lead_days"], r["actual_lead_days"],
                  import_id, r["_source_row"]) for r in records])
            n = c.execute("SELECT count(*) FROM supply_history WHERE import_id=?", (import_id,)).fetchone()[0]
        elif target == "external_signals":
            series = sorted({r["series_id"] for r in records})
            q = ",".join("?" * len(series))
            replaced = c.execute(f"DELETE FROM external_signals WHERE series_id IN ({q})", series).rowcount
            c.executemany(
                "INSERT INTO external_signals(series_id, period, value, import_id, source_row) VALUES (?,?,?,?,?)",
                [(r["series_id"], r["period"], r["value"], import_id, r["_source_row"]) for r in records])
            n = c.execute("SELECT count(*) FROM external_signals WHERE import_id=?", (import_id,)).fetchone()[0]
        else:
            raise LoadError(f"Unknown target {target}")
        # post-load checks, inside the transaction: a failure here rolls everything back
        if n != len(records):
            raise LoadError(f"Loaded {n} rows but expected {len(records)}; rolled back.")
        bad = c.execute("PRAGMA foreign_key_check").fetchall()
        if bad:
            raise LoadError(f"Foreign key check failed ({len(bad)} rows); rolled back.")
    return {"import_id": import_id, "target": target, "rows_loaded": n, "rows_replaced": replaced}
