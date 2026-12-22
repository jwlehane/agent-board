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


BUILTIN_HARNESSES: List[Tuple[str, str, str, str, str, str]] = [
    # (id, name, agent_type, adapter, default_cmd, description)
    # CLI Pull-Workers
    ("claude", "Claude Code (CLI)", "cli", "claude", "claude", "Anthropic terminal agent. Runs autonomously via worker-install.sh + adapters/claude.sh."),
    ("agy", "Google Antigravity CLI (agy)", "cli", "agy", "agy", "Antigravity terminal CLI (uses agy-headless automatically if installed). Pulls tasks via adapters/agy.sh."),
    ("agy-headless", "Google Antigravity Headless (agy-headless)", "cli", "agy", "agy-headless", "Memory-isolated zero-MCP Antigravity CLI wrapper from agy-vm-control."),
    ("codex", "OpenAI Codex (CLI)", "cli", "codex", "codex", "OpenAI terminal coding agent. Pulls tasks via adapters/codex.sh or connects via codex mcp add."),
    ("aider", "Aider (CLI)", "cli", "aider", "aider", "Open-source git-native terminal pair programmer. Pulls tasks via adapters/aider.sh."),
    ("opencode", "OpenCode (CLI)", "cli", "opencode", "opencode", "Open-source BYO-key terminal coding agent. Pulls tasks via adapters/opencode.sh."),
    ("muse", "Muse (CLI / Autonomous)", "cli", "muse", "muse", "Persistent CLI/bot worker. Pulls tasks via adapters/muse.sh or direct CLI."),
    ("grok", "Grok Build (CLI)", "cli", "grok", "grok", "xAI terminal coding agent. Pulls tasks via adapters/grok.sh with model/effort tier routing."),
    ("openclaw", "OpenClaw (CLI / Autonomous)", "cli", "custom", "openclaw", "Multi-model autonomous workflow runtime connecting via adapters/custom.sh or MCP."),
    ("hermes", "Hermes Agent (CLI)", "cli", "custom", "hermes", "Autonomous terminal coding and research agent running via custom adapter or CLI."),
    ("custom", "Custom CLI / Script", "cli", "custom", "", "Any executable CLI agent or shell script via CUSTOM_AGENT_CMD in adapters/custom.sh."),
    # GUI / IDE Agents
    ("claude-gui", "Claude Code (GUI) / Claude Desktop", "gui", "mcp", "", "Desktop app supporting local stdio MCP (100% private via agent-board-mcp) or Streamable HTTP."),
    ("cursor", "Cursor (IDE)", "gui", "mcp", "", "AI-native IDE. Add to .cursor/mcp.json using local agent-board-mcp or Streamable HTTP."),
    ("windsurf", "Windsurf (IDE)", "gui", "mcp", "", "Collaborative AI IDE. Connects via local stdio MCP bridge or Streamable HTTP."),
    ("cline", "Cline / Roo Code (VS Code / JetBrains)", "gui", "mcp", "", "Open-source editor agent extension. Connects via local stdio MCP or Streamable HTTP."),
    ("copilot-ide", "GitHub Copilot (IDE)", "gui", "mcp", "", "VS Code / JetBrains agent mode via .vscode/mcp.json (local stdio or Streamable HTTP)."),
    ("agy-ide", "Antigravity IDE / App", "gui", "mcp", "", "Antigravity desktop/IDE surface via local stdio MCP or Streamable HTTP."),
    ("t3-code", "T3 Code (GUI / Orchestrator)", "gui", "mcp", "", "Open-source multi-CLI control plane connecting via local stdio MCP or Streamable HTTP."),
    # Cloud / Hosted Agents
    ("claude-duet", "Claude Duet / Web / Mobile (claude.ai)", "cloud", "mcp-http", "", "Cloud-hosted Claude surface. Requires HTTPS /mcp endpoint (Cloudflare Tunnel / Funnel) using OAuth 2.1."),
    ("devin", "Devin (Cognition Cloud)", "cloud", "mcp-http", "", "Cloud autonomous software engineer. Connects over HTTPS to /mcp with a scoped Bearer token."),
    ("codex-web", "OpenAI Codex Web / ChatGPT", "cloud", "mcp-http", "", "Hosted OpenAI agent surface. Connects over HTTPS to /mcp with OAuth 2.1 or Bearer auth."),
    ("copilot-cloud", "GitHub Copilot Coding Agent (Cloud)", "cloud", "mcp-http", "", "Cloud GitHub agent. Connects over HTTPS to /mcp with a scoped Bearer token."),
    ("grokbot", "Grok Bot (Cloud VM)", "cloud", "mcp-http", "", "Persistent cloud agent VM connecting over HTTPS to /mcp with a scoped Bearer token."),
]


def _m5_tasks_timing_columns(conn: sqlite3.Connection, _schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
    """Add tasks.updated_at and tasks.status_changed_at and backfill existing rows."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    if "updated_at" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN updated_at INTEGER")
    if "status_changed_at" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN status_changed_at INTEGER")
    conn.execute(
        """
        UPDATE tasks
        SET updated_at = COALESCE(updated_at, archived_at, completed_at, started_at, created_at),
            status_changed_at = COALESCE(status_changed_at, archived_at, completed_at, started_at, created_at)
        WHERE updated_at IS NULL OR status_changed_at IS NULL
        """
    )


def _m6_lanes_harnesses_and_worker_meta(conn: sqlite3.Connection, _schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
    """Create lanes and harnesses tables, add workers.meta_json, and seed builtin harnesses."""
    now = int(time.time())
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS lanes (
            name              TEXT PRIMARY KEY,
            display_name      TEXT NOT NULL DEFAULT '',
            description       TEXT NOT NULL DEFAULT '',
            aliases_json      TEXT NOT NULL DEFAULT '[]',
            color             TEXT NOT NULL DEFAULT '',
            default_tier      TEXT NOT NULL DEFAULT 'notify',
            default_prompt    TEXT NOT NULL DEFAULT '',
            min_mem_mb        INTEGER NOT NULL DEFAULT 512,
            stale_warn_hours  INTEGER,
            stale_expire_days INTEGER,
            archive_days      INTEGER,
            created_at        INTEGER NOT NULL,
            updated_at        INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS harnesses (
            id               TEXT PRIMARY KEY,
            name             TEXT NOT NULL,
            agent_type       TEXT NOT NULL DEFAULT 'cli',
            adapter          TEXT NOT NULL DEFAULT 'custom',
            default_cmd      TEXT NOT NULL DEFAULT '',
            description      TEXT NOT NULL DEFAULT '',
            default_env_json TEXT NOT NULL DEFAULT '{}',
            builtin          INTEGER NOT NULL DEFAULT 0,
            created_at       INTEGER NOT NULL,
            updated_at       INTEGER NOT NULL
        )
        """
    )
    w_cols = {row[1] for row in conn.execute("PRAGMA table_info(workers)").fetchall()}
    if "meta_json" not in w_cols:
        conn.execute("ALTER TABLE workers ADD COLUMN meta_json TEXT NOT NULL DEFAULT '{}'")

    conn.execute(
        """
        INSERT OR IGNORE INTO lanes(
            name, display_name, description, aliases_json, color, default_tier,
            default_prompt, min_mem_mb, created_at, updated_at
        ) VALUES ('general', 'General', 'Default catch-all lane for unassigned tasks.', '[]', '#38bdf8', 'notify', '', 512, ?, ?)
        """,
        (now, now),
    )

    for hid, name, agent_type, adapter, default_cmd, desc in BUILTIN_HARNESSES:
        conn.execute(
            """
            INSERT OR IGNORE INTO harnesses(
                id, name, agent_type, adapter, default_cmd, description, default_env_json, builtin, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, '{}', 1, ?, ?)
            """,
            (hid, name, agent_type, adapter, default_cmd, desc, now, now),
        )


def _m7_task_assignment_columns(conn: sqlite3.Connection, _schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
    """Add tasks.assigned_harness / tasks.assigned_worker for agent-type and per-worker assignment."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    if "assigned_harness" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN assigned_harness TEXT")
    if "assigned_worker" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN assigned_worker TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_assigned_harness ON tasks(assigned_harness)")


PAIR_COLUMNS: Tuple[Tuple[str, str], ...] = (
    ("reviewer_type", "TEXT"),
    ("claim_principal", "TEXT"),
    ("builder_worker", "TEXT"),
    ("builder_harness", "TEXT"),
    ("builder_principal", "TEXT"),
    ("reviewer_worker", "TEXT"),
    ("reviewer_harness", "TEXT"),
    ("reviewer_principal", "TEXT"),
    ("review_lease_expires_at", "INTEGER"),
    ("review_round", "INTEGER NOT NULL DEFAULT 0"),
)


def _m8_pair_review_columns(conn: sqlite3.Connection, _schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
    """Add the builder / reviewer columns used by the two-agent ``pair`` tier."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    for name, decl in PAIR_COLUMNS:
        if name not in cols:
            conn.execute(f"ALTER TABLE tasks ADD COLUMN {name} {decl}")


def _m9_health_checks(conn: sqlite3.Connection, _schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
    """Add the health_checks table that backup and restore-drill results land in."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS health_checks ("
        "name TEXT PRIMARY KEY, "
        "label TEXT NOT NULL DEFAULT '', "
        "ok INTEGER NOT NULL, "
        "detail TEXT NOT NULL DEFAULT '', "
        "max_age_sec INTEGER NOT NULL DEFAULT 0, "
        "checked_at INTEGER NOT NULL, "
        "last_ok_at INTEGER"
        ")"
    )


def _m10_tasks_import_key(conn: sqlite3.Connection, _schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
    """Add tasks.import_key so re-importing a plan skips cards already on the board."""
    cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    if "import_key" not in cols:
        conn.execute("ALTER TABLE tasks ADD COLUMN import_key TEXT")
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_import_key ON tasks(import_key) WHERE import_key IS NOT NULL"
    )


def _m11_dependencies_and_schedules(conn: sqlite3.Connection, _schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
    """Add task_dependencies and schedules tables for proactive multi-agent chaining."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS task_dependencies (
            task_id       TEXT NOT NULL,
            depends_on_id TEXT NOT NULL,
            created_at    INTEGER NOT NULL,
            PRIMARY KEY (task_id, depends_on_id)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schedules (
            id               TEXT PRIMARY KEY,
            name             TEXT NOT NULL,
            cadence          TEXT NOT NULL,
            role             TEXT NOT NULL DEFAULT 'general',
            tier             TEXT NOT NULL DEFAULT 'notify',
            priority         INTEGER NOT NULL DEFAULT 1,
            assigned_harness TEXT,
            assigned_worker  TEXT,
            repo             TEXT NOT NULL DEFAULT '',
            title_template   TEXT NOT NULL,
            body_template    TEXT NOT NULL DEFAULT '',
            acceptance       TEXT NOT NULL DEFAULT '',
            skip_if_open     INTEGER NOT NULL DEFAULT 1,
            enabled          INTEGER NOT NULL DEFAULT 1,
            last_run_at      INTEGER,
            next_run_at      INTEGER NOT NULL,
            last_task_id     TEXT,
            created_by       TEXT NOT NULL DEFAULT 'human',
            created_at       INTEGER NOT NULL,
            updated_at       INTEGER NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_task_deps_upstream ON task_dependencies(depends_on_id)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_schedules_due ON schedules(enabled, next_run_at)")


def _m12_notification_channels(conn: sqlite3.Connection, _schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
    """Add notification_channels and notification_deliveries tables for push notifications."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS notification_channels (
            id               TEXT PRIMARY KEY,
            name             TEXT NOT NULL,
            kind             TEXT NOT NULL,
            config_json      TEXT NOT NULL DEFAULT '{}',
            events_json      TEXT NOT NULL DEFAULT '[]',
            roles_json       TEXT NOT NULL DEFAULT '["*"]',
            min_priority     INTEGER NOT NULL DEFAULT 0,
            enabled          INTEGER NOT NULL DEFAULT 1,
            last_sent_at     INTEGER,
            last_status      TEXT NOT NULL DEFAULT '',
            last_error       TEXT NOT NULL DEFAULT '',
            created_by       TEXT NOT NULL DEFAULT 'human',
            created_at       INTEGER NOT NULL,
            updated_at       INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS notification_deliveries (
            id               INTEGER PRIMARY KEY AUTOINCREMENT,
            channel_id       TEXT NOT NULL,
            event            TEXT NOT NULL,
            task_id          TEXT NOT NULL DEFAULT '',
            ok               INTEGER NOT NULL,
            status_code      INTEGER,
            latency_ms       INTEGER NOT NULL DEFAULT 0,
            error            TEXT NOT NULL DEFAULT '',
            created_at       INTEGER NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_notif_deliv_channel ON notification_deliveries(channel_id, created_at DESC)"
    )


def _m13_swarms_tiers_and_security(conn: sqlite3.Connection, _schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
    """Apply v13 swarm/tier/security schema changes and seed new built-in harnesses."""
    from board.security import apply_migration_v13
    apply_migration_v13(conn)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='harnesses'").fetchone():
        now = int(time.time())
        conn.executemany(
            "INSERT OR IGNORE INTO harnesses(id, name, agent_type, adapter, default_cmd, description, default_env_json, builtin, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, '{}', 1, ?, ?)",
            [(*h, now, now) for h in BUILTIN_HARNESSES],
        )


def _m14_deliverables_and_shipping(conn: sqlite3.Connection, _schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
    from board.deliverables import apply_migration_v14; apply_migration_v14(conn)

def _m15_swarm_playbooks(conn: sqlite3.Connection, _schema_path: Path = DEFAULT_SCHEMA_PATH) -> None:
    from board.playbooks import apply_migration_v15; apply_migration_v15(conn)


MIGRATIONS: List[Tuple[int, str, Callable[..., None]]] = [
    (1, "baseline_schema", _m1_baseline),
    (2, "workers_agent_type_column", _m2_workers_agent_type),
    (3, "tasks_archived_at_column", _m3_tasks_archived_at),
    (4, "oauth_persistent_tables", _m4_oauth_persistent_tables),
    (5, "tasks_timing_columns", _m5_tasks_timing_columns),
    (6, "lanes_harnesses_and_worker_meta", _m6_lanes_harnesses_and_worker_meta),
    (7, "task_assignment_columns", _m7_task_assignment_columns),
    (8, "pair_review_columns", _m8_pair_review_columns),
    (9, "health_checks_table", _m9_health_checks),
    (10, "tasks_import_key", _m10_tasks_import_key),
    (11, "dependencies_and_schedules", _m11_dependencies_and_schedules),
    (12, "notification_channels", _m12_notification_channels),
    (13, "swarms_tiers_and_security", _m13_swarms_tiers_and_security),
    (14, "deliverables_and_shipping", _m14_deliverables_and_shipping),
    (15, "swarm_playbooks", _m15_swarm_playbooks),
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
