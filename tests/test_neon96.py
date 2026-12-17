"""NEON-96: per-ticket watchers, watch webhook events, `neon updates --mine`."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402
from test_neon16 import NO_BACKOFF, Receiver  # noqa: E402
from test_neon59 import HTTPCase  # noqa: E402

from neon import cli, db  # noqa: E402
from neon.config import Config  # noqa: E402
from neon.store import Conflict, Invalid, Store  # noqa: E402
from neon.webhooks import WebhookDispatcher, build_payload, should_send  # noqa: E402


def names(ticket: dict) -> list[str]:
    return [w["name"] for w in ticket["watchers"]]


class TestWatchers(StoreCase):
    def test_creator_and_assignee_auto_watch(self):
        t = self.store.create_ticket("app", {"title": "x", "type": "bug", "urgency": "P2", "assignee": "bob"},
                                     actor="admin (via claude)", caller="claude")
        self.assertEqual({(w["name"], w["reason"]) for w in t["watchers"]},
                         {("claude", "reporter"), ("bob", "assignee")})

    def test_free_text_reporter_does_not_watch_unless_it_is_a_token(self):
        self.store.create_token({"name": "alice"})
        t1 = self.ticket(reporter="Jane from Slack <jane@example.com>")
        self.assertEqual(names(t1), ["test"])
        t2 = self.ticket(reporter="alice")
        self.assertEqual(sorted(names(t2)), ["alice", "test"])
        self.store.revoke_token("alice")
        self.assertEqual(names(self.ticket(reporter="alice")), ["test"])

    def test_anonymous_never_watches(self):
        t = self.store.create_ticket("app", {"title": "x", "type": "bug", "urgency": "P2"}, actor="anonymous")
        self.assertEqual(t["watchers"], [])

    def test_assignment_and_claim_auto_watch(self):
        t = self.ticket()
        self.store.update_ticket(t["key"], {"assignee": "bob"}, actor="test")
        self.store.update_ticket(t["key"], {"assignee": None}, actor="test")
        out = self.store.claim_ticket(t["key"], {"assignee": "carol"}, actor="carol")
        self.assertEqual(names(out), ["test", "bob", "carol"])  # reassignment keeps the previous assignee

    def test_watch_unwatch(self):
        t = self.ticket()
        out = self.store.watch_ticket(t["key"], {}, actor="dave (via x)", caller="dave")
        self.assertEqual((out["watcher"], out["watching"], out["changed"]), ("dave", True, True))
        self.assertFalse(self.store.watch_ticket(t["key"], {}, caller="dave")["changed"])  # idempotent
        self.assertEqual({w["name"]: w["reason"] for w in self.store.get_ticket(t["key"])["watchers"]},
                         {"test": "reporter", "dave": "manual"})
        out = self.store.unwatch_ticket(t["key"], {}, caller="dave")
        self.assertEqual((out["watching"], out["changed"], out["watchers"]), (False, True, ["test"]))
        self.assertFalse(self.store.unwatch_ticket(t["key"], {}, caller="dave")["changed"])
        kinds = [(e["kind"], e["old_value"], e["new_value"]) for e in self.store.events(key=t["key"])]
        self.assertIn(("watcher_added", None, "dave"), kinds)
        self.assertIn(("watcher_removed", "dave", None), kinds)

    def test_watch_does_not_change_the_ticket_version(self):
        t = self.ticket()
        self.store.watch_ticket(t["key"], {"watcher": "erin"}, caller="test")
        self.assertEqual(self.store.get_ticket(t["key"])["version"], t["version"])

    def test_unwatch_someone_else_needs_force(self):
        t = self.ticket()
        with self.assertRaises(Conflict):
            self.store.unwatch_ticket(t["key"], {"watcher": "test"}, caller="mallory")
        self.assertTrue(self.store.unwatch_ticket(t["key"], {"watcher": "test", "force": True},
                                                  caller="mallory")["changed"])

    def test_validation(self):
        t = self.ticket()
        with self.assertRaises(Invalid):
            self.store.watch_ticket(t["key"], {}, actor=None)
        with self.assertRaises(Invalid):
            self.store.watch_ticket(t["key"], {"bogus": 1}, caller="x")

    def test_events_filtered_by_watcher(self):
        a, b = self.ticket(title="a"), self.ticket(title="b")
        self.store.watch_ticket(a["key"], {}, caller="zed")
        self.store.add_comment(a["key"], "on a", actor="test")
        self.store.add_comment(b["key"], "on b", actor="test")
        evs = self.store.events(watcher="zed")
        self.assertEqual({e["ticket"] for e in evs}, {a["key"]})
        self.assertIn("on a", [e["body"] for e in evs])
        self.assertEqual(self.store.events(watcher="nobody"), [])


class TestMigration(unittest.TestCase):
    def test_v13_database_backfills_watchers(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "neon.db")
            conn = db.connect(path)
            with mock.patch.dict(db.MIGRATIONS, {k: v for k, v in db.MIGRATIONS.items() if k <= 13}, clear=True), \
                    mock.patch.object(db, "SCHEMA_VERSION", 13):
                self.assertEqual(db.migrate(conn), 13)
            ts = "2026-01-01T00:00:00.000Z"
            conn.execute("INSERT INTO projects(slug, name, key_prefix, created_at, updated_at)"
                         " VALUES ('p','p','P',?,?)", (ts, ts))
            conn.execute("INSERT INTO api_tokens(name, token_hash, created_at) VALUES ('alice','h',?)", (ts,))
            rows = [(1, "P-1", "bob", "alice (via claude)"), (2, "P-2", None, "admin (via claude)"),
                    (3, "P-3", "", "anonymous"), (4, "P-4", None, "plain")]
            for tid, key, assignee, actor in rows:
                conn.execute("INSERT INTO tickets(id, project_id, key, title, type, urgency, assignee, created_at,"
                             " updated_at) VALUES (?,1,?,'t','bug','P2',?,?,?)", (tid, key, assignee, ts, ts))
                conn.execute("INSERT INTO events(project_id, ticket_id, ts, actor, kind) VALUES"
                             " (1,?,?,?,'ticket_created')", (tid, ts, actor))
            conn.close()
            store = Store(path)
            try:
                self.assertEqual(db.schema_version(store.read()), db.SCHEMA_VERSION)
                got = {(r[0], r[1], r[2]) for r in store.read().execute(
                    "SELECT t.key, w.watcher, w.reason FROM ticket_watchers w JOIN tickets t ON t.id=w.ticket_id")}
                self.assertEqual(got, {("P-1", "bob", "assignee"), ("P-1", "alice", "reporter"),
                                       ("P-2", "claude", "reporter"), ("P-4", "plain", "reporter")})
                self.assertEqual(store.read().execute("SELECT COUNT(*) FROM tickets").fetchone()[0], 4)
            finally:
                store.close()


class WatchHookCase(StoreCase):
    def setUp(self):
        super().setUp()
        self.alerts, self.bridge = Receiver(), Receiver()
        self.hooks = WebhookDispatcher([self.alerts.url], "P1", timeout=2, backoff=NO_BACKOFF,
                                       watch_urls=[self.bridge.url]).start()
        self.store.add_listener(self.hooks)

    def tearDown(self):
        self.hooks.stop()
        self.alerts.close()
        self.bridge.close()
        super().tearDown()

    def flushed(self):
        self.assertTrue(self.hooks.flush(5))
        return self.alerts.bodies, self.bridge.bodies

    def events(self, kind):
        return [b["neon"] for b in self.flushed()[1] if b["neon"]["event"] == kind]


class TestWatchWebhooks(WatchHookCase):
    def test_assigned(self):
        t = self.ticket()
        self.store.watch_ticket(t["key"], {}, caller="watcher1")
        self.store.update_ticket(t["key"], {"assignee": "bob"}, actor="test")
        (ev,) = self.events("ticket_assigned")
        self.assertEqual(ev["ticket"]["assignee"], "bob")
        self.assertIsNone(ev["previous_assignee"])
        self.assertEqual(ev["watchers"], ["test", "watcher1", "bob"])  # the new assignee is already watching
        self.store.claim_ticket(t["key"], {"assignee": "bob"}, actor="bob")  # same assignee: no new event
        self.assertEqual(len(self.events("ticket_assigned")), 1)

    def test_created_with_assignee(self):
        self.ticket(assignee="bob")
        (ev,) = self.events("ticket_assigned")
        self.assertEqual((ev["ticket"]["assignee"], ev["watchers"]), ("bob", ["bob", "test"]))

    def test_commented(self):
        t = self.ticket()
        self.store.add_comment(t["key"], "looks <!channel> & fine", actor="bob")
        (ev,) = self.events("ticket_commented")
        self.assertEqual((ev["comment"], ev["actor"], ev["watchers"]), ("looks <!channel> & fine", "bob", ["test"]))
        (body,) = self.flushed()[1]
        self.assertIn("&lt;!channel&gt; &amp; fine", body["text"])
        self.assertNotIn("<!channel>", body["text"])

    def test_status_changed_lists_blocked_tickets(self):
        blocker, blocked = self.ticket(title="blocker"), self.ticket(title="blocked")
        self.store.add_link(blocker["key"], {"to": blocked["key"], "kind": "blocks"})
        self.store.watch_ticket(blocked["key"], {}, caller="alice")
        self.store.update_ticket(blocker["key"], {"status": "done", "comment": "fixed"}, actor="test")
        (ev,) = self.events("ticket_status_changed")
        self.assertEqual((ev["previous_status"], ev["ticket"]["status"]), ("open", "done"))
        self.assertEqual(ev["watchers"], ["test"])
        self.assertEqual(ev["blocks"], [{"key": blocked["key"], "status": "open", "watchers": ["test", "alice"]}])
        self.assertEqual(len(self.events("ticket_commented")), 1)

    def test_watch_events_never_reach_alert_urls_even_for_p0(self):
        t = self.ticket(urgency="P0", assignee="bob")
        self.store.update_ticket(t["key"], {"status": "in_progress", "comment": "on it"}, actor="bob")
        alerts, bridge = self.flushed()
        self.assertEqual([b["neon"]["event"] for b in alerts], ["ticket_created"])  # the existing P0 rule only
        self.assertEqual(sorted(b["neon"]["event"] for b in bridge),
                         ["ticket_assigned", "ticket_commented", "ticket_status_changed"])
        for b in bridge:
            self.assertFalse(b["text"].startswith((":rotating_light:", ":warning:")), b["text"])

    def test_should_send_rejects_watch_events(self):
        for kind in ("ticket_assigned", "ticket_commented", "ticket_status_changed"):
            self.assertFalse(should_send({"kind": kind, "ticket": {"urgency": "P0"}}, "P3"))

    def test_text_is_escaped(self):
        ev = {"kind": "ticket_assigned", "project": "p", "actor": "<@U1>", "watchers": ["<!here>"],
              "ticket": {"key": "P-1", "title": "<https://evil|x>", "assignee": "<!channel>"}}
        text = build_payload(ev)["text"]
        self.assertNotIn("<", text)
        self.assertNotIn(">", text.replace("→", ""))


class TestNoWatchUrls(StoreCase):
    def test_alert_only_dispatcher_ignores_watch_events(self):
        rx = Receiver()
        hooks = WebhookDispatcher([rx.url], "P3", timeout=2, backoff=NO_BACKOFF).start()
        self.store.add_listener(hooks)
        try:
            t = self.ticket(urgency="P3")
            self.store.update_ticket(t["key"], {"assignee": "bob", "status": "in_progress", "comment": "c"})
            self.assertTrue(hooks.flush(5))
            self.assertEqual([b["neon"]["event"] for b in rx.bodies], ["ticket_created"])
        finally:
            hooks.stop()
            rx.close()

    def test_config(self):
        cfg = Config.from_env({"NEON_WEBHOOK_WATCH_URLS": "https://a.example/x, https://b.example/y"})
        self.assertEqual(cfg.webhook_watch_urls, ("https://a.example/x", "https://b.example/y"))
        with self.assertRaisesRegex(ValueError, "NEON_WEBHOOK_WATCH_URLS"):
            Config.from_env({"NEON_WEBHOOK_WATCH_URLS": "ftp://x"})
        self.assertEqual(Config.from_env({"NEON_WEBHOOK_WATCH_URLS": "ftp://x"}, webhooks=False).webhook_watch_urls,
                         ())


class TestHTTP(HTTPCase):
    def setUp(self):
        super().setUp()
        self.alice = self.call("POST", "/api/v1/tokens", {"name": "alice"})[1]["token"]

    def test_watch_routes_and_me(self):
        status, out, _ = self.call("POST", f"/api/v1/tickets/{self.key}/watch", {}, token=self.alice, actor="claude")
        self.assertEqual((status, out["watcher"], out["changed"]), (200, "alice", True))
        out = self.call("POST", f"/api/v1/tickets/{self.key}/watch", {"watcher": "me"}, actor="bob")[1]
        self.assertEqual(out["watcher"], "bob")  # admin token: me = X-Neon-Actor
        t = self.call("GET", f"/api/v1/tickets/{self.key}")[1]
        self.assertEqual(names(t), ["tester", "alice", "bob"])
        self.assertEqual(self.call("POST", f"/api/v1/tickets/{self.key}/unwatch", {"watcher": "bob"},
                                   token=self.alice)[0], 409)
        self.assertEqual(self.call("POST", f"/api/v1/tickets/{self.key}/unwatch", {}, token=self.alice)[1]["watchers"],
                         ["tester", "bob"])
        self.assertEqual(self.call("POST", f"/api/v1/tickets/{self.key}/watch", {"x": 1})[0], 400)
        self.assertEqual(self.call("POST", "/api/v1/tickets/APP-999/watch", {})[0], 404)

    def test_creator_identity_is_the_caller(self):
        key = self.call("POST", "/api/v1/projects/app/tickets", {"title": "y", "type": "bug", "urgency": "P3"},
                        token=self.alice, actor="claude")[1]["key"]
        self.assertEqual(names(self.call("GET", f"/api/v1/tickets/{key}")[1]), ["alice"])

    def test_events_watcher_me(self):
        other = self.call("POST", "/api/v1/projects/app/tickets", {"title": "y", "type": "bug", "urgency": "P3"},
                          actor="someone")[1]["key"]
        self.call("POST", f"/api/v1/tickets/{self.key}/watch", {}, token=self.alice)
        self.call("POST", f"/api/v1/tickets/{other}/comments", {"body": "not mine"})
        evs = self.call("GET", "/api/v1/events?watcher=me", token=self.alice)[1]
        self.assertEqual({e["ticket"] for e in evs}, {self.key})
        evs = self.call("GET", "/api/v1/projects/app/events?watcher=me", token=self.alice)[1]
        self.assertEqual({e["ticket"] for e in evs}, {self.key})
        self.assertEqual(self.call("GET", "/api/v1/events?watcher=me", actor="nobody")[1], [])


class TestCLI(HTTPCase):
    def setUp(self):
        super().setUp()
        self.alice = self.call("POST", "/api/v1/tokens", {"name": "alice"})[1]["token"]

    def neon(self, *argv, **env_over):
        out = io.StringIO()
        env = {"NEON_URL": self.url, "NEON_TOKEN": self.alice, "NEON_PROJECT": "app", "NEON_ACTOR": "claude",
               "NEON_FORMAT": "json", "NEON_CONFIG": os.path.join(self.tmp.name, "none.json"), **env_over}
        with mock.patch.dict(os.environ, env), mock.patch.object(cli, "CONFIG_PATH", env["NEON_CONFIG"]), \
                redirect_stdout(out):
            cli.main(list(argv))
        return json.loads(out.getvalue())

    def test_watch_unwatch_and_updates_mine(self):
        self.call("POST", "/api/v1/projects", {"slug": "web", "key_prefix": "WEB"})
        web = self.call("POST", "/api/v1/projects/web/tickets", {"title": "w", "type": "bug", "urgency": "P3"},
                        actor="someone")[1]["key"]
        self.assertEqual(self.neon("ticket", "watch", self.key)["watcher"], "alice")
        self.assertEqual(self.neon("ticket", "watch", web)["watcher"], "alice")
        self.call("POST", f"/api/v1/tickets/{web}/comments", {"body": "hello from web"})
        self.call("POST", f"/api/v1/tickets/{self.key}/comments", {"body": "hello from app"})
        mine = self.neon("updates", "--mine")  # NEON_PROJECT=app, but --mine spans projects
        self.assertEqual({e["ticket"] for e in mine}, {self.key, web})
        self.assertEqual({e["ticket"] for e in self.neon("-p", "web", "updates", "--mine")}, {web})
        self.assertEqual(self.neon("ticket", "unwatch", web)["watching"], False)
        self.assertEqual(self.neon("ticket", "watch", web, "--watcher", "bob")["watcher"], "bob")
        with self.assertRaises(SystemExit):
            with mock.patch("sys.stderr", io.StringIO()):
                self.neon("ticket", "unwatch", web, "--watcher", "bob")
        self.assertTrue(self.neon("ticket", "unwatch", web, "--watcher", "bob", "--force")["changed"])

    def test_direct_db_has_watchers_table(self):
        conn = sqlite3.connect(self.cfg.db_path)
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM ticket_watchers").fetchone()[0], 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
