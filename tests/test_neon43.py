"""NEON-43: CSRF / DNS-rebinding protection (Content-Type, Origin and Host checks)."""
from __future__ import annotations

import http.client
import io
import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from neon import cli  # noqa: E402
from neon.config import Config, host_name, parse_allowed_hosts  # noqa: E402
from neon.server import make_server  # noqa: E402
from neon.store import Store  # noqa: E402


class TestConfig(unittest.TestCase):
    def test_parse_allowed_hosts(self):
        self.assertEqual(parse_allowed_hosts(None), ())
        self.assertEqual(parse_allowed_hosts(" Neon.Example.com , neon.lan:8443,[fd00::1]:6366, *"),
                         ("neon.example.com", "neon.lan", "fd00::1", "*"))
        self.assertEqual(Config.from_env({"NEON_ALLOWED_HOSTS": "a.example"}).allowed_hosts, ("a.example",))
        for bad in ("https://neon.example.com", "neon.example.com/x", "a b", "host:port"):
            with self.assertRaises(ValueError, msg=bad):
                parse_allowed_hosts(bad)

    def test_host_name(self):
        for raw, want in (("127.0.0.1:6366", "127.0.0.1"), ("LOCALHOST", "localhost"), ("[::1]:80", "::1"),
                          ("localhost.:1", "localhost"), ("::1", "::1"), ("[::1", None), ("a:b", None),
                          ("", None), ("[::1]x", None)):
            self.assertEqual(host_name(raw), want, raw)


class ServerCase(unittest.TestCase):
    TOKEN: str | None = None
    ALLOWED: tuple[str, ...] = ()
    PUBLIC: str | None = None

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = os.path.join(cls.tmp.name, "neon.db")
        cls.cfg = Config(host="127.0.0.1", port=0, db_path=cls.db, token=cls.TOKEN,
                         backup_dir=os.path.join(cls.tmp.name, "bk"), backup_max_age_hours=13, min_free_mb=1,
                         max_body_bytes=65536, allowed_hosts=cls.ALLOWED, public_url=cls.PUBLIC)
        cls.httpd = make_server(cls.cfg)
        cls.port = cls.httpd.server_address[1]
        cls.url = f"http://127.0.0.1:{cls.port}"
        threading.Thread(target=cls.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        Store(cls.db).create_project({"slug": "app", "key_prefix": "APP"}, "test")

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def call(self, method, path, body=None, headers=None, raw: bytes | None = None):
        """Request with full control of the Host header; returns (status, parsed body)."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        hdrs = {"Host": f"127.0.0.1:{self.port}"}
        if self.TOKEN:
            hdrs["Authorization"] = f"Bearer {self.TOKEN}"
        if body is not None:
            raw = json.dumps(body).encode()
            hdrs["Content-Type"] = "application/json"
        hdrs.update(headers or {})
        hdrs = {k: v for k, v in hdrs.items() if v is not None}
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        for k, v in hdrs.items():
            conn.putheader(k, v)
        if raw is not None:
            conn.putheader("Content-Length", str(len(raw)))
        conn.endheaders(raw)
        resp = conn.getresponse()
        data = resp.read()
        try:
            return resp.status, json.loads(data)
        except ValueError:
            return resp.status, data

    def ticket_count(self):
        return len(Store(self.db).list_tickets("app", {}))


class TestDevMode(ServerCase):
    """No NEON_TOKEN: the documented localhost development mode."""

    def test_text_plain_post_415(self):
        before = self.ticket_count()
        raw = json.dumps({"title": "csrf", "type": "bug", "urgency": "P3"}).encode()
        for ctype in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x", None):
            status, body = self.call("POST", "/api/v1/projects/app/tickets", raw=raw,
                                     headers={"Content-Type": ctype})
            self.assertEqual(status, 415, ctype)
            self.assertIn("application/json", body["error"])
        status, _ = self.call("POST", "/api/v1/projects", raw=b"", headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)  # even with an empty body
        self.assertEqual(self.ticket_count(), before)

    def test_json_post_ok_with_charset(self):
        raw = json.dumps({"title": "ok", "type": "bug", "urgency": "P3"}).encode()
        status, body = self.call("POST", "/api/v1/projects/app/tickets", raw=raw,
                                 headers={"Content-Type": "Application/JSON; charset=utf-8"})
        self.assertEqual(status, 201, body)

    def test_bodyless_post_without_content_type_ok(self):
        status, body = self.call("POST", "/api/v1/tokens", body={"name": "bot"})
        self.assertEqual(status, 201, body)
        status, body = self.call("POST", "/api/v1/tokens/bot/rotate")  # what the CLI sends: no body, no type
        self.assertEqual(status, 200, body)

    def test_foreign_origin_403(self):
        before = self.ticket_count()
        for origin in ("https://evil.example", "null", f"http://localhost:{self.port}",
                       f"http://127.0.0.1:{self.port + 1}", "file://"):
            status, body = self.call("POST", "/api/v1/projects/app/tickets",
                                     {"title": "csrf", "type": "bug", "urgency": "P3"}, {"Origin": origin})
            self.assertEqual(status, 403, origin)
            self.assertIn("cross-origin", body["error"])
            status, _ = self.call("GET", "/api/v1/projects", headers={"Origin": origin})
            self.assertEqual(status, 403, origin)
        self.assertEqual(self.ticket_count(), before)

    def test_same_origin_web_ui_write_ok(self):
        status, body = self.call("PATCH", "/api/v1/projects/app", {"state": "ui edit"},
                                 {"Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(status, 200, body)
        status, body = self.call("PATCH", "/api/v1/projects/app", {"state": "ui edit 2"},
                                 {"Origin": f"http://localhost:{self.port}", "Host": f"localhost:{self.port}"})
        self.assertEqual(status, 200, body)

    def test_unknown_host_421(self):
        for host in ("evil.example", f"evil.example:{self.port}", "127.0.0.1.evil.example", "[::2]:1", "a:b"):
            status, body = self.call("GET", "/api/v1/projects", headers={"Host": host})
            self.assertEqual(status, 421, host)
            self.assertIn("NEON_ALLOWED_HOSTS", body["error"])
            self.assertEqual(self.call("GET", "/metrics", headers={"Host": host})[0], 421)
            self.assertEqual(self.call("GET", "/", headers={"Host": host})[0], 421)

    def test_loopback_hosts_ok(self):
        for host in (f"127.0.0.1:{self.port}", "localhost", f"LocalHost:{self.port}", f"[::1]:{self.port}"):
            self.assertEqual(self.call("GET", "/api/v1/projects", headers={"Host": host})[0], 200, host)

    def test_no_host_header_ok(self):  # HTTP/1.0 tools; never a browser
        self.assertEqual(self.call("GET", "/healthz", headers={"Host": None})[0], 200)

    def test_web_ui_static_and_api_get(self):
        status, body = self.call("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<html", body.lower())
        self.assertEqual(self.call("GET", "/api/v1/meta")[0], 200)

    def test_cli_works(self):
        out = io.StringIO()
        env = {"NEON_URL": self.url, "NEON_TOKEN": "", "NEON_PROJECT": "app", "NEON_ACTOR": "dev",
               "NEON_CONFIG": os.path.join(self.tmp.name, "none.json"), "NEON_FORMAT": "json"}
        with mock.patch.dict(os.environ, env), redirect_stdout(out):
            self.assertEqual(cli.main(["ticket", "create", "--title", "from cli", "--type", "bug",
                                       "--urgency", "P3"]), 0)
            key = json.loads(out.getvalue())["key"]
            self.assertEqual(cli.main(["ticket", "comment", key, "hi"]), 0)
            self.assertEqual(cli.main(["token", "create", "clibot"]), 0)
            self.assertEqual(cli.main(["token", "revoke", "clibot"]), 0)


class TestTokenMode(ServerCase):
    """With NEON_TOKEN and no NEON_ALLOWED_HOSTS: existing deployments behave as before."""
    TOKEN = "t0ken"

    def test_any_host_and_origin_and_content_type(self):
        status, _ = self.call("GET", "/api/v1/projects", headers={"Host": "neon.example.com"})
        self.assertEqual(status, 200)
        raw = json.dumps({"title": "curl -d", "type": "bug", "urgency": "P3"}).encode()
        status, body = self.call("POST", "/api/v1/projects/app/tickets", raw=raw,
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "Origin": "https://neon.example.com", "Host": "127.0.0.1:6366"})
        self.assertEqual(status, 201, body)

    def test_auth_still_required(self):
        self.assertEqual(self.call("GET", "/api/v1/projects", headers={"Authorization": None})[0], 401)


class TestTokenModeAllowedHosts(ServerCase):
    """NEON_ALLOWED_HOSTS set with a token: the Host allow-list applies (e.g. to keep /metrics from
    being read through DNS rebinding); Origin / Content-Type rules stay dev-mode only."""
    TOKEN = "t0ken"
    ALLOWED = ("neon.example.com",)

    def test_allowed(self):
        for host in ("neon.example.com", "NEON.example.com:443", f"127.0.0.1:{self.port}", "localhost"):
            self.assertEqual(self.call("GET", "/api/v1/projects", headers={"Host": host})[0], 200, host)

    def test_rebinding_host_421_even_for_open_metrics(self):
        self.assertEqual(self.call("GET", "/metrics", headers={"Host": "evil.example"})[0], 421)
        self.assertEqual(self.call("GET", "/metrics", headers={"Host": "neon.example.com"})[0], 200)

    def test_proxy_origin_not_checked(self):
        status, body = self.call("PATCH", "/api/v1/projects/app", {"state": "x"},
                                 {"Origin": "https://neon.example.com", "Host": "127.0.0.1:6366"})
        self.assertEqual(status, 200, body)


class TestPublicUrlHost(ServerCase):
    """NEON_PUBLIC_URL (NEON-84) turns the allow-list on with its host accepted, no NEON_ALLOWED_HOSTS needed."""
    TOKEN = "t0ken"
    PUBLIC = "https://neon.example.org"

    def test_public_host_and_loopback_allowed(self):
        for host in ("neon.example.org", "neon.example.org:443", f"127.0.0.1:{self.port}", "localhost"):
            self.assertEqual(self.call("GET", "/api/v1/projects", headers={"Host": host})[0], 200, host)

    def test_other_host_421(self):
        self.assertEqual(self.call("GET", "/metrics", headers={"Host": "evil.example"})[0], 421)


class TestWildcard(ServerCase):
    ALLOWED = ("*",)

    def test_any_host_but_origin_and_type_still_checked(self):
        self.assertEqual(self.call("GET", "/api/v1/projects", headers={"Host": "dev.box"})[0], 200)
        self.assertEqual(self.call("PATCH", "/api/v1/projects/app", {"state": "x"},
                                   {"Host": "dev.box", "Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.call("PATCH", "/api/v1/projects/app", {"state": "x"},
                                   {"Host": "dev.box", "Origin": "http://dev.box"})[0], 200)


if __name__ == "__main__":
    unittest.main()
