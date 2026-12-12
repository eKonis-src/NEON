"""NEON-45: the CLI must not forward the bearer token on a cross-host or scheme-downgrade redirect,
and warns when talking plain http:// to a non-loopback host."""
from __future__ import annotations

import http.server
import io
import json
import os
import sys
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from neon import cli  # noqa: E402


class Recorder(http.server.BaseHTTPRequestHandler):
    """Answers every request with JSON and records (path, Authorization) per request.
    Paths under /go/<url-encoded target> redirect (302, or the code in ?code=) to the target."""

    def log_message(self, *a):
        pass

    def _handle(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.server.seen.append((self.command, self.path, self.headers.get("Authorization")))
        if self.path.startswith("/go/"):
            target = self.server.redirects[self.path]
            self.send_response(self.server.code)
            self.send_header("Location", target)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps({"ok": True, "path": self.path}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PATCH = _handle


def start_server():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Recorder)
    srv.seen, srv.redirects, srv.code = [], {}, 302
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


class RedirectCase(unittest.TestCase):
    def setUp(self):
        self.origin = start_server()   # the configured NEON URL (127.0.0.1)
        self.other = start_server()    # another host/port
        for s in (self.origin, self.other):
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
        self.base = f"http://127.0.0.1:{self.origin.server_address[1]}"

    def client(self):
        return cli.Client(self.base, "neon_SECRET", "tester")

    def call(self, method, path, body=None):
        err = io.StringIO()
        with redirect_stderr(err):
            out = self.client().request(method, path, body)
        return out, err.getvalue()

    def test_cross_host_redirect_drops_authorization(self):
        # "localhost" vs "127.0.0.1" is a different host name, even though both are loopback.
        target = f"http://localhost:{self.other.server_address[1]}/api/v1/projects"
        self.origin.redirects["/go/x"] = target
        out, err = self.call("GET", "/go/x")
        self.assertEqual(out["path"], "/api/v1/projects")
        self.assertEqual(self.origin.seen, [("GET", "/go/x", "Bearer neon_SECRET")])
        self.assertEqual(self.other.seen, [("GET", "/api/v1/projects", None)])
        self.assertIn("not sending the token", err)

    def test_same_host_other_port_drops_authorization(self):
        self.origin.redirects["/go/x"] = f"http://127.0.0.1:{self.other.server_address[1]}/elsewhere"
        self.call("GET", "/go/x")
        self.assertEqual(self.other.seen, [("GET", "/elsewhere", None)])

    def test_same_origin_redirect_keeps_authorization(self):
        self.origin.redirects["/go/x"] = f"{self.base}/api/v1/projects/"
        out, err = self.call("GET", "/go/x")
        self.assertEqual(self.origin.seen[-1], ("GET", "/api/v1/projects/", "Bearer neon_SECRET"))
        self.assertEqual(err, "")

    def test_relative_redirect_keeps_authorization(self):
        self.origin.redirects["/go/x"] = "/api/v1/ok"
        self.call("GET", "/go/x")
        self.assertEqual(self.origin.seen[-1], ("GET", "/api/v1/ok", "Bearer neon_SECRET"))

    def test_post_303_cross_host_drops_authorization(self):
        self.origin.code = 303
        self.origin.redirects["/go/post"] = f"http://localhost:{self.other.server_address[1]}/landing"
        self.call("POST", "/go/post", {"title": "x"})
        self.assertEqual(self.other.seen, [("GET", "/landing", None)])

    def test_redirect_chain_never_regains_the_token(self):
        # origin -> other host -> back to origin: once dropped, it stays dropped.
        other = f"http://localhost:{self.other.server_address[1]}"
        self.origin.redirects["/go/1"] = f"{other}/go/2"
        self.other.redirects["/go/2"] = f"{self.base}/final"
        self.call("GET", "/go/1")
        self.assertEqual(self.other.seen[0][2], None)
        self.assertEqual(self.origin.seen[-1], ("GET", "/final", None))

    def test_cli_end_to_end_cross_host(self):
        target = f"http://localhost:{self.other.server_address[1]}/api/v1/projects"
        self.origin.redirects["/go/api/v1/projects"] = target
        buf, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "load_config", return_value={}), redirect_stdout(buf), redirect_stderr(err):
            cli.main(["--url", self.base + "/go", "--token", "neon_SECRET", "project", "list", "--format", "json"])
        self.assertEqual(self.other.seen, [("GET", "/api/v1/projects", None)])
        self.assertIn("not sending the token", err.getvalue())


class TestKeepsCredentials(unittest.TestCase):
    def test_rules(self):
        k = cli.keeps_credentials
        self.assertTrue(k("https://neon.example/a", "https://neon.example/b"))
        self.assertTrue(k("https://neon.example/a", "https://NEON.example:443/b"))
        self.assertTrue(k("http://neon.example/a", "https://neon.example/a"))        # upgrade
        self.assertTrue(k("http://127.0.0.1:6366/a", "http://127.0.0.1:6366/b"))
        self.assertFalse(k("https://neon.example/a", "http://neon.example/a"))       # downgrade
        self.assertFalse(k("https://neon.example/a", "https://evil.example/a"))      # other host
        self.assertFalse(k("https://neon.example/a", "https://neon.example.evil/a"))
        self.assertFalse(k("https://neon.example/a", "https://neon.example:8443/a"))  # other port
        self.assertTrue(k("http://neon.example:6366/a", "https://neon.example/a"))   # upgrade, port may move
        self.assertTrue(k("http://neon.example:6366/a", "https://neon.example:6366/a"))
        self.assertFalse(k("https://neon.example/a", "ftp://neon.example/a"))

    def test_userinfo_trick_is_a_different_host(self):
        self.assertFalse(cli.keeps_credentials("https://neon.example/a", "https://neon.example@evil.example/a"))


class TestInsecureWarning(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"NEON_ALLOW_HTTP": ""})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_warns_for_http_to_remote_host(self):
        for url in ("http://neon.example", "http://10.0.0.5:6366", "http://[2001:db8::1]:6366"):
            self.assertIn("plain http://", cli.insecure_url_warning(url), url)

    def test_no_warning_for_https_or_loopback(self):
        for url in ("https://neon.example", "http://127.0.0.1:6366", "http://localhost:6366",
                    "http://127.0.0.2:1", "http://[::1]:6366", "http://neon.localhost"):
            self.assertIsNone(cli.insecure_url_warning(url), url)

    def test_override(self):
        with mock.patch.dict(os.environ, {"NEON_ALLOW_HTTP": "1"}):
            self.assertIsNone(cli.insecure_url_warning("http://neon.example"))

    def test_run_prints_warning_to_stderr(self):
        err = io.StringIO()
        with mock.patch.object(cli, "load_config", return_value={}), redirect_stderr(err):
            link = cli.run(["--url", "http://neon.example:6366", "ui", "--no-token"])
        self.assertTrue(link.startswith("http://neon.example:6366/"))
        self.assertIn("neon: warning: http://neon.example:6366 is plain http://", err.getvalue())


if __name__ == "__main__":
    unittest.main()
