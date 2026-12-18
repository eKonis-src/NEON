"""NEON-42: socket timeout for idle / half-sent requests and a cap on concurrent connections."""
from __future__ import annotations

import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from neon.config import Config  # noqa: E402
from neon.server import make_server  # noqa: E402


class TestConfig(unittest.TestCase):
    def test_defaults(self):
        cfg = Config.from_env({})
        self.assertEqual((cfg.request_timeout, cfg.max_connections), (30.0, 64))

    def test_env(self):
        cfg = Config.from_env({"NEON_REQUEST_TIMEOUT": "2.5", "NEON_MAX_CONNECTIONS": "8"})
        self.assertEqual((cfg.request_timeout, cfg.max_connections), (2.5, 8))

    def test_invalid(self):
        for env in ({"NEON_REQUEST_TIMEOUT": "0"}, {"NEON_REQUEST_TIMEOUT": "x"},
                    {"NEON_MAX_CONNECTIONS": "-1"}, {"NEON_MAX_CONNECTIONS": "1.5"}):
            with self.assertRaises(ValueError, msg=env):
                Config.from_env(env)


class ServerCase(unittest.TestCase):
    TIMEOUT = 0.4
    MAX = 3

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(self.tmp.name, "neon.db"),
                     token="t0ken", backup_dir=os.path.join(self.tmp.name, "bk"), backup_max_age_hours=13,
                     min_free_mb=1, max_body_bytes=65536, request_timeout=self.TIMEOUT,
                     max_connections=self.MAX)
        self.httpd = make_server(cfg)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.socks: list[socket.socket] = []

    def tearDown(self):
        for s in self.socks:
            s.close()
        self.httpd.shutdown()
        self.httpd.server_close()
        self.tmp.cleanup()

    def connect(self) -> socket.socket:
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.socks.append(s)
        return s

    def read_all(self, s: socket.socket) -> bytes:
        """Read until the server closes the connection; fails the test if it doesn't within 5s."""
        data = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                return data
            data += chunk

    def healthz(self) -> int:
        """GET /healthz, retrying briefly while slots are still held by just-finished threads."""
        for _ in range(50):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{self.port}/healthz", timeout=5) as r:
                    return r.status
            except OSError:  # HTTPError 503 or a reset
                time.sleep(0.05)
        self.fail("server kept refusing connections")


class TestTimeout(ServerCase):
    def test_half_sent_request_line_is_closed(self):
        s = self.connect()
        s.sendall(b"GET /heal")
        start = time.monotonic()
        self.assertEqual(self.read_all(s), b"")
        self.assertLess(time.monotonic() - start, self.TIMEOUT + 2)

    def test_half_sent_headers_are_closed(self):
        s = self.connect()
        s.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n")
        self.read_all(s)  # closed (no response for a request that never finished)

    def test_half_sent_body_gets_408_and_close(self):
        s = self.connect()
        s.sendall(b"POST /api/v1/projects HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer t0ken\r\n"
                  b"Content-Type: application/json\r\nContent-Length: 100\r\n\r\n{\"slug\":")
        data = self.read_all(s)
        self.assertTrue(data.startswith(b"HTTP/1.1 408"), data)

    def test_idle_keepalive_connection_is_closed(self):
        s = self.connect()
        s.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
        data = self.read_all(s)  # first response, then the idle keep-alive connection is closed
        self.assertTrue(data.startswith(b"HTTP/1.1 200"), data)
        self.assertEqual(data.count(b"HTTP/1.1"), 1)

    def test_active_client_is_not_cut_off(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        self.addCleanup(conn.close)
        conn.connect()
        sock = conn.sock
        for _ in range(4):  # total time > timeout, but never idle that long, on one connection
            time.sleep(self.TIMEOUT / 2)
            conn.request("GET", "/healthz")
            resp = conn.getresponse()
            self.assertEqual((resp.status, json.loads(resp.read())["status"]), (200, "ok"))
            self.assertIs(conn.sock, sock)


class TestConnectionCap(ServerCase):
    TIMEOUT = 5

    def test_cap_enforced_and_released(self):
        held = []
        for _ in range(self.MAX):
            s = self.connect()
            s.sendall(b"GET /heal")  # half-sent: each pins a handler thread
            held.append(s)
        time.sleep(0.2)
        with self.assertLogs("neon", "WARNING") as logs:
            extra = self.connect()
            data = self.read_all(extra)
        self.assertIn("connection limit (3) reached", logs.output[0])
        self.assertTrue(data.startswith(b"HTTP/1.1 503"), data)
        body = data.split(b"\r\n\r\n", 1)[1]
        self.assertEqual(json.loads(body), {"error": "too many connections", "code": "server_busy"})
        self.assertIn(b"Retry-After: 1", data)
        held[0].close()  # frees one slot
        self.assertEqual(self.healthz(), 200)
        # the other held connections are still being served normally
        held[1].sendall(b"thz HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        self.assertTrue(self.read_all(held[1]).startswith(b"HTTP/1.1 200"))

    def test_sequential_requests_never_exhaust_slots(self):
        for _ in range(self.MAX * 5):
            self.assertEqual(self.healthz(), 200)
        for _ in range(50):  # every slot is released once the handler threads finish
            if self.httpd._slots._value == self.MAX:
                break
            time.sleep(0.05)
        self.assertEqual(self.httpd._slots._value, self.MAX)


if __name__ == "__main__":
    unittest.main()
