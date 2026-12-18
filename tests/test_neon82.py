"""NEON-82: GET /api/v1/openapi.json describes every route; errors carry a stable `code`."""
from __future__ import annotations

import glob
import inspect
import json
import os
import re
import sys
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from test_neon59 import HTTPCase  # noqa: E402

from neon import __version__, openapi, server  # noqa: E402
from neon import store as store_mod  # noqa: E402
from neon.store import ERROR_CODES, NeonError  # noqa: E402

ROOT = os.path.join(os.path.dirname(__file__), "..")


def route_paths() -> set[tuple[str, str]]:
    """(method, OpenAPI path) of every route the server dispatches."""
    out = set()
    for method, pattern, name in server.ROUTES:
        params = list(inspect.signature(getattr(server.Handler, name)).parameters)[1:]
        assert pattern.pattern.count("(") == len(params), (name, pattern.pattern, params)
        out.add((method.lower(), openapi.openapi_path(pattern.pattern, params)))
    return out


class TestOpenAPI(HTTPCase):
    def doc(self, token="t0ken"):
        status, body, headers = self.call("GET", "/api/v1/openapi.json", token=token)
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        return body

    def test_every_dispatched_route_is_described(self):
        doc = self.doc()
        described = {(m, p) for p, ops in doc["paths"].items() for m in ops}
        self.assertEqual(route_paths(), described)
        self.assertEqual(len(described), len(server.ROUTES))
        self.assertIn(("get", "/api/v1/openapi.json"), described)
        self.assertIn(("post", "/api/v1/tickets/{key}/claim"), described)
        self.assertIn(("get", "/api/v1/projects/{slug}/inbox/{item_id}"), described)

    def test_paths_match_the_routes_they_describe(self):
        """Substituting a value for each {param} gives a URL the route's own regex matches."""
        for _method, pattern, name in server.ROUTES:
            params = list(inspect.signature(getattr(server.Handler, name)).parameters)[1:]
            path = openapi.openapi_path(pattern.pattern, params)
            concrete = re.sub(r"\{[^}]+\}", "x1", path)
            self.assertTrue(pattern.match(concrete), (name, path))

    def test_no_stale_route_docs(self):
        handlers = {name for _, _, name in server.ROUTES}
        self.assertEqual(set(openapi.ROUTE_DOCS) - handlers, set())

    def test_open_without_token(self):
        self.assertEqual(self.doc(token=None), self.doc())
        self.assertEqual(self.call("GET", "/api/v1/openapi.json", token="wrong")[0], 200)
        self.assertEqual(self.call("GET", "/api/v1/meta", token=None)[0], 401)  # nothing else opens up

    def test_document_shape(self):
        doc = self.doc()
        self.assertEqual(doc["openapi"], "3.1.0")
        self.assertEqual(doc["info"]["version"], __version__)
        self.assertEqual(doc["components"]["schemas"]["Error"]["properties"]["code"]["enum"], list(ERROR_CODES))
        self.assertEqual(doc["x-error-codes"], ERROR_CODES)
        ops = [op for ops in doc["paths"].values() for op in ops.values()]
        self.assertEqual(len({op["operationId"] for op in ops}), len(ops))
        for op in ops:
            self.assertIn("default", op["responses"])
            self.assertTrue(op["summary"])
        create = doc["paths"]["/api/v1/projects/{slug}/tickets"]["post"]["requestBody"]["content"][
            "application/json"]["schema"]
        self.assertEqual(set(create["properties"]), set(store_mod.TICKET_CREATE_FIELDS))
        self.assertFalse(create["additionalProperties"])
        self.assertEqual(create["required"], ["title", "type", "urgency"])
        self.assertEqual(doc["paths"]["/api/v1/meta"]["get"]["security"], [{"bearer": []}])
        self.assertEqual(doc["paths"]["/healthz"]["get"]["security"], [])

    def test_missing_route_doc_fails_loudly(self):
        routes = server.ROUTES + [("GET", re.compile("^/api/v1/new$"), "meta")]
        docs = dict(openapi.ROUTE_DOCS)
        del docs["meta"]
        with mock.patch.object(openapi, "ROUTE_DOCS", docs), self.assertRaises(KeyError):
            openapi.build(routes, server.Handler, __version__)


class TestErrorCodes(HTTPCase):
    def err(self, expect_status, expect_code, *args, **kw):
        status, body, _ = self.call(*args, **kw)
        self.assertEqual((status, body.get("code")), (expect_status, expect_code), body)
        self.assertIsInstance(body["error"], str)
        self.assertTrue(body["error"])
        self.assertIn(body["code"], ERROR_CODES)
        return body

    def test_auth_and_routing(self):
        self.err(401, "unauthorized", "GET", "/api/v1/meta", token=None)
        self.err(404, "not_found", "GET", "/api/v1/nope")
        self.err(404, "not_found", "GET", "/api/v1/tickets/APP-999")
        self.err(405, "method_not_allowed", "DELETE", "/api/v1/projects")
        tok = self.call("POST", "/api/v1/tokens", {"name": "alice"})[1]["token"]
        self.err(403, "forbidden", "GET", "/api/v1/tokens", token=tok)

    def test_validation(self):
        body = self.err(400, "invalid_fields", "POST", "/api/v1/projects/app/tickets",
                        {"title": "t", "type": "bug", "urgency": "P1", "urgancy": "P2"})
        self.assertEqual(body["unknown_fields"], ["urgancy"])  # details are kept next to the code
        self.err(400, "invalid_request", "POST", "/api/v1/projects/app/tickets",
                 {"title": "t", "type": "nope", "urgency": "P1"})
        self.err(400, "invalid_json", "POST", "/api/v1/projects/app/tickets", [1, 2])

    def test_bad_json_and_large_body(self):
        req = urllib.request.Request(self.url + "/api/v1/projects", method="POST", data=b"{nope")
        req.add_header("Authorization", "Bearer t0ken")
        req.add_header("Content-Type", "application/json")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            urllib.request.urlopen(req, timeout=10)
        self.assertEqual(json.loads(cm.exception.read())["code"], "invalid_json")
        self.err(400, "body_too_large", "POST", "/api/v1/projects", {"slug": "x" * 70000})

    def test_conflicts(self):
        self.err(409, "already_exists", "POST", "/api/v1/projects", {"slug": "app", "key_prefix": "APP"})
        self.call("POST", f"/api/v1/tickets/{self.key}/claim", {}, actor="bob")
        self.err(409, "claim_conflict", "POST", f"/api/v1/tickets/{self.key}/claim", {}, actor="carol")
        self.err(409, "stale_version", "PATCH", f"/api/v1/tickets/{self.key}",
                 {"title": "y", "expected_version": 1})
        self.err(412, "stale_version", "PATCH", f"/api/v1/tickets/{self.key}", {"title": "y"},
                 headers={"If-Match": '"1"'})
        self.err(412, "precondition_failed", "PATCH", f"/api/v1/tickets/{self.key}", {"title": "y"},
                 headers={"If-Match": "garbage"})
        self.call("POST", f"/api/v1/tickets/{self.key}/comments", {"body": "a"}, headers={"Idempotency-Key": "k1"})
        self.err(422, "idempotency_key_reused", "POST", f"/api/v1/tickets/{self.key}/comments", {"body": "b"},
                 headers={"Idempotency-Key": "k1"})

    def test_busy_body_has_code(self):
        _, body = server.Server.BUSY.split(b"\r\n\r\n", 1)
        self.assertEqual(json.loads(body), {"error": "too many connections", "code": "server_busy"})


class TestCodesAreDeclared(unittest.TestCase):
    """Every code the source can emit is in ERROR_CODES (and so in the OpenAPI enum)."""

    def test_error_classes(self):
        seen = set()
        stack = [NeonError]
        while stack:
            cls = stack.pop()
            seen.add(cls)
            stack += cls.__subclasses__()
        for cls in seen:
            self.assertIn(cls.code, ERROR_CODES, cls)

    def test_literals_in_source(self):
        pattern = re.compile(r'code="([a-z_]+)"|_error\(\s*[^,]+,\s*"([a-z_]+)"|"code": "([a-z_]+)"')
        found = set()
        for path in glob.glob(os.path.join(ROOT, "neon", "*.py")):
            with open(path, encoding="utf-8") as f:
                found |= {next(g for g in m if g) for m in pattern.findall(f.read())}
        self.assertGreater(len(found), 10)
        self.assertEqual(found - set(ERROR_CODES), set())

if __name__ == "__main__":
    unittest.main()
