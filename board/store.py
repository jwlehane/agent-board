#!/usr/bin/env python3
"""board/store.py — Thread-safe SQLite WAL board & worker registry store (stdlib only).

Implements atomic task claiming, lease heartbeats, automatic stale-lease recovery,
structured handoffs, gate-tier approval enforcement, and live worker fleet telemetry.

Provenance:
- Assistant Involvement: Created with Google Antigravity Assistant
- Timestamp: 2026-12-05T18:45:00Z
- Origin Host: workstation
- Conversation ID: 8e542eca-25e2-4fe4-90ca-84ae01523612
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from board.migrations import run_migrations
from board.webhooks import emit_event

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
VALID_STATUSES = frozenset({"ready", "running", "review", "blocked", "done", "archived"})
VALID_TIERS = frozenset({"gate", "notify", "silent"})
VALID_BLOCK_KINDS = frozenset({"dependency", "needs_input", "capability", "transient"})
DEFAULT_LEASE_SEC = 900  # 15 minutes; extended by worker heartbeats
WORKER_OFFLINE_SEC = 180  # worker marked offline if no heartbeat in 3 minutes
DEFAULT_ARCHIVE_DAYS = 7


def default_archive_days() -> int:
    raw = os.environ.get("AGENT_BOARD_ARCHIVE_DAYS")
    if raw is None or raw.strip() == "":
        return DEFAULT_ARCHIVE_DAYS
    try:
        parsed = int(raw.strip())
    except ValueError:
        return DEFAULT_ARCHIVE_DAYS
    return parsed if parsed >= 0 else DEFAULT_ARCHIVE_DAYS


def default_db_path() -> Path:
    env = os.environ.get("AGENT_BOARD_DB")
    if env:
        return Path(env)
    xdg = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local/share"))
    return xdg / "agent-board/board.db"


class BoardError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class BoardStore:
    def __init__(self, db_path: Path | str | None = None, archive_days: Optional[int] = None):
        self.db_path = Path(db_path) if db_path else default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.archive_days = default_archive_days() if archive_days is None else max(0, int(archive_days))
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def _init_db(self) -> None:
        with self._lock:
            run_migrations(self.db_path, SCHEMA_PATH)

    def _log_event(
        self,
        conn: sqlite3.Connection,
        task_id: str,
        kind: str,
        payload: Optional[Dict[str, Any]] = None,
        run_id: Optional[int] = None,
    ) -> None:
        conn.execute(
            "INSERT INTO events(task_id, run_id, kind, payload, created_at) VALUES (?, ?, ?, ?, ?)",
            (task_id, run_id, kind, json.dumps(payload or {}), int(time.time())),
        )

    def _sweep_expired_leases(self, conn: sqlite3.Connection) -> int:
        now = int(time.time())
        rows = conn.execute(
            "SELECT id, worker_id, harness FROM tasks WHERE status='running' AND lease_expires_at IS NOT NULL AND lease_expires_at < ?",
            (now,),
        ).fetchall()
        for r in rows:
            tid = r["id"]
            conn.execute(
                "UPDATE tasks SET status='blocked', block_kind='transient', "
                "block_reason='Claim lease expired without worker heartbeat' WHERE id=?",
                (tid,),
            )
            conn.execute(
                "UPDATE runs SET ended_at=?, outcome='expired', notes='Lease expired' "
                "WHERE task_id=? AND ended_at IS NULL",
                (now, tid),
            )
            self._log_event(
                conn,
                tid,
                "lease_expired",
                {"worker_id": r["worker_id"], "harness": r["harness"]},
            )
        return len(rows)

    def _sweep_auto_archive(self, conn: sqlite3.Connection) -> int:
        if self.archive_days <= 0:
            return 0
        now = int(time.time())
        cutoff = now - self.archive_days * 86400
        rows = conn.execute(
            "SELECT id FROM tasks WHERE status='done' AND COALESCE(completed_at, created_at) < ?",
            (cutoff,),
        ).fetchall()
        for r in rows:
            tid = r["id"]
            conn.execute(
                "UPDATE tasks SET status='archived', archived_at=? WHERE id=?",
                (now, tid),
            )
            self._log_event(conn, tid, "auto_archived", {"archive_days": self.archive_days})
        return len(rows)

    # ------------------------------------------------------------------
    # Tasks CRUD & State Machine
    # ------------------------------------------------------------------
    def create_task(
        self,
        title: str,
        body: str = "",
        role: str = "general",
        tier: str = "notify",
        priority: int = 1,
        repo: str = "",
        acceptance: str = "",
        created_by: str = "human",
    ) -> Dict[str, Any]:
        title = (title or "").strip()
        if not title:
            raise BoardError("Task title is required.")
        tier = (tier or "notify").strip().lower()
        if tier not in VALID_TIERS:
            raise BoardError(f"Invalid tier '{tier}'. Must be one of: {', '.join(sorted(VALID_TIERS))}.")
        priority = max(0, min(5, int(priority)))
        role = (role or "general").strip()
        now = int(time.time())
        task_id = "t_" + secrets.token_hex(5)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO tasks(id, title, body, status, role, tier, priority, repo, acceptance, created_by, created_at) "
                    "VALUES (?, ?, ?, 'ready', ?, ?, ?, ?, ?, ?, ?)",
                    (task_id, title, body or "", role, tier, priority, repo or "", acceptance or "", created_by, now),
                )
                self._log_event(conn, task_id, "created", {"role": role, "tier": tier, "priority": priority, "by": created_by})
                conn.execute("COMMIT")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                return dict(row)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def list_tasks(
        self,
        status: Optional[str] = None,
        role: Optional[str] = None,
        allowed_roles: Optional[List[str]] = None,
        limit: int = 100,
        include_archived: bool = False,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._sweep_expired_leases(conn)
                self._sweep_auto_archive(conn)
                conn.execute("COMMIT")

                clauses = []
                params: List[Any] = []
                if status:
                    clauses.append("status = ?")
                    params.append(status)
                elif not include_archived:
                    clauses.append("status != 'archived'")
                if role:
                    clauses.append("role = ?")
                    params.append(role)
                if allowed_roles is not None and "*" not in allowed_roles:
                    if not allowed_roles:
                        return []
                    placeholders = ",".join("?" for _ in allowed_roles)
                    clauses.append(f"role IN ({placeholders})")
                    params.extend(allowed_roles)

                where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
                sql = (
                    f"SELECT * FROM tasks{where} "
                    "ORDER BY "
                    "CASE status "
                    "WHEN 'running' THEN 0 "
                    "WHEN 'review' THEN 1 "
                    "WHEN 'blocked' THEN 2 "
                    "WHEN 'ready' THEN 3 "
                    "WHEN 'done' THEN 4 "
                    "ELSE 5 END ASC, "
                    "CASE WHEN status IN ('done', 'archived') THEN COALESCE(archived_at, completed_at, created_at) ELSE 0 END DESC, "
                    "priority DESC, created_at ASC LIMIT ?"
                )
                params.append(max(1, min(500, int(limit))))
                rows = conn.execute(sql, params).fetchall()
                return [dict(r) for r in rows]
            finally:
                conn.close()

    def get_task_detail(self, task_id: str) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                comments = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM comments WHERE task_id=? ORDER BY id ASC", (task_id,)).fetchall()
                ]
                runs = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM runs WHERE task_id=? ORDER BY id DESC LIMIT 20", (task_id,)).fetchall()
                ]
                handoffs = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM handoffs WHERE task_id=? ORDER BY id DESC", (task_id,)).fetchall()
                ]
                dead_ends = [
                    dict(r)
                    for r in conn.execute("SELECT * FROM dead_ends WHERE task_id=? ORDER BY id DESC", (task_id,)).fetchall()
                ]
                return {
                    "task": dict(row),
                    "comments": comments,
                    "runs": runs,
                    "handoffs": handoffs,
                    "dead_ends": dead_ends,
                }
            finally:
                conn.close()

    def claim_next(
        self,
        roles: List[str],
        harness: str,
        worker_id: str = "",
        lease_sec: int = DEFAULT_LEASE_SEC,
        allow_gate: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """Atomically claim the highest-priority ready task matching ordered roles."""
        role_order = [r.strip() for r in roles if r and r.strip()]
        if not role_order:
            role_order = ["general"]
        now = int(time.time())
        lease_exp = now + max(60, min(7200, int(lease_sec)))

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._sweep_expired_leases(conn)

                chosen = None
                for rname in role_order:
                    if rname == "*":
                        sql = (
                            "SELECT * FROM tasks WHERE status='ready' "
                            + ("" if allow_gate else "AND (tier != 'gate' OR approved_by IS NOT NULL) ")
                            + "ORDER BY priority DESC, created_at ASC LIMIT 1"
                        )
                        chosen = conn.execute(sql).fetchone()
                    else:
                        sql = (
                            "SELECT * FROM tasks WHERE status='ready' AND role=? "
                            + ("" if allow_gate else "AND (tier != 'gate' OR approved_by IS NOT NULL) ")
                            + "ORDER BY priority DESC, created_at ASC LIMIT 1"
                        )
                        chosen = conn.execute(sql, (rname,)).fetchone()
                    if chosen:
                        break

                if not chosen:
                    conn.execute("COMMIT")
                    return None

                tid = chosen["id"]
                cur = conn.execute(
                    "INSERT INTO runs(task_id, worker_id, harness, started_at, heartbeat_at) VALUES (?, ?, ?, ?, ?)",
                    (tid, worker_id or harness, harness, now, now),
                )
                run_id = int(cur.lastrowid)
                conn.execute(
                    "UPDATE tasks SET status='running', harness=?, worker_id=?, started_at=?, heartbeat_at=?, lease_expires_at=?, "
                    "block_kind=NULL, block_reason=NULL WHERE id=?",
                    (harness, worker_id or harness, now, now, lease_exp, tid),
                )
                self._log_event(conn, tid, "claimed", {"harness": harness, "worker_id": worker_id, "role": chosen["role"]}, run_id)
                conn.execute("COMMIT")

                task_dict = dict(conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())
                task_dict["run_id"] = run_id
                return task_dict
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def heartbeat_task(
        self,
        task_id: str,
        run_id: Optional[int] = None,
        lease_sec: int = DEFAULT_LEASE_SEC,
    ) -> Dict[str, Any]:
        now = int(time.time())
        lease_exp = now + max(60, min(7200, int(lease_sec)))
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                if row["status"] != "running":
                    raise BoardError(f"Task '{task_id}' is '{row['status']}', not 'running'.", 409)
                conn.execute(
                    "UPDATE tasks SET heartbeat_at=?, lease_expires_at=? WHERE id=?",
                    (now, lease_exp, task_id),
                )
                if run_id is not None:
                    conn.execute("UPDATE runs SET heartbeat_at=? WHERE id=? AND task_id=?", (now, int(run_id), task_id))
                conn.execute("COMMIT")
                return {"ok": True, "task_id": task_id, "heartbeat_at": now, "lease_expires_at": lease_exp}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def add_comment(self, task_id: str, author: str, body: str) -> Dict[str, Any]:
        body = (body or "").strip()
        if not body:
            raise BoardError("Comment body is required.")
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                cur = conn.execute(
                    "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (task_id, author or "agent", body, now),
                )
                self._log_event(conn, task_id, "commented", {"author": author})
                conn.execute("COMMIT")
                return {"id": int(cur.lastrowid), "task_id": task_id, "author": author, "body": body, "created_at": now}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def handoff_task(
        self,
        task_id: str,
        author: str,
        harness: str,
        observation: str,
        conclusion: str,
        logic_chain: str = "",
        caveats: str = "",
        verification_method: str = "",
        artifacts: str = "",
        run_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        if not (observation or "").strip() or not (conclusion or "").strip():
            raise BoardError("Handoff requires both 'observation' and 'conclusion'.")
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                cur = conn.execute(
                    "INSERT INTO handoffs(task_id, run_id, harness, author, observation, logic_chain, caveats, conclusion, "
                    "verification_method, artifacts, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        task_id,
                        run_id,
                        harness,
                        author,
                        observation.strip(),
                        logic_chain or "",
                        caveats or "",
                        conclusion.strip(),
                        verification_method or "",
                        artifacts or "",
                        now,
                    ),
                )
                conn.execute(
                    "UPDATE tasks SET status='review', lease_expires_at=NULL WHERE id=?",
                    (task_id,),
                )
                if run_id is not None:
                    conn.execute(
                        "UPDATE runs SET ended_at=?, outcome='review', notes=? WHERE id=? AND task_id=?",
                        (now, conclusion.strip()[:300], int(run_id), task_id),
                    )
                self._log_event(conn, task_id, "handoff", {"author": author, "harness": harness}, run_id)
                conn.execute("COMMIT")
                emit_event("task.review", {"task_id": task_id, "title": row["title"], "role": row["role"], "author": author, "harness": harness})
                return {"ok": True, "handoff_id": int(cur.lastrowid), "task_id": task_id, "status": "review"}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def complete_task(
        self,
        task_id: str,
        author: str,
        evidence: str = "",
        run_id: Optional[int] = None,
        is_admin: bool = False,
    ) -> Dict[str, Any]:
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                if row["tier"] == "gate" and not row["approved_by"] and not is_admin:
                    raise BoardError(
                        "Gate-tier task requires human/admin approval before completion. Use handoff to submit for review.",
                        403,
                    )
                conn.execute(
                    "UPDATE tasks SET status='done', completed_at=?, lease_expires_at=NULL WHERE id=?",
                    (now, task_id),
                )
                if evidence:
                    conn.execute(
                        "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                        (task_id, author or "agent", f"[Completed] {evidence}", now),
                    )
                if run_id is not None:
                    conn.execute(
                        "UPDATE runs SET ended_at=?, outcome='completed', notes=? WHERE id=? AND task_id=?",
                        (now, evidence[:300], int(run_id), task_id),
                    )
                self._log_event(conn, task_id, "completed", {"author": author, "evidence": evidence[:200]}, run_id)
                conn.execute("COMMIT")
                emit_event("task.done", {"task_id": task_id, "title": row["title"], "role": row["role"], "author": author})
                return {"ok": True, "task_id": task_id, "status": "done"}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def block_task(
        self,
        task_id: str,
        author: str,
        kind: str = "needs_input",
        reason: str = "",
        run_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        kind = (kind or "needs_input").strip().lower()
        if kind not in VALID_BLOCK_KINDS:
            raise BoardError(f"Invalid block kind '{kind}'. Must be one of: {', '.join(sorted(VALID_BLOCK_KINDS))}.")
        reason = (reason or "Blocked").strip()
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                conn.execute(
                    "UPDATE tasks SET status='blocked', block_kind=?, block_reason=?, lease_expires_at=NULL WHERE id=?",
                    (kind, reason, task_id),
                )
                conn.execute(
                    "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (task_id, author or "agent", f"[Blocked: {kind}] {reason}", now),
                )
                if run_id is not None:
                    conn.execute(
                        "UPDATE runs SET ended_at=?, outcome='blocked', notes=? WHERE id=? AND task_id=?",
                        (now, f"{kind}: {reason}"[:300], int(run_id), task_id),
                    )
                self._log_event(conn, task_id, "blocked", {"kind": kind, "reason": reason[:200], "author": author}, run_id)
                conn.execute("COMMIT")
                emit_event(
                    "task.blocked",
                    {
                        "task_id": task_id,
                        "title": row["title"],
                        "role": row["role"],
                        "author": author,
                        "kind": kind,
                        "reason": reason,
                    },
                )
                return {"ok": True, "task_id": task_id, "status": "blocked", "block_kind": kind}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def unblock_or_requeue(self, task_id: str, author: str, note: str = "") -> Dict[str, Any]:
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                conn.execute(
                    "UPDATE tasks SET status='ready', block_kind=NULL, block_reason=NULL, lease_expires_at=NULL WHERE id=?",
                    (task_id,),
                )
                if note:
                    conn.execute(
                        "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                        (task_id, author or "admin", f"[Requeued] {note}", now),
                    )
                self._log_event(conn, task_id, "requeued", {"author": author, "note": note[:200]})
                conn.execute("COMMIT")
                return {"ok": True, "task_id": task_id, "status": "ready"}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def approve_task(self, task_id: str, approver: str, complete_if_review: bool = True, note: str = "") -> Dict[str, Any]:
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                new_status = "done" if (complete_if_review and row["status"] == "review") else row["status"]
                completed_at = now if new_status == "done" else row["completed_at"]
                conn.execute(
                    "UPDATE tasks SET approved_by=?, approved_at=?, status=?, completed_at=? WHERE id=?",
                    (approver, now, new_status, completed_at, task_id),
                )
                conn.execute(
                    "UPDATE handoffs SET verified_by=?, verified_at=?, verify_outcome='approved', verify_notes=? "
                    "WHERE task_id=? AND verified_at IS NULL",
                    (approver, now, note or "Approved", task_id),
                )
                conn.execute(
                    "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (task_id, approver, f"[Approved] {note or 'Approved by admin.'}", now),
                )
                self._log_event(conn, task_id, "approved", {"approver": approver, "status": new_status})
                conn.execute("COMMIT")
                emit_event(
                    "task.approved",
                    {
                        "task_id": task_id,
                        "title": row["title"],
                        "role": row["role"],
                        "approver": approver,
                        "status": new_status,
                    },
                )
                return {"ok": True, "task_id": task_id, "status": new_status, "approved_by": approver}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Workers Fleet Registry & Pull-Based Config
    # ------------------------------------------------------------------
    def worker_heartbeat(
        self,
        worker_id: str,
        hostname: str,
        harness: str,
        roles: Optional[List[str]] = None,
        fallbacks: Optional[List[str]] = None,
        status: str = "idle",
        current_task_id: Optional[str] = None,
        last_action: str = "",
        mem_avail_mb: Optional[int] = None,
        version: str = "",
        agent_type: str = "cli",
    ) -> Dict[str, Any]:
        worker_id = (worker_id or "").strip()
        if not worker_id:
            raise BoardError("worker_id is required.")
        atype = agent_type if agent_type in ("cli", "gui", "cloud") else "cli"
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute("SELECT * FROM workers WHERE id=?", (worker_id,)).fetchone()
                if existing:
                    # Preserve server-side roles/fallbacks if an admin updated them remotely
                    roles_json = existing["roles_json"]
                    fallbacks_json = existing["fallbacks_json"]
                    if existing["config_updated_at"] == 0 and roles is not None:
                        roles_json = json.dumps(roles)
                    if existing["config_updated_at"] == 0 and fallbacks is not None:
                        fallbacks_json = json.dumps(fallbacks)
                    last_act = last_action if last_action else existing["last_action"]
                    last_act_at = now if last_action else existing["last_action_at"]
                    eff_status = "paused" if (existing["paused"] and status == "idle") else status
                    conn.execute(
                        "UPDATE workers SET hostname=?, harness=?, agent_type=?, roles_json=?, fallbacks_json=?, status=?, "
                        "current_task_id=?, last_action=?, last_action_at=?, mem_avail_mb=?, version=?, last_seen_at=? "
                        "WHERE id=?",
                        (
                            hostname or existing["hostname"],
                            harness or existing["harness"],
                            atype or existing["agent_type"],
                            roles_json,
                            fallbacks_json,
                            eff_status,
                            current_task_id,
                            last_act,
                            last_act_at,
                            mem_avail_mb,
                            version or existing["version"],
                            now,
                            worker_id,
                        ),
                    )
                else:
                    conn.execute(
                        "INSERT INTO workers(id, hostname, harness, agent_type, roles_json, fallbacks_json, status, paused, "
                        "current_task_id, last_action, last_action_at, mem_avail_mb, version, started_at, last_seen_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            worker_id,
                            hostname or "unknown",
                            harness or "custom",
                            atype,
                            json.dumps(roles or ["general"]),
                            json.dumps(fallbacks or []),
                            status or "idle",
                            current_task_id,
                            last_action or "Registered",
                            now,
                            mem_avail_mb,
                            version or "",
                            now,
                            now,
                        ),
                    )
                conn.execute("COMMIT")
                row = conn.execute("SELECT * FROM workers WHERE id=?", (worker_id,)).fetchone()
                return self._format_worker(row, now)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def _format_worker(self, row: sqlite3.Row, now: int) -> Dict[str, Any]:
        last_seen = int(row["last_seen_at"] or 0)
        started_at = int(row["started_at"] or last_seen)
        age_s = max(0, now - last_seen)
        online = age_s <= WORKER_OFFLINE_SEC
        raw_status = row["status"] or "idle"
        display_status = "offline" if not online else ("paused" if (row["paused"] and raw_status != "running") else raw_status)
        return {
            "id": row["id"],
            "hostname": row["hostname"],
            "harness": row["harness"],
            "agent_type": row["agent_type"] if "agent_type" in row.keys() else "cli",
            "roles": json.loads(row["roles_json"] or '["general"]'),
            "fallbacks": json.loads(row["fallbacks_json"] or "[]"),
            "status": display_status,
            "paused": bool(row["paused"]),
            "online": online,
            "current_task_id": row["current_task_id"],
            "last_action": row["last_action"] or "",
            "last_action_at": row["last_action_at"],
            "mem_avail_mb": row["mem_avail_mb"],
            "version": row["version"] or "",
            "started_at": started_at,
            "uptime_sec": max(0, now - started_at) if online else 0,
            "last_seen_at": last_seen,
            "last_seen_age_sec": age_s,
            "config_updated_at": row["config_updated_at"],
        }

    def list_workers(self) -> List[Dict[str, Any]]:
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM workers ORDER BY last_seen_at DESC").fetchall()
                return [self._format_worker(r, now) for r in rows]
            finally:
                conn.close()

    def update_worker_config(
        self,
        worker_id: str,
        paused: Optional[bool] = None,
        roles: Optional[List[str]] = None,
        fallbacks: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM workers WHERE id=?", (worker_id,)).fetchone()
                if not row:
                    raise BoardError(f"Worker '{worker_id}' not found.", 404)
                new_paused = int(bool(paused)) if paused is not None else int(row["paused"])
                new_roles = json.dumps(roles) if roles is not None else row["roles_json"]
                new_fb = json.dumps(fallbacks) if fallbacks is not None else row["fallbacks_json"]
                conn.execute(
                    "UPDATE workers SET paused=?, roles_json=?, fallbacks_json=?, config_updated_at=? WHERE id=?",
                    (new_paused, new_roles, new_fb, now, worker_id),
                )
                conn.execute("COMMIT")
                updated = conn.execute("SELECT * FROM workers WHERE id=?", (worker_id,)).fetchone()
                return self._format_worker(updated, now)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def delete_worker(self, worker_id: str) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute("DELETE FROM workers WHERE id=?", (worker_id,))
                conn.execute("COMMIT")
                return {"ok": True, "deleted": cur.rowcount}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def standup_summary(
        self,
        hours: int = 24,
        allowed_roles: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """Return a structured daily standup digest for humans or external tools."""
        now = int(time.time())
        window_h = max(1, min(168, int(hours)))
        cutoff = now - window_h * 3600
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._sweep_expired_leases(conn)
                self._sweep_auto_archive(conn)
                conn.execute("COMMIT")

                role_clause = ""
                role_params: List[Any] = []
                if allowed_roles is not None and "*" not in allowed_roles:
                    if not allowed_roles:
                        return {
                            "generated_at": now,
                            "window_hours": window_h,
                            "counts": {"ready": 0, "running": 0, "review": 0, "blocked": 0, "done": 0, "archived": 0},
                            "completed_recent": [],
                            "running": [],
                            "in_review": [],
                            "blocked": [],
                            "workers": {"total": 0, "online": 0, "paused": 0},
                        }
                    placeholders = ",".join("?" for _ in allowed_roles)
                    role_clause = f" AND role IN ({placeholders})"
                    role_params = list(allowed_roles)

                counts = {"ready": 0, "running": 0, "review": 0, "blocked": 0, "done": 0, "archived": 0}
                for r in conn.execute(
                    f"SELECT status, count(*) AS cnt FROM tasks WHERE 1=1{role_clause} GROUP BY status",
                    role_params,
                ).fetchall():
                    if r["status"] in counts:
                        counts[r["status"]] = int(r["cnt"])

                def _short(rows: List[sqlite3.Row]) -> List[Dict[str, Any]]:
                    return [
                        {
                            "id": r["id"],
                            "title": r["title"],
                            "role": r["role"],
                            "worker_id": r["worker_id"],
                            "harness": r["harness"],
                            "tier": r["tier"],
                            "block_kind": r["block_kind"],
                            "block_reason": r["block_reason"],
                            "completed_at": r["completed_at"],
                        }
                        for r in rows
                    ]

                completed_recent = _short(
                    conn.execute(
                        f"SELECT * FROM tasks WHERE status IN ('done', 'archived') AND COALESCE(completed_at, created_at) >= ?{role_clause} "
                        "ORDER BY COALESCE(completed_at, created_at) DESC LIMIT 25",
                        [cutoff, *role_params],
                    ).fetchall()
                )
                running = _short(
                    conn.execute(
                        f"SELECT * FROM tasks WHERE status='running'{role_clause} ORDER BY started_at ASC LIMIT 25",
                        role_params,
                    ).fetchall()
                )
                in_review = _short(
                    conn.execute(
                        f"SELECT * FROM tasks WHERE status='review'{role_clause} ORDER BY priority DESC, created_at ASC LIMIT 25",
                        role_params,
                    ).fetchall()
                )
                blocked = _short(
                    conn.execute(
                        f"SELECT * FROM tasks WHERE status='blocked'{role_clause} ORDER BY priority DESC, created_at ASC LIMIT 25",
                        role_params,
                    ).fetchall()
                )

                worker_rows = [self._format_worker(r, now) for r in conn.execute("SELECT * FROM workers").fetchall()]
                workers_summary = {
                    "total": len(worker_rows),
                    "online": sum(1 for w in worker_rows if w["online"]),
                    "paused": sum(1 for w in worker_rows if w["paused"]),
                }
                return {
                    "generated_at": now,
                    "window_hours": window_h,
                    "counts": counts,
                    "completed_recent": completed_recent,
                    "running": running,
                    "in_review": in_review,
                    "blocked": blocked,
                    "workers": workers_summary,
                }
            finally:
                conn.close()

    def sweep_stale_tasks(
        self,
        stale_days: int = 10,
        apply: bool = False,
        author: str = "maintenance",
    ) -> Dict[str, Any]:
        """Identify (or expire to blocked/needs_input) untouched ready tasks older than stale_days."""
        now = int(time.time())
        days = max(1, int(stale_days))
        cutoff = now - days * 86400
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute(
                    """
                    SELECT t.* FROM tasks t
                    WHERE t.status = 'ready'
                      AND t.created_at < ?
                      AND NOT EXISTS (SELECT 1 FROM comments c WHERE c.task_id = t.id AND c.created_at >= ?)
                      AND NOT EXISTS (SELECT 1 FROM events e WHERE e.task_id = t.id AND e.created_at >= ?)
                    ORDER BY t.created_at ASC
                    """,
                    (cutoff, cutoff, cutoff),
                ).fetchall()
                targets = [{"id": r["id"], "title": r["title"], "role": r["role"], "created_at": r["created_at"]} for r in rows]
                if not apply:
                    conn.execute("ROLLBACK")
                    return {"dry_run": True, "stale_days": days, "count": len(targets), "expired_count": 0, "tasks": targets}

                reason = f"Auto-expired after {days}d untouched in ready queue"
                for t in targets:
                    conn.execute(
                        "UPDATE tasks SET status='blocked', block_kind='needs_input', block_reason=? WHERE id=?",
                        (reason, t["id"]),
                    )
                    conn.execute(
                        "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                        (t["id"], author, f"[stale-sweep] {reason}. Requeue if still needed.", now),
                    )
                    self._log_event(conn, t["id"], "stale_expired", {"stale_days": days, "author": author})
                conn.execute("COMMIT")
                for t in targets:
                    emit_event("task.blocked", {"task_id": t["id"], "title": t["title"], "role": t["role"], "reason": reason})
                return {"dry_run": False, "stale_days": days, "count": len(targets), "expired_count": len(targets), "tasks": targets}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def archive_task(
        self,
        task_id: str,
        author: str,
        reason: str = "",
        is_admin: bool = False,
    ) -> Dict[str, Any]:
        """Archive a task card (hides from default board view while preserving full history)."""
        now = int(time.time())
        clean_reason = (reason or "").strip()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                if row["status"] == "archived":
                    conn.execute("COMMIT")
                    return {"ok": True, "task_id": task_id, "status": "archived", "archived_at": row["archived_at"]}
                if row["tier"] == "gate" and not is_admin and not row["approved_by"]:
                    raise BoardError("Gate-tier task requires admin approval before archiving.", 403)
                conn.execute(
                    "UPDATE tasks SET status='archived', archived_at=?, completed_at=COALESCE(completed_at, ?), "
                    "lease_expires_at=NULL WHERE id=?",
                    (now, now, task_id),
                )
                conn.execute(
                    "UPDATE runs SET ended_at=?, outcome=COALESCE(outcome, 'archived') WHERE task_id=? AND ended_at IS NULL",
                    (now, task_id),
                )
                comment_body = f"[Archived] {clean_reason}" if clean_reason else "[Archived]"
                conn.execute(
                    "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (task_id, author or "human", comment_body, now),
                )
                self._log_event(conn, task_id, "archived", {"author": author, "reason": clean_reason[:200]})
                conn.execute("COMMIT")
                emit_event(
                    "task.archived",
                    {"task_id": task_id, "title": row["title"], "role": row["role"], "author": author, "reason": clean_reason},
                )
                return {"ok": True, "task_id": task_id, "status": "archived", "archived_at": now}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def unarchive_task(
        self,
        task_id: str,
        author: str,
        target_status: str = "done",
        note: str = "",
    ) -> Dict[str, Any]:
        """Restore an archived card back to 'done' or reopen it to 'ready'."""
        target = (target_status or "done").strip().lower()
        if target not in ("done", "ready"):
            raise BoardError("Unarchive target status must be 'done' or 'ready'.", 400)
        now = int(time.time())
        clean_note = (note or "").strip()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                if row["status"] != "archived":
                    raise BoardError(f"Task '{task_id}' is '{row['status']}', not 'archived'.", 409)
                if target == "done":
                    conn.execute("UPDATE tasks SET status='done', archived_at=NULL WHERE id=?", (task_id,))
                else:
                    conn.execute(
                        "UPDATE tasks SET status='ready', archived_at=NULL, completed_at=NULL, "
                        "block_kind=NULL, block_reason=NULL, lease_expires_at=NULL WHERE id=?",
                        (task_id,),
                    )
                comment_body = f"[Unarchived -> {target}] {clean_note}" if clean_note else f"[Unarchived -> {target}]"
                conn.execute(
                    "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (task_id, author or "human", comment_body, now),
                )
                self._log_event(conn, task_id, "unarchived", {"author": author, "status": target, "note": clean_note[:200]})
                conn.execute("COMMIT")
                return {"ok": True, "task_id": task_id, "status": target}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def archive_done_tasks(
        self,
        archive_days: Optional[int] = None,
        apply: bool = False,
        author: str = "maintenance",
    ) -> Dict[str, Any]:
        """Identify (or archive) done tasks older than archive_days (0 disables)."""
        days = self.archive_days if archive_days is None else int(archive_days)
        if days <= 0:
            return {"dry_run": not apply, "archive_days": 0, "disabled": True, "count": 0, "archived_count": 0, "tasks": []}
        now = int(time.time())
        cutoff = now - days * 86400
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE status='done' AND COALESCE(completed_at, created_at) < ? "
                    "ORDER BY COALESCE(completed_at, created_at) ASC",
                    (cutoff,),
                ).fetchall()
                targets = [
                    {
                        "id": r["id"],
                        "title": r["title"],
                        "role": r["role"],
                        "completed_at": r["completed_at"] or r["created_at"],
                    }
                    for r in rows
                ]
                if not apply:
                    conn.execute("ROLLBACK")
                    return {"dry_run": True, "archive_days": days, "count": len(targets), "archived_count": 0, "tasks": targets}

                for t in targets:
                    conn.execute(
                        "UPDATE tasks SET status='archived', archived_at=? WHERE id=?",
                        (now, t["id"]),
                    )
                    self._log_event(conn, t["id"], "auto_archived", {"archive_days": days, "author": author})
                conn.execute("COMMIT")
                return {"dry_run": False, "archive_days": days, "count": len(targets), "archived_count": len(targets), "tasks": targets}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Persistent OAuth 2.1 Clients & Hashed Access/Refresh Sessions
    # ------------------------------------------------------------------
    def save_oauth_client(
        self,
        client_id: str,
        client_name: str,
        redirect_uris: List[str],
    ) -> Dict[str, Any]:
        now = int(time.time())
        clean_uris = [str(u) for u in (redirect_uris or []) if str(u).strip()]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO oauth_clients(client_id, client_name, redirect_uris_json, created_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(client_id) DO UPDATE SET client_name=excluded.client_name, "
                    "redirect_uris_json=excluded.redirect_uris_json",
                    (client_id, client_name, json.dumps(clean_uris), now),
                )
                conn.execute("COMMIT")
                return {"client_id": client_id, "client_name": client_name, "redirect_uris": clean_uris}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def get_oauth_client(self, client_id: str) -> Optional[Dict[str, Any]]:
        if not client_id:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM oauth_clients WHERE client_id=?", (client_id,)).fetchone()
                if not row:
                    return None
                return {
                    "client_id": row["client_id"],
                    "client_name": row["client_name"],
                    "redirect_uris": json.loads(row["redirect_uris_json"] or "[]"),
                    "created_at": row["created_at"],
                }
            finally:
                conn.close()

    def save_oauth_session(
        self,
        access_hash: str,
        refresh_hash: str,
        client_id: str,
        parent_prefix: str,
        identity: Dict[str, Any],
        access_expires_at: int,
        refresh_expires_at: int,
    ) -> None:
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM oauth_tokens WHERE refresh_expires_at < ?", (now,))
                conn.execute(
                    "INSERT INTO oauth_tokens("
                    "access_hash, refresh_hash, client_id, parent_prefix, identity_json, "
                    "access_expires_at, refresh_expires_at, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        access_hash,
                        refresh_hash,
                        client_id or "",
                        parent_prefix or "",
                        json.dumps(identity),
                        int(access_expires_at),
                        int(refresh_expires_at),
                        now,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def lookup_oauth_access(self, access_hash: str) -> Optional[Dict[str, Any]]:
        if not access_hash:
            return None
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT identity_json, parent_prefix, client_id, access_expires_at "
                    "FROM oauth_tokens WHERE access_hash=?",
                    (access_hash,),
                ).fetchone()
                if not row or int(row["access_expires_at"]) < now:
                    return None
                return {
                    "identity": json.loads(row["identity_json"]),
                    "parent_prefix": row["parent_prefix"] or "",
                    "client_id": row["client_id"] or "",
                }
            finally:
                conn.close()

    def lookup_oauth_refresh(self, refresh_hash: str) -> Optional[Dict[str, Any]]:
        if not refresh_hash:
            return None
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT id, identity_json, parent_prefix, client_id, refresh_expires_at "
                    "FROM oauth_tokens WHERE refresh_hash=?",
                    (refresh_hash,),
                ).fetchone()
                if not row or int(row["refresh_expires_at"]) < now:
                    return None
                return {
                    "id": int(row["id"]),
                    "identity": json.loads(row["identity_json"]),
                    "parent_prefix": row["parent_prefix"] or "",
                    "client_id": row["client_id"] or "",
                }
            finally:
                conn.close()

    def rotate_oauth_refresh(
        self,
        old_refresh_hash: str,
        new_access_hash: str,
        new_refresh_hash: str,
        new_access_exp: int,
        new_refresh_exp: int,
        client_id: str = "",
    ) -> Optional[Dict[str, Any]]:
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM oauth_tokens WHERE refresh_hash=?",
                    (old_refresh_hash,),
                ).fetchone()
                if not row or int(row["refresh_expires_at"]) < now:
                    conn.execute("ROLLBACK")
                    return None
                stored_cid = row["client_id"] or ""
                if client_id and stored_cid and client_id != stored_cid:
                    conn.execute("ROLLBACK")
                    return None
                conn.execute(
                    "UPDATE oauth_tokens SET access_hash=?, refresh_hash=?, "
                    "access_expires_at=?, refresh_expires_at=? WHERE id=?",
                    (new_access_hash, new_refresh_hash, int(new_access_exp), int(new_refresh_exp), int(row["id"])),
                )
                conn.execute("COMMIT")
                return {
                    "identity": json.loads(row["identity_json"]),
                    "parent_prefix": row["parent_prefix"] or "",
                    "client_id": stored_cid,
                }
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def revoke_oauth_by_parent_prefix(self, prefix: str) -> int:
        pref = (prefix or "").strip()
        if not pref:
            return 0
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute("DELETE FROM oauth_tokens WHERE parent_prefix LIKE ?", (pref + "%",))
                conn.execute("COMMIT")
                return int(cur.rowcount or 0)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
