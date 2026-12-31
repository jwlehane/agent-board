#!/usr/bin/env python3
"""board/schema_v19.py — Additive Phase 2 (v19) SQLite schema migration (stdlib only).

Adds cross-agent output dossier & portable git proof columns (`tasks.step_key`,
`tasks.result_summary`, `tasks.verification_summary`, `handoffs.evidence_json`),
split pre-start gate approval columns (`tasks.start_approved_by`,
`tasks.start_approved_at`), and playbook provenance columns (`playbooks.origin`,
`playbooks.updated_by`, `playbooks.approved_by`), plus idempotent upsert of
built-in starter playbooks.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Optional, Sequence, Tuple

TASKS_V19_COLUMNS: Sequence[Tuple[str, str]] = (
    ("start_approved_by", "TEXT"),
    ("start_approved_at", "INTEGER"),
    ("step_key", "TEXT NOT NULL DEFAULT ''"),
    ("result_summary", "TEXT NOT NULL DEFAULT ''"),
    ("verification_summary", "TEXT NOT NULL DEFAULT ''"),
    ("needs_input_locked", "INTEGER NOT NULL DEFAULT 0"),
)

WORKERS_V19_COLUMNS: Sequence[Tuple[str, str]] = (
    ("capabilities_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("degraded_reason", "TEXT NOT NULL DEFAULT ''"),
)

HANDOFFS_V19_COLUMNS: Sequence[Tuple[str, str]] = (
    ("evidence_json", "TEXT NOT NULL DEFAULT '{}'"),
)

PLAYBOOKS_V19_COLUMNS: Sequence[Tuple[str, str]] = (
    ("origin", "TEXT NOT NULL DEFAULT 'human'"),
    ("updated_by", "TEXT NOT NULL DEFAULT ''"),
    ("approved_by", "TEXT"),
)


def _add_missing_columns(
    conn: sqlite3.Connection,
    table: str,
    col_defs: Sequence[Tuple[str, str]],
) -> bool:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    if not exists:
        return False
    existing = {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    for col_name, col_type in col_defs:
        if col_name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type}")
    return True


def sync_builtin_playbooks(conn: sqlite3.Connection) -> None:
    """Idempotently upsert built-in playbooks so upgraded boards get the full starter pack."""
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='playbooks'"
    ).fetchone()
    if not exists:
        return
    from board.playbook_builtins import BUILTIN_PLAYBOOKS

    now = int(time.time())
    for pb in BUILTIN_PLAYBOOKS:
        synth = json.dumps(pb["synthesis"]) if pb.get("synthesis") else None
        conn.execute(
            "INSERT INTO playbooks("
            "id, name, description, category, title_template, body_template, "
            "default_role, default_priority, default_repo, params_json, steps_json, "
            "synthesis_json, builtin, created_by, created_at, updated_at, origin, updated_by, approved_by"
            ") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'system', ?, ?, 'system', 'system', 'system') "
            "ON CONFLICT(id) DO UPDATE SET "
            "name=excluded.name, description=excluded.description, category=excluded.category, "
            "title_template=excluded.title_template, body_template=excluded.body_template, "
            "default_role=excluded.default_role, default_priority=excluded.default_priority, "
            "default_repo=excluded.default_repo, params_json=excluded.params_json, "
            "steps_json=excluded.steps_json, synthesis_json=excluded.synthesis_json, "
            "builtin=1, origin='system', approved_by='system', updated_at=excluded.updated_at "
            "WHERE playbooks.builtin = 1",
            (
                pb["id"],
                pb["name"],
                pb.get("description") or "",
                pb.get("category") or "general",
                pb.get("title_template") or "",
                pb.get("body_template") or "",
                pb.get("default_role") or "general",
                int(pb.get("default_priority", 3)),
                pb.get("default_repo") or "",
                json.dumps(pb.get("params") or []),
                json.dumps(pb.get("steps") or []),
                synth,
                now,
                now,
            ),
        )


def ensure_v19_columns_and_tables(conn: sqlite3.Connection) -> None:
    """Apply additive v19 columns and quarantine table idempotently (safe on already-v19 DBs)."""
    if _add_missing_columns(conn, "tasks", TASKS_V19_COLUMNS):
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        if "approved_by" in cols and "approved_at" in cols:
            conn.execute(
                "UPDATE tasks SET start_approved_by = approved_by, start_approved_at = approved_at "
                "WHERE tier = 'gate' AND approved_by IS NOT NULL AND start_approved_by IS NULL"
            )
        if "needs_input_locked" in cols and "block_kind" in cols:
            conn.execute(
                "UPDATE tasks SET needs_input_locked = 1 "
                "WHERE status = 'blocked' AND block_kind = 'needs_input' AND COALESCE(needs_input_locked, 0) = 0"
            )
    _add_missing_columns(conn, "handoffs", HANDOFFS_V19_COLUMNS)
    _add_missing_columns(conn, "workers", WORKERS_V19_COLUMNS)
    if _add_missing_columns(conn, "playbooks", PLAYBOOKS_V19_COLUMNS):
        conn.execute("UPDATE playbooks SET origin='system', approved_by='system' WHERE builtin=1")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS worker_card_quarantine ("
        "task_id TEXT NOT NULL, worker_id TEXT NOT NULL, http_status INTEGER NOT NULL DEFAULT 403, "
        "reason TEXT NOT NULL DEFAULT '', card_role TEXT NOT NULL DEFAULT '', "
        "token_roles_json TEXT NOT NULL DEFAULT '[]', token_prefix TEXT NOT NULL DEFAULT '', "
        "created_at INTEGER NOT NULL, PRIMARY KEY (task_id, worker_id))"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_quarantine_worker ON worker_card_quarantine(worker_id)")


def ensure_v19_schema(conn: sqlite3.Connection) -> None:
    """Apply all v19 schema additions and backfills idempotently."""
    ensure_v19_columns_and_tables(conn)
    sync_builtin_playbooks(conn)


def apply_migration_v19(conn: sqlite3.Connection, schema_path: Optional[Path] = None) -> None:
    """Migration #19 entrypoint registered in ``board.migrations.MIGRATIONS``."""
    del schema_path
    ensure_v19_schema(conn)
