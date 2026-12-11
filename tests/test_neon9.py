"""NEON-9: per-actor API tokens; the audit-log actor is derived from the token."""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402

from neon import cli, db  # noqa: E402
from neon.config import Config  # noqa: E402
from neon.server import make_server  # noqa: E402
from neon.store import Conflict, Invalid, NotFound, Store  # noqa: E402

ADMIN = "adm1n-t0ken"


def _all_db_text(path: str) -> str:
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return "\n".join(conn.iterdump())
    finally:
        conn.close()


class TestTokenStore(StoreCase):
    def test_create_list_never_exposes_secret(self):
        out = self.store.create_token({"name": "alice"}, actor="admin")
        self.assertEqual(set(out), {"name", "token", "created_at"})
        self.assertTrue(out["token"].startswith("neon_"))
        self.assertGreater(len(out["token"]), 40)
        listed = self.store.list_tokens()
        self.assertEqual([t["name"] for t in listed], ["alice"])
        self.assertEqual(listed[0]["created_by"], "admin")
        self.assertTrue(listed[0]["active"])
        dumped = json.dumps(listed)
        self.assertNotIn(out["token"], dumped)
        self.assertNotIn("token_hash", dumped)
        self.store.close()
        self.assertNotIn(out["token"], _all_db_text(self.db_path))
        with open(self.db_path, "rb") as f:
            self.assertNotIn(out["token"].encode(), f.read())

    def test_name_validation(self):
        for bad in ("Alice", "-x", "", "a" * 41, "a b", "admin", "anonymous", "ä"):
            with self.assertRaises(Invalid, msg=bad):
                self.store.create_token({"name": bad})
        for good in ("a", "bob.smith", "claude-ci_1", "9" * 40):
            self.store.create_token({"name": good})
        with self.assertRaises(Conflict):
            self.store.create_token({"name": "a"})

    def test_authenticate_revoke_rotate(self):
        tok = self.store.create_token({"name": "bob"})["token"]
        self.assertEqual(self.store.authenticate_token(tok), "bob")
        self.assertIsNone(self.store.authenticate_token(tok + "x"))
        self.assertIsNone(self.store.authenticate_token("nope"))
        self.assertIsNotNone(self.store.list_tokens()[0]["last_used_at"])
        new = self.store.rotate_token("bob")["token"]
        self.assertNotEqual(new, tok)
        self.assertIsNone(self.store.authenticate_token(tok))
        self.assertEqual(self.store.authenticate_token(new), "bob")
        self.assertFalse(self.store.revoke_token("bob")["active"])
        self.assertIsNone(self.store.authenticate_token(new))
        with self.assertRaises(Conflict):
            self.store.revoke_token("bob")
        with self.assertRaises(NotFound):
            self.store.revoke_token("ghost")
        with self.assertRaises(NotFound):
            self.store.rotate_token("ghost")
        # Rotating a revoked token re-activates the name with a fresh secret.
        again = self.store.rotate_token("bob")["token"]
        self.assertEqual(self.store.authenticate_token(again), "bob")
        self.assertIsNone(self.store.authenticate_token(new))

    def test_last_used_written_at_most_once_a_minute(self):
        tok = self.store.create_token({"name": "carol"})["token"]
        self.store.authenticate_token(tok)
        first = self.store.list_tokens()[0]["last_used_at"]
        self.store.authenticate_token(tok)
        self.assertEqual(self.store.list_tokens()[0]["last_used_at"], first)
        self.store.read().execute("UPDATE api_tokens SET last_used_at='2000-01-01T00:00:00.000Z'")
        self.store.authenticate_token(tok)
        self.assertGreater(self.store.list_tokens()[0]["last_used_at"], "2000-01-02")

    def test_token_changes_logged_without_secret(self):
        with self.assertLogs("neon", "INFO") as logs:
            tok = self.store.create_token({"name": "dave"}, actor="admin (via ops)")["token"]
            new = self.store.rotate_token("dave", actor="admin")["token"]
            self.store.revoke_token("dave", actor="admin")
        text = "\n".join(logs.output)
        self.assertIn("token created name=dave by=admin (via ops)", text)
        self.assertIn("token rotated name=dave by=admin", text)
        self.assertIn("token revoked name=dave by=admin", text)
        self.assertNotIn(tok, text)
        self.assertNotIn(new, text)
        self.assertEqual(self.store.events("app", limit=100)[-1]["kind"], "project_created")


class TestMigrationFromV1(unittest.TestCase):
    def test_v1_database_upgrades(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "neon.db")
            conn = db.connect(path)
            for stmt in db._split(db.MIGRATIONS[1]):
                conn.execute(stmt)
            conn.execute("PRAGMA user_version=1")
            ts = db.now()
            conn.execute("INSERT INTO projects(slug,name,key_prefix,created_at,updated_at)"
                         " VALUES ('old','Old','OLD',?,?)", (ts, ts))
            conn.close()
            store = Store(path)
            try:
                self.assertEqual(db.schema_version(store.read()), db.SCHEMA_VERSION)
                self.assertGreaterEqual(db.SCHEMA_VERSION, 2)
                self.assertEqual(store.get_project("old")["name"], "Old")
                self.assertEqual(store.list_tokens(), [])
                tok = store.create_token({"name": "alice"})["token"]
                self.assertEqual(store.authenticate_token(tok), "alice")
            finally:
                store.close()


class HTTPCase(unittest.TestCase):
    token = ADMIN

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(cls.tmp.name, "neon.db"),
                         token=cls.token, backup_dir=os.path.join(cls.tmp.name, "bk"),
                         backup_max_age_hours=13, min_free_mb=1, max_body_bytes=4096)
        cls.httpd = make_server(cls.cfg)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def call(self, method, path, body=None, token=ADMIN, actor=None):
        req = urllib.request.Request(self.url + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
        req.add_header("Content-Type", "application/json")
        if actor:
            req.add_header("X-Neon-Actor", actor)
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    def comment_actor(self, key, token, actor=None):
        status, t = self.call("POST", f"/api/v1/tickets/{key}/comments", {"body": "hi"}, token=token, actor=actor)
        self.assertEqual(status, 201, t)
        return t["comments"][-1]["actor"]


class TestTokensHTTP(HTTPCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        store = Store(cls.cfg.db_path)
        store.create_project({"slug": "web", "key_prefix": "WEB"})
        store.create_ticket("web", {"title": "x", "type": "bug", "urgency": "P2"}, actor="seed")
        store.close()

    def new_token(self, name):
        status, out = self.call("POST", "/api/v1/tokens", {"name": name})
        self.assertEqual(status, 201, out)
        self.assertEqual(set(out), {"name", "token", "created_at"})
        return out["token"]

    def test_per_actor_auth_and_actor_derivation(self):
        tok = self.new_token("alice")
        self.assertEqual(self.call("GET", "/api/v1/projects", token=tok)[0], 200)
        self.assertEqual(self.comment_actor("WEB-1", tok), "alice")
        self.assertEqual(self.comment_actor("WEB-1", tok, actor="alice"), "alice")
        self.assertEqual(self.comment_actor("WEB-1", tok, actor="claude"), "alice (via claude)")
        self.assertEqual(self.comment_actor("WEB-1", ADMIN), "admin")
        self.assertEqual(self.comment_actor("WEB-1", ADMIN, actor="bob"), "admin (via bob)")
        long = self.comment_actor("WEB-1", tok, actor="x" * 300)
        self.assertEqual(len(long), 100)
        self.assertTrue(long.startswith("alice (via xxx"))
        # The forged header no longer becomes the actor on its own.
        events = self.call("GET", "/api/v1/tickets/WEB-1/events")[1]
        self.assertNotIn("claude", [e["actor"] for e in events])

    def test_unknown_and_revoked_are_401(self):
        self.assertEqual(self.call("GET", "/api/v1/projects", token="neon_doesnotexist")[0], 401)
        tok = self.new_token("eve")
        self.assertEqual(self.call("POST", "/api/v1/tokens/eve/revoke")[0], 200)
        self.assertEqual(self.call("GET", "/api/v1/projects", token=tok)[0], 401)
        status, listed = self.call("GET", "/api/v1/tokens")
        eve = next(t for t in listed if t["name"] == "eve")
        self.assertFalse(eve["active"])
        self.assertIsNotNone(eve["revoked_at"])
        self.assertEqual(self.call("POST", "/api/v1/tokens/eve/revoke")[0], 409)
        self.assertEqual(self.call("POST", "/api/v1/tokens/nobody/revoke")[0], 404)

    def test_rotate(self):
        old = self.new_token("frank")
        status, out = self.call("POST", "/api/v1/tokens/frank/rotate")
        self.assertEqual(status, 200)
        self.assertNotEqual(out["token"], old)
        self.assertEqual(self.call("GET", "/api/v1/projects", token=old)[0], 401)
        self.assertEqual(self.comment_actor("WEB-1", out["token"]), "frank")

    def test_non_admin_gets_403_on_token_endpoints(self):
        tok = self.new_token("grace")
        self.new_token("heidi")
        for method, path, body in (("GET", "/api/v1/tokens", None), ("POST", "/api/v1/tokens", {"name": "mallory"}),
                                   ("POST", "/api/v1/tokens/heidi/revoke", {}),
                                   ("POST", "/api/v1/tokens/grace/rotate", {})):
            self.assertEqual(self.call(method, path, body, token=tok)[0], 403, path)
        self.assertEqual(self.call("GET", "/api/v1/tokens", token=None)[0], 401)
        names = {t["name"]: t["active"] for t in self.call("GET", "/api/v1/tokens")[1]}
        self.assertNotIn("mallory", names)
        self.assertTrue(names["heidi"])

    def test_validation_and_conflict(self):
        self.new_token("ivan")
        self.assertEqual(self.call("POST", "/api/v1/tokens", {"name": "ivan"})[0], 409)
        self.assertEqual(self.call("POST", "/api/v1/tokens", {"name": "Bad Name"})[0], 400)
        self.assertEqual(self.call("POST", "/api/v1/tokens", {"name": "admin"})[0], 400)
        self.assertEqual(self.call("POST", "/api/v1/tokens", {})[0], 400)

    def test_secret_not_in_list_or_db(self):
        tok = self.new_token("judy")
        status, listed = self.call("GET", "/api/v1/tokens")
        self.assertNotIn(tok, json.dumps(listed))
        self.assertNotIn("token_hash", json.dumps(listed))
        self.assertNotIn(tok, _all_db_text(self.cfg.db_path))

    def test_cli(self):
        base = ["--url", self.url, "--token", ADMIN]
        out = cli.run([*base, "token", "create", "ken"])
        self.assertTrue(out["token"].startswith("neon_"))
        self.assertIn("ken", [t["name"] for t in cli.run([*base, "token", "list"])])
        rotated = cli.run([*base, "token", "rotate", "ken"])
        self.assertNotEqual(rotated["token"], out["token"])
        self.assertFalse(cli.run([*base, "token", "revoke", "ken"])["active"])
        with self.assertRaises(SystemExit) as e:
            cli.run(["--url", self.url, "--token", rotated["token"], "token", "list"])
        self.assertIn("HTTP 401", str(e.exception))

    def test_cli_routes(self):
        calls = []
        with mock.patch.object(cli.Client, "request", lambda _c, *a: calls.append(a)):
            for argv in (["token", "list"], ["token", "create", "a.b"], ["token", "revoke", "a.b"],
                         ["token", "rotate", "a.b"]):
                cli.run(["--url", "http://127.0.0.1:1", *argv])
        self.assertEqual([c[:2] for c in calls], [("GET", "/api/v1/tokens"), ("POST", "/api/v1/tokens"),
                                                  ("POST", "/api/v1/tokens/a.b/revoke"),
                                                  ("POST", "/api/v1/tokens/a.b/rotate")])
        self.assertEqual(calls[1][2], {"name": "a.b"})


class TestAuthDisabled(HTTPCase):
    token = None

    def test_header_or_anonymous(self):
        self.call("POST", "/api/v1/projects", {"slug": "dev", "key_prefix": "DEV"}, token=None)
        self.call("POST", "/api/v1/projects/dev/tickets", {"title": "x", "type": "bug", "urgency": "P2"}, token=None)
        self.assertEqual(self.comment_actor("DEV-1", None, actor="claude"), "claude")
        self.assertEqual(self.comment_actor("DEV-1", None), "anonymous")


if __name__ == "__main__":
    unittest.main()
