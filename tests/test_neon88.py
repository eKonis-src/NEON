"""NEON-88: changing the assignee of a claimed (in_progress) ticket needs force; takeovers are logged."""
from __future__ import annotations

import io
import json
import os
import sys
import threading
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402
from test_neon59 import HTTPCase  # noqa: E402

from neon import cli  # noqa: E402
from neon.store import Conflict, Invalid  # noqa: E402


class TestStore(StoreCase):
    def claimed(self, by="alice"):
        t = self.ticket()
        return self.store.claim_ticket(t["key"], {"assignee": by}, actor=by, caller=by)

    def test_other_caller_gets_conflict_and_nothing_changes(self):
        t = self.claimed()
        n = len(self.store.events(key=t["key"]))
        with self.assertRaises(Conflict) as cm:
            self.store.update_ticket(t["key"], {"assignee": "bob", "comment": "mine now"}, actor="bob", caller="bob")
        self.assertIn("claimed by alice", str(cm.exception))
        self.assertIn("force", str(cm.exception))
        after = self.store.get_ticket(t["key"])
        self.assertEqual((after["assignee"], after["version"]), ("alice", t["version"]))
        self.assertEqual(len(self.store.events(key=t["key"])), n)

    def test_clearing_the_assignee_is_a_takeover_too(self):
        t = self.claimed()
        with self.assertRaises(Conflict):
            self.store.update_ticket(t["key"], {"assignee": None}, actor="bob", caller="bob")

    def test_force_takes_over_and_logs_event(self):
        t = self.claimed()
        out = self.store.update_ticket(t["key"], {"assignee": "bob", "force": True}, actor="bob (via claude)",
                                       caller="bob")
        self.assertEqual((out["assignee"], out["status"]), ("bob", "in_progress"))
        evs = self.store.events(key=t["key"])
        took = [e for e in evs if e["kind"] == "claim_taken_over"]
        self.assertEqual(len(took), 1)
        self.assertEqual((took[0]["old_value"], took[0]["new_value"], took[0]["actor"], took[0]["field"]),
                         ("alice", "bob", "bob (via claude)", "assignee"))
        self.assertIn("from alice by bob", took[0]["body"])
        # the regular field change is still recorded
        self.assertTrue(any(e["kind"] == "ticket_updated" and e["field"] == "assignee" and e["new_value"] == "bob"
                            for e in evs))

    def test_holder_may_hand_off_without_force(self):
        t = self.claimed()
        out = self.store.update_ticket(t["key"], {"assignee": "bob"}, actor="alice", caller="alice")
        self.assertEqual(out["assignee"], "bob")
        self.assertFalse(any(e["kind"] == "claim_taken_over" for e in self.store.events(key=t["key"])))

    def test_caller_defaults_to_actor(self):
        t = self.claimed()
        self.assertEqual(self.store.update_ticket(t["key"], {"assignee": "x"}, actor="alice")["assignee"], "x")
        with self.assertRaises(Conflict):
            self.store.update_ticket(t["key"], {"assignee": "y"}, actor="alice")

    def test_other_fields_and_non_in_progress_are_unaffected(self):
        t = self.claimed()
        self.store.update_ticket(t["key"], {"urgency": "P1", "comment": "fyi"}, actor="bob", caller="bob")
        self.store.update_ticket(t["key"], {"status": "in_review"}, actor="alice", caller="alice")
        out = self.store.update_ticket(t["key"], {"assignee": "reviewer"}, actor="bob", caller="bob")
        self.assertEqual(out["assignee"], "reviewer")  # in_review: reassigning to a reviewer is normal
        open_t = self.ticket(assignee="alice")
        self.assertEqual(self.store.update_ticket(open_t["key"], {"assignee": "bob"}, caller="bob")["assignee"], "bob")

    def test_same_assignee_is_noop(self):
        t = self.claimed()
        self.assertEqual(self.store.update_ticket(t["key"], {"assignee": "alice", "title": "t2"},
                                                  caller="bob")["title"], "t2")

    def test_force_must_be_boolean(self):
        t = self.claimed()
        with self.assertRaises(Invalid):
            self.store.update_ticket(t["key"], {"assignee": "bob", "force": "yes"}, caller="bob")

    def test_claim_conflict_mentions_steal(self):
        t = self.claimed()
        with self.assertRaises(Conflict) as cm:
            self.store.claim_ticket(t["key"], {"assignee": "bob"}, caller="bob")
        self.assertIn("--steal", str(cm.exception))


class TestHTTP(HTTPCase):
    def setUp(self):
        super().setUp()
        self.alice = self.call("POST", "/api/v1/tokens", {"name": "alice"})[1]["token"]
        self.bob = self.call("POST", "/api/v1/tokens", {"name": "bob"})[1]["token"]

    def test_audit_repro(self):
        self.assertEqual(self.call("POST", f"/api/v1/tickets/{self.key}/claim", {}, token=self.alice)[0], 200)
        self.assertEqual(self.call("POST", f"/api/v1/tickets/{self.key}/claim", {}, token=self.bob)[0], 409)
        status, err, _ = self.call("PATCH", f"/api/v1/tickets/{self.key}", {"assignee": "bob"}, token=self.bob)
        self.assertEqual(status, 409)
        self.assertIn("claimed by alice", err["error"])
        self.assertEqual(self.call("GET", f"/api/v1/tickets/{self.key}")[1]["assignee"], "alice")
        status, t, _ = self.call("PATCH", f"/api/v1/tickets/{self.key}", {"assignee": "bob", "force": True},
                                 token=self.bob, actor="claude")
        self.assertEqual((status, t["assignee"]), (200, "bob"))
        took = [e for e in self.call("GET", f"/api/v1/tickets/{self.key}/events")[1]
                if e["kind"] == "claim_taken_over"]
        self.assertEqual([(e["actor"], e["old_value"], e["new_value"]) for e in took],
                         [("bob (via claude)", "alice", "bob")])

    def test_admin_also_needs_force(self):
        self.call("POST", f"/api/v1/tickets/{self.key}/claim", {}, token=self.alice)
        self.assertEqual(self.call("PATCH", f"/api/v1/tickets/{self.key}", {"assignee": "carol"})[0], 409)
        self.assertEqual(self.call("PATCH", f"/api/v1/tickets/{self.key}", {"assignee": "carol", "force": True})[0],
                         200)
        # the admin token acting as the holder (X-Neon-Actor) may hand off
        self.assertEqual(self.call("PATCH", f"/api/v1/tickets/{self.key}", {"assignee": "dave"}, actor="carol")[0],
                         200)

    def test_holder_hands_off_via_http(self):
        self.call("POST", f"/api/v1/tickets/{self.key}/claim", {}, token=self.alice)
        status, t, _ = self.call("PATCH", f"/api/v1/tickets/{self.key}", {"assignee": "bob"}, token=self.alice)
        self.assertEqual((status, t["assignee"]), (200, "bob"))

    def test_claim_and_update_race_exactly_one_wins(self):
        """alice claims while bob reassigns to himself (no force): one of them gets 409, never both 200."""
        for i in range(15):
            key = self.call("POST", "/api/v1/projects/app/tickets",
                            {"title": f"race {i}", "type": "bug", "urgency": "P2"})[1]["key"]
            barrier = threading.Barrier(2)
            res = {}

            def claim(key=key, barrier=barrier, res=res):
                barrier.wait()
                res["claim"] = self.call("POST", f"/api/v1/tickets/{key}/claim", {}, token=self.alice)[0]

            def update(key=key, barrier=barrier, res=res):
                barrier.wait()
                res["update"] = self.call("PATCH", f"/api/v1/tickets/{key}",
                                          {"assignee": "bob", "status": "in_progress"}, token=self.bob)[0]

            threads = [threading.Thread(target=claim), threading.Thread(target=update)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(30)
            self.assertEqual(sorted(res.values()), [200, 409], res)
            t = self.call("GET", f"/api/v1/tickets/{key}")[1]
            winner = "alice" if res["claim"] == 200 else "bob"
            self.assertEqual((t["status"], t["assignee"]), ("in_progress", winner))
            self.assertFalse(any(e["kind"] == "claim_taken_over"
                                 for e in self.call("GET", f"/api/v1/tickets/{key}/events")[1]))

    def test_concurrent_steals_are_serialised(self):
        self.call("POST", f"/api/v1/tickets/{self.key}/claim", {}, token=self.alice)
        barrier = threading.Barrier(8)
        results = []

        def steal(i):
            barrier.wait()
            results.append(self.call("PATCH", f"/api/v1/tickets/{self.key}",
                                     {"assignee": f"agent-{i}", "force": True}, actor=f"agent-{i}")[0])

        threads = [threading.Thread(target=steal, args=(i,)) for i in range(8)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(30)
        self.assertEqual(results, [200] * 8)
        took = [e for e in self.call("GET", f"/api/v1/tickets/{self.key}/events")[1] if e["kind"] == "claim_taken_over"]
        # each takeover names the holder it replaced: the chain is unbroken
        self.assertEqual((len(took), took[0]["old_value"]), (8, "alice"))
        for prev, nxt in zip(took, took[1:], strict=False):
            self.assertEqual(prev["new_value"], nxt["old_value"])


class TestCLI(HTTPCase):
    def neon(self, *argv, token="t0ken", actor="cli-agent"):
        out = io.StringIO()
        env = {"NEON_URL": self.url, "NEON_TOKEN": token, "NEON_PROJECT": "app", "NEON_ACTOR": actor,
               "NEON_CONFIG": os.path.join(self.tmp.name, "none.json")}
        with mock.patch.dict(os.environ, env), mock.patch.object(cli, "CONFIG_PATH", env["NEON_CONFIG"]), \
                redirect_stdout(out):
            cli.main(list(argv))
        return json.loads(out.getvalue())

    def test_steal(self):
        self.neon("ticket", "claim", self.key, actor="alice")
        with self.assertRaises(SystemExit) as cm:
            self.neon("ticket", "update", self.key, "--assignee", "bob", actor="bob")
        self.assertIn("409", str(cm.exception.code))
        self.assertIn("--steal", str(cm.exception.code))
        t = self.neon("ticket", "update", self.key, "--assignee", "bob", "--steal", actor="bob")
        self.assertEqual(t["assignee"], "bob")
        self.assertIn("claim_taken_over", [e["kind"] for e in self.neon("ticket", "history", self.key,
                                                                         "--format", "json")])


if __name__ == "__main__":
    unittest.main()
