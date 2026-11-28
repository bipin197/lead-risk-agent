"""Profile: a compact summary of each column, so the agent never has to read the whole file."""
from __future__ import annotations

import re
from collections import Counter
from datetime import datetime

DATE_FORMATS = ["%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y", "%d-%b-%y", "%d-%b-%Y", "%d.%m.%Y", "%Y%m%d", "%m/%d/%y",
                "%d %b %Y", "%b %d, %Y"]
_NUM = re.compile(r"^-?[\d,]*\.?\d+(e-?\d+)?$", re.I)


def parse_date(value: str, formats: list[str]) -> str | None:
    for f in formats:
        try:
            return datetime.strptime(value, f).date().isoformat()
        except ValueError:
            pass
    return None


def is_number(value: str) -> bool:
    return bool(_NUM.match(value.replace(" ", "")))


def profile_columns(columns: list[str], rows: list[dict], top: int = 6) -> list[dict]:
    out = []
    n = len(rows)
    for col in columns:
        vals = [r.get(col, "") for r in rows]
        filled = [v for v in vals if v != ""]
        counts = Counter(filled)
        info = {"column": col, "filled": len(filled), "blank": n - len(filled), "distinct": len(counts),
                "top_values": [[v[:60], c] for v, c in counts.most_common(top)]}
        if filled:
            numeric = sum(1 for v in filled if is_number(v))
            info["numeric_share"] = round(numeric / len(filled), 3)
            # date formats: which ones parse which share of the non-blank values
            fmts = {}
            for f in DATE_FORMATS:
                ok = sum(c for v, c in counts.items() if parse_date(v, [f]))
                if ok:
                    fmts[f] = round(ok / len(filled), 3)
            if fmts:
                info["date_formats"] = dict(sorted(fmts.items(), key=lambda kv: -kv[1])[:4])
                parsed = {v for v in counts if parse_date(v, list(fmts))}
                odd = Counter({v: c for v, c in counts.items() if v not in parsed})
                if odd and sum(odd.values()) < len(filled):
                    info["non_date_values"] = [[v[:60], c] for v, c in odd.most_common(top)]
            elif 0 < numeric < len(filled):
                odd = Counter({v: c for v, c in counts.items() if not is_number(v)})
                info["non_numeric_values"] = [[v[:60], c] for v, c in odd.most_common(top)]
        out.append(info)
    return out
