#!/usr/bin/env python3
"""board/reliability_routes.py — HTTP routes, Store mixin, Today health & CLI for v0.2.0 reliability (stdlib only).

Extracted from `board/reliability.py` so every new module stays comfortably below LINT_BUDGET.md's
600-line ceiling.

Provenance: Assisted by Google Antigravity (Gemini Carbon (High)) · 2026-12-31 · Ref: GBK-b9830292
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from http import HTTPStatus
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote, unquote

from board import auth_guards, hygiene_and_reroute as hr_mod, profiles as profiles_mod
from board.webhooks import emit_event

_AUTH_403_PATTERNS = (
    "not authorized for this task's role",
    "not authorized for this parent task's role",
    "not authorized for role",
    "not authorized to claim role",
    "not authorized to move tasks into role",
    "not authorized to view this task's role",
    "not authorized to heartbeat this task",
    "not authorized to unblock tasks in lane",
    "not authorized to reroute this task",
)


def _scrub_worker_auth_mismatch_if_clean_conn(conn: sqlite3.Connection, worker_id: str) -> None:
    wid = (worker_id or "").strip()
    if not wid or not profiles_mod._has_table(conn, "workers"):
        return
    rem = int(conn.execute("SELECT COUNT(*) FROM worker_card_quarantine WHERE lower(worker_id)=lower(?)", (wid,)).fetchone()[0])
    if rem > 0:
        return
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(workers)").fetchall()}
    wrow = conn.execute(
        f"SELECT id, meta_json{', degraded_reason' if 'degraded_reason' in cols else ''} FROM workers WHERE lower(id)=lower(?)",
        (wid,),
    ).fetchone()
    if not wrow:
        return
    try:
        meta = json.loads(wrow["meta_json"] or "{}")
        meta = meta if isinstance(meta, dict) else {}
    except ValueError:
        meta = {}
    had_meta = "last_auth_mismatch" in meta
    meta.pop("last_auth_mismatch", None)
    deg = str(wrow["degraded_reason"] or "") if "degraded_reason" in cols else ""
    if had_meta or deg == "auth_mismatch":
        if "degraded_reason" in cols and deg == "auth_mismatch":
            conn.execute("UPDATE workers SET meta_json=?, degraded_reason='' WHERE id=?", (json.dumps(meta), wrow["id"]))
        else:
            conn.execute("UPDATE workers SET meta_json=? WHERE id=?", (json.dumps(meta), wrow["id"]))


def clear_quarantine_for_task_conn(conn: sqlite3.Connection, task_id: str, worker_id: str = "") -> int:
    if not profiles_mod._has_table(conn, "worker_card_quarantine"):
        return 0
    if worker_id.strip():
        affected = [worker_id.strip()]
        cur = conn.execute(
            "DELETE FROM worker_card_quarantine WHERE task_id=? AND lower(worker_id)=lower(?)",
            (task_id, worker_id.strip()),
        )
    else:
        affected = [str(r[0]) for r in conn.execute("SELECT DISTINCT worker_id FROM worker_card_quarantine WHERE task_id=?", (task_id,)).fetchall() if r[0]]
        cur = conn.execute("DELETE FROM worker_card_quarantine WHERE task_id=?", (task_id,))
    removed = int(cur.rowcount or 0)
    if removed:
        for wid in affected:
            _scrub_worker_auth_mismatch_if_clean_conn(conn, wid)
    return removed


def list_task_quarantined_workers_conn(conn: sqlite3.Connection, task_id: str) -> List[Dict[str, Any]]:
    if not task_id or not profiles_mod._has_table(conn, "worker_card_quarantine"):
        return []
    rows = conn.execute(
        "SELECT worker_id, http_status, reason, card_role, created_at FROM worker_card_quarantine "
        "WHERE task_id=? ORDER BY created_at DESC",
        (task_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def list_worker_quarantines_conn(conn: sqlite3.Connection, worker_id: str) -> List[Dict[str, Any]]:
    wid = (worker_id or "").strip()
    if not wid or not profiles_mod._has_table(conn, "worker_card_quarantine"):
        return []
    rows = conn.execute(
        "SELECT task_id, worker_id, http_status, reason, card_role, created_at FROM worker_card_quarantine "
        "WHERE lower(worker_id)=lower(?) ORDER BY created_at DESC",
        (wid,),
    ).fetchall()
    return [dict(r) for r in rows]


def quarantine_worker_card_conn(
    store: Any, conn: sqlite3.Connection, task_id: str, worker_id: str, *,
    http_status: int = 403, reason: str = "", token_roles: Optional[Iterable[str]] = None,
    token_prefix: str = "", author: str = "", run_id: Optional[int] = None,
    transition_if_holder: bool = True,
) -> Tuple[Dict[str, Any], List[Tuple[str, Dict[str, Any]]]]:
    """Record a `(task_id, worker_id)` HTTP 401/403 quarantine and optionally transition an active lease to `auth_blocked`."""
    from board.reliability import _canonical_scope_signature_conn, _err

    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise _err(f"Task '{task_id}' not found.", 404)
    clean_wid = (worker_id or "").strip()[:128]
    if not clean_wid:
        raise _err("worker_id is required to quarantine a card.", 400)
    code, now = (401 if int(http_status or 403) == 401 else 403), int(time.time())
    canon_role = profiles_mod._resolve_lane_safe(conn, str(row["role"] or "general"))
    scope_sig = [] if token_roles is None else _canonical_scope_signature_conn(conn, token_roles)
    clean_reason = re.sub(
        r"\s+", " ", hr_mod.strip_url_query_strings(hr_mod.redact_secrets_s9(reason or f"HTTP {code} role/scope mismatch"))
    ).strip()[:240]

    wrow = conn.execute("SELECT id, meta_json FROM workers WHERE lower(id)=lower(?)", (clean_wid,)).fetchone()
    eff_wid = str(wrow["id"]) if wrow else clean_wid
    existed = conn.execute(
        "SELECT 1 FROM worker_card_quarantine WHERE task_id=? AND lower(worker_id)=lower(?)", (task_id, eff_wid)
    ).fetchone() is not None
    if existed:
        conn.execute("DELETE FROM worker_card_quarantine WHERE task_id=? AND lower(worker_id)=lower(?)", (task_id, eff_wid))
    conn.execute(
        "INSERT INTO worker_card_quarantine(task_id, worker_id, http_status, reason, card_role, token_roles_json, token_prefix, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (task_id, eff_wid, code, clean_reason, canon_role, json.dumps(scope_sig), (token_prefix or "").strip()[:32], now),
    )
    if wrow is not None:
        try:
            meta = json.loads(wrow["meta_json"] or "{}")
            meta = meta if isinstance(meta, dict) else {}
        except ValueError:
            meta = {}
        meta["last_auth_mismatch"] = {"task_id": task_id, "http_status": code, "role": str(row["role"]), "reason": clean_reason[:160], "at": now}
        conn.execute("UPDATE workers SET meta_json=? WHERE id=?", (json.dumps(meta), eff_wid))

    store._log_event(conn, task_id, "auth_quarantined", {
        "worker_id": eff_wid, "http_status": code, "card_role": canon_role, "token_roles": scope_sig, "reason": clean_reason[:200],
    }, run_id)

    events_out: List[Tuple[str, Dict[str, Any]]] = []
    transitioned_status = str(row["status"])
    holder_build = str(row["status"]) == "running" and str(row["worker_id"] or "").strip().lower() == eff_wid.lower()
    holder_rev = str(row["status"]) == "review" and str(row["tier"]) == "pair" and str(row["reviewer_worker"] or "").strip().lower() == eff_wid.lower()

    if transition_if_holder and holder_rev:
        conn.execute("UPDATE tasks SET reviewer_worker=NULL, reviewer_harness=NULL, reviewer_principal=NULL, review_lease_expires_at=NULL, updated_at=? WHERE id=?", (now, task_id))
        conn.execute("UPDATE runs SET ended_at=?, outcome='auth_blocked', notes=? WHERE task_id=? AND lower(COALESCE(worker_id,''))=lower(?) AND ended_at IS NULL", (now, f"auth_mismatch (HTTP {code}): {clean_reason}", task_id, eff_wid))
    elif transition_if_holder and holder_build:
        block_reason = f"auth_mismatch (HTTP {code}) on worker '{eff_wid}': {clean_reason}"[: hr_mod.BLOCK_REASON_WITH_TAIL_MAX_CHARS]
        conn.execute("UPDATE tasks SET status='blocked', block_kind='auth_blocked', block_reason=?, failure_class='auth_mismatch', lease_expires_at=NULL, updated_at=?, status_changed_at=? WHERE id=?", (block_reason, now, now, task_id))
        conn.execute("UPDATE runs SET ended_at=?, outcome='auth_blocked', notes=? WHERE task_id=? AND lower(COALESCE(worker_id,''))=lower(?) AND ended_at IS NULL", (now, block_reason, task_id, eff_wid))
        conn.execute("INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)", (task_id, author or eff_wid, f"[Blocked: auth_blocked] {block_reason}", now))
        store._log_event(conn, task_id, "blocked", {"kind": "auth_blocked", "reason": block_reason[:200], "author": author or eff_wid, "failure_class": "auth_mismatch"}, run_id)
        transitioned_status = "blocked"
        events_out.append(("task.blocked", {"task_id": task_id, "title": row["title"], "role": row["role"], "author": author or eff_wid, "kind": "auth_blocked", "reason": block_reason, "failure_class": "auth_mismatch"}))

    if not existed or (transition_if_holder and (holder_build or holder_rev)):
        events_out.append(("worker.auth_mismatch", {"task_id": task_id, "title": row["title"], "role": row["role"], "worker_id": eff_wid, "http_status": code, "reason": clean_reason}))

    return {
        "ok": True, "quarantined": True, "task_id": task_id, "worker_id": eff_wid,
        "http_status": code, "status": transitioned_status, "failure_class": "auth_mismatch", "reason": clean_reason,
    }, events_out


def maybe_auto_quarantine_on_http_403(
    store: Any,
    identity: Optional[Dict[str, Any]],
    path_or_task_id: str,
    err_msg: str,
    *,
    explicit_worker_id: str = "",
) -> None:
    """Record a non-disruptive `(task_id, worker_id)` quarantine entry when a worker hits a role/scope HTTP 403."""
    if not store or not identity or identity.get("human") or identity.get("advisor") or identity.get("admin"):
        return
    msg_low = (err_msg or "").lower()
    if not any(pat in msg_low for pat in _AUTH_403_PATTERNS):
        return
    tid = path_or_task_id.strip()
    if tid.startswith("/"):
        parts = tid.strip("/").split("/")
        if len(parts) >= 3 and parts[:2] == ["api", "tasks"] and parts[2] != "next":
            tid = unquote(parts[2])
        else:
            return
    if not tid:
        return
    wid = (
        str(identity.get("bound_worker_id") or "").strip()
        or explicit_worker_id.strip()
        or str(identity.get("label") or "").strip()
    )
    if not wid:
        return
    tok_roles = [str(r).strip() for r in (identity.get("roles") or []) if str(r).strip()]
    try:
        store.quarantine_worker_card(
            tid,
            wid,
            http_status=403,
            reason=err_msg,
            token_roles=tok_roles,
            token_prefix=str(identity.get("prefix") or ""),
            author=wid,
            transition_if_holder=False,
        )
    except Exception:
        pass


def degraded_worker_health_items(workers: Any, now: int) -> List[Dict[str, Any]]:
    """Build Today `health`-tier alerts for online workers reporting `degraded_reason='disk_low'` or `auth_mismatch`."""
    if not isinstance(workers, list):
        return []
    from board import today as today_mod

    out: List[Dict[str, Any]] = []
    for w in workers:
        if not isinstance(w, dict) or not w.get("online"):
            continue
        wid = str(w.get("id") or "").strip()
        if not wid:
            continue
        deg = str(w.get("degraded_reason") or w.get("defer_reason") or "").strip().lower()
        meta = w.get("meta") if isinstance(w.get("meta"), dict) else {}
        if deg == "disk_low":
            free_mb = meta.get("disk_free_mb")
            used_pct = meta.get("disk_used_pct")
            detail_parts = []
            if free_mb is not None:
                detail_parts.append(f"{free_mb} MiB free")
            if used_pct is not None:
                detail_parts.append(f"{used_pct}% used")
            metric_txt = f" ({', '.join(detail_parts)})" if detail_parts else ""
            out.append(
                today_mod._item(
                    "worker_disk_low",
                    "health",
                    f"Worker {wid} paused claims due to low disk space",
                    f"Host disk breached the pre-claim safety gate{metric_txt}. Worker skipped claiming new cards to prevent mid-run crashes.",
                    "Free disk space on that host; the worker resumes automatically on its next heartbeat",
                    key=f"worker_disk_low:{wid}",
                    priority=4,
                )
            )
        mismatch = meta.get("last_auth_mismatch") if isinstance(meta.get("last_auth_mismatch"), dict) else None
        has_q_field = "quarantined_count" in w
        q_cnt = int(w.get("quarantined_count") or 0)
        if q_cnt > 0 or (not has_q_field and mismatch and (now - int(mismatch.get("at") or 0)) < 3 * 86400):
            tid_hint = f" (e.g. {mismatch.get('task_id')})" if mismatch and mismatch.get("task_id") else ""
            out.append(
                today_mod._item(
                    "worker_auth_mismatch",
                    "health",
                    f"Worker {wid} hit a role/token permission mismatch",
                    f"Quarantined {max(1, q_cnt)} card(s){tid_hint} after HTTP 401/403 so {wid} will not loop on them.",
                    "Update the worker token's lane permissions or move the card to an authorized lane",
                    key=f"worker_auth_mismatch:{wid}",
                    priority=3,
                )
            )
    return out


class ReliabilityStoreMixin:
    """Mixin adding `record_incomplete_exit` and `(task_id, worker_id)` quarantine APIs to `BoardStore`."""

    def record_incomplete_exit(
        self,
        task_id: str,
        *,
        run_id: Optional[int] = None,
        worker_id: str = "",
        harness: str = "",
        author: str = "worker",
        last_message: str = "",
        bg_task_count: int = 0,
        log_tail: str = "",
        exit_code: int = 0,
        max_auto_retries: int = 2,
    ) -> Dict[str, Any]:
        from board.reliability import record_incomplete_exit_conn

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                res, ev = record_incomplete_exit_conn(
                    self,
                    conn,
                    task_id,
                    run_id=run_id,
                    worker_id=worker_id,
                    harness=harness,
                    author=author,
                    last_message=last_message,
                    bg_task_count=bg_task_count,
                    log_tail=log_tail,
                    exit_code=exit_code,
                    max_auto_retries=max_auto_retries,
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

    def quarantine_worker_card(
        self,
        task_id: str,
        worker_id: str,
        *,
        http_status: int = 403,
        reason: str = "",
        token_roles: Optional[Iterable[str]] = None,
        token_prefix: str = "",
        author: str = "",
        run_id: Optional[int] = None,
        transition_if_holder: bool = True,
    ) -> Dict[str, Any]:
        from board.reliability import quarantine_worker_card_conn

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                res, events = quarantine_worker_card_conn(
                    self,
                    conn,
                    task_id,
                    worker_id,
                    http_status=http_status,
                    reason=reason,
                    token_roles=token_roles,
                    token_prefix=token_prefix,
                    author=author,
                    run_id=run_id,
                    transition_if_holder=transition_if_holder,
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
        for ev_name, payload in events:
            emit_event(ev_name, payload)
        return res

    def clear_worker_quarantine(self, task_id: str, worker_id: str = "") -> Dict[str, Any]:
        from board.reliability import clear_quarantine_for_task_conn

        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                removed = clear_quarantine_for_task_conn(conn, task_id, worker_id=worker_id)
                conn.execute("COMMIT")
                return {"ok": True, "task_id": task_id, "worker_id": worker_id or None, "cleared": removed}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def list_worker_quarantines(self, worker_id: str) -> List[Dict[str, Any]]:
        from board.reliability import list_worker_quarantines_conn

        with self._lock:
            conn = self._connect()
            try:
                return list_worker_quarantines_conn(conn, worker_id)
            finally:
                conn.close()


def handle_reliability_route(
    handler: Any,
    method: str,
    path: str,
    _qs: Dict[str, Any],
    ident: Dict[str, Any],
) -> bool:
    """Handle `/api/tasks/<id>/incomplete-exit`, `/api/tasks/<id>/quarantine`, and `/api/workers/<id>/quarantines`."""
    from board.reliability import DEFAULT_MAX_AUTO_RETRIES, _err
    from board.server import _parse_bool, _parse_int
    from board.tokens import authorized_for_task_action

    parts = path.strip("/").split("/")
    if method == "GET" and len(parts) == 4 and parts[:2] == ["api", "workers"] and parts[3] == "quarantines":
        wid = unquote(parts[2])
        if not ident.get("admin") and not ident.get("advisor"):
            auth_guards.assert_bound_worker_id(ident, wid)
        handler._send_json(HTTPStatus.OK, {"quarantines": handler.server.store.list_worker_quarantines(wid)})
        return True

    if method == "DELETE" and len(parts) == 5 and parts[:2] == ["api", "tasks"] and parts[3] == "quarantine":
        if not handler._require_admin(ident):
            return True
        tid, wid = unquote(parts[2]), unquote(parts[4])
        handler._send_json(HTTPStatus.OK, handler.server.store.clear_worker_quarantine(tid, wid))
        return True

    if method != "POST" or len(parts) != 4 or parts[:2] != ["api", "tasks"]:
        return False
    tid, verb = unquote(parts[2]), parts[3]
    if verb not in ("incomplete-exit", "quarantine"):
        return False

    body = handler._read_json()
    author = str(ident.get("label") or ident.get("harness") or "worker")
    harness = auth_guards.effective_harness(ident, body.get("harness"))
    run_id = _parse_int(body["run_id"], "run_id", minimum=1) if body.get("run_id") not in (None, "") else None

    if verb == "incomplete-exit":
        detail = handler.server.store.get_task_detail(tid)
        if not authorized_for_task_action(ident, detail["task"], "block", resolve_lane=handler.server.store.resolve_lane):
            raise _err("Token not authorized for this task's role.", 403)
        auth_guards.check_task_mutation_binding(ident, detail["task"], "block", body)
        wid = auth_guards.assert_bound_worker_id(ident, body.get("worker_id"), default="")
        bg_cnt = _parse_int(body["bg_task_count"], "bg_task_count", minimum=0) if body.get("bg_task_count") not in (None, "") else 0
        exit_c = _parse_int(body["exit_code"], "exit_code", minimum=0) if body.get("exit_code") not in (None, "") else 0
        max_ret = (
            _parse_int(body["max_auto_retries"], "max_auto_retries", minimum=0, maximum=10)
            if body.get("max_auto_retries") not in (None, "")
            else DEFAULT_MAX_AUTO_RETRIES
        )
        res = handler.server.store.record_incomplete_exit(
            tid,
            run_id=run_id,
            worker_id=wid,
            harness=harness,
            author=author,
            last_message=str(body.get("last_message") or ""),
            bg_task_count=bg_cnt,
            log_tail=str(body.get("log_tail") or ""),
            exit_code=exit_c,
            max_auto_retries=max_ret,
        )
        handler._send_json(HTTPStatus.OK, res)
        return True

    if ident.get("advisor"):
        raise _err("Advisor tokens cannot quarantine cards.", 403)
    wid = auth_guards.assert_bound_worker_id(ident, body.get("worker_id"), default=author)
    code = _parse_int(body["http_status"], "http_status", minimum=400, maximum=599) if body.get("http_status") not in (None, "") else 403
    trans = _parse_bool(body["transition_if_holder"], "transition_if_holder") if "transition_if_holder" in body else True
    tok_roles = None if ident.get("admin") else list(ident.get("roles") or [])
    res = handler.server.store.quarantine_worker_card(
        tid,
        wid,
        http_status=code,
        reason=str(body.get("reason") or ""),
        token_roles=tok_roles,
        token_prefix=str(ident.get("prefix") or ""),
        author=author,
        run_id=run_id,
        transition_if_holder=trans,
    )
    handler._send_json(HTTPStatus.OK, res)
    return True


def add_reliability_subparsers(sub: Any) -> None:
    """Register `incomplete-exit` and `quarantine` CLI subcommands."""
    sp_ie = sub.add_parser("incomplete-exit", help="Record headless worker exit without card state transition")
    sp_ie.add_argument("task_id")
    sp_ie.add_argument("--run-id", type=int, default=None)
    sp_ie.add_argument("--worker-id", default="")
    sp_ie.add_argument("--harness", default="")
    sp_ie.add_argument("--last-message", default="")
    sp_ie.add_argument("--bg-task-count", type=int, default=0)
    sp_ie.add_argument("--log-tail", default="")
    sp_ie.add_argument("--exit-code", type=int, default=0)
    sp_ie.add_argument("--max-auto-retries", type=int, default=2)

    sp_q = sub.add_parser("quarantine", help="Quarantine a (task_id, worker_id) pair after HTTP 401/403 mismatch")
    sp_q.add_argument("task_id")
    sp_q.add_argument("--worker-id", required=True)
    sp_q.add_argument("--http-status", type=int, default=403)
    sp_q.add_argument("--reason", default="")
    sp_q.add_argument("--run-id", type=int, default=None)
    sp_q.add_argument("--clear", action="store_true", help="Clear existing quarantine (admin)")


def run_reliability_cli(args: Any, client: Any, store: Any) -> int:
    """Execute `incomplete-exit` or `quarantine` against HTTP API or local SQLite store."""
    if args.cmd == "incomplete-exit":
        payload = {
            "run_id": args.run_id,
            "worker_id": args.worker_id,
            "harness": args.harness,
            "last_message": args.last_message,
            "bg_task_count": args.bg_task_count,
            "log_tail": args.log_tail,
            "exit_code": args.exit_code,
            "max_auto_retries": args.max_auto_retries,
        }
        if client is not None:
            res = client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/incomplete-exit", payload)
        else:
            res = store.record_incomplete_exit(args.task_id, author=args.worker_id or "local-cli", **payload)
    elif getattr(args, "clear", False):
        if client is not None:
            res = client._req("DELETE", f"/api/tasks/{quote(args.task_id, safe='')}/quarantine/{quote(args.worker_id, safe='')}")
        else:
            res = store.clear_worker_quarantine(args.task_id, args.worker_id)
    else:
        payload = {"worker_id": args.worker_id, "http_status": args.http_status, "reason": args.reason, "run_id": args.run_id}
        if client is not None:
            res = client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/quarantine", payload)
        else:
            res = store.quarantine_worker_card(
                args.task_id, args.worker_id, http_status=args.http_status,
                reason=args.reason, author=args.worker_id or "local-cli", run_id=args.run_id,
            )
    print(json.dumps(res, indent=2))
    return 0
