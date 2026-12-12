"""NEON-92: GET /api/v1/me and `neon whoami`."""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon59 import HTTPCase  # noqa: E402

from neon import __version__, cli  # noqa: E402
from neon.config import Config  # noqa: E402
from neon.server import make_server  # noqa: E402


class TestMe(HTTPCase):
    def test_admin_token(self):
        status, me, _ = self.call("GET", "/api/v1/me", actor=None)
        self.assertEqual(status, 200)
        self.assertEqual(me, {"actor": "admin", "name": "admin", "token_name": None, "auth": "admin",
                              "is_admin": True, "server_version": __version__})

    def test_admin_token_with_actor_header(self):
        me = self.call("GET", "/api/v1/me", actor="claude")[1]
        self.assertEqual((me["actor"], me["name"], me["auth"], me["is_admin"]),
                         ("admin (via claude)", "claude", "admin", True))

    def test_per_actor_token(self):
        tok = self.call("POST", "/api/v1/tokens", {"name": "alice"})[1]["token"]
        me = self.call("GET", "/api/v1/me", token=tok, actor=None)[1]
        self.assertEqual(me, {"actor": "alice", "name": "alice", "token_name": "alice", "auth": "token",
                              "is_admin": False, "server_version": __version__})
        me = self.call("GET", "/api/v1/me", token=tok, actor="claude")[1]
        self.assertEqual((me["actor"], me["name"], me["token_name"]), ("alice (via claude)", "alice", "alice"))

    def test_bad_or_missing_token_is_401(self):
        self.assertEqual(self.call("GET", "/api/v1/me", token=None)[0], 401)
        self.assertEqual(self.call("GET", "/api/v1/me", token="neon_nope")[0], 401)
        tok = self.call("POST", "/api/v1/tokens", {"name": "bob"})[1]["token"]
        self.call("POST", "/api/v1/tokens/bob/revoke", {})
        self.assertEqual(self.call("GET", "/api/v1/me", token=tok)[0], 401)

    def test_name_matches_claim_default(self):
        tok = self.call("POST", "/api/v1/tokens", {"name": "carol"})[1]["token"]
        name = self.call("GET", "/api/v1/me", token=tok, actor="claude")[1]["name"]
        t = self.call("POST", f"/api/v1/tickets/{self.key}/claim", {}, token=tok, actor="claude")[1]
        self.assertEqual(t["assignee"], name)


class TestMeNoAuth(unittest.TestCase):
    """Localhost development: no NEON_TOKEN at all."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(self.tmp.name, "neon.db"), token=None,
                     backup_dir=os.path.join(self.tmp.name, "bk"), backup_max_age_hours=13, min_free_mb=1,
                     max_body_bytes=65536)
        self.httpd = make_server(cfg)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def get(self, actor=None):
        req = urllib.request.Request(self.url + "/api/v1/me")
        if actor:
            req.add_header("X-Neon-Actor", actor)
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    def test_no_auth(self):
        self.assertEqual(self.get(), {"actor": "anonymous", "name": "anonymous", "token_name": None,
                                      "auth": "none", "is_admin": True, "server_version": __version__})
        me = self.get("dev")
        self.assertEqual((me["actor"], me["name"]), ("dev", "dev"))


class TestWhoamiCLI(HTTPCase):
    def neon(self, *argv, **env_over):
        out = io.StringIO()
        env = {"NEON_URL": self.url + "/", "NEON_TOKEN": "t0ken", "NEON_PROJECT": "app", "NEON_ACTOR": "cli-agent",
               "NEON_CONFIG": os.path.join(self.tmp.name, "none.json"), **env_over}
        with mock.patch.dict(os.environ, env), mock.patch.object(cli, "CONFIG_PATH", env["NEON_CONFIG"]), \
                redirect_stdout(out):
            code = cli.main(list(argv))
        return code, json.loads(out.getvalue())

    def test_whoami_admin(self):
        code, me = self.neon("whoami")
        self.assertEqual(code, 0)
        self.assertEqual((me["actor"], me["name"], me["auth"], me["is_admin"]),
                         ("admin (via cli-agent)", "cli-agent", "admin", True))
        self.assertEqual((me["url"], me["default_project"], me["server_version"]), (self.url, "app", __version__))

    def test_whoami_per_actor(self):
        tok = self.call("POST", "/api/v1/tokens", {"name": "alice"})[1]["token"]
        _, me = self.neon("whoami", NEON_TOKEN=tok, NEON_ACTOR="alice")
        self.assertEqual((me["actor"], me["token_name"], me["auth"], me["is_admin"]),
                         ("alice", "alice", "token", False))

    def test_whoami_bad_token_fails(self):
        with self.assertRaises(SystemExit) as cm:
            self.neon("whoami", NEON_TOKEN="wrong")
        self.assertIn("401", str(cm.exception.code))


if __name__ == "__main__":
    unittest.main()
