# Lead-time risk agent (build #1: the agent loop, by hand)

A materials lead-time risk agent with **no agent framework and no SDK**: one HTTPS call per model
turn, and everything else written by hand so you can see how it works. It runs on Claude by default
and on any vendor with an OpenAI-compatible API (see [Choosing a model](#choosing-a-model)).
Python 3.10+, standard library only.

Not a developer? Read the [functional overview](docs/functional-overview.md): what the tool does,
how it decides an item is at risk, and where people stay in control, in plain language.

```bash
python -m lrisk.cli init                                  # synthetic piping data -> data/lrisk.db
python -m unittest discover -s tests -v                   # offline tests, no API key needed
export ANTHROPIC_API_KEY=...                              # or put it in .env; or use another vendor
python -m lrisk.cli ask "Which items on PRJ-ALPHA are at risk, and what should we do?"
```

Options: `--provider`, `--model`, `--max-steps`, `--max-tokens-total`, `--compact-at`. Every run
writes a step-by-step trace to `runs/*.jsonl`.

### Choosing a model

Put the settings in `.env` in the project folder (git ignores it; it is read as plain text and
never executed, and anything already set in your environment wins):

```bash
# Claude (the default): only the key is needed
ANTHROPIC_API_KEY=sk-ant-...

# Any other vendor: name the vendor, its key, and the model you want
LRISK_PROVIDER=openai          # openai | azure | gemini | mistral | deepseek | groq | openrouter | ollama | openai_compatible
OPENAI_API_KEY=...             # GEMINI_API_KEY, MISTRAL_API_KEY, DEEPSEEK_API_KEY, GROQ_API_KEY, OPENROUTER_API_KEY
LRISK_MODEL=...                # the vendor's model name; required, because model names change too often to guess
```

- `azure` is Azure AI Foundry / Azure OpenAI. Set `AZURE_OPENAI_API_KEY`, `LRISK_LLM_BASE_URL` to your
  endpoint, and `LRISK_MODEL` to your **deployment name**. The endpoint can be the resource address
  (`https://<resource>.openai.azure.com`), the v1 address (`.../openai/v1`), or the portal's full Target
  URI (`.../openai/deployments/<name>/chat/completions?api-version=...`); the deployment name and
  `api-version` are then taken from it. The key is sent in Azure's `api-key` header.
- `ollama` runs a local model at `http://localhost:11434/v1` with no key.
- `openai_compatible` is for any other service that speaks the same API (for example a company
  gateway): also set `LRISK_LLM_BASE_URL` (ending in `/v1`) and `LRISK_LLM_API_KEY`.
- `--provider` and `--model` on `ask`, `serve` and `ingest` override `.env` for one run.

If a model rejects the token-limit parameter (`max_tokens` vs `max_completion_tokens`), the client
switches to the other once and remembers it. An account with no credit fails at once, without retries.

How it works: the agent loop keeps one internal format (Anthropic-style content blocks), and
`lrisk/agent/llm.py` translates it to and from each vendor's wire format, including tool calls and
tool results. Nothing else changes: the same tools, approval gate, evidence refs and checks apply.

**Quality differs between models.** The prompts were written and tested with Claude. Other models
may call tools less reliably, cite evidence less carefully or stop early. The report's checks
(unknown refs, numbers without a citation) will show some of this; judge a new model on a few runs
before relying on it.

### In the browser

The quickest way: `./run.sh`. It finds Python 3.10+, builds the sample database if needed, uses the
model set up in `.env` or your environment (demo mode, with the reason, if none is) and opens the page.
`./run.sh --demo` forces demo mode, `./run.sh --reset-data` rebuilds the data, `./run.sh --help` lists the rest.
Or run the server directly:

```bash
python -m lrisk.cli serve           # opens http://localhost:8765 (needs a model set up)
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
    llm.py          # raw HTTP clients: Anthropic + any OpenAI-compatible vendor (translates tool calls),
                    #   shared retries/backoff, make_llm() from settings, ScriptedLLM for offline tests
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
  config.py         # reads known settings and keys from .env as plain text
  evals.py          # run the agent on the sample project and score it against the planted cases
  report.py         # static, read-only report page (rules only) for GitHub Pages
  github_issues.py  # ask through an `ask` issue; /approve or /reject on proposed-action issues
  web/
    server.py       # local HTTP server: runs in threads, approval gate waits on the browser
    demo.py         # scripted stand-in for the model (serve --demo)
    static/index.html   # the whole UI: one file, no external libraries
docs/               # functional overview and data-source decisions, for non-technical readers
tests/              # 98 offline tests using a scripted model, incl. the web server over HTTP and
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

## Measuring the agent

```bash
python -m lrisk.cli eval --runs 3 --label my-change        # run the agent 3 times and score each run
python -m lrisk.cli eval --compare runs/evals/A.json runs/evals/B.json
python -m lrisk.cli eval --rescore runs/evals/A.json       # re-score saved runs after a scoring change
```

Each run uses a fresh copy of the sample project, approves every proposal (so the score reflects the
model's first choice), and is scored against `data/ground_truth.json` on seven checks:

- every planted item found
- no decoy reported
- the right reason given (keywords per case)
- each item investigated (`get_demand_detail` called)
- an acceptable action proposed
- the in-stock substitute found and used
- no citation of a ref that does not exist

Traces and results go to `runs/evals/`. A change to the prompt, tools or model is worth making only if
it holds up here over several runs.

First result (Azure GPT-4.1, 3 runs each): the original prompt scored **0.55**. The model scanned once
and wrote the report, with no investigation, no actions and one invented reason. An ordered checklist in
the prompt (scan, investigate every late item, check history and substitutes, propose for every late
item, then report) scored **1.00** on all three runs, at about 8 steps and 40k input tokens per run.

This is a small eval: six planted cases on one project, scored by keywords. It catches a lazy or
inventive model, but it cannot prove the agent right on real data.

### On GitHub

Two workflows run the checks automatically:

- **Tests** (`.github/workflows/tests.yml`): the offline suite, on every pull request and every push
  to main, on Python 3.10 and 3.14. It needs no key.
- **Agent evaluation** (`.github/workflows/eval.yml`): `lrisk eval` with a real model. It runs on
  pull requests that change the agent, its tools, the domain pack or the scoring, and can also be
  started by hand from the Actions tab. It posts the score table on the pull request and fails below
  `LRISK_EVAL_MIN_SCORE` (default 0.9). Traces are kept as a workflow artifact for 30 days.
  - **Setup:** repository secret `AZURE_OPENAI_API_KEY` (or the key for your vendor), plus the
    variables `LRISK_PROVIDER`, `LRISK_LLM_BASE_URL` and `LRISK_MODEL`.
  - **Without a key:** the job is skipped with a notice.
  - **Forks:** pull requests from forks never receive the secret.

### Asking and approving through GitHub Issues

No server needed: the agent works through issues.

1. **Ask.** Open an issue with the **Ask the agent** template (it adds the `ask` label). The title is the
   question. Within a few minutes the agent answers in a comment, with the evidence behind each cited
   ref in a collapsible section.
2. **Review.** Each action it proposes becomes its own `proposed-action` issue: the action, the demand,
   and the agent's reasoning.
3. **Decide.** Comment `/approve` or `/reject <reason>` on it. The decision is recorded in the action log
   (`data/lrisk.db` on the `data` release) with your GitHub name. The issue is then labelled and closed.

Notes:
- **Who can trigger it:** only the repository owner, members and collaborators can make the agent run or
  record a decision. Anyone else's issues and comments are ignored, so they cannot spend model credit.
- **Proposals wait:** the agent cannot approve anything. In these runs, proposals queue for review
  instead of waiting at the approval gate.
- **Untrusted text:** issue text is passed to the code as data, never pasted into a script. The agent's
  words are escaped in proposal issues, so they cannot fake a proposal.
- **Public:** everything is visible to anyone, so use sample or public data only.
- **Model settings:** the same as for the evaluation (the `AZURE_OPENAI_API_KEY` secret and `LRISK_*` variables).
- **Asking again:** each issue is answered once; open a new issue to ask again.

### Report page (GitHub Pages)

A static, read-only report is published at **https://bipin197.github.io/lead-risk-agent/**. It is built
by `python -m lrisk.cli report` from the rules alone (no AI) and shows:

- the at-risk items, with plain-language reasons, forecast dates and supplier track records
- rule-based options to consider, marked as not reviewed
- market trend charts
- the forecast backtest
- where each data source came from and who approved its mapping

The **Report page** workflow rebuilds it after every successful refresh or load, every Monday, and when
the report code changes. It approves nothing; decisions stay in the interactive app (`./run.sh`).
It is public, so it must only ever show sample or public data. Build it locally with
`python -m lrisk.cli report --out site` and open `site/index.html`.

### Data on GitHub (public sources)

Three more workflows keep the public data current without a laptop. The databases live between
runs as files on a GitHub release named `data`. That is fine for public data only, because the
repository is public.

| Workflow | When | What it does | Model? |
|---|---|---|---|
| **Data: monthly refresh** | 5th of each month, or by hand | `lrisk refresh`: market series with approved mappings | No |
| **Data: draft a mapping** | By hand (Actions tab, type a source id) | The import agent drafts a mapping and opens a pull request; nothing loads | Yes |
| **Data: load an approved source** | When a mapping is merged into main, or by hand | `lrisk ingest <source>` with the approved mapping | No |

**Adding a public source:**
1. Add an entry to `lrisk/etl/sources.json` in a pull request (`"public": true`, an `https://` URL,
   format `csv` or `zip_csv`). For a monthly market series, also add it to the pack's `signals.json`,
   so the agent knows which item classes it matters for. Merging approves the source.
2. Run **Data: draft a mapping** with the new id. The workflows check the id against `sources.json`
   and stop with the list of valid ids if it is not there; there is no other list to update.
3. Review and merge the mapping pull request. That loads the data, and the monthly refresh keeps a
   series current.

`python -m lrisk.cli sources` lists the sources and whether each has an approved mapping.

To see on your laptop what GitHub loaded, run `./run.sh --pull-data`. It backs up your local databases
to `data/backup-<time>/`, downloads the release's copies, then starts the page as usual. The raw
downloads of each run are kept as a workflow artifact for 90 days.

The draft workflow needs the model settings (as for the evaluation) and **Settings → Actions → General
→ "Allow GitHub Actions to create and approve pull requests"**. Pull requests opened by a workflow do
not trigger other workflows, so the tests do not run on draft-mapping pull requests. They only add
one mapping file, which you review.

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
- **Durability (build #3).** Persist `messages` and the result store after every step so a crash
  can resume, and make the approval gate an asynchronous pause rather than a console prompt.
- **ML forecast.** Swap the p90-slippage forecast in `tools._forecast_supply` for your research model,
  and compare it with `python -m lrisk.cli backtest`.
  The agent does not change.

All data is synthetic. Lead times, suppliers and material upgrade rules are illustrative only.
