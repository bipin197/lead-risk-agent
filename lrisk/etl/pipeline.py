"""ingest(): fetch -> approved mapping? load : the agent drafts one and opens a pull request.

A mapping is approved when it has been merged into the main branch (see approval.py). With an
approved mapping an import needs no model and no person: it fetches, checks and loads. It stops
instead of loading if the source has changed (a column gone, or far more rows rejected than the
reviewer saw).

Without one, the import agent drafts a mapping and opens a pull request, and nothing is loaded.
After the merge (and a `git pull`), the next ingest loads the data.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

from lrisk.agent.loop import Agent, Budget
from lrisk.agent.trace import Tracer
from lrisk.etl import load as loader
from lrisk.etl.agent import MAPPINGS_DIR, ImportSession, build_etl_prompt, build_etl_tools, proposal_file
from lrisk.etl.approval import ApprovalError, GitApproval
from lrisk.etl.mapping import MappingError, columns_used, dry_run, mapping_sha
from lrisk.etl.sources import Raw, fetch, get_source

Approver = Callable[[str, dict], "tuple[bool, str]"]
PENDING_DIR = Path("data/pending_mappings")     # local note of drafts waiting in a pull request


class IngestStop(Exception):
    """The import stopped before loading. The message says why and what to do next."""


@dataclass
class IngestResult:
    source_id: str
    db: str
    how: str                 # "approved mapping" | "one-off mapping file" | "pull request opened"
    loaded: dict | None
    report: dict | None = None
    agent_report: str | None = None
    pr_url: str | None = None


def read_mapping(path: Path) -> tuple[dict, dict]:
    """Returns (spec, envelope). A bare spec file (no 'mapping' key) has an empty envelope."""
    data = json.loads(Path(path).read_text())
    return (data["mapping"], data) if "mapping" in data else (data, {})


def _summary(rep: dict) -> dict:
    return {k: rep[k] for k in ("target", "rows_read", "filtered_out", "rejected", "reject_share", "loadable", "stats")} | {
        "top_reject_reasons": {k: v["count"] for k, v in list(rep["reject_reasons"].items())[:5]}}


def ingest(source_id: str, *, db: str | None = None, file: str | None = None, mapping_path: str | None = None,
           name: str | None = None, remap: bool = False, llm_factory: Callable | None = None,
           approver: Approver | None = None, approval: GitApproval | None = None, tracer: Tracer | None = None,
           raw_dir: str = "data/raw", mappings_dir: Path = MAPPINGS_DIR, pending_dir: Path = PENDING_DIR,
           today: date | None = None, max_steps: int = 14, downloader=None, model_label: str = "",
           model_problem: str | None = None) -> IngestResult:
    src = get_source(source_id)
    db = db or src["default_db"]
    today = today or date.today()
    name = name or source_id
    if not re.fullmatch(r"[a-z0-9_]{1,60}", name):
        raise IngestStop("--name must be lower-case letters, digits and underscores.")

    # A one-off load with a mapping file someone hands over: shown, and approved, at the terminal.
    if mapping_path:
        raw = _fetch(source_id, src, db, raw_dir, file, downloader)
        spec, _ = read_mapping(Path(mapping_path))
        rep, records = _check(spec, raw, db, today, Path(mapping_path))
        if approver is None:
            raise IngestStop("A one-off --mapping load must be approved at the terminal; run it interactively.")
        ok, note = approver("load_with_mapping", {"mapping_file": str(mapping_path), "dry_run": _summary(rep)})
        if not ok:
            raise IngestStop(f"Not loaded: {note or 'rejected'}.")
        loaded = loader.load(db, raw, spec["target"], records, mapping_sha(spec), f"{note or 'human'} (one-off, terminal)")
        return IngestResult(source_id, db, "one-off mapping file", _with_counts(loaded, rep), rep)

    saved = Path(mappings_dir) / f"{name}.json"
    approval = approval or GitApproval(Path(mappings_dir))

    if saved.exists() and not remap:
        ok, why = approval.is_approved(saved)
        if not ok:
            pending = _pending(pending_dir, name)
            raise IngestStop(f"The mapping {saved} is not approved: {why}. Nothing was loaded."
                             + (f" It is in review at {pending['pr_url']}." if pending else
                                " Approve it through a pull request, or run `git pull` if it was merged."))
        raw = _fetch(source_id, src, db, raw_dir, file, downloader)
        spec, _ = read_mapping(saved)
        rep, records = _check(spec, raw, db, today, saved)
        limit = spec.get("max_reject_share", 0.2)
        if rep["reject_share"] > limit:
            raise IngestStop(f"{rep['rejected']} rows ({rep['reject_share']:.0%}) were rejected, above the "
                             f"{limit:.0%} approved for this mapping. Nothing was loaded. Main reasons: "
                             f"{list(rep['reject_reasons'])[:3]}. Check the source, or rerun with --remap.")
        loaded = loader.load(db, raw, spec["target"], records, mapping_sha(spec), approval.approval_record(saved))
        _clear_pending(pending_dir, name)
        return IngestResult(source_id, db, "approved mapping", _with_counts(loaded, rep), rep)

    # No approved mapping, or --remap: is a draft already waiting for review? The local note is a
    # shortcut; GitHub is asked too, so a fresh machine (a GitHub Actions run) sees an open draft.
    pending = _pending(pending_dir, name)
    if not pending:
        try:
            url = approval.open_draft(name)
        except (ApprovalError, ValueError, AttributeError):
            url = None
        if url:
            pending = {"pr_url": url}
    if pending:
        try:
            state = approval.pr_state(pending["pr_url"])
        except ApprovalError as e:
            raise IngestStop(f"A draft mapping is in review at {pending['pr_url']} (could not check its state: {e}).")
        if state == "OPEN":
            raise IngestStop(f"A draft mapping is waiting for review at {pending['pr_url']}. Nothing was loaded. "
                             "Merge it to approve, or close it to have the agent draft a new one.")
        if state == "MERGED":
            raise IngestStop(f"The mapping was approved in {pending['pr_url']}. Run `git pull`, then ingest again.")
        _clear_pending(pending_dir, name)    # closed without merging: rejected, so draft again
        rejected_pr = pending["pr_url"]
    else:
        rejected_pr = None

    if llm_factory is None:
        raise IngestStop(f"No approved mapping for '{name}' yet. Drafting one needs the import agent, but "
                         f"{model_problem or 'no model is configured'}. Set the model up (see README, 'Choosing a "
                         "model'), or ask someone to add a mapping through a pull request.")
    raw = _fetch(source_id, src, db, raw_dir, file, downloader)
    session = ImportSession(raw=raw, source=src, db=db, name=name, mappings_dir=Path(mappings_dir), today=today)

    def submit(spec: dict, report: dict, rationale: str) -> str:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        content = proposal_file(spec, source_id, rationale, report, f"lrisk import agent ({model_label or 'model'})")
        verb = "Update" if saved.exists() else "Add"
        try:
            url = approval.open_pr(saved, content, branch=f"mapping/{name}-{stamp}",
                                   title=f"{verb} data mapping: {name}",
                                   body=review_body(src, name, spec, report, rationale, model_label, rejected_pr),
                                   commit_msg=f"{verb} data mapping for {name}\n\nDrafted by the lrisk import agent; "
                                              f"approve by merging.\n\nDrafted-by: lrisk import agent ({model_label or 'model'})\n")
        except ApprovalError as e:
            from lrisk.core.tools import ToolError
            raise ToolError(f"Could not open the pull request: {e}. Tell the user; do not retry.")
        pending_path = Path(pending_dir) / f"{name}.json"
        pending_path.parent.mkdir(parents=True, exist_ok=True)
        pending_path.write_text(json.dumps({"pr_url": url, "source_id": source_id, "opened_at": stamp}) + "\n")
        return url

    session.submit = submit
    agent = Agent(llm=llm_factory(), tools=build_etl_tools(session), system=build_etl_prompt(session),
                  approver=lambda t, i: (False, "no tool here needs in-run approval"),
                  budget=Budget(max_steps=max_steps), tracer=tracer or Tracer(None), max_result_chars=16_000)
    prompt = f"Import the source '{source_id}' ({len(raw.columns)} columns, {len(raw.rows)} rows)."
    if rejected_pr:
        prompt += f" An earlier draft was closed without merging ({rejected_pr}); take a fresh look."
    res = agent.run(prompt)
    url = session.submitted["pr_url"] if session.submitted else None
    return IngestResult(source_id, db, "pull request opened" if url else "no mapping proposed", None,
                        agent_report=res.report, pr_url=url)


# ------------------------------------------------------------------ helpers
def _fetch(source_id, src, db, raw_dir, file, downloader) -> Raw:
    loader.ensure_db(db, history_only=bool(src.get("creates_db")))   # test datasets get their own database
    return fetch(source_id, raw_dir, file, **({"downloader": downloader} if downloader else {}))


def _check(spec: dict, raw: Raw, db: str, today: date, where: Path):
    missing = sorted(columns_used(spec) - set(raw.columns))
    if missing:
        raise IngestStop(f"The format of {raw.source_id} has changed: column(s) {missing} are gone. "
                         "Nothing was loaded. Rerun with --remap to have the agent draft a new mapping.")
    try:
        res = dry_run(spec, raw.columns, raw.rows, today=today, allowed_classes=loader.allowed_classes(db))
    except MappingError as e:
        raise IngestStop(f"The mapping in {where} does not fit this data: {e}. Rerun with --remap.")
    return res["report"], res["records"]


def _with_counts(loaded: dict, rep: dict) -> dict:
    return {**loaded, "rejected": rep["rejected"], "filtered_out": rep["filtered_out"]}


def _pending(pending_dir: Path, name: str) -> dict | None:
    p = Path(pending_dir) / f"{name}.json"
    return json.loads(p.read_text()) if p.exists() else None


def _clear_pending(pending_dir: Path, name: str) -> None:
    (Path(pending_dir) / f"{name}.json").unlink(missing_ok=True)


def review_body(src: dict, name: str, spec: dict, rep: dict, rationale: str, model_label: str,
                rejected_pr: str | None) -> str:
    """The pull request description: what the reviewer needs to decide, and nothing private."""
    public = bool(src.get("public"))
    f = spec["fields"]
    lines = [
        f"## Data mapping for review: `{name}`",
        "",
        f"**Source:** {src.get('title')}  ",
        f"**Use:** {src.get('use')}  ",
        f"**Licence:** {src.get('licence')}  ",
        f"**Loads into:** `{spec['target']}`",
        "",
        "Merging this pull request approves the mapping. The next `python -m lrisk.cli ingest "
        f"{src['id']}{'' if name == src['id'] else f' --name {name}'}` (after `git pull`) loads the data. "
        "Nothing has been loaded yet.",
    ]
    if rejected_pr:
        lines += ["", f"An earlier draft was closed without merging: {rejected_pr}"]
    lines += ["", "### Dry run on the current file", "",
              "| Rows read | Filtered out | Rejected | Would load |", "|---|---|---|---|",
              f"| {rep['rows_read']} | {rep['filtered_out']} | {rep['rejected']} ({rep['reject_share']:.1%}) | {rep['loadable']} |",
              "", f"Later imports stop if more than {spec.get('max_reject_share', 0.2):.0%} of rows are rejected."]
    if rep["reject_reasons"]:
        lines += ["", "**Why rows were rejected**", ""]
        for reason, v in list(rep["reject_reasons"].items())[:8]:
            lines.append(f"- {v['count']} × {reason}")
            if public:
                for ex in v["examples"][:2]:
                    lines.append(f"  - row {ex['row']}: {ex['detail']}")
        if not public:
            lines += ["", "_Example rows are left out because this source is not public; see the dry run locally._"]
    if spec.get("filters"):
        lines += ["", "**Rows kept only if**", ""] + [f"- `{x['column']}` {x['op']} `{x.get('value', x.get('values', ''))}`"
                                                    for x in spec["filters"]]
    if spec.get("null_values"):
        lines += ["", "**Treated as blank:** " + ", ".join(f"`{v}`" for v in spec["null_values"] if v)]
    lines += ["", "**Fields**", "", "| Field | How it is filled |", "|---|---|"]
    for k, v in f.items():
        how = ", ".join(f"{a}={json.dumps(b) if not isinstance(b, str) else b}" for a, b in v.items()
                        if a != "op" and not (a == "map" and len(json.dumps(b)) > 120))
        lines.append(f"| `{k}`{' (helper)' if k.startswith('_') else ''} | `{v['op']}` {how} |")
    if rep.get("stats"):
        lines += ["", "**Summary of what would load**", "", "```json", json.dumps(rep["stats"], indent=2), "```"]
    lines += ["", "### The agent's rationale", "", rationale.strip(), "",
              "### Reviewer checklist", "",
              "- [ ] The filters keep exactly the rows that belong in this table",
              "- [ ] Date formats and blank placeholders are right",
              "- [ ] The rejected rows really cannot be used",
              "- [ ] The licence allows this use", "",
              f"_Drafted by the lrisk import agent ({model_label or 'model'}). A person must review it before merging._"]
    return "\n".join(lines) + "\n"
