"""A static, read-only report page built from the rules alone (no AI model).

  python -m lrisk.cli report --out site/

Writes one self-contained index.html (no external files or libraries): the at-risk list with
reasons, forecasts and supplier track records, rule-based options to consider, market trends,
the forecast backtest, and where every piece of data came from. Suitable for GitHub Pages.
It approves nothing and asks nothing: decisions stay in the interactive app.
"""
from __future__ import annotations

import html
import json
from datetime import datetime, timezone
from pathlib import Path

from lrisk.core.db import connect, get_meta
from lrisk.core.tools import ToolContext, ToolError, build_core_tools
from lrisk.packs.base import load_pack

E = html.escape


# ------------------------------------------------------------------ gathering
def gather(db: str, history_db: str | None = None, project: str | None = None,
           window_days: int = 120, buffer_days: int = 14, months: int = 60) -> dict:
    pack = load_pack(get_meta(db, "pack", "piping"))
    ctx = ToolContext(db, pack, risk_buffer_days=buffer_days, default_window_days=window_days)
    tools = {t.name: t.fn for t in build_core_tools(ctx)}
    with connect(db) as c:
        projects = [r[0] for r in c.execute("SELECT DISTINCT project FROM demands ORDER BY project")]
        names = {r[0]: r[1] for r in c.execute("SELECT supplier_id, name FROM suppliers")}
    project = project or (projects[0] if projects else None)

    items, scanned = [], 0
    if project:
        offset = 0
        while True:
            try:
                page = tools["find_at_risk"]({"project": project, "window_days": window_days, "limit": 50, "offset": offset})
            except ToolError:
                break
            scanned = page["open_demands_scanned"]
            items += page["items"]
            if not page["has_more"]:
                break
            offset += 50
    for it in items:
        d = tools["get_demand_detail"]({"demand_id": it["demand_id"]})
        it["supplies"] = d["supplies"]
        it["uncovered_qty"] = d["uncovered_qty"]
        it["demand_notes"] = d.get("demand_notes")
        it["substitutes"] = []
        if d["uncovered_qty"]:
            it["substitutes"] = tools["find_substitutes"]({"item_id": it["item_id"], "demand_id": it["demand_id"]})["candidates"]
        for sup in it["supplies"]:
            sup["supplier_name"] = names.get(sup["supplier_id"], sup["supplier_id"])
        it["options"] = options_for(it, buffer_days)
        it["plain_reasons"], it["eta_text"] = plain_reasons(it, d, buffer_days, names)

    return {
        "project": project,
        "as_of": ctx.as_of.isoformat(),
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "window_days": window_days,
        "buffer_days": buffer_days,
        "scanned": scanned,
        "items": items,
        "market": market(db, pack, ctx, tools, months),
        "imports": imports(db) + (imports(history_db) if history_db and Path(history_db).exists() else []),
        "backtest": backtest_results(history_db),
    }


def _day(iso: str) -> str:
    from datetime import date
    d = date.fromisoformat(iso)
    return f"{d.day} {d:%b %Y}"


def _days(n: int) -> str:
    return f"{n} day" + ("" if n == 1 else "s")


def plain_reasons(it: dict, detail: dict, buffer: int, names: dict | None = None) -> tuple[list[str], str]:
    """The rules' reasons in plain words, with dates, for readers who never see the tool's output."""
    from datetime import date
    need = date.fromisoformat(it["need_by"])
    out, etas = [], []
    for s in detail["supplies"]:
        fc = s.get("forecast")
        if not fc:
            continue
        stated = s["supplier_eta"] or s["promised_date"]
        f_stated = (need - date.fromisoformat(stated)).days
        f_fc = (need - date.fromisoformat(fc["eta_forecast"])).days
        etas.append(fc["eta_forecast"])
        name = (names or {}).get(s["supplier_id"], s["supplier_id"])
        who = f"{name} ({s['supply_id']})" if len(detail["supplies"]) > 1 else name
        kind = "latest ETA" if s["supplier_eta"] else "promised date"
        if f_stated < 0:
            out.append(f"{who}'s {kind}, {_day(stated)}, is already {_days(-f_stated)} after it is needed.")
        elif f_stated < buffer:
            out.append(f"{who}'s {kind}, {_day(stated)}, leaves only {_days(f_stated)} to spare.")
        if f_fc < buffer and fc["eta_forecast"] > stated:
            p90 = fc["stats"].get("slippage_p90_days")
            lead = "On top of that, " if f_stated < buffer else f"{who}'s {kind}, {_day(stated)}, looks fine, but "
            out.append(f"{lead}9 in 10 of its past orders for this item type ran up to {_days(p90)} late, "
                       f"so expect it around {_day(fc['eta_forecast'])}"
                       + (f", {_days(-f_fc)} late." if f_fc < 0 else f", leaving {_days(f_fc)} to spare."))
    eta_text = _day(max(etas)) if etas else ""
    if detail.get("uncovered_qty"):
        fc = detail["uncovered_forecast"]
        f_fc = (need - date.fromisoformat(fc["eta_forecast"])).days
        part = (f"{detail['uncovered_qty']:g} of {it['qty']:g} {it['uom']} not ordered"
                if detail["supplies"] else "Not ordered yet")
        out.append(f"{part}: with the usual {_days(fc['lead_days'])} lead time, ordering today means arrival around "
                   f"{_day(fc['eta_forecast'])}" + (f", {_days(-f_fc)} late." if f_fc < 0 else "."))
        if not etas or fc["eta_forecast"] > max(etas):
            eta_text = f"{_day(fc['eta_forecast'])} if ordered today"
    return out or list(it["risk_reasons"]), eta_text


def options_for(it: dict, buffer: int) -> list[str]:
    """Rule-based options to consider, cheapest first. Suggestions only: nobody has reviewed them."""
    out = []
    covering = [s for s in it.get("substitutes", []) if s.get("covers_need")]
    for s in covering[:2]:
        out.append(f"Use stock: {s['description']} ({s['qty_available']:g} at {s['location']}). {s['note']}.")
    open_lines = [s for s in it.get("supplies", []) if s.get("forecast")]
    for s in open_lines:
        stated_late = (it.get("float_days_stated") is not None and it["float_days_stated"] < buffer)
        stats = s["forecast"].get("stats", {})
        if stated_late:
            out.append(f"Expedite {s['supply_id']} with {s.get('supplier_name', s['supplier_id'])}; "
                       "if it cannot be recovered, re-plan the work that needs it.")
        elif stats.get("slippage_p90_days", 0) > 0:
            out.append(f"Expedite {s['supply_id']}, or line up an alternate supplier: 9 in 10 of "
                       f"{s.get('supplier_name', s['supplier_id'])}'s "
                       f"orders for this item type arrived up to {stats['slippage_p90_days']} days late.")
    if it.get("uncovered_qty") and not covering:
        f = it.get("float_days_forecast")
        late = f is not None and f < 0
        out.append("Place the PO now" + (" and re-plan the work: even ordering today arrives late." if late else "."))
    return out or ["Review with the buyer: no rule-based option applies."]


def market(db: str, pack, ctx, tools, months: int) -> list[dict]:
    try:
        latest = {s["series_id"]: s for s in tools["get_market_signals"]({})["series"]}
    except ToolError:
        return []
    out = []
    with connect(db) as c:
        for sid, info in pack.signals_for(None).items():
            rows = c.execute("SELECT period, value FROM external_signals WHERE series_id=? AND period<=? "
                             "ORDER BY period DESC LIMIT ?", (sid, ctx.as_of.isoformat(), months)).fetchall()
            if not rows:
                continue
            l = latest.get(sid, {})
            out.append({"id": sid, "label": info["label"], "unit": info["unit"],
                        "points": [[r["period"][:7], round(r["value"], 3)] for r in reversed(rows)],
                        "latest": l.get("latest_value"), "latest_period": l.get("latest_period"),
                        "change_3m": l.get("change_3m"), "change_12m": l.get("change_12m"),
                        "classes": [k for k, v in pack._signals["classes"].items() if sid in v]})
    return out


def imports(db: str | None) -> list[dict]:
    if not db or not Path(db).exists():
        return []
    with connect(db) as c:
        rows = c.execute("""SELECT source_id, rows_read, rows_loaded, approved_by, loaded_at FROM imports i
                            WHERE import_id = (SELECT max(import_id) FROM imports j WHERE j.source_id = i.source_id)
                            ORDER BY source_id""").fetchall()
    return [dict(r) for r in rows]


def backtest_results(history_db: str | None) -> list[dict]:
    if not history_db or not Path(history_db).exists():
        return []
    from lrisk.core.backtest import backtest
    out = []
    for rule, name in (("slippage", "Promised date + supplier's usual lateness (in use)"),
                       ("lead", "Supplier's slowest lead times (earlier rule)")):
        r = backtest(history_db, rule=rule)
        if "error" in r:
            return []
        out.append({"rule": name, **r["overall"]})
    return out


# ------------------------------------------------------------------ rendering
def render(data: dict) -> str:
    items = data["items"]
    late = [i for i in items if (i["float_days_forecast"] or 0) < 0]
    worst = min((i["float_days_forecast"] for i in items), default=None)
    no_po = [i for i in items if i.get("uncovered_qty")]

    def tile(value, label):
        return f'<div class="tile"><div class="num">{E(str(value))}</div><div class="lbl">{E(label)}</div></div>'

    tiles = "".join([
        tile(len(items), f"at risk, of {data['scanned']} open lines"),
        tile(len(late), "forecast to arrive late"),
        tile(f"{-worst} days" if worst is not None and worst < 0 else "none", "latest item late by"),
        tile(len(no_po), "with quantity not yet ordered"),
    ])

    rows = []
    for it in items:
        f = it["float_days_forecast"]
        if f is not None and f < 0:
            badge = f'<span class="badge crit"><span aria-hidden="true">●</span> {-f} days late</span>'
        else:
            badge = f'<span class="badge warn"><span aria-hidden="true">▲</span> {f} days to spare</span>'
        eta = it["eta_text"]
        lines = "".join(f"<li>{E(r)}</li>" for r in it["plain_reasons"])
        opts = "".join(f"<li>{E(o)}</li>" for o in it["options"])
        sup = []
        for s in it["supplies"]:
            fc = s.get("forecast") or {}
            st = fc.get("stats", {})
            track = (f"9 in 10 orders up to {st['slippage_p90_days']} days late; "
                     f"{round(st['late_share'] * 100)}% of {st['n']} past orders over a week late ({E(st['basis'])})"
                     if "slippage_p90_days" in st else "no usable history")
            sup.append(f"<tr><td>{E(s['supply_id'])}</td><td>{E(s['supplier_name'])} ({E(s['supplier_id'])})</td><td>{s['qty']:g}</td>"
                       f"<td>{E(s['status'])}</td><td>{E(s['promised_date'])}</td><td>{E(s['supplier_eta'] or '')}</td>"
                       f"<td>{E(fc.get('eta_forecast', 'delivered'))}</td><td>{track}</td></tr>")
        subs = "".join(_substitute_li(c) for c in it["substitutes"])
        notes = f"<p class='note'>Notes: {E(it['demand_notes'])}</p>" if it.get("demand_notes") else ""
        rows.append(f"""
<tr class="item">
  <td>{badge}</td>
  <td><strong>{E(it['description'])}</strong><div class="sub">{E(it['demand_id'])} · {it['qty']:g} {E(it['uom'])} · {E(it['area'] or '')}</div></td>
  <td class="date">{E(_day(it['need_by']))}</td><td class="date">{E(eta)}</td>
  <td><ul>{lines}</ul></td>
</tr>
<tr class="more"><td></td><td colspan="4"><details><summary>Orders, supplier record and options</summary>
  {notes}
  <table class="inner"><thead><tr><th>PO</th><th>Supplier</th><th>Qty</th><th>Status</th><th>Promised</th><th>Supplier ETA</th><th>Forecast</th><th>Track record</th></tr></thead>
  <tbody>{''.join(sup) or '<tr><td colspan="8">No PO placed.</td></tr>'}</tbody></table>
  {f'<p class="h4">Stock that could cover it</p><ul>{subs}</ul>' if subs else ''}
  <p class="h4">Options to consider <span class="tag">rule-based, not reviewed</span></p><ol>{opts}</ol>
</details></td></tr>""")

    market_html = ""
    if data["market"]:
        cards = []
        for m in data["market"]:
            changes = " · ".join(x for x in (f"3 months {m['change_3m']}" if m.get("change_3m") else "",
                                             f"12 months {m['change_12m']}" if m.get("change_12m") else "") if x)
            table = "".join(f"<tr><td>{E(p)}</td><td>{v:g}</td></tr>" for p, v in reversed(m["points"]))
            cards.append(f"""
<figure class="chart" data-series="{E(m['id'])}">
  <figcaption><strong>{E(m['label'])}</strong><span class="sub">{E(m['unit'])}. Latest {E(_num(m['latest']))} ({E(_month(m['latest_period']))}){' · ' + E(changes) if changes else ''}</span></figcaption>
  <div class="plot">{svg_line(m)}</div>
  <details><summary>Data</summary><table class="inner"><thead><tr><th>Month</th><th>Value</th></tr></thead><tbody>{table}</tbody></table></details>
</figure>""")
        market_html = f"""
<section><h2>Market trends</h2>
<p class="lead">Context only: these series never change a forecast date or a flag. Last {len(data['market'][0]['points'])} months, monthly.</p>
<div class="grid">{''.join(cards)}</div></section>"""

    backtest_html = ""
    if data["backtest"]:
        b = "".join(_backtest_tr(r) for r in data["backtest"])
        backtest_html = f"""
<section><h2>How good is the forecast?</h2>
<p class="lead">Each past order forecast using only the orders placed before it, then compared with what happened. A flag means the forecast was more than a week past the promise.</p>
<table><thead><tr><th>Forecast rule</th><th>Orders</th><th>Average error</th><th>Orders flagged</th><th>Flags that were late</th><th>Late orders caught</th></tr></thead><tbody>{b}</tbody></table>
<p class="note">Public delivery history (health commodities, not piping); its promised dates appear to have been revised over time, which flatters the promise.</p></section>"""

    src = "".join(_source_tr(i) for i in data["imports"])
    sources_html = f"""
<section><h2>Where the data comes from</h2>
<table><thead><tr><th>Source</th><th>Rows loaded</th><th>Loaded (UTC)</th><th>Mapping approved by</th></tr></thead><tbody>{src}</tbody></table>
<p class="note">Project demands, orders and stock are sample data. Only sources on the approved list can be loaded, each through a mapping a person approved.</p></section>""" if src else ""

    chart_data = json.dumps([{"id": m["id"], "points": m["points"]} for m in data["market"]]).replace("</", "<\\/")
    return PAGE.format(
        title=E(f"Lead-time risk: {data['project'] or 'no project'}"),
        project=E(data["project"] or "no project"), as_of=E(data["as_of"]), generated=E(data["generated"]),
        window=data["window_days"], buffer=data["buffer_days"], tiles=tiles,
        rows="".join(rows) or '<tr><td colspan="5">Nothing at risk in the look-ahead window.</td></tr>',
        market=market_html, backtest=backtest_html, sources=sources_html, chart_data=chart_data, script=SCRIPT)


W, H, PL, PR, PT, PB = 520, 200, 48, 64, 12, 26     # chart box and padding (kept in step with SCRIPT)


def _num(v: float) -> str:
    return f"{v:,.1f}" if abs(v) >= 100 else f"{v:.2f}"


def _month(period: str) -> str:
    from datetime import date
    return f"{date.fromisoformat(period[:7] + '-01'):%b %Y}" if period else ""


def _ticks(lo: float, hi: float, n: int = 4) -> list[float]:
    import math
    raw = (hi - lo) / n
    step = 10 ** math.floor(math.log10(raw))
    step *= next(m for m in (1, 2, 5, 10) if raw <= step * m)
    v, out = math.ceil(lo / step) * step, []
    while v <= hi + 1e-9:
        out.append(round(v, 6))
        v += step
    return out


def svg_line(m: dict) -> str:
    """One series as a static SVG line chart: hairline grid, 2px line, 10% area wash, end dot + label."""
    vals = [v for _, v in m["points"]]
    lo, hi = min(vals), max(vals)
    pad = (hi - lo) * 0.1 or 1
    lo, hi = lo - pad, hi + pad
    n = len(vals)
    x = lambda i: PL + (W - PL - PR) * (0.5 if n == 1 else i / (n - 1))
    y = lambda v: PT + (H - PT - PB) * (1 - (v - lo) / (hi - lo))
    parts = []
    for t in _ticks(lo, hi):
        parts.append(f'<line class="grid" x1="{PL}" x2="{W - PR}" y1="{y(t):.1f}" y2="{y(t):.1f}"/>'
                     f'<text class="axis" x="{PL - 6}" y="{y(t) + 4:.1f}" text-anchor="end">{t:g}</text>')
    if lo < 0 < hi:
        parts.append(f'<line class="zero" x1="{PL}" x2="{W - PR}" y1="{y(0):.1f}" y2="{y(0):.1f}"/>')
    for i, (period, _) in enumerate(m["points"]):
        if period.endswith("-01"):
            parts.append(f'<text class="axis" x="{x(i):.1f}" y="{H - 8}" text-anchor="middle">{period[:4]}</text>')
    d = "".join(f"{'L' if i else 'M'}{x(i):.1f},{y(v):.1f}" for i, v in enumerate(vals))
    if lo >= 0:   # a wash under the line only where the base means something; a signed series gets the zero line
        parts.append(f'<path class="area" d="{d}L{x(n - 1):.1f},{H - PB}L{x(0):.1f},{H - PB}Z"/>')
    parts.append(f'<path class="line" d="{d}"/>')
    parts.append(f'<circle class="dot" cx="{x(n - 1):.1f}" cy="{y(vals[-1]):.1f}" r="4"/>'
                 f'<text class="endlabel" x="{x(n - 1) + 8:.1f}" y="{y(vals[-1]) + 4:.1f}">{_num(vals[-1])}</text>')
    label = E(f"{m['label']}, monthly {m['points'][0][0]} to {m['points'][-1][0]}, latest {vals[-1]:g}")
    return (f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" aria-label="{label}" '
            f'data-lo="{lo}" data-hi="{hi}">{"".join(parts)}</svg>')


def _source_tr(i: dict) -> str:
    import re
    from lrisk.etl.sources import registry
    title = registry().get(i["source_id"], {}).get("title", i["source_id"])
    m = re.search(r"\(PR #(\d+), merged by ([^)]+)\)", i.get("approved_by") or "")
    who = f"PR #{m.group(1)}, merged by {m.group(2)}" if m else (i.get("approved_by") or "")
    return (f"<tr><td>{E(title)}</td><td>{i['rows_loaded']:,} of {i['rows_read']:,}</td>"
            f"<td class='date'>{E((i.get('loaded_at') or '')[:16])}</td><td>{E(who)}</td></tr>")


def _pct(v) -> str:
    return "" if v is None else f"{v:.0%}"


def _backtest_tr(r: dict) -> str:
    return (f"<tr><td>{E(r['rule'])}</td><td>{r['orders']:,}</td><td>{r['mae_days_forecast']} days</td>"
            f"<td>{_pct(r['flagged_share'])}</td><td>{_pct(r['precision'])}</td><td>{_pct(r['recall'])}</td></tr>")


def _substitute_li(c: dict) -> str:
    short = "" if c.get("covers_need", True) else f" (short by {c['qty_short']:g})"
    return (f"<li>{E(c['item_id'])}: {E(c['description'])}, {c['qty_available']:g} at {E(c['location'])}"
            f"{short}. {E(c['note'])}</li>")


def build(db: str, out_dir: str | Path, history_db: str | None = None, project: str | None = None,
          window_days: int = 120, buffer_days: int = 14) -> Path:
    data = gather(db, history_db, project, window_days, buffer_days)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "index.html").write_text(render(data))
    (out / ".nojekyll").write_text("")
    return out / "index.html"


SCRIPT = r"""
(() => {
  // The charts are already drawn (server-side SVG). This only adds the hover / keyboard readout.
  const data = Object.fromEntries(JSON.parse(document.getElementById('chart-data').textContent).map(s => [s.id, s.points]));
  const NS = 'http://www.w3.org/2000/svg';
  const W = 520, H = 200, L = 48, R = 64, T = 12, B = 26;
  const el = (n, a) => { const e = document.createElementNS(NS, n); for (const k in a) e.setAttribute(k, a[k]); return e; };
  document.querySelectorAll('figure.chart').forEach(fig => {
    const pts = data[fig.dataset.series], svg = fig.querySelector('svg'), box = fig.querySelector('.plot');
    if (!pts || !svg) return;
    const lo = +svg.dataset.lo, hi = +svg.dataset.hi, last = pts.length - 1;
    const x = i => L + (W - L - R) * (last ? i / last : 0.5);
    const y = v => T + (H - T - B) * (1 - (v - lo) / (hi - lo));
    const cross = el('line', {y1: T, y2: H - B, class: 'cross', visibility: 'hidden'});
    const dot = el('circle', {r: 5, class: 'dot', visibility: 'hidden'});
    const hit = el('rect', {x: L, y: T, width: W - L - R, height: H - T - B, fill: 'transparent', tabindex: 0});
    hit.setAttribute('aria-label', 'Use the left and right arrow keys to read values');
    svg.append(cross, dot, hit);
    const tip = document.createElement('div'); tip.className = 'tip'; tip.hidden = true; box.append(tip);
    let cur = last;
    const show = i => {
      cur = Math.max(0, Math.min(last, i));
      cross.setAttribute('x1', x(cur)); cross.setAttribute('x2', x(cur)); cross.setAttribute('visibility', 'visible');
      dot.setAttribute('cx', x(cur)); dot.setAttribute('cy', y(pts[cur][1])); dot.setAttribute('visibility', 'visible');
      tip.textContent = `${pts[cur][0]}: ${pts[cur][1]}`; tip.hidden = false;
      const w = box.getBoundingClientRect().width;
      tip.style.left = Math.min(Math.max(x(cur) / W * w - 50, 0), w - 120) + 'px';
    };
    const hide = () => { cross.setAttribute('visibility', 'hidden'); dot.setAttribute('visibility', 'hidden'); tip.hidden = true; };
    hit.addEventListener('pointermove', e => { const r = svg.getBoundingClientRect(); show(Math.round(((e.clientX - r.left) / r.width * W - L) / (W - L - R) * last)); });
    hit.addEventListener('pointerleave', hide);
    hit.addEventListener('focus', () => show(cur));
    hit.addEventListener('blur', hide);
    hit.addEventListener('keydown', e => { if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') { show(cur + (e.key === 'ArrowLeft' ? -1 : 1)); e.preventDefault(); } });
  });
})();
"""

PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
:root {{ --bg:#ffffff; --surface:#f7f7f5; --line:#e6e6e3; --text:#191919; --text2:#666666; --series:#257de0;
         --crit:#dc3c3d; --warn:#fbb315; --crit-bg:#fbebeb; --warn-bg:#f9eeda; }}
@media (prefers-color-scheme: dark) {{
  :root {{ --bg:#191919; --surface:#222221; --line:#333331; --text:#efefef; --text2:#9c9c9c; --series:#338ced;
           --crit:#dc3c3d; --warn:#fbb315; --crit-bg:#3a2020; --warn-bg:#3a3220; }} }}
* {{ box-sizing:border-box; }}
body {{ margin:0; background:var(--bg); color:var(--text); font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; }}
main {{ max-width:1100px; margin:0 auto; padding:32px 20px 64px; }}
h1 {{ font-size:26px; margin:0 0 4px; }} h2 {{ font-size:19px; margin:40px 0 6px; }}
.byline,.sub,.note,.lead {{ color:var(--text2); }} .sub {{ display:block; font-size:13px; }}
.note {{ font-size:13px; }} .h4 {{ font-weight:600; margin:14px 0 4px; }}
.banner {{ background:var(--surface); border:1px solid var(--line); border-radius:8px; padding:10px 14px; margin:16px 0; font-size:14px; }}
.tiles {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:12px; margin:20px 0 8px; }}
.tile {{ background:var(--surface); border-radius:8px; padding:14px 16px; }}
.num {{ font-size:28px; font-weight:650; }} .lbl {{ color:var(--text2); font-size:13px; }}
table {{ width:100%; border-collapse:collapse; font-size:14px; }}
th {{ text-align:left; font-weight:600; color:var(--text2); border-bottom:1px solid var(--line); padding:8px 8px; }}
td {{ border-bottom:1px solid var(--line); padding:10px 8px; vertical-align:top; }}
tr.item td {{ border-bottom:none; }} tr.more td {{ padding-top:0; }}
td ul, td ol {{ margin:0; padding-left:18px; }} td.date {{ white-space:nowrap; }}
.inner {{ margin:8px 0; font-size:13px; }} .inner td,.inner th {{ padding:6px; }}
details summary {{ cursor:pointer; color:var(--series); font-size:13px; }}
.badge {{ display:inline-block; white-space:nowrap; border-radius:999px; padding:2px 10px; font-size:13px; font-weight:600; }}
.badge.crit {{ background:var(--crit-bg); }} .badge.crit span {{ color:var(--crit); }}
.badge.warn {{ background:var(--warn-bg); }} .badge.warn span {{ color:var(--warn); }}
.tag {{ font-weight:400; font-size:12px; color:var(--text2); border:1px solid var(--line); border-radius:999px; padding:1px 8px; }}
.grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(420px,1fr)); gap:20px; }}
.chart {{ margin:0; background:var(--surface); border-radius:8px; padding:14px 16px; }}
.plot {{ position:relative; margin-top:8px; }}
svg .grid {{ stroke:var(--line); stroke-width:1; }} svg .zero {{ stroke:var(--text2); stroke-width:1; }}
svg .axis {{ fill:var(--text2); font-size:11px; }} svg .endlabel {{ fill:var(--text); font-size:12px; font-weight:600; }}
svg .line {{ fill:none; stroke:var(--series); stroke-width:2; stroke-linejoin:round; stroke-linecap:round; }}
svg .area {{ fill:var(--series); opacity:.10; }} svg .dot {{ fill:var(--series); stroke:var(--surface); stroke-width:2; }}
svg .cross {{ stroke:var(--text2); stroke-width:1; }} svg rect:focus {{ outline:none; }}
.tip {{ position:absolute; top:0; background:var(--bg); color:var(--text); border:1px solid var(--line); border-radius:6px; padding:3px 8px; font-size:12px; pointer-events:none; white-space:nowrap; }}
footer {{ margin-top:48px; color:var(--text2); font-size:13px; }}
@media (max-width:640px) {{ .grid {{ grid-template-columns:1fr; }} td,th {{ padding:6px 4px; }} }}
</style></head><body><main>
<h1>Lead-time risk: {project}</h1>
<div class="byline">Data as of {as_of} · page built {generated} · look-ahead {window} days · buffer {buffer} days</div>
<div class="banner">A read-only report built by fixed rules, with no AI. Options are suggestions: nothing here has been reviewed or approved. Sample project data and public market data only.</div>
<div class="tiles">{tiles}</div>

<section><h2>Items at risk</h2>
<p class="lead">Lines whose forecast arrival leaves less than {buffer} days before they are needed, latest first. The forecast is the supplier's date, pushed back by how late that supplier usually runs.</p>
<table><thead><tr><th>Status</th><th>Item</th><th>Needed by</th><th>Forecast arrival</th><th>Why</th></tr></thead>
<tbody>{rows}</tbody></table></section>
{market}
{backtest}
{sources}
<footer>Generated by <code>python -m lrisk.cli report</code>. The interactive app, where actions are approved, runs locally with <code>./run.sh</code>.</footer>
</main>
<script type="application/json" id="chart-data">{chart_data}</script>
<script>{script}</script>
</body></html>
"""
