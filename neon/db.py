"""SQLite connection handling and schema migrations.

Migrations are append-only: add a new entry to MIGRATIONS, never edit an old one.
The applied version is tracked in PRAGMA user_version.

A migration is either a script (split on ';', so no semicolons inside statements) or a list of
statements executed as-is (use that form when a statement contains ';', e.g. trigger bodies).
"""
from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone

MIGRATIONS: dict[int, str | list[str]] = {
    1: """
    CREATE TABLE projects (
        id           INTEGER PRIMARY KEY,
        slug         TEXT NOT NULL UNIQUE,
        name         TEXT NOT NULL,
        key_prefix   TEXT NOT NULL UNIQUE,
        brief        TEXT NOT NULL DEFAULT '',
        state        TEXT NOT NULL DEFAULT '',
        version      TEXT NOT NULL DEFAULT '0.0.0',
        repo_url     TEXT,
        ticket_seq   INTEGER NOT NULL DEFAULT 0,
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL
    );

    CREATE TABLE releases (
        id           INTEGER PRIMARY KEY,
        project_id   INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        version      TEXT NOT NULL,
        status       TEXT NOT NULL DEFAULT 'planned'
                     CHECK (status IN ('planned','in_progress','released','cancelled')),
        title        TEXT,
        notes        TEXT NOT NULL DEFAULT '',
        target_date  TEXT,
        released_at  TEXT,
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL,
        UNIQUE (project_id, version)
    );

    CREATE TABLE tickets (
        id             INTEGER PRIMARY KEY,
        project_id     INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        key            TEXT NOT NULL UNIQUE,
        title          TEXT NOT NULL,
        description    TEXT NOT NULL DEFAULT '',
        raw_feedback   TEXT,
        type           TEXT NOT NULL CHECK (type IN
                       ('bug','feature','improvement','performance','security','docs','chore','question')),
        urgency        TEXT NOT NULL CHECK (urgency IN ('P0','P1','P2','P3')),
        status         TEXT NOT NULL DEFAULT 'open' CHECK (status IN
                       ('open','in_progress','blocked','in_review','done','wontfix','duplicate')),
        target_release TEXT,
        component      TEXT,
        tags           TEXT NOT NULL DEFAULT '[]',
        reporter       TEXT,
        assignee       TEXT,
        source         TEXT,
        ai_rationale   TEXT,
        confidence     REAL CHECK (confidence IS NULL OR (confidence >= 0 AND confidence <= 1)),
        duplicate_of   TEXT,
        created_at     TEXT NOT NULL,
        updated_at     TEXT NOT NULL,
        closed_at      TEXT
    );
    CREATE INDEX ix_tickets_project_status  ON tickets(project_id, status);
    CREATE INDEX ix_tickets_project_updated ON tickets(project_id, updated_at);
    CREATE INDEX ix_tickets_project_release ON tickets(project_id, target_release);

    -- Append-only audit log: every change to a ticket/project/release lands here.
    CREATE TABLE events (
        id          INTEGER PRIMARY KEY,
        project_id  INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        ticket_id   INTEGER REFERENCES tickets(id) ON DELETE CASCADE,
        ts          TEXT NOT NULL,
        actor       TEXT,
        kind        TEXT NOT NULL,
        field       TEXT,
        old_value   TEXT,
        new_value   TEXT,
        body        TEXT
    );
    CREATE INDEX ix_events_project_ts ON events(project_id, ts);
    CREATE INDEX ix_events_ticket_ts  ON events(ticket_id, ts);
    """,
    2: """
    -- Per-actor API tokens (NEON-9). Only the sha256 hex of a token is stored; rows are never
    -- deleted (revoked_at is set instead) and rotation replaces token_hash in place.
    CREATE TABLE api_tokens (
        id           INTEGER PRIMARY KEY,
        name         TEXT NOT NULL UNIQUE,
        token_hash   TEXT NOT NULL UNIQUE,
        created_at   TEXT NOT NULL,
        created_by   TEXT,
        last_used_at TEXT,
        revoked_at   TEXT
    );
    """,
    # NEON-11: full-text search over tickets (external-content FTS5, kept in sync by triggers).
    3: [
        """CREATE VIRTUAL TABLE tickets_fts USING fts5(
            title, description, raw_feedback, component, tags,
            content='tickets', content_rowid='id', tokenize='porter unicode61')""",
        """CREATE TRIGGER tickets_fts_ai AFTER INSERT ON tickets BEGIN
            INSERT INTO tickets_fts(rowid, title, description, raw_feedback, component, tags)
            VALUES (new.id, new.title, new.description, new.raw_feedback, new.component, new.tags);
        END""",
        """CREATE TRIGGER tickets_fts_ad AFTER DELETE ON tickets BEGIN
            INSERT INTO tickets_fts(tickets_fts, rowid, title, description, raw_feedback, component, tags)
            VALUES ('delete', old.id, old.title, old.description, old.raw_feedback, old.component, old.tags);
        END""",
        """CREATE TRIGGER tickets_fts_au AFTER UPDATE OF title, description, raw_feedback, component, tags
            ON tickets BEGIN
            INSERT INTO tickets_fts(tickets_fts, rowid, title, description, raw_feedback, component, tags)
            VALUES ('delete', old.id, old.title, old.description, old.raw_feedback, old.component, old.tags);
            INSERT INTO tickets_fts(rowid, title, description, raw_feedback, component, tags)
            VALUES (new.id, new.title, new.description, new.raw_feedback, new.component, new.tags);
        END""",
        "INSERT INTO tickets_fts(tickets_fts) VALUES ('rebuild')",
    ],
    4: """
    -- Typed links between tickets (NEON-12). 'relates' is symmetric and stored once.
    CREATE TABLE ticket_links (
        id             INTEGER PRIMARY KEY,
        project_id     INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        src_ticket_id  INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
        dst_ticket_id  INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
        kind           TEXT NOT NULL CHECK (kind IN ('relates','blocks','regression_of','duplicate_of')),
        created_at     TEXT NOT NULL,
        actor          TEXT,
        UNIQUE (src_ticket_id, dst_ticket_id, kind)
    );
    CREATE INDEX ix_ticket_links_src ON ticket_links(src_ticket_id);
    CREATE INDEX ix_ticket_links_dst ON ticket_links(dst_ticket_id);

    -- Backfill from tickets.duplicate_of where the target exists (same project, not itself).
    INSERT OR IGNORE INTO ticket_links(project_id, src_ticket_id, dst_ticket_id, kind, created_at, actor)
    SELECT t.project_id, t.id, d.id, 'duplicate_of', t.updated_at, 'migration'
      FROM tickets t
      JOIN tickets d ON d.key = UPPER(TRIM(t.duplicate_of))
     WHERE t.duplicate_of IS NOT NULL AND d.id <> t.id AND d.project_id = t.project_id
     ORDER BY t.id;
    """,
    # NEON-13: how many times a ticket's issue has been reported (1 = the original report).
    5: """
    ALTER TABLE tickets ADD COLUMN report_count INTEGER NOT NULL DEFAULT 1;
    CREATE INDEX ix_tickets_project_reports ON tickets(project_id, report_count);
    """,
    # NEON-14: how a ticket was resolved (commit SHA / PR URL, and a user-facing note).
    6: """
    ALTER TABLE tickets ADD COLUMN fixed_in TEXT;
    ALTER TABLE tickets ADD COLUMN resolution_note TEXT;
    """,
    # NEON-59: optimistic concurrency. `version` starts at 1 and the trigger bumps it on every
    # UPDATE of a ticket row (whatever code path wrote it), so it is the ticket's ETag.
    # recursive_triggers is off, so the trigger's own UPDATE does not re-fire it.
    7: [
        "ALTER TABLE tickets ADD COLUMN version INTEGER NOT NULL DEFAULT 1",
        """CREATE TRIGGER tickets_version_au AFTER UPDATE ON tickets
            WHEN new.version = old.version BEGIN
            UPDATE tickets SET version = old.version + 1 WHERE id = new.id;
        END""",
    ],
    # NEON-24: snapshot of the AI's triage at creation, and `triage_corrected` events.
    # Backfill: a ticket counts as AI-triaged if it was created with a confidence or an ai_rationale.
    # Its original type/urgency/component/target_release/confidence are exactly reconstructible:
    # every later change logged a ticket_updated event with the old value, so the original is the
    # old_value of the earliest such event, else the current value. The snapshot's actor is the
    # ticket_created actor. Past changes of those four fields by another actor (compared on the
    # X-Neon-Actor part of "token (via actor)") are backfilled as triage_corrected events with the
    # change's own ts and actor; release carry-over is not a correction. The version trigger is
    # dropped around the backfill so it does not bump every ticket's version (ETag).
    8: [
        "ALTER TABLE tickets ADD COLUMN ai_triage TEXT",
        "DROP TRIGGER tickets_version_au",
        """UPDATE tickets SET ai_triage = (
            SELECT json_object(
                'type', COALESCE((SELECT old_value FROM events WHERE ticket_id = t.id AND kind = 'ticket_updated'
                                  AND field = 'type' ORDER BY id LIMIT 1), t.type),
                'urgency', COALESCE((SELECT old_value FROM events WHERE ticket_id = t.id AND kind = 'ticket_updated'
                                     AND field = 'urgency' ORDER BY id LIMIT 1), t.urgency),
                'component', CASE WHEN EXISTS (SELECT 1 FROM events WHERE ticket_id = t.id
                                               AND kind = 'ticket_updated' AND field = 'component')
                    THEN (SELECT old_value FROM events WHERE ticket_id = t.id AND kind = 'ticket_updated'
                          AND field = 'component' ORDER BY id LIMIT 1) ELSE t.component END,
                'target_release', CASE WHEN EXISTS (SELECT 1 FROM events WHERE ticket_id = t.id
                                                    AND kind = 'ticket_updated' AND field = 'target_release')
                    THEN (SELECT old_value FROM events WHERE ticket_id = t.id AND kind = 'ticket_updated'
                          AND field = 'target_release' ORDER BY id LIMIT 1) ELSE t.target_release END,
                'confidence', CASE WHEN EXISTS (SELECT 1 FROM events WHERE ticket_id = t.id
                                                AND kind = 'ticket_updated' AND field = 'confidence')
                    THEN CAST((SELECT old_value FROM events WHERE ticket_id = t.id AND kind = 'ticket_updated'
                               AND field = 'confidence' ORDER BY id LIMIT 1) AS REAL) ELSE t.confidence END,
                'actor', (SELECT actor FROM events WHERE ticket_id = t.id AND kind = 'ticket_created'
                          ORDER BY id LIMIT 1)))
          FROM tickets t WHERE t.id = tickets.id""",
        # not AI-triaged: neither a confidence nor a rationale at creation
        """UPDATE tickets SET ai_triage = NULL
            WHERE json_extract(ai_triage, '$.confidence') IS NULL AND ai_rationale IS NULL""",
        """CREATE TRIGGER tickets_version_au AFTER UPDATE ON tickets
            WHEN new.version = old.version BEGIN
            UPDATE tickets SET version = old.version + 1 WHERE id = new.id;
        END""",
        """INSERT INTO events(project_id, ticket_id, ts, actor, kind, field, old_value, new_value, body)
        SELECT e.project_id, e.ticket_id, e.ts, e.actor, 'triage_corrected', e.field,
               json_extract(t.ai_triage, '$.' || e.field), e.new_value,
               'was ' || COALESCE(e.old_value, '(none)') || '; backfilled by migration'
          FROM events e JOIN tickets t ON t.id = e.ticket_id
         WHERE e.kind = 'ticket_updated' AND t.ai_triage IS NOT NULL
           AND e.field IN ('type', 'urgency', 'component', 'target_release')
           AND COALESCE(e.body, '') <> 'carried over at release'
           AND COALESCE(CASE WHEN instr(e.actor, ' (via ') > 0 AND substr(e.actor, -1) = ')'
                             THEN substr(e.actor, instr(e.actor, ' (via ') + 6,
                                         length(e.actor) - instr(e.actor, ' (via ') - 6)
                             ELSE e.actor END, '')
            <> COALESCE(CASE WHEN instr(json_extract(t.ai_triage, '$.actor'), ' (via ') > 0
                                  AND substr(json_extract(t.ai_triage, '$.actor'), -1) = ')'
                             THEN substr(json_extract(t.ai_triage, '$.actor'),
                                         instr(json_extract(t.ai_triage, '$.actor'), ' (via ') + 6,
                                         length(json_extract(t.ai_triage, '$.actor'))
                                         - instr(json_extract(t.ai_triage, '$.actor'), ' (via ') - 6)
                             ELSE json_extract(t.ai_triage, '$.actor') END, '')
         ORDER BY e.id""",
    ],
    # NEON-68: report and comment text become searchable. tickets_fts turns into a regular FTS5 table
    # (it keeps its own copy of the text) with an extra `notes` column: the ticket's comments, its
    # reports and those of tickets merged into it as duplicates (NEON-34), incl. each merged ticket's
    # original feedback. Ticket columns stay in sync through triggers; `notes` is maintained by the
    # store (Store._index_notes) because it spans the duplicate subtree, which triggers can't walk.
    9: [
        "DROP TRIGGER tickets_fts_ai",
        "DROP TRIGGER tickets_fts_ad",
        "DROP TRIGGER tickets_fts_au",
        "DROP TABLE tickets_fts",
        """CREATE VIRTUAL TABLE tickets_fts USING fts5(
            title, description, raw_feedback, component, tags, notes, tokenize='porter unicode61')""",
        """CREATE TRIGGER tickets_fts_ai AFTER INSERT ON tickets BEGIN
            INSERT INTO tickets_fts(rowid, title, description, raw_feedback, component, tags, notes)
            VALUES (new.id, new.title, new.description, new.raw_feedback, new.component, new.tags, '');
        END""",
        """CREATE TRIGGER tickets_fts_ad AFTER DELETE ON tickets BEGIN
            DELETE FROM tickets_fts WHERE rowid = old.id;
        END""",
        """CREATE TRIGGER tickets_fts_au AFTER UPDATE OF title, description, raw_feedback, component, tags
            ON tickets BEGIN
            UPDATE tickets_fts SET title = new.title, description = new.description,
                raw_feedback = new.raw_feedback, component = new.component, tags = new.tags
            WHERE rowid = new.id;
        END""",
        # backfill: same text as Store._index_notes, for every ticket at once
        """WITH RECURSIVE sub(root, id) AS (
            SELECT id, id FROM tickets
            UNION SELECT sub.root, l.src_ticket_id FROM ticket_links l JOIN sub ON l.dst_ticket_id = sub.id
                JOIN tickets d ON d.id = l.src_ticket_id WHERE l.kind = 'duplicate_of' AND d.status = 'duplicate'),
        texts(root, ord, body) AS (
            SELECT ticket_id, id, body FROM events WHERE kind = 'comment' AND ticket_id IS NOT NULL
            UNION ALL SELECT sub.root, e.id, e.body FROM sub JOIN events e ON e.ticket_id = sub.id AND e.kind = 'report'
            UNION ALL SELECT sub.root, 0, COALESCE(NULLIF(d.raw_feedback, ''), NULLIF(d.description, ''), d.title)
                FROM sub JOIN tickets d ON d.id = sub.id WHERE sub.id <> sub.root)
        INSERT INTO tickets_fts(rowid, title, description, raw_feedback, component, tags, notes)
        SELECT t.id, t.title, t.description, t.raw_feedback, t.component, t.tags,
               COALESCE((SELECT group_concat(body, char(10)) FROM
                         (SELECT body FROM texts WHERE texts.root = t.id ORDER BY ord)), '')
          FROM tickets t""",
    ],
    # NEON-26: per-project settings (JSON object of documented keys, see store.SETTINGS) and the
    # triage review queue: tickets whose AI classification the project's triage_policy does not
    # let through on its own carry needs_review=1 until a human clears it.
    10: """
    ALTER TABLE projects ADD COLUMN settings TEXT NOT NULL DEFAULT '{}';
    ALTER TABLE tickets ADD COLUMN needs_review INTEGER NOT NULL DEFAULT 0;
    CREATE INDEX ix_tickets_project_review ON tickets(project_id, needs_review);
    """,
    # NEON-62: Idempotency-Key on creates. One row per (scope, key): the request's fingerprint and the
    # response it got, written in the same transaction as the write itself. Pruned after the window.
    11: """
    CREATE TABLE idempotency_keys (
        id           INTEGER PRIMARY KEY,
        scope        TEXT NOT NULL,
        key          TEXT NOT NULL,
        fingerprint  TEXT NOT NULL,
        status       INTEGER NOT NULL,
        response     TEXT NOT NULL,
        created_at   TEXT NOT NULL,
        UNIQUE (scope, key)
    );
    CREATE INDEX ix_idempotency_keys_created ON idempotency_keys(created_at);
    """,
    # NEON-30: raw feedback inbox. Items arrive `pending` (from Slack workflows, email-to-webhook,
    # support tools) and an agent resolves each one: filed/merged -> ticket_key, ignored -> note.
    # external_id makes intake idempotent per project (NULLs never collide in a UNIQUE index).
    12: """
    CREATE TABLE inbox_items (
        id           INTEGER PRIMARY KEY,
        project_id   INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
        external_id  TEXT,
        text         TEXT NOT NULL,
        source       TEXT,
        reporter     TEXT,
        url          TEXT,
        status       TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending','filed','merged','ignored')),
        ticket_key   TEXT,
        note         TEXT,
        submitted_by TEXT,
        resolved_by  TEXT,
        resolved_at  TEXT,
        created_at   TEXT NOT NULL,
        updated_at   TEXT NOT NULL,
        UNIQUE (project_id, external_id)
    );
    CREATE INDEX ix_inbox_project_status ON inbox_items(project_id, status, id);
    """,
    # NEON-72: the done tickets a release contained when it shipped (with the resolution they shipped
    # with), so its patch notes stay stable when a ticket is reopened or retargeted afterwards.
    # Backfilled for releases already shipped from what they contain now.
    13: """
    CREATE TABLE release_tickets (
        release_id      INTEGER NOT NULL REFERENCES releases(id) ON DELETE CASCADE,
        ticket_id       INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
        fixed_in        TEXT,
        resolution_note TEXT,
        closed_at       TEXT,
        shipped_at      TEXT NOT NULL,
        PRIMARY KEY (release_id, ticket_id)
    );
    CREATE INDEX ix_release_tickets_ticket ON release_tickets(ticket_id);

    INSERT OR IGNORE INTO release_tickets(release_id, ticket_id, fixed_in, resolution_note, closed_at, shipped_at)
    SELECT r.id, t.id, t.fixed_in, t.resolution_note, t.closed_at, COALESCE(r.released_at, r.updated_at)
      FROM releases r
      JOIN tickets t ON t.project_id = r.project_id AND t.target_release = r.version AND t.status = 'done'
     WHERE r.status = 'released';
    """,
    # NEON-96: per-ticket watchers. `watcher` is an identity in the same namespace as assignees and
    # `assignee=me` (a per-actor token's name, else X-Neon-Actor). `reason` says how they came to watch:
    # manual (`ticket watch`), assignee or reporter (auto-watch). Additive; backfilled from current
    # assignees and from each ticket's creator (the caller part of its ticket_created actor: the token
    # name when it is a per-actor token, else the X-Neon-Actor after "via"), skipping anonymous.
    14: """
    CREATE TABLE ticket_watchers (
        ticket_id   INTEGER NOT NULL REFERENCES tickets(id) ON DELETE CASCADE,
        watcher     TEXT NOT NULL,
        reason      TEXT NOT NULL CHECK (reason IN ('manual','assignee','reporter')),
        created_at  TEXT NOT NULL,
        PRIMARY KEY (ticket_id, watcher)
    );
    CREATE INDEX ix_ticket_watchers_watcher ON ticket_watchers(watcher, ticket_id);

    INSERT OR IGNORE INTO ticket_watchers(ticket_id, watcher, reason, created_at)
    SELECT id, assignee, 'assignee', updated_at FROM tickets
     WHERE assignee IS NOT NULL AND TRIM(assignee) <> '';

    INSERT OR IGNORE INTO ticket_watchers(ticket_id, watcher, reason, created_at)
    SELECT ticket_id, who, 'reporter', ts FROM (
        SELECT e.ticket_id, e.ts,
               CASE WHEN instr(e.actor, ' (via ') > 0 AND substr(e.actor, -1) = ')' THEN
                        CASE WHEN substr(e.actor, 1, instr(e.actor, ' (via ') - 1)
                                  IN (SELECT name FROM api_tokens)
                             THEN substr(e.actor, 1, instr(e.actor, ' (via ') - 1)
                             ELSE substr(e.actor, instr(e.actor, ' (via ') + 6,
                                         length(e.actor) - instr(e.actor, ' (via ') - 6) END
                    ELSE e.actor END AS who
          FROM events e
         WHERE e.kind = 'ticket_created' AND e.ticket_id IS NOT NULL AND e.actor IS NOT NULL)
     WHERE who IS NOT NULL AND TRIM(who) <> '' AND who NOT IN ('anonymous', '-')
     ORDER BY ticket_id;
    """,
    # NEON-37: GitHub webhook deliveries already handled (X-GitHub-Delivery), with the response sent,
    # so a redelivery changes nothing and gets the same answer. Pruned after 30 days.
    15: """
    CREATE TABLE github_deliveries (
        delivery_id  TEXT PRIMARY KEY,
        event        TEXT NOT NULL,
        action       TEXT,
        result       TEXT NOT NULL,
        received_at  TEXT NOT NULL
    );
    CREATE INDEX ix_github_deliveries_received ON github_deliveries(received_at);
    """,
}

SCHEMA_VERSION = max(MIGRATIONS)


def now() -> str:
    """UTC timestamp, ISO-8601 with milliseconds; lexicographically sortable."""
    return iso(datetime.now(timezone.utc))


def iso(dt: datetime) -> str:
    """Format an aware datetime like `now()` (UTC, milliseconds, trailing Z)."""
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def connect(path: str) -> sqlite3.Connection:
    """Open a connection in autocommit mode; callers use explicit transactions."""
    if path != ":memory:":
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=15, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def migrate(conn: sqlite3.Connection) -> int:
    """Apply pending migrations atomically. Returns the resulting schema version."""
    current = schema_version(conn)
    if current > SCHEMA_VERSION:
        raise RuntimeError(
            f"database schema v{current} is newer than this NEON build (v{SCHEMA_VERSION})"
        )
    for version in sorted(v for v in MIGRATIONS if v > current):
        conn.execute("BEGIN IMMEDIATE")
        try:
            migration = MIGRATIONS[version]
            statements = migration if isinstance(migration, list) else _split(migration)
            for statement in statements:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version={version}")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return schema_version(conn)


def _split(script: str) -> list[str]:
    """Split a migration script into statements (no semicolons inside literals)."""
    lines = [ln for ln in script.splitlines() if not ln.strip().startswith("--")]
    return [s.strip() for s in "\n".join(lines).split(";") if s.strip()]
