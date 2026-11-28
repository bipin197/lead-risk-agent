"""Local web UI: ask a question, watch the agent work, approve actions in the browser, click refs to see evidence.

Standard library only. Each run executes in its own thread; the approval gate blocks that thread on a
threading.Event until someone clicks Approve or Reject (or 30 minutes pass). The page polls for new events.

Single-user tool: binds to 127.0.0.1 by default. POSTs must be JSON (a cross-site form cannot send that without
a preflight, which this server never answers), and on loopback the Host header must be local (DNS rebinding).

API
  GET  /                                 the page
  GET  /api/meta                         projects, as-of date, defaults, model / demo mode
  POST /api/runs                         {question, project, window_days, buffer_days, max_steps} -> {run_id}
  GET  /api/runs/<id>?since=N            {status, events[N:], pending approvals, result, error}
  POST /api/runs/<id>/approvals/<A1>     {approved: bool, reason}
  GET  /api/runs/<id>/refs/<R7>          the full evidence behind a ref
"""
from __future__ import annotations

import itertools
import json
import re
import threading
import time
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import parse_qs

from lrisk.agent.loop import Agent, Budget
from lrisk.agent.prompt import build_system_prompt
from lrisk.agent.trace import Tracer
from lrisk.core.db import connect, get_meta
from lrisk.core.tools import ToolContext, build_core_tools
from lrisk.packs.base import load_pack

STATIC = Path(__file__).parent / "static"
APPROVAL_TIMEOUT_S = 30 * 60
MAX_BODY = 64 * 1024
# setting: (min, max, default)
LIMITS = {"window_days": (1, 730, 120), "buffer_days": (0, 120, 14), "max_steps": (1, 40, 15)}


def _setting(body: dict, key: str) -> int:
    lo, hi, default = LIMITS[key]
    raw = body.get(key, default)
    try:
        v = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a whole number") from None
    if not lo <= v <= hi:
        raise ValueError(f"{key} must be between {lo} and {hi}")
    return v


class RunState:
    """One agent run: its event stream, pending approvals and final result."""

    def __init__(self, run_id: str, question: str, project: str, settings: dict):
        self.id = run_id
        self.question = question
        self.project = project
        self.settings = settings
        self.status = "running"          # running | done | error
        self.result: dict | None = None
        self.error: str | None = None
        self.agent: Agent | None = None
        self._events: list[dict] = []
        self._approvals: dict[str, dict] = {}
        self._ids = itertools.count(1)
        self._lock = threading.Lock()

    # events ---------------------------------------------------------------
    def add(self, ev: dict) -> None:
        with self._lock:
            self._events.append({**ev, "seq": len(self._events)})

    def snapshot(self, since: int) -> dict:
        with self._lock:
            events = self._events[since:]
            pending = [{"id": a["id"], "tool": a["tool"], "input": a["input"]}
                       for a in self._approvals.values() if not a["done"].is_set()]
        return {"run_id": self.id, "status": self.status, "question": self.question, "project": self.project,
                "settings": self.settings, "events": events, "pending": pending,
                "result": self.result, "error": self.error}

    # approval gate ----------------------------------------------------------
    def approver(self, tool: str, inp: dict) -> tuple[bool, str]:
        """Called by the agent thread; blocks until the browser answers."""
        aid = f"A{next(self._ids)}"
        slot = {"id": aid, "tool": tool, "input": inp, "done": threading.Event(), "answer": None}
        with self._lock:
            self._approvals[aid] = slot
        self.add({"t": round(time.time(), 3), "kind": "approval_request", "id": aid, "tool": tool, "input": inp})
        if slot["done"].wait(APPROVAL_TIMEOUT_S):
            answer = slot["answer"]
        else:
            slot["done"].set()
            answer = (False, f"No answer within {APPROVAL_TIMEOUT_S // 60} minutes; treated as rejected.")
        with self._lock:
            self._approvals.pop(aid, None)
        return answer

    def answer(self, aid: str, ok: bool, note: str) -> bool:
        with self._lock:
            slot = self._approvals.get(aid)
            if not slot or slot["done"].is_set():
                return False
            slot["answer"] = (ok, note)
            slot["done"].set()
        return True

    # execution --------------------------------------------------------------
    def execute(self) -> None:
        try:
            res = self.agent.run(self.question)
            self.result = {
                "report": res.report,
                "stop": res.stop,
                "steps": res.budget.steps,
                "input_tokens": res.budget.input_tokens,
                "output_tokens": res.budget.output_tokens,
                "cited_refs": sorted(res.cited_refs, key=lambda r: int(r[1:])),
                "unknown_refs": sorted(res.unknown_refs),
                "uncited_numeric_lines": res.uncited_numeric_lines,
                "approved_actions": res.approved_actions,
                "rejected_actions": res.rejected_actions,
            }
            self.status = "done"
        except Exception as e:  # surface any failure (API error, bad key) to the page instead of a dead spinner
            self.error = f"{type(e).__name__}: {e}"
            self.add({"t": round(time.time(), 3), "kind": "run_error", "error": self.error})
            self.status = "error"


class App:
    def __init__(self, db: str, llm_factory: Callable[[], object], model_label: str, demo: bool = False,
                 trace_dir: str | Path = "runs"):
        self.db = db
        self.llm_factory = llm_factory
        self.model_label = model_label
        self.demo = demo
        self.trace_dir = Path(trace_dir)
        self.pack = load_pack(get_meta(db, "pack", "piping"))
        self.runs: dict[str, RunState] = {}
        self._lock = threading.Lock()

    def projects(self) -> list[str]:
        with connect(self.db) as c:
            return [r[0] for r in c.execute("SELECT DISTINCT project FROM demands ORDER BY project")]

    def meta(self) -> dict:
        return {"as_of": get_meta(self.db, "as_of"), "pack": self.pack.name, "projects": self.projects(),
                "defaults": {k: v[2] for k, v in LIMITS.items()},
                "limits": {k: [v[0], v[1]] for k, v in LIMITS.items()},
                "model": self.model_label, "demo": self.demo}

    def start_run(self, body: dict) -> RunState:
        question = str(body.get("question") or "").strip()
        if not question:
            raise ValueError("Type a question first.")
        if len(question) > 2000:
            raise ValueError("The question is too long (2000 characters at most).")
        projects = self.projects()
        project = str(body.get("project") or (projects[0] if projects else ""))
        if project not in projects:
            raise ValueError(f"Unknown project '{project}'.")
        settings = {k: _setting(body, k) for k in LIMITS}
        llm = self.llm_factory()  # raises RuntimeError when no API key or model is configured

        run_id = f"{datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:6]}"
        run = RunState(run_id, question, project, settings)
        ctx = ToolContext(self.db, self.pack, risk_buffer_days=settings["buffer_days"],
                          default_window_days=settings["window_days"])
        run.agent = Agent(llm, build_core_tools(ctx), build_system_prompt(ctx, project), run.approver,
                          budget=Budget(max_steps=settings["max_steps"]),
                          tracer=Tracer(self.trace_dir / f"{run_id}.jsonl", on_event=run.add))
        with self._lock:
            self.runs[run_id] = run
        threading.Thread(target=run.execute, daemon=True, name=f"run-{run_id}").start()
        return run

    def get(self, run_id: str) -> RunState | None:
        with self._lock:
            return self.runs.get(run_id)


class NotFound(Exception):
    pass


def make_handler(app: App, check_host: set[str] | None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "lrisk"

        def log_message(self, fmt, *args):  # keep the terminal quiet; the trace has the detail
            pass

        # -------------------------------------------------------------- helpers
        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj):
            self._send(code, json.dumps(obj, default=str).encode(), "application/json")

        def _error(self, code: int, msg: str):
            self._json(code, {"error": msg})

        def _host_ok(self) -> bool:
            return check_host is None or (self.headers.get("Host") or "") in check_host

        def _body(self) -> dict:
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                raise TypeError("Send JSON (Content-Type: application/json).")
            n = int(self.headers.get("Content-Length") or 0)
            if n > MAX_BODY:
                raise ValueError("Request too large.")
            try:
                data = json.loads(self.rfile.read(n) or b"{}")
            except json.JSONDecodeError:
                raise ValueError("The request body is not valid JSON.") from None
            if not isinstance(data, dict):
                raise ValueError("The request body must be a JSON object.")
            return data

        def _run(self, run_id: str) -> RunState:
            run = app.get(run_id)
            if not run:
                raise NotFound(f"No run '{run_id}'. Runs live only while the server is running.")
            return run

        # -------------------------------------------------------------- routes
        def do_GET(self):
            if not self._host_ok():
                return self._error(403, "Unexpected Host header.")
            path, _, query = self.path.partition("?")
            try:
                if path in ("/", "/index.html"):
                    return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
                if path == "/api/meta":
                    return self._json(200, app.meta())
                if m := re.fullmatch(r"/api/runs/([\w-]+)", path):
                    since = parse_qs(query).get("since", ["0"])[0]
                    return self._json(200, self._run(m[1]).snapshot(max(0, int(since)) if since.isdigit() else 0))
                if m := re.fullmatch(r"/api/runs/([\w-]+)/refs/(R\d+)", path):
                    raw = self._run(m[1]).agent.store.get(m[2])
                    if raw is None:
                        raise NotFound(f"No evidence {m[2]} in this run.")
                    return self._json(200, {"ref": m[2], "data": json.loads(raw)})
                raise NotFound("Not found.")
            except NotFound as e:
                self._error(404, str(e))

        def do_POST(self):
            if not self._host_ok():
                return self._error(403, "Unexpected Host header.")
            path = self.path.partition("?")[0]
            try:
                if path == "/api/runs":
                    run = app.start_run(self._body())
                    return self._json(201, {"run_id": run.id})
                if m := re.fullmatch(r"/api/runs/([\w-]+)/approvals/(A\d+)", path):
                    run, body = self._run(m[1]), self._body()
                    ok = body.get("approved") is True
                    reason = str(body.get("reason") or "").strip()[:500]
                    note = "web user" if ok else (reason or "rejected without reason")
                    if not run.answer(m[2], ok, note):
                        return self._error(409, "This approval is no longer waiting for an answer.")
                    return self._json(200, {"ok": True, "approved": ok})
                raise NotFound("Not found.")
            except NotFound as e:
                self._error(404, str(e))
            except TypeError as e:
                self._error(415, str(e))
            except (ValueError, RuntimeError) as e:  # RuntimeError: e.g. no API key or model configured
                self._error(400, str(e))

    return Handler


def make_server(db: str, llm_factory: Callable[[], object], model_label: str, *, host: str = "127.0.0.1",
                port: int = 8765, demo: bool = False, trace_dir: str | Path = "runs") -> ThreadingHTTPServer:
    app = App(db, llm_factory, model_label, demo=demo, trace_dir=trace_dir)
    httpd = ThreadingHTTPServer((host, port), None)
    real_port = httpd.server_address[1]
    loopback = host in ("127.0.0.1", "localhost", "::1")
    allowed = {f"{h}:{real_port}" for h in ("127.0.0.1", "localhost", "[::1]")} if loopback else None
    httpd.RequestHandlerClass = make_handler(app, allowed)
    httpd.daemon_threads = True
    httpd.app = app  # for tests
    return httpd
