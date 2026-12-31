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

import json, os, re, secrets, sqlite3, threading, time
from pathlib import Path
from typing import Any, Dict, List, Optional

from board import admin_cards as admin_cards_mod, collaboration as collab_mod, deliverables as deliverables_mod, hygiene_and_reroute as hr_mod, installs as installs_mod, profiles as profiles_mod, reliability as rel_mod, routing as routing_mod, schema_v19, sessions as sessions_mod, today as today_mod, worker_auth as worker_auth_mod
from board.catalog_store import CatalogStoreMixin
from board.initiatives import build_initiative_progress_conn, detect_secret_input_risk, is_in_initiative, redact_comment_conn
from board.install_routes import InstallsStoreMixin
from board.lead_policy import SIGNOFF_TIERS, TIER_RANK, VALID_TIERS, enforce_agent_admin_caps_conn, enforce_creation_policy_conn, resolve_create_tier_conn
from board.maintenance_store import MaintenanceStoreMixin
from board.migrations import run_migrations
from board.oauth_store import OAuthStoreMixin
from board.reviews_store import ReviewsStoreMixin
from board.security import record_audit_event
from board.swarms import enrich_subtasks_conn, list_subtasks_conn, normalize_model_tier, normalize_thinking_level, spawn_swarm_conn
from board.webhooks import emit_event, set_thread_db
from board.workers_store import WorkersStoreMixin
from board.workflows import enrich_dependencies_conn, find_newly_unblocked_conn, record_dead_end_conn, set_dependencies_conn, update_task_conn

SCHEMA_PATH = Path(__file__).resolve().parent / "schema.sql"
VALID_STATUSES = frozenset({"ready", "running", "review", "blocked", "done", "archived"})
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
VALID_BLOCK_KINDS = frozenset({"dependency", "needs_input", "capability", "transient", "stale", "exhausted", "auth_blocked"})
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


class BoardStore(CatalogStoreMixin, OAuthStoreMixin, ReviewsStoreMixin, WorkersStoreMixin, MaintenanceStoreMixin, profiles_mod.ProfilesStoreMixin, InstallsStoreMixin, admin_cards_mod.AdminCardsStoreMixin, rel_mod.ReliabilityStoreMixin):
    def __init__(self, db_path: Path | str | None = None, archive_days: Optional[int] = None, auto_unblock_on_comment: Optional[bool] = None):
        self.db_path = Path(db_path) if db_path else default_db_path()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.archive_days = default_archive_days() if archive_days is None else max(0, int(archive_days))
        self.auto_unblock_on_comment = auto_unblock_on_comment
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
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                schema_v19.ensure_v19_columns_and_tables(conn)
                conn.execute("COMMIT")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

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
            "SELECT id FROM tasks WHERE status='done' AND COALESCE(completed_at, created_at) < ? "
            "AND NOT (shipped_at IS NULL AND (COALESCE(next_human_action, '') != '' "
            "OR COALESCE(deliverables_json, '[]') LIKE '%\"kind\": \"pr\"%'))",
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

        enrich_dependencies_conn(conn, tasks)
        enriched = enrich_subtasks_conn(conn, tasks)
        sessions_mod.attach_latest_session_names_conn(conn, enriched)
        for t in enriched:
            bid = installs_mod.resolve_board_id(self)
            deliverables_mod.enrich_deliverables(t)
            profiles_mod.enrich_task_profile_fields(t)
            installs_mod.enrich_task_install_fields(t, board_id=bid)
            admin_cards_mod.enrich_task_admin_fields(t, board_id=bid)
            t["in_initiative"] = is_in_initiative(t)
        return enriched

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
        parent_id: Optional[str] = None,
        model_tier: str = "auto",
        thinking_level: str = "auto",
        branch_name: str = "", workspace: str = "", remote_ref: str = "",
        origin: str = "human", required_capabilities: Any = None, requires: Any = None, min_size: str = "",
        allow_metered: bool = False, max_cost_usd: Any = None,
        install_request: Any = None, install_requested_by: str = "", install_requested_origin: str = "",
        needs_admin: Any = False, admin_requested_by: str = "", admin_requested_origin: str = "",
        identity: Optional[Dict[str, Any]] = None, tier_explicit: bool = True, step_key: str = "",
    ) -> Dict[str, Any]:
        """Create a ready card across the 5-tier oversight ladder (silent, notify, pair, review, gate)."""
        title = hr_mod.strip_url_query_strings(title or "").strip()
        if not title:
            raise BoardError("Task title is required.")
        body, acceptance, repo = (hr_mod.strip_url_query_strings(x or "") for x in (body, acceptance, repo))
        raw_tier = (tier or "notify").strip().lower()
        if tier_explicit and raw_tier not in VALID_TIERS:
            raise BoardError(f"Invalid tier '{raw_tier}'. Must be one of: {', '.join(sorted(VALID_TIERS))}.")
        priority = max(0, min(5, int(priority)))
        role = (role or "general").strip()
        clean_mt, clean_tl = normalize_model_tier(model_tier), normalize_thinking_level(thinking_level)
        clean_parent_id = (parent_id or "").strip() or None
        clean_branch, clean_ws, clean_rr = (branch_name or "").strip(), (workspace or "").strip()[:64], (remote_ref or "").strip()[:256]
        clean_sk = (step_key or "").strip()[:64]
        is_human_caller = identity is None or str(origin or "human") == "human" or bool(identity.get("human"))
        now, task_id = int(time.time()), "t_" + secrets.token_hex(5)

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if clean_parent_id and not conn.execute("SELECT 1 FROM tasks WHERE id=?", (clean_parent_id,)).fetchone():
                    raise BoardError(f"Parent task '{clean_parent_id}' not found.", 404)
                resolved_role, alias_tf = hr_mod.resolve_lane_transform_conn(conn, role)
                tier = resolve_create_tier_conn(conn, resolved_role, raw_tier, is_human_caller=is_human_caller, tier_explicit=tier_explicit)
                warnings = self._check_lane_defined_conn(conn, resolved_role)
                canon_h, canon_w, assign_warnings = self._resolve_assignment_conn(
                    conn, resolved_role, assigned_harness or alias_tf.get("assigned_harness", ""), assigned_worker
                )
                warnings.extend(assign_warnings)
                canon_rt, rt_warnings = self._resolve_reviewer_type_conn(conn, resolved_role, tier, reviewer_type)
                warnings.extend(rt_warnings)
                inst = installs_mod.prepare_create_install_conn(
                    conn, install_request=install_request, assigned_worker=canon_w,
                    install_requested_by=install_requested_by, install_requested_origin=install_requested_origin, now=now,
                )
                if inst:
                    canon_w = inst["target_worker"]
                merged_req_caps = rel_mod.merge_card_requires(
                    requires, required_capabilities,
                    has_requires=(requires is not None), has_required_capabilities=(required_capabilities is not None),
                )
                p1 = profiles_mod.prepare_create_task_conn(
                    conn, task_id=task_id, role=resolved_role, parent_id=clean_parent_id, assigned_worker=canon_w,
                    origin=origin, required_capabilities=merged_req_caps, min_size=min_size,
                    allow_metered=allow_metered, max_cost_usd=max_cost_usd,
                )
                tier = enforce_creation_policy_conn(
                    conn, identity=identity, origin=p1["origin"], author=created_by, parent_id=clean_parent_id,
                    root_id=p1["root_id"], generation=p1["generation"], role=resolved_role, tier=tier,
                    assigned_worker=canon_w or "", assigned_harness=canon_h or "", allow_metered=bool(p1["allow_metered"]),
                    has_orthogonal_gate=bool(inst or needs_admin), now=now,
                )
                if tier != "pair":
                    canon_rt = ""
                enforce_agent_admin_caps_conn(
                    conn, actor=admin_requested_by or created_by, origin=admin_requested_origin or p1["origin"],
                    needs_admin=bool(needs_admin), now=now,
                )
                conn.execute(
                    "INSERT INTO tasks(id, parent_id, title, body, status, role, tier, priority, repo, branch_name, "
                    "acceptance, created_by, assigned_harness, assigned_worker, reviewer_type, model_tier, "
                    "thinking_level, workspace, remote_ref, origin, root_id, generation, required_capabilities_json, "
                    "min_size, allow_metered, max_cost_usd, step_key, created_at, updated_at, status_changed_at) "
                    "VALUES (?, ?, ?, ?, 'ready', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (task_id, clean_parent_id, title, body or "", resolved_role, tier, priority, repo or "",
                     clean_branch, acceptance or "", created_by, canon_h, canon_w, canon_rt or None, clean_mt,
                     clean_tl, clean_ws, clean_rr, p1["origin"], p1["root_id"], p1["generation"],
                     p1["required_capabilities_json"], p1["min_size"], p1["allow_metered"], p1["max_cost_usd"],
                     clean_sk, now, now, now),
                )
                ev_payload: Dict[str, Any] = {
                    "role": resolved_role, "tier": tier, "priority": priority, "by": created_by,
                    "assigned_harness": canon_h, "assigned_worker": canon_w, "reviewer_type": canon_rt,
                    "model_tier": clean_mt, "thinking_level": clean_tl,
                    "origin": p1["origin"], "root_id": p1["root_id"], "generation": p1["generation"],
                }
                if clean_ws:
                    ev_payload["workspace"] = clean_ws
                if clean_parent_id:
                    ev_payload["parent_id"] = clean_parent_id
                self._log_event(conn, task_id, "created", ev_payload)
                installs_mod.apply_create_install_conn(conn, task_id, inst, now)
                admin_cards_mod.apply_create_admin_conn(conn, task_id, needs_admin=needs_admin, admin_requested_by=admin_requested_by, admin_requested_origin=admin_requested_origin, now=now)
                if depends_on:
                    set_dependencies_conn(conn, task_id, depends_on)
                conn.execute("COMMIT")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                task_dict = self._enrich_tasks(conn, [dict(row)], now=now)[0]
                task_dict["warnings"] = warnings
                if tier == "gate" and not task_dict.get("approved_by"):
                    emit_event("task.gate_pending", {"task_id": task_id, "title": title, "role": resolved_role, "tier": "gate", "priority": priority, "created_by": created_by})
                return task_dict
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def spawn_swarm(self, **kwargs: Any) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                res = spawn_swarm_conn(self, conn, **kwargs)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        for ev in res.pop("gate_events", []):
            emit_event("task.gate_pending", ev)
        return res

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
        workspace: Optional[str] = None,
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
                    fam = [r.lower() for r in hr_mod.expand_role_family_conn(conn, [role])]
                    clauses.append(f"LOWER(role) IN ({','.join('?' for _ in fam)})")
                    params.extend(fam)
                ws_filter = (workspace or "").strip()
                if ws_filter:
                    clauses.append("LOWER(COALESCE(workspace, '')) = LOWER(?)")
                    params.append(ws_filter)
                if allowed_roles is not None and "*" not in allowed_roles:
                    if not allowed_roles:
                        return []
                    expanded_allowed = [r.lower() for r in hr_mod.expand_role_family_conn(conn, allowed_roles)]
                    clauses.append(f"LOWER(role) IN ({','.join('?' for _ in expanded_allowed)})")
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

    def get_task_detail(self, task_id: str, *, allowed_roles: Optional[List[str]] = None) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                task_dict = self._enrich_tasks(conn, [dict(row)])[0]
                q_workers = rel_mod.list_task_quarantined_workers_conn(conn, task_id)
                task_dict["quarantined_workers"] = [q["worker_id"] for q in q_workers]
                comments = [dict(r) for r in conn.execute("SELECT * FROM comments WHERE task_id=? ORDER BY id ASC", (task_id,)).fetchall()]
                runs = [dict(r) for r in conn.execute("SELECT * FROM runs WHERE task_id=? ORDER BY id DESC LIMIT 20", (task_id,)).fetchall()]
                handoffs = [dict(r) for r in conn.execute("SELECT * FROM handoffs WHERE task_id=? ORDER BY id DESC", (task_id,)).fetchall()]
                dead_ends = [dict(r) for r in conn.execute("SELECT * FROM dead_ends WHERE task_id=? ORDER BY id DESC", (task_id,)).fetchall()]
                expanded_roles = (
                    None if (allowed_roles is None or "*" in allowed_roles)
                    else hr_mod.expand_role_family_conn(conn, allowed_roles)
                )
                return {
                    "task": task_dict,
                    "comments": comments,
                    "runs": runs,
                    "handoffs": handoffs,
                    "dead_ends": dead_ends,
                    "quarantines": q_workers,
                    "subtasks": list_subtasks_conn(conn, task_id),
                    "initiative": build_initiative_progress_conn(conn, task_id, allowed_roles=expanded_roles),
                    "secret_input_warning": detect_secret_input_risk(task_dict),
                }
            finally:
                conn.close()

    def claim_next(
        self,
        roles: List[str],
        harness: str,
        worker_id: str = "",
        lease_sec: int = DEFAULT_LEASE_SEC,
        include_reviews: bool = False, principal: str = "",
        bound_worker_id: Optional[str] = None, supports_install_v1: bool = False,
        manual: bool = False, is_mcp: bool = False, session_name: str = "",
        token_allowed_roles: Optional[List[str]] = None, capabilities: Any = None,
    ) -> Optional[Dict[str, Any]]:
        """Atomically claim the highest-priority ready task (or pair review when include_reviews=True)."""
        role_order = [r.strip() for r in roles if r and r.strip()] or ["general"]
        now = int(time.time())
        lease_exp = now + max(60, min(7200, int(lease_sec)))
        claimer_harness = (harness or "").strip().lower()
        claimer_worker = (worker_id or harness or "").strip().lower()
        ready_guards = (
            "AND COALESCE(created_by, '') != 'setup-wizard' "
            "AND COALESCE(needs_input_locked, 0) = 0 "
            "AND (tier != 'gate' OR COALESCE(start_approved_by, approved_by) IS NOT NULL) "
            "AND (install_request_json IS NULL OR (install_approved_by IS NOT NULL AND install_approval_hash IS NOT NULL)) "
            "AND (COALESCE(needs_admin, 0) = 0 OR (admin_approval_state = 'approved' AND admin_approved_by IS NOT NULL AND admin_approval_hash IS NOT NULL)) "
            "AND (COALESCE(assigned_harness, '') = '' OR lower(assigned_harness) = ?) "
            "AND NOT EXISTS (SELECT 1 FROM tasks ch WHERE ch.parent_id=tasks.id AND ch.status NOT IN ('done','archived')) "
            "AND NOT EXISTS (SELECT 1 FROM task_dependencies d JOIN tasks up ON up.id=d.depends_on_id "
            "WHERE d.task_id=tasks.id AND NOT (up.status='done' OR (up.status='archived' AND up.completed_at IS NOT NULL))) "
        )
        filters = ready_guards + "AND (COALESCE(assigned_worker, '') = '' OR lower(assigned_worker) = ?) "
        order = (
            "ORDER BY priority DESC, "
            "CASE WHEN COALESCE(assigned_worker, '') != '' THEN 0 "
            "WHEN COALESCE(assigned_harness, '') != '' THEN 1 ELSE 2 END ASC, "
            "created_at ASC"
        )

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._sweep_expired_leases(conn)
                if claimer_worker and routing_mod.check_worker_claim_gate_conn(conn, claimer_worker, manual=manual, is_mcp=is_mcp, now=now):
                    conn.execute("COMMIT")
                    return None

                seen_lanes: set[str] = set()
                chosen = None
                review_pick = None
                eff_wid = worker_id or harness
                def _prefilter(raw_rows: List[sqlite3.Row], *, direct: bool, lane: str = "") -> List[sqlite3.Row]:
                    cand = routing_mod.filter_claimable_rows_conn(conn, raw_rows, eff_wid, is_mcp=is_mcp, now=now)
                    return rel_mod.filter_claimable_for_worker_conn(
                        conn, cand, eff_wid, is_direct_pin=direct, token_allowed_roles=token_allowed_roles,
                        bound_worker_id=bound_worker_id, principal=principal,
                    )

                with rel_mod.bind_inline_claim_capabilities(conn, eff_wid, capabilities):
                    if claimer_worker:
                        direct_sql = "SELECT * FROM tasks WHERE status='ready' AND lower(COALESCE(assigned_worker, '')) = ? " + ready_guards + "ORDER BY priority DESC, created_at ASC"
                        chosen = admin_cards_mod.pick_claimable_task_conn(
                            conn, _prefilter(conn.execute(direct_sql, (claimer_worker, claimer_harness)).fetchall(), direct=True), eff_wid,
                            is_direct_pin=True, bound_worker_id=bound_worker_id, supports_install_v1=supports_install_v1,
                            allowed_roles=role_order, board_id=installs_mod.resolve_board_id(self), now=now,
                        )
                    for rname in ([] if chosen else role_order):
                        canon_lane = "*" if rname == "*" else self._resolve_lane_conn(conn, rname)
                        if canon_lane.lower() in seen_lanes:
                            continue
                        seen_lanes.add(canon_lane.lower())
                        if rname == "*":
                            sql = "SELECT * FROM tasks WHERE status='ready' " + filters + order
                            q_params: tuple[Any, ...] = (claimer_harness, claimer_worker)
                        else:
                            fam = [m.lower() for m in hr_mod.expand_role_family_conn(conn, [rname])]
                            sql = f"SELECT * FROM tasks WHERE status='ready' AND LOWER(role) IN ({','.join('?' for _ in fam)}) " + filters + order
                            q_params = (*fam, claimer_harness, claimer_worker)
                        chosen = admin_cards_mod.pick_claimable_task_conn(
                            conn, _prefilter(conn.execute(sql, q_params).fetchall(), direct=False, lane=canon_lane), eff_wid,
                            is_direct_pin=False, claim_lane=canon_lane, bound_worker_id=bound_worker_id,
                            supports_install_v1=supports_install_v1, allowed_roles=role_order,
                            board_id=installs_mod.resolve_board_id(self), now=now,
                        )
                        if include_reviews:
                            review_pick = self._next_review_conn(
                                conn, canon_lane, claimer_worker, claimer_harness, principal, now,
                                token_allowed_roles=token_allowed_roles, worker_capabilities=capabilities,
                            )
                            if review_pick is not None and (chosen is None or review_pick["priority"] >= chosen["priority"]):
                                chosen = None
                                break
                            review_pick = None
                        if chosen:
                            break

                if review_pick is not None:
                    return self._claim_review_conn(conn, review_pick, worker_id or harness, harness, principal, lease_exp, now, session_name=session_name)

                if not chosen:
                    conn.execute("COMMIT")
                    return None

                tid = chosen["id"]
                eff_session = sessions_mod.resolve_claim_session_name(chosen, worker_id=worker_id or harness, session_name=session_name)
                conn.execute("UPDATE runs SET ended_at=?, outcome='superseded' WHERE task_id=? AND ended_at IS NULL", (now, tid))
                cur = conn.execute(
                    "INSERT INTO runs(task_id, worker_id, harness, started_at, heartbeat_at, session_name) VALUES (?, ?, ?, ?, ?, ?)",
                    (tid, worker_id or harness, harness, now, now, eff_session),
                )
                run_id = int(cur.lastrowid)
                conn.execute(
                    "UPDATE tasks SET status='running', harness=?, worker_id=?, started_at=?, heartbeat_at=?, "
                    "lease_expires_at=?, updated_at=?, status_changed_at=?, block_kind=NULL, block_reason=NULL, failure_class=NULL, "
                    "claim_principal=? WHERE id=?",
                    (harness, worker_id or harness, now, now, lease_exp, now, now, token_principal(principal) or None, tid),
                )
                self._log_event(conn, tid, "claimed", {"harness": harness, "worker_id": worker_id, "role": chosen["role"], "assigned_harness": chosen["assigned_harness"], "assigned_worker": chosen["assigned_worker"]}, run_id)
                admin_grant = admin_cards_mod.grant_and_record_admin_on_claim_conn(conn, chosen, worker_id=worker_id or harness, run_id=run_id, board_id=installs_mod.resolve_board_id(self), now=now)
                conn.execute("COMMIT")
                task_dict = self._enrich_tasks(conn, [dict(conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())], now=now)[0]
                collab_mod.attach_claim_context_conn(conn, task_dict, claim_kind="build")
                task_dict.update({"run_id": run_id, "claim_kind": "build", "session_name": eff_session, **admin_grant})
                return task_dict
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def _verify_run_ownership_conn(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        *,
        run_id: Optional[int],
        worker_id: str = "",
        allow_same_review_complete: bool = False,
        is_review_slot: bool = False,
    ) -> None:
        tid = str(row["id"])
        w_clean = (worker_id or "").strip().lower()
        if run_id is not None:
            rrow = conn.execute(
                "SELECT id, worker_id, ended_at, outcome, notes FROM runs WHERE id=? AND task_id=?",
                (int(run_id), tid),
            ).fetchone()
            if not rrow:
                raise BoardError(f"Run '{run_id}' does not exist for task '{tid}'.", 409)
            run_w = str(rrow["worker_id"] or "").strip().lower()
            if w_clean and run_w and w_clean != run_w:
                raise BoardError(f"Run '{run_id}' belongs to worker '{rrow['worker_id']}', not '{worker_id}'.", 409)
            if rrow["ended_at"] is not None:
                if allow_same_review_complete and row["status"] == "review" and rrow["outcome"] == "review":
                    latest_run = conn.execute("SELECT MAX(id) FROM runs WHERE task_id=?", (tid,)).fetchone()[0]
                    latest_ho = conn.execute(
                        "SELECT run_id FROM handoffs WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)
                    ).fetchone()
                    if (
                        row["status_changed_at"] == rrow["ended_at"]
                        and str(row["worker_id"] or "").strip().lower() == run_w
                        and int(latest_run or 0) == int(run_id)
                        and latest_ho is not None
                        and latest_ho["run_id"] is not None
                        and int(latest_ho["run_id"]) == int(run_id)
                    ):
                        return
                raise BoardError(
                    f"Stale run_id '{run_id}' for task '{tid}' (already ended: {rrow['outcome'] or 'closed'}).",
                    409,
                )
            run_is_review = str(rrow["notes"] or "").strip().lower() == "review"
            if is_review_slot or run_is_review:
                if not is_review_slot:
                    raise BoardError(
                        f"Run '{run_id}' is a review run and cannot perform this build action on task '{tid}'.", 409
                    )
                if not run_is_review:
                    raise BoardError(
                        f"Run '{run_id}' is a build run and does not hold the review slot on task '{tid}'.", 409
                    )
                holder = str(row["reviewer_worker"] or "").strip().lower()
                if row["status"] != "review" or row["tier"] != "pair" or not holder or holder != run_w:
                    raise BoardError(f"Run '{run_id}' no longer holds the review slot on task '{tid}'.", 409)
                active_rev = conn.execute(
                    "SELECT id FROM runs WHERE task_id=? AND ended_at IS NULL "
                    "AND lower(COALESCE(notes, ''))='review' ORDER BY id DESC LIMIT 1",
                    (tid,),
                ).fetchone()
                if not active_rev or int(active_rev["id"]) != int(run_id):
                    raise BoardError(f"Stale review run_id '{run_id}' for task '{tid}'.", 409)
            else:
                if row["status"] != "running":
                    raise BoardError(f"Task '{tid}' is '{row['status']}', not 'running' for run '{run_id}'.", 409)
                cur_w = str(row["worker_id"] or "").strip().lower()
                if cur_w != run_w:
                    raise BoardError(f"Task '{tid}' is held by '{row['worker_id']}', not run '{run_id}'.", 409)
                active_build = conn.execute(
                    "SELECT id FROM runs WHERE task_id=? AND ended_at IS NULL "
                    "AND lower(COALESCE(notes, ''))!='review' ORDER BY id DESC LIMIT 1",
                    (tid,),
                ).fetchone()
                if not active_build or int(active_build["id"]) != int(run_id):
                    raise BoardError(f"Stale run_id '{run_id}' for task '{tid}'.", 409)
        elif w_clean:
            if is_review_slot:
                holder = str(row["reviewer_worker"] or "").strip().lower()
                if row["status"] != "review" or row["tier"] != "pair" or not holder or holder != w_clean:
                    raise BoardError(f"Worker '{worker_id}' does not hold the review slot on task '{tid}'.", 409)
            else:
                valid_status = row["status"] == "running" or (allow_same_review_complete and row["status"] == "review")
                cur_w = str(row["worker_id"] or "").strip().lower()
                if not valid_status or not cur_w or cur_w != w_clean:
                    raise BoardError(
                        f"Task '{tid}' is not held by worker '{worker_id}' "
                        f"(status='{row['status']}', holder='{row['worker_id'] or ''}').",
                        409,
                    )

    def heartbeat_task(
        self, task_id: str, run_id: Optional[int] = None, lease_sec: int = DEFAULT_LEASE_SEC,
        *, worker_id: str = "", session_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        now = int(time.time())
        lease_exp = now + max(60, min(7200, int(lease_sec)))
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._sweep_expired_leases(conn)
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                is_review_slot = bool(row["status"] == "review" and row["tier"] == "pair" and (row["reviewer_worker"] or "").strip())
                self._verify_run_ownership_conn(conn, row, run_id=run_id, worker_id=worker_id, is_review_slot=is_review_slot)
                if is_review_slot:
                    conn.execute("UPDATE tasks SET review_lease_expires_at=?, updated_at=? WHERE id=?", (lease_exp, now, task_id))
                    eff_sn = sessions_mod.update_run_heartbeat_conn(conn, task_id, run_id, now, session_name=session_name)
                    conn.execute("COMMIT")
                    return {"ok": True, "task_id": task_id, "heartbeat_at": now, "lease_expires_at": lease_exp, "claim_kind": "review", **({"session_name": eff_sn} if eff_sn else {})}
                if row["status"] != "running":
                    raise BoardError(f"Task '{task_id}' is '{row['status']}', not 'running'.", 409)
                conn.execute("UPDATE tasks SET heartbeat_at=?, lease_expires_at=?, updated_at=? WHERE id=?", (now, lease_exp, now, task_id))
                eff_sn = sessions_mod.update_run_heartbeat_conn(conn, task_id, run_id, now, session_name=session_name)
                conn.execute("COMMIT")
                return {"ok": True, "task_id": task_id, "heartbeat_at": now, "lease_expires_at": lease_exp, **({"session_name": eff_sn} if eff_sn else {})}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def get_run(self, run_id: int) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try: return sessions_mod.get_run_conn(conn, run_id)
            finally: conn.close()

    def list_task_runs(self, task_id: str, limit: int = 20) -> List[Dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try: return sessions_mod.list_task_runs_conn(conn, task_id, limit=limit)
            finally: conn.close()

    def update_run_session_name(self, task_id: str, run_id: int, session_name: str, *, worker_id: str = "", is_admin: bool = False) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                res = sessions_mod.update_run_session_name_conn(conn, self, task_id, run_id, session_name, worker_id=worker_id, is_admin=is_admin)
                conn.execute("COMMIT")
                return res
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def add_comment(
        self, task_id: str, author: str, body: str, *,
        is_human_comment: bool = False, auto_unblock_on_comment: Optional[bool] = None,
    ) -> Dict[str, Any]:
        body = hr_mod.strip_url_query_strings(body or "").strip()
        if not body:
            raise BoardError("Comment body is required.")
        now = int(time.time())
        auto_en = rel_mod.auto_unblock_on_comment_enabled(auto_unblock_on_comment, store=self)
        unblock_ev = None
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                cur = conn.execute(
                    "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (task_id, author or "agent", body, now),
                )
                conn.execute("UPDATE tasks SET updated_at=? WHERE id=?", (now, task_id))
                self._log_event(conn, task_id, "commented", {"author": author})
                unblocked, unblock_ev = rel_mod.maybe_auto_unblock_on_comment_conn(
                    self, conn, row, author=author or "human",
                    is_human_comment=is_human_comment, auto_unblock_enabled=auto_en, now=now,
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        if unblock_ev is not None:
            emit_event(unblock_ev[0], unblock_ev[1])
        out: Dict[str, Any] = {"id": int(cur.lastrowid), "task_id": task_id, "author": author, "body": body, "created_at": now}
        if unblocked:
            out.update({"unblocked": True, "task_status": "ready"})
        return out

    def redact_comment(
        self,
        task_id: str,
        comment_id: int,
        *,
        actor: str,
        reason: str = "",
        client_ip: str = "",
    ) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                res = redact_comment_conn(self, conn, task_id, comment_id, actor=actor, reason=reason)
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        if not res.get("already_redacted"):
            record_audit_event(
                self,
                action="comment.redacted",
                actor=actor,
                target=f"{task_id}#comment:{int(comment_id)}",
                client_ip=client_ip,
                detail={"task_id": task_id, "comment_id": int(comment_id), "scrubbed_events": res["scrubbed_events"]},
            )
        return res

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
        deliverables: Any = None,
        next_human_action: str = "",
        evidence: Any = None,
        *,
        worker_id: str = "",
    ) -> Dict[str, Any]:
        """Submit findings and move the card to ``review``."""
        if not (observation or "").strip() or not (conclusion or "").strip():
            raise BoardError("Handoff requires both 'observation' and 'conclusion'.")
        norm = collab_mod.normalize_handoff_fields(
            observation=observation, conclusion=conclusion, logic_chain=logic_chain, caveats=caveats,
            verification_method=verification_method, artifacts=artifacts, next_human_action=next_human_action, evidence=evidence,
        )
        observation, conclusion = norm["observation"], norm["conclusion"]
        logic_chain, caveats, verification_method, artifacts, next_human_action = (
            norm["logic_chain"], norm["caveats"], norm["verification_method"], norm["artifacts"], norm["next_human_action"],
        )
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if run_id is not None or worker_id:
                    self._sweep_expired_leases(conn)
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                if run_id is not None or worker_id:
                    self._verify_run_ownership_conn(conn, row, run_id=run_id, worker_id=worker_id)
                if row["tier"] == "pair" and str(row["repo"] or "").strip() and norm["evidence"].get("dirty"):
                    raise BoardError("Uncommitted changes in worktree. Commit your changes before handing off for pair review.", 409)
                cur = conn.execute(
                    "INSERT INTO handoffs(task_id, run_id, harness, author, observation, logic_chain, caveats, conclusion, "
                    "verification_method, artifacts, evidence_json, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (task_id, run_id, harness, author, observation, logic_chain, caveats, conclusion,
                     verification_method, artifacts, norm["evidence_json"], now),
                )
                merged_deliv = deliverables_mod.merge_deliverables(row["deliverables_json"], text=f"{artifacts}\n{conclusion}", explicit=deliverables)
                next_act = deliverables_mod.infer_next_human_action(next_human_action, merged_deliv, existing=str(row["next_human_action"] or ""))
                conn.execute(
                    "UPDATE tasks SET status='review', lease_expires_at=NULL, deliverables_json=?, "
                    "next_human_action=?, updated_at=?, status_changed_at=? WHERE id=?",
                    (json.dumps(merged_deliv), next_act, now, now, task_id),
                )
                collab_mod.record_task_output_conn(
                    conn, task_id, result_summary=norm["result_summary"],
                    verification_summary=norm["verification_summary"], branch_name=norm["branch_name"] or None,
                )
                if row["tier"] in ("gate", "review"):
                    conn.execute("UPDATE tasks SET approved_by=NULL, approved_at=NULL WHERE id=?", (task_id,))
                if row["tier"] == "pair":
                    conn.execute(
                        "UPDATE tasks SET builder_worker=?, builder_harness=?, builder_principal=?, "
                        "reviewer_worker=NULL, reviewer_harness=NULL, reviewer_principal=NULL, review_lease_expires_at=NULL WHERE id=?",
                        (row["worker_id"] or worker_id or author, row["harness"] or harness, token_principal(principal) or None, task_id),
                    )
                if run_id is not None:
                    conn.execute("UPDATE runs SET ended_at=?, outcome='review', notes=? WHERE id=? AND task_id=?", (now, conclusion[:4000], int(run_id), task_id))
                else:
                    conn.execute("UPDATE runs SET ended_at=?, outcome='superseded' WHERE task_id=? AND ended_at IS NULL", (now, task_id))
                self._log_event(conn, task_id, "handoff", {"author": author, "harness": harness}, run_id)
                conn.execute("COMMIT")
                emit_event("task.review", {"task_id": task_id, "title": row["title"], "role": row["role"], "author": author, "harness": harness})
                res_ho: Dict[str, Any] = {"ok": True, "handoff_id": int(cur.lastrowid), "task_id": task_id, "status": "review"}
                if row["tier"] == "pair":
                    res_ho["next"] = "A different agent must review this card and agree it is done."
                elif row["tier"] in ("review", "gate"):
                    res_ho["next"] = "Waiting for a human to review and approve the result."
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
        deliverables: Any = None,
        next_human_action: str = "",
        *,
        worker_id: str = "",
    ) -> Dict[str, Any]:
        """Mark a card done. Unapproved gate/review/pair cards are refused for every caller."""
        norm_c = collab_mod.normalize_complete_fields(evidence=evidence, next_human_action=next_human_action)
        evidence, next_human_action = norm_c["evidence"], norm_c["next_human_action"]
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if run_id is not None or worker_id:
                    self._sweep_expired_leases(conn)
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                if run_id is not None or worker_id:
                    self._verify_run_ownership_conn(
                        conn, row, run_id=run_id, worker_id=worker_id, allow_same_review_complete=True
                    )
                start_ok = row["start_approved_by"] if "start_approved_by" in row.keys() else None
                gate_ok = bool(row["approved_by"]) if row["status"] == "review" else bool(row["approved_by"] or start_ok)
                if row["tier"] == "gate" and not gate_ok:
                    raise BoardError(
                        "Gate-tier task needs a human approval before it can be completed. Submit a handoff for review instead.",
                        403,
                    )
                if row["tier"] == "review" and not row["approved_by"]:
                    raise BoardError(
                        "Review-tier task needs a human to review the result before completion. Submit a handoff instead.",
                        403,
                    )
                if row["tier"] == "pair" and not row["approved_by"]:
                    raise BoardError(
                        "Pair-tier task needs a second agent to agree it is done. Submit a handoff; a different agent then reviews it.",
                        403,
                    )
                merged_deliv = deliverables_mod.merge_deliverables(
                    row["deliverables_json"], text=evidence, explicit=deliverables
                )
                next_act = deliverables_mod.infer_next_human_action(
                    next_human_action, merged_deliv, existing=str(row["next_human_action"] or "")
                )
                needs_ship = bool(next_act) or deliverables_mod.has_pr_deliverable(merged_deliv)
                conn.execute(
                    "UPDATE tasks SET status='done', completed_at=?, lease_expires_at=NULL, "
                    "review_lease_expires_at=NULL, deliverables_json=?, next_human_action=?, "
                    "shipped_at=CASE WHEN ? THEN NULL ELSE shipped_at END, "
                    "shipped_by=CASE WHEN ? THEN NULL ELSE shipped_by END, "
                    "updated_at=?, status_changed_at=? WHERE id=?",
                    (now, json.dumps(merged_deliv), next_act, int(needs_ship), int(needs_ship), now, now, task_id),
                )
                collab_mod.record_task_output_conn(conn, task_id, result_summary=norm_c["result_summary"])
                if evidence:
                    conn.execute(
                        "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                        (task_id, author or "agent", f"[Completed] {evidence}", now),
                    )
                if run_id is not None:
                    conn.execute(
                        "UPDATE runs SET ended_at=COALESCE(ended_at, ?), outcome='completed', notes=? WHERE id=? AND task_id=?",
                        (now, evidence[:4000], int(run_id), task_id),
                    )
                else:
                    conn.execute(
                        "UPDATE runs SET ended_at=?, outcome='superseded' WHERE task_id=? AND ended_at IS NULL",
                        (now, task_id),
                    )
                self._log_event(conn, task_id, "completed", {"author": author, "evidence": evidence[:200]}, run_id)
                newly_unblocked = find_newly_unblocked_conn(conn, task_id)
                conn.execute("COMMIT")
                emit_event("task.done", {"task_id": task_id, "title": row["title"], "role": row["role"], "author": author})
                for u in newly_unblocked:
                    emit_event("task.unblocked", {"task_id": u["id"], "unblocked_by": task_id, "role": u["role"], "title": u["title"]})
                return {
                    "ok": True, "task_id": task_id, "status": "done",
                    "unblocked": [u["id"] for u in newly_unblocked],
                    "deliverables": merged_deliv, "next_human_action": next_act,
                    "awaiting_ship": needs_ship,
                }
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def ship_task(self, task_id: str, actor: str, note: str = "") -> Dict[str, Any]:
        """Mark a completed card shipped/cleared so it leaves the Awaiting Ship queue."""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                res = deliverables_mod.mark_shipped_conn(
                    conn, task_id, actor=actor, note=note,
                    log_event_fn=self._log_event, error_cls=BoardError,
                )
                conn.execute("COMMIT")
                emit_event("task.shipped", {"task_id": task_id, "title": res["title"], "role": res["role"], "actor": res["shipped_by"]})
                return res
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def block_task(
        self, task_id: str, author: str, kind: str = "needs_input", reason: str = "",
        run_id: Optional[int] = None, *, worker_id: str = "", log_tail: str = "",
        failure_class: str = "", exit_code: Optional[int] = None,
    ) -> Dict[str, Any]:
        kind = (kind or "needs_input").strip().lower()
        if kind not in VALID_BLOCK_KINDS:
            raise BoardError(f"Invalid block kind '{kind}'. Must be one of: {', '.join(sorted(VALID_BLOCK_KINDS))}.")
        eff_fc = worker_auth_mod.resolve_failure_class(failure_class, exit_code)
        reason_clean, comment_body, run_notes = hr_mod.prepare_block_texts(kind, reason, log_tail)
        now = int(time.time())
        auth_ev = None
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if run_id is not None or worker_id:
                    self._sweep_expired_leases(conn)
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                if run_id is not None or worker_id:
                    self._verify_run_ownership_conn(conn, row, run_id=run_id, worker_id=worker_id)
                lock_val = 1 if kind == "needs_input" else int(row["needs_input_locked"] or 0 if "needs_input_locked" in row.keys() else 0)
                conn.execute(
                    "UPDATE tasks SET status='blocked', block_kind=?, block_reason=?, failure_class=?, needs_input_locked=?, lease_expires_at=NULL, "
                    "reviewer_worker=NULL, reviewer_harness=NULL, reviewer_principal=NULL, review_lease_expires_at=NULL, "
                    "updated_at=?, status_changed_at=? WHERE id=?",
                    (kind, reason_clean, eff_fc or None, lock_val, now, now, task_id),
                )
                conn.execute("INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)", (task_id, author or "agent", comment_body, now))
                if run_id is not None:
                    conn.execute("UPDATE runs SET ended_at=?, outcome='blocked', notes=? WHERE id=? AND task_id=?", (now, run_notes, int(run_id), task_id))
                elif log_tail and str(log_tail).strip():
                    conn.execute("UPDATE runs SET ended_at=?, outcome='blocked', notes=? WHERE task_id=? AND ended_at IS NULL", (now, run_notes, task_id))
                else:
                    conn.execute("UPDATE runs SET ended_at=?, outcome='superseded' WHERE task_id=? AND ended_at IS NULL", (now, task_id))
                auth_ev = worker_auth_mod.maybe_mark_auth_required_conn(conn, row, eff_fc, worker_id=worker_id, reason=reason_clean, now=now)
                self._log_event(conn, task_id, "blocked", {"kind": kind, "reason": reason_clean[:200], "author": author, "failure_class": eff_fc or None}, run_id)
                conn.execute("COMMIT")
                emit_event("task.blocked", {"task_id": task_id, "title": row["title"], "role": row["role"], "author": author, "kind": kind, "reason": reason_clean, "failure_class": eff_fc or None})
                if auth_ev is not None:
                    emit_event(auth_ev[0], auth_ev[1])
                res = {"ok": True, "task_id": task_id, "status": "blocked", "block_kind": kind, "block_reason": reason_clean, "failure_class": eff_fc or None}
                if eff_fc == "auth_required":
                    res["worker_auth_state"] = "needs_signin"
                return res
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def reroute_task(
        self, task_id: str, run_id: Optional[int], target_role: str, reason: str,
        observation: str = "", *, author: str = "agent", worker_id: str = "", harness: str = "",
    ) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                res, ev = hr_mod.reroute_task_conn(
                    self, conn, task_id, run_id, target_role, reason, observation,
                    author=author, worker_id=worker_id, harness=harness,
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        if ev is not None:
            emit_event(ev[0], ev[1])
        return res

    def unblock_or_requeue(self, task_id: str, author: str, note: str = "") -> Dict[str, Any]:
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT title, role, status, tier FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                clear_exit_app = row["tier"] == "review" or (row["tier"] == "gate" and row["status"] == "review")
                conn.execute(
                    "UPDATE tasks SET status='ready', block_kind=NULL, block_reason=NULL, failure_class=NULL, needs_input_locked=0, lease_expires_at=NULL, "
                    "reviewer_worker=NULL, reviewer_harness=NULL, reviewer_principal=NULL, review_lease_expires_at=NULL, "
                    + ("approved_by=NULL, approved_at=NULL, " if clear_exit_app else "")
                    + "updated_at=?, status_changed_at=? WHERE id=?",
                    (now, now, task_id),
                )
                conn.execute(
                    "UPDATE runs SET ended_at=?, outcome='requeued' WHERE task_id=? AND ended_at IS NULL",
                    (now, task_id),
                )
                if note:
                    conn.execute(
                        "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                        (task_id, author or "admin", f"[Requeued] {note}", now),
                    )
                installs_mod.invalidate_install_approval_conn(conn, task_id, reason="requeued", now=now)
                admin_cards_mod.invalidate_admin_approval_conn(conn, task_id, reason="requeued", now=now)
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
                is_start_gate = row["status"] == "ready" and row["tier"] == "gate" and "start_approved_by" in row.keys()
                conn.execute(
                    "UPDATE tasks SET approved_by=?, approved_at=?, "
                    + ("start_approved_by=COALESCE(start_approved_by, ?), start_approved_at=COALESCE(start_approved_at, ?), " if is_start_gate else "")
                    + "status=?, completed_at=?, updated_at=?, status_changed_at=? WHERE id=?",
                    (approver, now, *((approver, now) if is_start_gate else ()), new_status, completed_at, now, status_changed_at, task_id),
                )
                if new_status == "done":
                    conn.execute(
                        "UPDATE runs SET ended_at=?, outcome='approved' WHERE task_id=? AND ended_at IS NULL",
                        (now, task_id),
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
        return routing_mod.worker_is_online(row, now, WORKER_OFFLINE_SEC)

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
                installs_mod.assert_install_pin_immutable(row, assigned_worker)
                canon_h, canon_w, warnings = self._resolve_assignment_conn(
                    conn, str(row["role"]), assigned_harness, assigned_worker
                )
                profiles_mod.assert_worker_assignment_allowed_conn(conn, canon_w, row)
                if canon_h != row["assigned_harness"] or canon_w != row["assigned_worker"]:
                    admin_cards_mod.invalidate_admin_approval_conn(conn, task_id, reason="reassigned", now=now)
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
        installs_mod.reject_install_request_in_payload(parsed, "importer")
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
                            "assigned_harness, root_id, created_at, updated_at, status_changed_at, import_key) "
                            "VALUES (?, ?, ?, 'ready', ?, ?, ?, '', ?, ?, ?, ?, ?, ?, ?, ?)",
                            (task_id, c["title"], c.get("body") or "", target, tier, priority, c.get("acceptance") or "",
                             created_by, canon_h, task_id, now, now, now, key),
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

    def list_workspaces(self, allowed_roles: Optional[List[str]] = None) -> List[Dict[str, Any]]:
        """Return sorted distinct non-empty workspaces with open and total task counts."""
        with self._lock:
            conn = self._connect()
            try:
                clauses = ["TRIM(COALESCE(workspace, '')) != ''"]
                params: List[Any] = []
                if allowed_roles is not None and "*" not in allowed_roles:
                    if not allowed_roles:
                        return []
                    expanded = hr_mod.expand_role_family_conn(conn, allowed_roles)
                    clauses.append(f"LOWER(role) IN ({','.join('?' for _ in expanded)})")
                    params.extend(r.lower() for r in expanded)
                sql = (
                    "SELECT MIN(TRIM(workspace)) AS name, "
                    "SUM(CASE WHEN status IN ('ready', 'running', 'review', 'blocked') THEN 1 ELSE 0 END) AS open_count, "
                    "COUNT(*) AS total_count FROM tasks WHERE " + " AND ".join(clauses) +
                    " GROUP BY LOWER(TRIM(workspace)) ORDER BY LOWER(TRIM(workspace)) ASC"
                )
                return [
                    {"name": str(r["name"]), "open_count": int(r["open_count"] or 0), "total_count": int(r["total_count"] or 0)}
                    for r in conn.execute(sql, params).fetchall()
                ]
            finally:
                conn.close()

    # ------------------------------------------------------------------
    # Today: the few things only a person can move, ranked (board/today.py)
    # ------------------------------------------------------------------
    def today(
        self,
        allowed_roles: Optional[List[str]] = None,
        now: Optional[int] = None,
        visible: int = today_mod.VISIBLE,
        active_tokens: Optional[List[Dict[str, Any]]] = None,
        workspace: str = "",
        identity: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Read each source on its own and rank them with ``board.today.build``.

        A source that fails to read becomes ``{"error": ...}``, which Today shows as
        a "could not tell" item instead of a short list that looks complete.
        """
        now_ts = int(time.time()) if now is None else int(now)
        ws_clean = (workspace or "").strip()
        role_clause = ""
        role_params: List[Any] = []
        scoped_out = False
        if allowed_roles is not None and "*" not in allowed_roles:
            if not allowed_roles:
                scoped_out = True
            else:
                role_clause = f" AND LOWER(role) IN ({','.join('?' for _ in allowed_roles)})"
                role_params = [str(r).strip().lower() for r in allowed_roles]
        if ws_clean:
            role_clause += " AND LOWER(COALESCE(workspace, '')) = LOWER(?)"
            role_params.append(ws_clean)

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
                            "SELECT * FROM tasks WHERE (status IN ('ready', 'review', 'blocked') "
                            "OR (status = 'done' AND shipped_at IS NULL AND ("
                            "COALESCE(next_human_action, '') != '' OR COALESCE(deliverables_json, '[]') != '[]')))"
                            f"{role_clause} ORDER BY priority DESC, created_at ASC LIMIT 1000",
                            role_params,
                        ).fetchall()
                        snapshots["cards"] = self._enrich_tasks(conn, [dict(r) for r in rows], now=now_ts)
                except (sqlite3.Error, ValueError, TypeError) as exc:
                    snapshots["cards"] = {"error": str(exc)}

                try:
                    qmap_today: Dict[str, int] = {}
                    if profiles_mod._has_table(conn, "worker_card_quarantine"):
                        for qr in conn.execute("SELECT lower(worker_id), COUNT(*) FROM worker_card_quarantine GROUP BY lower(worker_id)").fetchall():
                            qmap_today[str(qr[0])] = int(qr[1] or 0)
                    workers_snap = [
                        {
                            "id": str(w["id"]),
                            "harness": str(w["harness"] or ""),
                            "lanes": profiles_mod.effective_worker_lanes_conn(conn, w),
                            "online": self._worker_online(w, now_ts),
                            "paused": bool(w["paused"]) or not routing_mod.worker_is_covering_conn(conn, w, now_ts, WORKER_OFFLINE_SEC),
                            "pull_mode": (w["pull_mode"] or "auto") if "pull_mode" in w.keys() else "auto",
                            "next_look_at": w["next_look_at"] if "next_look_at" in w.keys() else None,
                            "defer_reason": (w["defer_reason"] or "") if "defer_reason" in w.keys() else "",
                            "degraded_reason": (w["degraded_reason"] or "") if "degraded_reason" in w.keys() else "",
                            "meta": routing_mod.parse_worker_meta(w),
                            "quarantined_count": qmap_today.get(str(w["id"]).lower(), 0),
                        }
                        for w in conn.execute("SELECT * FROM workers").fetchall()
                    ]
                    registered_ids = {w["id"].lower() for w in workers_snap}
                    for tok_entry in self._active_token_entries(active_tokens, now_ts):
                        if tok_entry["id"].lower() not in registered_ids:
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
                    snapshots["admin_n15"] = admin_cards_mod.evaluate_noc_n15_conn(conn, now=now_ts)
                except (sqlite3.Error, ValueError, TypeError) as exc:
                    snapshots["health"] = {"error": str(exc)}
            finally:
                conn.close()
        return today_mod.build(snapshots, now=now_ts, visible=visible, workspace=ws_clean, identity=identity, resolve_lane=self.resolve_lane)
