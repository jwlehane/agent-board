#!/usr/bin/env python3
"""board/worker_auth.py — Phase 1.8 exit code 78 auth check, needs_signin state & recheck API (stdlib only).

Centralizes worker authentication-state handling so ``board/store.py``,
``board/workers_store.py``, ``board/server.py``, and ``board/cli.py`` stay within
``LINT_BUDGET.md`` ceilings:
  - Exit code ``78`` / ``failure_class='auth_required'`` marks ``workers.auth_state='needs_signin'``
    strictly separate from ``bench_until`` / ``bench_count``.
  - Throttled local recheck clearing (max once per 15 minutes while ``needs_signin``).
  - Manual ``POST /api/workers/<id>/recheck`` endpoint (admin immediate clear or ``request_only``).
  - CLI subcommand ``worker-recheck``.

Provenance:
- Assistant Involvement: Created with Google Antigravity
- Models: Gemini Neon (High) [design/plan], Gemini Helium (High) [build]
- Timestamp: 2026-12-30T22:10:00Z
- Ref: GBK-df56ba25
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from http import HTTPStatus
from typing import Any, Dict, Optional, Tuple
from urllib.parse import quote, unquote

from board import auth_guards
from board.security import record_audit_event

EXIT_CODE_AUTH_REQUIRED = 78
AUTH_RECHECK_MIN_INTERVAL_SEC = 900
VALID_AUTH_STATES = ("ok", "needs_signin")
_VALID_AUTH_STATE_SET = frozenset(VALID_AUTH_STATES)
_INTERNAL_AUTH_META_KEYS = (
    "_auth_needs_signin_at",
    "_auth_last_recheck_at",
    "_auth_recheck_requested_at",
)
_FC_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _err(msg: str, status_code: int = 400) -> Exception:
    from board.store import BoardError

    return BoardError(msg, status_code)


def _parse_meta_dict(raw_meta: Any) -> Dict[str, Any]:
    if isinstance(raw_meta, dict):
        return dict(raw_meta)
    if isinstance(raw_meta, str) and raw_meta.strip():
        try:
            parsed = json.loads(raw_meta)
            if isinstance(parsed, dict):
                return parsed
        except ValueError:
            pass
    return {}


def _meta_int(meta: Dict[str, Any], key: str) -> int:
    val = meta.get(key)
    if val is None or isinstance(val, bool):
        return 0
    try:
        return int(val)
    except (TypeError, ValueError):
        return 0


def normalize_auth_state(val: Any) -> str:
    """Validate and normalize a worker ``auth_state`` value ('ok' | 'needs_signin')."""
    s = str(val if val is not None else "").strip().lower()
    if s not in _VALID_AUTH_STATE_SET:
        raise _err(f"Invalid auth_state '{val}'. Must be one of: {', '.join(VALID_AUTH_STATES)}.", 400)
    return s


def resolve_failure_class(failure_class: Any = "", exit_code: Optional[int] = None) -> str:
    """Resolve and validate ``failure_class``, forcing 'auth_required' on exit code 78."""
    if exit_code is not None and not isinstance(exit_code, bool):
        try:
            if int(exit_code) == EXIT_CODE_AUTH_REQUIRED:
                return "auth_required"
        except (TypeError, ValueError):
            pass
    fc = "" if failure_class is None else str(failure_class).strip().lower()
    if not fc:
        return ""
    if not _FC_SLUG_RE.match(fc):
        raise _err(f"Invalid failure_class '{failure_class}'. Use lowercase slug chars [a-z0-9_-].", 400)
    return fc


def merge_worker_meta_preserving_auth(existing_raw_meta: Any, incoming_meta: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """Strip client-supplied ``_auth_*`` keys and preserve server-managed auth timestamps."""
    existing = _parse_meta_dict(existing_raw_meta)
    base = _parse_meta_dict(incoming_meta) if incoming_meta is not None else dict(existing)
    for k in _INTERNAL_AUTH_META_KEYS:
        base.pop(k, None)
        if k in existing:
            base[k] = _meta_int(existing, k)
    return base


def strip_internal_auth_meta(meta_dict: Dict[str, Any]) -> Dict[str, Any]:
    """Return a copy of ``meta_dict`` without internal server-managed ``_auth_*`` keys."""
    if not isinstance(meta_dict, dict):
        return {}
    return {k: v for k, v in meta_dict.items() if k not in _INTERNAL_AUTH_META_KEYS}


def compute_auth_recheck_fields(
    auth_state: str,
    raw_meta: Any,
    now: int,
    *,
    min_interval_sec: int = AUTH_RECHECK_MIN_INTERVAL_SEC,
) -> Dict[str, Any]:
    """Compute public recheck status fields for a formatted worker dict."""
    if str(auth_state or "ok").strip().lower() != "needs_signin":
        return {"auth_recheck_requested": False, "auth_recheck_retry_after_sec": 0}
    meta = _parse_meta_dict(raw_meta)
    last_recheck = _meta_int(meta, "_auth_last_recheck_at")
    req_at = _meta_int(meta, "_auth_recheck_requested_at")
    requested = req_at > 0 and req_at >= last_recheck
    retry_after = 0 if requested else max(0, int(min_interval_sec) - max(0, int(now) - last_recheck))
    return {"auth_recheck_requested": requested, "auth_recheck_retry_after_sec": retry_after}


def apply_heartbeat_auth_state(
    existing_auth_state: str,
    meta_dict: Dict[str, Any],
    requested_auth_state: Optional[str],
    now: int,
    *,
    is_admin: bool = False,
    min_interval_sec: int = AUTH_RECHECK_MIN_INTERVAL_SEC,
) -> Tuple[str, Dict[str, Any], bool]:
    """Apply an optional heartbeat ``auth_state`` update respecting the 15m recheck throttle."""
    cur = "needs_signin" if str(existing_auth_state or "ok").strip().lower() == "needs_signin" else "ok"
    meta = dict(meta_dict or {})
    if requested_auth_state is None:
        return cur, meta, False
    req = normalize_auth_state(requested_auth_state)
    if req == "needs_signin":
        transitioned = cur != "needs_signin"
        meta["_auth_last_recheck_at"] = int(now)
        meta["_auth_recheck_requested_at"] = 0
        if transitioned:
            meta["_auth_needs_signin_at"] = int(now)
        return "needs_signin", meta, transitioned
    if cur != "needs_signin":
        return "ok", meta, False
    last_recheck = _meta_int(meta, "_auth_last_recheck_at")
    req_at = _meta_int(meta, "_auth_recheck_requested_at")
    if is_admin or (req_at > 0 and req_at >= last_recheck) or (int(now) - last_recheck) >= int(min_interval_sec):
        meta["_auth_last_recheck_at"] = int(now)
        meta["_auth_recheck_requested_at"] = 0
        return "ok", meta, False
    return "needs_signin", meta, False


def maybe_mark_auth_required_conn(
    conn: sqlite3.Connection,
    task_row: Any,
    failure_class: str,
    *,
    worker_id: str = "",
    reason: str = "",
    now: int,
) -> Optional[Tuple[str, Dict[str, Any]]]:
    """Set ``workers.auth_state='needs_signin'`` on ``auth_required`` without touching ``bench_*``."""
    if failure_class != "auth_required":
        return None
    target_wid = (worker_id or str(task_row["worker_id"] or "")).strip()
    if not target_wid:
        return None
    target_harness = str(task_row["harness"] or "custom").strip() or "custom"
    action_msg = f"Auth required (exit 78): {reason or 'sign-in required'}"[:200]
    wrow = conn.execute("SELECT * FROM workers WHERE lower(id)=lower(?)", (target_wid,)).fetchone()
    if wrow is not None:
        cur_state = str(wrow["auth_state"] or "ok").strip().lower() if "auth_state" in wrow.keys() else "ok"
        transitioned = cur_state != "needs_signin"
        meta = _parse_meta_dict(wrow["meta_json"] if "meta_json" in wrow.keys() else "{}")
        meta["_auth_last_recheck_at"] = int(now)
        meta["_auth_recheck_requested_at"] = 0
        if transitioned:
            meta["_auth_needs_signin_at"] = int(now)
        conn.execute(
            "UPDATE workers SET auth_state='needs_signin', meta_json=?, last_action=?, last_action_at=? WHERE id=?",
            (json.dumps(meta), action_msg, int(now), wrow["id"]),
        )
        if not transitioned:
            return None
        eff_wid = str(wrow["id"])
        eff_harness = str(wrow["harness"] or target_harness)
    else:
        meta = {"_auth_needs_signin_at": int(now), "_auth_last_recheck_at": int(now), "_auth_recheck_requested_at": 0}
        conn.execute(
            "INSERT INTO workers(id, hostname, harness, roles_json, fallbacks_json, status, paused, "
            "auth_state, bench_until, bench_count, started_at, last_seen_at, last_action, last_action_at, meta_json) "
            "VALUES (?, 'unknown', ?, '[\"general\"]', '[]', 'idle', 0, 'needs_signin', NULL, 0, ?, ?, ?, ?, ?)",
            (target_wid, target_harness, int(now), int(now), action_msg, int(now), json.dumps(meta)),
        )
        eff_wid = target_wid
        eff_harness = target_harness
    return ("worker.auth_required", {"worker_id": eff_wid, "harness": eff_harness, "task_id": str(task_row["id"]), "reason": (reason or "sign-in required")[:200]})


def recheck_worker_auth_conn(
    store: Any,
    conn: sqlite3.Connection,
    worker_id: str,
    *,
    now: int,
    is_admin: bool = False,
    request_only: bool = False,
    auth_state: Optional[str] = None,
    auth_ok: Optional[bool] = None,
    actor: str = "",
    min_interval_sec: int = AUTH_RECHECK_MIN_INTERVAL_SEC,
) -> Tuple[Dict[str, Any], Optional[Tuple[str, Dict[str, Any]]], str]:
    """Handle manual admin or throttled worker auth rechecks without touching ``bench_*``."""
    from board import profiles as profiles_mod

    wid = (worker_id or "").strip()
    wrow = conn.execute("SELECT * FROM workers WHERE lower(id)=lower(?)", (wid,)).fetchone()
    if wrow is None:
        raise _err(f"Worker '{wid}' not found.", 404)

    real_wid = str(wrow["id"])
    cur_state = str(wrow["auth_state"] or "ok").strip().lower() if "auth_state" in wrow.keys() else "ok"
    meta = _parse_meta_dict(wrow["meta_json"] if "meta_json" in wrow.keys() else "{}")
    event_out: Optional[Tuple[str, Dict[str, Any]]] = None

    def _fmt() -> Dict[str, Any]:
        fresh = conn.execute("SELECT * FROM workers WHERE id=?", (real_wid,)).fetchone()
        return store._format_worker(fresh, now, profile=profiles_mod.get_worker_profile_conn(conn, real_wid))

    if request_only:
        if not is_admin:
            raise _err("Only an admin token can request an immediate auth recheck.", 403)
        meta["_auth_recheck_requested_at"] = int(now)
        conn.execute(
            "UPDATE workers SET meta_json=?, last_action=?, last_action_at=? WHERE id=?",
            (json.dumps(meta), f"Auth recheck requested by {actor or 'admin'}"[:200], int(now), real_wid),
        )
        return (
            {"ok": True, "worker": _fmt(), "cleared": False, "recheck_requested": True},
            None,
            "worker.auth_recheck_requested",
        )

    if auth_state is not None and str(auth_state).strip() != "":
        target = normalize_auth_state(auth_state)
    elif auth_ok is not None:
        target = "ok" if bool(auth_ok) else "needs_signin"
    else:
        target = "ok"

    if target == "needs_signin":
        transitioned = cur_state != "needs_signin"
        meta["_auth_last_recheck_at"] = int(now)
        meta["_auth_recheck_requested_at"] = 0
        if transitioned:
            meta["_auth_needs_signin_at"] = int(now)
        conn.execute(
            "UPDATE workers SET auth_state='needs_signin', meta_json=?, last_action=?, last_action_at=? WHERE id=?",
            (json.dumps(meta), "Auth recheck failed; sign-in required"[:200], int(now), real_wid),
        )
        if transitioned:
            event_out = ("worker.auth_required", {"worker_id": real_wid, "harness": str(wrow["harness"] or "custom"), "task_id": "", "reason": "recheck failed"})
        return {"ok": True, "worker": _fmt(), "cleared": False, "recheck_requested": False}, event_out, "worker.auth_needs_signin"
    if is_admin:
        meta["_auth_last_recheck_at"] = int(now)
        meta["_auth_recheck_requested_at"] = 0
        conn.execute(
            "UPDATE workers SET auth_state='ok', meta_json=?, last_action=?, last_action_at=? WHERE id=?",
            (json.dumps(meta), f"Auth recheck cleared by {actor or 'admin'}"[:200], int(now), real_wid),
        )
        return {"ok": True, "worker": _fmt(), "cleared": True, "recheck_requested": False}, None, "worker.auth_recheck"
    last_recheck = _meta_int(meta, "_auth_last_recheck_at")
    req_at = _meta_int(meta, "_auth_recheck_requested_at")
    if cur_state == "needs_signin" and not (req_at > 0 and req_at >= last_recheck) and (int(now) - last_recheck) < int(min_interval_sec):
        retry_after = max(1, int(min_interval_sec) - max(0, int(now) - last_recheck))
        raise _err(f"Auth recheck throttled (max once per 15m); retry in {retry_after}s or trigger manual admin recheck.", 429)
    meta["_auth_last_recheck_at"] = int(now)
    meta["_auth_recheck_requested_at"] = 0
    conn.execute(
        "UPDATE workers SET auth_state='ok', meta_json=?, last_action=?, last_action_at=? WHERE id=?",
        (json.dumps(meta), "Local auth recheck passed"[:200], int(now), real_wid),
    )
    return {"ok": True, "worker": _fmt(), "cleared": True, "recheck_requested": False}, None, "worker.auth_recheck"


def handle_worker_auth_route(handler: Any, method: str, path: str, _qs: Dict[str, Any], ident: Dict[str, Any]) -> bool:
    """Handle ``POST /api/workers/<id>/recheck``."""
    if method != "POST":
        return False
    parts = path.strip("/").split("/")
    if len(parts) != 4 or parts[:2] != ["api", "workers"] or parts[3] != "recheck":
        return False
    from board.server import _parse_bool

    worker_id = unquote(parts[2])
    is_admin = bool(ident.get("admin"))
    if not is_admin:
        if ident.get("advisor") or ident.get("read_only"):
            raise _err("Advisor/read-only tokens cannot recheck worker auth.", 403)
        bound = auth_guards.get_bound_worker_id(ident)
        if bound:
            auth_guards.assert_bound_worker_id(ident, worker_id)
        elif not auth_guards.token_matches_worker(ident, worker_id):
            raise _err(f"Token is not authorized to recheck worker '{worker_id}'.", 403)

    body = handler._read_json()
    req_only = _parse_bool(body["request_only"], "request_only") if "request_only" in body else False
    auth_ok = _parse_bool(body["auth_ok"], "auth_ok") if body.get("auth_ok") not in (None, "") else None
    auth_state = str(body["auth_state"]) if body.get("auth_state") not in (None, "") else None
    actor = str(ident.get("label") or ident.get("prefix") or ident.get("harness") or "worker")
    res = handler.server.store.recheck_worker_auth(worker_id, is_admin=is_admin, request_only=req_only, auth_state=auth_state, auth_ok=auth_ok, actor=actor)
    audit_action = str(res.pop("_audit_action", "worker.auth_recheck"))
    record_audit_event(handler.server.store, action=audit_action, actor=actor, target=worker_id, client_ip=handler._client_ip(), detail={"cleared": bool(res.get("cleared")), "recheck_requested": bool(res.get("recheck_requested"))})
    handler._send_json(HTTPStatus.OK, res)
    return True


def filter_heartbeat_profile_updates(
    existing_profile: Optional[Dict[str, Any]], *, cost_model: Optional[str] = None,
    budget_pool_id: Optional[str] = None, board_access: Optional[str] = None,
) -> Dict[str, Any]:
    """Allow heartbeats to seed new profiles or tighten existing safety floors only (Ref: GBK-96207d2e)."""
    from board import profiles as profiles_mod

    allowed: Dict[str, Any] = {}
    locked = set(existing_profile.get("locked_by_human") or ()) if existing_profile is not None else set()
    if cost_model is not None and cost_model != "":
        norm_cost = profiles_mod.normalize_cost_model(cost_model)
        if "cost_model" not in locked and (
            existing_profile is None or (str(existing_profile.get("cost_model") or "flat").strip().lower() == "flat" and norm_cost == "metered")
        ):
            allowed["cost_model"] = norm_cost
    if budget_pool_id is not None:
        norm_pool = str(budget_pool_id).strip()
        if len(norm_pool) > 128:
            raise _err("budget_pool_id must be <= 128 characters.", 400)
        if norm_pool and "budget_pool_id" not in locked and (
            existing_profile is None or not str(existing_profile.get("budget_pool_id") or "").strip()
        ):
            allowed["budget_pool_id"] = norm_pool
    if board_access is not None and board_access != "":
        norm_access = profiles_mod.normalize_board_access(board_access)
        if existing_profile is None:
            allowed["board_access"] = norm_access
    return allowed


def add_worker_auth_subparsers(sub: Any) -> None:
    """Register ``agent-board worker-recheck`` CLI subcommand."""
    sp = sub.add_parser("worker-recheck", help="Recheck or clear a worker's needs_signin auth state")
    sp.add_argument("worker_id")
    sp.add_argument("--request-only", action="store_true", help="Flag worker for an immediate unthrottled recheck (admin)")
    grp = sp.add_mutually_exclusive_group()
    grp.add_argument("--auth-ok", dest="auth_ok", action="store_true", default=None, help="Report local auth check passed")
    grp.add_argument("--needs-signin", dest="auth_ok", action="store_false", help="Report local auth check failed")


def run_worker_auth_cli(args: Any, client: Any, store: Any) -> int:
    """Execute ``agent-board worker-recheck`` against HTTP API or local SQLite store."""
    payload: Dict[str, Any] = {}
    if getattr(args, "request_only", False):
        payload["request_only"] = True
    if getattr(args, "auth_ok", None) is not None:
        payload["auth_ok"] = bool(args.auth_ok)
    if client is not None:
        res = client._req("POST", f"/api/workers/{quote(args.worker_id, safe='')}/recheck", payload)
    else:
        res = store.recheck_worker_auth(args.worker_id, is_admin=True, request_only=bool(payload.get("request_only")), auth_ok=payload.get("auth_ok"), actor="local-cli")
        res.pop("_audit_action", None)
    if args.as_json:
        print(json.dumps(res, indent=2))
    else:
        w = res.get("worker") or {}
        print(f"Worker '{w.get('id', args.worker_id)}': auth_state={w.get('auth_state', 'ok')} cleared={res.get('cleared')} recheck_requested={res.get('recheck_requested')}")
    return 0
