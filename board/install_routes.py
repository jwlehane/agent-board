#!/usr/bin/env python3
"""board/install_routes.py — S13 InstallsStoreMixin & HTTP routes (stdlib only).

Provenance:
- Assistant Involvement: Assisted by Google Antigravity
- Models: Gemini Neon (High) [planning], Gemini Helium (High) [execution]
- Date: 2026-12-30
- Ref: GBK-274df6c0
"""

from __future__ import annotations

import hmac
import json
import sqlite3
import time
from http import HTTPStatus
from typing import Any, Dict, List, Optional
from urllib.parse import unquote

from board import admin_cards as admin_cards_mod, auth_guards, installs as installs_mod
from board.security import record_audit_event
from board.tokens import authorized_for_task_action


def _err(msg: str, status_code: int = 400) -> Exception:
    from board.store import BoardError

    return BoardError(msg, status_code)


def _append_install_run(
    conn: sqlite3.Connection, row: Any, *, run_id: Optional[int], worker_id: str,
    install_json: str, sudo_used: int, status: str, now_ts: int,
    executed_at: Optional[int] = None, exit_code: Optional[int] = None, outcome: str = "",
    resolved_versions: Optional[Dict[str, Any]] = None, output_tail: str = "",
) -> int:
    cur = conn.execute(
        "INSERT INTO install_runs(task_id, run_id, worker_id, requested_by, requested_origin, "
        "approved_by, approved_at, approval_hash, install_json, resolved_versions_json, sudo_used, "
        "status, executed_at, exit_code, outcome, output_tail, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            str(row["id"]), int(run_id) if run_id is not None else None, worker_id,
            str(row["install_requested_by"] or ""), str(row["install_requested_origin"] or "human"),
            str(row["install_approved_by"] or ""), row["install_approved_at"],
            str(row["install_approval_hash"] or ""), install_json,
            json.dumps(resolved_versions or {}, sort_keys=True), int(bool(sudo_used)),
            status, executed_at, exit_code, outcome, installs_mod.strip_query_urls(output_tail)[:2000], now_ts,
        ),
    )
    return int(cur.lastrowid)


def _block_install_failure(
    conn: sqlite3.Connection, row: Any, *, kind: str, failure_class: str,
    reason: str, run_id: int, author: str, now_ts: int,
) -> None:
    tid = str(row["id"])
    conn.execute(
        "UPDATE tasks SET status='blocked', block_kind=?, block_reason=?, failure_class=?, "
        "lease_expires_at=NULL, updated_at=?, status_changed_at=? WHERE id=?",
        (kind, reason[:1000], failure_class, now_ts, now_ts, tid),
    )
    conn.execute("UPDATE runs SET ended_at=?, outcome='blocked', notes=? WHERE id=? AND task_id=?", (now_ts, f"{failure_class}: {reason}"[:4000], int(run_id), tid))
    conn.execute("INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)", (tid, author, f"[Blocked: {kind}/{failure_class}] {reason}"[:2000], now_ts))
    installs_mod.invalidate_install_approval_conn(conn, tid, reason=failure_class, now=now_ts)


def _assert_bound_target(bound_worker_id: Optional[str], worker_id: str, target_worker: str) -> str:
    bound = str(bound_worker_id or "").strip()
    if not bound:
        raise _err("A worker-bound token (bound_worker_id) is required for install operations (S13).", 403)
    req_w = str(worker_id or "").strip()
    if req_w and req_w.lower() != bound.lower():
        raise _err(f"Token is bound to worker '{bound}'; cannot act as '{req_w}'.", 403)
    if bound.lower() != target_worker.lower():
        raise _err(f"Token bound to '{bound}' does not match target_worker '{target_worker}' (S13).", 403)
    return bound


class InstallsStoreMixin:
    """Mixin implementing S13 approve/decline/consume/receipt/list operations on ``BoardStore``."""

    def approve_install(
        self, task_id: str, *, approver: str, note: str = "", expected_hash: str = "",
        board_id: str = "", now: Optional[int] = None,
    ) -> Dict[str, Any]:
        now_ts = int(time.time()) if now is None else int(now)
        bid = installs_mod.resolve_board_id(self, board_id)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise _err(f"Task '{task_id}' not found.", 404)
                req = installs_mod.parse_install_request_json(row["install_request_json"])
                if not req:
                    raise _err(f"Task '{task_id}' has no install_request.", 400)
                if row["status"] in ("running", "done", "archived"):
                    raise _err(f"Cannot approve install while task is '{row['status']}'.", 409)
                canon = installs_mod.validate_install_request(req, is_agent=False)
                installs_mod.assert_install_profile_allowed_conn(conn, canon["target_worker"], canon)
                digest = installs_mod.compute_install_approval_hash(row, board_id=bid, install_request=canon)
                if expected_hash and not hmac.compare_digest(expected_hash.strip().lower(), digest):
                    raise _err("Install approval hash mismatch; card changed before approval.", 409)
                conn.execute(
                    "UPDATE tasks SET install_approval_state='approved', install_approved_by=?, "
                    "install_approved_at=?, install_approval_hash=?, install_consumed_run_id=NULL, updated_at=? WHERE id=?",
                    (approver, now_ts, digest, now_ts, task_id),
                )
                msg = f"[Install approved] Approved for worker '{canon['target_worker']}' (hash {digest[:12]})." + (f" {note.strip()}" if note.strip() else "")
                conn.execute("INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)", (task_id, approver, msg, now_ts))
                self._log_event(conn, task_id, "install_approved", {"approver": approver, "hash": digest, "epoch": int(row["install_approval_epoch"] or 0)})
                conn.execute("COMMIT")
                return {"ok": True, "task_id": task_id, "install_approval_state": "approved", "install_approved_by": approver, "install_approval_hash": digest, "install_approval_epoch": int(row["install_approval_epoch"] or 0)}
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def decline_install(self, task_id: str, *, approver: str, reason: str = "", now: Optional[int] = None) -> Dict[str, Any]:
        now_ts = int(time.time()) if now is None else int(now)
        clean_reason = (reason or "Declined by owner.").strip()[:400]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise _err(f"Task '{task_id}' not found.", 404)
                if not row["install_request_json"]:
                    raise _err(f"Task '{task_id}' has no install_request.", 400)
                if row["status"] == "running":
                    raise _err("Cannot decline install while task is running.", 409)
                new_status = "blocked" if row["status"] == "ready" else str(row["status"])
                conn.execute(
                    "UPDATE tasks SET install_approval_state='declined', install_approved_by=NULL, "
                    "install_approved_at=NULL, install_approval_hash=NULL, install_consumed_run_id=NULL, "
                    "install_approval_epoch=COALESCE(install_approval_epoch, 0) + 1, "
                    "status=?, block_kind=?, block_reason=?, updated_at=?, status_changed_at=? WHERE id=?",
                    (new_status, "needs_input" if new_status == "blocked" else row["block_kind"],
                     f"Install request declined by {approver}: {clean_reason}" if new_status == "blocked" else row["block_reason"],
                     now_ts, now_ts if new_status != row["status"] else row["status_changed_at"], task_id),
                )
                conn.execute("INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)", (task_id, approver, f"[Install declined] {clean_reason}", now_ts))
                self._log_event(conn, task_id, "install_declined", {"approver": approver, "reason": clean_reason[:200]})
                conn.execute("COMMIT")
                return {"ok": True, "task_id": task_id, "install_approval_state": "declined", "status": new_status}
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def consume_install(
        self, task_id: str, *, run_id: int, worker_id: str, expected_hash: str,
        bound_worker_id: str, board_id: str = "", now: Optional[int] = None,
    ) -> Dict[str, Any]:
        now_ts = int(time.time()) if now is None else int(now)
        bid = installs_mod.resolve_board_id(self, board_id)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise _err(f"Task '{task_id}' not found.", 404)
                req = installs_mod.parse_install_request_json(row["install_request_json"])
                if not req:
                    raise _err(f"Task '{task_id}' has no install_request.", 400)
                bound = _assert_bound_target(bound_worker_id, worker_id, req["target_worker"])
                if row["status"] != "running":
                    raise _err(f"Task '{task_id}' is '{row['status']}', not 'running'.", 409)
                self._verify_run_ownership_conn(conn, row, run_id=int(run_id), worker_id=bound)
                installs_mod.assert_install_profile_allowed_conn(conn, req["target_worker"], req)
                if row["install_consumed_run_id"] is not None:
                    raise _err("Install approval already consumed (single-use, S13).", 409)
                stored_hash, approved_at = str(row["install_approval_hash"] or ""), row["install_approved_at"]
                if row["install_approval_state"] != "approved" or not row["install_approved_by"] or not stored_hash or approved_at is None:
                    raise _err("Install request is not approved (S13).", 409)
                if (now_ts - int(approved_at)) > installs_mod.APPROVAL_TTL_SEC:
                    installs_mod.invalidate_install_approval_conn(conn, task_id, reason="approval_expired", now=now_ts)
                    conn.execute("COMMIT")
                    raise _err("Install approval expired (7-day TTL, S13).", 409)
                live_hash = installs_mod.compute_install_approval_hash(row, board_id=bid, install_request=req)
                exp_clean = str(expected_hash or "").strip().lower()
                if not hmac.compare_digest(live_hash, stored_hash) or not hmac.compare_digest(exp_clean, stored_hash):
                    _append_install_run(conn, row, run_id=run_id, worker_id=bound, install_json=installs_mod._compact_json(req), sudo_used=int(installs_mod._has_sudo_item(req)), status="failed", now_ts=now_ts, executed_at=now_ts, exit_code=1, outcome="install_security_failed", output_tail="Approval hash mismatch on install-consume.")
                    _block_install_failure(conn, row, kind="needs_input", failure_class="install_security_failed", reason="Install approval hash mismatch on consume (S13).", run_id=run_id, author=bound, now_ts=now_ts)
                    conn.execute("COMMIT")
                    raise _err("Install security check failed: approval hash mismatch.", 409)
                upd = conn.execute("UPDATE tasks SET install_consumed_run_id=?, updated_at=? WHERE id=? AND install_consumed_run_id IS NULL", (int(run_id), now_ts, task_id))
                if upd.rowcount != 1:
                    raise _err("Install approval already consumed (S13).", 409)
                has_sudo = installs_mod._has_sudo_item(req)
                ir_id = _append_install_run(conn, row, run_id=run_id, worker_id=bound, install_json=installs_mod._compact_json(req), sudo_used=int(has_sudo), status="consumed", now_ts=now_ts)
                ticket = installs_mod.mint_install_ticket(db_path=self.db_path, board_id=bid, task_id=task_id, run_id=int(run_id), worker_id=bound, approval_hash=stored_hash, items=req["items"], now=now_ts) if has_sudo else None
                self._log_event(conn, task_id, "install_consumed", {"run_id": int(run_id), "worker_id": bound, "sudo": has_sudo}, int(run_id))
                conn.execute("COMMIT")
                return {"ok": True, "task_id": task_id, "run_id": int(run_id), "install_run_id": ir_id, "approval_hash": stored_hash, "install_request": req, "install_ticket": ticket}
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def record_install_receipt(
        self, task_id: str, *, run_id: int, worker_id: str, bound_worker_id: str, outcome: str,
        exit_code: int = 0, resolved_versions: Optional[Dict[str, Any]] = None,
        sudo_used: Optional[bool] = None, output_tail: str = "", reason: str = "", now: Optional[int] = None,
    ) -> Dict[str, Any]:
        clean_outcome = str(outcome or "").strip().lower()
        if clean_outcome not in installs_mod.VALID_RECEIPT_OUTCOMES:
            raise _err(f"Invalid install receipt outcome '{outcome}'.", 400)
        now_ts = int(time.time()) if now is None else int(now)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise _err(f"Task '{task_id}' not found.", 404)
                req = installs_mod.parse_install_request_json(row["install_request_json"])
                if not req:
                    raise _err(f"Task '{task_id}' has no install_request.", 400)
                bound = _assert_bound_target(bound_worker_id, worker_id, req["target_worker"])
                if row["install_consumed_run_id"] != int(run_id):
                    raise _err("No consumed install approval matches this run_id (S13).", 409)
                consumed = conn.execute("SELECT id, sudo_used FROM install_runs WHERE task_id=? AND run_id=? AND status='consumed' LIMIT 1", (task_id, int(run_id))).fetchone()
                if not consumed:
                    raise _err("Missing install-consume record for this run_id.", 409)
                if conn.execute("SELECT 1 FROM install_runs WHERE task_id=? AND run_id=? AND status IN ('completed','failed') LIMIT 1", (task_id, int(run_id))).fetchone():
                    raise _err("Install receipt already recorded for this run_id (append-only, S13).", 409)
                eff_sudo = int(bool(consumed["sudo_used"])) if sudo_used is None else int(bool(sudo_used))
                is_sec_fail = clean_outcome == "install_security_failed"
                is_pkg_fail = (not is_sec_fail) and (clean_outcome == "install_failed" or int(exit_code) != 0)
                st = "failed" if (is_sec_fail or is_pkg_fail) else "completed"
                ir_id = _append_install_run(conn, row, run_id=run_id, worker_id=bound, install_json=installs_mod._compact_json(req), sudo_used=eff_sudo, status=st, now_ts=now_ts, executed_at=now_ts, exit_code=int(exit_code), outcome=clean_outcome, resolved_versions=resolved_versions, output_tail=output_tail)
                conn.execute("UPDATE tasks SET install_executed_at=?, updated_at=? WHERE id=?", (now_ts, now_ts, task_id))
                if is_sec_fail:
                    _block_install_failure(conn, row, kind="needs_input", failure_class="install_security_failed", reason=reason or "Install signature/hash verification failed (S13).", run_id=run_id, author=bound, now_ts=now_ts)
                elif is_pkg_fail:
                    _block_install_failure(conn, row, kind="capability", failure_class="install_failed", reason=reason or f"Package install failed (exit {int(exit_code)}, S13).", run_id=run_id, author=bound, now_ts=now_ts)
                else:
                    conn.execute("INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)", (task_id, bound, f"[Install completed] run {int(run_id)} succeeded on '{bound}'.", now_ts))
                    self._log_event(conn, task_id, "install_receipt", {"run_id": int(run_id), "status": st, "outcome": clean_outcome}, int(run_id))
                conn.execute("COMMIT")
                return {"ok": True, "task_id": task_id, "run_id": int(run_id), "install_run_id": ir_id, "status": st, "outcome": clean_outcome}
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def list_install_runs(self, *, task_id: Optional[str] = None, days: int = 7, limit: int = 100, now: Optional[int] = None) -> Dict[str, Any]:
        now_ts = int(time.time()) if now is None else int(now)
        cutoff = now_ts - max(1, int(days)) * 86400
        clauses, params = ["created_at >= ?"], [cutoff]
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        params.append(max(1, min(500, int(limit))))
        with self._lock:
            conn = self._connect()
            try:
                rows = [dict(r) for r in conn.execute(f"SELECT * FROM install_runs WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?", params).fetchall()]
                unrec = int(conn.execute(
                    "SELECT COUNT(*) FROM install_runs c WHERE c.status='consumed' AND c.created_at >= ? "
                    "AND NOT EXISTS (SELECT 1 FROM install_runs r WHERE r.task_id=c.task_id AND r.run_id=c.run_id AND r.status IN ('completed','failed'))",
                    (cutoff,),
                ).fetchone()[0])
                return {"install_runs": rows, "unreceipted_runs": unrec}
            finally:
                conn.close()


def _parse_pos_int(val: Any, name: str) -> int:
    if isinstance(val, bool) or val is None or val == "":
        raise _err(f"'{name}' must be a positive integer.", 400)
    try:
        num = int(val)
    except (TypeError, ValueError) as exc:
        raise _err(f"'{name}' must be a positive integer.", 400) from exc
    if num < 1:
        raise _err(f"'{name}' must be >= 1.", 400)
    return num


def _require_owner_token(handler: Any, ident: Dict[str, Any], action: str) -> bool:
    if not installs_mod.is_owner_install_approver(ident, handler.headers.get("Authorization")):
        handler._send_json(HTTPStatus.FORBIDDEN, {
            "error": f"{action} requires a cryptographic owner abt_* token with both human=true and admin=true.",
            "needs_owner_token": True,
        })
        return False
    return True


def _require_bound_worker(handler: Any, ident: Dict[str, Any], body: Dict[str, Any]) -> Optional[str]:
    bound = auth_guards.get_bound_worker_id(ident)
    if not bound:
        handler._send_json(HTTPStatus.FORBIDDEN, {"error": "Install endpoints require a worker-bound token (bound_worker_id, S13)."})
        return None
    req_w = str(body.get("worker_id") or "").strip()
    if req_w and req_w.lower() != bound.lower():
        handler._send_json(HTTPStatus.FORBIDDEN, {"error": f"Token is bound to worker '{bound}'; cannot act as '{req_w}'."})
        return None
    return bound


def _auth_runs_list(handler: Any, qs: Dict[str, Any], parts: List[str], ident: Optional[Dict[str, Any]]) -> Optional[tuple]:
    eff_ident = ident or handler._require_auth(allow_local_ui=True)
    if not eff_ident:
        return None
    task_filter = unquote(parts[2]) if len(parts) == 4 else (str(qs.get("task_id") or "").strip() or None)
    if task_filter:
        detail = handler.server.store.get_task_detail(task_filter)
        if not authorized_for_task_action(eff_ident, detail["task"], "read", resolve_lane=handler.server.store.resolve_lane):
            raise _err("Token not authorized for this task's role.", 403)
    elif not eff_ident.get("admin") and not eff_ident.get("advisor"):
        handler._send_json(HTTPStatus.FORBIDDEN, {"error": "Admin or advisor token required."})
        return None
    return task_filter, (_parse_pos_int(qs.get("days", 7), "days") if "days" in qs else 7), (_parse_pos_int(qs.get("limit", 100), "limit") if "limit" in qs else 100)


def _handle_s14_post(handler: Any, task_id: str, verb: str, ident: Dict[str, Any], actor: str, cip: str, board_id: str) -> bool:
    body = handler._read_json()
    if verb in ("approve-admin", "decline-admin"):
        label = "Approving S14 admin access" if verb == "approve-admin" else "Declining S14 admin access"
        if not _require_owner_token(handler, ident, label):
            return True
        if verb == "approve-admin":
            res = handler.server.store.approve_admin(task_id, approver=actor, note=str(body.get("note") or ""), expected_hash=str(body.get("expected_hash") or ""), board_id=board_id)
            record_audit_event(handler.server.store, action="admin.approved", actor=actor, target=task_id, client_ip=cip, detail={"hash": res.get("admin_approval_hash", ""), "epoch": res.get("admin_approval_epoch", 0)})
        else:
            res = handler.server.store.decline_admin(task_id, approver=actor, reason=str(body.get("reason") or body.get("note") or ""))
            record_audit_event(handler.server.store, action="admin.declined", actor=actor, target=task_id, client_ip=cip, detail={"status": res.get("status", "")})
        handler._send_json(HTTPStatus.OK, res)
        return True
    is_adm, bound = bool(ident.get("admin")), auth_guards.get_bound_worker_id(ident)
    if not is_adm:
        bound = _require_bound_worker(handler, ident, body)
        if not bound:
            return True
        if not authorized_for_task_action(ident, handler.server.store.get_task_detail(task_id)["task"], "heartbeat", resolve_lane=handler.server.store.resolve_lane):
            raise _err("Token not authorized for this task's role.", 403)
    run_id, raw_exit, av = _parse_pos_int(body.get("run_id"), "run_id"), body.get("exit_code", 0), body.get("audit_verified")
    if isinstance(raw_exit, bool) or (av is not None and not isinstance(av, bool)):
        raise _err("Invalid 'exit_code' or 'audit_verified' type.", 400)
    try:
        exit_code = int(raw_exit)
    except (TypeError, ValueError) as exc:
        raise _err("'exit_code' must be an integer.", 400) from exc
    handler._send_json(HTTPStatus.OK, handler.server.store.record_admin_receipt(
        task_id, run_id=run_id, worker_id=str(body.get("worker_id") or bound or actor).strip(), bound_worker_id=bound,
        is_admin=is_adm, outcome=str(body.get("outcome") or "ok"), exit_code=exit_code,
        command_summary=str(body.get("command_summary") or ""), audit_ref=str(body.get("audit_ref") or ""), audit_verified=av,
    ))
    return True


def handle_install_route(handler: Any, method: str, path: str, qs: Dict[str, Any], ident: Optional[Dict[str, Any]] = None) -> bool:
    """Handle S13 install-gate and S14 admin-gate HTTP endpoints. Returns True if matched."""
    parts = path.strip("/").split("/")
    if method == "GET":
        if path == "/api/noc/n15":
            eff = ident or handler._require_auth(allow_local_ui=True)
            if not eff:
                return True
            if not eff.get("admin") and not eff.get("advisor"):
                handler._send_json(HTTPStatus.FORBIDDEN, {"error": "Admin or advisor token required for NOC check N15."})
                return True
            handler._send_json(HTTPStatus.OK, handler.server.store.get_noc_n15(days=_parse_pos_int(qs.get("days", 7), "days") if "days" in qs else 7, grace_sec=_parse_pos_int(qs.get("grace_sec", 60), "grace_sec") if "grace_sec" in qs else 60))
            return True
        is_admin_list = path == "/api/admin-runs" or (len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "admin-runs")
        is_inst_list = path == "/api/install-runs" or (len(parts) == 4 and parts[:2] == ["api", "tasks"] and parts[3] == "install-runs")
        if is_admin_list or is_inst_list:
            parsed = _auth_runs_list(handler, qs, parts, ident)
            if parsed is not None:
                task_filter, days, limit = parsed
                fn = handler.server.store.list_admin_runs if is_admin_list else handler.server.store.list_install_runs
                handler._send_json(HTTPStatus.OK, fn(task_id=task_filter, days=days, limit=limit))
            return True
        return False

    if method != "POST" or len(parts) != 4 or parts[:2] != ["api", "tasks"] or ident is None:
        return False
    task_id, verb = unquote(parts[2]), parts[3]
    actor = str(ident.get("label") or ident.get("prefix") or ident.get("harness") or "owner")
    cip, board_id = handler._client_ip(), str(getattr(handler.server, "board_id", "") or "")
    if verb in ("approve-admin", "decline-admin", "admin-receipt"):
        return _handle_s14_post(handler, task_id, verb, ident, actor, cip, board_id)
    if verb not in ("approve-install", "decline-install", "install-consume", "install-receipt"):
        return False
    body = handler._read_json()
    if verb == "approve-install":
        if not _require_owner_token(handler, ident, "Approving a software install"):
            return True
        res = handler.server.store.approve_install(task_id, approver=actor, note=str(body.get("note") or ""), expected_hash=str(body.get("expected_hash") or ""), board_id=board_id)
        record_audit_event(handler.server.store, action="install.approved", actor=actor, target=task_id, client_ip=cip, detail={"hash": res.get("install_approval_hash", ""), "epoch": res.get("install_approval_epoch", 0)})
        handler._send_json(HTTPStatus.OK, res)
        return True
    if verb == "decline-install":
        if not _require_owner_token(handler, ident, "Declining a software install"):
            return True
        res = handler.server.store.decline_install(task_id, approver=actor, reason=str(body.get("reason") or body.get("note") or ""))
        record_audit_event(handler.server.store, action="install.declined", actor=actor, target=task_id, client_ip=cip, detail={"status": res.get("status", "")})
        handler._send_json(HTTPStatus.OK, res)
        return True
    bound = _require_bound_worker(handler, ident, body)
    if not bound:
        return True
    detail = handler.server.store.get_task_detail(task_id)
    if not authorized_for_task_action(ident, detail["task"], "heartbeat", resolve_lane=handler.server.store.resolve_lane):
        raise _err("Token not authorized for this task's role.", 403)
    run_id = _parse_pos_int(body.get("run_id"), "run_id")
    if verb == "install-consume":
        res = handler.server.store.consume_install(task_id, run_id=run_id, worker_id=str(body.get("worker_id") or bound), expected_hash=str(body.get("expected_hash") or ""), bound_worker_id=bound, board_id=board_id)
        handler._send_json(HTTPStatus.OK, res)
        return True
    raw_exit = body.get("exit_code", 0)
    if isinstance(raw_exit, bool):
        raise _err("'exit_code' must be an integer.", 400)
    try:
        exit_code = int(raw_exit)
    except (TypeError, ValueError) as exc:
        raise _err("'exit_code' must be an integer.", 400) from exc
    resolved_versions, sudo_used = body.get("resolved_versions"), body.get("sudo_used")
    if resolved_versions is not None and not isinstance(resolved_versions, dict):
        raise _err("'resolved_versions' must be a JSON object.", 400)
    if sudo_used is not None and not isinstance(sudo_used, bool):
        raise _err("'sudo_used' must be a boolean.", 400)
    res = handler.server.store.record_install_receipt(
        task_id, run_id=run_id, worker_id=str(body.get("worker_id") or bound), bound_worker_id=bound,
        outcome=str(body.get("outcome") or ""), exit_code=exit_code, resolved_versions=resolved_versions,
        sudo_used=sudo_used, output_tail=str(body.get("output_tail") or ""), reason=str(body.get("reason") or ""),
    )
    handler._send_json(HTTPStatus.OK, res)
    return True
