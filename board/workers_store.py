#!/usr/bin/env python3
"""board/workers_store.py — Worker fleet registry & standup digest mixin (stdlib only)."""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Dict, List, Optional

from board import profiles as profiles_mod


class WorkersStoreMixin:
    """Mixin providing worker heartbeats, remote config, and standup digests for BoardStore."""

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
        paused: Optional[bool] = None,
    ) -> Dict[str, Any]:
        from board.store import BoardError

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
                    init_paused = 1 if paused else 0
                    init_status = "paused" if init_paused else (status or "idle")
                    conn.execute(
                        "INSERT INTO workers(id, hostname, harness, agent_type, roles_json, fallbacks_json, status, paused, "
                        "current_task_id, last_action, last_action_at, mem_avail_mb, version, started_at, last_seen_at, meta_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            worker_id,
                            hostname or "unknown",
                            harness or "custom",
                            atype,
                            json.dumps(roles or ["general"]),
                            json.dumps(fallbacks or []),
                            init_status,
                            init_paused,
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
                out = self._format_worker(row, now, profile=profiles_mod.get_worker_profile_conn(conn, worker_id))
                out["harness_adapter"] = adapter_name
                out["harness_default_cmd"] = default_cmd_val
                return out
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def _format_worker(
        self, row: sqlite3.Row, now: int, profile: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        from board.store import WORKER_OFFLINE_SEC

        keys = set(row.keys())
        last_seen = int(row["last_seen_at"] or 0)
        started_at = int(row["started_at"] or last_seen)
        age_s = max(0, now - last_seen)
        online = age_s <= WORKER_OFFLINE_SEC
        raw_status = row["status"] or "idle"
        display_status = "offline" if not online else ("paused" if (row["paused"] and raw_status != "running") else raw_status)
        meta_raw = row["meta_json"] if "meta_json" in keys else "{}"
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
            "agent_type": row["agent_type"] if "agent_type" in keys else "cli",
            "roles": json.loads(row["roles_json"] or '["general"]'),
            "fallbacks": json.loads(row["fallbacks_json"] or "[]"),
            "status": display_status,
            "paused": bool(row["paused"]),
            "paused_for_claims": bool(row["paused"]),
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
            "pull_mode": (row["pull_mode"] or "auto") if "pull_mode" in keys else "auto",
            "next_look_at": row["next_look_at"] if "next_look_at" in keys else None,
            "defer_reason": (row["defer_reason"] or "") if "defer_reason" in keys else "",
            "auth_state": (row["auth_state"] or "ok") if "auth_state" in keys else "ok",
            "bench_until": row["bench_until"] if "bench_until" in keys else None,
            "bench_count": int(row["bench_count"] or 0) if "bench_count" in keys else 0,
            "profile": profile,
        }

    def list_workers(self) -> List[Dict[str, Any]]:
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM workers ORDER BY last_seen_at DESC").fetchall()
                pmap = {p["worker_id"].lower(): p for p in profiles_mod.list_worker_profiles_conn(conn)}
                return [self._format_worker(r, now, profile=pmap.get(str(r["id"]).lower())) for r in rows]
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
                if not row:
                    return None
                return self._format_worker(row, now, profile=profiles_mod.get_worker_profile_conn(conn, wid))
            finally:
                conn.close()

    def update_worker_config(
        self,
        worker_id: str,
        paused: Optional[bool] = None,
        roles: Optional[List[str]] = None,
        fallbacks: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        from board.store import BoardError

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
                return self._format_worker(updated, now, profile=profiles_mod.get_worker_profile_conn(conn, worker_id))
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
        workspace: Optional[str] = None,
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
                    role_clause = f" AND LOWER(role) IN ({placeholders})"
                    role_params = [str(r).strip().lower() for r in allowed_roles]
                ws_filter = (workspace or "").strip()
                if ws_filter:
                    role_clause += " AND LOWER(COALESCE(workspace, '')) = LOWER(?)"
                    role_params.append(ws_filter)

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
