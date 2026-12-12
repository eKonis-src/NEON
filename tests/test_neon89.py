"""NEON-89: unclaim, and the stale_in_progress attention kind."""
from __future__ import annotations

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon15 import AttentionCase  # noqa: E402
from test_neon59 import HTTPCase  # noqa: E402

from neon import cli  # noqa: E402
from neon.store import ATTENTION_KINDS, Conflict, Invalid  # noqa: E402


class TestUnclaimStore(AttentionCase):
    def claimed(self, by="alice", **kw):
        t = self.ticket(**kw)
        return self.store.claim_ticket(t["key"], {"assignee": by}, actor=by, caller=by)

    def test_holder_unclaims(self):
        t = self.claimed()
        out = self.store.unclaim_ticket(t["key"], {"comment": "crashed, half done"}, actor="alice", caller="alice")
        self.assertEqual((out["status"], out["assignee"]), ("open", None))
        self.assertEqual(out["comments"][-1]["body"], "crashed, half done")
        ev = [e for e in self.store.events(key=t["key"]) if e["kind"] == "claim_released"]
        self.assertEqual(len(ev), 1)
        self.assertEqual((ev[0]["old_value"], ev[0]["new_value"], ev[0]["body"]),
                         ("alice", None, "released by alice"))
        # claimable again by someone else
        self.assertEqual(self.store.claim_ticket(t["key"], {"assignee": "bob"}, caller="bob")["assignee"], "bob")

    def test_other_needs_force(self):
        t = self.claimed()
        n = len(self.store.events(key=t["key"]))
        with self.assertRaises(Conflict) as cm:
            self.store.unclaim_ticket(t["key"], {"comment": "x"}, actor="bob", caller="bob")
        self.assertIn("claimed by alice", str(cm.exception))
        after = self.store.get_ticket(t["key"])
        self.assertEqual((after["status"], after["assignee"], after["version"]), ("in_progress", "alice", t["version"]))
        self.assertEqual(len(self.store.events(key=t["key"])), n)
        out = self.store.unclaim_ticket(t["key"], {"force": True}, actor="bob", caller="bob")
        self.assertEqual((out["status"], out["assignee"]), ("open", None))
        ev = [e for e in self.store.events(key=t["key"]) if e["kind"] == "claim_released"][0]
        self.assertIn("forced; was held by alice", ev["body"])
        self.assertFalse(any(e["kind"] == "claim_taken_over" for e in self.store.events(key=t["key"])))

    def test_blocked_and_in_review_holders_can_release(self):
        for status in ("blocked", "in_review"):
            t = self.claimed()
            self.store.update_ticket(t["key"], {"status": status}, caller="alice")
            self.assertEqual(self.store.unclaim_ticket(t["key"], {}, caller="alice")["status"], "open")

    def test_conflicts(self):
        unassigned = self.ticket()
        with self.assertRaises(Conflict):
            self.store.unclaim_ticket(unassigned["key"], {}, caller="alice")
        t = self.claimed()
        self.store.update_ticket(t["key"], {"status": "done"}, caller="alice")
        with self.assertRaises(Conflict):
            self.store.unclaim_ticket(t["key"], {"force": True}, caller="alice")
        t = self.claimed()
        with self.assertRaises(Invalid):
            self.store.unclaim_ticket(t["key"], {"force": "yes"}, caller="bob")

    def test_expected_version(self):
        t = self.claimed()
        with self.assertRaises(Conflict):
            self.store.unclaim_ticket(t["key"], {"expected_version": t["version"] - 1}, caller="alice")
        self.assertEqual(self.store.unclaim_ticket(t["key"], {"expected_version": t["version"]},
                                                   caller="alice")["status"], "open")

    def test_stale_in_progress(self):
        self.assertIn("stale_in_progress", ATTENTION_KINDS)
        t = self.claimed(target_release="1.2.4")
        self.assertEqual(self.kinds_for(t["key"]), set())
        self.set_updated(t["key"], 9.5)
        item = next(i for i in self.items() if i["key"] == t["key"])
        self.assertEqual((item["kind"], item["detail"]),
                         ("stale_in_progress", "in progress (alice) with no update for 9 days"))
        self.assertEqual(self.store.summary("app")["attention_counts"]["stale_in_progress"], 1)
        self.assertEqual(self.kinds_for(t["key"], stale_days=10), set())
        # any update (a comment from the agent) resets it
        self.store.add_comment(t["key"], "still on it", actor="alice")
        self.assertEqual(self.kinds_for(t["key"]), set())
        # unassigned in_progress tickets are flagged too
        u = self.ticket(target_release="1.2.4", status="in_progress")
        self.set_updated(u["key"], 30)
        item = next(i for i in self.items() if i["key"] == u["key"])
        self.assertEqual(item["detail"], "in progress (no assignee) with no update for 30 days")


class TestUnclaimHTTP(HTTPCase):
    def setUp(self):
        super().setUp()
        self.alice = self.call("POST", "/api/v1/tokens", {"name": "alice"})[1]["token"]
        self.bob = self.call("POST", "/api/v1/tokens", {"name": "bob"})[1]["token"]
        self.call("POST", f"/api/v1/tickets/{self.key}/claim", {}, token=self.alice)

    def test_unclaim_endpoint(self):
        status, err, _ = self.call("POST", f"/api/v1/tickets/{self.key}/unclaim", {}, token=self.bob)
        self.assertEqual(status, 409)
        self.assertIn("claimed by alice", err["error"])
        self.assertEqual(self.call("POST", f"/api/v1/tickets/{self.key}/unclaim", {})[0], 409)  # admin too
        status, t, h = self.call("POST", f"/api/v1/tickets/{self.key}/unclaim", None, token=self.alice)
        self.assertEqual((status, t["status"], t["assignee"]), (200, "open", None))
        self.assertEqual(h["ETag"], f'"{t["version"]}"')
        self.assertEqual(self.call("POST", f"/api/v1/tickets/{self.key}/unclaim", {}, token=self.alice)[0], 409)

    def test_force_and_if_match(self):
        self.assertEqual(self.call("POST", f"/api/v1/tickets/{self.key}/unclaim", {"force": True},
                                   headers={"If-Match": '"1"'})[0], 412)
        status, t, _ = self.call("POST", f"/api/v1/tickets/{self.key}/unclaim", {"force": True, "comment": "stale"},
                                 token=self.bob)
        self.assertEqual((status, t["status"]), (200, "open"))
        ev = [e for e in self.call("GET", f"/api/v1/tickets/{self.key}/events")[1] if e["kind"] == "claim_released"]
        self.assertEqual([(e["actor"], e["old_value"]) for e in ev], [("bob (via tester)", "alice")])


class TestUnclaimCLI(HTTPCase):
    def neon(self, *argv, actor="cli-agent"):
        out = io.StringIO()
        env = {"NEON_URL": self.url, "NEON_TOKEN": "t0ken", "NEON_PROJECT": "app", "NEON_ACTOR": actor,
               "NEON_CONFIG": os.path.join(self.tmp.name, "none.json")}
        with mock.patch.dict(os.environ, env), mock.patch.object(cli, "CONFIG_PATH", env["NEON_CONFIG"]), \
                redirect_stdout(out):
            cli.main(list(argv))
        return json.loads(out.getvalue())

    def test_unclaim(self):
        self.neon("ticket", "claim", self.key, actor="alice")
        with self.assertRaises(SystemExit) as cm:
            self.neon("ticket", "unclaim", self.key, actor="bob")
        self.assertIn("409", str(cm.exception.code))
        t = self.neon("ticket", "unclaim", self.key, "--comment", "giving up", actor="alice")
        self.assertEqual((t["status"], t["assignee"], t["comments"][-1]["body"]), ("open", None, "giving up"))
        self.neon("ticket", "claim", self.key, actor="alice")
        t = self.neon("ticket", "unclaim", self.key, "--force", actor="bob")
        self.assertEqual(t["status"], "open")


if __name__ == "__main__":
    unittest.main()
