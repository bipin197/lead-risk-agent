"""Ask and approve through GitHub Issues, so the agent can be used without hosting a server.

ask(): an issue labelled `ask` is a question. The agent answers it in a comment (with the evidence
behind each cited ref), and each action it proposes becomes its own `proposed-action` issue.
decide(): a `/approve` or `/reject <reason>` comment on a proposed-action issue records the decision
in the action log. Only the workflows decide who may trigger these (owner, members, collaborators).

Everything here is public on a public repository: use it with sample or public data only.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Callable

from lrisk.agent.loop import Agent, Budget
from lrisk.agent.prompt import build_system_prompt
from lrisk.agent.trace import Tracer
from lrisk.core.db import connect, get_meta
from lrisk.core.tools import ToolContext, ToolError, build_core_tools
from lrisk.packs.base import load_pack

MARK = "lrisk-proposal"
ANSWER_MARK = "<!-- lrisk-answer -->"
GH = Callable[..., str]


def gh_cli(*args: str, input: str | None = None) -> str:
    r = subprocess.run(["gh", *args], input=input, capture_output=True, text=True, timeout=120)
    if r.returncode:
        raise RuntimeError(f"gh {' '.join(args[:2])} failed: {r.stderr.strip()[:300]}")
    return r.stdout


# ------------------------------------------------------------------ ask
def ask(issue: int, title: str, body: str, *, db: str, llm, gh: GH = gh_cli, max_steps: int = 15,
        trace_path: str | Path | None = None) -> dict:
    with connect(db) as c:
        projects = [r[0] for r in c.execute("SELECT DISTINCT project FROM demands ORDER BY project")]
    question = (title.strip() + ("\n\n" + body.strip() if body and body.strip() else "")).strip()
    project = next((p for p in projects if p in question), projects[0] if projects else "")
    ctx = ToolContext(db, load_pack(get_meta(db, "pack", "piping")))
    queued: list[dict] = []

    def sink(inp: dict) -> dict:
        queued.append({k: inp[k] for k in ("demand_id", "action_type", "rationale")} | {"details": inp.get("details", {})})
        return {"status": "QUEUED_FOR_REVIEW", "proposal": len(queued),
                "note": "A person will approve or reject this later on GitHub. Nothing is recorded yet."}

    system = build_system_prompt(ctx, project) + (
        "\nIn this run, proposed actions are queued for a person to review later on GitHub. Propose them as "
        "usual, but do not wait for or assume a decision, and say in the report that they await review.\n")
    tracer = Tracer(trace_path)
    agent = Agent(llm, build_core_tools(ctx, action_sink=sink), system, approver=lambda t, i: (False, "not used"),
                  budget=Budget(max_steps=max_steps), tracer=tracer)
    res = agent.run(question)

    numbers = []
    for p in queued:
        out = gh("issue", "create", "--title", f"Proposed action: {p['action_type']} for {p['demand_id']}",
                 "--label", "proposed-action", "--body-file", "-", input=proposal_body(p, issue, db))
        m = re.search(r"/issues/(\d+)", out)
        numbers.append(int(m.group(1)) if m else None)
    gh("issue", "comment", str(issue), "--body-file", "-",
       input=answer_body(res, tracer.events, queued, numbers, agent.store.get))
    return {"report": res.report, "proposals": queued, "issues": numbers, "stop": res.stop}


def proposal_body(p: dict, ask_issue: int, db: str) -> str:
    with connect(db) as c:
        d = c.execute("SELECT d.need_by, d.qty, d.uom, i.description FROM demands d JOIN items i USING(item_id) "
                      "WHERE d.demand_id=?", (p["demand_id"],)).fetchone()
    what = f"{d['description']} ({d['qty']:g} {d['uom']}, needed by {d['need_by']})" if d else ""
    details = f"\n**Details:** {_shown(json.dumps(p['details']))}  " if p.get("details") else ""
    # < and > as JSON unicode escapes: no text in the proposal can end the HTML comment that carries it
    payload = json.dumps({**p, "ask_issue": ask_issue}).replace("<", "\\u003c").replace(">", "\\u003e")
    return (f"**Action:** {p['action_type']}  \n**Demand:** {p['demand_id']}: {what}  \n"
            f"**Why (the agent's words):** {_shown(p['rationale'])}  {details}\n"
            f"Proposed while answering #{ask_issue}; its refs such as [R3] point to the evidence there.\n\n"
            "---\nTo decide, comment:\n- `/approve` to record it in the action log\n"
            "- `/reject <reason>` to record it as rejected, with your reason\n\n"
            "Only the repository owner, members and collaborators can decide. Approving records the decision; "
            "nothing is sent to a supplier or changed in any ERP.\n\n"
            f"<!-- {MARK} {payload} -->\n")


def _shown(text: str) -> str:
    """Model-written text shown in an issue: escaped, so it can never form an HTML comment or tag
    (and so can never plant a second, fake proposal block)."""
    import html
    return html.escape(str(text), quote=False)


def answer_body(res, events: list[dict], queued: list[dict], numbers: list,
                evidence: Callable[[str], str | None]) -> str:
    refs = {e["ref"]: e for e in events if e.get("kind") == "tool_result"}
    lines = [ANSWER_MARK, res.report.strip() or "_The agent wrote no report._", ""]
    if queued:
        lines += ["### Proposed actions, waiting for your decision", ""]
        lines += [f"- #{n}: {p['action_type']} for {p['demand_id']}" if n else f"- {p['action_type']} for {p['demand_id']}"
                  for p, n in zip(queued, numbers)]
        lines += ["", "Comment `/approve` or `/reject <reason>` on each.", ""]
    cited = sorted(res.cited_refs, key=lambda r: int(r[1:]))
    if cited:
        lines += ["<details><summary>Evidence behind the cited refs</summary>", ""]
        for r in cited:
            e = refs.get(r)
            if not e:
                continue
            data = _evidence_text(evidence(r))
            lines += [f"**{r}**: `{e['tool']}` `{json.dumps(e['input'])}`", "", "```json", data, "```", ""]
        lines += ["</details>", ""]
    warn = []
    if res.unknown_refs:
        warn.append(f"cites refs that do not exist: {', '.join(sorted(res.unknown_refs))}")
    if res.uncited_numeric_lines:
        warn.append(f"{len(res.uncited_numeric_lines)} lines with numbers but no ref")
    lines.append(f"_{res.budget.steps} steps, {res.budget.input_tokens:,} input tokens"
                 + (f". Check before relying on it: {'; '.join(warn)}" if warn else "") + "._")
    return "\n".join(lines) + "\n"


def _evidence_text(payload: str | None, limit: int = 1500) -> str:
    """A ref's full tool result (from the agent's evidence store), pretty-printed and capped."""
    if payload is None:
        return "(not available)"
    try:
        text = json.dumps(json.loads(payload), indent=1)
    except ValueError:
        text = payload
    text = text if len(text) <= limit else text[:limit] + "\n... (cut short)"
    return text.replace("`" * 3, "'" * 3)   # cannot close the code fence it sits in


# ------------------------------------------------------------------ decide
def parse_command(comment: str) -> tuple[str, str] | None:
    first = (comment or "").strip().splitlines()[0].strip() if (comment or "").strip() else ""
    m = re.match(r"^/(approve|reject)\b\s*(.*)$", first, re.I)
    return (m.group(1).lower(), m.group(2).strip()) if m else None


def read_proposal(issue_body: str) -> dict:
    # the block the code wrote is always the last one; visible text is escaped and cannot form one
    found = re.findall(rf"<!-- {MARK} (\{{.*?\}}) -->", issue_body or "", re.S)
    if not found:
        raise ValueError("This issue has no proposal data; it was not opened by the agent.")
    return json.loads(found[-1])


def decide(issue: int, issue_body: str, comment: str, actor: str, *, db: str, gh: GH = gh_cli) -> str:
    cmd = parse_command(comment)
    if not cmd:
        return "ignored"
    verb, reason = cmd
    p = read_proposal(issue_body)
    if verb == "reject" and not reason:
        gh("issue", "comment", str(issue), "--body", "Please add a reason: `/reject <reason>`. Nothing was recorded.")
        return "needs-reason"
    ctx = ToolContext(db, load_pack(get_meta(db, "pack", "piping")))
    tools = {t.name: t for t in build_core_tools(ctx)}
    who = f"{actor} via GitHub #{issue}"
    try:
        tools["propose_action"].validate(p)
    except ToolError as e:
        gh("issue", "comment", str(issue), "--body", f"Could not record this: {e} Nothing was recorded.")
        return "invalid"
    if verb == "approve":
        out = tools["propose_action"].fn({**p, "_approved_by": who})
        msg = f"Approved by @{actor} and recorded in the action log (action {out['action_id']})."
        label = "approved"
    else:
        with connect(db) as c:
            c.execute("INSERT INTO actions(demand_id, action_type, rationale, details, status, approved_by) "
                      "VALUES (?,?,?,?, 'REJECTED', ?)",
                      (p["demand_id"], p["action_type"], p["rationale"],
                       json.dumps({**(p.get("details") or {}), "rejection_reason": reason}), who))
        msg = f"Rejected by @{actor}: {reason}. Recorded as rejected in the action log."
        label = "rejected"
    gh("issue", "comment", str(issue), "--body", msg)
    gh("issue", "edit", str(issue), "--add-label", label)
    gh("issue", "close", str(issue))
    return label
