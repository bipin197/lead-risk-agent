"""Generic tools over the core data model.

Design rules worth noticing (they matter more than the code):
1. Tools return facts and computed numbers; the model never does arithmetic.
2. Large results are paged (limit/offset + total), so the model must decide what to read.
3. Errors are written as instructions the model can act on ("use find_at_risk to get ids").
4. Read tools and write tools are separated; write tools are flagged for the approval gate.
5. No tool name or schema mentions a domain. Domain meaning comes from the pack.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Callable

from lrisk.core.db import connect, get_meta
from lrisk.packs.base import DomainPack


class ToolError(Exception):
    """Raised with a message the model can act on. Returned as is_error tool_result."""


@dataclass
class Tool:
    name: str
    description: str
    input_schema: dict
    fn: Callable[[dict], Any]
    requires_approval: bool = False

    def spec(self) -> dict:
        return {"name": self.name, "description": self.description, "input_schema": self.input_schema}


@dataclass
class ToolContext:
    db_path: str
    pack: DomainPack
    risk_buffer_days: int = 14
    _as_of: date | None = field(default=None, repr=False)

    @property
    def as_of(self) -> date:
        if self._as_of is None:
            self._as_of = date.fromisoformat(get_meta(self.db_path, "as_of", date.today().isoformat()))
        return self._as_of


# ---------------------------------------------------------------- helpers
def _d(s: str | None) -> date | None:
    return date.fromisoformat(s) if s else None


def _percentile(values: list[int], p: float) -> int:
    s = sorted(values)
    k = max(0, math.ceil(p / 100 * len(s)) - 1)  # nearest-rank
    return s[k]


def supplier_stats(ctx: ToolContext, supplier_id: str | None, item_class: str) -> dict:
    """Lead-time stats: supplier+class if enough history, else class-wide, else pack default."""
    with connect(ctx.db_path) as c:
        rows = []
        basis = None
        if supplier_id:
            rows = c.execute(
                "SELECT promised_lead_days p, actual_lead_days a FROM supply_history WHERE supplier_id=? AND item_class=?",
                (supplier_id, item_class),
            ).fetchall()
            basis = f"supplier {supplier_id} history for {item_class}"
        if len(rows) < 3:
            rows = c.execute(
                "SELECT promised_lead_days p, actual_lead_days a FROM supply_history WHERE item_class=?",
                (item_class,),
            ).fetchall()
            basis = f"all-supplier history for {item_class}"
    if len(rows) < 3:
        return {"basis": "no history", "n": len(rows)}
    actual = [r["a"] for r in rows]
    slip = [r["a"] - r["p"] for r in rows]
    return {
        "basis": basis,
        "n": len(rows),
        "actual_lead_p50": _percentile(actual, 50),
        "actual_lead_p90": _percentile(actual, 90),
        "mean_slippage_days": round(sum(slip) / len(slip), 1),
        "late_share": round(sum(1 for s in slip if s > 7) / len(slip), 2),
    }


def _forecast(ctx: ToolContext, row: dict, attrs: dict) -> dict:
    """Conservative ETA forecast for one demand row (joined with its supply, if any)."""
    if not row.get("supply_id"):
        lead = ctx.pack.typical_lead_days(row["item_class"], attrs)
        eta = ctx.as_of + timedelta(days=lead)
        return {"method": "no PO: today + pack typical lead", "lead_days": lead, "eta_forecast": eta.isoformat()}
    stated = _d(row.get("eta")) or _d(row["promised_date"])
    stats = supplier_stats(ctx, row["supplier_id"], row["item_class"])
    if "actual_lead_p90" in stats:
        hist_eta = _d(row["po_date"]) + timedelta(days=stats["actual_lead_p90"])
        eta = max(stated, hist_eta)
        method = f"max(stated ETA, PO date + p90 actual lead from {stats['basis']})"
    else:
        eta, method = stated, "stated ETA (no history)"
    return {"method": method, "eta_forecast": eta.isoformat(), "stats": stats}


def _demand_rows(ctx: ToolContext, where: str, params: tuple) -> list[dict]:
    sql = f"""
        SELECT d.demand_id, d.project, d.area, d.qty, d.uom, d.need_by, d.notes AS demand_notes,
               i.item_id, i.item_class, i.description, i.attrs_json,
               s.supply_id, s.supplier_id, s.po_date, s.promised_date, s.eta, s.status, s.notes AS supply_notes
        FROM demands d
        JOIN items i ON i.item_id = d.item_id
        LEFT JOIN supplies s ON s.demand_id = d.demand_id
        WHERE {where}"""
    with connect(ctx.db_path) as c:
        return [dict(r) for r in c.execute(sql, params).fetchall()]


def _assess(ctx: ToolContext, row: dict) -> dict:
    attrs = json.loads(row["attrs_json"])
    need = _d(row["need_by"])
    fc = _forecast(ctx, row, attrs)
    eta_fc = _d(fc["eta_forecast"])
    float_fc = (need - eta_fc).days
    buf = ctx.risk_buffer_days
    reasons: list[str] = []
    float_stated = None
    if row.get("supply_id"):
        stated = _d(row.get("eta")) or _d(row["promised_date"])
        float_stated = (need - stated).days
        if float_stated < buf:
            reasons.append(f"stated ETA leaves {float_stated} days float (< {buf} buffer)")
        elif float_fc < buf:
            reasons.append(f"stated ETA looks fine, but supplier history suggests ETA {fc['eta_forecast']}, leaving {float_fc} days float")
    elif float_fc < buf:
        reasons.append(f"no PO placed; ordering today gives forecast ETA {fc['eta_forecast']} ({float_fc} days float)")
    return {
        "demand_id": row["demand_id"],
        "item_id": row["item_id"],
        "item_class": row["item_class"],
        "description": row["description"],
        "area": row["area"],
        "qty": row["qty"],
        "uom": row["uom"],
        "need_by": row["need_by"],
        "supplier_id": row.get("supplier_id"),
        "status": row.get("status") or "NO_PO",
        "float_days_stated": float_stated,
        "float_days_forecast": float_fc,
        "at_risk": bool(reasons),
        "risk_reasons": reasons,
    }


# ---------------------------------------------------------------- tools
def build_core_tools(ctx: ToolContext) -> list[Tool]:
    pack = ctx.pack

    def find_at_risk(inp: dict) -> dict:
        project = inp["project"]
        window = int(inp.get("window_days", 120))
        limit = min(int(inp.get("limit", 20)), 50)
        offset = int(inp.get("offset", 0))
        cls = inp.get("item_class")
        horizon = (ctx.as_of + timedelta(days=window)).isoformat()
        where = "d.project=? AND d.need_by<=? AND (s.status IS NULL OR s.status!='DELIVERED')"
        params: tuple = (project, horizon)
        if cls:
            where += " AND i.item_class=?"
            params += (cls,)
        rows = _demand_rows(ctx, where, params)
        if not rows:
            raise ToolError(f"No open demands for project '{project}' within {window} days. Check the project code or widen window_days.")
        assessed = [a for a in (_assess(ctx, r) for r in rows) if a["at_risk"]]
        assessed.sort(key=lambda a: a["float_days_forecast"])
        page = assessed[offset: offset + limit]
        return {
            "as_of": ctx.as_of.isoformat(),
            "open_demands_scanned": len(rows),
            "total_at_risk": len(assessed),
            "offset": offset,
            "returned": len(page),
            "has_more": offset + limit < len(assessed),
            "items": page,
        }

    def get_demand_detail(inp: dict) -> dict:
        rows = _demand_rows(ctx, "d.demand_id=?", (inp["demand_id"],))
        if not rows:
            raise ToolError(f"Unknown demand_id '{inp['demand_id']}'. Use find_at_risk to get valid ids.")
        r = rows[0]
        out = _assess(ctx, r)
        out.update({
            "attrs": json.loads(r["attrs_json"]),
            "demand_notes": r["demand_notes"],
            "po_date": r["po_date"],
            "promised_date": r["promised_date"],
            "supplier_eta": r["eta"],
            "supply_notes": r["supply_notes"],
            "forecast": _forecast(ctx, r, json.loads(r["attrs_json"])),
        })
        return out

    def get_supplier_history(inp: dict) -> dict:
        stats = supplier_stats(ctx, inp["supplier_id"], inp["item_class"])
        with connect(ctx.db_path) as c:
            s = c.execute("SELECT * FROM suppliers WHERE supplier_id=?", (inp["supplier_id"],)).fetchone()
        if not s:
            raise ToolError(f"Unknown supplier_id '{inp['supplier_id']}'.")
        return {"supplier": dict(s), "item_class": inp["item_class"], **stats}

    def compute_float(inp: dict) -> dict:
        need, eta = _d(inp["need_by"]), _d(inp["eta"])
        f = (need - eta).days
        return {"float_days": f, "late": f < 0, "within_buffer": f < ctx.risk_buffer_days, "buffer_days": ctx.risk_buffer_days}

    def lookup_item_class(inp: dict) -> dict:
        info = pack.class_info(inp["item_class"])
        if not info:
            raise ToolError(f"Unknown class. Valid classes: {', '.join(pack.taxonomy())}")
        return {"pack": pack.name, "item_class": inp["item_class"], **info}

    def find_substitutes(inp: dict) -> dict:
        with connect(ctx.db_path) as c:
            orig = c.execute("SELECT * FROM items WHERE item_id=?", (inp["item_id"],)).fetchone()
            if not orig:
                raise ToolError(f"Unknown item_id '{inp['item_id']}'.")
            stock = c.execute(
                """SELECT i.*, v.location, v.qty_available FROM inventory v JOIN items i ON i.item_id=v.item_id
                   WHERE i.item_class=? AND v.qty_available>0""",
                (orig["item_class"],),
            ).fetchall()
        o = {"item_class": orig["item_class"], "attrs": json.loads(orig["attrs_json"])}
        out = []
        for s in stock:
            ok, note = pack.is_substitute(o, {"item_class": s["item_class"], "attrs": json.loads(s["attrs_json"])})
            if s["item_id"] == orig["item_id"]:
                ok, note = True, "exact item in stock"
            if ok:
                out.append({"item_id": s["item_id"], "description": s["description"], "location": s["location"],
                            "qty_available": s["qty_available"], "note": note})
        return {"item_id": inp["item_id"], "candidates": out, "count": len(out)}

    def propose_action(inp: dict) -> dict:
        if inp["action_type"] not in pack.action_types:
            raise ToolError(f"action_type must be one of {pack.action_types}")
        with connect(ctx.db_path) as c:
            if not c.execute("SELECT 1 FROM demands WHERE demand_id=?", (inp["demand_id"],)).fetchone():
                raise ToolError(f"Unknown demand_id '{inp['demand_id']}'.")
            cur = c.execute(
                "INSERT INTO actions(demand_id, action_type, rationale, details, status, approved_by) VALUES (?,?,?,?, 'APPROVED', ?)",
                (inp["demand_id"], inp["action_type"], inp["rationale"], json.dumps(inp.get("details", {})), inp.get("_approved_by", "human")),
            )
            return {"action_id": cur.lastrowid, "status": "APPROVED", "demand_id": inp["demand_id"], "action_type": inp["action_type"]}

    S = lambda props, req: {"type": "object", "properties": props, "required": req}
    return [
        Tool("find_at_risk",
             "List open demands in a project whose supply is likely to arrive too late. Returns a page of items sorted by "
             "forecast float (most critical first) with risk reasons. Paged: use offset/limit; check has_more.",
             S({"project": {"type": "string"},
                "window_days": {"type": "integer", "description": "Only demands needed within this many days (default 120)."},
                "item_class": {"type": "string", "description": "Optional taxonomy class filter."},
                "limit": {"type": "integer", "description": "Max 50, default 20."},
                "offset": {"type": "integer"}}, ["project"]),
             find_at_risk),
        Tool("get_demand_detail",
             "Full detail for one demand: item attributes, PO, supplier ETA, notes (look for revisions), and the ETA forecast with its method.",
             S({"demand_id": {"type": "string"}}, ["demand_id"]), get_demand_detail),
        Tool("get_supplier_history",
             "Lead-time track record of a supplier for an item class: p50/p90 actual lead days, mean slippage, share of late orders.",
             S({"supplier_id": {"type": "string"}, "item_class": {"type": "string"}}, ["supplier_id", "item_class"]),
             get_supplier_history),
        Tool("compute_float",
             "Days between need-by date and an ETA (positive = early). Use this instead of doing date arithmetic yourself.",
             S({"need_by": {"type": "string", "description": "ISO date"}, "eta": {"type": "string", "description": "ISO date"}},
               ["need_by", "eta"]), compute_float),
        Tool("lookup_item_class", "Domain taxonomy entry for an item class: description, key attributes, typical lead time.",
             S({"item_class": {"type": "string"}}, ["item_class"]), lookup_item_class),
        Tool("find_substitutes",
             "Stock on hand that could cover this item: exact matches or substitutes allowed by the domain rules, with notes "
             "(some substitutes need engineering approval).",
             S({"item_id": {"type": "string"}}, ["item_id"]), find_substitutes),
        Tool("propose_action",
             "Record a mitigation for a demand. A HUMAN MUST APPROVE this before it is saved; they may reject it. "
             f"action_type is one of: {', '.join(pack.action_types)}.",
             S({"demand_id": {"type": "string"}, "action_type": {"type": "string"},
                "rationale": {"type": "string", "description": "Why, citing evidence refs like [R3]."},
                "details": {"type": "object"}}, ["demand_id", "action_type", "rationale"]),
             propose_action, requires_approval=True),
    ]
