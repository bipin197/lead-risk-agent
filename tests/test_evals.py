"""The scorer, checked offline with two scripted runs: a lazy one and a thorough one."""
import json
import tempfile
import unittest
from pathlib import Path

from lrisk.agent.llm import LLMResponse, ScriptedLLM, text, tool_use
from lrisk.evals import CHECKS, run_eval, score_run, compare


def lazy():
    """What GPT-4.1 did on the first try: one scan, then the report."""
    return [LLMResponse([tool_use("a", "find_at_risk", {"project": "PRJ-ALPHA"})], "tool_use"),
            LLMResponse([text("| D-0003 | duplex valve, promised date late | [R1] |\n| D-0107 | supplier history | [R1] |\n"
                              "| D-0112 | high schedule impact | [R1] |\n| D-0153 | no PO placed | [R1] |\n"
                              "| D-0222 | supplier history | [R1] |\n| D-0253 | supplier history | [R1] |")], "end_turn")]


def thorough():
    ids = ["D-0003", "D-0107", "D-0112", "D-0153", "D-0222", "D-0253"]
    acts = {"D-0003": "EXPEDITE", "D-0107": "ALTERNATE_SUPPLIER", "D-0112": "RESEQUENCE_WORK",
            "D-0153": "USE_INVENTORY_SUBSTITUTE", "D-0222": "EXPEDITE", "D-0253": "SPLIT_ORDER"}
    return [
        LLMResponse([tool_use("a", "find_at_risk", {"project": "PRJ-ALPHA"})], "tool_use"),
        LLMResponse([tool_use(f"d{i}", "get_demand_detail", {"demand_id": d}) for i, d in enumerate(ids)]
                    + [tool_use("s", "find_substitutes", {"item_id": "FIT-0182", "demand_id": "D-0153"})], "tool_use"),
        LLMResponse([tool_use(f"p{i}", "propose_action", {"demand_id": d, "action_type": acts[d], "rationale": "see [R2]"})
                     for i, d in enumerate(ids)], "tool_use"),
        LLMResponse([text("| D-0003 | duplex valve, promised date already late | [R2] |\n"
                          "| D-0107 | supplier history: slips | [R3] |\n| D-0112 | Rev C revision, re-order too late | [R4] |\n"
                          "| D-0153 | no PO; use FIT-0016 from stock | [R8] |\n| D-0222 | supplier history | [R6] |\n"
                          "| D-0253 | supplier history | [R7] |")], "end_turn")]


class Scorer(unittest.TestCase):
    def run_with(self, script):
        with tempfile.TemporaryDirectory() as d:
            llm = ScriptedLLM(script)
            return run_eval(lambda: llm, runs=1, trace_dir=d, label="t", progress=lambda m: None)

    def test_lazy_run_scores_low_and_says_why(self):
        s = self.run_with(lazy())
        c = s["checks"]
        self.assertEqual((c["found"], c["no_false_alarms"], c["citations_clean"]), (1.0, 1.0, 1.0))
        self.assertEqual((c["investigated"], c["acceptable_action"], c["substitute_found"]), (0.0, 0.0, 0.0))
        self.assertAlmostEqual(c["right_reason"], 5 / 6, places=2)          # D-0112's reason was made up
        case = s["results"][0]["per_case"]["D-0112"]
        self.assertFalse(case["right_reason"])
        self.assertLess(s["mean_score"], 0.6)

    def test_thorough_run_scores_full_marks(self):
        s = self.run_with(thorough())
        self.assertEqual(s["checks"], {k: 1.0 for k in CHECKS})
        self.assertEqual(s["results"][0]["proposals"], 6)

    def test_decoy_in_report_and_unknown_ref_are_penalised(self):
        script = lazy()
        script[1] = LLMResponse([text(script[1].content[0]["text"] + "\n| D-0045 | tight float | [R9] |")], "end_turn")
        s = self.run_with(script)
        self.assertEqual((s["checks"]["no_false_alarms"], s["checks"]["citations_clean"]), (0.0, 0.0))

    def test_a_failed_run_is_recorded_not_fatal(self):
        s = self.run_with([])   # the model "errors" on the first call
        self.assertEqual(s["mean_score"], 0.0)
        self.assertIn("error", s["results"][0])

    def test_compare_table(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = ScriptedLLM(lazy()), ScriptedLLM(thorough())
            sa = run_eval(lambda: a, 1, trace_dir=d, label="before", progress=lambda m: None)
            sb = run_eval(lambda: b, 1, trace_dir=d, label="after", progress=lambda m: None)
            table = compare([sa["file"], sb["file"]])
        self.assertIn("before", table)
        self.assertIn("acceptable_action", table)


if __name__ == "__main__":
    unittest.main()


class Rescore(unittest.TestCase):
    def test_rescoring_a_saved_run_gives_the_same_score(self):
        from lrisk.evals import rescore
        with tempfile.TemporaryDirectory() as d:
            for script in (lazy(), thorough()):
                llm = ScriptedLLM(script)
                s = run_eval(lambda: llm, 1, trace_dir=d, label="t", progress=lambda m: None)
                again = rescore(s["file"])
                self.assertEqual(again["checks"], s["checks"])
                self.assertEqual(again["mean_score"], s["mean_score"])


class Markdown(unittest.TestCase):
    def test_pass_fail_verdict_and_misses(self):
        from lrisk.evals import markdown_summary
        with tempfile.TemporaryDirectory() as d:
            llm = ScriptedLLM(lazy())
            s = run_eval(lambda: llm, 1, trace_dir=d, label="pr", model_label="azure:gpt-4.1", progress=lambda m: None)
        md = markdown_summary(s, 0.9)
        self.assertIn("❌ below 0.90", md)
        self.assertIn("| investigated | 0.00 | 0.00 |", md)
        self.assertIn("D-0112 (SPEC_REVISION): missed right reason, investigated, acceptable action", md)
        self.assertIn("✅", markdown_summary({**s, "mean_score": 0.95}, 0.9))
