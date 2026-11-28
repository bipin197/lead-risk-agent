"""The agent loop, by hand.

An agent is: call the model -> if it asked for tools, run them and send results back -> repeat,
until it stops on its own or a budget stops it. Everything else here is the engineering that
makes that loop safe and observable:

- stop_reason handling (end_turn, tool_use, max_tokens, refusal)
- parallel tool execution, results returned in one user turn
- an approval gate in front of write tools
- evidence refs (R1, R2, ...) on every tool result, checked against the final report
- context compaction when the conversation grows too large, with recall of compacted results
- a step / token budget, with a graceful "write up what you have" ending
"""
from __future__ import annotations

import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

from lrisk.agent.trace import Tracer
from lrisk.core.tools import Tool, ToolError

Approver = Callable[[str, dict], "tuple[bool, str]"]


# ------------------------------------------------------------------ budget
@dataclass
class Budget:
    max_steps: int = 15
    max_total_tokens: int = 400_000
    steps: int = 0
    input_tokens: int = 0
    output_tokens: int = 0

    def add(self, usage: dict):
        self.steps += 1
        self.input_tokens += usage.get("input_tokens", 0)
        self.output_tokens += usage.get("output_tokens", 0)

    def exceeded(self) -> str | None:
        if self.steps >= self.max_steps:
            return f"step limit {self.max_steps} reached"
        if self.input_tokens + self.output_tokens >= self.max_total_tokens:
            return f"token limit {self.max_total_tokens} reached"
        return None


# ------------------------------------------------------------------ evidence store
class ResultStore:
    """Every tool result gets a ref (R1, R2, ...) and is kept in full, even after compaction."""

    def __init__(self):
        self._data: dict[str, str] = {}
        self._n = 0
        self._lock = threading.Lock()

    def put(self, payload: str) -> str:
        with self._lock:
            self._n += 1
            ref = f"R{self._n}"
            self._data[ref] = payload
            return ref

    def get(self, ref: str) -> str | None:
        return self._data.get(ref)

    def refs(self) -> set[str]:
        return set(self._data)


# ------------------------------------------------------------------ compaction
@dataclass
class Compactor:
    threshold_tokens: int = 60_000   # rough estimate: chars / 4
    keep_recent: int = 2             # most recent tool-result turns stay verbatim
    stub_chars: int = 200

    @staticmethod
    def estimate_tokens(messages: list[dict]) -> int:
        return len(json.dumps(messages)) // 4

    def maybe_compact(self, messages: list[dict], tracer: Tracer) -> int:
        before = self.estimate_tokens(messages)
        if before <= self.threshold_tokens:
            return 0
        result_turns = [m for m in messages if m["role"] == "user" and isinstance(m["content"], list)
                        and any(b.get("type") == "tool_result" for b in m["content"])]
        compacted = 0
        for m in result_turns[:-self.keep_recent] if self.keep_recent else result_turns:
            for b in m["content"]:
                if b.get("type") != "tool_result" or b.get("_compacted"):
                    continue
                body = b["content"]
                ref = _ref_of(body)
                b["content"] = (f"[compacted to save context] ref {ref}: {body[:self.stub_chars]}... "
                                f"Call recall_result with ref '{ref}' if you need the full result.")
                b["_compacted"] = True
                compacted += 1
        if compacted:
            tracer.log("compaction", blocks=compacted, tokens_before=before, tokens_after=self.estimate_tokens(messages))
        return compacted


def _ref_of(body: str) -> str:
    m = re.match(r'\{"ref": "(R\d+)"', body)
    return m.group(1) if m else "?"


def _strip_private(messages: list[dict]) -> list[dict]:
    """Remove our bookkeeping keys (e.g. _compacted) before sending to the API."""
    out = []
    for m in messages:
        if isinstance(m["content"], list):
            m = {**m, "content": [{k: v for k, v in b.items() if not k.startswith("_")} for b in m["content"]]}
        out.append(m)
    return out


# ------------------------------------------------------------------ result
@dataclass
class RunResult:
    report: str
    stop: str
    budget: Budget
    cited_refs: set[str] = field(default_factory=set)
    unknown_refs: set[str] = field(default_factory=set)
    uncited_numeric_lines: list[str] = field(default_factory=list)
    approved_actions: list[dict] = field(default_factory=list)
    rejected_actions: list[dict] = field(default_factory=list)
    messages: list[dict] = field(default_factory=list)


# ------------------------------------------------------------------ agent
class Agent:
    def __init__(self, llm, tools: list[Tool], system: str, approver: Approver,
                 budget: Budget | None = None, compactor: Compactor | None = None,
                 tracer: Tracer | None = None, max_parallel: int = 4,
                 max_result_chars: int = 12_000, max_tokens: int = 4096):
        self.llm = llm
        self.store = ResultStore()
        self.tools = {t.name: t for t in tools}
        self.tools["recall_result"] = Tool(
            "recall_result",
            "Fetch the full text of an earlier tool result by its ref (e.g. 'R3'). Use when a result was compacted.",
            {"type": "object", "properties": {"ref": {"type": "string"}}, "required": ["ref"]},
            self._recall,
        )
        self.system = system
        self.approver = approver
        self.budget = budget or Budget()
        self.compactor = compactor or Compactor()
        self.tracer = tracer or Tracer(None)
        self.max_parallel = max_parallel
        self.max_result_chars = max_result_chars
        self.max_tokens = max_tokens
        self._approved: list[dict] = []
        self._rejected: list[dict] = []
        self._recalls: dict[str, int] = {}
        self.max_recalls_per_ref = 2

    # -------------------------------------------------------------- public
    def run(self, question: str) -> RunResult:
        # Each run starts clean, so reusing an Agent never mixes evidence or decisions between questions.
        self.store = ResultStore()
        self._approved, self._rejected, self._recalls = [], [], {}
        self.budget = Budget(max_steps=self.budget.max_steps, max_total_tokens=self.budget.max_total_tokens)
        messages: list[dict] = [{"role": "user", "content": question}]
        specs = [t.spec() for t in self.tools.values()]
        texts: list[str] = []
        self.tracer.log("run_start", question=question, tools=list(self.tools))

        while True:
            reason = self.budget.exceeded()
            if reason:
                return self._finish_on_budget(messages, specs, reason)

            self.compactor.maybe_compact(messages, self.tracer)
            resp = self.llm.create(system=self.system, tools=specs, messages=_strip_private(messages),
                                   max_tokens=self.max_tokens)
            self.budget.add(resp.usage)
            self.tracer.log("llm_response", step=self.budget.steps, stop_reason=resp.stop_reason, usage=resp.usage,
                            blocks=[b["type"] for b in resp.content],
                            text="".join(b["text"] for b in resp.content if b["type"] == "text"))
            messages.append({"role": "assistant", "content": resp.content})
            texts += [b["text"] for b in resp.content if b["type"] == "text"]
            uses = [b for b in resp.content if b["type"] == "tool_use"]

            if resp.stop_reason == "tool_use":
                messages.append({"role": "user", "content": self._run_tools(uses)})
                texts = []  # text before tool calls is thinking-out-loud, not the report
                continue

            if resp.stop_reason == "max_tokens":
                if uses:  # a tool call may have been cut off mid-JSON; every tool_use still needs a result
                    messages.append({"role": "user", "content": [
                        {"type": "tool_result", "tool_use_id": u["id"], "is_error": True,
                         "content": "Your output hit max_tokens; this call may be truncated. Retry with a smaller call."}
                        for u in uses]})
                else:
                    messages.append({"role": "user", "content": "Continue exactly where you stopped."})
                continue

            if resp.stop_reason in ("end_turn", "stop_sequence"):
                return self._result("".join(texts), "end_turn", messages)

            # refusal or anything unexpected: stop, keep what we have
            return self._result("".join(texts), resp.stop_reason, messages)

    # -------------------------------------------------------------- tools
    def _run_tools(self, uses: list[dict]) -> list[dict]:
        outcomes: dict[str, tuple] = {}   # tool_use id -> (payload, is_error)
        gated = [u for u in uses if u["name"] in self.tools and self.tools[u["name"]].requires_approval]
        free = [u for u in uses if u not in gated]

        # Approvals are sequential: a human answers one at a time.
        for u in gated:
            # Validate first so a human is never asked to approve something that would fail anyway.
            validate = self.tools[u["name"]].validate
            if validate:
                try:
                    validate(u["input"])
                except ToolError as e:
                    outcomes[u["id"]] = ({"error": str(e)}, True)
                    continue
                except (KeyError, TypeError, ValueError) as e:
                    outcomes[u["id"]] = ({"error": f"Bad input for {u['name']}: {e!r}. Check the input schema."}, True)
                    continue
            ok, note = self.approver(u["name"], u["input"])
            self.tracer.log("approval", tool=u["name"], input=u["input"], approved=ok, note=note)
            if not ok:
                self._rejected.append({**u["input"], "note": note})
                outcomes[u["id"]] = ({"rejected_by_human": True, "reason": note or "no reason given"}, True)
                continue
            outcomes[u["id"]] = self._exec(u, extra={"_approved_by": note or "human"})

        # Read tools run in parallel.
        with ThreadPoolExecutor(max_workers=self.max_parallel) as pool:
            for u, out in zip(free, pool.map(self._exec, free)):
                outcomes[u["id"]] = out

        # Refs are handed out here, in the model's order, so R-numbers do not depend on which
        # parallel tool happened to finish first: the same run always labels its evidence the same way.
        return [self._block(u, *outcomes[u["id"]]) for u in uses]

    def _exec(self, use: dict, extra: dict | None = None) -> tuple:
        """Run one tool. Returns (payload, is_error); the caller turns it into a tool_result block."""
        tool = self.tools.get(use["name"])
        if not tool:
            return {"error": f"Unknown tool '{use['name']}'. Available: {', '.join(self.tools)}"}, True
        try:
            out = tool.fn({**use["input"], **(extra or {})})
            if tool.requires_approval:
                self._approved.append(out)
            return out, False
        except ToolError as e:
            return {"error": str(e)}, True
        except (KeyError, TypeError, ValueError) as e:
            return {"error": f"Bad input for {use['name']}: {e!r}. Check the input schema."}, True
        except Exception as e:  # never let one tool failure kill the run; the model can adapt
            self.tracer.log("tool_exception", tool=use["name"], input=use["input"], error=repr(e))
            return {"error": f"{use['name']} failed: {e!r}. Try different input or another tool."}, True

    def _block(self, use: dict, payload, is_error: bool = False) -> dict:
        full = json.dumps(payload, default=str)
        ref = self.store.put(full)
        body = json.dumps({"ref": ref, "data": payload}, default=str)
        if len(body) > self.max_result_chars:
            body = body[: self.max_result_chars] + f'... [truncated; full result kept as {ref}. Page with limit/offset instead.]'
        self.tracer.log("tool_result", tool=use["name"], input=use["input"], ref=ref, is_error=is_error, chars=len(full))
        block = {"type": "tool_result", "tool_use_id": use["id"], "content": body}
        if is_error:
            block["is_error"] = True
        return block

    def _recall(self, inp: dict) -> dict:
        ref = inp["ref"]
        data = self.store.get(ref)
        if data is None:
            raise ToolError(f"No result with ref '{ref}'.")
        n = self._recalls.get(ref, 0)
        if n >= self.max_recalls_per_ref:
            # Recalling the same large result over and over can loop: each copy gets compacted again.
            raise ToolError(f"{ref} was already recalled {n} times. Use what you have, or call the original "
                            "tool again with paging (limit/offset) to read only the part you need.")
        self._recalls[ref] = n + 1
        return {"recalled": ref, "data": json.loads(data)}

    # -------------------------------------------------------------- endings
    def _finish_on_budget(self, messages, specs, reason) -> RunResult:
        self.tracer.log("budget_exceeded", reason=reason)
        note = (f"STOP: {reason}. Do not call any more tools. Write the best report you can from the evidence "
                "gathered so far, cite refs, and list clearly what you could not check.")
        last = messages[-1]
        if last["role"] == "user" and isinstance(last["content"], list):
            last["content"].append({"type": "text", "text": note})
        else:
            messages.append({"role": "user", "content": note})
        resp = self.llm.create(system=self.system, tools=specs, messages=_strip_private(messages),
                               max_tokens=self.max_tokens, tool_choice={"type": "none"})
        self.budget.add(resp.usage)
        messages.append({"role": "assistant", "content": resp.content})
        report = "".join(b["text"] for b in resp.content if b["type"] == "text")
        return self._result(report, f"budget: {reason}", messages)

    def _result(self, report: str, stop: str, messages: list[dict]) -> RunResult:
        cited = set(re.findall(r"\[(R\d+)\]", report))
        cited |= {f"R{n}" for grp in re.findall(r"\[(R\d+(?:\s*,\s*R\d+)+)\]", report) for n in re.findall(r"R(\d+)", grp)}
        unknown = cited - self.store.refs()
        uncited = [ln.strip() for ln in report.splitlines()
                   if re.search(r"\d", ln) and "[R" not in ln and not ln.lstrip().startswith("#") and ln.strip()]
        self.tracer.log("run_end", report=report, stop=stop, steps=self.budget.steps, input_tokens=self.budget.input_tokens,
                        output_tokens=self.budget.output_tokens, cited=sorted(cited), unknown_refs=sorted(unknown),
                        uncited_numeric_lines=len(uncited))
        return RunResult(report, stop, self.budget, cited, unknown, uncited,
                         list(self._approved), list(self._rejected), messages)
