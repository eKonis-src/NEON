"""NEON test suite — stdlib unittest only:  python3 -m unittest discover -s tests -v"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from neon import backup, cli, db  # noqa: E402
from neon.config import Config  # noqa: E402
from neon.server import make_server  # noqa: E402
from neon.store import Conflict, Invalid, NotFound, Store  # noqa: E402


class NoAudit:
    """RNG that never draws an audit sample (NEON-105), so tests are not randomly affected."""

    @staticmethod
    def random():
        return 0.999


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp.name, "neon.db")
        self.store = Store(self.db_path, rng=NoAudit())
        self.store.create_project({"slug": "app", "key_prefix": "APP", "version": "1.2.3", "brief": "b"})

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def ticket(self, **kw):
        payload = {"title": "Something broke", "type": "bug", "urgency": "P2", **kw}
        return self.store.create_ticket("app", payload, actor="test")


class TestSchema(StoreCase):
    def test_migrations_are_idempotent(self):
        conn = db.connect(self.db_path)
        self.assertEqual(db.migrate(conn), db.SCHEMA_VERSION)
        self.assertEqual(db.migrate(conn), db.SCHEMA_VERSION)
        conn.close()

    def test_refuses_newer_schema(self):
        conn = db.connect(self.db_path)
        conn.execute(f"PRAGMA user_version={db.SCHEMA_VERSION + 1}")
        with self.assertRaises(RuntimeError):
            db.migrate(conn)
        conn.close()


class TestProjects(StoreCase):
    def test_duplicate_slug_conflicts(self):
        with self.assertRaises(Conflict):
            self.store.create_project({"slug": "app", "key_prefix": "OTHER"})

    def test_validation(self):
        for bad in ({"slug": "Bad Slug"}, {"slug": "ok", "version": "1.2"}, {"slug": "ok2", "key_prefix": "x"}):
            with self.assertRaises(Invalid):
                self.store.create_project(bad)

    def test_update_records_events(self):
        self.store.update_project("app", {"state": "beta, freeze", "version": "1.3.0"}, actor="me")
        p = self.store.get_project("app")
        self.assertEqual((p["state"], p["version"]), ("beta, freeze", "1.3.0"))
        kinds = [(e["kind"], e["field"]) for e in self.store.events("app")]
        self.assertIn(("project_updated", "version"), kinds)
        self.assertIn(("project_updated", "state"), kinds)


class TestTickets(StoreCase):
    def test_create_assigns_sequential_keys(self):
        self.assertEqual(self.ticket()["key"], "APP-1")
        self.assertEqual(self.ticket()["key"], "APP-2")

    def test_concurrent_creates_get_unique_keys(self):
        keys, errors = [], []

        def worker():
            s = Store(self.db_path)
            try:
                for _ in range(10):
                    keys.append(s.create_ticket("app", {"title": "t", "type": "bug", "urgency": "P3"})["key"])
            except Exception as e:  # pragma: no cover
                errors.append(e)
            finally:
                s.close()

        threads = [threading.Thread(target=worker) for _ in range(8)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual(errors, [])
        self.assertEqual(len(set(keys)), 80)
        self.assertEqual(sorted(int(k.split("-")[1]) for k in keys), list(range(1, 81)))

    def test_validation(self):
        for bad in ({"type": "nope"}, {"urgency": "P9"}, {"title": ""}, {"target_release": "soon"},
                    {"confidence": 2}, {"tags": 5}):
            with self.assertRaises(Invalid, msg=bad):
                self.ticket(**bad)

    def test_status_lifecycle_sets_closed_at(self):
        t = self.ticket()
        t = self.store.update_ticket(t["key"], {"status": "done", "comment": "fixed"}, actor="dev")
        self.assertIsNotNone(t["closed_at"])
        self.assertEqual(t["comments"][0]["body"], "fixed")
        t = self.store.update_ticket(t["key"], {"status": "open"})
        self.assertIsNone(t["closed_at"])
        fields = [e["field"] for e in self.store.events(key=t["key"]) if e["kind"] == "ticket_updated"]
        self.assertEqual(fields, ["status", "status"])

    def test_tags_and_filters(self):
        self.ticket(title="Safari login crash", tags=["Safari", "auth"], urgency="P1", target_release="1.2.4")
        self.ticket(title="Dark mode", type="feature", urgency="P3", target_release="backlog")
        self.ticket(title="Old thing", status="done")
        ls = lambda **f: [t["title"] for t in self.store.list_tickets("app", f)]  # noqa: E731
        self.assertEqual(ls(tag="safari"), ["Safari login crash"])
        self.assertEqual(ls(q="login"), ["Safari login crash"])
        self.assertEqual(ls(q="APP-2"), ["Dark mode"])
        self.assertEqual(ls(status="active", urgency="P1,P3"), ["Safari login crash", "Dark mode"])
        self.assertEqual(ls(status="closed"), ["Old thing"])
        self.assertEqual(ls(release="none", status="active"), ["Dark mode"])
        self.assertEqual(ls(q="100%"), [])  # LIKE wildcards are escaped

    def test_not_found(self):
        with self.assertRaises(NotFound):
            self.store.get_ticket("APP-999")
        with self.assertRaises(NotFound):
            self.store.list_tickets("nope", {})


class TestReleases(StoreCase):
    def test_suggestions(self):
        s = lambda u, t: self.store.suggest_release("app", u, t)  # noqa: E731
        self.assertEqual((s("P0", "feature")["suggested_release"], s("P0", "feature")["kind"]), ("1.2.4", "hotfix"))
        self.assertEqual(s("P1", "bug")["suggested_release"], "1.2.4")
        self.assertEqual(s("P1", "feature")["suggested_release"], "1.3.0")
        self.assertEqual(s("P2", "bug")["suggested_release"], "1.3.0")
        self.assertEqual(s("P3", "bug")["suggested_release"], "backlog")

    def test_suggestion_prefers_planned_release(self):
        self.store.create_release("app", {"version": "1.4.0", "status": "planned"})
        r = self.store.suggest_release("app", "P2", "feature")
        self.assertEqual((r["suggested_release"], r["release_exists"]), ("1.4.0", True))

    def test_ship_bumps_version_and_carries_over(self):
        self.store.create_release("app", {"version": "1.2.4"})
        done = self.ticket(target_release="1.2.4")
        self.store.update_ticket(done["key"], {"status": "done"})
        left = self.ticket(target_release="1.2.4", title="unfinished")
        out = self.store.ship_release("app", "1.2.4", {"carry_over_to": "1.2.5"}, actor="rm")
        self.assertEqual(out["project_version"], "1.2.4")
        self.assertEqual(out["unfinished"], [left["key"]])
        self.assertEqual(self.store.get_ticket(left["key"])["target_release"], "1.2.5")
        with self.assertRaises(Conflict):
            self.store.ship_release("app", "1.2.4", {})

    def test_ship_refuses_unfinished_without_carry_or_force(self):
        self.store.create_release("app", {"version": "1.3.0", "status": "in_progress"})
        a = self.ticket(target_release="1.3.0")
        b = self.ticket(target_release="1.3.0", status="blocked")
        done = self.ticket(target_release="1.3.0")
        self.store.update_ticket(done["key"], {"status": "done"})
        with self.assertRaises(Conflict) as cm:
            self.store.ship_release("app", "1.3.0", {}, actor="rm")
        msg = str(cm.exception)
        self.assertIn(f"2 unfinished tickets ({a['key']}, {b['key']})", msg)
        self.assertIn("--carry-over-to", msg)
        self.assertIn("--force", msg)
        # nothing was written
        self.assertEqual(self.store.get_project("app")["version"], "1.2.3")
        rel = next(r for r in self.store.list_releases("app") if r["version"] == "1.3.0")
        self.assertEqual((rel["status"], rel["released_at"]), ("in_progress", None))
        self.assertEqual(self.store.get_ticket(a["key"])["target_release"], "1.3.0")
        with self.assertRaises(Invalid):
            self.store.ship_release("app", "1.3.0", {"force": "yes"})

    def test_ship_unknown_version_is_404_even_with_unfinished_tickets(self):
        self.ticket(target_release="1.3.0")
        with self.assertRaises(NotFound):
            self.store.ship_release("app", "1.3.0", {})
        self.assertEqual(self.store.get_project("app")["version"], "1.2.3")

    def test_ship_force_leaves_unfinished_in_place(self):
        self.store.create_release("app", {"version": "1.3.0"})
        left = self.ticket(target_release="1.3.0")
        out = self.store.ship_release("app", "1.3.0", {"force": True}, actor="rm")
        self.assertEqual((out["project_version"], out["unfinished"], out["carried_over_to"]),
                         ("1.3.0", [left["key"]], None))
        self.assertEqual(out["release"]["status"], "released")
        self.assertEqual(self.store.get_ticket(left["key"])["target_release"], "1.3.0")

    def test_ship_without_unfinished_needs_no_flag(self):
        self.store.create_release("app", {"version": "1.3.0"})
        done = self.ticket(target_release="1.3.0")
        self.store.update_ticket(done["key"], {"status": "done"})
        out = self.store.ship_release("app", "1.3.0", {})
        self.assertEqual((out["project_version"], out["unfinished"]), ("1.3.0", []))

    def test_ship_older_version_does_not_downgrade(self):
        self.store.create_release("app", {"version": "1.0.9"})
        self.store.ship_release("app", "1.0.9", {})
        self.assertEqual(self.store.get_project("app")["version"], "1.2.3")

    def test_ship_unknown_version_is_refused(self):
        with self.assertRaisesRegex(NotFound, r"release 1\.30\.0 not found.*create=true"):
            self.store.ship_release("app", "1.30.0", {"title": "typo"})
        self.assertEqual(self.store.get_project("app")["version"], "1.2.3")
        self.assertEqual(self.store.list_releases("app"), [])
        for bad in ("yes", 1, None):
            with self.assertRaises(Invalid):
                self.store.ship_release("app", "1.30.0", {"create": bad})
        self.assertEqual(self.store.get_project("app")["version"], "1.2.3")

    def test_ship_with_create_inserts_released_release(self):
        out = self.store.ship_release("app", "1.3.0", {"create": True, "title": "Hotfix", "notes": "n"})
        self.assertEqual(out["project_version"], "1.3.0")
        self.assertEqual((out["release"]["status"], out["release"]["title"], out["release"]["notes"]),
                         ("released", "Hotfix", "n"))
        self.assertTrue(out["release"]["released_at"])
        with self.assertRaises(Conflict):
            self.store.ship_release("app", "1.3.0", {"create": True})

    def test_patchnotes(self):
        for title, type_ in (("Fix crash", "bug"), ("Add export", "feature"), ("Bump deps", "chore")):
            t = self.ticket(title=title, type=type_, target_release="1.3.0")
            self.store.update_ticket(t["key"], {"status": "done"})
        self.ticket(title="Not done", target_release="1.3.0")
        md = self.store.patchnotes("app", version="1.3.0")
        self.assertIn("## New features\n- Add export (APP-2)", md)
        self.assertIn("## Bug fixes\n- Fix crash (APP-1)", md)
        self.assertNotIn("Bump deps", md)
        self.assertNotIn("Not done", md)
        data = self.store.patchnotes("app", version="1.3.0", include_chores=True, fmt="json")
        self.assertEqual(data["ticket_count"], 3)
        self.assertIn("Maintenance", [s["heading"] for s in data["sections"]])
        self.assertFalse(data["draft"])
        self.assertEqual({t["status"] for s in data["sections"] for t in s["items"]}, {"done"})
        self.assertEqual((data["done_count"], data["not_done_count"]), (3, 0))

    def test_patchnotes_non_draft_output_unchanged(self):
        t = self.ticket(title="Fix crash", component="store", target_release="1.3.0")
        self.store.update_ticket(t["key"], {"status": "done"})
        self.ticket(title="Still open", target_release="1.3.0")
        self.assertEqual(self.store.patchnotes("app", version="1.3.0"),
                         "# app 1.3.0\n\n## Bug fixes\n- **store:** Fix crash (APP-1)\n")

    def test_patchnotes_draft(self):
        def make(title, status, **kw):
            t = self.ticket(title=title, **{"target_release": "1.3.0", **kw})
            if status != "open":
                dup = {"duplicate_of": "APP-1"} if status == "duplicate" else {}
                self.store.update_ticket(t["key"], {"status": status, **dup})
            return t["key"]
        make("Open bug", "open", component="store")              # APP-1
        make("Busy bug", "in_progress")                          # APP-2
        make("Done bug", "done")                                 # APP-3
        make("Rejected", "wontfix")                              # APP-4
        make("Dupe", "duplicate")                                # APP-5
        make("Urgent open", "open", urgency="P0")                # APP-6
        make("Chore open", "open", type="chore")                 # APP-7
        make("Elsewhere", "open", target_release="1.4.0")        # APP-8
        md = self.store.patchnotes("app", version="1.3.0", draft=True)
        self.assertTrue(md.startswith("# app 1.3.0 (draft)\n\n4 tickets: 1 done, 3 not done\n"), md)
        self.assertIn("## Bug fixes\n- Urgent open (APP-6) [open]\n- Done bug (APP-3) [done]\n"
                      "- **store:** Open bug (APP-1) [open]\n- Busy bug (APP-2) [in_progress]\n", md)
        for absent in ("Rejected", "Dupe", "Chore open", "Elsewhere"):
            self.assertNotIn(absent, md)
        data = self.store.patchnotes("app", version="1.3.0", draft=True, include_chores=True, fmt="json")
        self.assertTrue(data["draft"])
        self.assertEqual((data["done_count"], data["not_done_count"]), (1, 4))
        items = {t["key"]: t["status"] for s in data["sections"] for t in s["items"]}
        self.assertEqual(items, {"APP-1": "open", "APP-2": "in_progress", "APP-3": "done",
                                 "APP-6": "open", "APP-7": "open"})
        with self.assertRaises(Invalid):
            self.store.patchnotes("app", since="2020-01-01", draft=True)

    def test_summary(self):
        self.ticket(urgency="P0", target_release="1.2.4")
        self.ticket(urgency="P3")
        s = self.store.summary("app")
        self.assertEqual(s["active_total"], 2)
        self.assertEqual(s["active_by_urgency"]["P0"], 1)
        self.assertEqual(len(s["urgent_tickets"]), 1)
        self.assertEqual(list(s["active_by_release"]), ["1.2.4", "unscheduled"])


class TestBackup(StoreCase):
    def test_backup_verify_restore_roundtrip(self):
        self.ticket(title="keep me")
        bdir = os.path.join(self.tmp.name, "bk")
        info = backup.run_backup(self.db_path, bdir)
        self.assertTrue(os.path.exists(info["file"]))
        self.assertEqual(backup.last_backup(bdir)["file"], info["file"])
        self.assertTrue(backup.verify(info["file"])["ok"])
        self.ticket(title="lost after restore")
        self.store.close()
        out = backup.restore(info["file"], self.db_path)
        self.assertTrue(os.path.exists(out["previous_db_saved_as"]))
        restored = Store(self.db_path)
        titles = [t["title"] for t in restored.list_tickets("app", {})]
        restored.close()
        self.assertEqual(titles, ["keep me"])

    def test_retention(self):
        bdir = os.path.join(self.tmp.name, "bk")
        os.makedirs(bdir)
        names = [f"neon-202612{d:02d}T{h:02d}0000000000Z.db.gz" for d in range(1, 11) for h in (0, 6, 12, 18)]
        for n in names:
            open(os.path.join(bdir, n), "w").close()
        removed = backup.prune(bdir, keep=4, keep_days=5)
        left = backup.list_backups(bdir)
        self.assertEqual(len(left), 4 + 4)  # 4 newest (one day) + newest of 4 more days
        self.assertEqual(len(removed), 40 - 8)


class TestHTTP(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(cls.tmp.name, "neon.db"),
                         token="t0ken", backup_dir=os.path.join(cls.tmp.name, "bk"),
                         backup_max_age_hours=13, min_free_mb=1, max_body_bytes=4096)
        cls.httpd = make_server(cls.cfg)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def call(self, method, path, body=None, token="t0ken"):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Content-Type", "application/json")
        req.add_header("X-Neon-Actor", "tester")
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req) as r:
                raw = r.read().decode()
                return r.status, json.loads(raw) if "json" in r.headers["Content-Type"] else raw
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def test_ops_endpoints_need_no_auth(self):
        self.assertEqual(self.call("GET", "/healthz", token=None)[0], 200)
        status, body = self.call("GET", "/readyz", token=None)
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "degraded")  # no backup yet
        self.assertEqual(body["checks"]["database"]["status"], "ok")

    def test_auth_required(self):
        self.assertEqual(self.call("GET", "/api/v1/projects", token=None)[0], 401)
        self.assertEqual(self.call("GET", "/api/v1/projects", token="wrong")[0], 401)

    def test_full_flow_and_errors(self):
        self.assertEqual(self.call("POST", "/api/v1/projects", {"slug": "web", "key_prefix": "WEB"})[0], 201)
        status, t = self.call("POST", "/api/v1/projects/web/tickets",
                              {"title": "x", "type": "bug", "urgency": "P1", "target_release": "0.0.1"})
        self.assertEqual((status, t["key"]), (201, "WEB-1"))
        self.assertEqual(self.call("POST", "/api/v1/tickets/WEB-1/comments", {"body": "hi"})[1]["comments"][0]
                         ["actor"], "admin (via tester)")  # NEON-9: actor derived from token
        self.assertEqual(self.call("PATCH", "/api/v1/tickets/web-1", {"status": "done"})[1]["status"], "done")
        status, md = self.call("GET", "/api/v1/projects/web/patchnotes?version=0.0.1")
        self.assertIn("- x (WEB-1)", md)
        self.call("POST", "/api/v1/projects/web/tickets",
                  {"title": "y", "type": "feature", "urgency": "P2", "target_release": "0.0.1"})
        status, md = self.call("GET", "/api/v1/projects/web/patchnotes?version=0.0.1&draft=true")
        self.assertIn("(draft)", md)
        self.assertIn("- y (WEB-2) [open]", md)
        status, data = self.call("GET", "/api/v1/projects/web/patchnotes?version=0.0.1&draft=1&format=json")
        self.assertEqual((data["draft"], data["done_count"], data["not_done_count"]), (True, 1, 1))
        status, err = self.call("GET", "/api/v1/projects/web/patchnotes?since=2020-01-01&draft=yes")
        self.assertEqual(status, 400)
        self.assertIn("draft", json.dumps(err))
        self.assertEqual(self.call("GET", "/api/v1/projects/nope")[0], 404)
        status, err = self.call("POST", "/api/v1/projects/web/releases/0.0.1/ship", {})
        self.assertEqual(status, 404)
        self.assertIn("create=true", err["error"])
        self.assertEqual(self.call("POST", "/api/v1/projects/web/releases/0.0.1/ship", {"create": "yes"})[0], 400)
        self.assertEqual(self.call("GET", "/api/v1/projects/web")[1]["version"], "0.0.0")
        status, err = self.call("POST", "/api/v1/projects/web/releases/0.0.1/ship", {"create": True})
        self.assertEqual(status, 409)  # WEB-2 is still open (NEON-2 guard)
        status, shipped = self.call("POST", "/api/v1/projects/web/releases/0.0.1/ship",
                                    {"create": True, "carry_over_to": "0.0.2"})
        self.assertEqual((status, shipped["project_version"], shipped["carried_over_to"]), (200, "0.0.1", "0.0.2"))
        self.assertEqual(self.call("POST", "/api/v1/projects/web/tickets", {"title": "x"})[0], 400)
        self.assertEqual(self.call("DELETE", "/api/v1/projects/web")[0], 405)
        self.assertEqual(self.call("POST", "/api/v1/projects", {"slug": "y" * 10, "brief": "z" * 5000})[0], 400)

    def test_ship_unfinished_http(self):
        self.assertEqual(self.call("POST", "/api/v1/projects", {"slug": "shop", "key_prefix": "SHOP"})[0], 201)
        status, t = self.call("POST", "/api/v1/projects/shop/tickets",
                              {"title": "x", "type": "bug", "urgency": "P1", "target_release": "1.3.0"})
        self.assertEqual(status, 201)
        self.assertEqual(self.call("POST", "/api/v1/projects/shop/releases", {"version": "1.3.0"})[0], 201)
        status, err = self.call("POST", "/api/v1/projects/shop/releases/1.3.0/ship", {})
        self.assertEqual(status, 409)
        self.assertIn(t["key"], json.dumps(err))
        self.assertEqual(self.call("POST", "/api/v1/projects/shop/releases/1.3.0/ship", {"force": 1})[0], 400)
        status, out = self.call("POST", "/api/v1/projects/shop/releases/1.3.0/ship", {"force": True})
        self.assertEqual((status, out["unfinished"]), (200, [t["key"]]))


class TestCLI(unittest.TestCase):
    def test_parse_since(self):
        self.assertTrue(cli.parse_since("24h").endswith("Z"))
        self.assertEqual(cli.parse_since("2026-01-31"), "2026-01-31T00:00:00.000Z")
        self.assertIsNone(cli.parse_since(None))
        with self.assertRaises(SystemExit):
            cli.parse_since("yesterday-ish")

    def test_release_ship_create_flag(self):
        calls = []
        with mock.patch.object(cli.Client, "request", lambda _c, *a: calls.append(a)):
            for extra in ([], ["--create"]):
                cli.run(["--url", "http://127.0.0.1:1", "-p", "app", "release", "ship", "1.0.0", *extra])
        self.assertEqual(calls, [("POST", "/api/v1/projects/app/releases/1.0.0/ship", {}),
                                 ("POST", "/api/v1/projects/app/releases/1.0.0/ship", {"create": True})])

    def test_release_ship_force_flag(self):
        args = cli.build_parser().parse_args(["release", "ship", "1.3.0", "--force"])
        self.assertTrue(args.force)
        self.assertFalse(cli.build_parser().parse_args(["release", "ship", "1.3.0"]).force)

    def test_patchnotes_draft_requires_version(self):
        with self.assertRaises(SystemExit) as cm:
            cli.run(["--url", "http://127.0.0.1:9", "-p", "app", "patchnotes", "--since", "7d", "--draft"])
        self.assertIn("--draft requires --version", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
