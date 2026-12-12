"""NEON-34: marking a duplicate moves its reports and reporters onto the surviving ticket (and back)."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402

from neon.config import Config  # noqa: E402
from neon.server import make_server  # noqa: E402


class TestMergeReports(StoreCase):
    def setUp(self):
        super().setUp()
        self.x = self.ticket(title="Login fails", reporter="alice", raw_feedback="cannot log in")["key"]
        self.d = self.ticket(title="Sign-in broken", reporter="bob", source="email",
                             raw_feedback="sign in is broken for me")["key"]
        self.store.add_report(self.d, {"feedback": "same here", "reporter": "carol", "source": "slack"})
        self.store.add_report(self.x, {"feedback": "me too", "reporter": "dave"})

    def count(self, key):
        return self.store.get_ticket(key)["report_count"]

    def test_marking_duplicate_moves_reports_and_reporters(self):
        self.assertEqual((self.count(self.x), self.count(self.d)), (2, 2))
        self.store.update_ticket(self.d, {"status": "duplicate", "duplicate_of": self.x}, actor="eve")
        x = self.store.get_ticket(self.x)
        self.assertEqual(x["report_count"], 4)  # own + dave + bob's ticket + carol's report on it
        self.assertEqual(len(x["reports"]), x["report_count"] - 1)
        by_feedback = {r["feedback"]: r for r in x["reports"]}
        self.assertNotIn("merged_from", by_feedback["me too"])
        self.assertEqual(by_feedback["same here"]["merged_from"], self.d)
        original = by_feedback["sign in is broken for me"]
        self.assertEqual((original["merged_from"], original["original"], original["reporter"], original["source"],
                          original["actor"]), (self.d, True, "bob", "email", "test"))
        self.assertEqual(x["affected_reporters"], ["alice", "bob", "carol", "dave"])
        ev = [e for e in self.store.events(key=self.x) if e["field"] == "report_count"]
        self.assertEqual([(e["old_value"], e["new_value"], e["actor"]) for e in ev], [("2", "4", "eve")])
        self.assertIn(f"{self.d} merged as a duplicate", ev[0]["body"])
        # the duplicate keeps its own count and reports (history is never rewritten)
        d = self.store.get_ticket(self.d)
        self.assertEqual((d["report_count"], len(d["reports"])), (2, 1))

    def test_most_reported_and_sort_follow_the_merge(self):
        other = self.ticket(title="Other")["key"]
        for _ in range(2):
            self.store.add_report(other, {"feedback": "x"})
        self.assertEqual(self.store.list_tickets("app", {"sort": "reports"})[0]["key"], other)
        self.store.update_ticket(self.d, {"status": "duplicate", "duplicate_of": self.x})
        self.assertEqual(self.store.list_tickets("app", {"sort": "reports"})[0]["key"], self.x)
        top = self.store.summary("app")["most_reported"]
        self.assertEqual([(t["key"], t["report_count"]) for t in top], [(self.x, 4), (other, 3)])

    def test_create_as_duplicate_counts_as_a_report(self):
        t = self.ticket(title="Login again", status="duplicate", duplicate_of=self.x, reporter="frank")
        x = self.store.get_ticket(self.x)
        self.assertEqual(x["report_count"], 3)
        self.assertIn("frank", x["affected_reporters"])
        self.assertEqual([r["merged_from"] for r in x["reports"] if r.get("original")], [t["key"]])

    def test_reopening_reverts_the_merge(self):
        before = self.store.get_ticket(self.x)
        self.store.update_ticket(self.d, {"status": "duplicate", "duplicate_of": self.x})
        self.store.update_ticket(self.d, {"status": "open", "duplicate_of": None}, actor="eve")
        x = self.store.get_ticket(self.x)
        self.assertEqual((x["report_count"], x["reports"], x["affected_reporters"]),
                         (before["report_count"], before["reports"], before["affected_reporters"]))
        ev = [e for e in self.store.events(key=self.x) if e["field"] == "report_count"]
        self.assertEqual([(e["old_value"], e["new_value"]) for e in ev], [("2", "4"), ("4", "2")])
        self.assertIn("no longer a duplicate", ev[-1]["body"])
        self.assertEqual(self.count(self.d), 2)

    def test_reopen_keeping_duplicate_of_also_reverts(self):
        self.store.update_ticket(self.d, {"status": "duplicate", "duplicate_of": self.x})
        self.store.update_ticket(self.d, {"status": "open"})  # duplicate_of stays set, but not closed
        self.assertEqual(self.count(self.x), 2)

    def test_retargeting_moves_reports_to_the_new_target(self):
        y = self.ticket(title="Auth outage")["key"]
        self.store.update_ticket(self.d, {"status": "duplicate", "duplicate_of": self.x})
        self.store.update_ticket(self.d, {"duplicate_of": y})
        self.assertEqual((self.count(self.x), self.count(y)), (2, 3))
        self.assertEqual({r.get("merged_from") for r in self.store.get_ticket(y)["reports"]}, {self.d})

    def test_chains_count_at_every_level_and_revert_cleanly(self):
        c = self.ticket(title="Root cause")["key"]
        self.store.update_ticket(self.d, {"status": "duplicate", "duplicate_of": self.x})   # x: 4
        self.store.update_ticket(self.x, {"status": "duplicate", "duplicate_of": c})        # c: 1 + 4
        self.assertEqual(self.count(c), 5)
        root = self.store.get_ticket(c)
        self.assertEqual(len(root["reports"]), 4)
        self.assertEqual(root["affected_reporters"], ["alice", "bob", "carol", "dave"])
        # a new duplicate of the middle ticket counts on both
        self.ticket(title="Third", status="duplicate", duplicate_of=self.x)
        self.assertEqual((self.count(self.x), self.count(c)), (5, 6))
        # un-duplicating the leaf takes its reports off the whole chain
        self.store.update_ticket(self.d, {"status": "open"})
        self.assertEqual((self.count(self.x), self.count(c), self.count(self.d)), (3, 4, 2))
        self.store.update_ticket(self.x, {"status": "open"})
        self.assertEqual(self.count(c), 1)

    def test_report_on_a_closed_duplicate_counts_on_the_canonical_ticket(self):
        self.store.update_ticket(self.d, {"status": "duplicate", "duplicate_of": self.x})
        out = self.store.add_report(self.d, {"feedback": "still broken", "reporter": "gina"})
        self.assertEqual(out["report_count"], 3)
        self.assertEqual(len(out["warnings"]), 1)
        self.assertIn(f"counts towards {self.x}", out["warnings"][0])
        x = self.store.get_ticket(self.x)
        self.assertEqual(x["report_count"], 5)
        self.assertIn("gina", x["affected_reporters"])
        self.assertEqual(self.store.add_report(self.x, {"feedback": "x"})["warnings"], [])

    def test_link_then_close_as_duplicate(self):
        self.store.add_link(self.d, {"to": self.x, "kind": "duplicate_of"})
        self.assertEqual(self.count(self.x), 2)  # only linked, still open: not merged
        self.store.update_ticket(self.d, {"status": "duplicate"})
        self.assertEqual(self.count(self.x), 4)

    def test_other_closed_statuses_do_not_merge(self):
        self.store.add_link(self.d, {"to": self.x, "kind": "duplicate_of"})
        self.store.update_ticket(self.d, {"status": "wontfix"})
        self.assertEqual(self.count(self.x), 2)


class TestMergeHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(cls.tmp.name, "neon.db"),
                         token="t0ken", backup_dir=os.path.join(cls.tmp.name, "bk"),
                         backup_max_age_hours=13, min_free_mb=1, max_body_bytes=65536)
        cls.httpd = make_server(cls.cfg)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Content-Type", "application/json")
        req.add_header("Authorization", "Bearer t0ken")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_patch_duplicate_and_revert(self):
        self.call("POST", "/api/v1/projects", {"slug": "dup", "key_prefix": "DUP"})
        for title, reporter in (("Crash", "ann"), ("Crash again", "ben")):
            self.call("POST", "/api/v1/projects/dup/tickets",
                      {"title": title, "type": "bug", "urgency": "P2", "reporter": reporter})
        self.call("POST", "/api/v1/tickets/DUP-2/reports", {"feedback": "+1", "reporter": "cat"})
        status, _ = self.call("PATCH", "/api/v1/tickets/DUP-2", {"status": "duplicate", "duplicate_of": "dup-1"})
        self.assertEqual(status, 200)
        _, t = self.call("GET", "/api/v1/tickets/DUP-1")
        self.assertEqual((t["report_count"], t["affected_reporters"]), (3, ["ann", "ben", "cat"]))
        status, out = self.call("POST", "/api/v1/tickets/DUP-2/reports", {"feedback": "+1 again"})
        self.assertEqual((status, len(out["warnings"])), (201, 1))
        self.call("PATCH", "/api/v1/tickets/DUP-2", {"status": "open", "duplicate_of": None})
        _, t = self.call("GET", "/api/v1/tickets/DUP-1")
        self.assertEqual((t["report_count"], t["affected_reporters"], t["reports"]), (1, ["ann"], []))


if __name__ == "__main__":
    unittest.main()
