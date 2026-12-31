#!/usr/bin/env python3
"""board/maintenance_store.py — Health checks, stale sweep, and archive mixin (stdlib only)."""

from __future__ import annotations

import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from board.webhooks import emit_event

DEFAULT_STALE_DAYS = 10
DEFAULT_STALE_SWEEP_INTERVAL_SEC = 3600
STALE_DAYS_ENV = "AGENT_BOARD_STALE_DAYS"
STALE_SWEEP_INTERVAL_ENV = "AGENT_BOARD_STALE_SWEEP_INTERVAL_SEC"


def _parse_nonneg_int_env(env_name: str, default: int) -> int:
    raw = os.environ.get(env_name)
    if raw is None or raw.strip() == "":
        return default
    try:
        parsed = int(raw.strip())
    except ValueError:
        return default
    return parsed if parsed >= 0 else default


def default_stale_days() -> int:
    """Return configured stale expiry threshold in days (0 disables; invalid/negative -> 10)."""
    return _parse_nonneg_int_env(STALE_DAYS_ENV, DEFAULT_STALE_DAYS)


def default_stale_sweep_interval_sec() -> int:
    """Return minimum seconds between scheduled stale sweeps (0 runs every tick; invalid/negative -> 3600)."""
    return _parse_nonneg_int_env(STALE_SWEEP_INTERVAL_ENV, DEFAULT_STALE_SWEEP_INTERVAL_SEC)


class MaintenanceStoreMixin:
    """Mixin providing health checks, stale-task sweeping, and archival operations for BoardStore."""

    _last_stale_sweep_at: Optional[int] = None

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

    def _sweep_stale_tasks_locked(
        self,
        days: int,
        apply: bool,
        author: str,
        now_ts: int,
    ) -> Tuple[Dict[str, Any], List[Tuple[str, Dict[str, Any]]]]:
        """Execute stale-sweep query/update while caller holds ``self._lock``."""
        cutoff = now_ts - days * 86400
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            rows = conn.execute(
                """
                SELECT t.* FROM tasks t
                WHERE t.status = 'ready'
                  AND t.created_at < ?
                  AND lower(ltrim(t.title, ' ' || char(9, 10, 13))) NOT LIKE '[pinned]%'
                  AND NOT EXISTS (SELECT 1 FROM comments c WHERE c.task_id = t.id AND c.created_at >= ?)
                  AND NOT EXISTS (SELECT 1 FROM events e WHERE e.task_id = t.id AND e.kind != 'stale_alert' AND e.created_at >= ?)
                ORDER BY t.created_at ASC
                """,
                (cutoff, cutoff, cutoff),
            ).fetchall()
            targets = [{"id": r["id"], "title": r["title"], "role": r["role"], "created_at": r["created_at"]} for r in rows]
            if not apply:
                conn.execute("ROLLBACK")
                return (
                    {"dry_run": True, "stale_days": days, "count": len(targets), "expired_count": 0, "tasks": targets},
                    [],
                )
            if not targets:
                conn.execute("ROLLBACK")
                return (
                    {"dry_run": False, "stale_days": days, "count": 0, "expired_count": 0, "tasks": []},
                    [],
                )

            reason = f"Auto-expired after {days}d untouched in ready queue"
            comment_body = f"[stale-sweep] {reason}. Requeue if still needed."
            event_payload = json.dumps({"stale_days": days, "author": author})
            events_to_emit: List[Tuple[str, Dict[str, Any]]] = []
            for t in targets:
                conn.execute(
                    "UPDATE tasks SET status='blocked', block_kind='stale', block_reason=?, "
                    "updated_at=?, status_changed_at=? WHERE id=?",
                    (reason, now_ts, now_ts, t["id"]),
                )
                conn.execute(
                    "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (t["id"], author, comment_body, now_ts),
                )
                conn.execute(
                    "INSERT INTO events(task_id, run_id, kind, payload, created_at) VALUES (?, NULL, 'stale_expired', ?, ?)",
                    (t["id"], event_payload, now_ts),
                )
                events_to_emit.append(
                    ("task.blocked", {"task_id": t["id"], "title": t["title"], "role": t["role"], "kind": "stale", "reason": reason})
                )
                events_to_emit.append(
                    ("task.stale", {"task_id": t["id"], "title": t["title"], "role": t["role"], "status": "blocked", "stale_level": "danger", "days_idle": days, "reason": reason})
                )
            conn.execute("COMMIT")
            return (
                {"dry_run": False, "stale_days": days, "count": len(targets), "expired_count": len(targets), "tasks": targets},
                events_to_emit,
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def sweep_stale_tasks(
        self,
        stale_days: int = DEFAULT_STALE_DAYS,
        apply: bool = False,
        author: str = "maintenance",
        now: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Identify (or expire to blocked/stale) untouched non-pinned ready tasks older than stale_days (0 disables)."""
        days = int(stale_days)
        if days <= 0:
            return {"dry_run": not apply, "disabled": True, "stale_days": 0, "count": 0, "expired_count": 0, "tasks": []}
        now_ts = int(time.time()) if now is None else int(now)
        with self._lock:
            res, events_to_emit = self._sweep_stale_tasks_locked(days, bool(apply), author, now_ts)
        for ev_name, payload in events_to_emit:
            emit_event(ev_name, payload)
        return res

    def tick_stale_expiry(
        self,
        stale_days: Optional[int] = None,
        interval_sec: Optional[int] = None,
        author: str = "scheduler",
        now: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Run scheduled stale expiry at most once per ``interval_sec`` (0 runs every tick; ``stale_days=0`` disables)."""
        days = default_stale_days() if stale_days is None else max(0, int(stale_days))
        if days <= 0:
            return {"dry_run": False, "skipped": True, "disabled": True, "stale_days": 0, "count": 0, "expired_count": 0, "tasks": []}
        interval = default_stale_sweep_interval_sec() if interval_sec is None else max(0, int(interval_sec))
        now_ts = int(time.time()) if now is None else int(now)
        with self._lock:
            last = self._last_stale_sweep_at
            if interval > 0 and last is not None and 0 <= (now_ts - last) < interval:
                return {"dry_run": False, "skipped": True, "stale_days": days, "count": 0, "expired_count": 0, "tasks": []}
            res, events_to_emit = self._sweep_stale_tasks_locked(days, True, author, now_ts)
            self._last_stale_sweep_at = now_ts
        for ev_name, payload in events_to_emit:
            emit_event(ev_name, payload)
        return {**res, "skipped": False}

    def archive_task(
        self,
        task_id: str,
        author: str,
        reason: str = "",
        is_admin: bool = False,
    ) -> Dict[str, Any]:
        """Archive a task card (hides from default board view while preserving full history)."""
        from board.store import BoardError, SIGNOFF_TIERS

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
                comp_at = (row["completed_at"] or now) if row["status"] == "done" else row["completed_at"]
                conn.execute(
                    "UPDATE tasks SET status='archived', archived_at=?, completed_at=?, "
                    "lease_expires_at=NULL, updated_at=?, status_changed_at=? WHERE id=?",
                    (now, comp_at, now, now, task_id),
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
        from board.store import BoardError, SIGNOFF_TIERS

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
                    clear_lock = ", needs_input_locked=0" if "needs_input_locked" in set(row.keys()) else ""
                    conn.execute(
                        f"UPDATE tasks SET status='ready', archived_at=NULL, completed_at=NULL, "
                        f"block_kind=NULL, block_reason=NULL, failure_class=NULL, lease_expires_at=NULL{clear_lock}, "
                        f"updated_at=?, status_changed_at=? WHERE id=?",
                        (now, now, task_id),
                    )
                comment_body = f"[Unarchived -> {target}] {clean_note}" if clean_note else f"[Unarchived -> {target}]"
                conn.execute(
                    "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (task_id, author or "human", comment_body, now),
                )
                from board import admin_cards as admin_cards_mod, installs as installs_mod
                installs_mod.invalidate_install_approval_conn(conn, task_id, reason="unarchived", now=now)
                admin_cards_mod.invalidate_admin_approval_conn(conn, task_id, reason="unarchived", now=now)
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
