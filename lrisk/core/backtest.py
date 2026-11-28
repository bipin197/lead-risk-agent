"""Backtest the lead-time forecast on real history, without looking into the future.

For each past order, in PO-date order, rebuild the forecast using only orders placed before it,
with supplier+class history if there are at least 3 earlier orders, else class-wide, else skip.
Two rules can be compared:
  "slippage" : forecast lead = promised + max(0, p90 of earlier slippage, i.e. actual - promised)
               (the rule tools._forecast_supply uses)
  "lead"     : forecast lead = max(promised, p90 of earlier actual leads)  (the earlier rule, kept for comparison)

Then compare with what actually happened:
- "late" means the order arrived more than `late_days` after its promised date.
- "flagged" means the forecast was more than `late_days` beyond the promise (the tool would have warned).
- recall: share of late orders that were flagged; precision: share of flagged orders that were late.
- error: forecast vs actual lead days, against trusting the promise (the baseline).
"""
from __future__ import annotations

import bisect
import statistics
from collections import defaultdict

from lrisk.core.db import connect
from lrisk.core.tools import _percentile


def backtest(db: str, *, rule: str = "slippage", min_history: int = 3, late_days: int = 7, p: float = 90) -> dict:
    if rule not in ("lead", "slippage"):
        raise ValueError("rule must be 'lead' or 'slippage'")
    key = (lambda r: r["actual_lead_days"]) if rule == "lead" else (lambda r: r["actual_lead_days"] - r["promised_lead_days"])
    with connect(db) as c:
        rows = c.execute("SELECT supplier_id, item_class, po_date, promised_lead_days, actual_lead_days "
                         "FROM supply_history ORDER BY po_date, id").fetchall()
    if not rows:
        return {"error": "no supply_history rows in this database"}

    by_sup: dict[tuple, list[int]] = defaultdict(list)     # sorted values (lead or slippage) of earlier orders
    by_cls: dict[str, list[int]] = defaultdict(list)
    pending: list = []                                      # same-day orders join history together
    out = []
    skipped = 0
    day = None
    for r in rows:
        if r["po_date"] != day:                             # only orders strictly before this day count
            for q in pending:
                bisect.insort(by_sup[(q["supplier_id"], q["item_class"])], key(q))
                bisect.insort(by_cls[q["item_class"]], key(q))
            pending, day = [], r["po_date"]
        pending.append(r)

        hist, basis = by_sup[(r["supplier_id"], r["item_class"])], "supplier"
        if len(hist) < min_history:
            hist, basis = by_cls[r["item_class"]], "class"
        if len(hist) < min_history:
            skipped += 1
            continue
        promised, actual = r["promised_lead_days"], r["actual_lead_days"]
        q = _percentile(hist, p)
        fc = max(promised, q) if rule == "lead" else promised + max(0, q)
        out.append((promised, actual, fc, basis, r["item_class"]))

    def metrics(sample):
        n = len(sample)
        if not n:
            return {"orders": 0}
        late = [x for x in sample if x[1] > x[0] + late_days]
        flagged = [x for x in sample if x[2] > x[0] + late_days]
        hit = [x for x in late if x[2] > x[0] + late_days]
        return {
            "orders": n,
            "late_share": round(len(late) / n, 3),
            "flagged_share": round(len(flagged) / n, 3),
            "recall": round(len(hit) / len(late), 3) if late else None,
            "precision": round(len(hit) / len(flagged), 3) if flagged else None,
            "still_late_vs_forecast_share": round(sum(1 for x in sample if x[1] > x[2] + late_days) / n, 3),
            "mae_days_trusting_promise": round(statistics.mean(abs(x[1] - x[0]) for x in sample), 1),
            "mae_days_forecast": round(statistics.mean(abs(x[1] - x[2]) for x in sample), 1),
            "median_days_forecast_minus_actual": statistics.median(x[2] - x[1] for x in sample),
        }

    classes = sorted({x[4] for x in out})
    return {
        "rule": (f"max(promised, p{p:g} of earlier actual leads)" if rule == "lead" else
                 f"promised + p{p:g} of earlier slippage") + f"; late = more than {late_days} days after promise",
        "orders_in_history": len(rows),
        "skipped_too_little_history": skipped,
        "overall": metrics(out),
        "by_basis": {b: metrics([x for x in out if x[3] == b]) for b in ("supplier", "class")},
        "by_item_class": {k: metrics([x for x in out if x[4] == k]) for k in classes},
    }
