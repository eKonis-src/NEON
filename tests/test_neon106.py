"""NEON-106: confidence calibration on reviewed tickets only (suggestion, never a change)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon105 import AI, HUMAN  # noqa: E402

from neon.store import Invalid, Store, wilson_interval  # noqa: E402


class CalibrateCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(os.path.join(self.tmp.name, "neon.db"))
        self.store.create_project({"slug": "app", "key_prefix": "APP", "version": "1.2.3", "brief": "b"})

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def make(self, conf, correct=True, review=True, audit=False, field="urgency"):
        self.store.update_project("app", {"settings": {"triage_audit_rate": 1 if audit else 0}})
        t = self.store.create_ticket("app", {"title": "t", "type": "bug", "urgency": "P2", "component": "auth",
                                             "target_release": "1.3.0", "confidence": conf,
                                             "ai_rationale": "r"}, actor=AI)
        if audit:  # the server drew it (rate 1 always draws among auto-applied tickets)
            self.assertTrue(t["audit_sample"])
        if review:
            upd = {"needs_review": False}
            if not correct:
                upd[field] = "P1" if field == "urgency" else "bug"
            self.store.update_ticket(t["key"], upd, actor=HUMAN)
        return t

    def cal(self, **kw):
        return self.store.triage_calibrate("app", **kw)


class TestCalibrate(CalibrateCase):
    def test_wilson(self):
        lo, hi = wilson_interval(9, 10)
        self.assertAlmostEqual(lo, 0.596, places=2)
        self.assertAlmostEqual(hi, 0.982, places=2)
        self.assertIsNone(wilson_interval(0, 0))

    def test_unreviewed_excluded(self):
        for _ in range(5):
            self.make(0.95)
        for _ in range(50):
            self.make(0.95, review=False)
        c = self.cal(min_samples=1)
        self.assertEqual((c["reviewed_tickets"], c["unreviewed_excluded"]), (5, 50))
        self.assertEqual(c["reviewed"]["any"]["by_confidence"]["0.9-1.0"]["reviewed"], 5)

    def test_suggests_lowest_threshold_meeting_target(self):
        for _ in range(10):
            self.make(0.55, correct=False)       # bad below 0.7
        for _ in range(10):
            self.make(0.75, correct=True)
        for _ in range(10):
            self.make(0.95, correct=True)
        s = self.cal(min_samples=20)["reviewed"]["any"]["suggestion"]
        self.assertEqual(s["auto_apply_min_confidence"], 0.6)  # first threshold excluding the 0.55 tickets
        self.assertEqual(s["reviewed"], 20)
        self.assertEqual(s["accuracy"], 1.0)
        self.assertEqual(len(s["ci95"]), 2)

    def test_minimum_sample_size(self):
        for _ in range(5):
            self.make(0.95)
        s = self.cal(min_samples=30)["reviewed"]["any"]["suggestion"]
        self.assertIsNone(s["auto_apply_min_confidence"])
        self.assertIn("not enough data", s["reason"])
        self.assertEqual(self.cal(min_samples=5)["reviewed"]["any"]["suggestion"]["auto_apply_min_confidence"], 0.0)

    def test_target_not_reached(self):
        for i in range(40):
            self.make(0.95, correct=i % 2 == 0)
        s = self.cal()["reviewed"]["any"]["suggestion"]
        self.assertIsNone(s["auto_apply_min_confidence"])
        self.assertIn("no threshold reaches", s["reason"])

    def test_conservative_uses_lower_bound(self):
        for _ in range(30):
            self.make(0.95)
        self.assertIsNotNone(self.cal()["reviewed"]["any"]["suggestion"]["auto_apply_min_confidence"])
        self.assertIsNone(self.cal(conservative=True)["reviewed"]["any"]["suggestion"]["auto_apply_min_confidence"])
        self.assertIsNotNone(self.cal(conservative=True, target=0.8)["reviewed"]["any"]["suggestion"]
                             ["auto_apply_min_confidence"])

    def test_audit_samples_reported_separately(self):
        for _ in range(10):
            self.make(0.95, correct=False)       # queued reviews: all wrong
        for _ in range(10):
            self.make(0.95, correct=True, audit=True)
        c = self.cal(min_samples=5, target=0.9)
        self.assertEqual(c["reviewed"]["any"]["reviewed"], 20)
        self.assertEqual(c["audit_sample"]["any"]["reviewed"], 10)
        self.assertEqual(c["audit_sample"]["any"]["suggestion"]["accuracy"], 1.0)
        self.assertIsNone(c["reviewed"]["any"]["suggestion"]["auto_apply_min_confidence"])

    def test_per_field(self):
        for _ in range(10):
            self.make(0.95, correct=False, field="urgency")
        for _ in range(10):
            self.make(0.95)
        c = self.cal(min_samples=10)["reviewed"]
        self.assertIsNone(c["urgency"]["suggestion"]["auto_apply_min_confidence"])
        self.assertEqual(c["type"]["suggestion"]["auto_apply_min_confidence"], 0.0)
        self.assertEqual(self.cal()["current_policy"]["urgency"], {"auto_apply_min_confidence": 0.6})

    def test_suggestion_only(self):
        for _ in range(30):
            self.make(0.95)
        before = self.store.get_project("app")["settings"]
        self.cal()
        self.assertEqual(self.store.get_project("app")["settings"], before)

    def test_invalid_params(self):
        for kw in ({"target": 0}, {"target": 1.5}, {"min_samples": 0}):
            with self.assertRaises(Invalid):
                self.cal(**kw)

    def test_empty(self):
        s = self.cal()["reviewed"]["any"]["suggestion"]
        self.assertIsNone(s["auto_apply_min_confidence"])


class TestDocs(unittest.TestCase):
    def test_documented(self):
        root = os.path.join(os.path.dirname(__file__), "..")
        with open(os.path.join(root, "docs", "DOCUMENTATION.md")) as f:
            self.assertIn("triage calibrate", f.read())


if __name__ == "__main__":
    unittest.main()
