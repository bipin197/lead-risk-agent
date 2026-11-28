"""Web UI server tests: a real HTTP server on a free port, driven like the page drives it, with the demo model."""
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from lrisk.core.db import connect
from lrisk.data.generate_piping import generate
from lrisk.web.demo import DemoLLM
from lrisk.web.server import make_server


class WebServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = str(Path(cls.tmp.name) / "w.db")
        generate(cls.db, cls.tmp.name)
        cls.httpd = make_server(cls.db, lambda: DemoLLM(delay=0), "demo", port=0, demo=True,
                                trace_dir=Path(cls.tmp.name) / "runs")
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def call(self, path, body=None, headers=None):
        data = None if body is None else json.dumps(body).encode()
        h = {"Content-Type": "application/json"} if body is not None else {}
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, data=data, headers=h, method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"null") if "json" in r.headers.get("Content-Type", "") else r.read()
        except urllib.error.HTTPError as e:
            with e:
                return e.code, json.loads(e.read() or b"{}")

    def drive(self, run_id, decide, timeout=20):
        """Poll like the page does, answering each approval with decide(n, input) -> (approved, reason)."""
        seen, events, n = 0, [], 0
        deadline = time.time() + timeout
        while time.time() < deadline:
            _, s = self.call(f"/api/runs/{run_id}?since={seen}")
            events += s["events"]
            seen += len(s["events"])
            for p in s["pending"]:
                ok, reason = decide(n, p["input"])
                n += 1
                code, _ = self.call(f"/api/runs/{run_id}/approvals/{p['id']}", {"approved": ok, "reason": reason})
                self.assertEqual(code, 200)
            if s["status"] != "running":
                return s, events
            time.sleep(0.02)
        self.fail("run did not finish")

    def test_page_and_meta(self):
        code, page = self.call("/")
        self.assertEqual(code, 200)
        self.assertIn(b"Lead-Time Risk Agent", page)
        code, meta = self.call("/api/meta")
        self.assertEqual((code, meta["projects"], meta["demo"]), (200, ["PRJ-ALPHA"], True))
        self.assertEqual(meta["defaults"], {"window_days": 120, "buffer_days": 14, "max_steps": 15})

    def test_full_run_with_approve_reject_and_evidence(self):
        code, r = self.call("/api/runs", {"question": "What is at risk?", "project": "PRJ-ALPHA"})
        self.assertEqual(code, 201)
        # approve the first proposal, reject the second, approve the alternative the agent offers
        s, events = self.drive(r["run_id"], lambda n, inp: (n != 1, "No budget to expedite this one"))
        self.assertEqual(s["status"], "done", s.get("error"))
        res = s["result"]
        self.assertEqual(len(res["approved_actions"]), 2)
        self.assertEqual(len(res["rejected_actions"]), 1)
        self.assertEqual(res["rejected_actions"][0]["note"], "No budget to expedite this one")
        self.assertIn("## At-risk items", res["report"])
        self.assertEqual(res["unknown_refs"], [])
        self.assertEqual(res["uncited_numeric_lines"], [])

        kinds = [e["kind"] for e in events]
        self.assertEqual(kinds.count("approval_request"), 3)
        self.assertEqual([e["seq"] for e in events], list(range(len(events))))  # nothing lost or repeated
        alt = [e for e in events if e["kind"] == "approval_request"][-1]["input"]
        self.assertEqual(alt["action_type"], "RESEQUENCE_WORK")

        # every cited ref resolves to evidence; an unknown one is a clean 404
        for ref in res["cited_refs"]:
            code, ev = self.call(f"/api/runs/{r['run_id']}/refs/{ref}")
            self.assertEqual((code, ev["ref"]), (200, ref))
        self.assertEqual(self.call(f"/api/runs/{r['run_id']}/refs/R999")[0], 404)

        with connect(self.db) as c:
            n = c.execute("SELECT count(*) FROM actions WHERE approved_by='web user'").fetchone()[0]
        self.assertGreaterEqual(n, 2)

    def test_settings_reach_the_tools(self):
        # a 200-day window brings in the OUTSIDE_WINDOW decoy; the default window does not
        def scanned(window):
            _, r = self.call("/api/runs", {"question": "q", "project": "PRJ-ALPHA", "window_days": window, "max_steps": 2})
            s, events = self.drive(r["run_id"], lambda n, inp: (True, ""))
            ref = next(e["ref"] for e in events if e["kind"] == "tool_result" and e["tool"] == "find_at_risk")
            return self.call(f"/api/runs/{r['run_id']}/refs/{ref}")[1]["data"]["total_at_risk"]
        self.assertEqual(scanned(260), scanned(120) + 1)

    def test_answering_twice_or_unknown_is_rejected(self):
        _, r = self.call("/api/runs", {"question": "q", "project": "PRJ-ALPHA"})
        self.assertEqual(self.call(f"/api/runs/{r['run_id']}/approvals/A99", {"approved": True})[0], 409)
        self.drive(r["run_id"], lambda n, inp: (True, ""))
        self.assertEqual(self.call(f"/api/runs/{r['run_id']}/approvals/A1", {"approved": True})[0], 409)

    def test_bad_requests(self):
        self.assertEqual(self.call("/api/runs", {"question": "  "})[0], 400)
        self.assertEqual(self.call("/api/runs", {"question": "q", "project": "NOPE"})[0], 400)
        self.assertEqual(self.call("/api/runs", {"question": "q", "max_steps": 0})[0], 400)
        self.assertEqual(self.call("/api/runs", {"question": "q", "window_days": "abc"})[0], 400)
        self.assertEqual(self.call("/api/runs/nope")[0], 404)
        self.assertEqual(self.call("/nope")[0], 404)

    def test_cross_site_requests_are_refused(self):
        # a form post from another site cannot set a JSON content type without a preflight
        code, _ = self.call("/api/runs", {"question": "q"}, headers={"Content-Type": "text/plain"})
        self.assertEqual(code, 415)
        # DNS rebinding: a foreign Host header is refused even on loopback
        code, _ = self.call("/api/meta", headers={"Host": "evil.example:80"})
        self.assertEqual(code, 403)

    def test_api_error_surfaces_on_the_run(self):
        class Boom:
            def create(self, **kw):
                raise RuntimeError("API error 401: invalid x-api-key")
        self.httpd.app.llm_factory = Boom
        try:
            _, r = self.call("/api/runs", {"question": "q", "project": "PRJ-ALPHA"})
            s, events = self.drive(r["run_id"], lambda n, inp: (True, ""))
        finally:
            self.httpd.app.llm_factory = lambda: DemoLLM(delay=0)
        self.assertEqual(s["status"], "error")
        self.assertIn("invalid x-api-key", s["error"])
        self.assertEqual(events[-1]["kind"], "run_error")


if __name__ == "__main__":
    unittest.main()
