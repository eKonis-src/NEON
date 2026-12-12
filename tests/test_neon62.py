"""NEON-62: Idempotency-Key on creates; the CLI sends one and reuses it when it retries."""
from __future__ import annotations

import io
import json
import os
import socket
import sqlite3
import sys
import threading
import unittest
from contextlib import redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon import StoreCase  # noqa: E402
from test_neon59 import HTTPCase  # noqa: E402

from neon import cli, db  # noqa: E402
from neon.store import Invalid, Unprocessable  # noqa: E402

TICKET = {"title": "Crash on save", "type": "bug", "urgency": "P2"}


class TestStoreIdempotency(StoreCase):
    def create(self, key="k1", fingerprint="f1", scope="alice", payload=None):
        return self.store.idempotent(scope, key, fingerprint, 201,
                                     lambda: self.store.create_ticket("app", payload or TICKET, "alice"))

    def count(self):
        return len(self.store.list_tickets("app", {}))

    def test_schema(self):
        conn = db.connect(self.db_path)
        try:
            self.assertEqual(db.schema_version(conn), db.SCHEMA_VERSION)
            conn.execute("SELECT scope, key, fingerprint, status, response, created_at FROM idempotency_keys")
        finally:
            conn.close()

    def test_replay_returns_first_result_without_writing(self):
        first, status, replayed = self.create()
        self.assertEqual((status, replayed), (201, False))
        events = len(self.store.events("app"))
        again, status, replayed = self.create()
        self.assertEqual((again, status, replayed), (first, 201, True))
        self.assertEqual(self.count(), 1)
        self.assertEqual(len(self.store.events("app")), events)

    def test_scope_and_mismatch(self):
        a = self.create(scope="alice")[0]
        b = self.create(scope="bob")[0]
        self.assertNotEqual(a["key"], b["key"])
        with self.assertRaises(Unprocessable) as cm:
            self.create(scope="alice", fingerprint="other")
        self.assertEqual(cm.exception.status, 422)
        self.assertEqual(self.count(), 2)

    def test_failed_write_stores_nothing_and_rolls_back(self):
        with self.assertRaises(Invalid):
            self.create(payload={"title": "no type"})

        def write_then_fail():
            self.store.create_ticket("app", TICKET, "alice")  # nested tx joins the outer one
            raise Invalid("boom")

        with self.assertRaises(Invalid):
            self.store.idempotent("alice", "k2", "f", 201, write_then_fail)
        self.assertEqual(self.count(), 0)
        self.assertEqual(self.create(key="k2")[2], False)
        self.assertEqual(self.count(), 1)

    def test_expired_keys_are_pruned_and_run_again(self):
        self.create()
        conn = sqlite3.connect(self.db_path)
        conn.execute("UPDATE idempotency_keys SET created_at='2000-01-01T00:00:00.000Z'")
        conn.commit()
        conn.close()
        self.assertFalse(self.create()[2])
        self.assertEqual(self.count(), 2)
        rows = self.store.read().execute("SELECT created_at FROM idempotency_keys").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertNotEqual(rows[0][0], "2000-01-01T00:00:00.000Z")

    def test_key_validation(self):
        for bad in ("", "x" * 256, "has space", "ünïcode"):
            with self.assertRaises(Invalid):
                self.create(key=bad)


class TestHTTPIdempotency(HTTPCase):
    def post(self, path, body, key, **kw):
        return self.call("POST", path, body, headers={"Idempotency-Key": key}, **kw)

    def tickets(self):
        return self.call("GET", "/api/v1/projects/app/tickets")[1]

    def test_retry_returns_original_ticket(self):
        s1, t1, h1 = self.post("/api/v1/projects/app/tickets", TICKET, "abc-1")
        s2, t2, h2 = self.post("/api/v1/projects/app/tickets", TICKET, "abc-1")
        self.assertEqual((s1, s2), (201, 201))
        self.assertEqual(t1, t2)
        self.assertEqual((h1["Idempotent-Replayed"], h2["Idempotent-Replayed"]), ("false", "true"))
        self.assertEqual(len(self.tickets()), 2)  # the seed ticket + one
        s3, t3, _ = self.call("POST", "/api/v1/projects/app/tickets", TICKET)  # no key: a new ticket
        self.assertNotEqual(t3["key"], t1["key"])

    def test_mismatched_payload_or_endpoint_is_422(self):
        self.post("/api/v1/projects/app/tickets", TICKET, "k")
        status, err, _ = self.post("/api/v1/projects/app/tickets", {**TICKET, "urgency": "P0"}, "k")
        self.assertEqual(status, 422)
        self.assertIn("different request", err["error"])
        status, _, _ = self.post(f"/api/v1/tickets/{self.key}/comments", {"body": "x"}, "k")
        self.assertEqual(status, 422)
        self.assertEqual(len(self.tickets()), 2)

    def test_key_is_per_actor(self):
        tok = self.call("POST", "/api/v1/tokens", {"name": "alice"})[1]["token"]
        a = self.post("/api/v1/projects/app/tickets", TICKET, "same", token=tok)[1]
        b = self.post("/api/v1/projects/app/tickets", TICKET, "same")[1]  # admin token
        self.assertNotEqual(a["key"], b["key"])
        # alice through another X-Neon-Actor is still alice
        c = self.post("/api/v1/projects/app/tickets", TICKET, "same", token=tok, actor="claude")[1]
        self.assertEqual(c["key"], a["key"])

    def test_bad_key_is_400(self):
        status, err, _ = self.post("/api/v1/projects/app/tickets", TICKET, "x" * 300)
        self.assertEqual(status, 400)
        self.assertIn("Idempotency-Key", err["error"])

    def test_other_creates(self):
        other = self.call("POST", "/api/v1/projects/app/tickets", {**TICKET, "title": "other"})[1]["key"]
        cases = [
            ("/api/v1/projects", {"slug": "p2", "key_prefix": "PTWO"}),
            ("/api/v1/projects/app/releases", {"version": "1.0.0"}),
            (f"/api/v1/tickets/{self.key}/comments", {"body": "hello"}),
            (f"/api/v1/tickets/{self.key}/reports", {"feedback": "me too"}),
            (f"/api/v1/tickets/{self.key}/links", {"to": other, "kind": "relates"}),
        ]
        for i, (path, body) in enumerate(cases):
            first = self.post(path, body, f"key-{i}")
            again = self.post(path, body, f"key-{i}")
            self.assertEqual((first[0], again[0], again[2]["Idempotent-Replayed"]), (201, 201, "true"), path)
            self.assertEqual(first[1], again[1], path)
        t = self.call("GET", f"/api/v1/tickets/{self.key}")[1]
        self.assertEqual((len(t["comments"]), t["report_count"], len(t["links"])), (1, 2, 1))
        self.assertEqual(len(self.call("GET", "/api/v1/projects")[1]), 2)

    def test_concurrent_same_key_creates_one_ticket(self):
        n = 20
        barrier, results = threading.Barrier(n), [None] * n

        def worker(i):
            barrier.wait()
            results[i] = self.post("/api/v1/projects/app/tickets", TICKET, "race")[:2]

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(60)
        self.assertEqual({s for s, _ in results}, {201})
        self.assertEqual(len({t["key"] for _, t in results}), 1)
        self.assertEqual(len(self.tickets()), 2)

    def test_lost_response_then_retry(self):
        """The client gives up before reading the answer; the create is committed; the retry replays it."""
        body = json.dumps(TICKET).encode()
        port = self.httpd.server_address[1]
        head = (f"POST /api/v1/projects/app/tickets HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer t0ken\r\n"
                f"Content-Type: application/json\r\nIdempotency-Key: lost-1\r\nContent-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n").encode()
        with socket.create_connection(("127.0.0.1", port)) as s:
            s.sendall(head + body)
            s.recv(1)  # the server has answered (so it committed); drop the rest, as a timed-out client does
        status, t, h = self.post("/api/v1/projects/app/tickets", TICKET, "lost-1")
        self.assertEqual((status, h["Idempotent-Replayed"]), (201, "true"))
        self.assertEqual(len(self.tickets()), 2)


class TestCLIIdempotency(HTTPCase):
    def neon(self, *argv):
        out = io.StringIO()
        env = {"NEON_URL": self.url, "NEON_TOKEN": "t0ken", "NEON_PROJECT": "app", "NEON_ACTOR": "cli-agent",
               "NEON_CONFIG": os.path.join(self.tmp.name, "none.json")}
        with mock.patch.dict(os.environ, env), mock.patch.object(cli, "CONFIG_PATH", env["NEON_CONFIG"]), \
                mock.patch.object(cli, "RETRY_DELAYS", (0, 0)), redirect_stdout(out), \
                mock.patch("sys.stderr", io.StringIO()):
            cli.main(list(argv))
        return json.loads(out.getvalue())

    def count(self):
        return len(self.call("GET", "/api/v1/projects/app/tickets")[1])

    def test_retry_after_lost_response_reuses_the_key(self):
        real, sent = cli.Client._send, []

        def lossy(client, req):
            sent.append(req.get_header("Idempotency-key"))
            out = real(client, req)
            if len(sent) == 1:
                raise TimeoutError("timed out")  # committed on the server, answer lost
            return out

        with mock.patch.object(cli.Client, "_send", lossy):
            t = self.neon("ticket", "create", "--title", "Crash", "--type", "bug", "--urgency", "P2")
        self.assertEqual(len(sent), 2)
        self.assertTrue(sent[0])
        self.assertEqual(sent[0], sent[1])
        self.assertEqual(self.count(), 2)
        self.assertEqual(t["title"], "Crash")

    def test_connection_reset_retries_then_gives_up(self):
        with mock.patch.object(cli.Client, "_send", side_effect=ConnectionResetError("reset")) as send:
            with self.assertRaises(SystemExit) as cm:
                self.neon("ticket", "comment", self.key, "hi")
        self.assertEqual(send.call_count, 1 + len(cli.RETRY_DELAYS))
        self.assertIn("cannot reach", str(cm.exception.code))

    def test_non_keyed_requests_are_not_retried(self):
        with mock.patch.object(cli.Client, "_send", side_effect=ConnectionResetError("reset")) as send:
            with self.assertRaises(SystemExit):
                self.neon("ticket", "update", self.key, "--title", "x")
        self.assertEqual(send.call_count, 1)

    def test_each_command_gets_a_fresh_key_unless_given(self):
        a = self.neon("ticket", "create", "--title", "A", "--type", "bug", "--urgency", "P2")
        b = self.neon("ticket", "create", "--title", "A", "--type", "bug", "--urgency", "P2")
        self.assertNotEqual(a["key"], b["key"])
        c = self.neon("--idempotency-key", "run-7", "ticket", "create", "--title", "B", "--type", "bug",
                      "--urgency", "P2")
        d = self.neon("--idempotency-key", "run-7", "ticket", "create", "--title", "B", "--type", "bug",
                      "--urgency", "P2")
        self.assertEqual(c["key"], d["key"])
        with self.assertRaises(SystemExit) as cm:
            self.neon("--idempotency-key", "run-7", "ticket", "create", "--title", "C", "--type", "bug",
                      "--urgency", "P2")
        self.assertIn("HTTP 422", str(cm.exception.code))


if __name__ == "__main__":
    unittest.main()
