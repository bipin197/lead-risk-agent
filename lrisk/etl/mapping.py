"""Transform: apply a mapping (a small JSON spec) to raw rows, and check the result.

The agent writes the mapping; this code applies it to every row. The model never touches
row values itself, so a run is repeatable, fast and auditable, and nothing is invented.

A mapping looks like:
{
  "target": "supply_history",
  "null_values": ["", "N/A", "Date Not Captured"],          # placeholders that mean "no value"
  "filters": [{"column": "Fulfill Via", "op": "equals", "value": "Direct Drop"}],
  "fields": {                                               # computed in order
    "_po":      {"op": "date", "column": "PO Sent to Vendor Date", "formats": ["%m/%d/%Y"]},
    "po_date":  {"op": "ref", "field": "_po"},
    ...
  },
  "max_reject_share": 0.2                                   # stop a later import if more rows fail
}
Fields starting with "_" are helpers and are not loaded.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import statistics
from collections import Counter
from datetime import date

from lrisk.etl.profile import parse_date

# What each target table needs. The agent reads this through describe_target.
TARGETS: dict[str, dict] = {
    "supply_history": {
        "meaning": "One past purchase order line: who supplied it, what kind of item, when it was ordered, "
                   "how long the supplier promised it would take and how long it actually took. "
                   "The forecast uses the 90th percentile of actual lead days per supplier and item class.",
        "fields": {
            "supplier_id": ("text", True, "Stable supplier id. Use op 'id' with a prefix unique to this source."),
            "supplier_name": ("text", True, "Supplier name as given in the source."),
            "supplier_country": ("text", False, "Supplier country, if known."),
            "item_class": ("text", True, "Item class. Must be one of the allowed classes for the database (see allowed_item_classes) or, in a history-only test database, a short upper-case code."),
            "po_date": ("date", True, "Date the PO was sent to the supplier."),
            "promised_lead_days": ("int", True, "Days from PO date to the date the supplier committed to."),
            "actual_lead_days": ("int", True, "Days from PO date to actual delivery."),
        },
    },
    "external_signals": {
        "meaning": "A monthly market series: one value per series per month.",
        "fields": {
            "series_id": ("text", True, "Series code, e.g. GSCPI or the FRED series id."),
            "period": ("date", True, "First day of the month the value is for (use op 'month')."),
            "value": ("number", True, "The value."),
        },
    },
}

OPS = {
    "column": "Raw text of a column. {op, column}",
    "const": "A fixed value. {op, value}",
    "ref": "Copy an earlier field. {op, field}",
    "date": "Parse a date column to ISO with the given formats, tried in order. {op, column, formats:[strptime formats]}",
    "number": "Parse a number (commas allowed). {op, column}",
    "id": "Make a stable id: prefix + upper-case slug of the column. {op, column, prefix}",
    "lookup": "Map raw values to codes. Unmapped values reject the row unless 'default' is given. {op, column, map:{raw: code}, default?}",
    "days_between": "Whole days from one date field to another (end - start). {op, start: field, end: field}",
    "month": "First day of the month of a date field. {op, field}",
}
FILTER_OPS = {"equals", "not_equals", "in", "not_in", "not_blank"}
LEAD_MAX_DAYS = 1000


class MappingError(Exception):
    """The mapping itself is wrong. The message says how to fix it."""


def mapping_sha(spec: dict) -> str:
    return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:16]


def columns_used(spec: dict) -> set[str]:
    cols = {f["column"] for f in spec.get("filters", []) if "column" in f}
    cols |= {f["column"] for f in spec.get("fields", {}).values() if "column" in f}
    return cols


def check_spec(spec: dict, columns: list[str]) -> None:
    """Structural checks, with messages the agent can act on."""
    if not isinstance(spec, dict):
        raise MappingError("The mapping must be a JSON object.")
    target = spec.get("target")
    if target not in TARGETS:
        raise MappingError(f"target must be one of {list(TARGETS)}.")
    fields = spec.get("fields")
    if not isinstance(fields, dict) or not fields:
        raise MappingError("fields must be a non-empty object of {field_name: {op: ...}}.")
    missing = set(columns_used(spec)) - set(columns)
    if missing:
        raise MappingError(f"Unknown column(s) {sorted(missing)}. Columns in this source: {columns}.")
    for f in spec.get("filters", []):
        if f.get("op") not in FILTER_OPS:
            raise MappingError(f"Filter op must be one of {sorted(FILTER_OPS)}; got {f.get('op')!r}.")
    defined: set[str] = set()
    for name, f in fields.items():
        op = f.get("op") if isinstance(f, dict) else None
        if op not in OPS:
            raise MappingError(f"Field '{name}': op must be one of {list(OPS)}; got {op!r}.")
        need = {"column": ["column"], "const": ["value"], "ref": ["field"], "date": ["column", "formats"],
                "number": ["column"], "id": ["column", "prefix"], "lookup": ["column", "map"],
                "days_between": ["start", "end"], "month": ["field"]}[op]
        for k in need:
            if k not in f:
                raise MappingError(f"Field '{name}' (op {op}) needs '{k}'. Usage: {OPS[op]}")
        for k in ("field", "start", "end"):
            if k in f and f[k] not in defined:
                raise MappingError(f"Field '{name}' refers to '{f[k]}', which is not defined above it. "
                                   "Fields are computed in order.")
        if op == "date" and not (isinstance(f["formats"], list) and f["formats"]):
            raise MappingError(f"Field '{name}': formats must be a non-empty list like ['%m/%d/%Y'].")
        defined.add(name)
    required = [k for k, (_, req, _) in TARGETS[target]["fields"].items() if req]
    absent = [k for k in required if k not in fields]
    if absent:
        raise MappingError(f"Target {target} needs field(s) {absent}. Use describe_target to see what each means.")
    unknown = [k for k in fields if not k.startswith("_") and k not in TARGETS[target]["fields"]]
    if unknown:
        raise MappingError(f"Field(s) {unknown} are not in target {target}. Prefix helpers with '_' "
                           f"or use: {list(TARGETS[target]['fields'])}.")


class RowReject(Exception):
    pass


def _slug(s: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", s.upper()).strip("_")[:40]


def _apply_row(spec: dict, row: dict, nulls: set[str]) -> dict:
    out: dict = {}

    def col(name):
        v = row.get(name, "")
        return None if v in nulls else v

    for name, f in spec["fields"].items():
        op = f["op"]
        if op == "column":
            v = col(f["column"])
        elif op == "const":
            v = f["value"]
        elif op == "ref":
            v = out.get(f["field"])
        elif op == "date":
            raw = col(f["column"])
            v = None if raw is None else parse_date(raw, f["formats"])
            if raw is not None and v is None:
                raise RowReject(f"{name}: '{raw[:30]}' in '{f['column']}' does not match {f['formats']}")
        elif op == "number":
            raw = col(f["column"])
            try:
                v = None if raw is None else float(raw.replace(",", "").replace(" ", ""))
            except ValueError:
                raise RowReject(f"{name}: '{raw[:30]}' in '{f['column']}' is not a number")
        elif op == "id":
            raw = col(f["column"])
            v = None if raw is None else f["prefix"] + _slug(raw)
        elif op == "lookup":
            raw = col(f["column"])
            if raw is None:
                v = None
            elif raw in f["map"]:
                v = f["map"][raw]
            elif "default" in f:
                v = f["default"]
            else:
                raise RowReject(f"{name}: value '{raw[:30]}' in '{f['column']}' is not in the lookup map")
        elif op == "days_between":
            a, b = out.get(f["start"]), out.get(f["end"])
            v = None if not (a and b) else (date.fromisoformat(b) - date.fromisoformat(a)).days
        elif op == "month":
            d = out.get(f["field"])
            v = None if not d else d[:8] + "01"
        out[name] = v
    return out


def _passes(filters: list[dict], row: dict) -> bool:
    for f in filters:
        v = row.get(f["column"], "")
        op = f["op"]
        if op == "equals" and v != f.get("value"):
            return False
        if op == "not_equals" and v == f.get("value"):
            return False
        if op == "in" and v not in f.get("values", []):
            return False
        if op == "not_in" and v in f.get("values", []):
            return False
        if op == "not_blank" and v == "":
            return False
    return True


def _check_record(target: str, rec: dict, today: date, allowed_classes: set[str] | None) -> None:
    for k, (typ, req, _) in TARGETS[target]["fields"].items():
        v = rec.get(k)
        if v is None:
            if req:
                raise RowReject(f"{k} is missing")
            continue
        if typ == "int" and isinstance(v, float) and v.is_integer():
            rec[k] = v = int(v)
        if typ == "int" and not isinstance(v, int):
            raise RowReject(f"{k} is not a whole number")
        if typ == "number" and not (isinstance(v, (int, float)) and math.isfinite(v)):
            raise RowReject(f"{k} is not a finite number")
    if target == "supply_history":
        if rec["po_date"] > today.isoformat():
            raise RowReject("po_date is in the future")
        for k in ("promised_lead_days", "actual_lead_days"):
            if rec[k] < 0:
                raise RowReject(f"{k} is negative (delivery or promise before the PO date)")
            if rec[k] > LEAD_MAX_DAYS:
                raise RowReject(f"{k} is over {LEAD_MAX_DAYS} days")
        if allowed_classes is not None and rec["item_class"] not in allowed_classes:
            raise RowReject(f"item_class '{rec['item_class']}' is not an allowed class")


def _pct(vals: list[int], p: float) -> int:
    s = sorted(vals)
    return s[max(0, math.ceil(p / 100 * len(s)) - 1)]


def dry_run(spec: dict, columns: list[str], rows: list[dict], *, today: date | None = None,
            allowed_classes: set[str] | None = None, examples: int = 3) -> dict:
    """Apply the mapping to every row without loading anything. Returns records plus a report."""
    check_spec(spec, columns)
    today = today or date.today()
    nulls = set(spec.get("null_values", [""])) | {""}
    target = spec["target"]
    records, filtered = [], 0
    reasons: dict[str, dict] = {}
    seen_keys: set = set()
    for i, row in enumerate(rows, start=2):           # row 1 is the header in the raw file
        if not _passes(spec.get("filters", []), row):
            filtered += 1
            continue
        try:
            rec = _apply_row(spec, row, nulls)
            _check_record(target, rec, today, allowed_classes)
            if target == "external_signals":
                key = (rec["series_id"], rec["period"])
                if key in seen_keys:
                    raise RowReject("duplicate series_id + period")
                seen_keys.add(key)
        except RowReject as e:
            r = reasons.setdefault(_reason_key(str(e)), {"count": 0, "examples": []})
            r["count"] += 1
            if len(r["examples"]) < examples:
                r["examples"].append({"row": i, "detail": str(e),
                                      "values": {c: row.get(c, "")[:40] for c in sorted(columns_used(spec))}})
            continue
        rec = {k: v for k, v in rec.items() if not k.startswith("_")}
        rec["_source_row"] = str(i)
        records.append(rec)

    considered = len(rows) - filtered
    rejected = sum(r["count"] for r in reasons.values())
    report = {
        "target": target,
        "rows_read": len(rows),
        "filtered_out": filtered,
        "rejected": rejected,
        "reject_share": round(rejected / considered, 3) if considered else 0.0,
        "loadable": len(records),
        "reject_reasons": dict(sorted(reasons.items(), key=lambda kv: -kv[1]["count"])),
        "preview": [{k: v for k, v in r.items()} for r in records[:5]],
        "stats": _stats(target, records),
        "mapping_sha": mapping_sha(spec),
    }
    return {"report": report, "records": records}


def _reason_key(msg: str) -> str:
    # group "'8/27/2014' does not match" style messages by their shape, not their value
    return re.sub(r"'[^']*'", "'…'", msg, count=1)


def _stats(target: str, recs: list[dict]) -> dict:
    if not recs:
        return {}
    if target == "supply_history":
        prom = [r["promised_lead_days"] for r in recs]
        act = [r["actual_lead_days"] for r in recs]
        slip = [a - p for a, p in zip(act, prom)]
        return {
            "suppliers": len({r["supplier_id"] for r in recs}),
            "item_classes": dict(Counter(r["item_class"] for r in recs).most_common(10)),
            "po_date_range": [min(r["po_date"] for r in recs), max(r["po_date"] for r in recs)],
            "promised_lead_p50_p90": [_pct(prom, 50), _pct(prom, 90)],
            "actual_lead_p50_p90": [_pct(act, 50), _pct(act, 90)],
            "median_slippage_days": statistics.median(slip),
            "late_share_over_7_days": round(sum(1 for s in slip if s > 7) / len(slip), 3),
        }
    if target == "external_signals":
        by = {}
        for r in recs:
            by.setdefault(r["series_id"], []).append(r)
        return {s: {"months": len(v), "from": min(x["period"] for x in v), "to": max(x["period"] for x in v),
                    "latest_value": max(v, key=lambda x: x["period"])["value"]} for s, v in by.items()}
    return {}
