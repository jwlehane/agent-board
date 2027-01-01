#!/usr/bin/env python3
"""board/workers_store.py — Worker fleet registry & standup digest mixin (stdlib only)."""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Dict, List, Optional

from board import profiles as profiles_mod, reliability as rel_mod, routing as routing_mod, worker_auth as worker_auth_mod

_UNSET: Any = object()


class WorkersStoreMixin:
    """Mixin providing worker heartbeats, remote config, and standup digests for BoardStore."""

    @staticmethod
    def _active_token_entries(
        active_tokens: Optional[List[Dict[str, Any]]],
        now: int,
        window_sec: int = 86400,
    ) -> List[Dict[str, Any]]:
        """Project recently used scoped, non-wildcard, writable agent tokens as coverage."""
        return routing_mod.filter_active_token_entries(active_tokens, now, window_sec=window_sec)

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
        pull_mode: Optional[str] = None,
        next_look_at: Any = _UNSET,
        defer_reason: Any = _UNSET,
        degraded_reason: Any = _UNSET,
        capabilities: Any = _UNSET,
        cost_model: Optional[str] = None,
        budget_pool_id: Optional[str] = None,
        board_access: Optional[str] = None,
        auth_state: Optional[str] = None,
        is_admin: bool = False,
    ) -> Dict[str, Any]:
        from board.store import BoardError
        from board.webhooks import emit_event

        worker_id = (worker_id or "").strip()
        if not worker_id:
            raise BoardError("worker_id is required.")
        atype = agent_type if agent_type in ("cli", "gui", "cloud") else "cli"
        meta_str: Optional[str] = None
        if meta is not None:
            if not isinstance(meta, dict):
                raise BoardError("Worker meta must be a JSON object.")
            meta_str = json.dumps(meta)
        norm_pm = routing_mod.normalize_pull_mode(pull_mode) if pull_mode is not None else None
        norm_next_look = _UNSET if next_look_at is _UNSET else routing_mod.normalize_next_look_at(next_look_at)
        norm_defer = _UNSET if defer_reason is _UNSET else routing_mod.normalize_defer_reason(defer_reason)
        norm_deg = _UNSET if degraded_reason is _UNSET else rel_mod.normalize_degraded_reason(degraded_reason)
        norm_caps = _UNSET if capabilities is _UNSET else profiles_mod.normalize_cap_list(capabilities, "capabilities")
        norm_auth = worker_auth_mod.normalize_auth_state(auth_state) if auth_state is not None else None
        auth_event: Optional[tuple[str, Dict[str, Any]]] = None
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                worker_id = profiles_mod._resolve_canonical_worker_id(conn, worker_id)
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

                eff_profile = profiles_mod.get_worker_profile_conn(conn, worker_id)
                if cost_model is not None or budget_pool_id is not None or board_access is not None:
                    hb_prof = worker_auth_mod.filter_heartbeat_profile_updates(
                        eff_profile, cost_model=cost_model, budget_pool_id=budget_pool_id, board_access=board_access
                    )
                    if hb_prof:
                        eff_profile = profiles_mod.upsert_worker_profile_conn(
                            conn, worker_id, **hb_prof, is_human=False, actor=worker_id, preserve_locked=True
                        )
                eff_profile = eff_profile or profiles_mod.default_profile_dict(worker_id)

                existing = conn.execute("SELECT * FROM workers WHERE id=?", (worker_id,)).fetchone()
                if existing:
                    # Preserve server-side roles/fallbacks/pull_mode if an admin updated them remotely
                    roles_json = existing["roles_json"]
                    fallbacks_json = existing["fallbacks_json"]
                    if existing["config_updated_at"] == 0 and roles is not None:
                        roles_json = json.dumps(roles)
                    if existing["config_updated_at"] == 0 and fallbacks is not None:
                        fallbacks_json = json.dumps(fallbacks)
                    existing_pm = (existing["pull_mode"] or "auto") if "pull_mode" in existing.keys() else "auto"
                    eff_pm = norm_pm if (existing["config_updated_at"] == 0 and norm_pm is not None) else existing_pm
                    existing_nla = existing["next_look_at"] if "next_look_at" in existing.keys() else None
                    eff_nla = existing_nla if norm_next_look is _UNSET else norm_next_look
                    existing_def = (existing["defer_reason"] or "") if "defer_reason" in existing.keys() else ""
                    eff_def = existing_def if norm_defer is _UNSET else norm_defer
                    existing_deg = (existing["degraded_reason"] or "") if "degraded_reason" in existing.keys() else ""
                    if norm_deg is not _UNSET:
                        eff_deg = norm_deg
                        if eff_deg == "disk_low" and norm_defer is _UNSET and status != "running":
                            eff_def = "disk_low"
                    elif norm_defer is not _UNSET:
                        eff_deg = "disk_low" if eff_def == "disk_low" else ("" if eff_def == "" and existing_deg == "disk_low" else existing_deg)
                    elif status == "running" and existing_deg == "disk_low":
                        eff_deg = ""
                    else:
                        eff_deg = existing_deg
                    existing_caps = existing["capabilities_json"] if "capabilities_json" in existing.keys() else "[]"
                    eff_caps_json = existing_caps if norm_caps is _UNSET else json.dumps(norm_caps)
                    last_act = last_action if last_action else existing["last_action"]
                    last_act_at = now if last_action else existing["last_action_at"]
                    existing_meta = existing["meta_json"] if "meta_json" in existing.keys() else "{}"
                    eff_meta = worker_auth_mod.merge_worker_meta_preserving_auth(existing_meta, meta)
                    existing_auth = (existing["auth_state"] or "ok") if "auth_state" in existing.keys() else "ok"
                    eff_auth, eff_meta, transitioned = worker_auth_mod.apply_heartbeat_auth_state(
                        existing_auth, eff_meta, norm_auth, now, is_admin=is_admin
                    )
                    if transitioned:
                        auth_event = ("worker.auth_required", {"worker_id": worker_id, "harness": harness or existing["harness"], "task_id": "", "reason": last_act or "sign-in required"})
                    new_meta_json = json.dumps(eff_meta)
                    force_pause = eff_pm == "maintenance_only" or (
                        eff_profile["cost_model"] == "metered"
                        and routing_mod.meta_indicates_budget_exhausted(eff_meta, now)[0]
                    )
                    eff_paused = 1 if (force_pause or existing["paused"]) else 0
                    eff_status = "paused" if (eff_paused and status == "idle") else status
                    conn.execute(
                        "UPDATE workers SET hostname=?, harness=?, agent_type=?, roles_json=?, fallbacks_json=?, status=?, "
                        "paused=?, current_task_id=?, last_action=?, last_action_at=?, mem_avail_mb=?, version=?, "
                        "last_seen_at=?, meta_json=?, pull_mode=?, next_look_at=?, defer_reason=?, degraded_reason=?, "
                        "capabilities_json=?, auth_state=? WHERE id=?",
                        (
                            hostname or existing["hostname"],
                            harness or existing["harness"],
                            atype or existing["agent_type"],
                            roles_json,
                            fallbacks_json,
                            eff_status,
                            eff_paused,
                            current_task_id,
                            last_act,
                            last_act_at,
                            mem_avail_mb,
                            version or existing["version"],
                            now,
                            new_meta_json,
                            eff_pm,
                            eff_nla,
                            eff_def,
                            eff_deg,
                            eff_caps_json,
                            eff_auth,
                            worker_id,
                        ),
                    )
                else:
                    eff_pm = norm_pm if norm_pm is not None else ("session" if atype == "cloud" else "auto")
                    eff_nla = None if norm_next_look is _UNSET else norm_next_look
                    eff_def = "" if norm_defer is _UNSET else norm_defer
                    eff_deg = ("disk_low" if eff_def == "disk_low" else "") if norm_deg is _UNSET else norm_deg
                    if eff_deg == "disk_low" and norm_defer is _UNSET and status != "running":
                        eff_def = "disk_low"
                    eff_caps_json = "[]" if norm_caps is _UNSET else json.dumps(norm_caps)
                    eff_meta = worker_auth_mod.merge_worker_meta_preserving_auth({}, meta)
                    eff_auth, eff_meta, transitioned = worker_auth_mod.apply_heartbeat_auth_state(
                        "ok", eff_meta, norm_auth, now, is_admin=is_admin
                    )
                    if transitioned:
                        auth_event = ("worker.auth_required", {"worker_id": worker_id, "harness": harness or "custom", "task_id": "", "reason": last_action or "sign-in required"})
                    force_pause = eff_pm == "maintenance_only" or (
                        eff_profile["cost_model"] == "metered"
                        and routing_mod.meta_indicates_budget_exhausted(eff_meta, now)[0]
                    )
                    init_paused = 1 if (paused or force_pause) else 0
                    init_status = "paused" if init_paused else (status or "idle")
                    conn.execute(
                        "INSERT INTO workers(id, hostname, harness, agent_type, roles_json, fallbacks_json, status, paused, "
                        "current_task_id, last_action, last_action_at, mem_avail_mb, version, started_at, last_seen_at, "
                        "meta_json, pull_mode, next_look_at, defer_reason, degraded_reason, capabilities_json, auth_state) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                            json.dumps(eff_meta),
                            eff_pm,
                            eff_nla,
                            eff_def,
                            eff_deg,
                            eff_caps_json,
                            eff_auth,
                        ),
                    )
                conn.execute("COMMIT")
                row = conn.execute("SELECT * FROM workers WHERE id=?", (worker_id,)).fetchone()
                q_cnt = len(rel_mod.list_worker_quarantines_conn(conn, worker_id))
                out = self._format_worker(row, now, profile=profiles_mod.get_worker_profile_conn(conn, worker_id), quarantined_count=q_cnt)
                out["harness_adapter"] = adapter_name
                out["harness_default_cmd"] = default_cmd_val
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        if auth_event is not None:
            emit_event(auth_event[0], auth_event[1])
        return out

    def _format_worker(
        self, row: sqlite3.Row, now: int, profile: Optional[Dict[str, Any]] = None, quarantined_count: int = 0
    ) -> Dict[str, Any]:
        from board.store import WORKER_OFFLINE_SEC

        keys = set(row.keys())
        last_seen = int(row["last_seen_at"] or 0)
        started_at = int(row["started_at"] or last_seen)
        age_s = max(0, now - last_seen)
        online = routing_mod.worker_is_online(row, now, WORKER_OFFLINE_SEC)
        pull_mode = (row["pull_mode"] or "auto") if "pull_mode" in keys else "auto"
        is_paused = bool(row["paused"]) or pull_mode == "maintenance_only"
        raw_status = row["status"] or "idle"
        display_status = "offline" if not online else ("paused" if (is_paused and raw_status != "running") else raw_status)
        raw_meta_json = row["meta_json"] if "meta_json" in keys else "{}"
        meta_obj = worker_auth_mod.strip_internal_auth_meta(routing_mod.parse_worker_meta(row))
        auth_state_val = (row["auth_state"] or "ok") if "auth_state" in keys else "ok"
        auth_fields = worker_auth_mod.compute_auth_recheck_fields(auth_state_val, raw_meta_json, now)
        prof_dict = profile if isinstance(profile, dict) else {}
        rep_caps = profiles_mod._parse_json_list(row["capabilities_json"] if "capabilities_json" in keys else "[]")
        prof_allowed = list(prof_dict.get("allowed_capabilities") or [])
        prof_denied = set(prof_dict.get("denied_capabilities") or [])
        eff_caps = [] if "*" in prof_denied else [c for c in dict.fromkeys(rep_caps + prof_allowed) if c not in prof_denied]
        def_val = (row["defer_reason"] or "") if "defer_reason" in keys else ""
        deg_val = (row["degraded_reason"] or "") if "degraded_reason" in keys else ""
        if not deg_val and def_val == "disk_low":
            deg_val = "disk_low"
        return {
            "id": row["id"],
            "hostname": row["hostname"],
            "harness": row["harness"],
            "agent_type": row["agent_type"] if "agent_type" in keys else "cli",
            "roles": json.loads(row["roles_json"] or '["general"]'),
            "fallbacks": json.loads(row["fallbacks_json"] or "[]"),
            "capabilities": eff_caps,
            "status": display_status,
            "paused": is_paused,
            "paused_for_claims": is_paused,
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
            "pull_mode": pull_mode,
            "next_look_at": row["next_look_at"] if "next_look_at" in keys else None,
            "defer_reason": def_val,
            "degraded_reason": deg_val,
            "quarantined_count": int(quarantined_count or 0),
            "auth_state": auth_state_val,
            "auth_recheck_requested": auth_fields["auth_recheck_requested"],
            "auth_recheck_retry_after_sec": auth_fields["auth_recheck_retry_after_sec"],
            "bench_until": row["bench_until"] if "bench_until" in keys else None,
            "bench_count": int(row["bench_count"] or 0) if "bench_count" in keys else 0,
            "cost_model": prof_dict.get("cost_model") or "flat",
            "budget_pool_id": prof_dict.get("budget_pool_id") or "",
            "board_access": prof_dict.get("board_access") or "cli",
            "profile": profile,
        }

    def list_workers(self) -> List[Dict[str, Any]]:
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM workers ORDER BY last_seen_at DESC").fetchall()
                pmap = {p["worker_id"].lower(): p for p in profiles_mod.list_worker_profiles_conn(conn)}
                qmap: Dict[str, int] = {}
                if profiles_mod._has_table(conn, "worker_card_quarantine"):
                    for qr in conn.execute("SELECT lower(worker_id), COUNT(*) FROM worker_card_quarantine GROUP BY lower(worker_id)").fetchall():
                        qmap[str(qr[0])] = int(qr[1] or 0)
                return [self._format_worker(r, now, profile=pmap.get(str(r["id"]).lower()), quarantined_count=qmap.get(str(r["id"]).lower(), 0)) for r in rows]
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
                q_cnt = len(rel_mod.list_worker_quarantines_conn(conn, wid))
                return self._format_worker(row, now, profile=profiles_mod.get_worker_profile_conn(conn, wid), quarantined_count=q_cnt)
            finally:
                conn.close()

    def update_worker_config(
        self,
        worker_id: str,
        paused: Optional[bool] = None,
        roles: Optional[List[str]] = None,
        fallbacks: Optional[List[str]] = None,
        pull_mode: Optional[str] = None,
        next_look_at: Any = _UNSET,
        defer_reason: Any = _UNSET,
        degraded_reason: Any = _UNSET,
        capabilities: Any = _UNSET,
    ) -> Dict[str, Any]:
        from board.store import BoardError

        norm_pm = routing_mod.normalize_pull_mode(pull_mode) if pull_mode is not None else None
        norm_next_look = _UNSET if next_look_at is _UNSET else routing_mod.normalize_next_look_at(next_look_at)
        norm_defer = _UNSET if defer_reason is _UNSET else routing_mod.normalize_defer_reason(defer_reason)
        norm_deg = _UNSET if degraded_reason is _UNSET else rel_mod.normalize_degraded_reason(degraded_reason)
        norm_caps = _UNSET if capabilities is _UNSET else profiles_mod.normalize_cap_list(capabilities, "capabilities")
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM workers WHERE id=?", (worker_id,)).fetchone()
                if not row:
                    raise BoardError(f"Worker '{worker_id}' not found.", 404)
                eff_pm = norm_pm if norm_pm is not None else ((row["pull_mode"] or "auto") if "pull_mode" in row.keys() else "auto")
                if eff_pm == "maintenance_only":
                    if paused is False:
                        raise BoardError("Cannot unpause a worker while pull_mode='maintenance_only'; change pull_mode first.", 409)
                    new_paused = 1
                else:
                    new_paused = int(bool(paused)) if paused is not None else int(row["paused"])
                new_roles = json.dumps(roles) if roles is not None else row["roles_json"]
                new_fb = json.dumps(fallbacks) if fallbacks is not None else row["fallbacks_json"]
                new_nla = row["next_look_at"] if norm_next_look is _UNSET else norm_next_look
                new_def = (row["defer_reason"] or "") if norm_defer is _UNSET else norm_defer
                cur_deg = (row["degraded_reason"] or "") if "degraded_reason" in row.keys() else ""
                new_deg = cur_deg if norm_deg is _UNSET else norm_deg
                cur_caps = row["capabilities_json"] if "capabilities_json" in row.keys() else "[]"
                new_caps = cur_caps if norm_caps is _UNSET else json.dumps(norm_caps)
                conn.execute(
                    "UPDATE workers SET paused=?, roles_json=?, fallbacks_json=?, pull_mode=?, next_look_at=?, "
                    "defer_reason=?, degraded_reason=?, capabilities_json=?, config_updated_at=? WHERE id=?",
                    (new_paused, new_roles, new_fb, eff_pm, new_nla, new_def, new_deg, new_caps, now, worker_id),
                )
                conn.execute("COMMIT")
                updated = conn.execute("SELECT * FROM workers WHERE id=?", (worker_id,)).fetchone()
                q_cnt = len(rel_mod.list_worker_quarantines_conn(conn, worker_id))
                return self._format_worker(updated, now, profile=profiles_mod.get_worker_profile_conn(conn, worker_id), quarantined_count=q_cnt)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def suggest_owner(
        self,
        card_spec: Dict[str, Any],
        *,
        include_offline: bool = False,
        now: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Rank eligible workers for a card specification or task id (A2/A5)."""
        from board.store import WORKER_OFFLINE_SEC

        with self._lock:
            conn = self._connect()
            try:
                return routing_mod.suggest_owner_conn(
                    conn, card_spec, include_offline=include_offline, now=now, offline_sec=WORKER_OFFLINE_SEC,
                )
            finally:
                conn.close()

    def recheck_worker_auth(
        self,
        worker_id: str,
        *,
        is_admin: bool = False,
        request_only: bool = False,
        auth_state: Optional[str] = None,
        auth_ok: Optional[bool] = None,
        actor: str = "",
        now: Optional[int] = None,
        min_interval_sec: int = worker_auth_mod.AUTH_RECHECK_MIN_INTERVAL_SEC,
    ) -> Dict[str, Any]:
        """Trigger or report a worker auth recheck (admin immediate clear or 15m throttled)."""
        from board.webhooks import emit_event

        now_ts = int(time.time()) if now is None else int(now)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                res, ev, audit_action = worker_auth_mod.recheck_worker_auth_conn(
                    self, conn, worker_id, now=now_ts, is_admin=is_admin,
                    request_only=request_only, auth_state=auth_state, auth_ok=auth_ok,
                    actor=actor, min_interval_sec=min_interval_sec,
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        if ev is not None:
            emit_event(ev[0], ev[1])
        res["_audit_action"] = audit_action
        return res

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
