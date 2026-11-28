# Lead-time risk agent (build #1: the agent loop, by hand)

A materials lead-time risk agent with **no agent framework and no SDK**: one HTTPS call to the
Messages API, and everything else written by hand so you can see how it works.
Python 3.10+, standard library only.

Not a developer? Read the [functional overview](docs/functional-overview.md): what the tool does,
how it decides an item is at risk, and where people stay in control, in plain language.

```bash
python -m lrisk.cli init                                  # synthetic piping data -> data/lrisk.db
python -m unittest discover -s tests -v                   # offline tests, no API key needed
export ANTHROPIC_API_KEY=...
python -m lrisk.cli ask "Which items on PRJ-ALPHA are at risk, and what should we do?"
```

Options: `--model` (default `claude-sonnet-5-5`, or set `LRISK_MODEL`), `--max-steps`,
`--max-tokens-total`, `--compact-at`. Every run writes a step-by-step trace to `runs/*.jsonl`.

### In the browser

The quickest way: `./run.sh`. It finds Python 3.10+, builds the sample database if needed, reads
`ANTHROPIC_API_KEY` from your environment or `.env` (demo mode if there is none) and opens the page.
`./run.sh --demo` forces demo mode, `./run.sh --reset-data` rebuilds the data, `./run.sh --help` lists the rest.
Or run the server directly:

```bash
python -m lrisk.cli serve           # opens http://localhost:8765 (needs ANTHROPIC_API_KEY)
python -m lrisk.cli serve --demo    # same page, scripted stand-in for the model: no API key needed
```

Ask a question, watch each lookup appear as the agent makes it, and approve or reject proposed
actions with buttons (a rejection reason goes back to the agent). The at-risk table fills in as soon
as the project is scanned, and every `[R7]` in the report opens the evidence behind it. Look-ahead
window, float buffer and step limit are settings on the page. The server is standard library only,
listens on 127.0.0.1, and has no login, so keep it local.

### Real data: the import layer

```bash
python -m lrisk.cli sources                        # the approved sources (lrisk/etl/sources.json)
python -m lrisk.cli refresh                        # fetch all market signals into data/lrisk.db (no model needed)
python -m lrisk.cli ingest usaid_scms              # real PO history -> data/usaid.db (agent drafts the mapping)
python -m lrisk.cli backtest --db data/usaid.db    # score the forecast rule on that history
python -m lrisk.cli ingest local_csv --file export.csv --name erp_po_history   # your own export
```

Each import runs five steps:
1. **Fetch** an approved source. Only URLs in `sources.json` can be fetched. The raw file is saved under
   `data/raw/` together with its SHA-256.
2. **Map**. The agent reads a column profile and some sample rows, and drafts a *mapping*: which columns
   to use, date formats, placeholder values, filters and lookups. It dry-runs the mapping and fixes it.
3. **Approve by pull request**. The agent opens a GitHub pull request containing the mapping, its
   reasoning and the dry-run counts. The PR is built in a temporary worktree, so your checkout is left
   alone. **Merging the PR is the approval**: a mapping counts as approved only when it is byte-identical
   to the copy on `origin/main`. Nothing loads before that, and a locally edited mapping does not load.
4. **Check and load**. After the merge, run `git pull`. The next `ingest` applies the mapping to every
   row with plain code; the model never edits values. The load is one transaction, and every row records
   the import it came from and its row number in the raw file. The imports table records the commit and
   the PR that approved the mapping.
5. **Re-run**. A source with an approved mapping imports without the model. If a column disappears, or
   rejects rise above the approved level, the import stops; `--remap` drafts a replacement as a new PR.

While a draft PR is open, `ingest` points to it rather than drafting another. Closing the PR without
merging counts as a rejection, and the next run drafts again. Sources that are not public (`local_csv`)
get counts and reasons in the PR, but no data rows. Use GitHub branch protection with required reviewers
(and CODEOWNERS for `lrisk/etl/mappings/`) to decide who may approve. `--mapping FILE` remains for
one-off loads approved at the terminal; those mappings are never saved as approved.

The market signals are FRED producer prices for valves, fittings and steel pipe, and the NY Fed supply
chain pressure index. The risk agent reads them with `get_market_signals`, as context only; they never
change a forecast. [docs/data-sources.md](docs/data-sources.md) records which sources were approved and
why, and what the first backtest on real history found.

## Layout

```
lrisk/
  agent/            # knows nothing about the domain
    llm.py          # raw HTTP client (retries, backoff) + ScriptedLLM for offline tests
    loop.py         # THE LOOP: stop reasons, parallel tools, approval gate, evidence refs,
                    #   compaction + recall, budget with a graceful ending
    prompt.py       # system prompt = generic rules + the pack's guidance text
    trace.py        # JSONL trace of every event
  core/             # knows nothing about piping
    db.py           # data model: Item, Demand, Supply, Supplier, Action (+ supply_history, inventory,
                    #   external_signals, imports)
    tools.py        # generic tools: find_at_risk, get_demand_detail, get_supplier_history,
                    #   compute_float, lookup_item_class, find_substitutes, get_market_signals,
                    #   propose_action (gated)
    backtest.py     # replay the forecast rule over real history, using only earlier orders
  packs/
    base.py         # DomainPack interface
    piping/         # pack 1: taxonomy.json, guidance.md, pack.py (substitution + long-lead rules),
                    #   signals.json (which market series matter for which item class)
  data/generate_piping.py   # synthetic data with planted cases -> data/ground_truth.json
  etl/              # the import layer
    sources.json    # the approved source list: the only URLs that can be fetched
    sources.py      # fetch + parse; raw files kept with their hash
    profile.py      # column profile for the agent (formats, placeholders, top values)
    mapping.py      # the mapping spec: fixed transforms, checks, dry run
    load.py         # one-transaction load with lineage; re-import replaces
    agent.py        # the import agent: same loop, different tools; propose_mapping opens a PR
    approval.py     # approved = merged into origin/main; opens PRs from a temporary worktree
    pipeline.py     # ingest(): approved mapping -> load; otherwise the agent drafts -> PR
    mappings/       # mappings; only the copies merged into main count as approved
  web/
    server.py       # local HTTP server: runs in threads, approval gate waits on the browser
    demo.py         # scripted stand-in for the model (serve --demo)
    static/index.html   # the whole UI: one file, no external libraries
docs/               # functional overview for non-technical readers
tests/              # 60 offline tests using a scripted model, incl. the web server over HTTP and
                    #   the import layer (fixtures copy the awkward parts of the real files)
```

I added two supporting tables to the five core entities: `supply_history` (needed to forecast
from a supplier's track record) and `inventory` (needed for substitutes).

## The planted cases (your future eval set)

| Case | What's going on | Should be flagged? |
|---|---|---|
| SLIPPING_SUPPLIER (x3) | Promised dates look fine; supplier S01's history says ~45 days late | Yes |
| LONG_LEAD_LATE | Duplex 2500# ball valve, promised date already after need-by | Yes |
| SPEC_REVISION | Rev C changed 300# to 600#, re-ordered 10 days ago | Yes |
| NO_PO_SUBSTITUTE | No PO, too late to order; a 600# substitute is in stock | Yes, with the substitute |
| TIGHT_BUT_OK | Small float, reliable supplier | No (decoy) |
| OUTSIDE_WINDOW | Slipping supplier, but needed in 200 days | No under default window |

`data/ground_truth.json` lists the demand ids, expected flags and acceptable actions.
The deterministic tools already find exactly the right set. The interesting question is whether
the *agent* explains the right reason, proposes a sensible action and cites its evidence.

## What to read, in order

1. `loop.py` `Agent.run`: the whole agent is this while-loop. Note what gets appended to
   `messages` after each step: the assistant's content blocks, then a user turn of `tool_result`s.
2. `loop.py` `_run_tools`: gated tools go one at a time to a human; read tools run in parallel;
   results go back in the model's order. A rejection goes back as an error the model must handle.
3. `tools.py`: paging, numbers computed in code, error messages written as instructions.
4. `loop.py` `Compactor` + `recall_result`: old results shrink to stubs but stay recallable by ref.
5. `loop.py` `_finish_on_budget`: when the budget runs out, one last call with
   `tool_choice: none` makes the model write up what it has instead of stopping mid-flight.

## Exercises (break it on purpose; read the trace each time)

1. Run with `--max-steps 4`. What does the forced write-up leave out?
2. Run with `--compact-at 3000`. Does the agent use `recall_result`, or carry on with stubs?
3. Reject every `propose_action`. Does it propose a different mitigation, or give up?
4. Delete `compute_float` from the tool list. Does the model start doing date maths itself? Is it right?
5. Make tool descriptions vaguer (e.g. "Gets data."). Watch tool choice get worse.
6. Make `find_at_risk` return all fields for all 73 open demands with no paging. Watch tokens climb.
7. Note what compaction does to prompt caching: rewriting old turns invalidates the cached prefix.
   Where would you put cache breakpoints, and when is compaction worth that cost?

## Next steps

- **Pack 2 (electrical or FMCG).** Add `packs/<name>/` and a generator. If you need to change
  `agent/` or `core/` to do it, the abstraction leaked; that is the lesson.
- **Build #2 (evals).** Score runs against `ground_truth.json`: right items flagged, right reason
  keywords, acceptable action, all numbers cited. Run each case several times; count how often it passes.
- **Durability (build #3).** Persist `messages` and the result store after every step so a crash
  can resume, and make the approval gate an asynchronous pause rather than a console prompt.
- **ML forecast.** Swap the p90-slippage forecast in `tools._forecast_supply` for your research model,
  and compare it with `python -m lrisk.cli backtest`.
  The agent does not change.

All data is synthetic. Lead times, suppliers and material upgrade rules are illustrative only.
