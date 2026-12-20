#!/usr/bin/env python3
"""board/security.py — Rate limiting, redacted audit logging, enrollment DB persistence, and v13 migration.

Zero third-party dependencies (Python 3.10+ stdlib only).
Security invariants:
  - Audit logs always redact `abt_`/`abi_`/`abo_`/`abr_` tokens (> 12 chars) and `JOIN-XXXX-XXXX` codes.
  - Plaintext `handoff_token` is NEVER persisted to SQLite; `approved` rows reload as `pending`.
  - All SQLite writes use explicit `BEGIN IMMEDIATE`/`COMMIT`/`ROLLBACK` and close in `finally:`.
"""

from __future__ import annotations

import collections
import json
import math
import re
import sqlite3
import threading
import time
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9])(ab[tior]_[A-Za-z0-9_-]+)")
_JOIN_CODE_RE = re.compile(r"(?<![A-Za-z0-9])JOIN-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}(?![A-Za-z0-9])", re.IGNORECASE)

_JOIN_CODE_COLS = (
    "id, code_hash, roles_json, fallbacks_json, harness, label, "
    "require_approval, replace_tokens, created_by, created_at, expires_at"
)
_ENROLL_REQ_COLS = (
    "request_id, code, secret_hash, status, worker_id, hostname, client_ip, "
    "harness, agent_type, requested_roles_json, requested_fallbacks_json, "
    "assigned_roles_json, assigned_fallbacks_json, mem_avail_mb, meta_json, "
    "repo_dir, token_prefix, reason, created_at, last_seen_at, expires_at"
)


class SlidingRateLimiter:
    """Thread-safe per-(bucket, key) sliding-window rate limiter using monotonic time."""

    def __init__(self, *, prune_interval: int = 256, max_entries: int = 4096) -> None:
        self._lock = threading.Lock()
        self._entries: Dict[Tuple[str, str], Tuple[Deque[float], int]] = {}
        self._checks = 0
        self._prune_interval = max(1, int(prune_interval))
        self._max_entries = max(16, int(max_entries))

    def _prune_locked(self, now: float) -> None:
        for key in [k for k, (dq, win) in self._entries.items() if not dq or dq[-1] <= now - win]:
            self._entries.pop(key, None)
        if len(self._entries) > self._max_entries:
            ordered = sorted(self._entries.items(), key=lambda it: it[1][0][-1] if it[1][0] else 0.0)
            for key, _ in ordered[: len(self._entries) - self._max_entries]:
                self._entries.pop(key, None)

    def check(self, bucket: str, key: str, limit: int, window_sec: int = 60) -> Tuple[bool, int]:
        """Check and record one request; return `(allowed, retry_after_sec)`."""
        window = max(1, int(window_sec))
        max_req = int(limit)
        if max_req <= 0:
            return False, window

        now = time.monotonic()
        cutoff = now - window
        bkey = (str(bucket), str(key))

        with self._lock:
            self._checks += 1
            if self._checks >= self._prune_interval or len(self._entries) > self._max_entries:
                self._checks = 0
                self._prune_locked(now)
            entry = self._entries.get(bkey)
            if entry is None:
                dq: Deque[float] = collections.deque()
                self._entries[bkey] = (dq, window)
            else:
                dq, prev_win = entry
                if prev_win != window:
                    self._entries[bkey] = (dq, window)
            while dq and dq[0] <= cutoff:
                dq.popleft()
            if len(dq) >= max_req:
                return False, max(1, int(math.ceil((dq[0] + window) - now)))
            dq.append(now)
            return True, 0


def _mask_token(match: re.Match[str]) -> str:
    token = match.group(1)
    return token[:12] + "..." if len(token) > 12 else token


def _redact_secrets(val: Any) -> Any:
    """Recursively redact `abt_`/`abi_`/`abo_`/`abr_` tokens (> 12 chars) and `JOIN-XXXX-XXXX` codes."""
    if isinstance(val, str):
        return _JOIN_CODE_RE.sub("JOIN-***", _TOKEN_RE.sub(_mask_token, val))
    if isinstance(val, dict):
        return {(_redact_secrets(k) if isinstance(k, str) else k): _redact_secrets(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_redact_secrets(item) for item in val]
    if isinstance(val, tuple):
        return tuple(_redact_secrets(item) for item in val)
    return val


def _load_json_list(raw: Any, default: List[str]) -> List[str]:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(parsed, list):
            return [str(x) for x in parsed if str(x).strip()]
    except (ValueError, TypeError):
        pass
    return list(default)


def _load_json_dict(raw: Any) -> Dict[str, Any]:
    try:
        parsed = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(parsed, dict):
            return parsed
    except (ValueError, TypeError):
        pass
    return {}


def _run_tx(store: Optional[Any], fn: Callable[[sqlite3.Connection], Any], fallback: Any = None) -> Any:
    """Execute `fn(conn)` inside `BEGIN IMMEDIATE`/`COMMIT`/`ROLLBACK`; fail open on SQLite errors."""
    if store is None:
        return fallback
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = store._connect()
        conn.execute("BEGIN IMMEDIATE")
        result = fn(conn)
        conn.execute("COMMIT")
        return result
    except Exception:
        if conn is not None:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        return fallback
    finally:
        if conn is not None:
            conn.close()


def record_audit_event(
    store: Optional[Any],
    *,
    action: str,
    actor: str = "",
    target: str = "",
    client_ip: str = "",
    detail: Optional[Dict[str, Any]] = None,
) -> None:
    """Best-effort insert into `credential_audit_log`; fails open if store is None or unmigrated."""
    if store is None:
        return
    params = (
        str(action or "")[:128],
        str(_redact_secrets(str(actor or "")))[:128],
        str(_redact_secrets(str(target or "")))[:128],
        str(client_ip or "")[:64],
        json.dumps(_redact_secrets(detail if isinstance(detail, dict) else {}), default=str),
        int(time.time()),
    )
    _run_tx(
        store,
        lambda c: c.execute(
            "INSERT INTO credential_audit_log(action, actor, target, client_ip, detail_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            params,
        ),
    )


def list_audit_events(store: Any, *, limit: int = 100, action: str = "") -> List[Dict[str, Any]]:
    """Return newest-first audit log entries with `limit` clamped to `1..500`."""
    if store is None:
        return []
    clamped = max(1, min(500, int(limit)))
    act = str(action or "").strip()
    conn: Optional[sqlite3.Connection] = None
    try:
        conn = store._connect()
        if act:
            rows = conn.execute(
                "SELECT id, action, actor, target, client_ip, detail_json, created_at "
                "FROM credential_audit_log WHERE action = ? ORDER BY created_at DESC, id DESC LIMIT ?",
                (act, clamped),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, action, actor, target, client_ip, detail_json, created_at "
                "FROM credential_audit_log ORDER BY created_at DESC, id DESC LIMIT ?",
                (clamped,),
            ).fetchall()
        return [
            {
                "id": int(r["id"]), "action": r["action"], "actor": r["actor"],
                "target": r["target"], "client_ip": r["client_ip"],
                "detail": _load_json_dict(r["detail_json"]), "created_at": int(r["created_at"]),
            }
            for r in rows
        ]
    except sqlite3.Error:
        return []
    finally:
        if conn is not None:
            conn.close()


def save_join_code_db(store: Optional[Any], rec: Dict[str, Any]) -> None:
    """Persist a join code record (hashed code only) to SQLite; fails open if unmigrated."""
    params = (
        str(rec["id"]), str(rec["code_hash"]),
        json.dumps(list(rec.get("roles") or ["general"])),
        json.dumps(list(rec.get("fallbacks") or [])),
        str(rec.get("harness") or ""), str(rec.get("label") or ""),
        1 if rec.get("require_approval") else 0, 1 if rec.get("replace_tokens") else 0,
        str(rec.get("created_by") or ""), int(rec["created_at"]), int(rec["expires_at"]),
    )
    _run_tx(
        store,
        lambda c: c.execute(
            f"INSERT OR REPLACE INTO worker_join_codes({_JOIN_CODE_COLS}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            params,
        ),
    )


def delete_join_code_db(store: Optional[Any], code_id: str) -> None:
    """Delete a join code record from SQLite; fails open if unmigrated."""
    if not code_id:
        return
    _run_tx(store, lambda c: c.execute("DELETE FROM worker_join_codes WHERE id = ?", (str(code_id),)))


def load_join_codes_db(store: Optional[Any], now: float) -> Dict[str, Dict[str, Any]]:
    """Load unexpired join codes from SQLite and prune expired rows; fails open if unmigrated."""
    now_int = int(now)

    def _op(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
        conn.execute("DELETE FROM worker_join_codes WHERE expires_at <= ?", (now_int,))
        rows = conn.execute(
            f"SELECT {_JOIN_CODE_COLS} FROM worker_join_codes WHERE expires_at > ?", (now_int,)
        ).fetchall()
        return {
            str(r["id"]): {
                "id": str(r["id"]), "code_hash": str(r["code_hash"]),
                "roles": _load_json_list(r["roles_json"], ["general"]),
                "fallbacks": _load_json_list(r["fallbacks_json"], []),
                "harness": str(r["harness"] or ""), "label": str(r["label"] or ""),
                "require_approval": bool(r["require_approval"]),
                "replace_tokens": bool(r["replace_tokens"]),
                "created_by": str(r["created_by"] or ""),
                "created_at": float(r["created_at"]), "expires_at": float(r["expires_at"]),
            }
            for r in rows
        }

    return _run_tx(store, _op, fallback={})


def save_enroll_request_db(store: Optional[Any], rec: Dict[str, Any]) -> None:
    """Persist an enrollment request to SQLite. NEVER persists `handoff_token`."""
    mem_raw = rec.get("mem_avail_mb")
    meta = rec.get("meta") if isinstance(rec.get("meta"), dict) else {}
    params = (
        str(rec["request_id"]), str(rec["code"]),
        str(rec.get("claim_secret_hash") or rec.get("secret_hash") or ""),
        str(rec.get("status") or "pending"), str(rec["worker_id"]),
        str(rec.get("hostname") or "unknown"), str(rec.get("client_ip") or ""),
        str(rec.get("harness") or "custom"), str(rec.get("agent_type") or "cli"),
        json.dumps(list(rec.get("requested_roles") or ["general"])),
        json.dumps(list(rec.get("requested_fallbacks") or [])),
        json.dumps(list(rec.get("assigned_roles") or [])),
        json.dumps(list(rec.get("assigned_fallbacks") or [])),
        int(mem_raw) if mem_raw is not None else None,
        json.dumps(meta, default=str), str(rec.get("repo_dir") or ""),
        str(rec.get("token_prefix") or ""), str(rec.get("reason") or ""),
        int(rec["created_at"]), int(rec["last_seen_at"]), int(rec["expires_at"]),
    )
    _run_tx(
        store,
        lambda c: c.execute(
            f"INSERT OR REPLACE INTO enrollment_requests({_ENROLL_REQ_COLS}) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            params,
        ),
    )


def delete_enroll_request_db(store: Optional[Any], request_id: str) -> None:
    """Delete an enrollment request from SQLite; fails open if unmigrated."""
    if not request_id:
        return
    _run_tx(store, lambda c: c.execute("DELETE FROM enrollment_requests WHERE request_id = ?", (str(request_id),)))


def load_enroll_requests_db(store: Optional[Any], now: float) -> Dict[str, Dict[str, Any]]:
    """Load unexpired enrollment requests; reverts `approved` rows to `pending` (RAM token gone)."""
    now_int = int(now)

    def _op(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
        conn.execute("DELETE FROM enrollment_requests WHERE expires_at <= ?", (now_int,))
        rows = conn.execute(
            f"SELECT {_ENROLL_REQ_COLS} FROM enrollment_requests WHERE expires_at > ?", (now_int,)
        ).fetchall()
        out: Dict[str, Dict[str, Any]] = {}
        for r in rows:
            status = str(r["status"] or "pending")
            token_prefix = str(r["token_prefix"] or "")
            if status == "approved":
                status, token_prefix = "pending", ""
            out[str(r["request_id"])] = {
                "request_id": str(r["request_id"]), "code": str(r["code"]),
                "claim_secret_hash": str(r["secret_hash"]), "status": status,
                "worker_id": str(r["worker_id"]), "hostname": str(r["hostname"] or "unknown"),
                "client_ip": str(r["client_ip"] or ""), "harness": str(r["harness"] or "custom"),
                "agent_type": str(r["agent_type"] or "cli"),
                "requested_roles": _load_json_list(r["requested_roles_json"], ["general"]),
                "requested_fallbacks": _load_json_list(r["requested_fallbacks_json"], []),
                "assigned_roles": _load_json_list(r["assigned_roles_json"], []),
                "assigned_fallbacks": _load_json_list(r["assigned_fallbacks_json"], []),
                "mem_avail_mb": int(r["mem_avail_mb"]) if r["mem_avail_mb"] is not None else None,
                "meta": _load_json_dict(r["meta_json"]), "repo_dir": str(r["repo_dir"] or ""),
                "token_prefix": token_prefix, "reason": str(r["reason"] or ""),
                "created_at": float(r["created_at"]), "last_seen_at": float(r["last_seen_at"]),
                "expires_at": float(r["expires_at"]),
            }
        return out

    return _run_tx(store, _op, fallback={})


def apply_migration_v13(conn: sqlite3.Connection) -> None:
    """Idempotent v13 schema migration: task/schedule routing fields, enrollment tables, and audit log."""
    task_cols = {row[1] for row in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    if task_cols:
        for col, ddl in (
            ("parent_id", "TEXT"),
            ("model_tier", "TEXT NOT NULL DEFAULT 'auto'"),
            ("thinking_level", "TEXT NOT NULL DEFAULT 'auto'"),
        ):
            if col not in task_cols:
                conn.execute(f"ALTER TABLE tasks ADD COLUMN {col} {ddl}")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_tasks_parent ON tasks(parent_id)")

    sched_cols = {row[1] for row in conn.execute("PRAGMA table_info(schedules)").fetchall()}
    if sched_cols:
        for col, ddl in (
            ("model_tier", "TEXT NOT NULL DEFAULT 'auto'"),
            ("thinking_level", "TEXT NOT NULL DEFAULT 'auto'"),
        ):
            if col not in sched_cols:
                conn.execute(f"ALTER TABLE schedules ADD COLUMN {col} {ddl}")

    conn.execute(
        """CREATE TABLE IF NOT EXISTS worker_join_codes (
            id TEXT PRIMARY KEY, code_hash TEXT NOT NULL,
            roles_json TEXT NOT NULL, fallbacks_json TEXT NOT NULL,
            harness TEXT NOT NULL DEFAULT '', label TEXT NOT NULL DEFAULT '',
            require_approval INTEGER NOT NULL DEFAULT 0, replace_tokens INTEGER NOT NULL DEFAULT 0,
            created_by TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS enrollment_requests (
            request_id TEXT PRIMARY KEY, code TEXT NOT NULL, secret_hash TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending', worker_id TEXT NOT NULL,
            hostname TEXT NOT NULL DEFAULT 'unknown', client_ip TEXT NOT NULL DEFAULT '',
            harness TEXT NOT NULL DEFAULT 'custom', agent_type TEXT NOT NULL DEFAULT 'cli',
            requested_roles_json TEXT NOT NULL, requested_fallbacks_json TEXT NOT NULL,
            assigned_roles_json TEXT NOT NULL, assigned_fallbacks_json TEXT NOT NULL,
            mem_avail_mb INTEGER, meta_json TEXT NOT NULL DEFAULT '{}',
            repo_dir TEXT NOT NULL DEFAULT '', token_prefix TEXT NOT NULL DEFAULT '',
            reason TEXT NOT NULL DEFAULT '', created_at INTEGER NOT NULL,
            last_seen_at INTEGER NOT NULL, expires_at INTEGER NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS credential_audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, action TEXT NOT NULL,
            actor TEXT NOT NULL DEFAULT '', target TEXT NOT NULL DEFAULT '',
            client_ip TEXT NOT NULL DEFAULT '', detail_json TEXT NOT NULL DEFAULT '{}',
            created_at INTEGER NOT NULL
        )"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_created ON credential_audit_log(created_at DESC)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_join_codes_exp ON worker_join_codes(expires_at)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_enroll_req_exp ON enrollment_requests(expires_at)")
