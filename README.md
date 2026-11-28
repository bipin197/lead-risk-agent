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
    db.py           # data model: Item, Demand, Supply, Supplier, Action (+ supply_history, inventory)
    tools.py        # generic tools: find_at_risk, get_demand_detail, get_supplier_history,
                    #   compute_float, lookup_item_class, find_substitutes, propose_action (gated)
  packs/
    base.py         # DomainPack interface
    piping/         # pack 1: taxonomy.json, guidance.md, pack.py (substitution + long-lead rules)
  data/generate_piping.py   # synthetic data with planted cases -> data/ground_truth.json
  web/
    server.py       # local HTTP server: runs in threads, approval gate waits on the browser
    demo.py         # scripted stand-in for the model (serve --demo)
    static/index.html   # the whole UI: one file, no external libraries
docs/               # functional overview for non-technical readers
tests/              # 30 offline tests using a scripted model, incl. the web server over HTTP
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
- **ML forecast.** Swap the p90-of-history forecast in `tools._forecast` for your research model.
  The agent does not change.

All data is synthetic. Lead times, suppliers and material upgrade rules are illustrative only.
