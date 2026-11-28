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
    # Optional pre-check for gated tools: raise ToolError before a human is asked to approve.
    validate: Callable[[dict], None] | None = None

    def spec(self) -> dict:
        return {"name": self.name, "description": self.description, "input_schema": self.input_schema}


@dataclass
class ToolContext:
    db_path: str
    pack: DomainPack
    risk_buffer_days: int = 14
    default_window_days: int = 120   # look-ahead used when the model does not pass window_days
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
        "slippage_p90_days": _percentile(slip, 90),   # what the forecast uses
        "mean_slippage_days": round(sum(slip) / len(slip), 1),
        "late_share": round(sum(1 for s in slip if s > 7) / len(slip), 2),
    }


def _forecast_supply(ctx: ToolContext, s: dict, item_class: str) -> dict:
    """Conservative ETA forecast for one open PO: the supplier's own date, pushed back by how late this
    supplier usually is against its promises (p90 slippage). Slippage carries over between orders of
    different sizes and shipping modes; total lead times do not (see docs/data-sources.md, backtest)."""
    stated = _d(s["eta"]) or _d(s["promised_date"])
    stats = supplier_stats(ctx, s["supplier_id"], item_class)
    if "slippage_p90_days" in stats:
        slip = max(0, stats["slippage_p90_days"])
        hist_eta = _d(s["promised_date"]) + timedelta(days=slip)
        eta = max(stated, hist_eta)
        method = f"max(stated ETA, promised date + {slip} days p90 slippage from {stats['basis']})"
    else:
        eta, method = stated, "stated ETA (no history)"
    return {"method": method, "eta_forecast": eta.isoformat(), "stats": stats}


def _forecast_no_po(ctx: ToolContext, item_class: str, attrs: dict) -> dict:
    """Forecast for quantity with no PO yet: order today, wait the pack's typical lead."""
    lead = ctx.pack.typical_lead_days(item_class, attrs)
    eta = ctx.as_of + timedelta(days=lead)
    return {"method": "no PO: today + pack typical lead", "lead_days": lead, "eta_forecast": eta.isoformat()}


_DEMAND_COLS = ("demand_id", "project", "area", "qty", "uom", "need_by", "demand_notes",
                "item_id", "item_class", "description")
_SUPPLY_COLS = ("supply_id", "supplier_id", "supply_qty", "po_date", "promised_date", "eta", "status", "supply_notes")


def _demands(ctx: ToolContext, where: str, params: tuple) -> list[dict]:
    """One dict per demand, with all its POs in d['supplies'] (a demand may have several: split orders)."""
    sql = f"""
        SELECT d.demand_id, d.project, d.area, d.qty, d.uom, d.need_by, d.notes AS demand_notes,
               i.item_id, i.item_class, i.description, i.attrs_json,
               s.supply_id, s.supplier_id, s.qty AS supply_qty, s.po_date, s.promised_date, s.eta, s.status,
               s.notes AS supply_notes
        FROM demands d
        JOIN items i ON i.item_id = d.item_id
        LEFT JOIN supplies s ON s.demand_id = d.demand_id
        WHERE {where}
        ORDER BY d.demand_id, s.po_date, s.supply_id"""
    with connect(ctx.db_path) as c:
        rows = c.execute(sql, params).fetchall()
    out: dict[str, dict] = {}
    for r in rows:
        d = out.get(r["demand_id"])
        if d is None:
            d = out[r["demand_id"]] = {k: r[k] for k in _DEMAND_COLS}
            d["attrs"] = json.loads(r["attrs_json"])
            d["supplies"] = []
        if r["supply_id"]:
            d["supplies"].append({k: r[k] for k in _SUPPLY_COLS})
    return list(out.values())


def _uncovered_qty(d: dict) -> float:
    covered = sum(d["qty"] if s["supply_qty"] is None else s["supply_qty"] for s in d["supplies"])
    left = d["qty"] - covered
    return left if left > 1e-9 else 0.0


def _assess(ctx: ToolContext, d: dict) -> dict:
    """Assess a demand across all its open POs plus any unordered quantity.
    The demand is only complete when the last of these arrives, so the latest forecast drives the float."""
    need = _d(d["need_by"])
    buf = ctx.risk_buffer_days
    multi = len(d["supplies"]) > 1
    lines: list[dict] = []   # one per open PO, plus one for any unordered qty
    reasons: list[str] = []

    for s in d["supplies"]:
        if s["status"] == "DELIVERED":
            continue
        fc = _forecast_supply(ctx, s, d["item_class"])
        f_st = (need - (_d(s["eta"]) or _d(s["promised_date"]))).days
        f_fc = (need - _d(fc["eta_forecast"])).days
        tag = f"{s['supply_id']}: " if multi else ""
        if f_st < buf:
            reasons.append(f"{tag}stated ETA leaves {f_st} days float (< {buf} buffer)")
        elif f_fc < buf:
            reasons.append(f"{tag}stated ETA looks fine, but supplier history suggests ETA {fc['eta_forecast']}, "
                           f"leaving {f_fc} days float")
        lines.append({"supply_id": s["supply_id"], "supplier_id": s["supplier_id"], "status": s["status"],
                      "qty": d["qty"] if s["supply_qty"] is None else s["supply_qty"],
                      "eta_forecast": fc["eta_forecast"], "float_days_stated": f_st, "float_days_forecast": f_fc})

    uncovered = _uncovered_qty(d)
    if uncovered:
        fc = _forecast_no_po(ctx, d["item_class"], d["attrs"])
        f_fc = (need - _d(fc["eta_forecast"])).days
        if f_fc < buf:
            what = f"no PO for {uncovered:g} of {d['qty']:g} {d['uom']}" if d["supplies"] else "no PO placed"
            reasons.append(f"{what}; ordering today gives forecast ETA {fc['eta_forecast']} ({f_fc} days float)")
        lines.append({"supply_id": None, "supplier_id": None, "status": "NO_PO", "qty": uncovered,
                      "eta_forecast": fc["eta_forecast"], "float_days_stated": None, "float_days_forecast": f_fc})

    worst = min(lines, key=lambda x: x["float_days_forecast"]) if lines else None
    stated = [x["float_days_stated"] for x in lines if x["float_days_stated"] is not None]
    out = {
        "demand_id": d["demand_id"],
        "item_id": d["item_id"],
        "item_class": d["item_class"],
        "description": d["description"],
        "area": d["area"],
        "qty": d["qty"],
        "uom": d["uom"],
        "need_by": d["need_by"],
        "supplier_id": worst["supplier_id"] if worst else None,   # of the line that drives the float
        "status": worst["status"] if worst else "DELIVERED",
        "po_count": len(d["supplies"]),
        "float_days_stated": min(stated) if stated else None,
        "float_days_forecast": worst["float_days_forecast"] if worst else None,
        "at_risk": bool(reasons),
        "risk_reasons": reasons,
    }
    if len(lines) > 1:
        out["open_lines"] = lines  # only shown when it matters, to keep pages small
    return out


def _is_open(d: dict) -> bool:
    return any(s["status"] != "DELIVERED" for s in d["supplies"]) or _uncovered_qty(d) > 0


# ---------------------------------------------------------------- tools
def build_core_tools(ctx: ToolContext, action_sink: Callable[[dict], dict] | None = None) -> list[Tool]:
    """action_sink: when set, propose_action is not decided in this run: a valid proposal is handed to
    the sink (e.g. opened as a GitHub issue for review later) and the tool returns what the sink says.
    Without it, propose_action goes through the loop's approval gate and is recorded once approved."""
    pack = ctx.pack

    def find_at_risk(inp: dict) -> dict:
        project = inp["project"]
        window = int(inp.get("window_days", ctx.default_window_days))
        limit = min(int(inp.get("limit", 20)), 50)
        offset = int(inp.get("offset", 0))
        cls = inp.get("item_class")
        horizon = (ctx.as_of + timedelta(days=window)).isoformat()
        where = "d.project=? AND d.need_by<=?"
        params: tuple = (project, horizon)
        if cls:
            where += " AND i.item_class=?"
            params += (cls,)
        # "Open" is decided per demand, after grouping: one open PO, or unordered qty, keeps it open.
        demands = [d for d in _demands(ctx, where, params) if _is_open(d)]
        if not demands:
            raise ToolError(f"No open demands for project '{project}' within {window} days. Check the project code or widen window_days.")
        assessed = [a for a in (_assess(ctx, d) for d in demands) if a["at_risk"]]
        assessed.sort(key=lambda a: a["float_days_forecast"])
        page = assessed[offset: offset + limit]
        return {
            "as_of": ctx.as_of.isoformat(),
            "open_demands_scanned": len(demands),
            "total_at_risk": len(assessed),
            "offset": offset,
            "returned": len(page),
            "has_more": offset + limit < len(assessed),
            "items": page,
        }

    def get_demand_detail(inp: dict) -> dict:
        found = _demands(ctx, "d.demand_id=?", (inp["demand_id"],))
        if not found:
            raise ToolError(f"Unknown demand_id '{inp['demand_id']}'. Use find_at_risk to get valid ids.")
        d = found[0]
        out = _assess(ctx, d)
        out.pop("open_lines", None)  # superseded by the full per-PO detail below
        uncovered = _uncovered_qty(d)
        out.update({
            "attrs": d["attrs"],
            "demand_notes": d["demand_notes"],
            "supplies": [{
                "supply_id": s["supply_id"], "supplier_id": s["supplier_id"],
                "qty": d["qty"] if s["supply_qty"] is None else s["supply_qty"],
                "status": s["status"], "po_date": s["po_date"], "promised_date": s["promised_date"],
                "supplier_eta": s["eta"], "notes": s["supply_notes"],
                "forecast": None if s["status"] == "DELIVERED" else _forecast_supply(ctx, s, d["item_class"]),
            } for s in d["supplies"]],
            "uncovered_qty": uncovered,
            "uncovered_forecast": _forecast_no_po(ctx, d["item_class"], d["attrs"]) if uncovered else None,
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
        need = None
        with connect(ctx.db_path) as c:
            orig = c.execute("SELECT * FROM items WHERE item_id=?", (inp["item_id"],)).fetchone()
            if not orig:
                raise ToolError(f"Unknown item_id '{inp['item_id']}'.")
            if inp.get("demand_id"):
                d = c.execute("SELECT item_id, qty, uom FROM demands WHERE demand_id=?", (inp["demand_id"],)).fetchone()
                if not d:
                    raise ToolError(f"Unknown demand_id '{inp['demand_id']}'. Use find_at_risk to get valid ids.")
                if d["item_id"] != inp["item_id"]:
                    raise ToolError(f"Demand {inp['demand_id']} is for item {d['item_id']}, not {inp['item_id']}.")
                need = d["qty"]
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
                cand = {"item_id": s["item_id"], "description": s["description"], "location": s["location"],
                        "qty_available": s["qty_available"], "note": note}
                if need is not None:
                    cand["covers_need"] = s["qty_available"] >= need
                    if not cand["covers_need"]:
                        cand["qty_short"] = need - s["qty_available"]
                out.append(cand)
        # those that cover the whole need first, then the exact item; the pack's notes (e.g. approvals
        # needed) are for the agent to weigh, so core does not rank on them
        out.sort(key=lambda x: (not x.get("covers_need", True), x["note"] != "exact item in stock"))
        res = {"item_id": inp["item_id"], "candidates": out, "count": len(out),
               "note": "Stock is not reserved: check it is not already promised to another demand before using it."}
        if need is not None:
            res["qty_needed"] = need
        return res

    def get_market_signals(inp: dict) -> dict:
        cls = inp.get("item_class")
        if cls and not pack.class_info(cls):
            raise ToolError(f"Unknown class. Valid classes: {', '.join(pack.taxonomy())}")
        wanted = pack.signals_for(cls)
        if not wanted:
            raise ToolError(f"No market series are configured for {cls or 'this pack'}.")
        out, missing = [], []
        with connect(ctx.db_path) as c:
            for sid, info in wanted.items():
                rows = c.execute("SELECT period, value FROM external_signals WHERE series_id=? AND period<=? "
                                 "ORDER BY period DESC LIMIT 13", (sid, ctx.as_of.isoformat())).fetchall()
                if not rows:
                    missing.append(f"{sid} (load it with: python -m lrisk.cli ingest {info['source_id']})")
                    continue
                latest = rows[0]
                entry = {"series_id": sid, "label": info["label"], "unit": info["unit"],
                         "latest_period": latest["period"], "latest_value": round(latest["value"], 3),
                         "months_old": (ctx.as_of.year - int(latest["period"][:4])) * 12
                                       + ctx.as_of.month - int(latest["period"][5:7])}
                for label, k in (("change_3m", 3), ("change_12m", 12)):
                    if len(rows) > k:
                        old = rows[k]["value"]
                        entry[label] = (f"{(latest['value'] / old - 1) * 100:+.1f}%" if info["change"] == "percent" and old
                                        else f"{latest['value'] - old:+.2f}")
                out.append(entry)
        if not out:
            raise ToolError("No market data loaded yet. " + "; ".join(missing))
        return {"item_class": cls, "series": out, "not_loaded": missing,
                "note": "Context only: forecasts and risk flags do not use these signals."}

    def validate_action(inp: dict) -> None:
        if inp["action_type"] not in pack.action_types:
            raise ToolError(f"action_type must be one of {pack.action_types}")
        if not str(inp["rationale"]).strip():
            raise ToolError("rationale is empty. Explain why, citing evidence refs like [R3].")
        with connect(ctx.db_path) as c:
            if not c.execute("SELECT 1 FROM demands WHERE demand_id=?", (inp["demand_id"],)).fetchone():
                raise ToolError(f"Unknown demand_id '{inp['demand_id']}'. Use find_at_risk to get valid ids.")

    def propose_action(inp: dict) -> dict:
        validate_action(inp)  # re-check at write time; the gate's check may be stale
        with connect(ctx.db_path) as c:
            cur = c.execute(
                "INSERT INTO actions(demand_id, action_type, rationale, details, status, approved_by) VALUES (?,?,?,?, 'APPROVED', ?)",
                (inp["demand_id"], inp["action_type"], inp["rationale"], json.dumps(inp.get("details", {})), inp.get("_approved_by", "human")),
            )
            return {"action_id": cur.lastrowid, "status": "APPROVED", "demand_id": inp["demand_id"], "action_type": inp["action_type"]}

    S = lambda props, req: {"type": "object", "properties": props, "required": req}
    tools = [
        Tool("find_at_risk",
             "List open demands in a project whose supply is likely to arrive too late. Returns a page of items sorted by "
             "forecast float (most critical first) with risk reasons. Paged: use offset/limit; check has_more.",
             S({"project": {"type": "string"},
                "window_days": {"type": "integer", "description": f"Only demands needed within this many days (default {ctx.default_window_days})."},
                "item_class": {"type": "string", "description": "Optional taxonomy class filter."},
                "limit": {"type": "integer", "description": "Max 50, default 20."},
                "offset": {"type": "integer"}}, ["project"]),
             find_at_risk),
        Tool("get_demand_detail",
             "Full detail for one demand: item attributes, notes (look for revisions), every PO against it (a demand can "
             "be split across several) with supplier ETA and ETA forecast with its method, and any quantity not yet ordered.",
             S({"demand_id": {"type": "string"}}, ["demand_id"]), get_demand_detail),
        Tool("get_supplier_history",
             "Lead-time track record of a supplier for an item class: p50/p90 actual lead days, p90 and mean slippage "
             "(days late against promise), share of late orders.",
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
             "(some substitutes need engineering approval). Pass demand_id to see whether each one covers the quantity needed.",
             S({"item_id": {"type": "string"},
                "demand_id": {"type": "string", "description": "Optional: the demand to cover, for the quantity check."}},
               ["item_id"]), find_substitutes),
        Tool("get_market_signals",
             "Market context for an item class from public data: supply-chain pressure and producer-price trends "
             "(latest value, 3- and 12-month change). Advisory only: it never changes forecasts or risk flags.",
             S({"item_class": {"type": "string", "description": "Optional; omit for all series."}}, []),
             get_market_signals),
    ]
    schema = S({"demand_id": {"type": "string"}, "action_type": {"type": "string"},
                "rationale": {"type": "string", "description": "Why, citing evidence refs like [R3]."},
                "details": {"type": "object"}}, ["demand_id", "action_type", "rationale"])
    if action_sink is None:
        tools.append(Tool("propose_action",
                          "Record a mitigation for a demand. A HUMAN MUST APPROVE this before it is saved; they may "
                          f"reject it. action_type is one of: {', '.join(pack.action_types)}.",
                          schema, propose_action, requires_approval=True, validate=validate_action))
    else:
        def queue_action(inp: dict) -> dict:
            validate_action(inp)
            return action_sink(inp)
        tools.append(Tool("propose_action",
                          "Propose a mitigation for a demand. It is queued for a person to approve or reject LATER; "
                          "nothing is recorded now, so do not wait for or assume a decision. "
                          f"action_type is one of: {', '.join(pack.action_types)}.",
                          schema, queue_action))
    return tools
