"""NEON-105: random audit sample of auto-applied AI triage, reported separately in triage stats."""
from __future__ import annotations

import os
import random
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import NoAudit  # noqa: E402

from neon.store import Invalid, Store  # noqa: E402

AI = "ubuntu (via claude)"
HUMAN = "alice (via cli:alice)"


class Fixed:
    def __init__(self, *values):
        self.values = list(values)

    def random(self):
        return self.values.pop(0)


class AuditCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "neon.db")
        self.store = Store(self.path, rng=NoAudit())
        self.store.create_project({"slug": "app", "key_prefix": "APP", "version": "1.2.3", "brief": "b"})

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def settings(self, **s):
        self.store.update_project("app", {"settings": s})

    def triaged(self, **kw):
        payload = {"title": "Login fails", "type": "bug", "urgency": "P2", "component": "auth",
                   "target_release": "1.3.0", "confidence": 0.9, "ai_rationale": "because", **kw}
        return self.store.create_ticket("app", payload, actor=AI)


class TestSetting(AuditCase):
    def test_default_and_validation(self):
        self.assertEqual(self.store.get_project("app")["settings"]["triage_audit_rate"], 0.1)
        for bad in (-0.1, 1.5, "half", True, [0.5]):
            with self.assertRaises(Invalid, msg=repr(bad)):
                self.settings(triage_audit_rate=bad)
        self.settings(triage_audit_rate=0.25)
        self.assertEqual(self.store.get_project("app")["settings"]["triage_audit_rate"], 0.25)
        self.settings(triage_audit_rate=None)  # reset
        self.assertEqual(self.store.get_project("app")["settings"]["triage_audit_rate"], 0.1)

    def test_zero_disables(self):
        self.settings(triage_audit_rate=0)
        self.store.rng = Fixed()  # must not even be drawn
        t = self.triaged()
        self.assertFalse(t["needs_review"])
        self.assertFalse(t["audit_sample"])

    def test_documented(self):
        doc = open(os.path.join(os.path.dirname(__file__), "..", "docs", "DOCUMENTATION.md")).read()
        self.assertIn("triage_audit_rate", doc)


class TestSampling(AuditCase):
    def test_sampled_ticket_is_queued_and_marked(self):
        self.settings(triage_audit_rate=0.5)
        self.store.rng = Fixed(0.1, 0.9)
        a, b = self.triaged(), self.triaged()
        self.assertTrue(a["needs_review"] and a["audit_sample"])
        self.assertEqual(a["review_reasons"], ["audit sample"])
        self.assertFalse(b["needs_review"] or b["audit_sample"])
        self.assertEqual(b["review_reasons"], [])
        ev = [e for e in self.store.events(key=a["key"]) if e["kind"] == "review_requested"]
        self.assertEqual(len(ev), 1)
        self.assertIn("audit sample", ev[0]["body"])
        self.assertTrue(self.store.get_ticket(a["key"])["ai_triage"]["audit_sample"])

    def test_seeded_rng_is_reproducible(self):
        self.settings(triage_audit_rate=0.3)
        picks = []
        for seed in (7, 7):
            self.store.rng = random.Random(seed)
            picks.append([self.triaged(title=f"t{i}")["audit_sample"] for i in range(20)])
        self.assertEqual(picks[0], picks[1])
        self.assertTrue(any(picks[0]) and not all(picks[0]))

    def test_not_sampled_when_other_paths_apply(self):
        self.settings(triage_audit_rate=1)
        low = self.triaged(confidence=0.1)  # already queued by policy, not an unbiased sample
        self.assertTrue(low["needs_review"])
        self.assertFalse(low["audit_sample"])
        self.assertNotIn("audit sample", low["review_reasons"])
        manual = self.store.create_ticket("app", {"title": "x", "type": "bug", "urgency": "P2"}, actor=HUMAN)
        self.assertFalse(manual["needs_review"] or manual["audit_sample"])
        explicit = self.triaged(needs_review=False)
        self.assertFalse(explicit["needs_review"] or explicit["audit_sample"])

    def test_payload_cannot_choose_the_sample(self):
        self.settings(triage_audit_rate=0)
        with self.assertRaises(Invalid):
            self.triaged(audit_sample=True)

    def test_listed_and_in_attention(self):
        self.settings(triage_audit_rate=1)
        t = self.triaged()
        rows = self.store.list_tickets("app", {"needs_review": "true"})
        self.assertEqual([r["key"] for r in rows], [t["key"]])
        self.assertTrue(rows[0]["audit_sample"])
        items = [i for i in self.store.summary("app")["attention"] if i["kind"] == "needs_review"]
        self.assertEqual(len(items), 1)
        self.assertIn("audit sample", items[0]["detail"])


class TestStats(AuditCase):
    def test_audit_accuracy_reported_separately(self):
        self.settings(triage_audit_rate=1)
        good, bad = self.triaged(title="a")["key"], self.triaged(title="b")["key"]
        self.triaged(title="c")  # audit sample nobody reviewed yet
        self.settings(triage_audit_rate=0)
        biased = self.triaged(title="d", confidence=0.1)["key"]
        self.store.update_ticket(good, {"needs_review": False}, actor=HUMAN)
        self.store.update_ticket(bad, {"needs_review": False, "urgency": "P0"}, actor=HUMAN)
        self.store.update_ticket(biased, {"needs_review": False}, actor=HUMAN)
        s = self.store.triage_stats("app")
        a = s["audit_sample"]
        self.assertEqual((a["tickets"], a["reviewed"], a["unreviewed"], a["accuracy"]), (3, 2, 1, 0.5))
        self.assertEqual(a["fields"]["urgency"]["corrected"], 1)
        self.assertEqual((s["tickets"], s["reviewed"], s["accuracy"]), (4, 3, 0.667))

    def test_no_audit_samples(self):
        self.triaged()
        a = self.store.triage_stats("app")["audit_sample"]
        self.assertEqual((a["tickets"], a["reviewed"], a["accuracy"]), (0, 0, None))


class TestConfirmingAlreadyClear(AuditCase):
    def test_confirm_on_unqueued_ticket_is_a_review(self):
        t = self.triaged()["key"]  # auto-applied, needs_review already false
        self.assertEqual(self.store.triage_stats("app")["reviewed"], 0)
        self.store.update_ticket(t, {"needs_review": False}, actor=HUMAN)
        s = self.store.triage_stats("app")
        self.assertEqual((s["reviewed"], s["accuracy"]), (1, 1.0))
        self.assertEqual([e["kind"] for e in self.store.events(key=t) if e["kind"] == "triage_confirmed"],
                         ["triage_confirmed"])

    def test_triaging_agent_confirming_itself_is_not_a_review(self):
        t = self.triaged()["key"]
        self.store.update_ticket(t, {"needs_review": False}, actor=AI)
        self.assertEqual(self.store.triage_stats("app")["reviewed"], 0)

    def test_hand_made_ticket_records_nothing(self):
        t = self.store.create_ticket("app", {"title": "x", "type": "bug", "urgency": "P2"}, actor=HUMAN)["key"]
        self.store.update_ticket(t, {"needs_review": False, "comment": "ok"}, actor=HUMAN)
        self.assertEqual([e for e in self.store.events(key=t) if e["kind"] == "triage_confirmed"], [])


if __name__ == "__main__":
    unittest.main()
