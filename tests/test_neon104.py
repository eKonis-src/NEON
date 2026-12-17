"""NEON-104: triage accuracy is measured on reviewed tickets only; never-reviewed is not 'correct'."""
from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon24 import AI, TriageCase  # noqa: E402


class TestReviewSplit(TriageCase):
    def test_unreviewed_ticket_is_not_correct(self):
        self.triaged()
        s = self.store.triage_stats("app")
        self.assertEqual((s["tickets"], s["reviewed"], s["unreviewed"], s["review_coverage"]), (1, 0, 1, 0.0))
        self.assertIsNone(s["accuracy"])
        self.assertEqual(s["fully_correct"], 0)
        self.assertIsNone(s["fields"]["urgency"]["accuracy"])
        self.assertEqual(s["uncorrected_rate"], 1.0)  # the old, misleading number, kept for compatibility
        b = s["by_confidence"]["0.7-0.9"]
        self.assertEqual((b["reviewed"], b["unreviewed"], b["review_coverage"], b["accuracy"]), (0, 1, 0.0, None))

    def test_confirmed_ticket_is_correct(self):
        t = self.triaged(needs_review=True)["key"]
        self.store.update_ticket(t, {"needs_review": False}, actor="alice (via cli:alice)")
        s = self.store.triage_stats("app")
        self.assertEqual((s["reviewed"], s["unreviewed"], s["review_coverage"], s["accuracy"]), (1, 0, 1.0, 1.0))
        self.assertEqual(s["by_type"]["bug"]["accuracy"], 1.0)
        self.assertEqual(s["fields"]["urgency"], {"corrected": 0, "accuracy": 1.0})

    def test_corrected_ticket_is_wrong(self):
        t = self.triaged()["key"]
        self.store.update_ticket(t, {"urgency": "P0"}, actor="alice (via cli:alice)")
        s = self.store.triage_stats("app")
        self.assertEqual((s["reviewed"], s["accuracy"], s["fully_correct"]), (1, 0.0, 0))
        self.assertEqual(s["by_confidence"]["0.7-0.9"]["accuracy"], 0.0)

    def test_mixed_coverage_and_buckets(self):
        ok = self.triaged(needs_review=True, confidence=0.3)["key"]
        bad = self.triaged(confidence=0.95)["key"]
        self.triaged(confidence=0.95)  # auto-applied, never reviewed
        self.triaged(confidence=0.95)
        self.store.update_ticket(ok, {"needs_review": False}, actor="alice (via cli:alice)")
        self.store.update_ticket(bad, {"type": "feature"}, actor="alice (via cli:alice)")
        s = self.store.triage_stats("app")
        self.assertEqual((s["tickets"], s["reviewed"], s["unreviewed"], s["review_coverage"], s["accuracy"]),
                         (4, 2, 2, 0.5, 0.5))
        hi = s["by_confidence"]["0.9-1.0"]
        self.assertEqual((hi["tickets"], hi["reviewed"], hi["unreviewed"], hi["review_coverage"], hi["accuracy"]),
                         (3, 1, 2, 0.333, 0.0))
        self.assertEqual(s["by_confidence"]["0.0-0.5"]["accuracy"], 1.0)
        self.assertEqual(s["by_type"]["bug"]["unreviewed"], 2)

    def test_unrelated_edits_and_ai_clearing_are_not_reviews(self):
        t = self.triaged(needs_review=True)["key"]
        self.store.update_ticket(t, {"status": "in_progress", "assignee": "bob"}, actor="bob (via cli:bob)")
        self.assertEqual(self.store.triage_stats("app")["reviewed"], 0)
        self.store.update_ticket(t, {"needs_review": False}, actor=AI)  # the triaging agent itself
        self.assertEqual(self.store.triage_stats("app")["reviewed"], 0)

    def test_correction_back_to_ai_value_counts_as_reviewed_and_correct(self):
        t = self.triaged()["key"]
        self.store.update_ticket(t, {"urgency": "P0"}, actor="alice (via cli:alice)")
        self.store.update_ticket(t, {"urgency": "P2"}, actor="alice (via cli:alice)")
        s = self.store.triage_stats("app")
        self.assertEqual((s["reviewed"], s["accuracy"]), (1, 1.0))

    def test_empty(self):
        s = self.store.triage_stats("app")
        self.assertEqual((s["tickets"], s["reviewed"], s["unreviewed"], s["review_coverage"], s["accuracy"]),
                         (0, 0, 0, None, None))


if __name__ == "__main__":
    unittest.main()
