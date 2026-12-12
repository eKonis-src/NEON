"""NEON-46: keep-alive responses must not stall on Nagle + delayed ACK (TCP_NODELAY on the handler)."""
from __future__ import annotations

import http.client
import json
import os
import socket
import statistics
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from neon.config import Config  # noqa: E402
from neon.server import Handler, make_server  # noqa: E402


class TestKeepAliveLatency(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(cls.tmp.name, "neon.db"),
                         token="t0ken", backup_dir=os.path.join(cls.tmp.name, "bk"), backup_max_age_hours=13,
                         min_free_mb=1, max_body_bytes=65536)
        cls.httpd = make_server(cls.cfg)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def timings(self, path: str, n: int = 30, headers: dict | None = None) -> list[float]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        out, sock = [], None
        for i in range(n + 3):
            start = time.perf_counter()
            conn.request("GET", path, headers=headers or {})
            resp = conn.getresponse()
            body = resp.read()
            elapsed = (time.perf_counter() - start) * 1000
            self.assertEqual(resp.status, 200, body)
            if sock is None:
                sock = conn.sock
            self.assertIs(conn.sock, sock, "connection was not kept alive")
            if i >= 3:  # warm-up
                out.append(elapsed)
        return out

    def test_handler_sets_nodelay(self):
        self.assertTrue(Handler.disable_nagle_algorithm)

    def test_keepalive_healthz_under_5ms(self):
        ms = self.timings("/healthz")
        # the median is robust to an occasional scheduler hiccup; the Nagle stall hit every request (~40 ms)
        self.assertLess(statistics.median(ms), 5, ms)
        self.assertLess(sorted(ms)[len(ms) * 3 // 4], 5, ms)

    def test_keepalive_api_get_has_no_40ms_stall(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("POST", "/api/v1/projects", json.dumps({"slug": "lat", "key_prefix": "LAT"}),
                     {"Authorization": "Bearer t0ken", "Content-Type": "application/json"})
        self.assertIn(conn.getresponse().status, (201, 409))
        conn.close()
        ms = self.timings("/api/v1/projects/lat", headers={"Authorization": "Bearer t0ken"})
        self.assertLess(statistics.median(ms), 20, ms)

    def test_server_socket_has_nodelay(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        seen = []
        orig = Handler.setup

        def spy(handler):
            orig(handler)
            seen.append(handler.connection.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY))
        Handler.setup = spy
        try:
            conn.request("GET", "/healthz")
            conn.getresponse().read()
        finally:
            Handler.setup = orig
        self.assertTrue(seen and seen[0])


if __name__ == "__main__":
    unittest.main()
