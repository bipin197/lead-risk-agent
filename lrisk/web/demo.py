"""Scripted stand-in for the model, so the web UI can be tried without an API key.

It reads the real tool results and follows a fixed plan: scan the project, open the top items in parallel,
check a supplier, look for substitutes, propose actions, propose an alternative if one is rejected, then write
a report that cites refs. It is not intelligent and always takes the same path; it exists to exercise the
loop, the approval gate and the page end to end.
"""
from __future__ import annotations

import json
import re
import time

from lrisk.agent.llm import LLMResponse, text, tool_use


def _history(messages: list[dict]) -> list[dict]:
    """Every tool call so far, paired with its result: {name, input, ref, data, error}."""
    uses: dict[str, dict] = {}
    out: list[dict] = []
    for m in messages:
        if not isinstance(m["content"], list):
            continue
        for b in m["content"]:
            if m["role"] == "assistant" and b.get("type") == "tool_use":
                uses[b["id"]] = b
            elif m["role"] == "user" and b.get("type") == "tool_result":
                u = uses.get(b["tool_use_id"], {})
                body = b.get("content", "")
                ref = re.search(r'"ref": "(R\d+)"|ref (R\d+)', body)
                try:
                    data = json.loads(body)["data"]
                except (ValueError, KeyError, TypeError):
                    data = None  # truncated or compacted
                out.append({"name": u.get("name"), "input": u.get("input", {}),
                            "ref": (ref[1] or ref[2]) if ref else None, "data": data, "error": bool(b.get("is_error"))})
    return out


def _find(h: list[dict], name: str, **match) -> dict | None:
    return next((r for r in h if r["name"] == name and all(r["input"].get(k) == v for k, v in match.items())), None)


def _cell(s) -> str:
    return str(s if s is not None else "").replace("|", "/")


class DemoLLM:
    def __init__(self, delay: float = 0.9):
        self.delay = delay
        self._n = 0

    def _id(self) -> str:
        self._n += 1
        return f"demo_{self._n}"

    def _reply(self, messages, blocks, stop="tool_use") -> LLMResponse:
        usage = {"input_tokens": len(json.dumps(messages)) // 4, "output_tokens": len(json.dumps(blocks)) // 4}
        return LLMResponse(blocks, stop, usage)

    def create(self, *, system: str, tools: list[dict], messages: list[dict], max_tokens: int = 4096,
               tool_choice: dict | None = None) -> LLMResponse:
        if self.delay:
            time.sleep(self.delay)
        m = re.search(r"for project (\S+?)\. ", system)
        project = m[1] if m else "PRJ-ALPHA"
        h = _history(messages)
        if tool_choice == {"type": "none"}:
            return self._reply(messages, [text(self._report(project, h, cut_short=True))], "end_turn")

        scan = _find(h, "find_at_risk")
        if not scan:
            return self._reply(messages, [
                text(f"I'll start with a scan of {project} for items likely to arrive late."),
                tool_use(self._id(), "find_at_risk", {"project": project})])
        items = (scan["data"] or {}).get("items", []) if not scan["error"] else []
        if not items:
            return self._reply(messages, [text(self._report(project, h))], "end_turn")
        top = items[:3]

        if not _find(h, "get_demand_detail"):
            calls = [tool_use(self._id(), "get_demand_detail", {"demand_id": i["demand_id"]}) for i in top]
            sup = next((i for i in top if i.get("supplier_id")), None)
            if sup:
                calls.append(tool_use(self._id(), "get_supplier_history",
                                      {"supplier_id": sup["supplier_id"], "item_class": sup["item_class"]}))
            return self._reply(messages, [text(
                f"{len(items)} items are flagged. Opening the {len(top)} most critical in parallel, "
                "and checking the supplier's track record.")] + calls)

        no_po = [i for i in top if i.get("status") == "NO_PO" and not _find(h, "find_substitutes", item_id=i["item_id"])]
        if no_po:
            return self._reply(messages, [text("Nothing is on order for some of these. Checking stock for substitutes.")]
                               + [tool_use(self._id(), "find_substitutes", {"item_id": i["item_id"], "demand_id": i["demand_id"]}) for i in no_po])

        proposals = [r for r in h if r["name"] == "propose_action"]
        if not proposals:
            return self._reply(messages, [text("Proposing mitigations for the two most critical items.")]
                               + [tool_use(self._id(), "propose_action", self._proposal(i, scan, h)) for i in top[:2]])

        rejected = [p for p in proposals if p["error"] and isinstance(p["data"], dict) and p["data"].get("rejected_by_human")]
        alt_done = {p["input"].get("demand_id") for p in proposals if p["input"].get("action_type") == "RESEQUENCE_WORK"}
        retry = [p for p in rejected if p["input"].get("demand_id") not in alt_done]
        if retry:
            return self._reply(messages, [text("A proposal was rejected. Proposing re-sequencing the work instead.")] + [
                tool_use(self._id(), "propose_action", {
                    "demand_id": p["input"]["demand_id"], "action_type": "RESEQUENCE_WORK",
                    "rationale": f"The first proposal was rejected ({p['data'].get('reason')}) [{p['ref']}]. "
                                 f"If supply cannot be brought forward, plan the work around the late item [{scan['ref']}]."})
                for p in retry])

        return self._reply(messages, [text(self._report(project, h))], "end_turn")

    # ------------------------------------------------------------------ content
    def _proposal(self, item: dict, scan: dict, h: list[dict]) -> dict:
        d = item["demand_id"]
        detail = _find(h, "get_demand_detail", demand_id=d)
        refs = f"[{scan['ref']}]" + (f" [{detail['ref']}]" if detail else "")
        reason = (item.get("risk_reasons") or ["forecast float below buffer"])[0]
        if item.get("status") == "NO_PO":
            sub = _find(h, "find_substitutes", item_id=item["item_id"])
            cands = [c for c in ((sub or {}).get("data") or {}).get("candidates", []) if "ENGINEERING" not in c["note"]]
            if cands:
                c = cands[0]
                return {"demand_id": d, "action_type": "USE_INVENTORY_SUBSTITUTE",
                        "rationale": f"{reason} {refs}. {c['qty_available']:g} of {c['description']} are in stock at "
                                     f"{c['location']} ({c['note']}) [{sub['ref']}].",
                        "details": {"substitute_item_id": c["item_id"], "location": c["location"]}}
            return {"demand_id": d, "action_type": "PLACE_PO_NOW", "rationale": f"{reason} {refs}."}
        hist = _find(h, "get_supplier_history", supplier_id=item.get("supplier_id"))
        extra = f" Supplier {item['supplier_id']} slips {hist['data']['mean_slippage_days']} days on average [{hist['ref']}]." \
            if hist and isinstance(hist["data"], dict) and "mean_slippage_days" in hist["data"] else ""
        return {"demand_id": d, "action_type": "EXPEDITE", "rationale": f"{reason} {refs}.{extra}"}

    def _report(self, project: str, h: list[dict], cut_short: bool = False) -> str:
        scan = _find(h, "find_at_risk")
        if not scan or scan["error"] or not scan["data"]:
            return f"## Summary\n\nI could not scan {project}, so there is nothing to report.\n\n_Demo mode: written by a script, not by Claude._"
        d, R = scan["data"], scan["ref"]
        items = d.get("items", [])
        lines = ["## Summary", ""]
        if not items:
            lines += [f"No items on {project} are at risk in the look-ahead window [{R}]."]
        else:
            worst = ", ".join(f"{i['demand_id']} ({i['float_days_forecast']} days)" for i in items[:3])
            lines += [f"{d['total_at_risk']} of {d['open_demands_scanned']} open demands on {project} are at risk [{R}]. "
                      f"The most critical by forecast float are {worst} [{R}].", "",
                      "## At-risk items", "",
                      "| Demand | Item | Need-by | Float (days) | Main reason | Refs |", "| --- | --- | --- | --- | --- | --- |"]
            for i in items:
                det = _find(h, "get_demand_detail", demand_id=i["demand_id"])
                refs = f"[{R}]" + (f" [{det['ref']}]" if det else "")
                reason = (i.get("risk_reasons") or [""])[0]
                lines.append(f"| {i['demand_id']} | {_cell(i['description'])} | {i['need_by']} | "
                             f"{i['float_days_forecast']} | {_cell(reason)} | {refs} |")
        lines += ["", "## Actions", ""]
        proposals = [r for r in h if r["name"] == "propose_action"]
        if not proposals:
            lines.append("- None proposed.")
        for p in proposals:
            what = f"{p['input'].get('action_type')} for {p['input'].get('demand_id')}"
            data = p["data"] if isinstance(p["data"], dict) else {}
            if not p["error"]:
                lines.append(f"- {what}: **approved**, recorded as action {data.get('action_id')} [{p['ref']}]")
            elif data.get("rejected_by_human"):
                lines.append(f"- {what}: **rejected** ({_cell(data.get('reason'))}) [{p['ref']}]")
            else:
                lines.append(f"- {what}: failed ({_cell(data.get('error'))}) [{p['ref']}]")
        opened = len({r["input"].get("demand_id") for r in h if r["name"] == "get_demand_detail"})
        lines += ["", "## Gaps", "",
                  f"- Opened full detail for {opened} of {len(items)} listed items; the rest rely on the scan [{R}]."]
        if d.get("has_more"):
            lines.append(f"- {d['total_at_risk'] - len(items)} more at-risk items were not listed (paged) [{R}].")
        if cut_short:
            lines.append("- Stopped early at the step limit, so later checks were not done.")
        lines += ["", "_Demo mode: this report was written by a script, not by Claude._"]
        return "\n".join(lines)
