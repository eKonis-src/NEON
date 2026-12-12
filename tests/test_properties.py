"""Property tests: every fixed NEON bug as a randomised property, plus a stateful invariant checker.

Stdlib only (no Hypothesis), seeded so failures reproduce:

    python3 -m unittest tests.test_properties -v
    NEON_PROP_SEED=123 NEON_PROP_ITERS=2000 python3 -m unittest tests.test_properties

A failure message names the seed and the operation log that led to it. Properties that
fail because of a bug that is still open are marked @expectedFailure with the bug they demonstrate;
remove the decorator when the bug is fixed.
"""
from __future__ import annotations

import os
import random
import socket
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from neon.config import Config  # noqa: E402
from neon.server import Handler, make_server  # noqa: E402
from neon.store import (  # noqa: E402
    CLOSED_STATUSES,
    LINK_KINDS,
    STATUSES,
    TYPES,
    URGENCIES,
    Conflict,
    Invalid,
    NeonError,
    NotFound,
    Store,
    parse_semver,
)
from neon.webhooks import URGENCY_RANK, should_send  # noqa: E402

SEED = int(os.environ.get("NEON_PROP_SEED", "20261211"))
ITERS = int(os.environ.get("NEON_PROP_ITERS", "400"))
VERSIONS = ("1.2.4", "1.2.5", "1.3.0", "2.0.0", "1.2.3")
WORDS = "login crash safari export slow search checkout payment timeout memory upload avatar".split()


def _new_store(tmp: str) -> Store:
    store = Store(os.path.join(tmp, "neon.db"))
    store.create_project({"slug": "app", "key_prefix": "APP", "version": "1.2.3"}, "t")
    store.create_project({"slug": "web", "key_prefix": "WEB", "version": "0.9.0"}, "t")
    return store


# ----------------------------------------------------------------------------- invariants
def check_invariants(store: Store) -> list[str]:
    """Every implicit data invariant NEON relies on, as SQL. Returns human-readable violations."""
    c = store.read()
    bad: list[str] = []

    def q(sql, *args):
        return c.execute(sql, args).fetchall()

    closed = ",".join(f"'{s}'" for s in CLOSED_STATUSES)
    for r in q(f"SELECT key, status, closed_at FROM tickets WHERE (status IN ({closed})) <> (closed_at IS NOT NULL)"):
        bad.append(f"I1 closed_at iff closed status: {tuple(r)}")
    for r in q("SELECT key FROM tickets WHERE status='duplicate' AND duplicate_of IS NULL"):
        bad.append(f"I2 duplicate status without duplicate_of: {r[0]}")
    for r in q("SELECT t.key, t.duplicate_of, d.project_id = t.project_id FROM tickets t"
               " LEFT JOIN tickets d ON d.key=t.duplicate_of WHERE t.duplicate_of IS NOT NULL"
               " AND (d.id IS NULL OR d.id=t.id OR d.project_id<>t.project_id)"):
        bad.append(f"I3 duplicate_of must name another ticket of the same project: {tuple(r)}")
    dup = dict(q("SELECT key, duplicate_of FROM tickets WHERE duplicate_of IS NOT NULL"))
    for start in dup:
        seen, cur = set(), start
        while cur in dup and cur not in seen:
            seen.add(cur)
            cur = dup[cur]
        if cur in seen:
            bad.append(f"I4 duplicate_of cycle through {start}")
            break
    links = {(s, d) for s, d in q("SELECT s.key, d.key FROM ticket_links l JOIN tickets s ON s.id=l.src_ticket_id"
                                   " JOIN tickets d ON d.id=l.dst_ticket_id WHERE l.kind='duplicate_of'")}
    if links != set(dup.items()):
        bad.append(f"I5 duplicate_of column and link rows disagree: column-only={set(dup.items()) - links}"
                   f" link-only={links - set(dup.items())}")
    for r in q("SELECT version, status, released_at FROM releases"
               " WHERE (status='released') <> (released_at IS NOT NULL)"):
        bad.append(f"I6 released iff released_at: {tuple(r)}")
    # NEON-34: tickets closed as duplicates (transitively) count towards the ticket they duplicate
    for r in q("WITH RECURSIVE sub(root, id) AS (SELECT id, id FROM tickets UNION"
               " SELECT sub.root, l.src_ticket_id FROM ticket_links l JOIN sub ON l.dst_ticket_id=sub.id"
               " JOIN tickets d ON d.id=l.src_ticket_id WHERE l.kind='duplicate_of' AND d.status='duplicate')"
               " SELECT t.key, t.report_count, COUNT(*) AS merged,"
               " (SELECT COUNT(*) FROM events e WHERE e.kind='report' AND e.ticket_id IN"
               "  (SELECT id FROM sub s2 WHERE s2.root=t.id)) AS reports"
               " FROM tickets t JOIN sub ON sub.root=t.id GROUP BY t.id HAVING t.report_count <> merged + reports"):
        bad.append(f"I7 report_count = merged tickets + their report events: {tuple(r)}")
    for r in q("SELECT t.key FROM tickets t WHERE NOT EXISTS"
               " (SELECT 1 FROM events e WHERE e.ticket_id=t.id AND e.kind='ticket_created')"):
        bad.append(f"I8 ticket without ticket_created event: {r[0]}")
    for r in q("SELECT t.key, p.key_prefix, p.ticket_seq FROM tickets t JOIN projects p ON p.id=t.project_id"
               " WHERE t.key NOT LIKE p.key_prefix || '-%'"
               " OR CAST(substr(t.key, length(p.key_prefix)+2) AS INTEGER) > p.ticket_seq"):
        bad.append(f"I9 key = PREFIX-n with n <= ticket_seq: {tuple(r)}")
    for (v,) in q("SELECT version FROM projects"):
        try:
            parse_semver(v)
        except Invalid:
            bad.append(f"I10 project version is not semver: {v}")
    for r in q("SELECT src_ticket_id FROM ticket_links WHERE src_ticket_id=dst_ticket_id"):
        bad.append(f"I11 self link: {tuple(r)}")
    for r in q("SELECT a.id FROM ticket_links a JOIN ticket_links b ON a.kind='relates' AND b.kind='relates'"
               " AND a.src_ticket_id=b.dst_ticket_id AND a.dst_ticket_id=b.src_ticket_id AND a.id<b.id"):
        bad.append(f"I12 relates stored in both directions: {tuple(r)}")
    try:
        c.execute("INSERT INTO tickets_fts(tickets_fts, rank) VALUES ('integrity-check', 1)")
    except Exception as e:  # noqa: BLE001
        bad.append(f"I13 FTS index out of sync with tickets: {e}")
    fts = {r[0]: tuple(r[1:]) for r in q("SELECT rowid, title, description, raw_feedback, component, tags, notes"
                                         " FROM tickets_fts")}
    for r in q("SELECT id, key, title, description, raw_feedback, component, tags FROM tickets"):
        want = (*tuple(r[2:]), store._notes(c, r[0]))  # NEON-68: notes = comments + report text
        if fts.pop(r[0], None) != want:
            bad.append(f"I15 FTS row differs from ticket, comments and reports: {r[1]}")
    if fts:
        bad.append(f"I15 FTS rows without a ticket: {sorted(fts)}")
    for r in q("SELECT key FROM tickets WHERE updated_at < created_at OR closed_at < created_at"):
        bad.append(f"I14 timestamps go backwards: {r[0]}")
    return bad


# ----------------------------------------------------------------------------- stateful model
class Model:
    """Random operations against a Store; each op checks the postcondition of the bug it once had."""

    def __init__(self, store: Store, rnd: random.Random, listener_log: list):
        self.s, self.r, self.events = store, rnd, listener_log
        self.log: list[str] = []
        self.forced: set[tuple[str, str]] = set()  # (project, version) shipped with force=true

    def keys(self, project=None):
        sql = "SELECT t.key FROM tickets t JOIN projects p ON p.id=t.project_id"
        rows = self.s.read().execute(sql + (" WHERE p.slug=?" if project else ""),
                                     (project,) if project else ()).fetchall()
        return [r[0] for r in rows]

    def any_key(self):
        ks = self.keys()
        return self.r.choice(ks + ["APP-999", "NOPE-1"]) if ks and self.r.random() < 0.95 else "APP-999"

    def release_status(self, project, version):
        row = self.s.read().execute("SELECT r.status FROM releases r JOIN projects p ON p.id=r.project_id"
                                    " WHERE p.slug=? AND r.version=?", (project, version)).fetchone()
        return row[0] if row else None

    def project_version(self, project):
        return self.s.get_project(project)["version"]

    def step(self):
        ops = [self.op_create, self.op_create, self.op_update, self.op_update, self.op_link, self.op_unlink,
               self.op_report, self.op_release_create, self.op_release_update, self.op_ship]
        op = self.r.choice(ops)
        before = len(self.events)
        try:
            op()
        except NeonError:
            # NEON-16: a rejected write must never notify (listeners only see committed work)
            assert len(self.events) == before, f"rejected {op.__name__} still notified: {self.events[before:]}"

    # --- ops ------------------------------------------------------------------
    def op_create(self):
        r = self.r
        project = r.choice(("app", "web"))
        status = r.choice(STATUSES + ("open",) * 4)
        payload = {"title": " ".join(r.sample(WORDS, 3)), "type": r.choice(TYPES), "urgency": r.choice(URGENCIES),
                   "status": status, "target_release": r.choice(VERSIONS + (None, "backlog")),
                   "component": r.choice((None, "auth", "Auth")), "tags": r.sample(WORDS, 2)}
        if status == "duplicate" or r.random() < 0.1:
            payload["duplicate_of"] = self.any_key().lower() if r.random() < 0.3 else self.any_key()
        self.log.append(f"create {project} {payload}")
        self.s.create_ticket(project, payload, "prop")

    def op_update(self):
        r = self.r
        key = self.any_key()
        payload = {}
        for f, gen in (("status", lambda: r.choice(STATUSES)), ("urgency", lambda: r.choice(URGENCIES)),
                       ("target_release", lambda: r.choice(VERSIONS + (None, "backlog"))),
                       ("duplicate_of", lambda: r.choice((self.any_key(), "", None, key))),
                       ("description", lambda: r.choice((r.choice(WORDS), None))),
                       ("comment", lambda: r.choice(WORDS))):
            if r.random() < 0.35:
                payload[f] = gen()
        payload = payload or {"comment": "x"}
        self.log.append(f"update {key} {payload}")
        self.s.update_ticket(key, payload, "prop")

    def op_link(self):
        a, b, kind = self.any_key(), self.any_key(), self.r.choice(LINK_KINDS)
        self.log.append(f"link {a} {kind} {b}")
        self.s.add_link(a, {"to": b, "kind": kind}, "prop")

    def op_unlink(self):
        a, b, kind = self.any_key(), self.any_key(), self.r.choice(LINK_KINDS)
        self.log.append(f"unlink {a} {kind} {b}")
        self.s.remove_link(a, {"to": b, "kind": kind}, "prop")

    def op_report(self):
        key = self.any_key()
        self.log.append(f"report {key}")
        self.s.add_report(key, {"feedback": "again " + self.r.choice(WORDS)}, "prop")

    def op_release_create(self):
        project, v = self.r.choice(("app", "web")), self.r.choice(VERSIONS)
        status = self.r.choice(("planned", "in_progress", "cancelled", "released"))
        self.log.append(f"release create {project} {v} {status}")
        self.s.create_release(project, {"version": v, "status": status}, "prop")
        assert status != "released", "NEON-3: created a release directly as released"

    def op_release_update(self):
        project, v = self.r.choice(("app", "web")), self.r.choice(VERSIONS)
        status = self.r.choice(("planned", "in_progress", "cancelled", "released"))
        reopen = self.r.random() < 0.5
        was = self.release_status(project, v)
        self.log.append(f"release update {project} {v} {status} reopen={reopen} (was {was})")
        try:
            self.s.update_release(project, v, {"status": status, "reopen": reopen}, "prop")
        except NeonError as e:
            if was is None:
                assert isinstance(e, NotFound), "unknown release must be 404"
            elif status == "released":
                assert isinstance(e, Invalid), "NEON-3: update to released must be 400"
            elif was == "released" and not reopen:
                assert isinstance(e, Conflict), "NEON-4: leaving released without reopen must be 409"
            raise
        assert status != "released", "NEON-3: update set status released"
        assert not (was == "released" and not reopen), "NEON-4: left released without reopen"

    def op_ship(self):
        r = self.r
        project, v = r.choice(("app", "web")), r.choice(VERSIONS + ("1.30.0",))
        carry = r.choice((None, None, v, *VERSIONS))
        create, force, reopen = r.random() < 0.2, r.random() < 0.15, r.random() < 0.5
        existed = self.release_status(project, v)
        carry_status = self.release_status(project, carry) if carry else None
        version_before = self.project_version(project)
        payload = {"carry_over_to": carry, "create": create, "force": force, "reopen": reopen}
        self.log.append(f"ship {project} {v} {payload} (release was {existed})")
        try:
            out = self.s.ship_release(project, v, payload, "prop")
        except NeonError as e:
            if existed is None and not create:
                assert isinstance(e, NotFound), "NEON-1: shipping an unknown release must be 404"
            elif existed == "cancelled" and not reopen:
                assert isinstance(e, Conflict), "NEON-70: shipping a cancelled release without reopen must be 409"
            elif existed != "released" and carry and (carry == v or carry_status in ("released", "cancelled")):
                assert isinstance(e, Invalid), "NEON-41: carry to itself / a closed release must be 400"
            assert self.project_version(project) == version_before, "NEON-1/2: failed ship changed the version"
            raise
        assert existed is not None or create, "NEON-1: shipped a release that did not exist without create"
        assert existed != "cancelled" or reopen, "NEON-70: shipped a cancelled release without reopen"
        if carry:
            assert carry != v, "NEON-41: shipped with carry_over_to == the shipped version"
            assert carry_status not in ("released", "cancelled"), f"NEON-41: carried onto a {carry_status} release"
            if out["unfinished"]:
                assert self.release_status(project, carry) in ("planned", "in_progress"), \
                    "NEON-41: carried tickets onto a version with no open release record"
        if force:
            self.forced.add((project, v))
        # NEON-2: unless forced, a ship leaves no active ticket on a released version
        if not force:
            left = self.s.read().execute(
                f"SELECT t.key, t.target_release FROM tickets t JOIN projects p ON p.id=t.project_id"
                f" JOIN releases rl ON rl.project_id=t.project_id AND rl.version=t.target_release"
                f" WHERE p.slug=? AND rl.status='released' AND t.key IN ({','.join('?' * len(out['unfinished']))})",
                (project, *out["unfinished"])).fetchall()
            assert not left, (f"NEON-2: non-forced ship of {v} (carry_over_to={carry}) left active tickets on a"
                              f" released version: {[tuple(x) for x in left]}")


# ----------------------------------------------------------------------------- tests
class StatefulInvariants(unittest.TestCase):
    """Random operation sequences; data invariants checked after every step."""

    def test_invariants_hold_under_random_operations(self):
        for i in range(max(1, ITERS // 100)):
            with self.subTest(seed=SEED + i):
                self._run(SEED + i, 120)

    def _run(self, seed, steps):
        with tempfile.TemporaryDirectory() as tmp:
            store = _new_store(tmp)
            seen: list = []
            store.add_listener(seen.append)
            m = Model(store, random.Random(seed), seen)
            try:
                for _ in range(steps):
                    m.step()
                    bad = check_invariants(store)
                    if bad:
                        raise AssertionError(bad)
            except AssertionError as e:
                self.fail(f"seed={seed}: {e}\nlast ops:\n  " + "\n  ".join(m.log[-8:]))
            finally:
                store.close()

    def test_neon41_carry_over_target_is_validated(self):
        """NEON-41: carry_over_to may not be the shipped version or a released/cancelled release; an unknown
        version is recorded as a planned release so carried tickets never point at a phantom version."""
        with tempfile.TemporaryDirectory() as tmp:
            store = _new_store(tmp)
            try:
                for v, status in (("1.0.0", None), ("1.1.0", "cancelled")):
                    store.create_release("app", {"version": v, **({"status": status} if status else {})}, "t")
                store.ship_release("app", "1.0.0", {}, "t")
                store.create_release("app", {"version": "1.2.4"}, "t")
                key = store.create_ticket("app", {"title": "x", "type": "bug", "urgency": "P1",
                                                  "target_release": "1.2.4"}, "t")["key"]
                for bad in ("1.2.4", "1.0.0", "1.1.0"):
                    with self.assertRaises(Invalid, msg=bad):
                        store.ship_release("app", "1.2.4", {"carry_over_to": bad}, "t")
                    self.assertEqual(store.get_ticket(key)["target_release"], "1.2.4")
                    self.assertEqual(store.get_project("app")["version"], "1.2.3")  # failed ship: no bump
                out = store.ship_release("app", "1.2.4", {"carry_over_to": "7.7.7"}, "t")
                self.assertTrue(out["carry_over_release_created"])
                self.assertEqual(store.get_ticket(key)["target_release"], "7.7.7")
                self.assertIn(("7.7.7", "planned"),
                              [(r["version"], r["status"]) for r in store.list_releases("app")])
                self.assertEqual(check_invariants(store), [])
            finally:
                store.close()

class RegressionProperties(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = _new_store(self.tmp.name)
        self.rnd = random.Random(SEED)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_neon1_unknown_release_never_ships(self):
        for _ in range(ITERS // 4):
            v = f"{self.rnd.randint(0, 99)}.{self.rnd.randint(0, 99)}.{self.rnd.randint(0, 99)}"
            before = self.store.get_project("app")["version"]
            if any(r["version"] == v for r in self.store.list_releases("app")):
                continue
            with self.assertRaises(NotFound):
                self.store.ship_release("app", v, {"force": self.rnd.random() < 0.5}, "t")
            self.assertEqual(self.store.get_project("app")["version"], before)

    def test_neon5_duplicate_of_never_dangles_self_or_cycles(self):
        keys = [self.store.create_ticket(p, {"title": "t", "type": "bug", "urgency": "P2"}, "t")["key"]
                for p in ("app",) * 6 + ("web",) * 2]
        for _ in range(ITERS):
            k, target = self.rnd.choice(keys), self.rnd.choice(keys + ["APP-404", "web-1", ""])
            try:
                self.store.update_ticket(k, {"duplicate_of": target,
                                             "status": self.rnd.choice(("duplicate", "open"))}, "t")
            except Invalid:
                pass
            self.assertEqual(check_invariants(self.store), [], f"after {k} duplicate_of {target!r}")

    def test_neon9_actor_always_starts_with_token_identity(self):
        h = Handler.__new__(Handler)
        alphabet = "abc() via\t‮\u0000ADMIN-_.é" + "x" * 5
        for _ in range(ITERS):
            claimed = "".join(self.rnd.choice(alphabet) for _ in range(self.rnd.randint(0, 150)))
            ident = self.rnd.choice(("admin", "alice", "claude-ci"))
            h.headers, h._identity = {"X-Neon-Actor": claimed}, ident
            actor = h.actor
            self.assertTrue(actor == ident or actor.startswith(f"{ident} (via "), (claimed, actor))
            self.assertLessEqual(len(actor), 100)

    def test_neon11_search_never_errors_and_finds_title_words(self):
        t = self.store.create_ticket("app", {"title": "Search is slow on big projects", "type": "bug",
                                             "urgency": "P2"}, "t")
        junk = '"*:^()-+NEAR AND OR NOT {}[]\\\'%_é中\U0001f600 '
        for _ in range(ITERS):
            q = "".join(self.rnd.choice(junk + "abc") for _ in range(self.rnd.randint(1, 40)))
            try:
                self.store.list_tickets("app", {"q": q})
                self.store.similar_tickets("app", q, status="all")
            except Invalid:
                pass  # e.g. empty text: a clean 400, never a SQLite error
        for word in ("search", "searching", "slow", "projects", t["key"].lower()):
            self.assertIn(t["key"], [x["key"] for x in self.store.list_tickets("app", {"q": word})], word)

    def test_neon13_report_count_matches_reports(self):
        keys = [self.store.create_ticket("app", {"title": "t", "type": "bug", "urgency": "P2"}, "t")["key"]
                for _ in range(5)]
        expected = {k: 1 for k in keys}
        for _ in range(ITERS // 2):
            k = self.rnd.choice(keys)
            self.store.add_report(k, {"feedback": "again", "source": self.rnd.choice((None, "email"))}, "t")
            expected[k] += 1
        for k in keys:
            t = self.store.get_ticket(k)
            self.assertEqual(t["report_count"], expected[k])
            self.assertEqual(len(t["reports"]), expected[k] - 1)

    def test_neon16_webhook_threshold_is_a_raise_into_the_band(self):
        for minimum in URGENCIES:
            for prev in URGENCIES:
                for new in URGENCIES:
                    ev = {"kind": "ticket_urgency_changed", "previous_urgency": prev, "ticket": {"urgency": new}}
                    want = URGENCY_RANK[new] <= URGENCY_RANK[minimum] < URGENCY_RANK[prev]
                    self.assertEqual(should_send(ev, minimum), want, (minimum, prev, new))
                ev = {"kind": "ticket_created", "ticket": {"urgency": prev}}
                self.assertEqual(should_send(ev, minimum), URGENCY_RANK[prev] <= URGENCY_RANK[minimum])


class HTTPBodyLimitProperty(unittest.TestCase):
    """max_body_bytes is enforced for every Content-Length a client can send."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cfg = Config(host="127.0.0.1", port=0, db_path=os.path.join(cls.tmp.name, "n.db"), token="tok",
                     backup_dir=cls.tmp.name, backup_max_age_hours=13, min_free_mb=1, max_body_bytes=512)
        cls.server = make_server(cfg)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def post(self, content_length: str, body: bytes) -> str:
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.sendall(b"POST /api/v1/projects HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer tok\r\n"
                      b"Content-Length: " + content_length.encode() + b"\r\n\r\n" + body)
            s.shutdown(socket.SHUT_WR)
            data = b""
            while chunk := s.recv(65536):
                data += chunk
        return data.decode(errors="replace")

    def test_oversized_body_is_always_rejected(self):
        """NEON-38: Content-Length: -1 used to make the server read the body to EOF, bypassing max_body_bytes."""
        rnd = random.Random(SEED)
        for i in range(20):
            body = b'{"slug":"p%d","brief":"%s"}' % (i, b"A" * rnd.randint(600, 5000))
            cl = rnd.choice(("-1", "-5", "+5", "abc", "1e3", " -1", str(len(body))))
            resp = self.post(cl, body)
            self.assertIn(" 400 ", resp.split("\r\n")[0], f"Content-Length {cl}: {len(body)}-byte body not rejected")


if __name__ == "__main__":
    unittest.main()
