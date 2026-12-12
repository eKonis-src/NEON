"""NEON-84: supported remote access. NEON_PUBLIC_URL (validated, https unless loopback/forced), refusing a
non-loopback bind over plain HTTP, printed URLs (neon ui, /version, /readyz, health probe) using the
public URL, and the installer's --public-url validation."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from neon import cli, health, server  # noqa: E402
from neon.config import Config, is_loopback_host, parse_public_url  # noqa: E402
from neon.server import make_server  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
ADMIN = "admin-secret"


def cfg_for(tmp, **kw):
    base = dict(host="127.0.0.1", port=0, db_path=os.path.join(tmp, "neon.db"), token=ADMIN,
                backup_dir=os.path.join(tmp, "bk"), backup_max_age_hours=13, min_free_mb=1,
                max_body_bytes=4096)
    return Config(**{**base, **kw})


class TestPublicURL(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(parse_public_url("https://Neon.Example.com/"), "https://neon.example.com")
        self.assertEqual(parse_public_url(" https://neon.example.com:8443 "), "https://neon.example.com:8443")
        self.assertEqual(parse_public_url("https://box.tail1234.ts.net"), "https://box.tail1234.ts.net")
        self.assertEqual(parse_public_url("http://127.0.0.1:6366"), "http://127.0.0.1:6366")  # SSH tunnel
        self.assertEqual(parse_public_url("http://localhost:6366"), "http://localhost:6366")
        self.assertIsNone(parse_public_url(""))
        self.assertIsNone(parse_public_url(None))

    def test_https_required_off_loopback(self):
        for url in ("http://neon.example.com", "http://10.0.0.5:6366", "http://100.64.1.2"):
            with self.assertRaisesRegex(ValueError, "must use https://"):
                parse_public_url(url)
        self.assertEqual(parse_public_url("http://10.0.0.5:6366", allow_insecure_http=True), "http://10.0.0.5:6366")

    def test_rejects_malformed(self):
        for bad in ("neon.example.com", "ftp://neon.example.com", "https://", "https://neon.example.com/neon",
                    "https://neon.example.com/?a=1", "https://neon.example.com/#x", "https://u:p@neon.example.com",
                    "https://neon.example.com:99999", "javascript:alert(1)"):
            with self.assertRaises(ValueError, msg=bad):
                parse_public_url(bad)

    def test_from_env(self):
        cfg = Config.from_env({"NEON_PUBLIC_URL": "https://neon.example.com"})
        self.assertEqual((cfg.public_url, cfg.public_host), ("https://neon.example.com", "neon.example.com"))
        with self.assertRaises(ValueError):
            Config.from_env({"NEON_PUBLIC_URL": "http://neon.example.com"})
        forced = Config.from_env({"NEON_PUBLIC_URL": "http://neon.example.com", "NEON_ALLOW_INSECURE_HTTP": "1"})
        self.assertEqual(forced.public_url, "http://neon.example.com")
        self.assertTrue(forced.allow_insecure_http)
        self.assertIsNone(Config.from_env({}).public_url)
        self.assertIsNone(Config.from_env({}).public_host)

    def test_backup_job_ignores_bad_public_url(self):
        cfg = Config.from_env({"NEON_PUBLIC_URL": "http://typo"}, webhooks=False)
        self.assertIsNone(cfg.public_url)

    def test_loopback(self):
        for h in ("127.0.0.1", "127.1.2.3", "::1", "[::1]", "localhost", "LOCALHOST", "neon.localhost"):
            self.assertTrue(is_loopback_host(h), h)
        for h in ("", "0.0.0.0", "::", "10.0.0.1", "neon.example.com", "localhost.example.com", None):
            self.assertFalse(is_loopback_host(h), h)


class TestBind(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_loopback_bind_is_fine(self):
        for host in ("127.0.0.1", "localhost", "::1"):
            self.assertIsNone(cfg_for(self.tmp.name, host=host).bind_error())
            self.assertIsNone(cfg_for(self.tmp.name, host=host, token=None).bind_error())

    def test_non_loopback_plain_http_refused(self):
        for host in ("0.0.0.0", "", "10.0.0.5", "::"):
            err = cfg_for(self.tmp.name, host=host).bind_error()
            self.assertIn("over plain HTTP", err, host)
            self.assertIn("NEON_ALLOW_INSECURE_HTTP", err)

    def test_forced(self):
        self.assertIsNone(cfg_for(self.tmp.name, host="0.0.0.0", allow_insecure_http=True).bind_error())

    def test_token_still_required_even_when_forced(self):
        err = cfg_for(self.tmp.name, host="0.0.0.0", token=None, allow_insecure_http=True).bind_error()
        self.assertIn("without NEON_TOKEN", err)

    def run_main(self, env):
        full = {"NEON_DB": os.path.join(self.tmp.name, "neon.db"), "NEON_BACKUP_DIR": self.tmp.name,
                "NEON_TOKEN": ADMIN, "NEON_PORT": "0", **env}
        with mock.patch.dict(os.environ, full, clear=True), mock.patch.object(server, "make_server") as ms, \
                mock.patch.object(server.logging, "basicConfig"), self.assertLogs("neon", level="ERROR") as logs:
            code = server.main()
        ms.assert_not_called()  # refused before binding anything
        return code, "\n".join(logs.output)

    def test_main_refuses_public_bind(self):
        code, out = self.run_main({"NEON_HOST": "0.0.0.0"})
        self.assertEqual(code, 2)
        self.assertIn("refusing to listen on 0.0.0.0 over plain HTTP", out)

    def test_main_refuses_http_public_url(self):
        code, out = self.run_main({"NEON_PUBLIC_URL": "http://neon.example.com"})
        self.assertEqual(code, 2)
        self.assertIn("NEON_PUBLIC_URL must use https://", out)


class PublicServerCase(unittest.TestCase):
    public_url = "https://neon.example.com"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.httpd = make_server(cfg_for(cls.tmp.name, public_url=cls.public_url))
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def get(self, path, token=None, headers=None):
        req = urllib.request.Request(self.url + path, headers=headers or {})
        if token:
            req.add_header("Authorization", f"Bearer {token}")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())


class TestPublicURLOverHTTP(PublicServerCase):
    def test_version_and_readyz_report_public_url(self):
        self.assertEqual(self.get("/version")[1]["public_url"], self.public_url)
        self.assertEqual(self.get("/readyz")[1]["public_url"], self.public_url)

    def test_proxied_request_needs_token(self):
        """What Caddy forwards: Host = the public name, X-Forwarded-* set. Token → 200, none → 401."""
        proxied = {"Host": "neon.example.com", "X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.7"}
        self.assertEqual(self.get("/api/v1/projects", headers=proxied)[0], 401)
        self.assertEqual(self.get("/api/v1/projects", token="wrong", headers=proxied)[0], 401)
        self.assertEqual(self.get("/api/v1/projects", token=ADMIN, headers=proxied)[0], 200)

    def run_ui(self, url, *extra):
        with mock.patch.object(cli, "load_config", return_value={}), redirect_stderr(io.StringIO()):
            return cli.run(["--url", url, "--token", "neon_abc", "-p", "myapp", "ui", *extra])

    def test_neon_ui_on_server_uses_public_url(self):
        self.assertEqual(self.run_ui(self.url), "https://neon.example.com/#/myapp/dashboard?token=neon_abc")
        self.assertEqual(self.run_ui(self.url, "--no-token"), "https://neon.example.com/#/myapp/dashboard")

    def test_neon_ui_remote_client_keeps_its_own_url(self):
        with mock.patch.object(cli.Client, "request", side_effect=AssertionError("no request expected")):
            link = self.run_ui("https://other.example.org", "--no-token")
        self.assertEqual(link, "https://other.example.org/#/myapp/dashboard")

    def test_neon_ui_falls_back_when_server_down(self):
        with mock.patch.object(cli.Client, "request", side_effect=SystemExit("down")):
            self.assertEqual(self.run_ui("http://127.0.0.1:1", "--no-token"), "http://127.0.0.1:1/#/myapp/dashboard")

    def test_health_probe_checks_public_url(self):
        # The public URL points at this very server (as a proxy would).
        ok = health.probe_public(self.url)
        self.assertEqual(ok["status"], "ok")
        bad = health.probe_public("http://127.0.0.1:1")
        self.assertEqual(bad["status"], "degraded")
        self.assertIn("error", bad)

    def test_health_main_degrades_but_never_restarts_on_public_failure(self):
        out = io.StringIO()
        with mock.patch.object(health.subprocess, "run") as run, mock.patch("sys.stderr", out), \
                mock.patch("sys.stdout", out):
            code = health.main(["--url", self.url, "--public-url", "http://127.0.0.1:1", "--retries", "1",
                                "--restart-unit", "neon.service"])
        self.assertEqual(code, 1)
        run.assert_not_called()
        details = json.loads(out.getvalue())
        self.assertEqual(details["public"]["status"], "degraded")


class TestServerWithoutPublicURL(PublicServerCase):
    public_url = None

    def test_no_public_url_key(self):
        self.assertNotIn("public_url", self.get("/version")[1])
        self.assertNotIn("public_url", self.get("/readyz")[1])

    def test_neon_ui_keeps_configured_url(self):
        with mock.patch.object(cli, "load_config", return_value={}):
            link = cli.run(["--url", self.url, "-p", "myapp", "ui", "--no-token"])
        self.assertEqual(link, f"{self.url}/#/myapp/dashboard")


class TestInstaller(unittest.TestCase):
    """Only the argument checks, which run before the root check (the full install needs systemd)."""

    def install(self, *args, env=None):
        return subprocess.run(["bash", os.path.join(ROOT, "scripts", "install.sh"), *args], capture_output=True,
                              text=True, env={**os.environ, "NEON_ALLOW_INSECURE_HTTP": "", **(env or {})})

    def test_rejects_plain_http_public_url(self):
        r = self.install("--public-url", "http://neon.example.com")
        self.assertEqual(r.returncode, 1)
        self.assertIn("NEON_PUBLIC_URL must use https://", r.stderr)

    def test_rejects_path_and_unknown_option(self):
        r = self.install("--public-url=https://neon.example.com/neon")
        self.assertEqual(r.returncode, 1)
        self.assertIn("scheme://host[:port] only", r.stderr)
        r = self.install("--bogus")
        self.assertEqual(r.returncode, 2)
        r = self.install("--public-url")
        self.assertEqual(r.returncode, 2)

    def test_help(self):
        r = self.install("--help")
        self.assertEqual(r.returncode, 0)
        self.assertIn("--public-url", r.stdout)

    def test_caddyfile_template(self):
        with open(os.path.join(ROOT, "deploy", "caddy", "Caddyfile")) as f:
            text = f.read()
        self.assertRegex(text, r"(?m)^neon\.example\.com \{$")  # install.sh substitutes this line
        self.assertIn("reverse_proxy 127.0.0.1:6366", text)
        self.assertIn("respond /metrics 404", text)


if __name__ == "__main__":
    unittest.main()
