"""Offline tests: no API key needed. The ScriptedLLM plays the model's part."""
import json
import tempfile
import unittest
from pathlib import Path

from lrisk.agent.llm import LLMResponse, ScriptedLLM, text, tool_use
from lrisk.agent.loop import Agent, Budget, Compactor
from lrisk.agent.prompt import build_system_prompt
from lrisk.agent.trace import Tracer
from lrisk.core.db import connect
from lrisk.core.tools import ToolContext, ToolError, build_core_tools
from lrisk.data.generate_piping import generate
from lrisk.packs.base import load_pack


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = str(Path(cls.tmp.name) / "t.db")
        cls.gt = generate(cls.db, cls.tmp.name)
        cls.cases = {c["case"]: c for c in cls.gt["cases"]}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def ctx(self):
        return ToolContext(self.db, load_pack("piping"))

    def tools(self):
        return {t.name: t for t in build_core_tools(self.ctx())}


class CoreTools(Base):
    def test_flags_exactly_planted_cases(self):
        r = self.tools()["find_at_risk"].fn({"project": "PRJ-ALPHA", "limit": 50})
        flagged = {i["demand_id"] for i in r["items"]}
        expected = {c["demand_id"] for c in self.gt["cases"] if c["flag"]}
        self.assertEqual(flagged, expected)   # every planted case, no decoy, and nothing else
        self.assertEqual(r["total_at_risk"], len(expected))

    def test_outside_window_appears_when_widened(self):
        r = self.tools()["find_at_risk"].fn({"project": "PRJ-ALPHA", "window_days": 260, "limit": 50})
        self.assertIn(self.cases["OUTSIDE_WINDOW"]["demand_id"], {i["demand_id"] for i in r["items"]})

    def test_paging(self):
        t = self.tools()["find_at_risk"]
        p1 = t.fn({"project": "PRJ-ALPHA", "limit": 2})
        p2 = t.fn({"project": "PRJ-ALPHA", "limit": 2, "offset": 2})
        self.assertTrue(p1["has_more"])
        self.assertFalse({i["demand_id"] for i in p1["items"]} & {i["demand_id"] for i in p2["items"]})

    def test_substitutes_follow_pack_rules(self):
        c = self.cases["NO_PO_SUBSTITUTE"]
        r = self.tools()["find_substitutes"].fn({"item_id": c["item_id"]})
        by_id = {x["item_id"]: x for x in r["candidates"]}
        self.assertIn(c["expected_substitute"], by_id)
        self.assertTrue(any("ENGINEERING APPROVAL" in x["note"] for x in r["candidates"]))
        self.assertFalse(any('3"' in x["description"] for x in r["candidates"]))  # size mismatch excluded

    def test_substitutes_check_quantity_against_the_demand(self):
        c = self.cases["NO_PO_SUBSTITUTE"]
        t = self.tools()["find_substitutes"]
        r = t.fn({"item_id": c["item_id"], "demand_id": c["demand_id"]})
        self.assertEqual(r["qty_needed"], 30)
        by_id = {x["item_id"]: x for x in r["candidates"]}
        self.assertTrue(by_id[c["expected_substitute"]]["covers_need"])  # the 40 in stock covers the 30 needed
        short = [x for x in r["candidates"] if not x["covers_need"]]
        self.assertTrue(all(x["qty_short"] == 30 - x["qty_available"] for x in short))
        with self.assertRaises(ToolError):
            t.fn({"item_id": c["item_id"], "demand_id": self.cases["SPEC_REVISION"]["demand_id"]})

    def test_slipping_supplier_history(self):
        r = self.tools()["get_supplier_history"].fn({"supplier_id": "S01", "item_class": "VALVE_GATE"})
        self.assertGreater(r["mean_slippage_days"], 25)


class MultiPO(unittest.TestCase):
    """Split orders: several POs (or a partial PO) against one demand. Own DB so planted cases stay intact."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "m.db")
        generate(self.db, self.tmp.name)
        self.t = {t.name: t for t in build_core_tools(ToolContext(self.db, load_pack("piping")))}
        with connect(self.db) as c:
            # a healthy open valve demand, comfortably safe with its single reliable PO
            self.d = c.execute(
                """SELECT d.demand_id, d.item_id, d.qty, d.need_by, s.supply_id FROM demands d
                   JOIN items i ON i.item_id=d.item_id JOIN supplies s ON s.demand_id=d.demand_id
                   WHERE i.item_class='VALVE_GATE' AND s.supplier_id='S02' AND s.status!='DELIVERED'
                   AND d.qty >= 4 ORDER BY d.need_by DESC LIMIT 1""").fetchone()
        self.assertIsNotNone(self.d)
        self.assertNotIn(self.d["demand_id"], self.flagged())

    def tearDown(self):
        self.tmp.cleanup()

    def flagged(self, window=400):
        r = self.t["find_at_risk"].fn({"project": "PRJ-ALPHA", "window_days": window, "limit": 50})
        return [i["demand_id"] for i in r["items"]]

    def add_po(self, supply_id, supplier, qty, promised, status="ORDERED"):
        with connect(self.db) as c:
            c.execute("INSERT INTO supplies(supply_id, demand_id, item_id, supplier_id, qty, po_date, promised_date, "
                      "status) VALUES (?,?,?,?,?,?,?,?)",
                      (supply_id, self.d["demand_id"], self.d["item_id"], supplier, qty, "2026-11-01", promised, status))

    def test_second_late_po_flags_demand_once(self):
        self.add_po("PO-SPLIT", "S02", None, "2027-12-31")  # promised long after need-by
        flagged = self.flagged()
        self.assertEqual(flagged.count(self.d["demand_id"]), 1)
        detail = self.t["get_demand_detail"].fn({"demand_id": self.d["demand_id"]})
        self.assertEqual({s["supply_id"] for s in detail["supplies"]}, {self.d["supply_id"], "PO-SPLIT"})
        self.assertEqual(detail["supplier_id"], "S02")
        self.assertTrue(any("PO-SPLIT" in r for r in detail["risk_reasons"]))
        self.assertLess(detail["float_days_forecast"], 0)

    def test_partial_po_leaves_unordered_remainder(self):
        with connect(self.db) as c:
            c.execute("UPDATE supplies SET qty=? WHERE supply_id=?", (self.d["qty"] / 2, self.d["supply_id"]))
        detail = self.t["get_demand_detail"].fn({"demand_id": self.d["demand_id"]})
        self.assertAlmostEqual(detail["uncovered_qty"], self.d["qty"] / 2)
        self.assertIsNotNone(detail["uncovered_forecast"])
        # need-by is far enough out that ordering the remainder today is still in time
        self.assertGreaterEqual(detail["float_days_forecast"], 14)
        self.assertFalse(detail["at_risk"])

    def test_partial_po_remainder_too_late_to_order_is_flagged(self):
        # half delivered, rest never ordered, and now needed in 60 days (gate valve lead is 110)
        with connect(self.db) as c:
            c.execute("UPDATE supplies SET qty=?, status='DELIVERED' WHERE supply_id=?", (self.d["qty"] / 2, self.d["supply_id"]))
            c.execute("UPDATE demands SET need_by='2027-01-25' WHERE demand_id=?", (self.d["demand_id"],))
        self.assertIn(self.d["demand_id"], self.flagged())
        detail = self.t["get_demand_detail"].fn({"demand_id": self.d["demand_id"]})
        self.assertEqual(detail["status"], "NO_PO")
        self.assertTrue(any(r.startswith(f"no PO for {self.d['qty'] / 2:g} of") for r in detail["risk_reasons"]))

    def test_delivered_split_line_does_not_reopen_or_count(self):
        with connect(self.db) as c:
            c.execute("UPDATE supplies SET qty=?, status='DELIVERED' WHERE supply_id=?", (self.d["qty"] / 2, self.d["supply_id"]))
        self.add_po("PO-REST", "S02", self.d["qty"] / 2, "2027-12-31")
        detail = self.t["get_demand_detail"].fn({"demand_id": self.d["demand_id"]})
        self.assertEqual(detail["uncovered_qty"], 0.0)
        self.assertEqual(detail["status"], "ORDERED")   # driven by the open line, not the delivered one
        self.assertIn(self.d["demand_id"], self.flagged())

    def test_fully_delivered_split_is_not_open(self):
        with connect(self.db) as c:
            c.execute("UPDATE supplies SET qty=?, status='DELIVERED' WHERE supply_id=?", (self.d["qty"] / 2, self.d["supply_id"]))
        self.add_po("PO-REST", "S02", self.d["qty"] / 2, "2027-12-31", status="DELIVERED")
        r = self.t["find_at_risk"].fn({"project": "PRJ-ALPHA", "window_days": 400, "limit": 50})
        before = r["open_demands_scanned"]
        with connect(self.db) as c:
            c.execute("UPDATE supplies SET status='ORDERED' WHERE supply_id='PO-REST'")
        r = self.t["find_at_risk"].fn({"project": "PRJ-ALPHA", "window_days": 400, "limit": 50})
        self.assertEqual(r["open_demands_scanned"], before + 1)


class Retry(unittest.TestCase):
    def _client(self, outcomes):
        import io
        import urllib.request
        from unittest import mock
        from lrisk.agent import llm as llm_mod

        calls = []

        def fake_urlopen(req, timeout):
            calls.append(1)
            o = outcomes.pop(0)
            if isinstance(o, BaseException):
                raise o
            return io.BytesIO(json.dumps(o).encode())

        patches = [mock.patch.object(urllib.request, "urlopen", fake_urlopen),
                   mock.patch.object(llm_mod.time, "sleep", lambda s: None)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return llm_mod.AnthropicHTTP("m", api_key="k", max_retries=3), calls

    OK = {"content": [{"type": "text", "text": "hi"}], "stop_reason": "end_turn", "usage": {}}

    def test_read_timeout_and_dropped_connection_are_retried(self):
        import http.client
        client, calls = self._client([TimeoutError("read timed out"),
                                      http.client.RemoteDisconnected("closed"),
                                      ConnectionResetError(), self.OK])
        self.assertEqual(client.create(system="s", tools=[], messages=[]).stop_reason, "end_turn")
        self.assertEqual(len(calls), 4)

    def test_gives_up_after_max_retries(self):
        client, calls = self._client([TimeoutError()] * 4)
        with self.assertRaises(TimeoutError):
            client.create(system="s", tools=[], messages=[])
        self.assertEqual(len(calls), 4)

    def test_retry_after_http_date_falls_back_to_backoff(self):
        from lrisk.agent.llm import _retry_wait
        self.assertEqual(_retry_wait(0, "7"), 7.0)
        self.assertEqual(_retry_wait(0, "600"), 60.0)
        w = _retry_wait(1, "Wed, 21 Oct 2026 07:28:00 GMT")
        self.assertTrue(2 <= w < 3)


def agent_with(test: Base, script, approver=lambda n, i: (True, "tester"), **kw):
    ctx = test.ctx()
    llm = ScriptedLLM(script)
    tracer = Tracer(Path(test.tmp.name) / "trace.jsonl")
    agent = Agent(llm, build_core_tools(ctx), build_system_prompt(ctx, "PRJ-ALPHA"), approver, tracer=tracer, **kw)
    return agent, llm, tracer


class Loop(Base):
    def test_full_run_parallel_tools_approval_citations(self):
        slip = self.cases["SLIPPING_SUPPLIER"]["demand_id"]
        script = [
            LLMResponse([text("Scanning."), tool_use("t1", "find_at_risk", {"project": "PRJ-ALPHA"})], "tool_use"),
            LLMResponse([tool_use("t2", "get_demand_detail", {"demand_id": slip}),
                         tool_use("t3", "get_supplier_history", {"supplier_id": "S01", "item_class": "VALVE_GATE"})], "tool_use"),
            LLMResponse([tool_use("t4", "propose_action", {"demand_id": slip, "action_type": "EXPEDITE",
                                                           "rationale": "Supplier slips ~45 days [R3]"})], "tool_use"),
            LLMResponse([text("## Summary\n6 items at risk [R1]. Supplier S01 slips [R3]. Expedite approved [R4].")], "end_turn"),
        ]
        agent, llm, tracer = agent_with(self, script)
        res = agent.run("What is at risk?")

        self.assertEqual(res.stop, "end_turn")
        self.assertEqual(res.cited_refs, {"R1", "R3", "R4"})
        self.assertEqual(res.unknown_refs, set())
        self.assertEqual(len(res.approved_actions), 1)
        # both parallel results went back in ONE user turn, in the model's order
        turn = llm.calls[2]["messages"][-1]["content"]
        self.assertEqual([b["tool_use_id"] for b in turn], ["t2", "t3"])
        # the "Scanning." text before tool calls is not part of the report
        self.assertNotIn("Scanning", res.report)
        with connect(self.db) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM actions WHERE demand_id=?", (slip,)).fetchone()[0], 1)
        kinds = [e["kind"] for e in tracer.events]
        self.assertIn("approval", kinds)
        self.assertEqual(kinds[-1], "run_end")

    def test_rejection_is_returned_to_model_as_error(self):
        d = self.cases["SPEC_REVISION"]["demand_id"]
        script = [
            LLMResponse([tool_use("t1", "propose_action", {"demand_id": d, "action_type": "ALTERNATE_SUPPLIER",
                                                           "rationale": "late"})], "tool_use"),
            LLMResponse([text("Rejected; noted.")], "end_turn"),
        ]
        agent, llm, _ = agent_with(self, script, approver=lambda n, i: (False, "No approved alternate for 600# gate valves"))
        res = agent.run("x")
        block = llm.calls[1]["messages"][-1]["content"][0]
        self.assertTrue(block["is_error"])
        self.assertIn("No approved alternate", block["content"])
        self.assertEqual(len(res.rejected_actions), 1)

    def test_tool_errors_are_actionable(self):
        script = [
            LLMResponse([tool_use("t1", "get_demand_detail", {"demand_id": "D-XXXX"}),
                         tool_use("t2", "nope", {})], "tool_use"),
            LLMResponse([text("done")], "end_turn"),
        ]
        agent, llm, _ = agent_with(self, script)
        agent.run("x")
        b1, b2 = llm.calls[1]["messages"][-1]["content"]
        self.assertIn("find_at_risk", b1["content"])
        self.assertIn("Unknown tool", b2["content"])

    def test_budget_forces_writeup_without_tools(self):
        loop_forever = lambda **kw: LLMResponse([tool_use(f"t{len(kw['messages'])}", "find_at_risk",
                                                          {"project": "PRJ-ALPHA"})], "tool_use")
        final = LLMResponse([text("Partial report [R1]. Gaps: ran out of steps.")], "end_turn")
        agent, llm, _ = agent_with(self, [loop_forever, loop_forever, loop_forever, final], budget=Budget(max_steps=3))
        res = agent.run("x")
        self.assertTrue(res.stop.startswith("budget"))
        self.assertEqual(llm.calls[-1]["tool_choice"], {"type": "none"})
        self.assertIn("STOP", json.dumps(llm.calls[-1]["messages"][-1]))

    def test_compaction_and_recall(self):
        def check_compacted(**kw):
            flat = json.dumps(kw["messages"])
            self.assertIn("compacted to save context", flat)
            self.assertNotIn("_compacted", flat)  # private keys stripped before sending
            return LLMResponse([tool_use("t9", "recall_result", {"ref": "R1"})], "tool_use")
        script = [
            LLMResponse([tool_use("t1", "find_at_risk", {"project": "PRJ-ALPHA", "limit": 50})], "tool_use"),
            LLMResponse([tool_use("t2", "get_supplier_history", {"supplier_id": "S01", "item_class": "VALVE_GATE"})], "tool_use"),
            check_compacted,
            LLMResponse([text("ok [R1]")], "end_turn"),
        ]
        agent, llm, _ = agent_with(self, script, compactor=Compactor(threshold_tokens=500, keep_recent=1))
        agent.run("x")
        recalled = llm.calls[3]["messages"][-1]["content"][0]["content"]
        self.assertIn('"recalled": "R1"', recalled)

    def test_refs_follow_the_models_order_not_finish_order(self):
        import time
        from lrisk.core.tools import Tool
        def slow(inp):   # the first call finishes last
            time.sleep(inp["wait"])
            return {"waited": inp["wait"]}
        tool = Tool("slow", "waits", {"type": "object", "properties": {"wait": {"type": "number"}}}, slow)
        script = [LLMResponse([tool_use("a", "slow", {"wait": 0.2}), tool_use("b", "slow", {"wait": 0.0}),
                               tool_use("c", "slow", {"wait": 0.1})], "tool_use"),
                  LLMResponse([text("done [R1]")], "end_turn")]
        llm = ScriptedLLM(script)
        Agent(llm, [tool], "sys", lambda n, i: (True, "t")).run("x")
        refs = [json.loads(b["content"])["ref"] for b in llm.calls[1]["messages"][-1]["content"]]
        self.assertEqual(refs, ["R1", "R2", "R3"])

    def test_reusing_an_agent_starts_each_run_clean(self):
        d = self.cases["SPEC_REVISION"]["demand_id"]
        one_run = lambda: [
            LLMResponse([tool_use("t1", "propose_action", {"demand_id": d, "action_type": "RESEQUENCE_WORK",
                                                           "rationale": "late [R1]"})], "tool_use"),
            LLMResponse([text("done [R1]")], "end_turn")]
        agent, llm, _ = agent_with(self, one_run() + one_run(), max_tokens=100)
        agent.budget.max_steps = 5
        first, second = agent.run("q1"), agent.run("q2")
        self.assertEqual((len(first.approved_actions), len(second.approved_actions)), (1, 1))
        self.assertEqual((second.budget.steps, second.budget.max_steps), (2, 5))
        self.assertEqual(agent.store.refs(), {"R1"})                  # evidence from q1 is not carried into q2

    def test_recalling_the_same_ref_is_capped(self):
        script = [LLMResponse([tool_use("t1", "compute_float", {"need_by": "2027-01-10", "eta": "2027-01-01"})], "tool_use")]
        script += [LLMResponse([tool_use(f"r{i}", "recall_result", {"ref": "R1"})], "tool_use") for i in range(3)]
        script += [LLMResponse([text("float 9 days [R1]")], "end_turn")]
        agent, llm, _ = agent_with(self, script)
        agent.run("x")
        last = json.loads(llm.calls[4]["messages"][-1]["content"][0]["content"])
        self.assertIn("already recalled 2 times", last["data"]["error"])

    def test_max_tokens_with_partial_tool_call(self):
        script = [
            LLMResponse([tool_use("t1", "find_at_risk", {"project": "PRJ"})], "max_tokens"),
            LLMResponse([text("ok")], "end_turn"),
        ]
        agent, llm, _ = agent_with(self, script)
        agent.run("x")
        b = llm.calls[1]["messages"][-1]["content"][0]
        self.assertTrue(b["is_error"])
        self.assertIn("max_tokens", b["content"])

    def test_unexpected_tool_exception_goes_back_to_model(self):
        script = [
            LLMResponse([tool_use("t1", "find_at_risk", {"project": "PRJ-ALPHA", "window_days": 10**9})], "tool_use"),
            LLMResponse([text("done")], "end_turn"),
        ]
        agent, llm, _ = agent_with(self, script)
        res = agent.run("x")  # OverflowError inside the tool must not crash the run
        self.assertEqual(res.stop, "end_turn")
        b = llm.calls[1]["messages"][-1]["content"][0]
        self.assertTrue(b["is_error"])
        self.assertIn("OverflowError", b["content"])

    def test_invalid_action_is_rejected_before_human_is_asked(self):
        asked = []
        d = self.cases["SPEC_REVISION"]["demand_id"]
        script = [
            LLMResponse([tool_use("t1", "propose_action", {"demand_id": d, "action_type": "BOGUS", "rationale": "r"}),
                         tool_use("t2", "propose_action", {"demand_id": "D-XXXX", "action_type": "EXPEDITE",
                                                           "rationale": "r"})], "tool_use"),
            LLMResponse([text("done")], "end_turn"),
        ]
        agent, llm, _ = agent_with(self, script, approver=lambda n, i: (asked.append(i) or (True, "tester")))
        res = agent.run("x")
        self.assertEqual(asked, [])
        b1, b2 = llm.calls[1]["messages"][-1]["content"]
        self.assertTrue(b1["is_error"] and "action_type must be one of" in b1["content"])
        self.assertTrue(b2["is_error"] and "Unknown demand_id" in b2["content"])
        self.assertEqual(res.approved_actions, [])

    def test_budget_ending_counts_final_call_usage(self):
        usage = {"input_tokens": 100, "output_tokens": 10}
        script = [
            LLMResponse([tool_use("t1", "compute_float", {"need_by": "2026-12-01", "eta": "2026-11-01"})], "tool_use", usage),
            LLMResponse([text("Partial [R1].")], "end_turn", usage),
        ]
        agent, _, _ = agent_with(self, script, budget=Budget(max_steps=1))
        res = agent.run("x")
        self.assertEqual((res.budget.steps, res.budget.input_tokens, res.budget.output_tokens), (2, 200, 20))

    def test_uncited_numbers_are_flagged(self):
        agent, _, _ = agent_with(self, [LLMResponse([text("7 items are late.\nSee [R9].")], "end_turn")])
        res = agent.run("x")
        self.assertEqual(res.uncited_numeric_lines, ["7 items are late."])
        self.assertEqual(res.unknown_refs, {"R9"})


if __name__ == "__main__":
    unittest.main()
