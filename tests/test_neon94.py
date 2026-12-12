"""NEON-94: cross-project tickets and events, `assignee=me|none`, `neon mine`."""
from __future__ import annotations

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402
from test_neon59 import HTTPCase  # noqa: E402

from neon import cli, table  # noqa: E402
from neon.store import Invalid  # noqa: E402


class TestStore(StoreCase):
    def setUp(self):
        super().setUp()
        self.store.create_project({"slug": "web", "key_prefix": "WEB"})
        self.a = self.ticket(urgency="P2", assignee="alice")
        self.b = self.store.create_ticket("web", {"title": "web thing", "type": "bug", "urgency": "P0",
                                                  "assignee": "alice"}, actor="test")
        self.c = self.store.create_ticket("web", {"title": "unowned", "type": "bug", "urgency": "P1"}, actor="test")

    def test_all_projects_with_filters_and_slug(self):
        out = self.store.list_tickets(None, {"assignee": "alice", "sort": "urgency"})
        self.assertEqual([(t["key"], t["project"]) for t in out], [(self.b["key"], "web"), (self.a["key"], "app")])
        out = self.store.list_tickets(None, {"assignee": "alice", "project": "app"})
        self.assertEqual([t["key"] for t in out], [self.a["key"]])
        self.assertEqual(len(self.store.list_tickets(None, {})), 3)
        self.assertEqual(len(self.store.list_tickets(None, {"q": "unowned"})), 1)

    def test_assignee_none(self):
        self.assertEqual([t["key"] for t in self.store.list_tickets(None, {"assignee": "none"})], [self.c["key"]])
        self.store.update_ticket(self.c["key"], {"assignee": ""})
        self.assertEqual(len(self.store.list_tickets("web", {"assignee": "none"})), 1)
        both = self.store.list_tickets("web", {"assignee": "none,alice"})
        self.assertEqual(len(both), 2)
        self.assertEqual(self.store.ticket_stats("web", {"assignee": "none"})["total"], 1)

    def test_events_carry_project(self):
        evs = self.store.events()
        self.assertEqual({e["project"] for e in evs}, {"app", "web"})
        self.assertTrue(all(e["project"] == "web" for e in self.store.events("web")))

    def test_me_and_none_are_reserved_token_names(self):
        for name in ("me", "none"):
            with self.assertRaises(Invalid):
                self.store.create_token({"name": name})


class TwoProjects(HTTPCase):
    def setUp(self):
        super().setUp()
        self.call("POST", "/api/v1/projects", {"slug": "web", "key_prefix": "WEB"})
        self.alice = self.call("POST", "/api/v1/tokens", {"name": "alice"})[1]["token"]
        self.w1 = self.call("POST", "/api/v1/projects/web/tickets", {"title": "w1", "type": "bug", "urgency": "P3"},
                            token=self.alice)[1]["key"]
        self.w2 = self.call("POST", "/api/v1/projects/web/tickets", {"title": "w2", "type": "bug", "urgency": "P0"},
                            token=self.alice)[1]["key"]
        self.call("POST", f"/api/v1/tickets/{self.w1}/claim", {}, token=self.alice)
        self.call("POST", f"/api/v1/tickets/{self.key}/claim", {}, token=self.alice)
        self.call("PATCH", f"/api/v1/tickets/{self.w2}", {"assignee": "alice"})


class TestHTTP(TwoProjects):
    def test_cross_project_list(self):
        status, out, _ = self.call("GET", "/api/v1/tickets?assignee=alice&sort=urgency")
        self.assertEqual(status, 200)
        self.assertEqual([(t["key"], t["project"]) for t in out],
                         [(self.w2, "web"), (self.key, "app"), (self.w1, "web")])
        out = self.call("GET", "/api/v1/tickets?project=web&status=in_progress")[1]
        self.assertEqual([t["key"] for t in out], [self.w1])
        self.assertEqual(self.call("GET", "/api/v1/tickets?status=bogus")[0], 400)
        self.assertEqual(self.call("GET", "/api/v1/tickets", token=None)[0], 401)

    def test_assignee_me(self):
        mine = self.call("GET", "/api/v1/tickets?assignee=me", token=self.alice, actor="claude")[1]
        self.assertEqual(len(mine), 3)
        # admin token: `me` is X-Neon-Actor
        self.assertEqual(self.call("GET", "/api/v1/tickets?assignee=me", actor="alice")[1], mine)
        self.assertEqual(self.call("GET", "/api/v1/tickets?assignee=me", actor="bob")[1], [])
        # per project, comma lists, stats
        self.assertEqual(len(self.call("GET", "/api/v1/projects/web/tickets?assignee=me", token=self.alice)[1]), 2)
        self.assertEqual(len(self.call("GET", "/api/v1/projects/app/tickets?assignee=none,me", token=self.alice)[1]),
                         1)
        self.assertEqual(self.call("GET", "/api/v1/projects/web/stats?assignee=me", token=self.alice)[1]["total"], 2)

    def test_cross_project_events(self):
        status, evs, _ = self.call("GET", "/api/v1/events?limit=500")
        self.assertEqual(status, 200)
        self.assertEqual({e["project"] for e in evs}, {"app", "web"})
        last = evs[-1]["id"]
        self.call("POST", f"/api/v1/tickets/{self.key}/comments", {"body": "hi"})
        new = self.call("GET", f"/api/v1/events?after_id={last}")[1]
        self.assertEqual([(e["kind"], e["project"], e["ticket"]) for e in new], [("comment", "app", self.key)])
        self.assertEqual(self.call("GET", "/api/v1/events?after_id=-1")[0], 400)


class TestCLI(TwoProjects):
    def neon(self, *argv, **env_over):
        out = io.StringIO()
        env = {"NEON_URL": self.url, "NEON_TOKEN": self.alice, "NEON_PROJECT": "", "NEON_ACTOR": "claude",
               "NEON_FORMAT": "json", "NEON_CONFIG": os.path.join(self.tmp.name, "none.json"), **env_over}
        with mock.patch.dict(os.environ, env), mock.patch.object(cli, "CONFIG_PATH", env["NEON_CONFIG"]), \
                redirect_stdout(out):
            cli.main(list(argv))
        return json.loads(out.getvalue())

    def test_mine(self):
        self.call("PATCH", f"/api/v1/tickets/{self.w1}", {"status": "done"})
        out = self.neon("mine")
        self.assertEqual([(t["key"], t["project"]) for t in out], [(self.w2, "web"), (self.key, "app")])
        self.assertEqual([t["key"] for t in self.neon("mine", "--status", "done")], [self.w1])
        brief = self.neon("mine", "--brief")
        self.assertEqual(set(brief[0]) - {"score"},
                         {"key", "project", "urgency", "type", "status", "target_release", "report_count",
                          "title", "updated_at"})
        self.assertEqual(self.neon("mine", NEON_TOKEN="t0ken", NEON_ACTOR="nobody"), [])

    def test_list_and_updates_without_project_go_cross_project(self):
        out = self.neon("ticket", "list", "--assignee", "me")
        self.assertEqual({t["project"] for t in out}, {"app", "web"})
        out = self.neon("-p", "web", "ticket", "list", "--assignee", "me")
        self.assertEqual({t["project"] for t in out}, {"web"})
        out = self.neon("-p", "web", "ticket", "list", "--assignee", "me", "--all-projects")
        self.assertEqual({t["project"] for t in out}, {"app", "web"})
        self.assertEqual(len(self.neon("ticket", "list", "--assignee", "none")), 0)
        evs = self.neon("updates", "--since", "1h")
        self.assertEqual({e["project"] for e in evs}, {"app", "web"})
        evs = self.neon("-p", "app", "updates", "--since", "1h")
        self.assertEqual({e["project"] for e in evs}, {"app"})
        evs = self.neon("-p", "app", "updates", "--all-projects", "--after-event", "0")
        self.assertEqual({e["project"] for e in evs}, {"app", "web"})

    def test_table_shows_project_column_when_mixed(self):
        out = self.neon("mine")
        self.assertIn("PROJECT", table.tickets(out).splitlines()[0])
        self.assertNotIn("PROJECT", table.tickets([t for t in out if t["project"] == "web"]).splitlines()[0])


if __name__ == "__main__":
    unittest.main()
