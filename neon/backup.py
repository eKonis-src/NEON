"""Online, integrity-checked, compressed SQLite backups with retention.

    python3 -m neon.backup run              # take a backup now (safe while the server runs)
    python3 -m neon.backup list
    python3 -m neon.backup verify FILE
    python3 -m neon.backup restore FILE     # stop the server first

Retention: the newest NEON_BACKUP_KEEP (default 28) backups, plus the newest backup of
each of the last NEON_BACKUP_KEEP_DAYS (default 30) days. If NEON_BACKUP_REMOTE is set
(an rsync destination such as user@host:/srv/neon-backups/), the backup dir is mirrored there.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

from .config import Config

PREFIX, SUFFIX = "neon-", ".db.gz"
STATUS_FILE = "last_backup.json"


def _ts() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _fsync_dir(path: str) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _integrity(db_file: str) -> str:
    conn = sqlite3.connect(f"file:{db_file}?mode=ro", uri=True)
    try:
        return conn.execute("PRAGMA integrity_check").fetchone()[0]
    finally:
        conn.close()


def run_backup(db_path: str, backup_dir: str, keep: int = 28, keep_days: int = 30,
               remote: str | None = None) -> dict:
    if not os.path.exists(db_path):
        raise FileNotFoundError(db_path)
    os.makedirs(backup_dir, exist_ok=True)
    name = f"{PREFIX}{_ts()}{SUFFIX}"
    final = os.path.join(backup_dir, name)
    with tempfile.TemporaryDirectory(dir=backup_dir, prefix=".tmp-") as tmp:
        snapshot = os.path.join(tmp, "snapshot.db")
        src = sqlite3.connect(db_path, timeout=30)
        dst = sqlite3.connect(snapshot)
        try:
            src.backup(dst)  # consistent online copy, works alongside WAL writers
        finally:
            dst.close()
            src.close()
        result = _integrity(snapshot)
        if result != "ok":
            raise RuntimeError(f"backup snapshot failed integrity check: {result}")
        partial = os.path.join(tmp, name)
        sha = hashlib.sha256()
        with open(snapshot, "rb") as fin, gzip.open(partial, "wb", compresslevel=6) as fout:
            for chunk in iter(lambda: fin.read(1 << 20), b""):
                sha.update(chunk)
                fout.write(chunk)
        with open(partial, "rb") as f:
            os.fsync(f.fileno())
        os.replace(partial, final)
    _fsync_dir(backup_dir)
    status = {
        "file": final, "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "size_bytes": os.path.getsize(final), "sha256_uncompressed": sha.hexdigest(),
    }
    tmp_status = os.path.join(backup_dir, f".{STATUS_FILE}.tmp")
    with open(tmp_status, "w") as f:
        json.dump(status, f, indent=2)
    os.replace(tmp_status, os.path.join(backup_dir, STATUS_FILE))
    status["pruned"] = prune(backup_dir, keep, keep_days)
    if remote:
        subprocess.run(["rsync", "-a", "--delete", f"{backup_dir.rstrip('/')}/", remote], check=True, timeout=600)
        status["remote"] = remote
    return status


def list_backups(backup_dir: str) -> list[str]:
    if not os.path.isdir(backup_dir):
        return []
    return sorted((f for f in os.listdir(backup_dir) if f.startswith(PREFIX) and f.endswith(SUFFIX)), reverse=True)


def prune(backup_dir: str, keep: int, keep_days: int) -> list[str]:
    files = list_backups(backup_dir)  # newest first; names sort chronologically
    keepers = set(files[:keep])
    days_seen: list[str] = []
    for f in files:
        day = f[len(PREFIX):len(PREFIX) + 8]
        if day not in days_seen:
            days_seen.append(day)
            if len(days_seen) <= keep_days:
                keepers.add(f)
    removed = [f for f in files if f not in keepers]
    for f in removed:
        os.remove(os.path.join(backup_dir, f))
    return removed


def last_backup(backup_dir: str) -> dict | None:
    try:
        with open(os.path.join(backup_dir, STATUS_FILE)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _decompress(src: str, dst: str) -> None:
    with gzip.open(src, "rb") as fin, open(dst, "wb") as fout:
        shutil.copyfileobj(fin, fout, 1 << 20)


def verify(path: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        db_file = os.path.join(tmp, "verify.db")
        _decompress(path, db_file)
        result = _integrity(db_file)
        conn = sqlite3.connect(db_file)
        try:
            counts = {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                      for t in ("projects", "tickets", "releases", "events")}
            version = conn.execute("PRAGMA user_version").fetchone()[0]
        finally:
            conn.close()
    return {"file": path, "integrity": result, "schema_version": version, "rows": counts, "ok": result == "ok"}


def restore(path: str, db_path: str) -> dict:
    """Replace the live DB with a backup. The current DB is kept as <db>.pre-restore-<ts>."""
    check = verify(path)
    if not check["ok"]:
        raise RuntimeError(f"refusing to restore a corrupt backup: {check['integrity']}")
    os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
    saved = None
    if os.path.exists(db_path):
        saved = f"{db_path}.pre-restore-{_ts()}"
        # Checkpoint WAL so the saved copy is self-contained.
        conn = sqlite3.connect(db_path)
        try:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        finally:
            conn.close()
        shutil.copy2(db_path, saved)
    tmp = f"{db_path}.restoring"
    _decompress(path, tmp)
    for ext in ("-wal", "-shm"):
        if os.path.exists(db_path + ext):
            os.remove(db_path + ext)
    os.replace(tmp, db_path)
    return {"restored_from": path, "db": db_path, "previous_db_saved_as": saved, "rows": check["rows"]}


def main(argv=None) -> int:
    cfg = Config.from_env(webhooks=False)  # backups must not depend on webhook config
    p = argparse.ArgumentParser(prog="neon-backup", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run")
    sub.add_parser("list")
    sub.add_parser("verify").add_argument("file")
    sub.add_parser("restore").add_argument("file")
    args = p.parse_args(argv)
    try:
        if args.cmd == "run":
            out = run_backup(cfg.db_path, cfg.backup_dir,
                             keep=int(os.environ.get("NEON_BACKUP_KEEP", "28")),
                             keep_days=int(os.environ.get("NEON_BACKUP_KEEP_DAYS", "30")),
                             remote=os.environ.get("NEON_BACKUP_REMOTE") or None)
        elif args.cmd == "list":
            out = {"backup_dir": cfg.backup_dir, "last": last_backup(cfg.backup_dir),
                   "files": list_backups(cfg.backup_dir)}
        elif args.cmd == "verify":
            out = verify(args.file)
        else:
            out = restore(args.file, cfg.db_path)
    except Exception as e:  # noqa: BLE001 - CLI boundary
        print(json.dumps({"ok": False, "error": str(e)}), file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2))
    return 0 if out.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
