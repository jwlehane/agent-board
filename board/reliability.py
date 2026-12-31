#!/usr/bin/env python3
"""board/reliability.py — v0.2.0 headless exit guard, HTTP 401/403 quarantine, sticky needs_input & disk health (stdlib only).

Centralizes reliability and dispatch guardrails so core modules stay within LINT_BUDGET.md ceilings:
  - Spec 1: Post-exit `incomplete_exit` run state verification, retry diagnostic context injection,
            and `max_auto_retries = 2` cap -> `blocked` (`failure_class='incomplete_exit_limit'`).
  - Spec 2: Server-side `/claim` token-role & ACL filtering plus `(task_id, worker_id)` quarantine on
            HTTP 401/403 (`auth_blocked` / `auth_mismatch`) until token scopes or card roles change.
  - Spec 3: `card.requires` <-> `worker.capabilities` subset matching & sticky `needs_input` lock
            (with optional `auto_unblock_on_comment` on human comments).
  - Spec 4: Host resource `degraded_reason` (`disk_low`) persistence and Today health surfacing.

Provenance: Assisted by Google Antigravity (Gemini Carbon (High)) · 2026-12-31 · Ref: GBK-b9830292
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import re
import sqlite3
import threading
import time
from typing import Any, Dict, Iterable, Iterator, List, Optional, Set, Tuple

from board import hygiene_and_reroute as hr_mod, profiles as profiles_mod

DEFAULT_MAX_AUTO_RETRIES = 2
VALID_DEGRADED_REASONS = ("", "disk_low", "low_mem", "avmc_pressure", "auth_mismatch")
VALID_DEGRADED_REASON_SET = frozenset(VALID_DEGRADED_REASONS)
AUTO_UNBLOCK_COMMENT_ENV = "AGENT_BOARD_AUTO_UNBLOCK_ON_COMMENT"
_CLAIM_TLS = threading.local()


@contextmanager
def bind_inline_claim_capabilities(conn: sqlite3.Connection, worker_id: str, capabilities: Any) -> Iterator[None]:
    """Bind inline `/claim` capabilities on thread-local state so nested eligibility checks see them."""
    wid = (worker_id or "").strip().lower()
    if capabilities is None or not wid:
        yield
        return
    bag: Dict[Tuple[int, str], Set[str]] = getattr(_CLAIM_TLS, "caps", None) or {}
    _CLAIM_TLS.caps = bag
    key = (id(conn), wid)
    prev = bag.get(key)
    bag[key] = set(profiles_mod.normalize_cap_list(capabilities, "capabilities"))
    try:
        yield
    finally:
        if prev is None:
            bag.pop(key, None)
        else:
            bag[key] = prev


def _err(msg: str, status_code: int = 400) -> Exception:
    from board.store import BoardError

    return BoardError(msg, status_code)


def _row_get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    try:
        return obj[key] if key in obj.keys() else default
    except (AttributeError, KeyError, IndexError):
        return default


def normalize_degraded_reason(val: Any) -> str:
    """Validate and normalize a worker `degraded_reason` value."""
    s = "" if val is None else str(val).strip().lower()
    if s not in VALID_DEGRADED_REASON_SET:
        raise _err(
            f"Invalid degraded_reason '{val}'. Must be one of: '', disk_low, low_mem, avmc_pressure, auth_mismatch.",
            400,
        )
    return s


def auto_unblock_on_comment_enabled(explicit: Optional[bool] = None, store: Any = None) -> bool:
    """Return True when human comments automatically unlock sticky `needs_input` cards."""
    if explicit is not None:
        return bool(explicit)
    store_flag = getattr(store, "auto_unblock_on_comment", None)
    if store_flag is not None:
        return bool(store_flag)
    return os.environ.get(AUTO_UNBLOCK_COMMENT_ENV, "").strip().lower() in ("1", "true", "yes", "on")


def merge_card_requires(
    requires: Any = None,
    required_capabilities: Any = None,
    *,
    has_requires: bool = False,
    has_required_capabilities: bool = False,
) -> Optional[List[str]]:
    """Normalize and merge `requires` and `required_capabilities` inputs into a canonical slug list."""
    if not has_requires and not has_required_capabilities and requires is None and required_capabilities is None:
        return None
    out: List[str] = []
    for raw, field in ((requires, "requires"), (required_capabilities, "required_capabilities")):
        if raw is None:
            continue
        for slug in profiles_mod.normalize_cap_list(raw, field):
            if slug not in out:
                out.append(slug)
    return out


def extract_body_requires(body: Dict[str, Any]) -> Tuple[bool, Optional[List[str]]]:
    """Extract `(present, normalized_caps)` from an HTTP/MCP payload supporting `requires` and `required_capabilities`."""
    has_req = "requires" in body
    has_rc = "required_capabilities" in body or "required_capabilities_json" in body
    if not has_req and not has_rc:
        return False, None
    raw_rc = body.get("required_capabilities") if "required_capabilities" in body else body.get("required_capabilities_json")
    merged = merge_card_requires(
        body.get("requires") if has_req else None,
        raw_rc if has_rc else None,
        has_requires=has_req,
        has_required_capabilities=has_rc,
    )
    return True, (merged or [])


def parse_worker_capabilities(row_or_val: Any) -> List[str]:
    """Decode `workers.capabilities_json` or a raw capabilities list/string."""
    if isinstance(row_or_val, (list, tuple, set, str)):
        return profiles_mod._parse_json_list(row_or_val)
    raw = _row_get(row_or_val, "capabilities_json", None)
    if raw is None:
        raw = _row_get(row_or_val, "capabilities", "[]")
    return profiles_mod._parse_json_list(raw)


def get_worker_reported_capabilities_conn(
    conn: sqlite3.Connection, worker_id: str, inline_capabilities: Any = None,
) -> Set[str]:
    """Return capabilities declared by `worker_id` on heartbeat/registration plus optional inline claim caps."""
    caps: Set[str] = set()
    if inline_capabilities is not None:
        caps.update(profiles_mod.normalize_cap_list(inline_capabilities, "capabilities"))
    wid = (worker_id or "").strip()
    if wid:
        tls_bag = getattr(_CLAIM_TLS, "caps", None)
        if isinstance(tls_bag, dict) and (id(conn), wid.lower()) in tls_bag:
            caps.update(tls_bag[(id(conn), wid.lower())])
    if wid and profiles_mod._has_table(conn, "workers"):
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(workers)").fetchall()}
        if "capabilities_json" in cols:
            wrow = conn.execute("SELECT capabilities_json FROM workers WHERE lower(id)=lower(?)", (wid,)).fetchone()
            if wrow and wrow[0]:
                caps.update(profiles_mod._parse_json_list(wrow[0]))
    return caps


# ----------------------------------------------------------------------
# Spec 3.2: Sticky `needs_input` Lock & `auto_unblock_on_comment`
# ----------------------------------------------------------------------
def is_headless_pull_worker_identity_conn(
    conn: sqlite3.Connection,
    identity: Optional[Dict[str, Any]],
) -> bool:
    """Return True if `identity` is an autonomous/headless worker token (never human/admin)."""
    if not identity or identity.get("human") or identity.get("admin"):
        return False
    if str(identity.get("bound_worker_id") or "").strip():
        return True
    if identity.get("orchestrator"):
        return False
    lbl = str(identity.get("label") or "").strip()
    if lbl and profiles_mod._has_table(conn, "workers"):
        wrow = conn.execute(
            "SELECT agent_type, pull_mode FROM workers WHERE lower(id)=lower(?)",
            (lbl,),
        ).fetchone()
        if wrow is not None:
            atype = str(_row_get(wrow, "agent_type", "cli") or "cli").strip().lower()
            pm = str(_row_get(wrow, "pull_mode", "auto") or "auto").strip().lower()
            if atype == "cli" and pm == "auto":
                return True
    return False


def assert_can_unblock_task(store: Any, identity: Optional[Dict[str, Any]], task: Dict[str, Any]) -> None:
    """Refuse headless pull-worker unblocks (or unarchive->ready) on sticky `needs_input` cards (HTTP 403)."""
    if str(task.get("status") or "") not in ("blocked", "archived"):
        return
    if str(task.get("block_kind") or "") != "needs_input" and not bool(task.get("needs_input_locked")):
        return
    conn = store._connect()
    try:
        if is_headless_pull_worker_identity_conn(conn, identity):
            raise _err(
                "Task is locked in sticky needs_input awaiting human input; automatic headless workers cannot unblock it.",
                403,
            )
    finally:
        conn.close()


def is_human_comment_identity_conn(
    conn: sqlite3.Connection,
    identity: Optional[Dict[str, Any]],
) -> bool:
    """Return True when a comment author is a human (human token, local Web UI admin, or local CLI)."""
    if identity is None:
        return True
    if identity.get("advisor") or str(identity.get("bound_worker_id") or "").strip():
        return False
    if identity.get("human") or str(identity.get("prefix") or "") == "local-admin":
        return True
    return False


def maybe_auto_unblock_on_comment_conn(
    store: Any,
    conn: sqlite3.Connection,
    task_row: sqlite3.Row,
    *,
    author: str,
    is_human_comment: bool,
    auto_unblock_enabled: bool,
    now: int,
) -> Tuple[bool, Optional[Tuple[str, Dict[str, Any]]]]:
    """Atomically unlock and requeue a sticky `needs_input` card when a human comments and `auto_unblock_on_comment` is enabled."""
    if not auto_unblock_enabled or not is_human_comment:
        return False, None
    keys = set(task_row.keys())
    locked = int(task_row["needs_input_locked"] or 0) if "needs_input_locked" in keys else 0
    if str(task_row["status"] or "") != "blocked" or (str(task_row["block_kind"] or "") != "needs_input" and not locked):
        return False, None
    tid = str(task_row["id"])
    clear_lock_sql = ", needs_input_locked=0" if "needs_input_locked" in keys else ""
    conn.execute(
        f"UPDATE tasks SET status='ready', block_kind=NULL, block_reason=NULL, failure_class=NULL, "
        f"lease_expires_at=NULL{clear_lock_sql}, updated_at=?, status_changed_at=? WHERE id=?",
        (now, now, tid),
    )
    conn.execute(
        "UPDATE runs SET ended_at=?, outcome='requeued' WHERE task_id=? AND ended_at IS NULL",
        (now, tid),
    )
    store._log_event(conn, tid, "auto_unblocked_on_comment", {"author": author})
    return True, (
        "task.unblocked",
        {
            "task_id": tid,
            "title": task_row["title"],
            "role": task_row["role"],
            "author": author,
            "note": "Auto-unblocked on human comment",
        },
    )


# ----------------------------------------------------------------------
# Spec 1: Post-Exit `incomplete_exit` Verification & 2-Retry Cap
# ----------------------------------------------------------------------
def record_incomplete_exit_conn(
    store: Any,
    conn: sqlite3.Connection,
    task_id: str,
    *,
    run_id: Optional[int],
    worker_id: str = "",
    harness: str = "",
    author: str = "worker",
    last_message: str = "",
    bg_task_count: int = 0,
    log_tail: str = "",
    exit_code: int = 0,
    max_auto_retries: int = DEFAULT_MAX_AUTO_RETRIES,
) -> Tuple[Dict[str, Any], Optional[Tuple[str, Dict[str, Any]]]]:
    """Verify post-run card state; log `incomplete_exit`, requeue with context up to `max_auto_retries`, else block."""
    store._sweep_expired_leases(conn)
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise _err(f"Task '{task_id}' not found.", 404)
    if str(row["status"] or "") != "running":
        return {
            "ok": True,
            "task_id": task_id,
            "status": str(row["status"]),
            "already_transitioned": True,
        }, None

    if run_id is not None or worker_id:
        store._verify_run_ownership_conn(conn, row, run_id=run_id, worker_id=worker_id)

    cap = max(0, min(10, int(max_auto_retries)))
    bg_cnt = max(0, int(bg_task_count or 0))
    now = int(time.time())
    eff_wid = (worker_id or str(row["worker_id"] or "") or author or "worker").strip()
    eff_h = (harness or str(row["harness"] or "") or "custom").strip()

    clean_msg = re.sub(
        r"\s+", " ", hr_mod.strip_url_query_strings(hr_mod.redact_secrets_s9(last_message or ""))
    ).strip()[:400]
    clean_tail = hr_mod.sanitize_log_tail(log_tail)
    if not clean_msg and clean_tail:
        last_ln = next((ln.strip() for ln in reversed(clean_tail.splitlines()) if ln.strip()), "")
        clean_msg = last_ln[:400]

    reset_row = conn.execute(
        "SELECT COALESCE(MAX(id), 0) FROM events "
        "WHERE task_id=? AND kind IN ('requeued', 'unarchived', 'auto_unblocked_on_comment')",
        (task_id,),
    ).fetchone()
    since_id = int(reset_row[0] or 0) if reset_row else 0
    prior_cnt = int(
        conn.execute(
            "SELECT COUNT(*) FROM events WHERE task_id=? AND kind='incomplete_exit' AND id > ?",
            (task_id, since_id),
        ).fetchone()[0]
    )
    attempt_num = prior_cnt + 1

    diag_header = (
        f"incomplete_exit (attempt {attempt_num}/{cap + 1}, active_bg_tasks={bg_cnt}, exit={int(exit_code)})"
        + (f": {clean_msg}" if clean_msg else "")
    )
    run_notes = (f"{diag_header}\n\n{clean_tail}" if clean_tail else diag_header)[: hr_mod.RUN_NOTES_MAX_CHARS]
    if run_id is not None:
        conn.execute(
            "UPDATE runs SET ended_at=?, outcome='incomplete_exit', notes=? WHERE id=? AND task_id=?",
            (now, run_notes, int(run_id), task_id),
        )
    else:
        conn.execute(
            "UPDATE runs SET ended_at=?, outcome='incomplete_exit', notes=? WHERE task_id=? AND ended_at IS NULL",
            (now, run_notes, task_id),
        )

    store._log_event(
        conn,
        task_id,
        "incomplete_exit",
        {
            "attempt": attempt_num,
            "max_auto_retries": cap,
            "bg_task_count": bg_cnt,
            "last_message": clean_msg[:240],
            "worker_id": eff_wid,
            "harness": eff_h,
            "exit_code": int(exit_code),
        },
        run_id,
    )

    row_keys = set(row.keys())
    if prior_cnt < cap:
        conn.execute(
            "UPDATE tasks SET status='ready', worker_id=NULL, harness=NULL, claim_principal=NULL, "
            "lease_expires_at=NULL, block_kind=NULL, block_reason=NULL, failure_class='incomplete_exit', "
            "updated_at=?, status_changed_at=? WHERE id=?",
            (now, now, task_id),
        )
        cmt = (
            f"[Incomplete exit: retry {attempt_num}/{cap}] Worker '{eff_wid}' ({eff_h}) exited without "
            f"transitioning card (active_bg_tasks={bg_cnt}). Requeued with prior-run diagnostic context."
        )
        conn.execute(
            "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (task_id, author or eff_wid, cmt, now),
        )
        return {
            "ok": True,
            "task_id": task_id,
            "status": "ready",
            "outcome": "incomplete_exit",
            "retry_scheduled": True,
            "retry_count": attempt_num,
            "max_auto_retries": cap,
            "bg_task_count": bg_cnt,
            "last_message": clean_msg,
        }, None

    block_reason = (
        f"incomplete_exit_limit: Worker '{eff_wid}' ({eff_h}) exited {attempt_num} time(s) without transitioning "
        f"card (max_auto_retries={cap}, active_bg_tasks={bg_cnt})."
    )[: hr_mod.BLOCK_REASON_WITH_TAIL_MAX_CHARS]
    lock_sql = ", needs_input_locked=1" if "needs_input_locked" in row_keys else ""
    conn.execute(
        f"UPDATE tasks SET status='blocked', block_kind='needs_input', block_reason=?, "
        f"failure_class='incomplete_exit_limit', lease_expires_at=NULL{lock_sql}, "
        f"updated_at=?, status_changed_at=? WHERE id=?",
        (block_reason, now, now, task_id),
    )
    conn.execute(
        "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
        (task_id, author or eff_wid, f"[Blocked: needs_input] {block_reason}", now),
    )
    store._log_event(
        conn,
        task_id,
        "blocked",
        {
            "kind": "needs_input",
            "reason": "incomplete_exit_limit",
            "detail": block_reason[:200],
            "author": author or eff_wid,
            "failure_class": "incomplete_exit_limit",
        },
        run_id,
    )
    ev = (
        "task.blocked",
        {
            "task_id": task_id,
            "title": row["title"],
            "role": row["role"],
            "author": author or eff_wid,
            "kind": "needs_input",
            "reason": block_reason,
            "failure_class": "incomplete_exit_limit",
        },
    )
    return {
        "ok": True,
        "task_id": task_id,
        "status": "blocked",
        "block_kind": "needs_input",
        "failure_class": "incomplete_exit_limit",
        "reason": "incomplete_exit_limit",
        "block_reason": block_reason,
        "outcome": "incomplete_exit",
        "retry_scheduled": False,
        "retry_count": prior_cnt,
        "max_auto_retries": cap,
        "bg_task_count": bg_cnt,
        "last_message": clean_msg,
    }, ev


def get_prior_incomplete_exit_conn(
    conn: sqlite3.Connection,
    task_id: str,
    *,
    max_auto_retries: int = DEFAULT_MAX_AUTO_RETRIES,
) -> Optional[Dict[str, Any]]:
    """Return prior `incomplete_exit` diagnostic payload for retry prompt injection, or None."""
    if not task_id:
        return None
    reset_row = conn.execute(
        "SELECT COALESCE(MAX(id), 0) FROM events "
        "WHERE task_id=? AND kind IN ('requeued', 'unarchived', 'auto_unblocked_on_comment')",
        (task_id,),
    ).fetchone()
    since_id = int(reset_row[0] or 0) if reset_row else 0
    ev_rows = conn.execute(
        "SELECT payload FROM events WHERE task_id=? AND kind='incomplete_exit' AND id > ? ORDER BY id DESC",
        (task_id, since_id),
    ).fetchall()
    if not ev_rows:
        return None
    cnt = len(ev_rows)
    try:
        latest = json.loads(ev_rows[0]["payload"] or "{}")
        if not isinstance(latest, dict):
            latest = {}
    except ValueError:
        latest = {}
    cap = int(latest.get("max_auto_retries") if latest.get("max_auto_retries") is not None else max_auto_retries)
    bg_cnt = int(latest.get("bg_task_count") or 0)
    last_msg = str(latest.get("last_message") or "").strip()
    last_wid = str(latest.get("worker_id") or "").strip()
    note = (
        f"PRIOR RUN INCOMPLETE EXIT (retry {cnt}/{max(cnt, cap)}): The previous headless run exited without "
        f"transitioning this card out of running (active_background_tasks={bg_cnt}"
        + (f", last_assistant_output={last_msg!r}" if last_msg else "")
        + "). Do NOT yield your turn while any background command or task is running; execute tests/builds "
          "synchronously and run complete, handoff, or block before emitting your final message."
    )
    return {
        "retry_number": cnt,
        "max_auto_retries": max(cnt, cap),
        "bg_task_count": bg_cnt,
        "last_message": last_msg,
        "worker_id": last_wid,
        "diagnostic_note": note,
    }


# ----------------------------------------------------------------------
# Spec 2: Server-Side Claim Filtering & `(task_id, worker_id)` Quarantine
# ----------------------------------------------------------------------
def token_allowed_roles_for_identity(store: Any, identity: Optional[Dict[str, Any]]) -> Optional[List[str]]:
    """Return expanded allowed role list for `/claim` (`['*']` for admin/wildcard; `None` only when `identity is None`)."""
    if identity is None:
        return None
    if identity.get("admin"):
        return ["*"]
    raw = [str(r).strip() for r in (identity.get("roles") or []) if str(r).strip()]
    if "*" in raw:
        return ["*"]
    return store.expand_role_aliases(raw) if raw else []


def _canonical_scope_signature_conn(
    conn: sqlite3.Connection,
    token_roles: Optional[Iterable[str]],
) -> List[str]:
    if token_roles is None:
        return ["*"]
    items = [str(r).strip().lower() for r in token_roles if str(r).strip()]
    if "*" in items:
        return ["*"]
    return sorted({profiles_mod._resolve_lane_safe(conn, r) for r in items})


def is_card_authorized_for_token_conn(
    conn: sqlite3.Connection,
    row: Any,
    *,
    token_allowed_roles: Optional[Iterable[str]] = None,
    bound_worker_id: Optional[str] = None,
    is_direct_pin: bool = False,
) -> bool:
    """Return True if the authenticated worker token is permitted to claim `row`."""
    if token_allowed_roles is None:
        return True
    allowed_canon = set(_canonical_scope_signature_conn(conn, token_allowed_roles))
    if "*" in allowed_canon:
        return True
    card_canon = profiles_mod._resolve_lane_safe(conn, str(_row_get(row, "role", "general") or "general"))
    if card_canon in allowed_canon:
        return True
    if not is_direct_pin:
        return False
    # Bound pull-worker tokens (`bound_worker_id` set) cannot claim out-of-scope direct pins that would 403.
    if str(bound_worker_id or "").strip():
        return False
    return True


def is_worker_quarantined_conn(
    conn: sqlite3.Connection,
    task_row: Any,
    worker_id: str,
    *,
    token_allowed_roles: Optional[Iterable[str]] = None,
    principal: str = "",
) -> bool:
    """Return True if `(task_id, worker_id)` is quarantined (auto-clearing if card role or token scopes changed)."""
    wid_low = (worker_id or "").strip().lower()
    tid = str(_row_get(task_row, "id", "") or "").strip()
    if not wid_low or not tid or not profiles_mod._has_table(conn, "worker_card_quarantine"):
        return False
    qrow = conn.execute(
        "SELECT * FROM worker_card_quarantine WHERE task_id=? AND lower(worker_id)=?",
        (tid, wid_low),
    ).fetchone()
    if qrow is None:
        return False

    cur_role = profiles_mod._resolve_lane_safe(conn, str(_row_get(task_row, "role", "general") or "general"))
    q_role = str(qrow["card_role"] or "").strip().lower()
    if q_role and q_role != cur_role:
        clear_quarantine_for_task_conn(conn, tid, worker_id=wid_low)
        return False

    cur_sig = _canonical_scope_signature_conn(conn, token_allowed_roles)
    if "*" in cur_sig or cur_role in cur_sig:
        try:
            q_sig = sorted(set(profiles_mod._parse_json_list(qrow["token_roles_json"])))
        except Exception:
            q_sig = []
        q_pref = str(qrow["token_prefix"] or "").strip()
        cur_pref = (principal or "").strip()
        if token_allowed_roles is not None and (cur_sig != q_sig or (cur_pref and q_pref and cur_pref != q_pref)):
            clear_quarantine_for_task_conn(conn, tid, worker_id=wid_low)
            return False

    return True


def filter_claimable_for_worker_conn(
    conn: sqlite3.Connection, rows: List[sqlite3.Row], worker_id: str, *,
    is_direct_pin: bool = False, token_allowed_roles: Optional[Iterable[str]] = None,
    bound_worker_id: Optional[str] = None, principal: str = "",
) -> List[sqlite3.Row]:
    """Filter candidate ready rows against token role ACLs and `(task_id, worker_id)` 401/403 quarantine."""
    return [
        row for row in rows
        if is_card_authorized_for_token_conn(conn, row, token_allowed_roles=token_allowed_roles, bound_worker_id=bound_worker_id, is_direct_pin=is_direct_pin)
        and not is_worker_quarantined_conn(conn, row, worker_id, token_allowed_roles=token_allowed_roles, principal=principal)
    ]


from board.reliability_routes import (  # noqa: E402,F401
    ReliabilityStoreMixin, add_reliability_subparsers, clear_quarantine_for_task_conn,
    degraded_worker_health_items, handle_reliability_route, list_task_quarantined_workers_conn,
    list_worker_quarantines_conn, maybe_auto_quarantine_on_http_403, quarantine_worker_card_conn, run_reliability_cli,
)
