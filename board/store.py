#!/usr/bin/env python3
"""board/store.py — Thread-safe SQLite WAL board & worker registry store (stdlib only).

Implements atomic task claiming, lease heartbeats, automatic stale-lease recovery,
structured handoffs, gate-tier approval enforcement, agent-type / per-worker card
assignment, and live worker fleet telemetry.

Gate-tier cards have no admin bypass here: an unapproved gate card cannot be
claimed, completed, or restored from the archive as ``done`` by anyone. Only
``approve_task`` records approval, and the HTTP layer allows that only for a
human approver identity (``board/server.py``).

Provenance:
- Assistant Involvement: Created with Google Antigravity Assistant
- Timestamp: 2026-12-05T18:45:00Z
- Origin Host: workstation
- Conversation ID: 8e542eca-25e2-4fe4-90ca-84ae01523612
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from board import today as today_mod
from board.migrations import run_migrations
from board.webhooks import emit_event, set_thread_db
from board.workflows import (
    enrich_dependencies_conn,
    find_newly_unblocked_conn,
    record_dead_end_conn,
    set_dependencies_conn,
    update_task_conn,
)

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
VALID_STATUSES = frozenset({"ready", "running", "review", "blocked", "done", "archived"})
VALID_TIERS = frozenset({"gate", "pair", "notify", "silent"})
# Tiers whose cards cannot reach ``done`` on the say-so of the agent that did the work.
SIGNOFF_TIERS = ("gate", "pair")
REVIEWER_OTHER_TYPE = "other-type"
PAIR_MAX_ROUNDS_ENV = "AGENT_BOARD_PAIR_MAX_ROUNDS"
DEFAULT_PAIR_MAX_ROUNDS = 3
REVIEW_VERDICTS = {
    "approve": "approve",
    "approved": "approve",
    "agree": "approve",
    "changes": "changes",
    "request_changes": "changes",
    "request-changes": "changes",
    "reject": "changes",
    "release": "release",
}
VALID_BLOCK_KINDS = frozenset({"dependency", "needs_input", "capability", "transient", "stale"})
VALID_AGENT_TYPES = frozenset({"cli", "gui", "cloud"})
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
DEFAULT_LEASE_SEC = 900  # 15 minutes; extended by worker heartbeats
WORKER_OFFLINE_SEC = 180  # worker marked offline if no heartbeat in 3 minutes
DEFAULT_ARCHIVE_DAYS = 7
MAX_WORKER_ID_LEN = 128
STRICT_LANES_ENV = "AGENT_BOARD_STRICT_LANES"


def pair_max_rounds() -> int:
    """Review rounds that may end in 'changes requested' before a person is asked to decide."""
    try:
        return max(1, int(os.environ.get(PAIR_MAX_ROUNDS_ENV, str(DEFAULT_PAIR_MAX_ROUNDS))))
    except ValueError:
        return DEFAULT_PAIR_MAX_ROUNDS


def token_principal(prefix: Optional[str]) -> str:
    """The token prefix that identifies an agent for pair review, or '' when there is none.

    Only issued ``abt_`` tokens count (OAuth sessions resolve to their parent's prefix).
    Loopback, stdio and local-CLI identities return '', so for them the builder/reviewer
    check falls back to worker ids, which callers assert themselves.
    """
    p = (prefix or "").strip()
    return p if p.startswith("abt_") else ""


def strict_lanes_enabled() -> bool:
    """When on, cards may only be created in lanes that are defined (or aliased) on the board."""
    return os.environ.get(STRICT_LANES_ENV, "").strip().lower() in ("1", "true", "yes", "on")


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
        set_thread_db(self.db_path)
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
                "block_reason='Claim lease expired without worker heartbeat', "
                "updated_at=?, status_changed_at=? WHERE id=?",
                (now, now, tid),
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
        review_rows = conn.execute(
            "SELECT id, reviewer_worker FROM tasks WHERE status='review' AND tier='pair' "
            "AND COALESCE(reviewer_worker, '') != '' AND review_lease_expires_at IS NOT NULL AND review_lease_expires_at < ?",
            (now,),
        ).fetchall()
        for r in review_rows:
            tid = r["id"]
            conn.execute(
                "UPDATE tasks SET reviewer_worker=NULL, reviewer_harness=NULL, reviewer_principal=NULL, "
                "review_lease_expires_at=NULL, updated_at=? WHERE id=?",
                (now, tid),
            )
            conn.execute(
                "UPDATE runs SET ended_at=?, outcome='expired', notes='Review lease expired' "
                "WHERE task_id=? AND worker_id=? AND ended_at IS NULL",
                (now, tid, r["reviewer_worker"]),
            )
            self._log_event(conn, tid, "review_lease_expired", {"reviewer": r["reviewer_worker"]})
        return len(rows) + len(review_rows)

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
                "UPDATE tasks SET status='archived', archived_at=?, updated_at=?, status_changed_at=? WHERE id=?",
                (now, now, now, tid),
            )
            self._log_event(conn, tid, "auto_archived", {"archive_days": self.archive_days})
        return len(rows)

    def _resolve_lane_conn(self, conn: sqlite3.Connection, role: str) -> str:
        """Resolve a role or lane alias to its canonical lane name inside an open connection."""
        raw = (role or "general").strip()
        if not raw:
            return "general"
        if raw == "*":
            return "*"
        low = raw.lower()
        rows = conn.execute("SELECT name, aliases_json FROM lanes").fetchall()
        for r in rows:
            if (r["name"] or "").lower() == low:
                return str(r["name"])
        for r in rows:
            try:
                aliases = json.loads(r["aliases_json"] or "[]")
            except ValueError:
                aliases = []
            if any(str(a).strip().lower() == low for a in aliases):
                return str(r["name"])
        return raw

    def resolve_lane(self, role: str) -> str:
        """Public helper to atomically resolve a role name or alias to its canonical lane."""
        with self._lock:
            conn = self._connect()
            try:
                return self._resolve_lane_conn(conn, role)
            finally:
                conn.close()

    def _enrich_tasks(
        self,
        conn: sqlite3.Connection,
        tasks: List[Dict[str, Any]],
        now: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """Attach consistent timing, idle ages, stale_level, counts, and handoff conclusion."""
        if not tasks:
            return tasks
        now_ts = int(time.time()) if now is None else int(now)
        ids = [t["id"] for t in tasks if t.get("id")]
        if not ids:
            return tasks

        placeholders = ",".join("?" for _ in ids)
        comment_stats: Dict[str, tuple[int, int]] = {}
        for r in conn.execute(
            f"SELECT task_id, COUNT(*) AS cnt, MAX(created_at) AS max_at "
            f"FROM comments WHERE task_id IN ({placeholders}) GROUP BY task_id",
            ids,
        ).fetchall():
            comment_stats[r["task_id"]] = (int(r["cnt"] or 0), int(r["max_at"] or 0))

        handoff_stats: Dict[str, tuple[int, int]] = {}
        for r in conn.execute(
            f"SELECT task_id, COUNT(*) AS cnt, MAX(created_at) AS max_at "
            f"FROM handoffs WHERE task_id IN ({placeholders}) GROUP BY task_id",
            ids,
        ).fetchall():
            handoff_stats[r["task_id"]] = (int(r["cnt"] or 0), int(r["max_at"] or 0))

        latest_conclusions: Dict[str, str] = {}
        for r in conn.execute(
            f"SELECT h.task_id, h.conclusion FROM handoffs h "
            f"JOIN (SELECT task_id, MAX(id) AS max_id FROM handoffs WHERE task_id IN ({placeholders}) GROUP BY task_id) m "
            f"ON h.id = m.max_id",
            ids,
        ).fetchall():
            txt = (r["conclusion"] or "").strip()
            if len(txt) > 120:
                txt = txt[:119].rstrip() + "…"
            latest_conclusions[r["task_id"]] = txt

        event_max: Dict[str, int] = {}
        for r in conn.execute(
            f"SELECT task_id, MAX(created_at) AS max_at FROM events WHERE task_id IN ({placeholders}) AND kind != 'stale_alert' GROUP BY task_id",
            ids,
        ).fetchall():
            event_max[r["task_id"]] = int(r["max_at"] or 0)

        lane_warn_hours: Dict[str, Optional[int]] = {}
        for r in conn.execute("SELECT name, stale_warn_hours FROM lanes").fetchall():
            lane_warn_hours[str(r["name"])] = r["stale_warn_hours"]

        for t in tasks:
            tid = t["id"]
            created_at = int(t.get("created_at") or now_ts)
            c_cnt, c_max = comment_stats.get(tid, (0, 0))
            h_cnt, h_max = handoff_stats.get(tid, (0, 0))
            e_max = event_max.get(tid, 0)

            candidates = [
                created_at,
                t.get("started_at"),
                t.get("completed_at"),
                t.get("archived_at"),
                t.get("heartbeat_at"),
                t.get("updated_at"),
                t.get("status_changed_at"),
                c_max or None,
                h_max or None,
                e_max or None,
            ]
            last_activity_at = max(int(ts) for ts in candidates if ts is not None)
            status_changed_at = (
                t.get("status_changed_at")
                or t.get("archived_at")
                or t.get("completed_at")
                or t.get("started_at")
                or created_at
            )
            age_sec = max(0, now_ts - created_at)
            in_status_sec = max(0, now_ts - int(status_changed_at))
            idle_sec = max(0, now_ts - last_activity_at)
            days_idle = round(idle_sec / 86400.0, 1)

            status = t.get("status") or "ready"
            stale_level = "ok"
            if status in ("done", "archived"):
                stale_level = "ok"
            elif status == "running":
                hb_ts = int(t.get("heartbeat_at") or t.get("started_at") or created_at)
                hb_age = max(0, now_ts - hb_ts)
                lease_exp = t.get("lease_expires_at")
                if (lease_exp is not None and now_ts > int(lease_exp)) or hb_age > 900:
                    stale_level = "danger"
                elif hb_age > 600:
                    stale_level = "warn"
            elif status == "review":
                if idle_sec >= 72 * 3600:
                    stale_level = "danger"
                elif idle_sec >= 24 * 3600:
                    stale_level = "warn"
            elif status == "blocked":
                if idle_sec >= 5 * 86400:
                    stale_level = "danger"
                elif idle_sec >= 2 * 86400:
                    stale_level = "warn"
            elif status == "ready":
                custom_warn_h = lane_warn_hours.get(str(t.get("role") or ""))
                warn_sec = int(custom_warn_h) * 3600 if custom_warn_h and int(custom_warn_h) > 0 else 3 * 86400
                danger_sec = max(7 * 86400, warn_sec * 2)
                if idle_sec >= danger_sec:
                    stale_level = "danger"
                elif idle_sec >= warn_sec:
                    stale_level = "warn"

            t["last_activity_at"] = last_activity_at
            t["age_sec"] = age_sec
            t["in_status_sec"] = in_status_sec
            t["idle_sec"] = idle_sec
            t["days_idle"] = days_idle
            t["stale_level"] = stale_level
            t["comment_count"] = c_cnt
            t["handoff_count"] = h_cnt
            t["latest_handoff_conclusion"] = latest_conclusions.get(tid, "")

        return enrich_dependencies_conn(conn, tasks)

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
        assigned_harness: str = "",
        assigned_worker: str = "",
        reviewer_type: str = "",
        depends_on: Any = None,
    ) -> Dict[str, Any]:
        """Create a ready card.

        ``tier='pair'`` makes a two-agent card: the agent that builds it hands it off,
        and a different agent must agree it is done. ``reviewer_type`` narrows who may
        review: a harness id (only that agent type), ``other-type`` (any type except
        the builder's), or empty (any agent other than the builder).

        ``assigned_harness`` targets an agent type (a harness id such as ``claude`` or
        ``agy``): the card stays unassigned to any particular worker, and the first
        available worker of that type whose lanes cover the card claims it.
        ``assigned_worker`` pins the card to one worker id. The returned dict carries
        a non-persisted ``warnings`` list (undefined lane, no worker of that type
        online, and so on).
        """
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
                resolved_role = self._resolve_lane_conn(conn, role)
                warnings = self._check_lane_defined_conn(conn, resolved_role)
                canon_h, canon_w, assign_warnings = self._resolve_assignment_conn(
                    conn, resolved_role, assigned_harness, assigned_worker
                )
                warnings.extend(assign_warnings)
                canon_rt, rt_warnings = self._resolve_reviewer_type_conn(conn, resolved_role, tier, reviewer_type)
                warnings.extend(rt_warnings)
                conn.execute(
                    "INSERT INTO tasks(id, title, body, status, role, tier, priority, repo, acceptance, created_by, "
                    "assigned_harness, assigned_worker, reviewer_type, created_at, updated_at, status_changed_at) "
                    "VALUES (?, ?, ?, 'ready', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        task_id,
                        title,
                        body or "",
                        resolved_role,
                        tier,
                        priority,
                        repo or "",
                        acceptance or "",
                        created_by,
                        canon_h,
                        canon_w,
                        canon_rt or None,
                        now,
                        now,
                        now,
                    ),
                )
                self._log_event(
                    conn,
                    task_id,
                    "created",
                    {
                        "role": resolved_role,
                        "tier": tier,
                        "priority": priority,
                        "by": created_by,
                        "assigned_harness": canon_h,
                        "assigned_worker": canon_w,
                        "reviewer_type": canon_rt,
                    },
                )
                if depends_on:
                    set_dependencies_conn(conn, task_id, depends_on)
                conn.execute("COMMIT")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                task_dict = self._enrich_tasks(conn, [dict(row)], now=now)[0]
                task_dict["warnings"] = warnings
                if tier == "gate" and not task_dict.get("approved_by"):
                    emit_event(
                        "task.gate_pending",
                        {
                            "task_id": task_id,
                            "title": title,
                            "role": resolved_role,
                            "tier": "gate",
                            "priority": priority,
                            "created_by": created_by,
                        },
                    )
                return task_dict
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def update_task(self, task_id: str, **kwargs: Any) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                res = update_task_conn(self, conn, task_id, **kwargs)
                conn.execute("COMMIT")
                return res
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def record_dead_end(self, task_id: str, *, author: str, harness: str, approach: str, why_failed: str, evidence: str = "") -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                res = record_dead_end_conn(conn, task_id, author=author, harness=harness, approach=approach, why_failed=why_failed, evidence=evidence)
                conn.execute("COMMIT")
                return res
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
                    resolved_filter_role = self._resolve_lane_conn(conn, role)
                    clauses.append("role = ?")
                    params.append(resolved_filter_role)
                if allowed_roles is not None and "*" not in allowed_roles:
                    if not allowed_roles:
                        return []
                    expanded_allowed = list(
                        dict.fromkeys(
                            [r for r in allowed_roles]
                            + [self._resolve_lane_conn(conn, r) for r in allowed_roles]
                        )
                    )
                    placeholders = ",".join("?" for _ in expanded_allowed)
                    clauses.append(f"role IN ({placeholders})")
                    params.extend(expanded_allowed)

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
                return self._enrich_tasks(conn, [dict(r) for r in rows])
            finally:
                conn.close()

    def get_task_detail(self, task_id: str) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                task_dict = self._enrich_tasks(conn, [dict(row)])[0]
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
                    "task": task_dict,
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
        include_reviews: bool = False,
        principal: str = "",
    ) -> Optional[Dict[str, Any]]:
        """Atomically claim the highest-priority ready task matching ordered roles.

        A card assigned to an agent type is only offered to claimers of that harness;
        a card assigned to a worker only to that worker id. At equal priority, cards
        aimed at this worker come first, then cards aimed at its agent type, then
        open cards. Unapproved gate cards are never claimable, whoever asks.

        With ``include_reviews``, a pair-tier card waiting in ``review`` can be
        claimed as a review by an agent other than its builder. Within a lane, a
        review wins over a ready card of equal or lower priority: finishing work
        comes before starting more. The returned dict's ``claim_kind`` is
        ``build`` or ``review``.
        """
        role_order = [r.strip() for r in roles if r and r.strip()]
        if not role_order:
            role_order = ["general"]
        now = int(time.time())
        lease_exp = now + max(60, min(7200, int(lease_sec)))
        claimer_harness = (harness or "").strip().lower()
        claimer_worker = (worker_id or harness or "").strip().lower()
        filters = (
            "AND (tier != 'gate' OR approved_by IS NOT NULL) "
            "AND (COALESCE(assigned_harness, '') = '' OR lower(assigned_harness) = ?) "
            "AND (COALESCE(assigned_worker, '') = '' OR lower(assigned_worker) = ?) "
            "AND NOT EXISTS (SELECT 1 FROM task_dependencies d JOIN tasks up ON up.id=d.depends_on_id "
            "WHERE d.task_id=tasks.id AND up.status NOT IN ('done','archived')) "
        )
        order = (
            "ORDER BY priority DESC, "
            "CASE WHEN COALESCE(assigned_worker, '') != '' THEN 0 "
            "WHEN COALESCE(assigned_harness, '') != '' THEN 1 ELSE 2 END ASC, "
            "created_at ASC LIMIT 1"
        )

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._sweep_expired_leases(conn)

                resolved_order: List[str] = []
                for rname in role_order:
                    canon = self._resolve_lane_conn(conn, rname)
                    if canon not in resolved_order:
                        resolved_order.append(canon)
                    if rname != "*" and rname not in resolved_order:
                        resolved_order.append(rname)

                chosen = None
                review_pick = None
                # Direct worker assignments cross lane boundaries: if a card is
                # explicitly assigned to this worker, claim it before lane scans.
                if claimer_worker:
                    direct_sql = (
                        "SELECT * FROM tasks WHERE status='ready' "
                        "AND lower(COALESCE(assigned_worker, '')) = ? "
                        "AND (tier != 'gate' OR approved_by IS NOT NULL) "
                        "AND (COALESCE(assigned_harness, '') = '' OR lower(assigned_harness) = ?) "
                        "AND NOT EXISTS (SELECT 1 FROM task_dependencies d JOIN tasks up ON up.id=d.depends_on_id "
                        "WHERE d.task_id=tasks.id AND up.status NOT IN ('done','archived')) "
                        "ORDER BY priority DESC, created_at ASC LIMIT 1"
                    )
                    chosen = conn.execute(direct_sql, (claimer_worker, claimer_harness)).fetchone()
                for rname in ([] if chosen else resolved_order):
                    if rname == "*":
                        sql = "SELECT * FROM tasks WHERE status='ready' " + filters + order
                        chosen = conn.execute(sql, (claimer_harness, claimer_worker)).fetchone()
                    else:
                        sql = "SELECT * FROM tasks WHERE status='ready' AND role=? " + filters + order
                        chosen = conn.execute(sql, (rname, claimer_harness, claimer_worker)).fetchone()
                    if include_reviews:
                        review_pick = self._next_review_conn(conn, rname, claimer_worker, claimer_harness, principal, now)
                        if review_pick is not None and (chosen is None or review_pick["priority"] >= chosen["priority"]):
                            chosen = None
                            break
                        review_pick = None
                    if chosen:
                        break

                if review_pick is not None:
                    return self._claim_review_conn(conn, review_pick, worker_id or harness, harness, principal, lease_exp, now)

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
                    "UPDATE tasks SET status='running', harness=?, worker_id=?, started_at=?, heartbeat_at=?, "
                    "lease_expires_at=?, updated_at=?, status_changed_at=?, block_kind=NULL, block_reason=NULL, "
                    "claim_principal=? WHERE id=?",
                    (harness, worker_id or harness, now, now, lease_exp, now, now, token_principal(principal) or None, tid),
                )
                self._log_event(
                    conn,
                    tid,
                    "claimed",
                    {
                        "harness": harness,
                        "worker_id": worker_id,
                        "role": chosen["role"],
                        "assigned_harness": chosen["assigned_harness"],
                        "assigned_worker": chosen["assigned_worker"],
                    },
                    run_id,
                )
                conn.execute("COMMIT")

                task_dict = self._enrich_tasks(
                    conn, [dict(conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())], now=now
                )[0]
                task_dict["dead_ends"] = [
                    dict(r) for r in conn.execute("SELECT * FROM dead_ends WHERE task_id=? ORDER BY id DESC", (tid,)).fetchall()
                ]
                task_dict["run_id"] = run_id
                task_dict["claim_kind"] = "build"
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
                if row["status"] == "review" and row["tier"] == "pair" and row["reviewer_worker"]:
                    conn.execute(
                        "UPDATE tasks SET review_lease_expires_at=?, updated_at=? WHERE id=?",
                        (lease_exp, now, task_id),
                    )
                    if run_id is not None:
                        conn.execute("UPDATE runs SET heartbeat_at=? WHERE id=? AND task_id=?", (now, int(run_id), task_id))
                    conn.execute("COMMIT")
                    return {"ok": True, "task_id": task_id, "heartbeat_at": now, "lease_expires_at": lease_exp, "claim_kind": "review"}
                if row["status"] != "running":
                    raise BoardError(f"Task '{task_id}' is '{row['status']}', not 'running'.", 409)
                conn.execute(
                    "UPDATE tasks SET heartbeat_at=?, lease_expires_at=?, updated_at=? WHERE id=?",
                    (now, lease_exp, now, task_id),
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
                conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now, task_id))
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
        principal: str = "",
    ) -> Dict[str, Any]:
        """Submit findings and move the card to ``review``.

        On a pair card this records the builder (worker, agent type and token), so a
        different agent has to review it, and clears any earlier reviewer.
        """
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
                    "UPDATE tasks SET status='review', lease_expires_at=NULL, updated_at=?, status_changed_at=? WHERE id=?",
                    (now, now, task_id),
                )
                if row["tier"] == "pair":
                    conn.execute(
                        "UPDATE tasks SET builder_worker=?, builder_harness=?, builder_principal=?, "
                        "reviewer_worker=NULL, reviewer_harness=NULL, reviewer_principal=NULL, "
                        "review_lease_expires_at=NULL WHERE id=?",
                        (
                            row["worker_id"] or author,
                            row["harness"] or harness,
                            token_principal(principal) or None,
                            task_id,
                        ),
                    )
                if run_id is not None:
                    conn.execute(
                        "UPDATE runs SET ended_at=?, outcome='review', notes=? WHERE id=? AND task_id=?",
                        (now, conclusion.strip()[:300], int(run_id), task_id),
                    )
                self._log_event(conn, task_id, "handoff", {"author": author, "harness": harness}, run_id)
                conn.execute("COMMIT")
                emit_event("task.review", {"task_id": task_id, "title": row["title"], "role": row["role"], "author": author, "harness": harness})
                res_ho: Dict[str, Any] = {"ok": True, "handoff_id": int(cur.lastrowid), "task_id": task_id, "status": "review"}
                if row["tier"] == "pair":
                    res_ho["next"] = "A different agent must review this card and agree it is done."
                return res_ho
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
    ) -> Dict[str, Any]:
        """Mark a card done. An unapproved gate card is refused for every caller, admin included."""
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                if row["tier"] == "gate" and not row["approved_by"]:
                    raise BoardError(
                        "Gate-tier task needs a human approval before it can be completed. "
                        "Submit a handoff for review instead.",
                        403,
                    )
                if row["tier"] == "pair" and not row["approved_by"]:
                    raise BoardError(
                        "Pair-tier task needs a second agent to agree it is done. Submit a handoff; "
                        "a different agent then reviews it.",
                        403,
                    )
                conn.execute(
                    "UPDATE tasks SET status='done', completed_at=?, lease_expires_at=NULL, updated_at=?, status_changed_at=? WHERE id=?",
                    (now, now, now, task_id),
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
                newly_unblocked = find_newly_unblocked_conn(conn, task_id)
                conn.execute("COMMIT")
                emit_event("task.done", {"task_id": task_id, "title": row["title"], "role": row["role"], "author": author})
                for u in newly_unblocked:
                    emit_event("task.unblocked", {"task_id": u["id"], "unblocked_by": task_id, "role": u["role"], "title": u["title"]})
                return {"ok": True, "task_id": task_id, "status": "done", "unblocked": [u["id"] for u in newly_unblocked]}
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
                    "UPDATE tasks SET status='blocked', block_kind=?, block_reason=?, lease_expires_at=NULL, "
                    "updated_at=?, status_changed_at=? WHERE id=?",
                    (kind, reason, now, now, task_id),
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
                row = conn.execute("SELECT title, role, status FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                conn.execute(
                    "UPDATE tasks SET status='ready', block_kind=NULL, block_reason=NULL, lease_expires_at=NULL, "
                    "reviewer_worker=NULL, reviewer_harness=NULL, reviewer_principal=NULL, review_lease_expires_at=NULL, "
                    "updated_at=?, status_changed_at=? WHERE id=?",
                    (now, now, task_id),
                )
                if note:
                    conn.execute(
                        "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                        (task_id, author or "admin", f"[Requeued] {note}", now),
                    )
                self._log_event(conn, task_id, "requeued", {"author": author, "note": note[:200]})
                conn.execute("COMMIT")
                if row["status"] == "blocked":
                    emit_event("task.unblocked", {"task_id": task_id, "title": row["title"], "role": row["role"], "author": author, "note": note})
                return {"ok": True, "task_id": task_id, "status": "ready"}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def approve_task(self, task_id: str, approver: str, complete_if_review: bool = True, note: str = "") -> Dict[str, Any]:
        """Record a human approval. The store does not authenticate: callers must check
        the approver is a human identity first (the HTTP layer does)."""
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
                status_changed_at = now if new_status != row["status"] else (row["status_changed_at"] or row["created_at"])
                conn.execute(
                    "UPDATE tasks SET approved_by=?, approved_at=?, status=?, completed_at=?, "
                    "updated_at=?, status_changed_at=? WHERE id=?",
                    (approver, now, new_status, completed_at, now, status_changed_at, task_id),
                )
                conn.execute(
                    "UPDATE handoffs SET verified_by=?, verified_at=?, verify_outcome='approved', verify_notes=? "
                    "WHERE task_id=? AND verified_at IS NULL",
                    (approver, now, note or "Approved", task_id),
                )
                conn.execute(
                    "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (task_id, approver, f"[Approved] {note or 'Approved by a human.'}", now),
                )
                self._log_event(conn, task_id, "approved", {"approver": approver, "status": new_status})
                newly_unblocked = find_newly_unblocked_conn(conn, task_id) if new_status == "done" else []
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
                for u in newly_unblocked:
                    emit_event("task.unblocked", {"task_id": u["id"], "unblocked_by": task_id, "role": u["role"], "title": u["title"]})
                return {"ok": True, "task_id": task_id, "status": new_status, "approved_by": approver}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Pair tier: a builder agent and a different reviewer agent must agree
    # ------------------------------------------------------------------
    def _resolve_reviewer_type_conn(
        self, conn: sqlite3.Connection, lane: str, tier: str, reviewer_type: Optional[str]
    ) -> tuple[str, List[str]]:
        """Validate who may review a card. Returns (canonical reviewer_type, warnings)."""
        rt = (reviewer_type or "").strip().lower()
        if rt and tier != "pair":
            raise BoardError("reviewer_type only applies to pair-tier cards.", 400)
        if tier != "pair":
            return "", []
        now = int(time.time())
        online = [
            r
            for r in conn.execute("SELECT * FROM workers WHERE paused=0").fetchall()
            if self._worker_online(r, now) and ("*" in self._worker_lanes(r) or lane.lower() in self._worker_lanes(r))
        ]
        warnings: List[str] = []
        if rt in ("", "any"):
            if len(online) < 2:
                warnings.append(
                    f"Pair cards need two different agents, and {len(online)} worker(s) covering lane '{lane}' "
                    "are online. The card waits in review until a second agent can check it."
                )
            return "", warnings
        if rt in (REVIEWER_OTHER_TYPE, "other", "different", "different-type"):
            types = {str(r["harness"] or "").lower() for r in online}
            if len(types) < 2:
                warnings.append(
                    f"This card needs a reviewer of a different agent type, and only {len(types)} agent type(s) "
                    f"covering lane '{lane}' are online."
                )
            return REVIEWER_OTHER_TYPE, warnings
        row = conn.execute("SELECT id FROM harnesses WHERE lower(id)=?", (rt,)).fetchone()
        if not row:
            known = [str(r["id"]) for r in conn.execute("SELECT id FROM harnesses ORDER BY id").fetchall()]
            raise BoardError(
                f"Unknown reviewer agent type '{rt}'. Use '{REVIEWER_OTHER_TYPE}', leave it empty for any other "
                f"agent, or one of: {', '.join(known) or '(none)'}.",
                400,
            )
        canon = str(row["id"])
        if not any(str(r["harness"] or "").lower() == canon.lower() for r in online):
            warnings.append(f"No '{canon}' worker covering lane '{lane}' is online to review it; it waits in review.")
        return canon, warnings

    @staticmethod
    def _review_block_reason(row: sqlite3.Row, worker_id: str, harness: str, principal: str) -> Optional[str]:
        """Why this agent may not review this pair card, or None if it may."""
        worker = (worker_id or "").strip().lower()
        if not worker:
            return "A reviewer needs a worker id."
        builders = {str(row[k]).strip().lower() for k in ("builder_worker", "worker_id") if row[k]}
        if worker in builders:
            return "You built this card. A different agent has to review it."
        p = token_principal(principal)
        if p and p in {row["builder_principal"], row["claim_principal"]}:
            return (
                "This token claimed or handed off the card, so it counts as the builder. "
                "Review it with a different agent and its own token."
            )
        rtype = (row["reviewer_type"] or "").strip().lower()
        h = (harness or "").strip().lower()
        if rtype == REVIEWER_OTHER_TYPE:
            built_by = (row["builder_harness"] or row["harness"] or "").strip().lower()
            if built_by and h == built_by:
                return f"This card needs a reviewer of a different agent type than its builder ('{built_by}')."
        elif rtype and h != rtype:
            return f"This card needs a '{rtype}' reviewer."
        return None

    def _next_review_conn(
        self,
        conn: sqlite3.Connection,
        lane: str,
        worker_id: str,
        harness: str,
        principal: str,
        now: int,
    ) -> Optional[sqlite3.Row]:
        """The highest-priority pair card in ``lane`` waiting for a reviewer this agent may be."""
        base = (
            "SELECT * FROM tasks WHERE status='review' AND tier='pair' "
            "AND (COALESCE(reviewer_worker, '') = '' OR review_lease_expires_at IS NULL OR review_lease_expires_at < ?) "
        )
        order = "ORDER BY priority DESC, status_changed_at ASC, created_at ASC"
        if lane == "*":
            rows = conn.execute(base + order, (now,)).fetchall()
        else:
            rows = conn.execute(base + "AND role=? " + order, (now, lane)).fetchall()
        for r in rows:
            if self._review_block_reason(r, worker_id, harness, principal) is None:
                return r
        return None

    def _claim_review_conn(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        worker_id: str,
        harness: str,
        principal: str,
        lease_exp: int,
        now: int,
    ) -> Dict[str, Any]:
        """Take the reviewer slot on a pair card inside claim_next's transaction, then commit."""
        tid = row["id"]
        cur = conn.execute(
            "INSERT INTO runs(task_id, worker_id, harness, started_at, heartbeat_at, notes) VALUES (?, ?, ?, ?, ?, 'review')",
            (tid, worker_id, harness, now, now),
        )
        run_id = int(cur.lastrowid)
        conn.execute(
            "UPDATE tasks SET reviewer_worker=?, reviewer_harness=?, reviewer_principal=?, review_lease_expires_at=?, "
            "updated_at=? WHERE id=?",
            (worker_id, harness, token_principal(principal) or None, lease_exp, now, tid),
        )
        self._log_event(
            conn,
            tid,
            "review_claimed",
            {"reviewer": worker_id, "harness": harness, "builder": row["builder_worker"], "round": row["review_round"]},
            run_id,
        )
        conn.execute("COMMIT")
        task_dict = self._enrich_tasks(conn, [dict(conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())], now=now)[0]
        task_dict["run_id"] = run_id
        task_dict["claim_kind"] = "review"
        return task_dict

    def review_task(
        self,
        task_id: str,
        reviewer: str,
        verdict: str,
        notes: str = "",
        worker_id: str = "",
        harness: str = "",
        principal: str = "",
        run_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Record a reviewer's verdict on a pair card in ``review``.

        ``approve``: the reviewer agrees with the builder, so the card is done and
        ``approved_by`` names both. ``changes``: the card goes back to ``ready``
        (pinned to its builder when that worker is online) with the reviewer's notes;
        after ``AGENT_BOARD_PAIR_MAX_ROUNDS`` such rounds it is blocked for a person to
        decide. ``release``: give the review back without a verdict.

        The reviewer must not be the builder: not the same worker id, and not the
        token that claimed or handed off the card.
        """
        v = REVIEW_VERDICTS.get((verdict or "").strip().lower())
        if not v:
            raise BoardError("Verdict must be one of: approve, changes, release.", 400)
        notes = (notes or "").strip()
        worker = (worker_id or reviewer or "").strip()
        now = int(time.time())
        max_rounds = pair_max_rounds()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._sweep_expired_leases(conn)
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                if row["tier"] != "pair":
                    raise BoardError(
                        "Only pair-tier cards take a reviewer's verdict. Gate cards need a human approval.", 409
                    )
                if row["status"] != "review":
                    raise BoardError(f"Task '{task_id}' is '{row['status']}', not waiting for review.", 409)
                holder = (row["reviewer_worker"] or "").strip()
                if holder and holder.lower() != worker.lower():
                    raise BoardError(f"Task '{task_id}' is being reviewed by '{holder}'.", 409)

                def _end_run(outcome: str) -> None:
                    if run_id is not None:
                        conn.execute(
                            "UPDATE runs SET ended_at=?, outcome=?, notes=? WHERE id=? AND task_id=?",
                            (now, outcome, notes[:300], int(run_id), task_id),
                        )
                    elif holder:
                        conn.execute(
                            "UPDATE runs SET ended_at=?, outcome=?, notes=? WHERE task_id=? AND worker_id=? AND ended_at IS NULL",
                            (now, outcome, notes[:300], task_id, holder),
                        )

                if v == "release":
                    if not holder:
                        raise BoardError("You do not hold the review on this card.", 409)
                    conn.execute(
                        "UPDATE tasks SET reviewer_worker=NULL, reviewer_harness=NULL, reviewer_principal=NULL, "
                        "review_lease_expires_at=NULL, updated_at=? WHERE id=?",
                        (now, task_id),
                    )
                    if notes:
                        conn.execute(
                            "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                            (task_id, reviewer or worker, f"[Review released] {notes}", now),
                        )
                    _end_run("released")
                    self._log_event(conn, task_id, "review_released", {"reviewer": worker}, run_id)
                    conn.execute("COMMIT")
                    return {"ok": True, "task_id": task_id, "status": "review", "verdict": "release"}

                reason = self._review_block_reason(row, worker, harness, principal)
                if reason:
                    raise BoardError(reason, 403)
                if v == "changes" and not notes:
                    raise BoardError("Say what needs to change in 'notes', so the builder can act on it.", 400)

                builder = (row["builder_worker"] or row["worker_id"] or "builder").strip()
                reviewer_label = f"{worker} ({harness})" if harness else worker
                result: Dict[str, Any] = {"ok": True, "task_id": task_id, "verdict": v}

                if v == "approve":
                    approved_by = f"pair: {builder} + {worker}"
                    conn.execute(
                        "UPDATE tasks SET status='done', approved_by=?, approved_at=?, completed_at=?, lease_expires_at=NULL, "
                        "reviewer_worker=?, reviewer_harness=?, reviewer_principal=?, review_lease_expires_at=NULL, "
                        "updated_at=?, status_changed_at=? WHERE id=?",
                        (approved_by, now, now, worker, harness or None, token_principal(principal) or None, now, now, task_id),
                    )
                    conn.execute(
                        "UPDATE handoffs SET verified_by=?, verified_at=?, verify_outcome='approved', verify_notes=? "
                        "WHERE task_id=? AND verified_at IS NULL",
                        (worker, now, notes or "Reviewer agrees it is done.", task_id),
                    )
                    conn.execute(
                        "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                        (
                            task_id,
                            reviewer or worker,
                            f"[Pair approved] Reviewer {reviewer_label} agrees with builder {builder}."
                            + (f" {notes}" if notes else ""),
                            now,
                        ),
                    )
                    _end_run("approved")
                    self._log_event(
                        conn, task_id, "pair_approved", {"builder": builder, "reviewer": worker, "round": row["review_round"]}, run_id
                    )
                    newly_unblocked = find_newly_unblocked_conn(conn, task_id)
                    conn.execute("COMMIT")
                    emit_event(
                        "task.approved",
                        {
                            "task_id": task_id,
                            "title": row["title"],
                            "role": row["role"],
                            "approver": approved_by,
                            "status": "done",
                            "pair": {"builder": builder, "reviewer": worker},
                        },
                    )
                    for u in newly_unblocked:
                        emit_event("task.unblocked", {"task_id": u["id"], "unblocked_by": task_id, "role": u["role"], "title": u["title"]})
                    result.update({"status": "done", "approved_by": approved_by})
                    return result

                # v == "changes"
                review_round = int(row["review_round"] or 0) + 1
                conn.execute(
                    "UPDATE handoffs SET verified_by=?, verified_at=?, verify_outcome='changes_requested', verify_notes=? "
                    "WHERE task_id=? AND verified_at IS NULL",
                    (worker, now, notes, task_id),
                )
                conn.execute(
                    "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (
                        task_id,
                        reviewer or worker,
                        f"[Changes requested, round {review_round} of {max_rounds}] {reviewer_label}: {notes}",
                        now,
                    ),
                )
                _end_run("changes_requested")
                clear_reviewer = (
                    "reviewer_worker=NULL, reviewer_harness=NULL, reviewer_principal=NULL, review_lease_expires_at=NULL"
                )
                if review_round >= max_rounds:
                    block_reason = (
                        f"Builder {builder} and reviewer {worker} did not agree after {review_round} review round(s). "
                        "A person needs to decide: approve it, or requeue it with guidance."
                    )
                    conn.execute(
                        f"UPDATE tasks SET status='blocked', block_kind='needs_input', block_reason=?, review_round=?, "
                        f"{clear_reviewer}, updated_at=?, status_changed_at=? WHERE id=?",
                        (block_reason, review_round, now, now, task_id),
                    )
                    self._log_event(
                        conn, task_id, "pair_deadlock", {"builder": builder, "reviewer": worker, "round": review_round}, run_id
                    )
                    conn.execute("COMMIT")
                    emit_event(
                        "task.blocked",
                        {
                            "task_id": task_id,
                            "title": row["title"],
                            "role": row["role"],
                            "author": worker,
                            "kind": "needs_input",
                            "reason": block_reason,
                        },
                    )
                    result.update({"status": "blocked", "review_round": review_round, "max_rounds": max_rounds})
                    return result

                pin_to = row["assigned_worker"]
                brow = conn.execute("SELECT * FROM workers WHERE lower(id)=?", (builder.lower(),)).fetchone()
                if brow is not None and self._worker_online(brow, now) and not int(brow["paused"] or 0):
                    pin_to = str(brow["id"])
                conn.execute(
                    f"UPDATE tasks SET status='ready', assigned_worker=?, review_round=?, {clear_reviewer}, "
                    "lease_expires_at=NULL, updated_at=?, status_changed_at=? WHERE id=?",
                    (pin_to, review_round, now, now, task_id),
                )
                self._log_event(
                    conn,
                    task_id,
                    "review_changes",
                    {"builder": builder, "reviewer": worker, "round": review_round, "assigned_worker": pin_to},
                    run_id,
                )
                conn.execute("COMMIT")
                result.update(
                    {
                        "status": "ready",
                        "review_round": review_round,
                        "max_rounds": max_rounds,
                        "assigned_worker": pin_to,
                    }
                )
                return result
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Agent-type / worker assignment
    # ------------------------------------------------------------------
    def _check_lane_defined_conn(self, conn: sqlite3.Connection, lane: str) -> List[str]:
        """Return warnings for an undefined lane, or raise when strict lanes are on."""
        if lane == "*" or conn.execute("SELECT 1 FROM lanes WHERE lower(name)=?", (lane.lower(),)).fetchone():
            return []
        defined = [str(r["name"]) for r in conn.execute("SELECT name FROM lanes ORDER BY name").fetchall()]
        hint = f"Defined lanes: {', '.join(defined) or '(none)'}. Define it with: agent-board lane add {lane}"
        if strict_lanes_enabled():
            raise BoardError(f"Lane '{lane}' is not defined on this board. {hint}", 400)
        return [f"Lane '{lane}' is not defined, so no worker may be set up to pull it. {hint}"]

    @staticmethod
    def _worker_online(row: sqlite3.Row, now: int) -> bool:
        return (now - int(row["last_seen_at"] or 0)) <= WORKER_OFFLINE_SEC

    @staticmethod
    def _worker_lanes(row: sqlite3.Row) -> List[str]:
        lanes: List[str] = []
        for col in ("roles_json", "fallbacks_json"):
            try:
                vals = json.loads(row[col] or "[]")
            except ValueError:
                vals = []
            if isinstance(vals, list):
                lanes.extend(str(v).strip().lower() for v in vals if str(v).strip())
        return lanes

    def _resolve_assignment_conn(
        self,
        conn: sqlite3.Connection,
        lane: str,
        assigned_harness: Optional[str],
        assigned_worker: Optional[str],
    ) -> tuple[Optional[str], Optional[str], List[str]]:
        """Validate an assignment and return (canonical harness, canonical worker, warnings)."""
        warnings: List[str] = []
        h_raw = (assigned_harness or "").strip()
        w_raw = (assigned_worker or "").strip()
        now = int(time.time())

        canon_h: Optional[str] = None
        if h_raw:
            row = conn.execute("SELECT id FROM harnesses WHERE lower(id)=?", (h_raw.lower(),)).fetchone()
            if not row:
                known = [str(r["id"]) for r in conn.execute("SELECT id FROM harnesses ORDER BY id").fetchall()]
                raise BoardError(
                    f"Unknown agent type '{h_raw}'. Define it first (agent-board agent-type add {h_raw.lower()} "
                    f"--name ...) or use one of: {', '.join(known) or '(none)'}.",
                    400,
                )
            canon_h = str(row["id"])

        canon_w: Optional[str] = None
        if w_raw:
            if len(w_raw) > MAX_WORKER_ID_LEN or any(ord(ch) < 32 for ch in w_raw):
                raise BoardError("Invalid worker id.", 400)
            wrow = conn.execute("SELECT * FROM workers WHERE lower(id)=?", (w_raw.lower(),)).fetchone()
            if wrow:
                canon_w = str(wrow["id"])
                if canon_h and str(wrow["harness"] or "").lower() != canon_h.lower():
                    raise BoardError(
                        f"Worker '{canon_w}' is agent type '{wrow['harness']}', not '{canon_h}'.",
                        409,
                    )
                w_lanes = self._worker_lanes(wrow)
                if "*" not in w_lanes and lane.lower() not in w_lanes:
                    warnings.append(
                        f"Worker '{canon_w}' does not list lane '{lane}' in its roles, so it will not pull this card "
                        "until its roles include it."
                    )
                if not self._worker_online(wrow, now):
                    warnings.append(f"Worker '{canon_w}' is offline; the card waits until it checks in.")
            else:
                canon_w = w_raw
                warnings.append(f"Worker '{w_raw}' has not registered with this board yet; the card waits until it does.")

        if canon_h and not canon_w:
            online = [
                r
                for r in conn.execute(
                    "SELECT * FROM workers WHERE lower(harness)=? AND paused=0", (canon_h.lower(),)
                ).fetchall()
                if self._worker_online(r, now)
            ]
            if not online:
                warnings.append(f"No '{canon_h}' worker is online right now; the card waits for the next one.")
            elif not any("*" in self._worker_lanes(r) or lane.lower() in self._worker_lanes(r) for r in online):
                warnings.append(
                    f"{len(online)} '{canon_h}' worker(s) online, but none lists lane '{lane}' in its roles."
                )
        return canon_h, canon_w, warnings

    @staticmethod
    def describe_assignment(assigned_harness: Optional[str], assigned_worker: Optional[str]) -> str:
        if assigned_worker:
            return f"worker '{assigned_worker}'"
        if assigned_harness:
            return f"any available '{assigned_harness}' agent"
        return "any agent in the lane"

    def assign_task(
        self,
        task_id: str,
        author: str,
        assigned_harness: Optional[str] = None,
        assigned_worker: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Retarget a ready or blocked card to an agent type, a worker, or back to anyone (both empty)."""
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                if row["status"] not in ("ready", "blocked"):
                    raise BoardError(
                        f"Task '{task_id}' is '{row['status']}'; only ready or blocked cards can be reassigned.",
                        409,
                    )
                canon_h, canon_w, warnings = self._resolve_assignment_conn(
                    conn, str(row["role"]), assigned_harness, assigned_worker
                )
                conn.execute(
                    "UPDATE tasks SET assigned_harness=?, assigned_worker=?, updated_at=? WHERE id=?",
                    (canon_h, canon_w, now, task_id),
                )
                target = self.describe_assignment(canon_h, canon_w)
                conn.execute(
                    "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (task_id, author or "human", f"[Assigned] to {target}", now),
                )
                self._log_event(
                    conn,
                    task_id,
                    "assigned",
                    {"author": author, "assigned_harness": canon_h, "assigned_worker": canon_w},
                )
                conn.execute("COMMIT")
                task_dict = self._enrich_tasks(
                    conn, [dict(conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone())], now=now
                )[0]
                return {"ok": True, "task": task_dict, "warnings": warnings}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Workers Fleet Registry & Pull-Based Config
    # ------------------------------------------------------------------
    @staticmethod
    def _active_token_entries(
        active_tokens: Optional[List[Dict[str, Any]]],
        now: int,
        window_sec: int = 86400,
    ) -> List[Dict[str, Any]]:
        """Project recently used non-advisor agent tokens (MCP / CLI) as active coverage."""
        out: List[Dict[str, Any]] = []
        for tok in active_tokens or []:
            if tok.get("advisor"):
                continue
            lu = tok.get("last_used_at")
            if lu is None or (now - int(lu)) > window_sec:
                continue
            h = str(tok.get("harness") or "").strip().lower()
            if h in ("", "web-ui", "cli", "generic"):
                continue
            roles = [str(r).strip().lower() for r in (tok.get("roles") or []) if str(r).strip()]
            if not roles:
                continue
            ident_id = str(tok.get("label") or tok.get("prefix") or "").strip()
            if not ident_id:
                continue
            out.append({
                "id": ident_id,
                "harness": h,
                "lanes": roles,
                "online": True,
                "paused": False,
            })
        return out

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
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        worker_id = (worker_id or "").strip()
        if not worker_id:
            raise BoardError("worker_id is required.")
        atype = agent_type if agent_type in ("cli", "gui", "cloud") else "cli"
        meta_str: Optional[str] = None
        if meta is not None:
            if not isinstance(meta, dict):
                raise BoardError("Worker meta must be a JSON object.")
            meta_str = json.dumps(meta)
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                eff_h = (harness or "").strip()
                h_row = (
                    conn.execute(
                        "SELECT id, agent_type, adapter, default_cmd FROM harnesses WHERE lower(id)=?",
                        (eff_h.lower(),),
                    ).fetchone()
                    if eff_h
                    else None
                )
                adapter_name = "custom"
                default_cmd_val = ""
                if h_row:
                    harness = str(h_row["id"])
                    if atype == "cli" and h_row["agent_type"] in ("cli", "gui", "cloud"):
                        atype = str(h_row["agent_type"])
                    adapter_name = str(h_row["adapter"] or "custom")
                    default_cmd_val = str(h_row["default_cmd"] or "")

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
                    existing_meta = existing["meta_json"] if "meta_json" in existing.keys() else "{}"
                    new_meta_json = meta_str if meta_str is not None else (existing_meta or "{}")
                    conn.execute(
                        "UPDATE workers SET hostname=?, harness=?, agent_type=?, roles_json=?, fallbacks_json=?, status=?, "
                        "current_task_id=?, last_action=?, last_action_at=?, mem_avail_mb=?, version=?, last_seen_at=?, meta_json=? "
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
                            new_meta_json,
                            worker_id,
                        ),
                    )
                else:
                    conn.execute(
                        "INSERT INTO workers(id, hostname, harness, agent_type, roles_json, fallbacks_json, status, paused, "
                        "current_task_id, last_action, last_action_at, mem_avail_mb, version, started_at, last_seen_at, meta_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                            meta_str if meta_str is not None else "{}",
                        ),
                    )
                conn.execute("COMMIT")
                row = conn.execute("SELECT * FROM workers WHERE id=?", (worker_id,)).fetchone()
                out = self._format_worker(row, now)
                out["harness_adapter"] = adapter_name
                out["harness_default_cmd"] = default_cmd_val
                return out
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
        meta_raw = row["meta_json"] if "meta_json" in row.keys() else "{}"
        try:
            meta_obj = json.loads(meta_raw or "{}")
            if not isinstance(meta_obj, dict):
                meta_obj = {}
        except ValueError:
            meta_obj = {}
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
            "meta": meta_obj,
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

    def get_worker(self, worker_id: str) -> Optional[Dict[str, Any]]:
        wid = (worker_id or "").strip()
        if not wid:
            return None
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM workers WHERE id=?", (wid,)).fetchone()
                return self._format_worker(row, now) if row else None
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
                    enriched = self._enrich_tasks(conn, [dict(r) for r in rows], now=now)
                    return [
                        {
                            "id": t["id"],
                            "title": t["title"],
                            "status": t["status"],
                            "role": t["role"],
                            "worker_id": t["worker_id"],
                            "harness": t["harness"],
                            "tier": t["tier"],
                            "block_kind": t["block_kind"],
                            "block_reason": t["block_reason"],
                            "completed_at": t["completed_at"],
                            "last_activity_at": t["last_activity_at"],
                            "age_sec": t["age_sec"],
                            "in_status_sec": t["in_status_sec"],
                            "idle_sec": t["idle_sec"],
                            "days_idle": t["days_idle"],
                            "stale_level": t["stale_level"],
                            "comment_count": t["comment_count"],
                            "handoff_count": t["handoff_count"],
                            "latest_handoff_conclusion": t["latest_handoff_conclusion"],
                        }
                        for t in enriched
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

    # ------------------------------------------------------------------
    # Plan import (board/importer.py parses; this writes, in one transaction)
    # ------------------------------------------------------------------
    def import_plan(
        self,
        parsed: Dict[str, Any],
        created_by: str = "import",
        dry_run: bool = False,
        create_lanes: bool = True,
    ) -> Dict[str, Any]:
        """Write a parsed plan: new lanes, then one ready card per new key.

        A card whose ``import_key`` is already on the board, in any status, is
        skipped, so importing the same plan twice creates nothing the second time.
        The whole import is one transaction: it lands completely or not at all.
        ``dry_run`` reports what would happen and changes nothing.
        """
        now = int(time.time())
        created: List[Dict[str, Any]] = []
        skipped: List[Dict[str, Any]] = []
        lanes_created: List[str] = []
        warnings: List[str] = list(parsed.get("warnings") or [])
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                plan_lanes = parsed.get("lanes") or []
                missing = []
                lane_map: Dict[str, str] = {}
                for lane in plan_lanes:
                    resolved = self._resolve_lane_conn(conn, lane["name"])
                    exists = conn.execute("SELECT 1 FROM lanes WHERE lower(name)=?", (resolved.lower(),)).fetchone()
                    if exists:
                        lane_map[lane["name"]] = resolved
                    elif lane.get("cards"):
                        missing.append(lane)
                if missing and not create_lanes:
                    raise BoardError(
                        "These lanes are not defined: "
                        + ", ".join(m["name"] for m in missing)
                        + ". Define them first, or import without --no-create-lanes.",
                        400,
                    )
                for lane in missing:
                    slug = self._clean_slug(lane["name"], "lane name")
                    conn.execute(
                        "INSERT INTO lanes(name, display_name, description, aliases_json, color, default_tier, "
                        "default_prompt, min_mem_mb, created_at, updated_at) "
                        "VALUES (?, ?, ?, '[]', '', 'notify', '', 512, ?, ?)",
                        (slug, (lane.get("display_name") or slug)[:120], (lane.get("description") or "")[:500], now, now),
                    )
                    lane_map[lane["name"]] = slug
                    lanes_created.append(slug)

                for lane in plan_lanes:
                    target = lane_map.get(lane["name"])
                    if not target:
                        continue
                    lane_row = conn.execute("SELECT default_tier FROM lanes WHERE name=?", (target,)).fetchone()
                    lane_tier = str(lane_row["default_tier"] or "notify") if lane_row else "notify"
                    for c in lane.get("cards") or []:
                        key = str(c["key"])
                        prior = conn.execute(
                            "SELECT id, status FROM tasks WHERE import_key=?", (key,)
                        ).fetchone()
                        if prior:
                            skipped.append(
                                {"title": c["title"], "lane": target, "task_id": prior["id"],
                                 "reason": f"already imported ({prior['status']})"}
                            )
                            continue
                        tier = (c.get("tier") or lane_tier).lower()
                        if tier not in VALID_TIERS:
                            tier = "notify"
                        priority = c.get("priority")
                        priority = 1 if priority is None else max(0, min(5, int(priority)))
                        canon_h = None
                        if c.get("agent_type"):
                            try:
                                canon_h, _w, a_warn = self._resolve_assignment_conn(conn, target, c["agent_type"], "")
                                warnings.extend(f"'{c['title']}': {w}" for w in a_warn)
                            except BoardError as exc:
                                warnings.append(f"'{c['title']}': {exc} The card is open to any agent in the lane.")
                                canon_h = None
                        task_id = "t_" + secrets.token_hex(5)
                        conn.execute(
                            "INSERT INTO tasks(id, title, body, status, role, tier, priority, repo, acceptance, created_by, "
                            "assigned_harness, created_at, updated_at, status_changed_at, import_key) "
                            "VALUES (?, ?, ?, 'ready', ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?)",
                            (task_id, c["title"], c.get("body") or "", target, tier, priority, c.get("acceptance") or "",
                             created_by, canon_h, now, now, now, key),
                        )
                        self._log_event(
                            conn, task_id, "created",
                            {"role": target, "tier": tier, "priority": priority, "by": created_by,
                             "assigned_harness": canon_h, "import_key": key, "plan": parsed.get("plan")},
                        )
                        created.append({"id": task_id, "title": c["title"], "lane": target, "tier": tier,
                                        "priority": priority, "assigned_harness": canon_h})
                if dry_run:
                    conn.execute("ROLLBACK")
                else:
                    conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return {
            "plan": parsed.get("plan"),
            "dry_run": bool(dry_run),
            "created": created,
            "skipped": skipped,
            "lanes_created": lanes_created,
            "warnings": warnings,
        }

    # ------------------------------------------------------------------
    # Today: the few things only a person can move, ranked (board/today.py)
    # ------------------------------------------------------------------
    def today(
        self,
        allowed_roles: Optional[List[str]] = None,
        now: Optional[int] = None,
        visible: int = today_mod.VISIBLE,
        active_tokens: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Read each source on its own and rank them with ``board.today.build``.

        A source that fails to read becomes ``{"error": ...}``, which Today shows as
        a "could not tell" item instead of a short list that looks complete.
        """
        now_ts = int(time.time()) if now is None else int(now)
        role_clause = ""
        role_params: List[Any] = []
        scoped_out = False
        if allowed_roles is not None and "*" not in allowed_roles:
            if not allowed_roles:
                scoped_out = True
            else:
                role_clause = f" AND role IN ({','.join('?' for _ in allowed_roles)})"
                role_params = list(allowed_roles)

        snapshots: Dict[str, Any] = {}
        with self._lock:
            conn = self._connect()
            try:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    self._sweep_expired_leases(conn)
                    self._sweep_auto_archive(conn)
                    conn.execute("COMMIT")
                except sqlite3.Error:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")

                try:
                    if scoped_out:
                        snapshots["cards"] = []
                    else:
                        rows = conn.execute(
                            "SELECT * FROM tasks WHERE status IN ('ready', 'review', 'blocked')"
                            f"{role_clause} ORDER BY priority DESC, created_at ASC LIMIT 1000",
                            role_params,
                        ).fetchall()
                        snapshots["cards"] = self._enrich_tasks(conn, [dict(r) for r in rows], now=now_ts)
                except (sqlite3.Error, ValueError, TypeError) as exc:
                    snapshots["cards"] = {"error": str(exc)}

                try:
                    workers_snap = [
                        {
                            "id": str(w["id"]),
                            "harness": str(w["harness"] or ""),
                            "lanes": self._worker_lanes(w),
                            "online": self._worker_online(w, now_ts),
                            "paused": bool(w["paused"]),
                        }
                        for w in conn.execute("SELECT * FROM workers").fetchall()
                    ]
                    online_ids = {w["id"].lower() for w in workers_snap if w.get("online")}
                    for tok_entry in self._active_token_entries(active_tokens, now_ts):
                        if tok_entry["id"].lower() not in online_ids:
                            workers_snap.append(tok_entry)
                    snapshots["workers"] = workers_snap
                except (sqlite3.Error, ValueError, TypeError) as exc:
                    snapshots["workers"] = {"error": str(exc)}

                try:
                    snapshots["claims"] = [
                        {"worker_id": r["worker_id"], "harness": r["harness"], "role": r["role"]}
                        for r in conn.execute(
                            "SELECT r.worker_id, r.harness, t.role FROM runs r JOIN tasks t ON t.id = r.task_id "
                            "WHERE r.started_at >= ?",
                            (now_ts - today_mod.COVER_WINDOW_SEC,),
                        ).fetchall()
                    ]
                except (sqlite3.Error, ValueError, TypeError) as exc:
                    snapshots["claims"] = {"error": str(exc)}

                try:
                    snapshots["health"] = [dict(r) for r in conn.execute("SELECT * FROM health_checks ORDER BY name").fetchall()]
                except (sqlite3.Error, ValueError, TypeError) as exc:
                    snapshots["health"] = {"error": str(exc)}
            finally:
                conn.close()
        return today_mod.build(snapshots, now=now_ts, visible=visible)

    def record_health_check(
        self,
        name: str,
        ok: bool,
        detail: str = "",
        label: str = "",
        max_age_sec: int = 0,
        now: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Record the latest result of a board check (backup, restore drill)."""
        key = self._clean_slug(name, "check name")
        now_ts = int(time.time()) if now is None else int(now)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                prev = conn.execute("SELECT last_ok_at FROM health_checks WHERE name=?", (key,)).fetchone()
                last_ok = now_ts if ok else (prev["last_ok_at"] if prev else None)
                conn.execute(
                    "INSERT INTO health_checks(name, label, ok, detail, max_age_sec, checked_at, last_ok_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(name) DO UPDATE SET label=excluded.label, ok=excluded.ok, detail=excluded.detail, "
                    "max_age_sec=excluded.max_age_sec, checked_at=excluded.checked_at, last_ok_at=excluded.last_ok_at",
                    (key, label or key, 1 if ok else 0, (detail or "")[:1000], max(0, int(max_age_sec)), now_ts, last_ok),
                )
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        return {"name": key, "ok": bool(ok), "detail": detail, "checked_at": now_ts, "last_ok_at": last_ok}

    def list_health_checks(self) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                return [dict(r) for r in conn.execute("SELECT * FROM health_checks ORDER BY name").fetchall()]
            finally:
                conn.close()

    def sweep_stale_tasks(
        self,
        stale_days: int = 10,
        apply: bool = False,
        author: str = "maintenance",
    ) -> Dict[str, Any]:
        """Identify (or expire to blocked/stale) untouched non-pinned ready tasks older than stale_days."""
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
                      AND lower(t.title) NOT LIKE '[pinned]%'
                      AND NOT EXISTS (SELECT 1 FROM comments c WHERE c.task_id = t.id AND c.created_at >= ?)
                      AND NOT EXISTS (SELECT 1 FROM events e WHERE e.task_id = t.id AND e.kind != 'stale_alert' AND e.created_at >= ?)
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
                        "UPDATE tasks SET status='blocked', block_kind='stale', block_reason=?, "
                        "updated_at=?, status_changed_at=? WHERE id=?",
                        (reason, now, now, t["id"]),
                    )
                    conn.execute(
                        "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                        (t["id"], author, f"[stale-sweep] {reason}. Requeue if still needed.", now),
                    )
                    self._log_event(conn, t["id"], "stale_expired", {"stale_days": days, "author": author})
                conn.execute("COMMIT")
                for t in targets:
                    emit_event("task.blocked", {"task_id": t["id"], "title": t["title"], "role": t["role"], "kind": "stale", "reason": reason})
                    emit_event("task.stale", {"task_id": t["id"], "title": t["title"], "role": t["role"], "status": "blocked", "stale_level": "danger", "days_idle": days, "reason": reason})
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
                if row["tier"] in SIGNOFF_TIERS and not is_admin and not row["approved_by"]:
                    raise BoardError(
                        f"Only an admin can archive an unapproved {row['tier']}-tier task "
                        "(it still needs its sign-off to reach done).",
                        403,
                    )
                conn.execute(
                    "UPDATE tasks SET status='archived', archived_at=?, completed_at=COALESCE(completed_at, ?), "
                    "lease_expires_at=NULL, updated_at=?, status_changed_at=? WHERE id=?",
                    (now, now, now, now, task_id),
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
                if target == "done" and row["tier"] in SIGNOFF_TIERS and not row["approved_by"]:
                    raise BoardError(
                        f"An unapproved {row['tier']}-tier card cannot be restored as 'done'. "
                        "Reopen it to 'ready' and get its sign-off (a human approval, or a second agent's review).",
                        403,
                    )
                if target == "done":
                    conn.execute(
                        "UPDATE tasks SET status='done', archived_at=NULL, updated_at=?, status_changed_at=? WHERE id=?",
                        (now, now, task_id),
                    )
                else:
                    conn.execute(
                        "UPDATE tasks SET status='ready', archived_at=NULL, completed_at=NULL, "
                        "block_kind=NULL, block_reason=NULL, lease_expires_at=NULL, updated_at=?, status_changed_at=? WHERE id=?",
                        (now, now, task_id),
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
                        "UPDATE tasks SET status='archived', archived_at=?, updated_at=?, status_changed_at=? WHERE id=?",
                        (now, now, now, t["id"]),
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

    # ------------------------------------------------------------------
    # UI-Managed Lanes / Roles & Harnesses / Adapters
    # ------------------------------------------------------------------
    @staticmethod
    def _format_lane(row: sqlite3.Row) -> Dict[str, Any]:
        try:
            aliases = json.loads(row["aliases_json"] or "[]")
            if not isinstance(aliases, list):
                aliases = []
        except ValueError:
            aliases = []
        return {
            "name": row["name"],
            "display_name": row["display_name"] or row["name"],
            "description": row["description"] or "",
            "aliases": [str(a) for a in aliases if str(a).strip()],
            "color": row["color"] or "",
            "default_tier": row["default_tier"] or "notify",
            "default_prompt": row["default_prompt"] or "",
            "min_mem_mb": int(row["min_mem_mb"] if row["min_mem_mb"] is not None else 512),
            "stale_warn_hours": row["stale_warn_hours"],
            "stale_expire_days": row["stale_expire_days"],
            "archive_days": row["archive_days"],
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    @staticmethod
    def _clean_slug(raw: str, field_name: str) -> str:
        val = (raw or "").strip().lower()
        if not val or not _SLUG_RE.match(val):
            raise BoardError(
                f"Invalid {field_name} '{raw}'. Use lowercase letters, digits, '.', '_' or '-' (1-64 chars).",
                400,
            )
        return val

    @staticmethod
    def _clean_aliases(raw_aliases: Any, own_name: str) -> List[str]:
        if raw_aliases is None:
            return []
        if isinstance(raw_aliases, str):
            items = [a.strip().lower() for a in raw_aliases.split(",") if a.strip()]
        elif isinstance(raw_aliases, list):
            items = [str(a).strip().lower() for a in raw_aliases if str(a).strip()]
        else:
            raise BoardError("aliases must be a list or comma-separated string.", 400)
        deduped: List[str] = []
        for a in items:
            if not _SLUG_RE.match(a):
                raise BoardError(f"Invalid alias '{a}'.", 400)
            if a != own_name and a not in deduped:
                deduped.append(a)
        return deduped

    def _check_lane_alias_conflicts(self, conn: sqlite3.Connection, lane_name: str, aliases: List[str]) -> None:
        wanted = set(aliases) | {lane_name}
        for r in conn.execute("SELECT name, aliases_json FROM lanes WHERE name != ?", (lane_name,)).fetchall():
            other_name = str(r["name"]).lower()
            if other_name in wanted:
                raise BoardError(f"Alias conflicts with existing lane '{other_name}'.", 409)
            try:
                other_aliases = {str(a).lower() for a in json.loads(r["aliases_json"] or "[]")}
            except ValueError:
                other_aliases = set()
            overlap = wanted & other_aliases
            if overlap:
                raise BoardError(
                    f"Lane/alias {sorted(overlap)[0]!r} already mapped to lane '{other_name}'.",
                    409,
                )

    def list_lanes(self, active_tokens: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        """Defined lanes, each with ``ready_cards`` and ``online_workers`` covering it.

        A lane with ready cards and zero online workers is work parked where nothing
        can pull it; ``uncovered`` flags exactly that.
        """
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM lanes ORDER BY CASE WHEN name='general' THEN 0 ELSE 1 END, name ASC").fetchall()
                ready_counts = {
                    str(r["role"]).lower(): int(r["n"])
                    for r in conn.execute("SELECT role, COUNT(*) AS n FROM tasks WHERE status='ready' GROUP BY role").fetchall()
                }
                online_rows = [
                    w
                    for w in conn.execute("SELECT * FROM workers WHERE paused=0").fetchall()
                    if self._worker_online(w, now)
                ]
                online_ids = {str(w["id"]).lower() for w in online_rows}
                online_entries = [
                    {
                        "id": str(w["id"]),
                        "lanes": wl,
                        "wildcard": "*" in wl,
                        "kind": "worker",
                    }
                    for w in online_rows
                    for wl in (self._worker_lanes(w),)
                ]
                for tok_entry in self._active_token_entries(active_tokens, now):
                    if tok_entry["id"].lower() not in online_ids:
                        lanes_set = tok_entry["lanes"]
                        online_entries.append(
                            {
                                "id": str(tok_entry["id"]),
                                "lanes": lanes_set,
                                "wildcard": "*" in lanes_set,
                                "kind": "token",
                            }
                        )
                out = []
                for r in rows:
                    lane = self._format_lane(r)
                    key = lane["name"].lower()
                    covering_workers = [
                        {"id": e["id"], "kind": e["kind"], "wildcard": e["wildcard"]}
                        for e in online_entries
                        if e["wildcard"] or key in e["lanes"]
                    ]
                    lane["ready_cards"] = ready_counts.get(key, 0)
                    lane["online_workers"] = len(covering_workers)
                    lane["covering_workers"] = covering_workers
                    lane["uncovered"] = lane["ready_cards"] > 0 and len(covering_workers) == 0
                    out.append(lane)
                return out
            finally:
                conn.close()

    def get_lane(self, name: str) -> Optional[Dict[str, Any]]:
        key = (name or "").strip().lower()
        if not key:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM lanes WHERE lower(name)=?", (key,)).fetchone()
                return self._format_lane(row) if row else None
            finally:
                conn.close()

    def create_lane(
        self,
        name: str,
        display_name: str = "",
        description: str = "",
        aliases: Any = None,
        color: str = "",
        default_tier: str = "notify",
        default_prompt: str = "",
        min_mem_mb: int = 512,
        stale_warn_hours: Optional[int] = None,
        stale_expire_days: Optional[int] = None,
        archive_days: Optional[int] = None,
    ) -> Dict[str, Any]:
        slug = self._clean_slug(name, "lane name")
        tier = (default_tier or "notify").strip().lower()
        if tier not in VALID_TIERS:
            raise BoardError(f"Invalid default_tier '{tier}'.", 400)
        clean_aliases = self._clean_aliases(aliases, slug)
        mem_mb = max(0, int(min_mem_mb if min_mem_mb is not None else 512))
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT 1 FROM lanes WHERE lower(name)=?", (slug,)).fetchone():
                    raise BoardError(f"Lane '{slug}' already exists.", 409)
                self._check_lane_alias_conflicts(conn, slug, clean_aliases)
                conn.execute(
                    "INSERT INTO lanes(name, display_name, description, aliases_json, color, default_tier, "
                    "default_prompt, min_mem_mb, stale_warn_hours, stale_expire_days, archive_days, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        slug,
                        (display_name or slug).strip(),
                        (description or "").strip(),
                        json.dumps(clean_aliases),
                        (color or "").strip(),
                        tier,
                        default_prompt or "",
                        mem_mb,
                        int(stale_warn_hours) if stale_warn_hours not in (None, "") else None,
                        int(stale_expire_days) if stale_expire_days not in (None, "") else None,
                        int(archive_days) if archive_days not in (None, "") else None,
                        now,
                        now,
                    ),
                )
                conn.execute("COMMIT")
                row = conn.execute("SELECT * FROM lanes WHERE name=?", (slug,)).fetchone()
                return self._format_lane(row)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def update_lane(self, name: str, **fields: Any) -> Dict[str, Any]:
        slug = (name or "").strip().lower()
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM lanes WHERE lower(name)=?", (slug,)).fetchone()
                if not row:
                    raise BoardError(f"Lane '{name}' not found.", 404)
                cur = self._format_lane(row)
                display_name = str(fields["display_name"]).strip() if "display_name" in fields and fields["display_name"] is not None else cur["display_name"]
                description = str(fields["description"]).strip() if "description" in fields and fields["description"] is not None else cur["description"]
                aliases = self._clean_aliases(fields["aliases"], cur["name"]) if "aliases" in fields else cur["aliases"]
                color = str(fields["color"]).strip() if "color" in fields and fields["color"] is not None else cur["color"]
                default_tier = str(fields["default_tier"]).strip().lower() if "default_tier" in fields and fields["default_tier"] is not None else cur["default_tier"]
                if default_tier not in VALID_TIERS:
                    raise BoardError(f"Invalid default_tier '{default_tier}'.", 400)
                default_prompt = str(fields["default_prompt"]) if "default_prompt" in fields and fields["default_prompt"] is not None else cur["default_prompt"]
                min_mem_mb = max(0, int(fields["min_mem_mb"])) if "min_mem_mb" in fields and fields["min_mem_mb"] not in (None, "") else cur["min_mem_mb"]
                stale_warn_hours = (
                    (int(fields["stale_warn_hours"]) if fields["stale_warn_hours"] not in (None, "") else None)
                    if "stale_warn_hours" in fields
                    else cur["stale_warn_hours"]
                )
                stale_expire_days = (
                    (int(fields["stale_expire_days"]) if fields["stale_expire_days"] not in (None, "") else None)
                    if "stale_expire_days" in fields
                    else cur["stale_expire_days"]
                )
                archive_days = (
                    (int(fields["archive_days"]) if fields["archive_days"] not in (None, "") else None)
                    if "archive_days" in fields
                    else cur["archive_days"]
                )
                self._check_lane_alias_conflicts(conn, cur["name"], aliases)
                conn.execute(
                    "UPDATE lanes SET display_name=?, description=?, aliases_json=?, color=?, default_tier=?, "
                    "default_prompt=?, min_mem_mb=?, stale_warn_hours=?, stale_expire_days=?, archive_days=?, updated_at=? "
                    "WHERE name=?",
                    (
                        display_name or cur["name"],
                        description,
                        json.dumps(aliases),
                        color,
                        default_tier,
                        default_prompt,
                        min_mem_mb,
                        stale_warn_hours,
                        stale_expire_days,
                        archive_days,
                        now,
                        cur["name"],
                    ),
                )
                conn.execute("COMMIT")
                updated = conn.execute("SELECT * FROM lanes WHERE name=?", (cur["name"],)).fetchone()
                return self._format_lane(updated)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def delete_lane(self, name: str) -> Dict[str, Any]:
        slug = (name or "").strip().lower()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute("DELETE FROM lanes WHERE lower(name)=?", (slug,))
                if cur.rowcount == 0:
                    raise BoardError(f"Lane '{name}' not found.", 404)
                conn.execute("COMMIT")
                return {"ok": True, "deleted": cur.rowcount, "name": slug}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    @staticmethod
    def _format_harness(row: sqlite3.Row) -> Dict[str, Any]:
        try:
            env_obj = json.loads(row["default_env_json"] or "{}")
            if not isinstance(env_obj, dict):
                env_obj = {}
        except ValueError:
            env_obj = {}
        return {
            "id": row["id"],
            "name": row["name"],
            "agent_type": row["agent_type"] or "cli",
            "adapter": row["adapter"] or "custom",
            "default_cmd": row["default_cmd"] or "",
            "description": row["description"] or "",
            "default_env": env_obj,
            "builtin": bool(row["builtin"]),
            "created_at": int(row["created_at"]),
            "updated_at": int(row["updated_at"]),
        }

    def resolve_harness(self, harness_id: str) -> Optional[Dict[str, Any]]:
        """Resolve an agent type / harness ID case-insensitively."""
        key = (harness_id or "").strip().lower()
        if not key:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM harnesses WHERE lower(id)=?", (key,)).fetchone()
                return self._format_harness(row) if row else None
            finally:
                conn.close()

    def list_harnesses(self, active_tokens: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    "SELECT * FROM harnesses ORDER BY "
                    "CASE agent_type WHEN 'cli' THEN 0 WHEN 'gui' THEN 1 ELSE 2 END ASC, "
                    "builtin DESC, name ASC"
                ).fetchall()
                now = int(time.time())
                online: Dict[str, int] = {}
                idle: Dict[str, int] = {}
                online_ids = set()
                for w in conn.execute("SELECT * FROM workers").fetchall():
                    if not self._worker_online(w, now) or w["paused"]:
                        continue
                    online_ids.add(str(w["id"]).lower())
                    key = str(w["harness"] or "").lower()
                    online[key] = online.get(key, 0) + 1
                    if (w["status"] or "idle") == "idle":
                        idle[key] = idle.get(key, 0) + 1
                for tok_entry in self._active_token_entries(active_tokens, now):
                    if tok_entry["id"].lower() in online_ids:
                        continue
                    key = tok_entry["harness"]
                    online[key] = online.get(key, 0) + 1
                    idle[key] = idle.get(key, 0) + 1
                waiting = {
                    str(r["h"]).lower(): int(r["n"])
                    for r in conn.execute(
                        "SELECT assigned_harness AS h, COUNT(*) AS n FROM tasks "
                        "WHERE status='ready' AND COALESCE(assigned_harness, '') != '' GROUP BY assigned_harness"
                    ).fetchall()
                }
                out = []
                for r in rows:
                    h = self._format_harness(r)
                    key = h["id"].lower()
                    h["online_workers"] = online.get(key, 0)
                    h["idle_workers"] = idle.get(key, 0)
                    h["waiting_cards"] = waiting.get(key, 0)
                    out.append(h)
                return out
            finally:
                conn.close()

    def create_harness(
        self,
        harness_id: str,
        name: str,
        agent_type: str = "cli",
        adapter: str = "custom",
        default_cmd: str = "",
        description: str = "",
        default_env: Optional[Dict[str, Any]] = None,
        builtin: bool = False,
    ) -> Dict[str, Any]:
        hid = self._clean_slug(harness_id, "harness id")
        clean_name = (name or "").strip()
        if not clean_name:
            raise BoardError("Harness name is required.", 400)
        atype = (agent_type or "cli").strip().lower()
        if atype not in VALID_AGENT_TYPES:
            raise BoardError(f"Invalid agent_type '{atype}'. Must be one of: cli, gui, cloud.", 400)
        env_dict = default_env if isinstance(default_env, dict) else {}
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if conn.execute("SELECT 1 FROM harnesses WHERE lower(id)=?", (hid,)).fetchone():
                    raise BoardError(f"Harness '{hid}' already exists.", 409)
                conn.execute(
                    "INSERT INTO harnesses(id, name, agent_type, adapter, default_cmd, description, default_env_json, builtin, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        hid,
                        clean_name,
                        atype,
                        (adapter or "custom").strip(),
                        (default_cmd or "").strip(),
                        (description or "").strip(),
                        json.dumps(env_dict),
                        1 if builtin else 0,
                        now,
                        now,
                    ),
                )
                conn.execute("COMMIT")
                row = conn.execute("SELECT * FROM harnesses WHERE id=?", (hid,)).fetchone()
                return self._format_harness(row)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def update_harness(self, harness_id: str, **fields: Any) -> Dict[str, Any]:
        hid = (harness_id or "").strip().lower()
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM harnesses WHERE lower(id)=?", (hid,)).fetchone()
                if not row:
                    raise BoardError(f"Harness '{harness_id}' not found.", 404)
                cur = self._format_harness(row)
                name = str(fields["name"]).strip() if "name" in fields and fields["name"] is not None else cur["name"]
                if not name:
                    raise BoardError("Harness name cannot be empty.", 400)
                atype = str(fields["agent_type"]).strip().lower() if "agent_type" in fields and fields["agent_type"] is not None else cur["agent_type"]
                if atype not in VALID_AGENT_TYPES:
                    raise BoardError(f"Invalid agent_type '{atype}'.", 400)
                adapter = str(fields["adapter"]).strip() if "adapter" in fields and fields["adapter"] is not None else cur["adapter"]
                default_cmd = str(fields["default_cmd"]).strip() if "default_cmd" in fields and fields["default_cmd"] is not None else cur["default_cmd"]
                description = str(fields["description"]).strip() if "description" in fields and fields["description"] is not None else cur["description"]
                if "default_env" in fields and fields["default_env"] is not None:
                    if not isinstance(fields["default_env"], dict):
                        raise BoardError("default_env must be a JSON object.", 400)
                    default_env = fields["default_env"]
                else:
                    default_env = cur["default_env"]
                conn.execute(
                    "UPDATE harnesses SET name=?, agent_type=?, adapter=?, default_cmd=?, description=?, "
                    "default_env_json=?, updated_at=? WHERE id=?",
                    (name, atype, adapter or "custom", default_cmd, description, json.dumps(default_env), now, cur["id"]),
                )
                conn.execute("COMMIT")
                updated = conn.execute("SELECT * FROM harnesses WHERE id=?", (cur["id"],)).fetchone()
                return self._format_harness(updated)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def delete_harness(self, harness_id: str) -> Dict[str, Any]:
        hid = (harness_id or "").strip().lower()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT id, builtin FROM harnesses WHERE lower(id)=?", (hid,)).fetchone()
                if not row:
                    raise BoardError(f"Harness '{harness_id}' not found.", 404)
                if row["builtin"]:
                    raise BoardError(f"Cannot delete built-in harness '{row['id']}'.", 400)
                pending = conn.execute(
                    "SELECT COUNT(*) FROM tasks WHERE lower(assigned_harness)=? AND status IN ('ready', 'blocked')",
                    (hid,),
                ).fetchone()[0]
                if pending:
                    raise BoardError(
                        f"{pending} open card(s) are assigned to agent type '{row['id']}'. "
                        "Reassign them before deleting it.",
                        409,
                    )
                cur = conn.execute("DELETE FROM harnesses WHERE id=?", (row["id"],))
                conn.execute("COMMIT")
                return {"ok": True, "deleted": cur.rowcount, "id": row["id"]}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
