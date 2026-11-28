"""Command-line handlers for the data-import commands (kept apart from cli.py to keep that file readable)."""
from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from lrisk.agent.trace import Tracer
from lrisk.etl.agent import MAPPINGS_DIR
from lrisk.etl.approval import ApprovalError, GitApproval
from lrisk.etl.load import LoadError
from lrisk.etl.pipeline import IngestStop, ingest
from lrisk.etl.sources import SourceError, registry


def console_approver(tool: str, inp: dict):
    print("\n" + "=" * 70)
    print("APPROVAL NEEDED: a one-off load with " + inp["mapping_file"])
    print("(Mappings for regular imports are approved by merging a pull request instead.)")
    print("\nDry run (nothing loaded yet):\n" + json.dumps(inp["dry_run"], indent=2))
    ans = input("\nApprove? [y/N] (or type a reason to reject): ").strip()
    if ans.lower() in ("y", "yes"):
        return True, os.environ.get("USER", "human")
    return False, ans or "rejected without reason"


def _mapping_status(approval, sid: str) -> str:
    path = MAPPINGS_DIR / f"{sid}.json"
    if not path.exists():
        return "no mapping yet"
    if approval is None:
        return "mapping (unchecked)"
    ok, _ = approval.is_approved(path)
    return "approved mapping" if ok else "not approved"


def _api_message(e: Exception) -> str:
    """The API's own error message, without the raw JSON around it."""
    text = str(e)
    try:
        body = json.loads(text.split(": ", 1)[1])
        body = body[0] if isinstance(body, list) else body      # Gemini wraps errors in a list
        return body["error"]["message"]
    except (IndexError, KeyError, TypeError, ValueError):
        return text


def fetchable_public_sources() -> list[str]:
    """Approved sources that automation may fetch: public, with a URL (not local files)."""
    return [sid for sid, s in registry().items() if s.get("public") and s.get("url")]


def sources_command(args):
    if getattr(args, "check", None):
        ok = fetchable_public_sources()
        if args.check not in ok:
            raise SystemExit(f"'{args.check}' is not an approved public source. Choose one of: {', '.join(ok)}. "
                             "To add one, add it to lrisk/etl/sources.json in a pull request.")
        print(f"{args.check}: approved public source")
        return
    try:
        approval = GitApproval(MAPPINGS_DIR)
    except ApprovalError:
        approval = None
    for sid, s in registry().items():
        print(f"{sid:22} {s['kind']:8} {_mapping_status(approval, sid):19} {s['title']}")
        print(f"{'':22} use: {s['use']}")


def ingest_command(args):
    from lrisk.agent.llm import llm_settings, make_llm
    try:
        st = llm_settings(args.provider, args.model)
    except RuntimeError as e:
        raise SystemExit(f"Stopped: {e}")
    llm_factory = None if st.problem() else (lambda: make_llm(args.provider, args.model))
    trace = Path("runs") / f"ingest-{args.source}-{datetime.now():%Y%m%d-%H%M%S}.jsonl"
    try:
        res = ingest(args.source, db=args.db, file=args.file, mapping_path=args.mapping, name=args.name,
                     remap=args.remap, llm_factory=llm_factory, approver=console_approver,
                     tracer=Tracer(trace), max_steps=args.max_steps, model_label=st.label,
                     model_problem=st.problem())
    except (IngestStop, SourceError, LoadError, ApprovalError) as e:
        raise SystemExit(f"Stopped: {e}")
    except RuntimeError as e:   # the model API refused (billing, bad key, overload after retries)
        if not str(e).startswith("API error"):
            raise
        raise SystemExit(f"Stopped: the model API refused the request, so no mapping was drafted and nothing "
                         f"was loaded.\n{_api_message(e)}\nTrace: {trace}")
    if res.agent_report:
        print("\n" + res.agent_report + "\n" + "-" * 70)
    if res.pr_url:
        print(f"Draft mapping is in review: {res.pr_url}\nNothing was loaded. After it is merged, run "
              f"`git pull` and then this command again. Trace: {trace}")
        return
    if not res.loaded:
        raise SystemExit(f"Nothing was loaded: the agent did not propose a mapping. Trace: {trace}")
    l = res.loaded
    print(f"{res.source_id}: loaded {l['rows_loaded']} rows into {l['target']} in {res.db} "
          f"(import {l['import_id']}, {res.how}); replaced {l['rows_replaced']}, rejected {l['rejected']}, "
          f"filtered out {l['filtered_out']}.")


def refresh_command(args):
    failed = 0
    try:
        approval = GitApproval(MAPPINGS_DIR)
    except ApprovalError as e:
        raise SystemExit(f"Stopped: {e}")
    for sid, s in registry().items():
        if s["kind"] != "signal" or not (MAPPINGS_DIR / f"{sid}.json").exists():
            continue
        try:
            res = ingest(sid, db=args.db, approval=approval)
            print(f"{sid}: {res.loaded['rows_loaded']} rows, rejected {res.loaded['rejected']}")
        except (IngestStop, SourceError, LoadError) as e:
            failed += 1
            print(f"{sid}: STOPPED: {e}")
    if failed:
        raise SystemExit(f"{failed} source(s) failed; the others were loaded.")


def backtest_command(args):
    from lrisk.core.backtest import backtest as run
    from lrisk.core.db import require_schema
    require_schema(args.db)
    rules = ["lead", "slippage"] if args.rule == "both" else [args.rule]
    results = {r: run(args.db, rule=r) for r in rules}
    if args.json:
        print(json.dumps(results, indent=2))
        return
    for r, res in results.items():
        if "error" in res:
            raise SystemExit(res["error"])
        o = res["overall"]
        print(f"\nRule '{r}': {res['rule']}")
        print(f"  orders scored {o['orders']} (skipped {res['skipped_too_little_history']} with too little history)")
        pct = lambda v: "n/a" if v is None else f"{v:.1%}"
        print(f"  late orders {pct(o['late_share'])}   flagged {pct(o['flagged_share'])}   "
              f"recall {pct(o['recall'])}   precision {pct(o['precision'])}")
        print(f"  average error: forecast {o['mae_days_forecast']} days vs trusting the promise {o['mae_days_trusting_promise']} days")

