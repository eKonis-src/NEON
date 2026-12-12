"""NEON-65: requests with Transfer-Encoding are rejected and the connection closed (no keep-alive desync)."""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from neon.config import Config  # noqa: E402
from neon.server import make_server  # noqa: E402
from neon.store import Store  # noqa: E402

BODY = json.dumps({"title": "smuggled", "type": "bug", "urgency": "P3"}).encode()
CHUNKED = b"%x\r\n%s\r\n0\r\n\r\n" % (len(BODY), BODY)


class TestTransferEncoding(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = os.path.join(cls.tmp.name, "neon.db")
        cfg = Config(host="127.0.0.1", port=0, db_path=cls.db, token="t0ken",
                     backup_dir=os.path.join(cls.tmp.name, "bk"), backup_max_age_hours=13, min_free_mb=1,
                     max_body_bytes=65536)
        cls.httpd = make_server(cfg)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        Store(cls.db).create_project({"slug": "app", "key_prefix": "APP"}, "test")
        Store(cls.db).create_project({"slug": "ok", "key_prefix": "OK"}, "test")

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def exchange(self, raw: bytes) -> list[tuple[int, dict, bytes]]:
        """Send raw bytes on one keep-alive connection; return every response until the server closes."""
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        self.addCleanup(s.close)
        s.sendall(raw)
        data = b""
        while True:
            try:
                chunk = s.recv(65536)
            except ConnectionResetError:  # close with unread request bytes may end in a RST
                break
            if not chunk:
                break
            data += chunk
        out = []
        while data:
            head, _, rest = data.partition(b"\r\n\r\n")
            lines = head.decode().split("\r\n")
            headers = {k.lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
            n = int(headers.get("content-length", 0))
            out.append((int(lines[0].split()[1]), headers, rest[:n]))
            data = rest[n:]
        return out

    def request(self, method, path, extra=b"", body=b""):
        return (f"{method} {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nAuthorization: Bearer t0ken\r\n"
                "Content-Type: application/json\r\n").encode() + extra + b"\r\n" + body

    def tickets(self):
        return Store(self.db).list_tickets("app", {})

    def test_chunked_keepalive_rejected_and_closed(self):
        raw = self.request("POST", "/api/v1/projects/app/tickets", b"Transfer-Encoding: chunked\r\n", CHUNKED)
        raw += self.request("GET", "/healthz")  # a pipelined follow-up is never read either
        responses = self.exchange(raw)
        self.assertEqual(len(responses), 1, responses)  # no second response parsed from chunk bytes
        status, headers, body = responses[0]
        self.assertEqual(status, 411)
        self.assertEqual(headers["connection"], "close")
        self.assertIn("Transfer-Encoding", json.loads(body)["error"])
        self.assertEqual(self.tickets(), [])

    def test_chunked_with_content_length_rejected(self):
        raw = self.request("POST", "/api/v1/projects/app/tickets",
                           b"Content-Length: %d\r\nTransfer-Encoding: chunked\r\n" % len(CHUNKED), CHUNKED)
        responses = self.exchange(raw)
        self.assertEqual([r[0] for r in responses], [411])
        self.assertEqual(self.tickets(), [])

    def test_other_encodings_501(self):
        for te in (b"gzip", b"identity", b"gzip, chunked", b"Chunked"):
            responses = self.exchange(self.request("GET", "/healthz", b"Transfer-Encoding: " + te + b"\r\n"))
            self.assertEqual(len(responses), 1, te)
            self.assertEqual(responses[0][0], 411 if b"hunked" in te else 501, te)
            self.assertEqual(responses[0][1]["connection"], "close")

    def test_unauthenticated_chunked_rejected_before_auth(self):
        raw = (b"POST /api/v1/projects HTTP/1.1\r\nHost: x\r\nTransfer-Encoding: chunked\r\n\r\n" + CHUNKED)
        self.assertEqual([r[0] for r in self.exchange(raw)], [411])

    def test_duplicate_content_length_rejected(self):
        raw = self.request("POST", "/api/v1/projects/app/tickets",
                           b"Content-Length: %d\r\nContent-Length: 0\r\n" % len(BODY), BODY)
        responses = self.exchange(raw)
        self.assertEqual([r[0] for r in responses], [400])
        self.assertEqual(responses[0][1]["connection"], "close")
        self.assertEqual(self.tickets(), [])

    def test_content_length_keepalive_still_works(self):
        raw = (self.request("POST", "/api/v1/projects/ok/tickets", b"Content-Length: %d\r\n" % len(BODY), BODY)
               + self.request("GET", "/healthz", b"Connection: close\r\n"))
        responses = self.exchange(raw)
        self.assertEqual([r[0] for r in responses], [201, 200])
        self.assertEqual(json.loads(responses[0][2])["title"], "smuggled")


if __name__ == "__main__":
    unittest.main()
