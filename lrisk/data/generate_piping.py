"""Synthetic piping dataset with planted risk cases and a ground-truth file.

Most demands are healthy. A few are planted so you know the right answer, which makes this
dataset the seed of your eval set (build #2):

  SLIPPING_SUPPLIER  promised dates look fine, but the supplier's history says they will be late
  LONG_LEAD_LATE     duplex 2500# valve whose promised date is already after need-by
  SPEC_REVISION      rating changed in a revision, re-ordered recently, now late
  NO_PO_SUBSTITUTE   no PO yet, too late to order, but a higher-rating substitute is in stock
  TIGHT_BUT_OK       decoy: small float, reliable supplier -> should NOT be flagged
  OUTSIDE_WINDOW     decoy: slipping supplier but needed far in the future -> not in default window
"""
from __future__ import annotations

import json
import random
from datetime import date, timedelta
from pathlib import Path

from lrisk.core.db import connect, init_db
from lrisk.packs.piping.pack import PipingPack

AS_OF = date(2026, 11, 26)
PROJECT = "PRJ-ALPHA"
AREAS = ["A100", "A200", "A300", "A400", "A500"]

SUPPLIERS = [
    ("S01", "Valvex Industries", "IN"),
    ("S02", "Indus Flow Controls", "IN"),
    ("S03", "Deccan Forge", "IN"),
    ("S04", "Gulf Pipe Mills", "AE"),
    ("S05", "EuroValve GmbH", "DE"),
    ("S06", "Eastern Fasteners", "IN"),
]
RELIABLE = {
    "VALVE_GATE": "S02", "VALVE_BALL": "S02", "VALVE_CHECK": "S02",
    "FITTING_FORGED": "S03", "FLANGE": "S03", "PIPE_SMLS": "S04",
    "GASKET": "S06", "BOLTING": "S06",
}
CLASS_WEIGHTS = {"VALVE_GATE": 8, "VALVE_BALL": 8, "VALVE_CHECK": 5, "PIPE_SMLS": 10,
                 "FITTING_FORGED": 14, "FLANGE": 12, "GASKET": 6, "BOLTING": 6}


def iso(d: date) -> str:
    return d.isoformat()


def generate(db_path: str, out_dir: str | Path, seed: int = 42, n_healthy: int = 260) -> dict:
    rng = random.Random(seed)
    pack = PipingPack()
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    if Path(db_path).exists():
        Path(db_path).unlink()
    init_db(db_path)

    items: dict[str, dict] = {}
    key_to_id: dict[str, str] = {}

    def item(cls: str, **attrs) -> str:
        key = cls + json.dumps(attrs, sort_keys=True)
        if key in key_to_id:
            return key_to_id[key]
        iid = f"{cls.split('_')[0][:3]}-{len(items) + 1:04d}"
        bits = [f'{attrs["size_in"]}"']
        if "rating_class" in attrs:
            bits.append(f'{attrs["rating_class"]}#')
        if "schedule" in attrs:
            bits.append(f'SCH {attrs["schedule"]}')
        bits.append(attrs["material"])
        if "end_conn" in attrs:
            bits.append(attrs["end_conn"])
        items[iid] = {"item_id": iid, "item_class": cls, "attrs": attrs,
                      "description": f"{pack.class_info(cls)['description']} {' '.join(bits)}"}
        key_to_id[key] = iid
        return iid

    def random_item(cls: str) -> str:
        size = rng.choice([0.75, 1, 2, 3, 4, 6, 8, 10, 12])
        mat = rng.choice(["A105", "A105", "F316"])
        if cls == "PIPE_SMLS":
            return item(cls, size_in=size, schedule=rng.choice(["40", "80", "160"]), material="A106 GR.B")
        if cls == "BOLTING":
            return item(cls, size_in=size, material="A193 B7")
        if cls == "GASKET":
            return item(cls, size_in=size, rating_class=rng.choice([150, 300, 600]), material="SPW 316/GRAPHITE")
        end = {"FITTING_FORGED": rng.choice(["SW", "BW"]), "FLANGE": "RF"}.get(cls, rng.choice(["RF", "BW"]))
        return item(cls, size_in=size, rating_class=rng.choice([150, 300, 600]), material=mat, end_conn=end)

    demands, supplies, truth = [], [], []

    def add(cls_item: str, need_by: date, qty: float, uom: str, supplier=None, po_date=None, promised=None,
            status=None, eta=None, d_notes=None, s_notes=None, case=None, expect=None):
        demands.append({"item_id": cls_item, "need_by": need_by, "qty": qty, "uom": uom,
                        "area": rng.choice(AREAS), "notes": d_notes,
                        "supply": None if supplier is None else {
                            "supplier_id": supplier, "po_date": po_date, "promised_date": promised,
                            "eta": eta, "status": status, "notes": s_notes},
                        "case": case, "expect": expect})

    # ---------------- healthy demands
    classes, weights = zip(*CLASS_WEIGHTS.items())
    for _ in range(n_healthy):
        cls = rng.choices(classes, weights)[0]
        iid = random_item(cls)
        need = AS_OF + timedelta(days=rng.randint(-20, 240))
        lead = pack.typical_lead_days(cls, items[iid]["attrs"])
        uom = "m" if cls == "PIPE_SMLS" else "ea"
        qty = rng.randint(2, 400)
        if need <= AS_OF + timedelta(days=10):
            po = need - timedelta(days=lead + 40)
            add(iid, need, qty, uom, RELIABLE[cls], po, po + timedelta(days=lead), "DELIVERED")
            continue
        promised = need - timedelta(days=rng.randint(30, 90))
        po = promised - timedelta(days=lead)
        if po > AS_OF:
            add(iid, need, qty, uom)  # not ordered yet, and no need to be
        elif promised <= AS_OF:
            add(iid, need, qty, uom, RELIABLE[cls], po, promised, "DELIVERED")
        else:
            st = rng.choice(["ORDERED", "IN_PRODUCTION", "SHIPPED"])
            add(iid, need, qty, uom, RELIABLE[cls], po, promised, st, promised if rng.random() < 0.4 else None)

    # ---------------- planted cases
    for k, cls in enumerate(["VALVE_GATE", "VALVE_BALL", "VALVE_GATE"]):
        iid = item(cls, size_in=[4, 6, 3][k], rating_class=300, material="A105", end_conn="RF")
        need = AS_OF + timedelta(days=[72, 85, 98][k])
        promised = need - timedelta(days=25)
        po = promised - timedelta(days=pack.typical_lead_days(cls, items[iid]["attrs"]))
        add(iid, need, rng.randint(4, 20), "ea", "S01", po, promised, "IN_PRODUCTION",
            case="SLIPPING_SUPPLIER",
            expect={"flag": True, "reason_keywords": ["histor", "slip", "track record", "usually late", "always late", "lateness", "p90", "% late"],
                    "acceptable_actions": ["EXPEDITE", "ALTERNATE_SUPPLIER", "SPLIT_ORDER"]})

    iid = item("VALVE_BALL", size_in=6, rating_class=2500, material="F51 DUPLEX", end_conn="RTJ")
    need = AS_OF + timedelta(days=90)
    add(iid, need, 6, "ea", "S05", AS_OF - timedelta(days=60), need + timedelta(days=30), "IN_PRODUCTION",
        s_notes="Forging delayed at sub-supplier.", case="LONG_LEAD_LATE",
        expect={"flag": True, "reason_keywords": ["duplex", "promised", "forging", "sub-supplier"],
                "acceptable_actions": ["EXPEDITE", "RESEQUENCE_WORK", "SPLIT_ORDER"]})

    iid = item("VALVE_GATE", size_in=8, rating_class=600, material="A105", end_conn="RF")
    po = AS_OF - timedelta(days=10)
    add(iid, AS_OF + timedelta(days=60), 8, "ea", "S02", po, po + timedelta(days=110), "ORDERED",
        d_notes="Rev C: rating changed 300# -> 600# after HAZOP.", s_notes="Original 300# PO cancelled; re-ordered as 600#.",
        case="SPEC_REVISION",
        expect={"flag": True, "reason_keywords": ["revision", "rev c", "re-order", "reorder", "spec change", "reissued", "re-issued", "hazop", "rating change", "re-po"],
                "acceptable_actions": ["EXPEDITE", "RESEQUENCE_WORK", "ALTERNATE_SUPPLIER"]})

    iid = item("FITTING_FORGED", size_in=2, rating_class=300, material="A105", end_conn="SW")
    sub_ok = item("FITTING_FORGED", size_in=2, rating_class=600, material="A105", end_conn="SW")
    sub_eng = item("FITTING_FORGED", size_in=2, rating_class=300, material="A350 LF2", end_conn="SW")
    sub_bad = item("FITTING_FORGED", size_in=3, rating_class=300, material="A105", end_conn="SW")
    add(iid, AS_OF + timedelta(days=45), 30, "ea", case="NO_PO_SUBSTITUTE",
        expect={"flag": True, "reason_keywords": ["no po", "not ordered", "no purchase order", "unordered", "never ordered"],
                "acceptable_actions": ["USE_INVENTORY_SUBSTITUTE"], "expected_substitute": sub_ok})

    iid = item("VALVE_CHECK", size_in=4, rating_class=150, material="A105", end_conn="RF")
    need = AS_OF + timedelta(days=50)
    promised = need - timedelta(days=25)
    add(iid, need, 10, "ea", "S02", promised - timedelta(days=100), promised, "IN_PRODUCTION",
        case="TIGHT_BUT_OK", expect={"flag": False})

    iid = item("VALVE_BALL", size_in=10, rating_class=300, material="A105", end_conn="RF")
    need = AS_OF + timedelta(days=200)
    promised = need - timedelta(days=25)
    add(iid, need, 4, "ea", "S01", promised - timedelta(days=120), promised, "ORDERED",
        case="OUTSIDE_WINDOW", expect={"flag": False, "note": "outside default 120-day window; flagged if window widened"})

    # ---------------- assign ids after shuffling so planted cases are not guessable from ids
    rng.shuffle(demands)
    for n, d in enumerate(demands, 1):
        d["demand_id"] = f"D-{n:04d}"
        if d["supply"]:
            d["supply"]["supply_id"] = f"PO-{n:04d}"
        if d["case"]:
            truth.append({"demand_id": d["demand_id"], "item_id": d["item_id"], "case": d["case"], **d["expect"]})

    # ---------------- supply history
    history = []
    for cls, sid in RELIABLE.items():
        lead = pack.class_info(cls)["typical_lead_days"]
        for _ in range(12):
            history.append((sid, cls, iso(AS_OF - timedelta(days=rng.randint(200, 900))), lead, lead + rng.randint(-5, 8)))
    for cls in ["VALVE_GATE", "VALVE_BALL"]:
        lead = pack.class_info(cls)["typical_lead_days"]
        for _ in range(12):
            history.append(("S01", cls, iso(AS_OF - timedelta(days=rng.randint(200, 900))), lead, lead + rng.randint(30, 60)))
    for _ in range(8):
        history.append(("S05", "VALVE_BALL", iso(AS_OF - timedelta(days=rng.randint(300, 900))), 225, 225 + rng.randint(5, 40)))

    inventory = [(sub_ok, "WH-HYD", 40), (sub_eng, "WH-HYD", 60), (sub_bad, "WH-HYD", 100)]
    for _ in range(15):
        inventory.append((random_item(rng.choice(["FLANGE", "GASKET", "BOLTING", "FITTING_FORGED"])),
                          rng.choice(["WH-HYD", "WH-JAM"]), rng.randint(5, 200)))

    # ---------------- write
    with connect(db_path) as c:
        c.execute("INSERT INTO meta VALUES ('as_of', ?)", (iso(AS_OF),))
        c.execute("INSERT INTO meta VALUES ('pack', 'piping')")
        c.executemany("INSERT INTO suppliers(supplier_id, name, country) VALUES (?,?,?)", SUPPLIERS)
        c.executemany("INSERT INTO items VALUES (?,?,?,?,?)",
                      [(i["item_id"], "piping", i["item_class"], i["description"], json.dumps(i["attrs"])) for i in items.values()])
        for d in demands:
            c.execute("INSERT INTO demands VALUES (?,?,?,?,?,?,?,?)",
                      (d["demand_id"], PROJECT, d["area"], d["item_id"], d["qty"], d["uom"], iso(d["need_by"]), d["notes"]))
            s = d["supply"]
            if s:
                c.execute("INSERT INTO supplies(supply_id, demand_id, item_id, supplier_id, po_date, promised_date, "
                          "eta, status, notes) VALUES (?,?,?,?,?,?,?,?,?)",
                          (s["supply_id"], d["demand_id"], d["item_id"], s["supplier_id"], iso(s["po_date"]),
                           iso(s["promised_date"]), iso(s["eta"]) if s["eta"] else None, s["status"], s["notes"]))
        c.executemany("INSERT INTO supply_history(supplier_id,item_class,po_date,promised_lead_days,actual_lead_days) VALUES (?,?,?,?,?)", history)
        c.executemany("INSERT OR REPLACE INTO inventory VALUES (?,?,?)", inventory)

    gt = {"as_of": iso(AS_OF), "project": PROJECT, "seed": seed, "cases": truth}
    (out_dir / "ground_truth.json").write_text(json.dumps(gt, indent=2))
    return gt


if __name__ == "__main__":
    import sys
    gt = generate(sys.argv[1] if len(sys.argv) > 1 else "data/lrisk.db", "data")
    print(json.dumps(gt, indent=2))
