"""Import layer tests: offline. Small copies of the real formats stand in for the downloads."""
import io
import json
import sqlite3
import tempfile
import unittest
import zipfile
from datetime import date
from pathlib import Path

from lrisk.agent.llm import LLMResponse, ScriptedLLM, text, tool_use
from lrisk.core.backtest import backtest
from lrisk.core.db import connect, init_db
from lrisk.core.tools import ToolContext, ToolError, build_core_tools
from lrisk.data.generate_piping import generate
from lrisk.etl import load as loader
from lrisk.etl.agent import MAPPINGS_DIR
from lrisk.etl.mapping import MappingError, check_spec, dry_run
from lrisk.etl.pipeline import IngestStop, ingest
from lrisk.etl.profile import profile_columns
from lrisk.etl.sources import SourceError, fetch, parse
from lrisk.packs.base import load_pack

FIX = Path(__file__).parent / "fixtures"
TODAY = date(2026, 11, 28)

# The awkward parts of the real USAID file: two date formats, placeholders, out-of-scope rows,
# an impossible date, and a product group nobody mapped.
USAID_CSV = """ID,Fulfill Via,Vendor,Product Group,PO Sent to Vendor Date,Scheduled Delivery Date,Delivered to Client Date,Country
1,Direct Drop,Aurobindo Pharma Limited,ARV,1/10/2014,10-Apr-14,15-Apr-14,Nigeria
2,Direct Drop,Aurobindo Pharma Limited,ARV,2/1/2014,1-May-14,1-May-14,Uganda
3,From RDC,SCMS from RDC,ARV,N/A - From RDC,1-May-14,1-May-14,Uganda
4,Direct Drop,"Orgenics, Ltd",HRDT,Date Not Captured,2-Jun-06,2-Jun-06,Kenya
5,Direct Drop,"Orgenics, Ltd",HRDT,4/28/2008,18-Apr-08,3-May-08,Kenya
6,Direct Drop,"Orgenics, Ltd",XYZ,3/3/2013,3-Jun-13,3-Jun-13,Kenya
7,Direct Drop,"Orgenics, Ltd",HRDT,12/30/2013,30-Jan-14,9-Mar-14,Haiti
"""
FRED_CSV = "observation_date,PCU332919332919\n" + "".join(
    f"{y}-{m:02d}-01,{100 + i}\n" for i, (y, m) in enumerate((y, m) for y in (2025, 2026) for m in range(1, 13)))
GSCPI_CSV = """Date,44562,44593,44621
30-Sep-2026,#N/A,0.5,0.9
31-Oct-2026,#N/A,#N/A,1.2
"""


class Tmp(unittest.TestCase):
    def setUp(self):
        self._t = tempfile.TemporaryDirectory()
        self.dir = Path(self._t.name)
        self.raw_dir = self.dir / "raw"
        self.maps = self.dir / "mappings"

    def tearDown(self):
        self._t.cleanup()

    def write(self, name, content):
        p = self.dir / name
        p.write_text(content)
        return str(p)

    def count(self, db, table):
        """Rows in a table; 0 if the database was never created."""
        if not Path(db).exists():
            return 0
        with connect(str(db)) as c:
            return c.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def usaid_file(self):
        return self.write("usaid.csv", USAID_CSV)

    def reference(self):
        return json.loads((FIX / "usaid_scms.reference.json").read_text())


class Sources(Tmp):
    def test_only_approved_sources_and_their_own_url(self):
        with self.assertRaises(SourceError) as e:
            fetch("http_anything", self.raw_dir, file=self.usaid_file())
        self.assertIn("not an approved source", str(e.exception))
        calls = []

        def fake(url, user_agent=None):
            calls.append((url, user_agent))
            return FRED_CSV.encode()
        raw = fetch("fred_ppi_valves", self.raw_dir, downloader=fake)
        self.assertEqual(calls, [("https://fred.stlouisfed.org/graph/fredgraph.csv?id=PCU332919332919", None)])
        self.assertEqual(len(raw.rows), 24)
        # raw bytes kept unchanged, with their hash, before anything else
        self.assertEqual(Path(raw.path).read_text(), FRED_CSV)
        side = json.loads(Path(raw.path + ".json").read_text())
        self.assertEqual(side["sha256"], raw.sha256)

    def test_download_failure_is_actionable(self):
        def boom(url, user_agent=None):
            raise TimeoutError("read timed out")
        with self.assertRaises(SourceError) as e:
            fetch("nyfed_gscpi", self.raw_dir, downloader=boom)
        self.assertIn("--file", str(e.exception))

    def test_gscpi_takes_latest_vintage_and_zip_is_read(self):
        cols, rows = parse({"id": "nyfed_gscpi", "format": "gscpi_vintages"}, GSCPI_CSV.encode())
        self.assertEqual(rows, [{"Date": "30-Sep-2026", "GSCPI": "0.9"}, {"Date": "31-Oct-2026", "GSCPI": "1.2"}])
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("SCMS_Delivery_History_Dataset_20150929.csv", USAID_CSV.encode("latin-1"))
        cols, rows = parse({"id": "usaid_scms", "format": "zip_csv", "encoding": "latin-1",
                            "member": "SCMS_Delivery_History_Dataset_20150929.csv"}, buf.getvalue())
        self.assertEqual(len(rows), 7)
        self.assertEqual(rows[3]["Vendor"], "Orgenics, Ltd")


class Mapping(Tmp):
    def setUp(self):
        super().setUp()
        raw = fetch("usaid_scms", self.raw_dir, file=self.usaid_file())
        self.cols, self.rows = raw.columns, raw.rows

    def test_profile_shows_formats_and_placeholders(self):
        p = {c["column"]: c for c in profile_columns(self.cols, self.rows)}
        po = p["PO Sent to Vendor Date"]
        self.assertIn("%m/%d/%Y", po["date_formats"])
        self.assertEqual({v for v, _ in po["non_date_values"]}, {"N/A - From RDC", "Date Not Captured"})
        self.assertEqual(list(p["Scheduled Delivery Date"]["date_formats"]), ["%d-%b-%y"])

    def test_spec_errors_say_how_to_fix(self):
        good = self.reference()
        cases = [
            ({**good, "filters": [{"column": "Nope", "op": "equals", "value": "x"}]}, "Unknown column"),
            ({**good, "fields": {**good["fields"], "po_date": {"op": "guess"}}}, "op must be one of"),
            ({**good, "fields": {"promised_lead_days": {"op": "days_between", "start": "_po", "end": "_x"}}}, "not defined above"),
            ({**good, "fields": {k: v for k, v in good["fields"].items() if k != "supplier_name"}}, "needs field(s) ['supplier_name']"),
            ({**good, "fields": {**good["fields"], "colour": {"op": "const", "value": 1}}}, "not in target"),
        ]
        for spec, msg in cases:
            with self.assertRaises(MappingError) as e:
                check_spec(spec, self.cols)
            self.assertIn(msg, str(e.exception))

    def test_dry_run_filters_rejects_and_computes(self):
        res = dry_run(self.reference(), self.cols, self.rows, today=TODAY)
        rep = res["report"]
        self.assertEqual((rep["rows_read"], rep["filtered_out"], rep["rejected"], rep["loadable"]), (7, 1, 3, 3))
        reasons = " | ".join(rep["reject_reasons"])
        self.assertIn("po_date is missing", reasons)                    # 'Date Not Captured' placeholder
        self.assertIn("promised_lead_days is negative", reasons)       # promised before the PO date
        self.assertIn("not in the lookup map", reasons)                # product group XYZ
        first = res["records"][0]
        self.assertEqual((first["supplier_id"], first["po_date"], first["promised_lead_days"], first["actual_lead_days"],
                          first["_source_row"]), ("USAID-AUROBINDO_PHARMA_LIMITED", "2014-01-10", 90, 95, "2"))
        self.assertNotIn("_po", first)                                  # helpers are not loaded
        self.assertNotIn("supplier_country", first)                     # Country is the destination, not mapped


class Loading(Tmp):
    def setUp(self):
        super().setUp()
        self.db = str(self.dir / "h.db")
        loader.ensure_db(self.db, history_only=True)
        self.raw = fetch("usaid_scms", self.raw_dir, file=self.usaid_file())

    def records(self):
        return dry_run(self.reference(), self.raw.columns, self.raw.rows, today=TODAY)["records"]

    def test_lineage_and_reimport_replaces(self):
        a = loader.load(self.db, self.raw, "supply_history", self.records(), "sha1", "tester")
        b = loader.load(self.db, self.raw, "supply_history", self.records(), "sha1", "tester")
        self.assertEqual((a["rows_loaded"], b["rows_replaced"]), (3, 3))
        with connect(self.db) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM supply_history").fetchone()[0], 3)
            row = c.execute("SELECT i.source_id, i.raw_sha256, h.source_row FROM supply_history h "
                            "JOIN imports i USING(import_id) ORDER BY h.id LIMIT 1").fetchone()
        self.assertEqual(tuple(row), ("usaid_scms", self.raw.sha256, "2"))

    def test_failed_load_changes_nothing(self):
        bad = self.records()
        bad[-1]["item_class"] = None                                    # violates NOT NULL mid-load
        with self.assertRaises(sqlite3.IntegrityError):
            loader.load(self.db, self.raw, "supply_history", bad, "sha1", "tester")
        with connect(self.db) as c:
            self.assertEqual(c.execute("SELECT count(*) FROM imports").fetchone()[0], 0)
            self.assertEqual(c.execute("SELECT count(*) FROM supply_history").fetchone()[0], 0)

    def test_piping_database_only_accepts_known_classes(self):
        db = str(self.dir / "p.db")
        generate(db, self.dir)
        rep = dry_run(self.reference(), self.raw.columns, self.raw.rows, today=TODAY,
                      allowed_classes=loader.allowed_classes(db))["report"]
        self.assertEqual(rep["loadable"], 0)
        self.assertIn("not an allowed class", " ".join(rep["reject_reasons"]))


class FakeApproval:
    """Stands in for GitApproval: which files are 'on main', and the pull requests opened."""

    def __init__(self):
        self.on_main: dict[str, str] = {}     # path -> content as merged
        self.prs: list[dict] = []
        self.state = "OPEN"

    def merge(self, path):
        self.on_main[str(path)] = Path(path).read_text()

    def is_approved(self, path):
        ok = self.on_main.get(str(path)) == Path(path).read_text()
        return ok, "matches main" if ok else "it is not on origin/main yet"

    def approval_record(self, path):
        return "origin/main@abc1234 (PR #7, merged by reviewer)"

    def open_pr(self, path, content, branch, title, body, commit_msg):
        self.prs.append({"path": path, "content": content, "branch": branch, "title": title, "body": body})
        return f"https://github.com/example/repo/pull/{len(self.prs)}"

    def pr_state(self, url):
        return self.state

    def open_draft(self, name):
        return None


class Pipeline(Tmp):
    def setUp(self):
        super().setUp()
        self.approval = FakeApproval()

    def go(self, csv_text=USAID_CSV, **kw):
        kw.setdefault("approval", self.approval)
        return ingest("usaid_scms", db=str(self.dir / "u.db"), file=self.write("usaid.csv", csv_text),
                      raw_dir=str(self.raw_dir), mappings_dir=self.maps, pending_dir=self.dir / "pending",
                      today=TODAY, **kw)

    def save_merged(self, spec):
        self.maps.mkdir(exist_ok=True)
        path = self.maps / "usaid_scms.json"
        path.write_text(json.dumps({"proposed_by": "someone", "mapping": spec}))
        self.approval.merge(path)
        return path

    def test_merged_mapping_loads_with_no_model_or_question(self):
        self.save_merged({**self.reference(), "max_reject_share": 0.8})
        res = self.go()
        self.assertEqual((res.how, res.loaded["rows_loaded"]), ("approved mapping", 3))
        with connect(str(self.dir / "u.db")) as c:
            by = c.execute("SELECT approved_by FROM imports").fetchone()[0]
        self.assertIn("merged by reviewer", by)

    def test_unmerged_or_locally_edited_mapping_does_not_load(self):
        path = self.save_merged({**self.reference(), "max_reject_share": 0.8})
        path.write_text(path.read_text().replace("Direct Drop", "From RDC"))      # edited after approval
        with self.assertRaises(IngestStop) as e:
            self.go()
        self.assertIn("not approved", str(e.exception))
        self.assertEqual(self.count(self.dir / "u.db", "imports"), 0)

    def test_format_change_and_reject_spike_stop_before_loading(self):
        self.save_merged({**self.reference(), "max_reject_share": 0.8})
        with self.assertRaises(IngestStop) as e:
            self.go(USAID_CSV.replace("PO Sent to Vendor Date", "PO Date"))   # the source renamed a column
        self.assertIn("--remap", str(e.exception))
        self.save_merged({**self.reference(), "max_reject_share": 0.1})        # 50% rejected here
        with self.assertRaises(IngestStop) as e:
            self.go()
        self.assertIn("above the 10%", str(e.exception))
        self.assertEqual(self.count(self.dir / "u.db", "imports"), 0)

    def test_one_off_mapping_file_asks_at_the_terminal(self):
        f = self.write("m.json", json.dumps(self.reference()))
        asked = []
        with self.assertRaises(IngestStop):
            self.go(mapping_path=f, approver=lambda t, i: (asked.append(i) or False, "wrong columns"))
        self.assertEqual(asked[0]["dry_run"]["loadable"], 3)
        res = self.go(mapping_path=f, approver=lambda t, i: (True, "tester"))
        self.assertEqual((res.how, res.loaded["rows_loaded"]), ("one-off mapping file", 3))
        self.assertFalse((self.maps / "usaid_scms.json").exists())            # a one-off is never saved as approved

    def test_no_mapping_and_no_model_explains_what_to_do(self):
        with self.assertRaises(IngestStop) as e:
            self.go(model_problem="OPENAI_API_KEY is not set (in the environment or .env)")
        self.assertIn("OPENAI_API_KEY is not set", str(e.exception))
        self.assertIn("Choosing a model", str(e.exception))


class ImportAgent(Pipeline):
    """The model's part is scripted: profile -> a wrong mapping -> a fixed one -> submit for review."""

    def script(self, final_mapping):
        wrong = {**self.reference(), "fields": {**self.reference()["fields"],
                 "_po": {"op": "date", "column": "PO Sent", "formats": ["%m/%d/%Y"]}}}
        return [
            LLMResponse([tool_use("a", "profile_source", {}), tool_use("b", "describe_target", {"target": "supply_history"})], "tool_use"),
            LLMResponse([tool_use("c", "dry_run_mapping", {"mapping": wrong})], "tool_use"),
            LLMResponse([tool_use("d", "dry_run_mapping", {"mapping": final_mapping})], "tool_use"),
            LLMResponse([tool_use("e", "propose_mapping", {"mapping": final_mapping,
                                                           "rationale": "Direct Drop rows only; placeholders are null [R4]."})], "tool_use"),
            LLMResponse([text("Submitted for review [R5]; 3 rows would load, 3 rejected [R4].")], "end_turn"),
        ]

    def draft(self, **kw):
        llm = ScriptedLLM(self.script(self.reference()))
        return self.go(llm_factory=lambda: llm, model_label="test-model", **kw), llm

    def test_agent_opens_a_pull_request_and_loads_nothing(self):
        res, llm = self.draft()
        self.assertEqual((res.how, res.loaded, res.pr_url), ("pull request opened", None,
                                                             "https://github.com/example/repo/pull/1"))
        # the wrong column came back as an actionable error, not a crash
        err = json.loads(llm.calls[2]["messages"][-1]["content"][0]["content"])
        self.assertIn("Unknown column(s) ['PO Sent']", err["data"]["error"])
        pr = self.approval.prs[0]
        self.assertEqual((pr["path"], pr["title"]), (self.maps / "usaid_scms.json", "Add data mapping: usaid_scms"))
        self.assertTrue(pr["branch"].startswith("mapping/usaid_scms-"))
        self.assertIn("| 7 | 1 | 3 (50.0%) | 3 |", pr["body"])                # dry run counts for the reviewer
        self.assertIn("row 5:", pr["body"])                                     # public source: examples shown
        self.assertIn("Merging this pull request approves", pr["body"])
        self.assertEqual(json.loads(pr["content"])["mapping"]["filters"][0]["value"], "Direct Drop")
        self.assertFalse((self.maps / "usaid_scms.json").exists())            # only on the PR branch
        self.assertEqual(self.count(self.dir / "u.db", "supply_history"), 0)

    def test_open_pr_blocks_a_second_draft_then_merge_then_load(self):
        self.draft()
        with self.assertRaises(IngestStop) as e:
            self.draft()
        self.assertIn("waiting for review at https://github.com/example/repo/pull/1", str(e.exception))
        self.assertEqual(len(self.approval.prs), 1)
        self.approval.state = "MERGED"
        with self.assertRaises(IngestStop) as e:
            self.go()
        self.assertIn("git pull", str(e.exception))
        # the reviewer merges; `git pull` brings the file; the next ingest loads with no model
        path = self.maps / "usaid_scms.json"
        self.maps.mkdir(exist_ok=True)
        path.write_text(self.approval.prs[0]["content"])
        self.approval.merge(path)
        res = self.go()
        self.assertEqual((res.how, res.loaded["rows_loaded"]), ("approved mapping", 3))
        self.assertFalse((self.dir / "pending" / "usaid_scms.json").exists())

    def test_open_draft_on_github_is_found_without_the_local_note(self):
        self.approval.open_draft = lambda name: "https://github.com/example/repo/pull/42" if name == "usaid_scms" else None
        with self.assertRaises(IngestStop) as e:
            self.draft()                                   # fresh machine: no local note at all
        self.assertIn("waiting for review at https://github.com/example/repo/pull/42", str(e.exception))
        self.assertEqual(self.approval.prs, [])            # no duplicate pull request

    def test_closed_pr_lets_the_agent_draft_again(self):
        self.draft()
        self.approval.state = "CLOSED"
        llm = ScriptedLLM(self.script(self.reference()))
        res = self.go(llm_factory=lambda: llm)
        self.assertEqual(res.pr_url, "https://github.com/example/repo/pull/2")
        self.assertIn("closed without merging (https://github.com/example/repo/pull/1)", llm.calls[0]["messages"][0]["content"])
        self.assertIn("An earlier draft was closed", self.approval.prs[1]["body"])

    def test_private_source_shows_no_rows_in_the_pr(self):
        llm = ScriptedLLM(self.script(self.reference()))
        db = str(self.dir / "h.db")                    # a history-only database, so the classes are accepted
        loader.ensure_db(db, history_only=True)
        ingest("local_csv", db=db, file=self.usaid_file(), name="erp_history", raw_dir=str(self.raw_dir),
               mappings_dir=self.maps, pending_dir=self.dir / "pending", today=TODAY, approval=self.approval,
               llm_factory=lambda: llm)
        body = self.approval.prs[0]["body"]
        self.assertNotIn("row 5:", body)
        self.assertNotIn("Orgenics", body)
        self.assertIn("not public", body)
        self.assertEqual(self.approval.prs[0]["path"], self.maps / "erp_history.json")


class SignalsAndBacktest(Tmp):
    def test_market_signals_tool(self):
        db = str(self.dir / "p.db")
        generate(db, self.dir)
        tools = {t.name: t for t in build_core_tools(ToolContext(db, load_pack("piping")))}
        with self.assertRaises(ToolError) as e:
            tools["get_market_signals"].fn({"item_class": "VALVE_GATE"})
        self.assertIn("ingest nyfed_gscpi", str(e.exception))
        approval = FakeApproval()
        for sid in ("fred_ppi_valves", "nyfed_gscpi"):                        # the shipped mappings, as if merged
            approval.merge(MAPPINGS_DIR / f"{sid}.json")
        ingest("fred_ppi_valves", db=db, file=self.write("f.csv", FRED_CSV), raw_dir=str(self.raw_dir), approval=approval)
        ingest("nyfed_gscpi", db=db, file=self.write("g.csv", GSCPI_CSV), raw_dir=str(self.raw_dir), approval=approval)
        out = tools["get_market_signals"].fn({"item_class": "VALVE_GATE"})
        by = {s["series_id"]: s for s in out["series"]}
        # sample data's "today" is 2026-11-26, so the latest value used is Nov 2026's
        self.assertEqual((by["PCU332919332919"]["latest_period"], by["PCU332919332919"]["latest_value"]), ("2026-11-01", 122))
        self.assertEqual(by["PCU332919332919"]["change_12m"], f"{(122 / 110 - 1) * 100:+.1f}%")
        self.assertEqual(by["GSCPI"]["latest_value"], 1.2)
        self.assertNotIn("change_3m", by["GSCPI"])                     # only two months loaded: no 3-month change
        self.assertIn("Context only", out["note"])
        with self.assertRaises(ToolError):
            tools["get_market_signals"].fn({"item_class": "UNOBTAINIUM"})

    def test_backtest_uses_only_earlier_orders(self):
        db = str(self.dir / "b.db")
        init_db(db)
        with connect(db) as c:
            c.execute("INSERT INTO suppliers(supplier_id, name) VALUES ('S', 'Slow Ltd')")
            # always promises 30 days, always 20 days late; then one order that is on time
            rows = [("S", "X", f"2024-01-{d:02d}", 30, 50) for d in range(1, 9)] + [("S", "X", "2024-02-01", 30, 30)]
            c.executemany("INSERT INTO supply_history(supplier_id,item_class,po_date,promised_lead_days,actual_lead_days) "
                          "VALUES (?,?,?,?,?)", rows)
        res = backtest(db, rule="slippage")
        self.assertEqual(res["skipped_too_little_history"], 3)          # first three have no earlier history
        o = res["overall"]
        self.assertEqual((o["orders"], o["recall"], o["flagged_share"]), (6, 1.0, 1.0))
        self.assertAlmostEqual(o["precision"], 5 / 6, places=3)        # the on-time order was a false alarm
        self.assertEqual(backtest(db, rule="lead")["overall"]["recall"], 1.0)


if __name__ == "__main__":
    unittest.main()


class GitPullRequestApproval(unittest.TestCase):
    """Real git against throwaway repositories; only the GitHub CLI call is faked."""

    def setUp(self):
        import os
        import subprocess
        from unittest import mock
        self._t = tempfile.TemporaryDirectory()
        d = Path(self._t.name)
        env = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
               "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.invalid",
               "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.invalid"}
        self._env = mock.patch.dict(os.environ, env)
        self._env.start()
        self.git = lambda cwd, *a: subprocess.run(["git", *a], cwd=cwd, check=True, capture_output=True, text=True).stdout
        self.origin, self.seed, self.work = d / "origin.git", d / "seed", d / "work"
        self.git(d, "init", "--quiet", "--bare", "-b", "main", str(self.origin))
        self.git(d, "clone", "--quiet", str(self.origin), str(self.seed))
        (self.seed / "README.md").write_text("repo\n")
        self.git(self.seed, "add", "README.md")
        self.git(self.seed, "commit", "--quiet", "-m", "init")
        self.git(self.seed, "push", "--quiet", "origin", "HEAD:main")
        self.git(d, "clone", "--quiet", str(self.origin), str(self.work))
        self.git(self.work, "checkout", "--quiet", "-b", "my-feature")
        (self.work / "notes.txt").write_text("uncommitted work\n")
        self.maps = self.work / "lrisk" / "etl" / "mappings"
        self.maps.mkdir(parents=True)

        from lrisk.etl.approval import GitApproval

        class NoGitHub(GitApproval):
            calls = []

            def gh(self, *args, input=None):
                NoGitHub.calls.append((args, input))
                if args[:2] == ("pr", "create"):
                    return "https://github.com/example/repo/pull/9\n"
                return "[]"
        self.approval = NoGitHub(self.maps)

    def tearDown(self):
        self._env.stop()
        self._t.cleanup()

    def test_pr_branch_leaves_checkout_alone_and_merge_approves(self):
        path = self.maps / "usaid_scms.json"
        content = '{"mapping": {"target": "supply_history"}}\n'
        url = self.approval.open_pr(path, content, "mapping/usaid_scms-1", "Add data mapping: usaid_scms",
                                    "body", "Add data mapping\n")
        self.assertEqual(url, "https://github.com/example/repo/pull/9")
        # the branch is on the remote with the file; the person's checkout is untouched
        on_branch = self.git(self.origin, "show", "mapping/usaid_scms-1:lrisk/etl/mappings/usaid_scms.json")
        self.assertEqual(on_branch, content)
        self.assertEqual(self.git(self.work, "branch", "--show-current").strip(), "my-feature")
        self.assertTrue((self.work / "notes.txt").exists())
        self.assertFalse(path.exists())
        self.assertEqual(len(self.git(self.work, "worktree", "list").splitlines()), 1)   # temp worktree removed
        self.assertEqual(self.git(self.work, "branch", "--list", "mapping/*"), "")       # and its local branch
        create = next(a for a, _ in self.approval.calls if a[:2] == ("pr", "create"))
        self.assertIn("--base", create)
        self.assertEqual(create[create.index("--base") + 1], "main")

        # not approved until merged
        path.write_text(content)
        ok, why = self.approval.is_approved(path)
        self.assertFalse(ok)
        self.assertIn("not on origin/main", why)

        # a reviewer merges on the remote
        self.git(self.seed, "fetch", "--quiet", "origin")
        self.git(self.seed, "merge", "--quiet", "--no-edit", "origin/mapping/usaid_scms-1")
        self.git(self.seed, "push", "--quiet", "origin", "HEAD:main")
        self.approval._fetched = False
        self.assertEqual(self.approval.is_approved(path), (True, "matches origin/main"))
        self.assertTrue(self.approval.approval_record(path).startswith("origin/main@"))

        # editing the approved file locally withdraws the approval
        path.write_text(content.replace("supply_history", "external_signals"))
        ok, why = self.approval.is_approved(path)
        self.assertFalse(ok)
        self.assertIn("differs", why)


class CommandLine(unittest.TestCase):
    def test_api_refusal_is_a_plain_message(self):
        from unittest import mock
        from lrisk import etl_cli
        err = RuntimeError('API error 400: {"type":"error","error":{"type":"invalid_request_error",'
                           '"message":"Your credit balance is too low to access the Anthropic API."}}')
        args = mock.Mock(source="usaid_scms", db=None, file=None, mapping=None, name=None, remap=False,
                         provider="anthropic", model="m", max_steps=3)
        with mock.patch.object(etl_cli, "ingest", side_effect=err), mock.patch.object(etl_cli, "Tracer"):
            with self.assertRaises(SystemExit) as e:
                etl_cli.ingest_command(args)
        msg = str(e.exception.code)
        self.assertIn("Your credit balance is too low", msg)
        self.assertNotIn('{"type"', msg)
        self.assertIn("nothing was loaded", msg)


class SourceCheck(unittest.TestCase):
    def test_only_fetchable_public_sources_pass(self):
        from lrisk.cli import main
        from lrisk.etl.sources import registry
        main(["sources", "--check", "usaid_scms"])                      # passes quietly
        for bad in ("local_csv", "usaid", "../../etc/passwd"):
            with self.assertRaises(SystemExit) as e:
                main(["sources", "--check", bad])
            self.assertIn("not an approved public source", str(e.exception.code))
        # every public source with a URL is accepted, so a new entry in sources.json needs nothing else
        for sid, s in registry().items():
            if s.get("public") and s.get("url"):
                main(["sources", "--check", sid])

    def test_workflows_read_sources_from_the_registry(self):
        wf = Path(__file__).parent.parent / ".github" / "workflows"
        for name in ("data-draft-mapping.yml", "data-load.yml"):
            text = (wf / name).read_text()
            self.assertIn("sources --check", text, name)
            self.assertNotIn("type: choice", text, f"{name} hard-codes the source list again")
