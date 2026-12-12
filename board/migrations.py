#!/usr/bin/env python3
"""board/migrations.py — Automatic versioned SQLite schema migrations (stdlib only).

Tracks applied schema versions in `schema_migrations`, creates an automatic
timestamped backup before mutating any existing non-empty database, and applies
each pending migration atomically in its own transaction.

Provenance:
- Assistant Involvement: Created with Google Antigravity Assistant
- Timestamp: 2026-12-06T19:30:00Z
- Origin Host: workstation
- Conversation ID: cd041b02-28d5-4ef1-8984-958155fb0fb4
"""

from __future__ import annotations

import shutil
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

DEFAULT_SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
_MIGRATION_LOCK = threading.Lock()


def _iter_sql_statements(sql: str) -> List[str]:
    """Split a SQL script into individual complete statements without implicit commits."""
    stmts: List[str] = []
    buf: List[str] = []
    for line in sql.splitlines():
        stripped = line.strip()
        if not buf and (not stripped or stripped.startswith("--")):
            continue
        buf.append(line)
        candidate = "\n".join(buf).strip()
        if sqlite3.complete_statement(candidate):
            stmts.append(candidate)
            buf = []
    leftover = "\n".join(buf).strip()
    if leftover and not all(l.strip().startswith("--") or not l.strip() for l in buf):
        stmts.append(leftover)
    return stmts


def _m1_baseline(conn: sqlite3.Connection, schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
    """Idempotently ensure all baseline tables and indexes from schema.sql exist."""
    schema_sql = schema_path.read_text(encoding="utf-8")
    for stmt in _iter_sql_statements(schema_sql):
        conn.execute(stmt)


def _m2_workers_agent_type(conn: sqlite3.Connection, _schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
    """Add workers.agent_type column if missing on legacy databases."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(workers)").fetchall()}
    if "agent_type" not in cols:
        conn.execute("ALTER TABLE workers ADD COLUMN agent_type TEXT NOT NULL DEFAULT 'cli'")


def _m3_tasks_archived_at(conn: sqlite3.Connection, _schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
    """Add tasks.archived_at column if missing on existing v1/v2 databases."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    if "archived_at" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN archived_at INTEGER")


def _m4_oauth_persistent_tables(conn: sqlite3.Connection, _schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
    """Create persistent OAuth 2.1 client and hashed token tables if missing."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS oauth_clients (
            client_id          TEXT PRIMARY KEY,
            client_name        TEXT NOT NULL DEFAULT 'MCP Client',
            redirect_uris_json TEXT NOT NULL DEFAULT '[]',
            created_at         INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS oauth_tokens (
            id                 INTEGER PRIMARY KEY AUTOINCREMENT,
            access_hash        TEXT NOT NULL UNIQUE,
            refresh_hash       TEXT NOT NULL UNIQUE,
            client_id          TEXT NOT NULL DEFAULT '',
            parent_prefix      TEXT NOT NULL DEFAULT '',
            identity_json      TEXT NOT NULL,
            access_expires_at  INTEGER NOT NULL,
            refresh_expires_at INTEGER NOT NULL,
            created_at         INTEGER NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_oauth_tokens_access  ON oauth_tokens(access_hash)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_oauth_tokens_refresh ON oauth_tokens(refresh_hash)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_oauth_tokens_parent  ON oauth_tokens(parent_prefix)")


MIGRATIONS: List[Tuple[int, str, Callable[..., None]]] = [
    (1, "baseline_schema", _m1_baseline),
    (2, "workers_agent_type_column", _m2_workers_agent_type),
    (3, "tasks_archived_at_column", _m3_tasks_archived_at),
    (4, "oauth_persistent_tables", _m4_oauth_persistent_tables),
]


def _read_applied_versions(db_path: Path, read_only: bool = False) -> set[int]:
    """Return the set of migration versions already recorded in schema_migrations."""
    if not db_path.is_file() or db_path.stat().st_size == 0:
        return set()
    if read_only:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
    else:
        conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    try:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
        ).fetchone()
        if not exists:
            return set()
        rows = conn.execute("SELECT version FROM schema_migrations").fetchall()
        return {int(r[0]) for r in rows}
    finally:
        conn.close()


def _backup_sqlite(db_path: Path, backup_path: Path) -> None:
    """Create a consistent backup including any committed WAL frames."""
    src = sqlite3.connect(str(db_path), timeout=15.0)
    dst = sqlite3.connect(str(backup_path))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    try:
        shutil.copymode(db_path, backup_path)
    except OSError:
        pass


def run_migrations(
    db_path: Path,
    schema_path: Path = DEFAULT_SCHEMA_PATH,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """Check and apply pending SQLite migrations.

    When `dry_run` is False and pending migrations exist on an existing non-empty
    database, creates a consistent backup `<db_path>.bak-v<current>-<ts>` before
    applying any changes.
    """
    db_path = Path(db_path)
    schema_path = Path(schema_path)

    with _MIGRATION_LOCK:
        applied_versions = _read_applied_versions(db_path, read_only=dry_run)
        current_ver = max(applied_versions) if applied_versions else 0
        pending = [(v, name, fn) for (v, name, fn) in MIGRATIONS if v not in applied_versions]

        if dry_run or not pending:
            return {
                "current_version": current_ver,
                "pending": [{"version": v, "name": name} for v, name, _ in pending],
                "applied": [],
                "backup_path": None,
            }

        backup_path: Optional[Path] = None
        if db_path.is_file() and db_path.stat().st_size > 0:
            ts = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
            backup_path = Path(f"{db_path}.bak-v{current_ver}-{ts}")
            _backup_sqlite(db_path, backup_path)

        db_path.parent.mkdir(parents=True, exist_ok=True)
        applied_now: List[Dict[str, Any]] = []

        conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version INTEGER PRIMARY KEY, "
                "name TEXT NOT NULL, "
                "applied_at INTEGER NOT NULL"
                ")"
            )
            for ver, name, fn in pending:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    fn(conn, schema_path)
                    conn.execute(
                        "INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, ?)",
                        (ver, name, int(time.time())),
                    )
                    conn.execute("COMMIT")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
                applied_now.append({"version": ver, "name": name})
                current_ver = max(current_ver, ver)
        finally:
            conn.close()

        return {
            "current_version": current_ver,
            "pending": [],
            "applied": applied_now,
            "backup_path": str(backup_path) if backup_path else None,
        }
