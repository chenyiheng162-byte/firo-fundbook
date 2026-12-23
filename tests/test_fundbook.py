import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import fundbook as fb  # noqa: E402
import render  # noqa: E402

PAGE = (HERE / "fixtures" / "proposal.html").read_text()
FUND_TX = "61306a14ed912e2602f94baaa9d46daa9603d9d2b9e23d83235ba1c372f0f266"
PAY_TX = "b79899de4fb006537732cfe301c59722d0b3bbd5fbce8dd166c08658f353442b"


def thread(name):
    return json.loads((HERE / "fixtures" / f"thread_{name}.json").read_text())


def sample(**over):
    events, txs = fb.parse_proposal_page(PAGE)
    p = {"slug": "explorer-x", "title": "Explorer <b>", "author": "a&b", "category": "Miscellaneous",
         "status": "Completed", "target": "333", "created": "2026-09-06", "updated": "u", "topic": "4368",
         "events": events, "txs": txs, "votes": None, "settled": True}
    p.update(over)
    return {"generated": "2026-01-01 00:00 UTC", "history": [], "proposals": [p],
            "fund": {"address": fb.FUND, "balance": "10", "tip": 486222, "start_block": 486221, "per_block": "0.625"},
            "transactions": {FUND_TX: {"source": "fund", "time": 1, "height": 1375270, "out": "333", "payers": [fb.FUND]},
                             PAY_TX: {"source": "other", "time": 2, "height": 1376623, "out": "333", "payers": []}}}


class Parsing(unittest.TestCase):
    def test_real_proposal_page(self):
        events, txs = fb.parse_proposal_page(PAGE)
        self.assertEqual(events[0], {"what": "Proposal created", "at": "2026-09-06 10:05"})
        self.assertEqual(len(events), 7)
        self.assertEqual([(t["dir"], t["amount"]) for t in txs], [("out", "333.0"), ("in", "333.0")])
        self.assertEqual(txs[0]["txids"], [PAY_TX])
        self.assertEqual(txs[0]["date"], "2026-09-13 22:12")
        self.assertEqual(txs[1]["height"], 1375270)

    def test_page_without_transactions(self):
        self.assertEqual(fb.parse_proposal_page("<html></html>"), ([], []))

    def test_denied_vote(self):
        v = fb.parse_votes(thread("denied"))
        self.assertEqual(v["result"], "denied")
        self.assertEqual(v["yes"], ["ddadybayo", "rottenero"])
        self.assertEqual(v["no"], ["firofan", "nrsimha", "thorfried", "vaselexa"])
        self.assertEqual(v["waiting"], ["jagmot"])

    def test_passed_vote(self):
        v = fb.parse_votes(thread("passed"))
        self.assertEqual((v["result"], len(v["yes"]), v["no"], v["waiting"]), ("passed", 6, ["nrsimha"], []))

    def test_no_vote(self):
        self.assertIsNone(fb.parse_votes([{"cooked": "<p>I like it</p>", "created_at": "2026-01-01", "post_number": 1}]))


class Sources(unittest.TestCase):
    def tx(self, *addrs):
        return {"vin": [{"addr": a} for a in addrs]}

    def test_classes(self):
        other = "a5j3FzhabbTzTPLRyUQQbVJ8JaK7J9CXVv"
        self.assertEqual(fb.classify_source(self.tx(fb.FUND, fb.FUND)), "fund")
        self.assertEqual(fb.classify_source(self.tx(fb.FUND, other)), "mixed")
        self.assertEqual(fb.classify_source(self.tx(other)), "other")
        self.assertEqual(fb.classify_source(self.tx("Sparkspend")), "private")
        self.assertEqual(fb.classify_source({"vin": [{}]}), "private")


    def test_transfer_into_the_fund(self):
        vout = [{"scriptPubKey": {"addresses": [fb.FUND]}}, {"scriptPubKey": {}}]
        self.assertTrue(fb.pays_fund({"vin": [{"addr": "a" * 34}], "vout": vout}))
        self.assertFalse(fb.pays_fund({"vin": [{"addr": fb.FUND}], "vout": vout}))  # change
        led = sample()
        led["transactions"][PAY_TX]["to_fund"] = True
        s = fb.summary(led)
        self.assertEqual((s["paid"], s["to_fund"]), (0, 333))


class Reopened(unittest.TestCase):
    def test_denied_then_funded(self):
        votes = {"yes": ["a"], "no": ["b", "c"], "waiting": [], "result": "denied", "date": "2026-09-10", "post": 3}
        p = sample(votes=votes)["proposals"][0]
        self.assertEqual(fb.overruled(p), "2026-09-11")
        self.assertIn("then opened for funding on 2026-09-11", render.vote_text(p))
        p["votes"] = dict(votes, date="2026-09-20")
        self.assertIsNone(fb.overruled(p))
        self.assertEqual(render.vote_text(p), "1 yes, 2 no (denied)")


class Figures(unittest.TestCase):
    def test_block_income(self):
        self.assertEqual(fb.block_income(486220), 0)
        self.assertEqual(fb.block_income(486221), Decimal("0.625"))
        self.assertEqual(fb.block_income(fb.SUBSIDY_ENDS + 5), fb.block_income(fb.SUBSIDY_ENDS - 1))

    def test_summary(self):
        s = fb.summary(sample())
        self.assertEqual((s["paid"], s["payments"], s["by_source"]), (Decimal(333), 1, {"fund": Decimal(333)}))
        self.assertEqual(dict(s["by_year"]), {"2026": Decimal(333)})

    def test_check(self):
        self.assertEqual(fb.check(sample()), [])
        led = sample()
        del led["transactions"][PAY_TX]
        self.assertEqual(len(fb.check(led)), 1)
        led = sample()
        led["proposals"][0]["txs"][0]["amount"] = "400"
        self.assertIn("paid 400", fb.check(led)[0])
        led = sample()
        led["proposals"].append(dict(led["proposals"][0], slug="copy"))
        self.assertEqual(len(fb.check(led)), 2)

    def test_form_tests_are_dropped(self):
        def p(title, target, status="idea"):
            return {"headline": title, "funds_target": target, "status": status}
        self.assertTrue(fb.looks_like_test(p("burner2ma owned proposal", 2.0)))
        self.assertTrue(fb.looks_like_test(p("zz audit placeholder 1", 50)))
        self.assertFalse(fb.looks_like_test(p("sparkwatch", 600)))
        self.assertFalse(fb.looks_like_test(p("ZZ NoImg3", 3200, "Completed")))


class Site(unittest.TestCase):
    def test_build(self):
        with tempfile.TemporaryDirectory() as d:
            render.build(sample(), d)
            pages = {f: (Path(d) / f).read_text() for f, _ in render.PAGES}
            for text in pages.values():
                self.assertNotIn("<script", text)
                self.assertNotIn("Explorer <b>", text)
            self.assertIn("Explorer &lt;b&gt;", pages["payments.html"])
            self.assertIn(PAY_TX, pages["payments.html"])
            self.assertIn('id="explorer-x"', pages["proposals.html"])
            self.assertIn("333", (Path(d) / "payments.csv").read_text())

    def test_csv_formula(self):
        self.assertEqual(render.csv_safe("=1+1"), "'=1+1")
        self.assertEqual(render.csv_safe("Explorer"), "Explorer")


if __name__ == "__main__":
    unittest.main()
