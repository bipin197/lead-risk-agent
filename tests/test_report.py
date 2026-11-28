"""The static report page: built from the rules only, safe to publish, readable without JavaScript."""
import re
import tempfile
import unittest
from pathlib import Path

from lrisk.core.db import connect
from lrisk.data.generate_piping import generate
from lrisk.report import build, plain_reasons


class Report(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        cls.db = str(d / "r.db")
        cls.gt = generate(cls.db, d)
        with connect(cls.db) as c:
            c.executemany("INSERT INTO external_signals(series_id, period, value) VALUES (?,?,?)",
                          [("GSCPI", f"2026-{m:02d}-01", -0.5 + m * 0.2) for m in range(1, 12)]
                          + [("PCU332919332919", f"2026-{m:02d}-01", 400.0 + m) for m in range(1, 12)])
            # a hostile description must come out as text, never as markup
            c.execute("UPDATE items SET description = description || ' <script>alert(1)</script>' "
                      "WHERE item_id = (SELECT item_id FROM demands WHERE demand_id='D-0107')")
        cls.html = build(cls.db, d / "site").read_text()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_lists_exactly_the_at_risk_items(self):
        shown = set(re.findall(r"(D-\d{4}) ·", self.html))
        expected = {c["demand_id"] for c in self.gt["cases"] if c["flag"]}
        self.assertEqual(shown, expected)

    def test_plain_reasons_and_options(self):
        self.assertIn("Valvex Industries&#x27;s promised date", self.html)       # names, not codes
        self.assertIn("ran up to", self.html)
        self.assertIn("if ordered today", self.html)                          # unordered: when it would come
        self.assertIn("FIT-0016", self.html)                                  # the stock substitute
        self.assertIn("NEEDS ENGINEERING APPROVAL", self.html)               # with the pack's caveat
        self.assertIn("rule-based, not reviewed", self.html)
        self.assertNotIn("float (&lt;", self.html)                            # no tool-speak in the page

    def test_charts_are_drawn_without_javascript(self):
        self.assertEqual(self.html.count('<svg viewBox="0 0 520 200"'), 2)
        self.assertEqual(self.html.count('class="area"'), 1)                 # signed GSCPI gets a zero line, no wash
        self.assertIn('class="zero"', self.html)

    def test_untrusted_text_is_escaped(self):
        self.assertNotIn("<script>alert(1)</script>", self.html)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", self.html)
        self.assertNotIn("</script><", self.html.split('id="chart-data">')[1].split("</script>")[0])

    def test_reason_wording(self):
        it = {"need_by": "2027-02-01", "qty": 10, "uom": "ea", "risk_reasons": ["x"]}
        detail = {"supplies": [{"supply_id": "PO-1", "supplier_id": "S9", "supplier_eta": None,
                                "promised_date": "2027-02-11",
                                "forecast": {"eta_forecast": "2027-02-11", "stats": {}}}], "uncovered_qty": 0}
        reasons, eta = plain_reasons(it, detail, 14, {"S9": "Acme"})
        self.assertEqual(reasons, ["Acme's promised date, 11 Feb 2027, is already 10 days after it is needed."])
        self.assertEqual(eta, "11 Feb 2027")


if __name__ == "__main__":
    unittest.main()
