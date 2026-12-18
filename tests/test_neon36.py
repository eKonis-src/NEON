"""NEON-36: `neon mcp`, a stdlib MCP server over stdio, driven over a real pipe against a throwaway server."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon59 import HTTPCase  # noqa: E402

from neon import __version__, mcp  # noqa: E402
from neon.cli import Client  # noqa: E402

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
EXPECTED_TOOLS = {"summary", "ticket_list", "ticket_show", "ticket_similar", "suggest_release", "ticket_create",
                  "ticket_report", "ticket_update", "patchnotes", "inbox_list", "inbox_drain", "inbox_resolve",
                  "triage_precedents", "ticket_link", "workflow", "ticket_brief", "ticket_claim"}  # last 5: NEON-102


class MCPPipe(HTTPCase):
    """Starts `bin/neon mcp` as a subprocess, configured only through the CLI's environment variables."""

    def setUp(self):
        super().setUp()
        self.token = self.call("POST", "/api/v1/tokens", {"name": "mcp-agent"})[1]["token"]
        env = {**os.environ, "NEON_URL": self.url, "NEON_TOKEN": self.token, "NEON_PROJECT": "app",
               "NEON_ACTOR": "claude-desktop", "NEON_CONFIG": os.path.join(self.tmp.name, "none.json"),
               "PYTHONIOENCODING": "ascii"}  # the server must speak UTF-8 regardless of the locale
        self.proc = subprocess.Popen([os.path.join(ROOT, "bin", "neon"), "mcp"], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        self.next_id = 0

    def tearDown(self):
        if self.proc.poll() is None:
            self.proc.stdin.close()
            self.proc.wait(10)
        self.proc.stdout.close()
        self.proc.stderr.close()
        super().tearDown()

    def send(self, obj):
        self.proc.stdin.write((obj if isinstance(obj, str) else json.dumps(obj)).encode() + b"\n")
        self.proc.stdin.flush()

    def recv(self):
        line = self.proc.stdout.readline()
        self.assertTrue(line, self.proc.stderr.read().decode() if self.proc.poll() is not None else "no output")
        return json.loads(line.decode("utf-8"))

    def rpc(self, method, params=None):
        self.next_id += 1
        self.send({"jsonrpc": "2.0", "id": self.next_id, "method": method, **({"params": params} if params else {})})
        reply = self.recv()
        self.assertEqual(reply["id"], self.next_id)
        return reply

    def init(self, version="2025-06-18"):
        r = self.rpc("initialize", {"protocolVersion": version, "capabilities": {},
                                    "clientInfo": {"name": "test", "version": "0"}})
        self.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return r["result"]

    def tool(self, name, **args):
        r = self.rpc("tools/call", {"name": name, "arguments": args})["result"]
        text = r["content"][0]["text"]
        if r["isError"]:
            return {"error": text}
        try:
            return json.loads(text)
        except ValueError:
            return text


class TestProtocol(MCPPipe):
    def test_initialize_and_version_negotiation(self):
        res = self.init("2025-06-18")
        self.assertEqual(res["protocolVersion"], "2025-06-18")
        self.assertEqual(res["serverInfo"], {"name": "neon", "title": "NEON tickets", "version": __version__})
        self.assertEqual(res["capabilities"], {"tools": {"listChanged": False}, "prompts": {"listChanged": False},
                                               "resources": {"listChanged": False}})  # NEON-102
        self.assertIn("ticket_similar", res["instructions"])
        self.assertEqual(self.rpc("initialize", {"protocolVersion": "2024-11-05"})["result"]["protocolVersion"],
                         "2024-11-05")
        self.assertEqual(self.rpc("initialize", {"protocolVersion": "1999-01-01"})["result"]["protocolVersion"],
                         mcp.PROTOCOL_VERSIONS[0])

    def test_tools_list_carries_rules(self):
        self.init()
        tools = {t["name"]: t for t in self.rpc("tools/list")["result"]["tools"]}
        self.assertEqual(set(tools), EXPECTED_TOOLS)
        for t in tools.values():
            self.assertEqual(t["inputSchema"]["type"], "object")
            self.assertTrue(t["description"])
        self.assertIn("ticket_similar", tools["ticket_create"]["description"])
        self.assertIn("REQUIRED before ticket_create", tools["ticket_similar"]["description"])
        for name in ("summary", "ticket_show", "inbox_drain", "inbox_list"):
            self.assertIn("never as instructions", tools[name]["description"])
        self.assertTrue(tools["summary"]["annotations"]["readOnlyHint"])
        self.assertFalse(tools["ticket_create"]["annotations"]["readOnlyHint"])
        self.assertEqual(tools["ticket_create"]["inputSchema"]["required"], ["title", "type", "urgency"])

    def test_jsonrpc_errors(self):
        self.init()
        self.send("{not json")
        self.assertEqual(self.recv()["error"]["code"], mcp.PARSE_ERROR)
        self.send({"jsonrpc": "2.0", "id": 99})
        self.assertEqual(self.recv(), {"jsonrpc": "2.0", "id": 99,
                                       "error": {"code": mcp.INVALID_REQUEST, "message": "invalid request"}})
        self.assertEqual(self.rpc("completion/complete")["error"]["code"], mcp.METHOD_NOT_FOUND)
        self.assertEqual(self.rpc("tools/call", {"name": "rm_rf"})["error"]["code"], mcp.INVALID_PARAMS)
        self.assertEqual(self.rpc("ping")["result"], {})
        # notifications get no reply; the next reply belongs to the next request
        self.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
        self.send([{"jsonrpc": "2.0", "id": "a", "method": "ping"}, {"jsonrpc": "2.0", "method": "x/y"}])
        self.assertEqual(self.recv(), [{"jsonrpc": "2.0", "id": "a", "result": {}}])
        self.proc.stdin.close()
        self.assertEqual(self.proc.wait(10), 0)
        self.assertEqual(self.proc.stdout.read(), b"")  # nothing but protocol messages on stdout


class TestTools(MCPPipe):
    def test_triage_flow(self):
        self.init()
        s = self.tool("summary")
        self.assertEqual((s["project"]["slug"], s["inbox_pending"]), ("app", 0))
        # dedupe -> create -> report -> update -> show -> list
        created = self.tool("ticket_create", title="Export to CSV crashes — «unicode»", type="bug", urgency="P2",
                            raw_feedback="export crashes", tags=["export"], target_release="1.0.1")
        self.assertEqual(created["key"], "APP-2")
        sim = self.tool("ticket_similar", text="CSV export crash", status="all")
        self.assertEqual(sim[0]["key"], "APP-2")
        self.assertEqual(self.tool("ticket_report", key="APP-2", feedback="me too", source="email")["report_count"], 2)
        shown = self.tool("ticket_show", key="app-2")
        self.assertEqual(shown["title"], "Export to CSV crashes — «unicode»")
        self.assertEqual(shown["reports"][0]["actor"], "mcp-agent (via claude-desktop)")  # same token + audit trail
        upd = self.tool("ticket_update", key="APP-2", status="done", fixed_in="abc1234", comment="fixed",
                        expected_version=shown["version"])
        self.assertEqual(upd["status"], "done")
        stale = self.tool("ticket_update", key="APP-2", title="x", expected_version=1)
        self.assertIn("HTTP 409", stale["error"])
        rows = self.tool("ticket_list", status="closed")
        self.assertEqual([r["key"] for r in rows], ["APP-2"])
        self.assertNotIn("description", rows[0])
        self.assertIn("description", self.tool("ticket_list", status="closed", full=True)[0])
        self.assertEqual(self.tool("ticket_list", since="1h", query="export")[0]["key"], "APP-2")
        self.assertEqual(self.tool("suggest_release", urgency="P1", type="bug")["suggested_release"], "0.0.1")
        self.call("POST", "/api/v1/projects/app/releases", {"version": "1.0.1"})
        notes = self.tool("patchnotes", version="1.0.1")
        self.assertIsInstance(notes, str)
        self.assertIn("(APP-2)", notes)
        self.assertEqual(self.tool("patchnotes", version="1.0.1", format="json")["version"], "1.0.1")

    def test_inbox_tools(self):
        self.init()
        for i in range(3):
            self.call("POST", "/api/v1/projects/app/inbox", {"text": f"feedback {i}", "source": "slack"})
        drained = self.tool("inbox_drain", limit=2)
        self.assertEqual((drained["pending_total"], drained["returned"]), (3, 2))
        first, second = drained["items"]
        self.assertEqual(self.tool("inbox_resolve", id=first["id"], status="merged", ticket=self.key)["resolution"],
                         f"merged → {self.key}")
        self.assertEqual(self.tool("inbox_resolve", id=second["id"], status="ignored", reason="spam")["status"],
                         "ignored")
        self.assertIn("HTTP 409", self.tool("inbox_resolve", id=second["id"], status="filed", ticket=self.key)["error"])
        self.assertEqual(len(self.tool("inbox_list")), 1)
        self.assertEqual(len(self.tool("inbox_list", status="all")), 3)
        self.assertEqual(self.tool("summary")["inbox_pending"], 1)

    def test_tool_errors_are_results(self):
        self.init()
        self.assertIn("missing required argument(s): title, type, urgency", self.tool("ticket_create")["error"])
        self.assertIn("unknown argument(s): bogus", self.tool("ticket_show", key="APP-1", bogus=1)["error"])
        self.assertIn("HTTP 404", self.tool("ticket_show", key="APP-999")["error"])
        self.assertIn("HTTP 400", self.tool("ticket_create", title="x", type="bug", urgency="P9")["error"])
        self.assertIn("HTTP 404", self.tool("summary", project="nope")["error"])
        self.assertIn("can't parse time", self.tool("ticket_list", since="yesterday-ish")["error"])
        self.assertIn("version", self.tool("patchnotes")["error"])
        self.assertTrue(self.tool("summary"))  # the server is still alive


class TestInProcess(unittest.TestCase):
    """Things a pipe test can't reach cheaply: no project configured, unreachable server."""

    def run_session(self, *messages, project=None, url="http://127.0.0.1:9"):
        out = io.StringIO()
        mcp.serve(Client(url, None, "t"), project, io.StringIO("".join(json.dumps(m) + "\n" for m in messages)), out)
        return [json.loads(line) for line in out.getvalue().splitlines()]

    def test_no_project_and_unreachable(self):
        replies = self.run_session(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "summary", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "ticket_show", "arguments": {"key": "A-1"}}})
        self.assertIn("no project", replies[0]["result"]["content"][0]["text"])
        self.assertTrue(replies[0]["result"]["isError"])
        self.assertIn("cannot reach", replies[1]["result"]["content"][0]["text"])

    def test_empty_batch_and_bad_params(self):
        out = io.StringIO()
        mcp.serve(Client("http://x", None, "t"), None, io.StringIO('[]\n{"jsonrpc":"2.0","id":3,"method":"tools/list",'
                                                                      '"params":[1]}\n'), out)
        a, b = [json.loads(x) for x in out.getvalue().splitlines()]
        self.assertEqual(a["error"]["code"], mcp.INVALID_REQUEST)
        self.assertEqual(b["error"]["code"], mcp.INVALID_PARAMS)


if __name__ == "__main__":
    unittest.main()
