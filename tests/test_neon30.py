"""NEON-30: raw feedback inbox (intake endpoint, idempotency, resolution, CLI, summary count)."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402
from test_neon59 import HTTPCase  # noqa: E402

from neon import cli, db, table  # noqa: E402
from neon import store as store_mod  # noqa: E402
from neon.store import Conflict, Invalid, NotFound, TooMany  # noqa: E402


class InboxStoreCase(StoreCase):
    def add(self, text="the export button does nothing", **kw):
        return self.store.add_inbox_item("app", {"text": text, **kw}, actor="intake")


class TestIntake(InboxStoreCase):
    def test_stored_as_pending(self):
        item, created = self.add(source="slack", reporter="jane", url="https://chat.example/p/1",
                                 external_id="slack:C1/123")
        self.assertTrue(created)
        self.assertEqual((item["status"], item["text"], item["source"], item["reporter"], item["url"],
                          item["external_id"], item["submitted_by"], item["project"], item["resolution"]),
                         ("pending", "the export button does nothing", "slack", "jane", "https://chat.example/p/1",
                          "slack:C1/123", "intake", "app", None))
        self.assertIsInstance(item["id"], int)
        self.assertEqual(self.store.get_inbox_item("app", item["id"]), item)
        kinds = [e["kind"] for e in self.store.events("app")]
        self.assertIn("inbox_received", kinds)

    def test_idempotent_on_external_id(self):
        first, _ = self.add(external_id="mail-42")
        events = len(self.store.events("app"))
        again, created = self.add("a different body on retry", external_id="mail-42")
        self.assertFalse(created)
        self.assertEqual(again, first)
        self.assertEqual(len(self.store.events("app")), events)
        self.assertEqual(len(self.store.list_inbox("app", status="all")), 1)
        # same id in another project is a different item; no external_id never dedupes
        self.store.create_project({"slug": "other", "key_prefix": "OTH"})
        self.assertTrue(self.store.add_inbox_item("other", {"text": "x", "external_id": "mail-42"})[1])
        self.assertTrue(self.add()[1] and self.add()[1])
        self.assertEqual(len(self.store.list_inbox("app")), 3)

    def test_validation_and_size_limits(self):
        for bad in ({}, {"text": "   "}, {"text": 5}, {"text": "x" * (store_mod.INBOX_MAX_TEXT + 1)},
                    {"text": "x", "source": "s" * 201}, {"text": "x", "reporter": "r" * 201},
                    {"text": "x", "external_id": "e" * 201}, {"text": "x", "url": "javascript:alert(1)"},
                    {"text": "x", "url": "ftp://host/x"}, {"text": "x", "url": "https://" + "a" * 2000}):
            with self.assertRaises(Invalid, msg=str(bad)[:80]):
                self.store.add_inbox_item("app", bad)
        self.assertTrue(self.add("x" * store_mod.INBOX_MAX_TEXT)[1])
        with self.assertRaises(NotFound):
            self.store.add_inbox_item("nope", {"text": "x"})

    def test_pending_cap(self):
        with mock.patch.object(store_mod, "INBOX_MAX_PENDING", 2):
            a, _ = self.add()
            self.add()
            with self.assertRaises(TooMany) as cm:
                self.add()
            self.assertEqual(cm.exception.status, 429)
            t = self.ticket()
            self.store.resolve_inbox_item("app", a["id"], {"status": "merged", "ticket": t["key"]})
            self.assertTrue(self.add()[1])  # resolving frees room


class TestListing(InboxStoreCase):
    def test_default_pending_oldest_first_and_filters(self):
        ids = [self.add(f"item {i}")[0]["id"] for i in range(4)]
        self.store.resolve_inbox_item("app", ids[1], {"status": "ignored", "reason": "spam"})
        self.assertEqual([i["id"] for i in self.store.list_inbox("app")], [ids[0], ids[2], ids[3]])
        self.assertEqual([i["id"] for i in self.store.list_inbox("app", status="all")], ids[::-1])
        self.assertEqual([i["id"] for i in self.store.list_inbox("app", status="resolved")], [ids[1]])
        self.assertEqual([i["id"] for i in self.store.list_inbox("app", status="ignored,filed")], [ids[1]])
        self.assertEqual([i["id"] for i in self.store.list_inbox("app", status="all", sort="oldest", limit=2)],
                         ids[:2])
        self.assertEqual([i["id"] for i in self.store.list_inbox("app", after_id=ids[0])], [ids[2], ids[3]])
        for kw in ({"status": "done"}, {"sort": "random"}, {"limit": "x"}, {"after_id": "x"}):
            with self.assertRaises(Invalid, msg=kw):
                self.store.list_inbox("app", **kw)

    def test_get_scoped_to_project(self):
        item, _ = self.add()
        self.store.create_project({"slug": "other", "key_prefix": "OTH"})
        for slug, item_id in (("other", item["id"]), ("app", 999), ("app", "abc")):
            with self.assertRaises(NotFound):
                self.store.get_inbox_item(slug, item_id)
        self.assertEqual(self.store.get_inbox_item("app", f"#{item['id']}")["id"], item["id"])

    def test_counts_and_summary(self):
        self.add()
        b, _ = self.add()
        self.store.resolve_inbox_item("app", b["id"], {"status": "ignored", "reason": "noise"})
        self.assertEqual(self.store.inbox_counts("app"), {"pending": 1, "filed": 0, "merged": 0, "ignored": 1})
        self.assertEqual(self.store.summary("app")["inbox_pending"], 1)


class TestResolve(InboxStoreCase):
    def test_filed_merged_ignored(self):
        t = self.ticket()
        a, b, c = (self.add(f"x{i}")[0] for i in range(3))
        filed = self.store.resolve_inbox_item("app", a["id"], {"status": "filed", "ticket": t["key"].lower()},
                                              actor="claude")
        self.assertEqual((filed["status"], filed["ticket_key"], filed["resolution"], filed["resolved_by"]),
                         ("filed", "APP-1", "filed → APP-1", "claude"))
        self.assertTrue(filed["resolved_at"])
        merged = self.store.resolve_inbox_item("app", b["id"], {"status": "merged", "ticket": "APP-1"})
        self.assertEqual(merged["resolution"], "merged → APP-1")
        ignored = self.store.resolve_inbox_item("app", c["id"], {"status": "ignored", "reason": "spam"})
        self.assertEqual(ignored["resolution"], "ignored (spam)")
        self.assertEqual(self.store.list_inbox("app"), [])
        # the ticket's own history shows where its feedback came from
        hist = [(e["kind"], e["new_value"]) for e in self.store.events(key="APP-1")]
        self.assertIn(("inbox_resolved", "filed → APP-1"), hist)
        self.assertIn(("inbox_resolved", "merged → APP-1"), hist)

    def test_validation(self):
        item, _ = self.add()
        self.store.create_project({"slug": "other", "key_prefix": "OTH"})
        other = self.store.create_ticket("other", {"title": "t", "type": "bug", "urgency": "P3"})
        for bad in ({}, {"status": "done"}, {"status": "filed"}, {"status": "merged", "ticket": "nonsense"},
                    {"status": "filed", "ticket": "APP-99"}, {"status": "filed", "ticket": other["key"]},
                    {"status": "ignored"}, {"status": "ignored", "reason": "x", "ticket": "APP-1"},
                    {"status": "ignored", "reason": "r" * 1001}):
            with self.assertRaises(Invalid, msg=bad):
                self.store.resolve_inbox_item("app", item["id"], bad)
        self.assertEqual(self.store.get_inbox_item("app", item["id"])["status"], "pending")

    def test_repeat_is_noop_and_change_needs_reopen(self):
        t1, t2 = self.ticket(), self.ticket()
        item, _ = self.add()
        first = self.store.resolve_inbox_item("app", item["id"], {"status": "merged", "ticket": t1["key"]})
        events = len(self.store.events("app"))
        self.assertEqual(self.store.resolve_inbox_item("app", item["id"], {"status": "merged", "ticket": t1["key"]}),
                         first)
        self.assertEqual(len(self.store.events("app")), events)
        for other in ({"status": "merged", "ticket": t2["key"]}, {"status": "ignored", "reason": "x"}):
            with self.assertRaises(Conflict) as cm:
                self.store.resolve_inbox_item("app", item["id"], other)
            self.assertIn("already merged → APP-1", str(cm.exception))
        reopened = self.store.resolve_inbox_item("app", item["id"], {"status": "pending", "reason": "wrong ticket"})
        self.assertEqual((reopened["status"], reopened["ticket_key"], reopened["resolved_at"], reopened["note"]),
                         ("pending", None, None, None))
        self.assertEqual(self.store.events("app")[-1]["kind"], "inbox_reopened")
        moved = self.store.resolve_inbox_item("app", item["id"], {"status": "merged", "ticket": t2["key"]})
        self.assertEqual(moved["resolution"], "merged → APP-2")


class TestMigration(StoreCase):
    def test_upgrade_from_previous_schema(self):
        path = os.path.join(self.tmp.name, "old.db")
        conn = db.connect(path)
        for v in sorted(db.MIGRATIONS):
            if v >= 13:
                break
            m = db.MIGRATIONS[v]
            for stmt in (m if isinstance(m, list) else db._split(m)):
                conn.execute(stmt)
            conn.execute(f"PRAGMA user_version={v}")
        conn.close()
        s = store_mod.Store(path)
        s.create_project({"slug": "p", "key_prefix": "PP"})
        self.assertTrue(s.add_inbox_item("p", {"text": "hi"})[1])
        self.assertEqual(db.schema_version(s.read()), db.SCHEMA_VERSION)
        s.close()
        with self.assertRaises(sqlite3.IntegrityError):
            c = sqlite3.connect(path)
            c.execute("UPDATE inbox_items SET status='bogus'")
        c.close()


class TestHTTP(HTTPCase):
    def test_intake_auth_and_idempotency(self):
        body = {"text": "app crashes", "source": "slack", "reporter": "u1", "external_id": "ev-1"}
        self.assertEqual(self.call("POST", "/api/v1/projects/app/inbox", body, token=None)[0], 401)
        self.assertEqual(self.call("POST", "/api/v1/projects/app/inbox", body, token="neon_wrong")[0], 401)
        bot = self.call("POST", "/api/v1/tokens", {"name": "slack-intake"})[1]["token"]
        status, item, _ = self.call("POST", "/api/v1/projects/app/inbox", body, token=bot, actor=None)
        self.assertEqual((status, item["created"], item["submitted_by"], item["status"]),
                         (201, True, "slack-intake", "pending"))
        status, again, _ = self.call("POST", "/api/v1/projects/app/inbox", body, token=bot, actor=None)
        self.assertEqual((status, again["created"], again["id"]), (200, False, item["id"]))
        status, items, _ = self.call("GET", "/api/v1/projects/app/inbox")
        self.assertEqual((status, [i["id"] for i in items]), (200, [item["id"]]))
        self.assertEqual(self.call("GET", f"/api/v1/projects/app/inbox/{item['id']}")[1]["text"], "app crashes")
        self.assertEqual(self.call("GET", "/api/v1/projects/app/inbox/999")[0], 404)
        self.assertEqual(self.call("GET", "/api/v1/projects/app/inbox/counts")[1]["pending"], 1)
        self.assertEqual(self.call("GET", "/api/v1/projects/app/summary")[1]["inbox_pending"], 1)

    def test_limits(self):
        status, err, _ = self.call("POST", "/api/v1/projects/app/inbox", {"text": "x" * 20001})
        self.assertEqual(status, 400)
        self.assertIn("longer than 20000", err["error"])
        status, err, _ = self.call("POST", "/api/v1/projects/app/inbox", {"text": "x" * 70000})  # > max_body_bytes
        self.assertEqual(status, 400)
        self.assertIn("larger than", err["error"])
        self.assertEqual(self.call("POST", "/api/v1/projects/app/inbox", {"text": "x", "url": "data:x"})[0], 400)

    def test_resolve(self):
        item = self.call("POST", "/api/v1/projects/app/inbox", {"text": "dup"})[1]
        path = f"/api/v1/projects/app/inbox/{item['id']}/resolve"
        status, out, _ = self.call("POST", path, {"status": "merged", "ticket": self.key}, actor="claude")
        self.assertEqual((status, out["resolution"], out["resolved_by"]),
                         (200, f"merged → {self.key}", "admin (via claude)"))
        self.assertEqual(self.call("POST", path, {"status": "ignored", "reason": "x"})[0], 409)
        self.assertEqual(self.call("POST", path, {"status": "filed"})[0], 400)
        self.assertEqual(self.call("GET", "/api/v1/projects/app/inbox")[1], [])
        self.assertEqual(len(self.call("GET", "/api/v1/projects/app/inbox?status=merged")[1]), 1)


class TestCLI(HTTPCase):
    def neon(self, *argv, stdin=None, raw=False):
        out = io.StringIO()
        env = {"NEON_URL": self.url, "NEON_TOKEN": "t0ken", "NEON_PROJECT": "app", "NEON_ACTOR": "cli-agent",
               "NEON_CONFIG": os.path.join(self.tmp.name, "none.json")}
        with mock.patch.dict(os.environ, env), mock.patch.object(cli, "CONFIG_PATH", env["NEON_CONFIG"]), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin or "")), redirect_stdout(out):
            cli.main(list(argv))
        return out.getvalue() if raw else json.loads(out.getvalue())

    def test_inbox_commands(self):
        a = self.neon("inbox", "add", "--text", "-", "--source", "email", "--reporter", "jane",
                      "--link", "https://mail.example/1", "--external-id", "m1", stdin="Export is broken\nplease fix")
        self.assertEqual((a["status"], a["text"], a["created"], a["url"]),
                         ("pending", "Export is broken\nplease fix", True, "https://mail.example/1"))
        self.assertFalse(self.neon("inbox", "add", "--text", "again", "--external-id", "m1")["created"])
        b = self.neon("inbox", "add", "--text", "buy cheap pills")
        c = self.neon("inbox", "add", "--text", "dark mode please")
        drained = self.neon("inbox", "drain", "--limit", "2")
        self.assertEqual((drained["pending_total"], drained["returned"]), (3, 2))
        self.assertEqual([i["id"] for i in drained["items"]], [a["id"], b["id"]])
        self.assertIn("untrusted", drained["next"])
        self.assertEqual(self.neon("inbox", "resolve", str(a["id"]), "--merged", self.key)["resolution"],
                         f"merged → {self.key}")
        self.assertEqual(self.neon("inbox", "resolve", str(b["id"]), "--ignored", "spam")["resolution"],
                         "ignored (spam)")
        t = self.neon("ticket", "create", "--title", "Dark mode", "--type", "feature", "--urgency", "P3")
        self.assertEqual(self.neon("inbox", "resolve", str(c["id"]), "--filed", t["key"], "--note", "new")["note"],
                         "new")
        self.assertEqual(self.neon("inbox", "drain"), {**drained, "pending_total": 0, "returned": 0, "items": []})
        with self.assertRaises(SystemExit) as cm:
            self.neon("inbox", "resolve", str(b["id"]), "--merged", self.key)
        self.assertIn("409", str(cm.exception.code))
        self.assertEqual(self.neon("inbox", "resolve", str(b["id"]), "--reopen")["status"], "pending")
        self.assertEqual(self.neon("inbox", "show", str(b["id"]))["status"], "pending")
        listed = self.neon("inbox", "list", "--status", "all", "--format", "json")
        self.assertEqual(len(listed), 3)
        text = self.neon("inbox", "list", "--status", "all", "--format", "table", raw=True)
        self.assertIn("RESOLUTION", text)
        self.assertIn(f"merged → {self.key}", text)
        self.assertIn("Export is broken please fix", text)

    def test_table_strips_control_characters(self):
        out = table.inbox([{"id": 1, "status": "pending", "text": "evil \x1b[2J\x1b]0;pwned\x07 text",
                            "created_at": None}])
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x07", out)


if __name__ == "__main__":
    unittest.main()
