"""NEON-10: optional bearer token on GET /metrics (NEON_METRICS_TOKEN)."""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from neon.config import Config  # noqa: E402
from neon.server import make_server  # noqa: E402


class MetricsServer(unittest.TestCase):
    token = "t0ken"
    metrics_token = "m3trics"

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(cls.tmp.name, "neon.db"),
                         token=cls.token, backup_dir=os.path.join(cls.tmp.name, "bk"),
                         backup_max_age_hours=13, min_free_mb=1, max_body_bytes=4096,
                         metrics_token=cls.metrics_token)
        cls.httpd = make_server(cls.cfg)
        cls.url = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def get(self, path, auth=None):
        req = urllib.request.Request(self.url + path)
        if auth is not None:
            req.add_header("Authorization", auth)
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()


class TestMetricsToken(MetricsServer):
    def test_metrics_requires_token(self):
        self.assertEqual(self.get("/metrics")[0], 401)
        self.assertEqual(self.get("/metrics", "Bearer wrong")[0], 401)
        self.assertEqual(self.get("/metrics", "m3trics")[0], 401)  # missing "Bearer " scheme
        self.assertEqual(self.get("/metrics", "Bearer ")[0], 401)

    def test_metrics_token_accepted(self):
        status, body = self.get("/metrics", "Bearer m3trics")
        self.assertEqual(status, 200)
        self.assertIn("neon_up 1", body)

    def test_main_token_accepted(self):
        self.assertEqual(self.get("/metrics", "Bearer t0ken")[0], 200)

    def test_metrics_token_is_not_an_api_token(self):
        self.assertEqual(self.get("/api/v1/projects", "Bearer m3trics")[0], 401)

    def test_probes_stay_open(self):
        self.assertEqual(self.get("/healthz")[0], 200)
        self.assertEqual(self.get("/readyz")[0], 200)
        self.assertEqual(self.get("/version")[0], 200)


class TestMetricsOpenByDefault(MetricsServer):
    metrics_token = None

    def test_metrics_open_without_metrics_token(self):
        status, body = self.get("/metrics")
        self.assertEqual(status, 200)
        self.assertIn("neon_up 1", body)
        self.assertEqual(self.get("/api/v1/projects")[0], 401)


class TestConfig(unittest.TestCase):
    def test_from_env(self):
        self.assertIsNone(Config.from_env({}).metrics_token)
        self.assertIsNone(Config.from_env({"NEON_METRICS_TOKEN": ""}).metrics_token)
        self.assertEqual(Config.from_env({"NEON_METRICS_TOKEN": "x"}).metrics_token, "x")


if __name__ == "__main__":
    unittest.main()
