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
from lrisk.core.tools import ToolContext, build_core_tools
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
        not_expected = {c["demand_id"] for c in self.gt["cases"] if not c["flag"]}
        self.assertTrue(expected <= flagged, expected - flagged)
        self.assertFalse(flagged & not_expected)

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

    def test_slipping_supplier_history(self):
        r = self.tools()["get_supplier_history"].fn({"supplier_id": "S01", "item_class": "VALVE_GATE"})
        self.assertGreater(r["mean_slippage_days"], 25)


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

    def test_uncited_numbers_are_flagged(self):
        agent, _, _ = agent_with(self, [LLMResponse([text("7 items are late.\nSee [R9].")], "end_turn")])
        res = agent.run("x")
        self.assertEqual(res.uncited_numeric_lines, ["7 items are late."])
        self.assertEqual(res.unknown_refs, {"R9"})


if __name__ == "__main__":
    unittest.main()
