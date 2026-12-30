"""board/schedules.py — Native recurring routines engine (stdlib only).

Spawns task cards on a UTC cadence with anti-pileup (``skip_if_open``) so owners
can automate recurring business and development cycles directly inside agent-board.
"""

from __future__ import annotations

import calendar
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from board.webhooks import emit_event

_EVERY_RE = re.compile(r"^every:(\d+)([mh])$", re.IGNORECASE)
_DAILY_RE = re.compile(r"^daily@(\d{2}):(\d{2})$", re.IGNORECASE)
_WEEKDAYS_RE = re.compile(r"^weekdays@(\d{2}):(\d{2})$", re.IGNORECASE)
_WEEKLY_RE = re.compile(r"^weekly:(mon|tue|wed|thu|fri|sat|sun)@(\d{2}):(\d{2})$", re.IGNORECASE)
_MONTHLY_RE = re.compile(r"^monthly:(\d{1,2})@(\d{2}):(\d{2})$", re.IGNORECASE)

_WEEKDAY_MAP = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


def _validate_hhmm(hh: int, mm: int) -> None:
    from board.store import BoardError

    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise BoardError(f"Invalid time '{hh:02d}:{mm:02d}' in cadence (expected 00:00..23:59 UTC).", 400)


def compute_next_run(cadence: str, after_ts: Optional[int] = None) -> int:
    """Compute the next UTC Unix timestamp strictly after ``after_ts``."""
    from board.store import BoardError

    raw = (cadence or "").strip()
    base_ts = int(time.time() if after_ts is None else after_ts)
    dt = datetime.fromtimestamp(base_ts, tz=timezone.utc)

    m = _EVERY_RE.match(raw)
    if m:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        if unit == "m":
            if amount < 5:
                raise BoardError("Minimum 'every:<N>m' cadence interval is 5 minutes.", 400)
            return base_ts + amount * 60
        if amount < 1:
            raise BoardError("Minimum 'every:<N>h' cadence interval is 1 hour.", 400)
        return base_ts + amount * 3600

    m = _DAILY_RE.match(raw)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        _validate_hhmm(hh, mm)
        cand = dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand <= dt:
            cand += timedelta(days=1)
        return int(cand.timestamp())

    m = _WEEKDAYS_RE.match(raw)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        _validate_hhmm(hh, mm)
        cand = dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if cand <= dt:
            cand += timedelta(days=1)
        while cand.weekday() >= 5:
            cand += timedelta(days=1)
        return int(cand.timestamp())

    m = _WEEKLY_RE.match(raw)
    if m:
        target_wd = _WEEKDAY_MAP[m.group(1).lower()]
        hh, mm = int(m.group(2)), int(m.group(3))
        _validate_hhmm(hh, mm)
        cand = dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
        days_ahead = (target_wd - cand.weekday()) % 7
        cand += timedelta(days=days_ahead)
        if cand <= dt:
            cand += timedelta(days=7)
        return int(cand.timestamp())

    m = _MONTHLY_RE.match(raw)
    if m:
        day = int(m.group(1))
        hh, mm = int(m.group(2)), int(m.group(3))
        if not (1 <= day <= 28):
            raise BoardError("Monthly cadence day must be between 1 and 28.", 400)
        _validate_hhmm(hh, mm)
        year, month = dt.year, dt.month
        last_day = calendar.monthrange(year, month)[1]
        cand = datetime(year, month, min(day, last_day), hh, mm, tzinfo=timezone.utc)
        if cand <= dt:
            if month == 12:
                year, month = year + 1, 1
            else:
                month += 1
            cand = datetime(year, month, day, hh, mm, tzinfo=timezone.utc)
        return int(cand.timestamp())

    raise BoardError(
        f"Invalid cadence '{cadence}'. Use one of: every:<N>m (N>=5), every:<N>h, "
        "daily@HH:MM, weekdays@HH:MM, weekly:<mon..sun>@HH:MM, monthly:<1..28>@HH:MM (UTC).",
        400,
    )


def _has_col(conn: sqlite3.Connection, table: str, col: str) -> bool:
    return any(r[1] == col for r in conn.execute(f"PRAGMA table_info({table})").fetchall())


def _format_schedule(row: sqlite3.Row) -> Dict[str, Any]:
    keys = row.keys()
    return {
        "id": str(row["id"]),
        "name": str(row["name"]),
        "cadence": str(row["cadence"]),
        "role": str(row["role"]),
        "tier": str(row["tier"]),
        "priority": int(row["priority"]),
        "assigned_harness": row["assigned_harness"] or "",
        "assigned_worker": row["assigned_worker"] or "",
        "model_tier": str(row["model_tier"] or "auto") if "model_tier" in keys else "auto",
        "thinking_level": str(row["thinking_level"] or "auto") if "thinking_level" in keys else "auto",
        "repo": str(row["repo"] or ""),
        "workspace": str(row["workspace"] or "") if "workspace" in keys else "",
        "title_template": str(row["title_template"]),
        "body_template": str(row["body_template"] or ""),
        "acceptance": str(row["acceptance"] or ""),
        "skip_if_open": bool(row["skip_if_open"]),
        "enabled": bool(row["enabled"]),
        "last_run_at": int(row["last_run_at"]) if row["last_run_at"] is not None else None,
        "next_run_at": int(row["next_run_at"]),
        "last_task_id": row["last_task_id"] or None,
        "created_by": str(row["created_by"] or "human"),
        "created_at": int(row["created_at"]),
        "updated_at": int(row["updated_at"]),
    }


def _render_template(tmpl: str, ts: int) -> str:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return (
        str(tmpl or "")
        .replace("{date}", dt.strftime("%Y-%m-%d"))
        .replace("{iso_date}", dt.strftime("%Y-%m-%dT%H:%MZ"))
    )


class ScheduleManager:
    """Manages persistent recurring routines backed by the board SQLite store."""

    def __init__(self, store: Any) -> None:
        self.store = store

    def list_schedules(self) -> List[Dict[str, Any]]:
        with self.store._lock:
            conn = self.store._connect()
            try:
                rows = conn.execute("SELECT * FROM schedules ORDER BY enabled DESC, next_run_at ASC, name ASC").fetchall()
                return [_format_schedule(r) for r in rows]
            finally:
                conn.close()

    def get_schedule(self, schedule_id: str) -> Optional[Dict[str, Any]]:
        with self.store._lock:
            conn = self.store._connect()
            try:
                row = conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
                return _format_schedule(row) if row else None
            finally:
                conn.close()

    def create_schedule(
        self,
        *,
        name: str,
        cadence: str,
        title_template: str,
        body_template: str = "",
        role: str = "general",
        tier: str = "notify",
        priority: int = 1,
        assigned_harness: str = "",
        assigned_worker: str = "",
        model_tier: str = "auto",
        thinking_level: str = "auto",
        repo: str = "",
        workspace: str = "",
        acceptance: str = "",
        skip_if_open: bool = True,
        enabled: bool = True,
        created_by: str = "human",
        **_extra: Any,
    ) -> Dict[str, Any]:
        from board import installs as installs_mod
        from board.store import BoardError, VALID_TIERS
        from board.swarms import normalize_model_tier, normalize_thinking_level

        installs_mod.reject_install_request_in_payload(_extra, "schedules")
        name_clean = (name or "").strip()
        title_clean = (title_template or "").strip()
        if not name_clean:
            raise BoardError("Schedule name is required.", 400)
        if not title_clean:
            raise BoardError("title_template is required.", 400)
        tier_clean = (tier or "notify").strip().lower()
        if tier_clean not in VALID_TIERS:
            raise BoardError(f"Invalid tier '{tier}'.", 400)
        mt_clean = normalize_model_tier(model_tier)
        tl_clean = normalize_thinking_level(thinking_level)
        now = int(time.time())
        next_run = compute_next_run(cadence, now)
        sid = "sch_" + secrets.token_hex(5)
        prio = max(0, min(5, int(priority)))

        with self.store._lock:
            conn = self.store._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                canon_role = self.store._resolve_lane_conn(conn, (role or "general").strip())
                conn.execute(
                    """
                    INSERT INTO schedules(
                        id, name, cadence, role, tier, priority, assigned_harness, assigned_worker,
                        model_tier, thinking_level, repo, title_template, body_template, acceptance,
                        skip_if_open, enabled, last_run_at, next_run_at, last_task_id, created_by,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, NULL, ?, ?, ?)
                    """,
                    (
                        sid,
                        name_clean,
                        cadence.strip(),
                        canon_role,
                        tier_clean,
                        prio,
                        (assigned_harness or "").strip() or None,
                        (assigned_worker or "").strip() or None,
                        mt_clean,
                        tl_clean,
                        (repo or "").strip(),
                        title_clean,
                        body_template or "",
                        acceptance or "",
                        1 if skip_if_open else 0,
                        1 if enabled else 0,
                        next_run,
                        created_by or "human",
                        now,
                        now,
                    ),
                )
                ws_clean = (workspace or "").strip()[:64]
                if ws_clean and _has_col(conn, "schedules", "workspace"):
                    conn.execute("UPDATE schedules SET workspace=? WHERE id=?", (ws_clean, sid))
                conn.execute("COMMIT")
                row = conn.execute("SELECT * FROM schedules WHERE id=?", (sid,)).fetchone()
                return _format_schedule(row)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def update_schedule(self, schedule_id: str, **fields: Any) -> Dict[str, Any]:
        from board import installs as installs_mod
        from board.store import BoardError, VALID_TIERS
        from board.swarms import normalize_model_tier, normalize_thinking_level

        installs_mod.reject_install_request_in_payload(fields, "schedules")

        now = int(time.time())
        with self.store._lock:
            conn = self.store._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
                if not row:
                    raise BoardError(f"Schedule '{schedule_id}' not found.", 404)

                name = str(fields["name"]).strip() if fields.get("name") is not None else str(row["name"])
                if not name:
                    raise BoardError("Schedule name cannot be empty.", 400)
                cadence = str(fields["cadence"]).strip() if fields.get("cadence") is not None else str(row["cadence"])
                next_run = compute_next_run(cadence, now) if "cadence" in fields else int(row["next_run_at"])

                role = str(row["role"])
                if fields.get("role") is not None:
                    role = self.store._resolve_lane_conn(conn, str(fields["role"]).strip())

                tier = str(fields["tier"]).strip().lower() if fields.get("tier") is not None else str(row["tier"])
                if tier not in VALID_TIERS:
                    raise BoardError(f"Invalid tier '{tier}'.", 400)

                priority = max(0, min(5, int(fields["priority"]))) if fields.get("priority") is not None else int(row["priority"])
                title_t = str(fields["title_template"]).strip() if fields.get("title_template") is not None else str(row["title_template"])
                if not title_t:
                    raise BoardError("title_template cannot be empty.", 400)
                body_t = str(fields["body_template"]) if fields.get("body_template") is not None else str(row["body_template"] or "")
                acceptance = str(fields["acceptance"]) if fields.get("acceptance") is not None else str(row["acceptance"] or "")
                repo = str(fields["repo"]).strip() if fields.get("repo") is not None else str(row["repo"] or "")
                ah = (str(fields["assigned_harness"]).strip() or None) if "assigned_harness" in fields else row["assigned_harness"]
                aw = (str(fields["assigned_worker"]).strip() or None) if "assigned_worker" in fields else row["assigned_worker"]
                cur_mt = str(row["model_tier"] or "auto") if "model_tier" in row.keys() else "auto"
                cur_tl = str(row["thinking_level"] or "auto") if "thinking_level" in row.keys() else "auto"
                mt_val = normalize_model_tier(fields["model_tier"]) if fields.get("model_tier") is not None else cur_mt
                tl_val = normalize_thinking_level(fields["thinking_level"]) if fields.get("thinking_level") is not None else cur_tl
                skip_open = (1 if bool(fields["skip_if_open"]) else 0) if "skip_if_open" in fields else int(row["skip_if_open"])
                enabled = (1 if bool(fields["enabled"]) else 0) if "enabled" in fields else int(row["enabled"])
                if "enabled" in fields and enabled and next_run <= now:
                    next_run = compute_next_run(cadence, now)

                conn.execute(
                    """
                    UPDATE schedules SET name=?, cadence=?, role=?, tier=?, priority=?,
                        assigned_harness=?, assigned_worker=?, model_tier=?, thinking_level=?,
                        repo=?, title_template=?, body_template=?, acceptance=?, skip_if_open=?,
                        enabled=?, next_run_at=?, updated_at=? WHERE id=?
                    """,
                    (name, cadence, role, tier, priority, ah, aw, mt_val, tl_val, repo, title_t, body_t, acceptance, skip_open, enabled, next_run, now, schedule_id),
                )
                if "workspace" in fields and fields["workspace"] is not None and _has_col(conn, "schedules", "workspace"):
                    conn.execute("UPDATE schedules SET workspace=? WHERE id=?", (str(fields["workspace"]).strip()[:64], schedule_id))
                conn.execute("COMMIT")
                updated = conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
                return _format_schedule(updated)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def delete_schedule(self, schedule_id: str) -> Dict[str, Any]:
        with self.store._lock:
            conn = self.store._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute("DELETE FROM schedules WHERE id=?", (schedule_id,))
                conn.execute("COMMIT")
                return {"ok": True, "deleted": cur.rowcount}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def run_schedule_now(
        self,
        schedule_id: str,
        *,
        author: str = "human",
        force: bool = True,
        now: Optional[int] = None,
    ) -> Dict[str, Any]:
        from board.store import BoardError

        ts = int(time.time() if now is None else now)
        sched = self.get_schedule(schedule_id)
        if sched is None:
            raise BoardError(f"Schedule '{schedule_id}' not found.", 404)

        next_run = compute_next_run(sched["cadence"], ts)

        if not force and sched["skip_if_open"] and sched.get("last_task_id"):
            with self.store._lock:
                conn = self.store._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    t_row = conn.execute("SELECT status FROM tasks WHERE id=?", (sched["last_task_id"],)).fetchone()
                    if t_row and str(t_row["status"]) in ("ready", "running", "review", "blocked"):
                        conn.execute(
                            "UPDATE schedules SET next_run_at=?, updated_at=? WHERE id=?",
                            (next_run, ts, schedule_id),
                        )
                        conn.execute("COMMIT")
                        updated = conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
                        return {"schedule": _format_schedule(updated), "task": None, "skipped": True, "reason": "previous card still open"}
                    conn.execute("ROLLBACK")
                except Exception:
                    conn.execute("ROLLBACK")
                    raise
                finally:
                    conn.close()

        extra_kw = {"workspace": sched["workspace"]} if sched.get("workspace") else {}
        task = self.store.create_task(
            title=_render_template(sched["title_template"], ts),
            body=_render_template(sched["body_template"], ts),
            role=sched["role"],
            tier=sched["tier"],
            priority=sched["priority"],
            repo=sched["repo"],
            acceptance=sched["acceptance"],
            created_by=f"schedule:{sched['id']}",
            assigned_harness=sched["assigned_harness"],
            assigned_worker=sched["assigned_worker"],
            model_tier=sched.get("model_tier", "auto"),
            thinking_level=sched.get("thinking_level", "auto"),
            origin="orchestrator",
            **extra_kw,
        )

        with self.store._lock:
            conn = self.store._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "UPDATE schedules SET last_run_at=?, next_run_at=?, last_task_id=?, updated_at=? WHERE id=?",
                    (ts, next_run, task["id"], ts, schedule_id),
                )
                conn.execute("COMMIT")
                updated = conn.execute("SELECT * FROM schedules WHERE id=?", (schedule_id,)).fetchone()
                sched_out = _format_schedule(updated)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

        emit_event(
            "schedule.triggered",
            {"schedule_id": sched_out["id"], "name": sched_out["name"], "task_id": task["id"], "role": task["role"]},
        )
        return {"schedule": sched_out, "task": task, "skipped": False}

    def tick_due_schedules(self, now: Optional[int] = None) -> Dict[str, Any]:
        ts = int(time.time() if now is None else now)
        with self.store._lock:
            conn = self.store._connect()
            try:
                due_ids = [
                    str(r[0])
                    for r in conn.execute(
                        "SELECT id FROM schedules WHERE enabled=1 AND next_run_at <= ? ORDER BY next_run_at ASC",
                        (ts,),
                    ).fetchall()
                ]
            finally:
                conn.close()

        triggered: List[str] = []
        skipped: List[str] = []
        for sid in due_ids:
            try:
                res = self.run_schedule_now(sid, author="scheduler", force=False, now=ts)
                if res.get("skipped"):
                    skipped.append(sid)
                else:
                    triggered.append(sid)
            except Exception:
                continue
        return {"triggered": triggered, "skipped": skipped}
