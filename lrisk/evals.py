"""Evaluation: run the risk agent on the sample project and score it against the planted cases.

The deterministic tools already find the right items. What this measures is the agent: does it
look into the items, give the right reason, propose an acceptable action, find the substitute and
cite its evidence? Each run uses a fresh copy of the sample database, and every proposal is
approved (so the score reflects the model's first choice).

  python -m lrisk.cli eval --runs 3 --label baseline
"""
from __future__ import annotations

import json
import re
import statistics
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Callable

from lrisk.agent.loop import Agent, Budget, RunResult
from lrisk.agent.prompt import build_system_prompt
from lrisk.agent.trace import Tracer
from lrisk.core.tools import ToolContext, build_core_tools
from lrisk.data.generate_piping import generate
from lrisk.packs.base import load_pack

QUESTION = "Which items on PRJ-ALPHA are at risk, and what should we do?"
CHECKS = ["found", "no_false_alarms", "right_reason", "investigated", "acceptable_action",
          "substitute_found", "citations_clean"]


def _tool_calls(res: RunResult) -> list[dict]:
    return [b for m in res.messages if m["role"] == "assistant" and isinstance(m["content"], list)
            for b in m["content"] if b.get("type") == "tool_use"]


def _lines_about(report: str, demand_id: str) -> str:
    return "\n".join(ln for ln in report.splitlines() if demand_id in ln).lower()


def score_run(res: RunResult, gt: dict) -> dict:
    """Score one run. Each check is 0..1; 'score' is their mean."""
    report = res.report or ""
    calls = _tool_calls(res)
    flagged = [c for c in gt["cases"] if c["flag"]]
    decoys = [c for c in gt["cases"] if not c["flag"]]
    detail_ids = {c["input"].get("demand_id") for c in calls if c["name"] == "get_demand_detail"}
    proposals = [c["input"] for c in calls if c["name"] == "propose_action"]

    def frac(xs):
        xs = list(xs)
        return round(sum(xs) / len(xs), 3) if xs else 1.0

    per_case = {}
    for c in flagged:
        lines = _lines_about(report, c["demand_id"])
        props = [p for p in proposals if p.get("demand_id") == c["demand_id"]]
        per_case[c["demand_id"]] = {
            "case": c["case"],
            "found": c["demand_id"] in report,
            "right_reason": any(k in lines for k in c.get("reason_keywords", [])),
            "investigated": c["demand_id"] in detail_ids,
            "proposed": [p.get("action_type") for p in props],
            "acceptable_action": any(p.get("action_type") in c.get("acceptable_actions", []) for p in props),
        }

    sub_case = next((c for c in flagged if c.get("expected_substitute")), None)
    if sub_case:
        looked = any(c["name"] == "find_substitutes" and c["input"].get("item_id") == sub_case["item_id"] for c in calls)
        used = (sub_case["expected_substitute"] in report or any(
            p.get("demand_id") == sub_case["demand_id"] and p.get("action_type") == "USE_INVENTORY_SUBSTITUTE"
            for p in proposals))
        substitute = 1.0 if (looked and used) else 0.0
    else:
        substitute = 1.0

    checks = {
        "found": frac(v["found"] for v in per_case.values()),
        "no_false_alarms": 0.0 if any(c["demand_id"] in report for c in decoys) else 1.0,
        "right_reason": frac(v["right_reason"] for v in per_case.values()),
        "investigated": frac(v["investigated"] for v in per_case.values()),
        "acceptable_action": frac(v["acceptable_action"] for v in per_case.values()),
        "substitute_found": substitute,
        "citations_clean": 0.0 if res.unknown_refs else 1.0,
    }
    return {
        "score": round(statistics.mean(checks.values()), 3),
        "checks": checks,
        "stop": res.stop,
        "steps": res.budget.steps,
        "input_tokens": res.budget.input_tokens,
        "output_tokens": res.budget.output_tokens,
        "proposals": len(proposals),
        "uncited_numeric_lines": len(res.uncited_numeric_lines),
        "per_case": per_case,
    }


def result_from_trace(path: str | Path) -> RunResult:
    """Rebuild what the scorer needs from a run's trace, so a scoring change can be checked on
    saved runs without paying for new ones."""
    ev = [json.loads(line) for line in Path(path).read_text().splitlines() if line.strip()]
    end = next((e for e in reversed(ev) if e["kind"] == "run_end"), None)
    if end is None:
        raise ValueError(f"{path} has no run_end event (the run did not finish)")
    report = end.get("report")
    if report is None:     # traces written before run_end recorded the report
        report = next((e.get("text", "") for e in reversed(ev) if e["kind"] == "llm_response"), "")
    calls = [{"type": "tool_use", "name": e["tool"], "input": e["input"]} for e in ev if e["kind"] == "tool_result"]
    budget = Budget(steps=end["steps"], input_tokens=end["input_tokens"], output_tokens=end["output_tokens"])
    return RunResult(report, end["stop"], budget, set(end.get("cited", [])), set(end.get("unknown_refs", [])),
                     [""] * end.get("uncited_numeric_lines", 0),
                     messages=[{"role": "assistant", "content": calls}])


def _ground_truth() -> dict:
    with tempfile.TemporaryDirectory() as d:
        return generate(str(Path(d) / "gt.db"), d)


def rescore(results_file: str | Path) -> dict:
    """Score the runs of an earlier eval again, with the current scorer and ground truth."""
    old = json.loads(Path(results_file).read_text())
    gt = _ground_truth()
    results = []
    for r in old["results"]:
        s = score_run(result_from_trace(r["trace"]), gt) if "error" not in r else r
        s["trace"] = r["trace"]
        results.append(s)
    new = {**old, "label": old["label"] + "-rescored", "results": results,
           "mean_score": round(statistics.mean(r["score"] for r in results), 3),
           "checks": {k: round(statistics.mean(r["checks"][k] for r in results), 3) for k in CHECKS}}
    out = Path(results_file).with_name(Path(results_file).stem + "-rescored.json")
    out.write_text(json.dumps(new, indent=2))
    new["file"] = str(out)
    return new


def run_eval(llm_factory: Callable, runs: int = 3, *, max_steps: int = 15, trace_dir: str | Path = "runs/evals",
             label: str = "eval", model_label: str = "", progress: Callable[[str], None] = print) -> dict:
    trace_dir = Path(trace_dir)
    trace_dir.mkdir(parents=True, exist_ok=True)
    stamp = f"{datetime.now():%Y%m%d-%H%M%S}"
    results = []
    for i in range(1, runs + 1):
        with tempfile.TemporaryDirectory() as d:
            db = str(Path(d) / "eval.db")
            gt = generate(db, d)              # same seed as the shipped sample: same planted cases
            ctx = ToolContext(db, load_pack("piping"))
            trace = trace_dir / f"{stamp}-{label}-run{i}.jsonl"
            agent = Agent(llm_factory(), build_core_tools(ctx), build_system_prompt(ctx, gt["project"]),
                          approver=lambda tool, inp: (True, "eval (auto-approve)"),
                          budget=Budget(max_steps=max_steps), tracer=Tracer(trace))
            try:
                res = agent.run(QUESTION)
                s = score_run(res, gt)
            except Exception as e:   # one failed run is a result, not a reason to lose the others
                s = {"score": 0.0, "checks": {k: 0.0 for k in CHECKS}, "error": repr(e)[:300]}
            s["trace"] = str(trace)
            results.append(s)
            progress(f"run {i}/{runs}: score {s['score']:.2f}" + (f"  ERROR {s['error']}" if "error" in s else
                     f"  ({s['steps']} steps, {s['proposals']} proposals, {s['input_tokens']:,} tokens in)"))
    summary = {
        "label": label, "model": model_label, "runs": runs, "question": QUESTION,
        "mean_score": round(statistics.mean(r["score"] for r in results), 3),
        "checks": {k: round(statistics.mean(r["checks"][k] for r in results), 3) for k in CHECKS},
        "mean_steps": round(statistics.mean(r.get("steps", 0) for r in results), 1),
        "mean_input_tokens": round(statistics.mean(r.get("input_tokens", 0) for r in results)),
        "results": results,
    }
    out = trace_dir / f"{stamp}-{label}.json"
    out.write_text(json.dumps(summary, indent=2))
    summary["file"] = str(out)
    return summary


def format_summary(s: dict) -> str:
    rows = [f"{s['label']} ({s['model']}, {s['runs']} runs): mean score {s['mean_score']:.2f}, "
            f"{s['mean_steps']} steps, {s['mean_input_tokens']:,} input tokens per run"]
    rows += [f"  {k:18} {v:.2f}" for k, v in s["checks"].items()]
    rows.append(f"  results: {s['file']}")
    return "\n".join(rows)


def compare(paths: list[str]) -> str:
    runs = [json.loads(Path(p).read_text()) for p in paths]
    head = f"{'check':18}" + "".join(f"{r['label'][:14]:>16}" for r in runs)
    lines = [head, "-" * len(head)]
    for k in ["mean_score"] + CHECKS:
        vals = [r["mean_score"] if k == "mean_score" else r["checks"][k] for r in runs]
        lines.append(f"{k:18}" + "".join(f"{v:16.2f}" for v in vals))
    lines.append(f"{'steps / run':18}" + "".join(f"{r['mean_steps']:16.1f}" for r in runs))
    lines.append(f"{'tokens in / run':18}" + "".join(f"{r['mean_input_tokens']:16,}" for r in runs))
    return "\n".join(lines)


def markdown_summary(s: dict, min_score: float | None = None) -> str:
    """The result as a Markdown comment for a pull request."""
    passed = min_score is None or s["mean_score"] >= min_score
    verdict = "" if min_score is None else (f" ✅ at or above {min_score:.2f}" if passed else f" ❌ below {min_score:.2f}")
    lines = [f"### Agent evaluation: mean score **{s['mean_score']:.2f}**{verdict}", "",
             f"{s['runs']} runs on `{s['model']}`, about {s['mean_steps']} steps and {s['mean_input_tokens']:,} "
             "input tokens per run. Each run uses a fresh sample project; every proposal is approved.", "",
             "| Check | Score | " + " | ".join(f"Run {i}" for i in range(1, len(s["results"]) + 1)) + " |",
             "|---|---|" + "---|" * len(s["results"])]
    for k in CHECKS:
        per = [r["checks"].get(k, 0.0) for r in s["results"]]
        lines.append(f"| {k.replace('_', ' ')} | {s['checks'][k]:.2f} | " + " | ".join(f"{v:.2f}" for v in per) + " |")
    errors = [f"- Run {i}: `{r['error']}`" for i, r in enumerate(s["results"], 1) if "error" in r]
    if errors:
        lines += ["", "**Runs that failed:**", *errors]
    misses = []
    for i, r in enumerate(s["results"], 1):
        for d, v in r.get("per_case", {}).items():
            missing = [k for k in ("found", "right_reason", "investigated", "acceptable_action") if not v[k]]
            if missing:
                misses.append(f"- Run {i}, {d} ({v['case']}): missed {', '.join(m.replace('_', ' ') for m in missing)}")
    if misses:
        lines += ["", "<details><summary>What was missed</summary>", "", *misses[:30], "", "</details>"]
    lines += ["", "_Six planted cases on the sample project, scored by keywords: this catches a lazy or inventive "
              "model, not every mistake. Traces are attached to the workflow run._"]
    return "\n".join(lines) + "\n"

