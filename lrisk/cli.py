"""Command line entry point.

  python -m lrisk.cli init                      # build synthetic piping data in data/lrisk.db
  python -m lrisk.cli ask "Which valves are at risk on PRJ-ALPHA?"
  python -m lrisk.cli ask "..." --max-steps 6   # watch the budget ending kick in
  python -m lrisk.cli serve                     # web UI on http://localhost:8765 (add --demo: no API key)
  python -m lrisk.cli sources                   # the approved data sources
  python -m lrisk.cli ingest nyfed_gscpi        # fetch + check + load one source
  python -m lrisk.cli refresh                   # re-fetch every market signal (safe to schedule)
  python -m lrisk.cli backtest --db data/usaid.db   # how well the forecast rule did on real history
"""
import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from lrisk.agent.llm import PROVIDERS, llm_settings, make_llm
from lrisk.agent.loop import Agent, Budget, Compactor
from lrisk.agent.prompt import build_system_prompt
from lrisk.agent.trace import Tracer
from lrisk.core.db import get_meta, require_schema
from lrisk.core.tools import ToolContext, build_core_tools
from lrisk.packs.base import load_pack



def console_approver(tool: str, inp: dict):
    print("\n" + "=" * 70)
    print(f"APPROVAL NEEDED: {tool}")
    print(json.dumps(inp, indent=2))
    ans = input("Approve? [y/N] (or type a reason to reject): ").strip()
    if ans.lower() in ("y", "yes"):
        return True, os.environ.get("USER", "human")
    return False, ans or "rejected without reason"


def add_model_args(sp):
    sp.add_argument("--provider", choices=list(PROVIDERS), help="model vendor (default: LRISK_PROVIDER, else anthropic)")
    sp.add_argument("--model", help="model name (default: LRISK_MODEL, else the vendor's default if it has one)")


def main(argv=None):
    from lrisk.config import load_dotenv
    load_dotenv()   # settings and keys from ./.env, read as text; the environment wins
    p = argparse.ArgumentParser(prog="lrisk")
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init")
    i.add_argument("--db", default="data/lrisk.db")
    i.add_argument("--seed", type=int, default=42)
    a = sub.add_parser("ask")
    a.add_argument("question")
    a.add_argument("--db", default="data/lrisk.db")
    a.add_argument("--project", default="PRJ-ALPHA")
    add_model_args(a)
    a.add_argument("--max-steps", type=int, default=15)
    a.add_argument("--max-tokens-total", type=int, default=400_000)
    a.add_argument("--compact-at", type=int, default=60_000, help="estimated context tokens before compaction")
    s = sub.add_parser("serve", help="local web UI: ask, watch the agent work, approve actions in the browser")
    s.add_argument("--db", default="data/lrisk.db")
    add_model_args(s)
    s.add_argument("--host", default="127.0.0.1", help="keep the default unless you know why (no login on this UI)")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--demo", action="store_true", help="scripted stand-in for the model: no API key needed")
    s.add_argument("--no-browser", action="store_true", help="do not open a browser tab")
    so = sub.add_parser("sources", help="list the approved data sources")
    so.add_argument("--check", metavar="SOURCE_ID",
                    help="exit with an error unless this is an approved public source that can be fetched")
    g = sub.add_parser("ingest", help="fetch a source, map it, check it and load it")
    g.add_argument("source", help="an id from `sources`")
    g.add_argument("--db", help="target database (default: the source's own default)")
    g.add_argument("--file", help="read this local file instead of downloading (required for local_csv)")
    g.add_argument("--mapping", help="use this mapping file (you will be asked to approve it)")
    g.add_argument("--name", help="name to save the approved mapping under (default: the source id)")
    g.add_argument("--remap", action="store_true", help="ignore the saved mapping; the agent drafts a new one")
    add_model_args(g)
    g.add_argument("--max-steps", type=int, default=14)
    r = sub.add_parser("refresh", help="re-fetch every market signal with an approved mapping (no model needed)")
    r.add_argument("--db", default="data/lrisk.db")
    b = sub.add_parser("backtest", help="replay the forecast rule over real history and score it")
    b.add_argument("--db", default="data/usaid.db")
    b.add_argument("--rule", choices=["lead", "slippage", "both"], default="both")
    b.add_argument("--json", action="store_true", help="print the full result as JSON")
    rp = sub.add_parser("report", help="write a static, read-only report page (rules only, no AI)")
    rp.add_argument("--db", default="data/lrisk.db")
    rp.add_argument("--history-db", default="data/usaid.db", help="history used for the forecast backtest section")
    rp.add_argument("--project")
    rp.add_argument("--window-days", type=int, default=120)
    rp.add_argument("--buffer-days", type=int, default=14)
    rp.add_argument("--out", default="site", help="folder to write index.html into")
    ga = sub.add_parser("github-ask", help="(for the workflow) answer an `ask` issue; reads ISSUE_NUMBER/TITLE/BODY")
    ga.add_argument("--db", default="data/lrisk.db")
    ga.add_argument("--max-steps", type=int, default=15)
    add_model_args(ga)
    gd = sub.add_parser("github-decide", help="(for the workflow) record /approve or /reject on a proposed-action issue")
    gd.add_argument("--db", default="data/lrisk.db")
    e = sub.add_parser("eval", help="run the agent on the sample project and score it against the planted cases")
    e.add_argument("--runs", type=int, default=3)
    e.add_argument("--label", default="eval", help="a name for this configuration, used in the results file")
    e.add_argument("--max-steps", type=int, default=15)
    e.add_argument("--compare", nargs="+", metavar="RESULTS_JSON", help="compare earlier results instead of running")
    e.add_argument("--rescore", metavar="RESULTS_JSON", help="score earlier runs again from their traces (no model calls)")
    e.add_argument("--fail-below", type=float, metavar="SCORE", help="exit with an error if the mean score is below this")
    e.add_argument("--markdown", metavar="FILE", help="also write the result as Markdown (e.g. for a PR comment)")
    add_model_args(e)
    args = p.parse_args(argv)

    if args.cmd == "report":
        from lrisk.report import build
        require_schema(args.db)
        path = build(args.db, args.out, args.history_db, args.project, args.window_days, args.buffer_days)
        print(f"Wrote {path}")
        return

    if args.cmd in ("github-ask", "github-decide"):
        # Issue text arrives in environment variables set by the workflow, never on a command line.
        from lrisk import github_issues as gi
        require_schema(args.db)
        issue = int(os.environ["ISSUE_NUMBER"])
        if args.cmd == "github-ask":
            try:
                llm = make_llm(args.provider, args.model)
            except RuntimeError as err:
                raise SystemExit(str(err))
            out = gi.ask(issue, os.environ.get("ISSUE_TITLE", ""), os.environ.get("ISSUE_BODY", ""), db=args.db,
                         llm=llm, max_steps=args.max_steps,
                         trace_path=Path("runs") / f"ask-{issue}-{datetime.now():%Y%m%d-%H%M%S}.jsonl")
            print(f"Answered #{issue}: {len(out['proposals'])} proposed action(s) opened as {out['issues']}.")
        else:
            print(gi.decide(issue, os.environ.get("ISSUE_BODY", ""), os.environ.get("COMMENT_BODY", ""),
                            os.environ["ACTOR"], db=args.db))
        return

    if args.cmd == "eval":
        from lrisk.evals import compare, format_summary, run_eval
        if args.compare:
            print(compare(args.compare))
            return
        if args.rescore:
            from lrisk.evals import rescore
            print(format_summary(rescore(args.rescore)))
            return
        try:
            label = llm_settings(args.provider, args.model).label
            make_llm(args.provider, args.model)   # fail early with what is missing
        except RuntimeError as err:
            raise SystemExit(str(err))
        s = run_eval(lambda: make_llm(args.provider, args.model), args.runs, max_steps=args.max_steps,
                     label=args.label, model_label=label)
        print(format_summary(s))
        if args.markdown:
            from lrisk.evals import markdown_summary
            Path(args.markdown).write_text(markdown_summary(s, args.fail_below))
        if args.fail_below is not None and s["mean_score"] < args.fail_below:
            raise SystemExit(f"Mean score {s['mean_score']:.2f} is below the required {args.fail_below:.2f}.")
        return

    if args.cmd == "serve":
        return serve(args)
    if args.cmd in ("sources", "ingest", "refresh", "backtest"):
        from lrisk import etl_cli
        return getattr(etl_cli, f"{args.cmd}_command")(args)

    if args.cmd == "init":
        from lrisk.data.generate_piping import generate
        gt = generate(args.db, Path(args.db).parent, seed=args.seed)
        print(f"Wrote {args.db} and ground_truth.json ({len(gt['cases'])} planted cases).")
        return

    require_schema(args.db)
    try:
        llm = make_llm(args.provider, args.model)
    except RuntimeError as e:
        raise SystemExit(str(e))
    pack = load_pack(get_meta(args.db, "pack", "piping"))
    ctx = ToolContext(args.db, pack)
    trace_path = Path("runs") / f"{datetime.now():%Y%m%d-%H%M%S}.jsonl"
    agent = Agent(
        llm=llm,
        tools=build_core_tools(ctx),
        system=build_system_prompt(ctx, args.project),
        approver=console_approver,
        budget=Budget(max_steps=args.max_steps, max_total_tokens=args.max_tokens_total),
        compactor=Compactor(threshold_tokens=args.compact_at),
        tracer=Tracer(trace_path),
    )
    res = agent.run(args.question)
    print("\n" + res.report)
    print("\n" + "-" * 70)
    print(f"stop={res.stop} steps={res.budget.steps} tokens in/out={res.budget.input_tokens}/{res.budget.output_tokens}")
    print(f"actions approved={len(res.approved_actions)} rejected={len(res.rejected_actions)}")
    if res.unknown_refs:
        print(f"WARNING: report cites refs that do not exist: {sorted(res.unknown_refs)}")
    if res.uncited_numeric_lines:
        print(f"WARNING: {len(res.uncited_numeric_lines)} lines contain numbers without a citation")
    print(f"trace: {trace_path}")


def serve(args):
    from lrisk.web.server import make_server

    require_schema(args.db)
    if args.demo:
        from lrisk.web.demo import DemoLLM
        factory, label = DemoLLM, "demo"
    else:
        st = llm_settings(args.provider, args.model)
        if st.problem():
            print(f"Note: {st.problem()}, so runs will fail. Fix that, or restart with --demo to try the UI.")
        factory, label = (lambda: make_llm(args.provider, args.model)), st.label
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print(f"WARNING: listening on {args.host}. Anyone who can reach this port can run the agent and approve actions.")
    httpd = make_server(args.db, factory, label, host=args.host, port=args.port, demo=args.demo)
    url = f"http://{'localhost' if args.host in ('127.0.0.1', '::1') else args.host}:{httpd.server_address[1]}/"
    print(f"Lead-time risk agent UI on {url} ({'demo mode' if args.demo else label}). Ctrl+C to stop.", flush=True)
    if not args.no_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        httpd.server_close()


if __name__ == "__main__":
    sys.exit(main())
