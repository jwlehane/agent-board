#!/usr/bin/env python3
"""board/schema_v18.py — Additive Phase 1 (v18) SQLite schema migration (stdlib only).

Adds server-authoritative ``worker_profiles``, append-only ``install_runs`` and
``admin_runs`` audit tables, S1 origin/capability/install/admin columns on
``tasks``, pull-mode/auth/bench columns on ``workers``, and ``runs.session_name``.
Safe to run repeatedly (idempotent) on both fresh and upgraded databases.

Provenance:
- Assistant Involvement: Created with Google Antigravity
- Models: Gemini Neon (High) [design/plan], Gemini Helium (High) [build]
- Timestamp: 2026-12-30T20:35:00Z
- Ref: GBK-d5bea0c5
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

TASKS_V18_COLUMNS: Sequence[Tuple[str, str]] = (
    ("origin", "TEXT NOT NULL DEFAULT 'human'"),
    ("root_id", "TEXT"),
    ("generation", "INTEGER NOT NULL DEFAULT 0"),
    ("required_capabilities_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("min_size", "TEXT NOT NULL DEFAULT ''"),
    ("allow_metered", "INTEGER NOT NULL DEFAULT 0"),
    ("max_cost_usd", "REAL"),
    ("reroute_count", "INTEGER NOT NULL DEFAULT 0"),
    ("excluded_workers_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("failure_class", "TEXT"),
    ("install_request_json", "TEXT"),
    ("install_requested_by", "TEXT"),
    ("install_requested_origin", "TEXT"),
    ("install_approval_state", "TEXT NOT NULL DEFAULT 'none'"),
    ("install_approved_by", "TEXT"),
    ("install_approved_at", "INTEGER"),
    ("install_approval_hash", "TEXT"),
    ("install_approval_epoch", "INTEGER NOT NULL DEFAULT 0"),
    ("install_consumed_run_id", "INTEGER"),
    ("install_executed_at", "INTEGER"),
    ("needs_admin", "INTEGER NOT NULL DEFAULT 0"),
    ("admin_requested_by", "TEXT"),
    ("admin_requested_origin", "TEXT"),
    ("admin_approval_state", "TEXT NOT NULL DEFAULT 'none'"),
    ("admin_approved_by", "TEXT"),
    ("admin_approved_at", "INTEGER"),
    ("admin_approval_hash", "TEXT"),
    ("admin_approval_epoch", "INTEGER NOT NULL DEFAULT 0"),
)

WORKERS_V18_COLUMNS: Sequence[Tuple[str, str]] = (
    ("pull_mode", "TEXT NOT NULL DEFAULT 'auto'"),
    ("next_look_at", "INTEGER"),
    ("defer_reason", "TEXT NOT NULL DEFAULT ''"),
    ("auth_state", "TEXT NOT NULL DEFAULT 'ok'"),
    ("bench_until", "INTEGER"),
    ("bench_count", "INTEGER NOT NULL DEFAULT 0"),
)

RUNS_V18_COLUMNS: Sequence[Tuple[str, str]] = (
    ("session_name", "TEXT NOT NULL DEFAULT ''"),
)

LANES_V18_COLUMNS: Sequence[Tuple[str, str]] = (
    ("alias_transforms_json", "TEXT NOT NULL DEFAULT '{}'"),
)


def _add_missing_columns(
    conn: sqlite3.Connection,
    table: str,
    col_defs: Sequence[Tuple[str, str]],
) -> bool:
    """Idempotently add any missing columns to ``table`` if it exists."""
    exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    if not exists:
        return False
    existing = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for col_name, col_type in col_defs:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}")
    return True


def _backfill_task_root_ids(conn: sqlite3.Connection) -> None:
    """Backfill ``tasks.root_id`` for existing rows using cycle-safe parent walks."""
    rows = conn.execute("SELECT id, parent_id, root_id FROM tasks").fetchall()
    if not rows:
        return
    parents: Dict[str, Optional[str]] = {}
    updates: List[Tuple[str, str]] = []
    for row in rows:
        tid = str(row[0])
        pid = str(row[1]).strip() if row[1] else None
        parents[tid] = pid or None
    for row in rows:
        tid = str(row[0])
        if row[2]:
            continue
        cur = tid
        visited = {tid}
        while True:
            nxt = parents.get(cur)
            if not nxt or nxt not in parents or nxt in visited:
                break
            visited.add(nxt)
            cur = nxt
        updates.append((cur, tid))
    if updates:
        conn.executemany("UPDATE tasks SET root_id=? WHERE id=? AND root_id IS NULL", updates)


def apply_migration_v18(conn: sqlite3.Connection, _schema_path: Path | None = None) -> None:
    """Apply additive Phase 1 (v18) tables, columns, indexes, and root_id backfill."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS worker_profiles (
            worker_id                 TEXT PRIMARY KEY,
            allowed_capabilities_json TEXT NOT NULL DEFAULT '[]',
            denied_capabilities_json  TEXT NOT NULL DEFAULT '[]',
            size                      TEXT NOT NULL DEFAULT 'standard',
            budget_pool_id            TEXT NOT NULL DEFAULT '',
            cost_model                TEXT NOT NULL DEFAULT 'flat',
            board_access              TEXT NOT NULL DEFAULT 'cli',
            allow_installs            INTEGER NOT NULL DEFAULT 0,
            allow_sudo_installs       INTEGER NOT NULL DEFAULT 0,
            admin_policy_json         TEXT NOT NULL DEFAULT '{}',
            human_notes               TEXT NOT NULL DEFAULT '',
            locked_by_human_json      TEXT NOT NULL DEFAULT '[]',
            updated_by                TEXT NOT NULL DEFAULT '',
            created_at                INTEGER NOT NULL DEFAULT 0,
            updated_at                INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS install_runs (
            id                     INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id                TEXT NOT NULL,
            run_id                 INTEGER,
            worker_id              TEXT NOT NULL DEFAULT '',
            requested_by           TEXT NOT NULL DEFAULT '',
            requested_origin       TEXT NOT NULL DEFAULT 'human',
            approved_by            TEXT NOT NULL DEFAULT '',
            approved_at            INTEGER,
            approval_hash          TEXT NOT NULL DEFAULT '',
            install_json           TEXT NOT NULL DEFAULT '{}',
            resolved_versions_json TEXT NOT NULL DEFAULT '{}',
            sudo_used              INTEGER NOT NULL DEFAULT 0,
            status                 TEXT NOT NULL DEFAULT 'consumed',
            executed_at            INTEGER,
            exit_code              INTEGER,
            outcome                TEXT NOT NULL DEFAULT '',
            output_tail            TEXT NOT NULL DEFAULT '',
            created_at             INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS admin_runs (
            id              INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id         TEXT NOT NULL,
            run_id          INTEGER,
            worker_id       TEXT NOT NULL DEFAULT '',
            requested_by    TEXT NOT NULL DEFAULT '',
            requested_origin TEXT NOT NULL DEFAULT 'human',
            approved_by     TEXT NOT NULL DEFAULT '',
            approved_at     INTEGER,
            approval_hash   TEXT NOT NULL DEFAULT '',
            policy_source   TEXT NOT NULL DEFAULT '',
            command_summary TEXT NOT NULL DEFAULT '',
            status          TEXT NOT NULL DEFAULT 'started',
            started_at      INTEGER,
            ended_at        INTEGER,
            exit_code       INTEGER,
            outcome         TEXT NOT NULL DEFAULT '',
            audit_ref       TEXT NOT NULL DEFAULT '',
            created_at      INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    has_tasks = _add_missing_columns(conn, "tasks", TASKS_V18_COLUMNS)
    _add_missing_columns(conn, "workers", WORKERS_V18_COLUMNS)
    _add_missing_columns(conn, "runs", RUNS_V18_COLUMNS)
    _add_missing_columns(conn, "lanes", LANES_V18_COLUMNS)
    if has_tasks:
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_root_id ON tasks(root_id)")
        _backfill_task_root_ids(conn)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_install_runs_task ON install_runs(task_id, id DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_install_runs_executed ON install_runs(executed_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_admin_runs_task ON admin_runs(task_id, id DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_admin_runs_started ON admin_runs(started_at DESC)")
