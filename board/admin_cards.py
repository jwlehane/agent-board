#!/usr/bin/env python3
"""board/admin_cards.py — S14 admin-on-approved-cards gate, standing policies, audit helpers & N15.

Stdlib-only S14 implementation: orthogonal ``needs_admin`` gate (owner ``abt_*`` token with
``human=True AND admin=True``, canonical full-card hash), human-locked
``worker_profiles.admin_policy_json`` (default-deny), append-only ``admin_runs`` audit trail,
read-only sudo I/O / ``auditd`` parsers, and deterministic NOC check **N15**.

Provenance:
- Assistant Involvement: Assisted by Google Antigravity
- Models: Gemini Neon (High) [planning], Gemini Helium (High) [execution]
- Date: 2026-12-30
- Ref: GBK-aba45f39
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from board import installs as installs_mod, profiles as profiles_mod
from board.installs import _compact_json, _err, _row_get
from board.profiles import _parse_bool_flag as _parse_bool

ADMIN_HASH_DOMAIN = "agent-board:s14:v1\0"
ADMIN_APPROVAL_TTL_SEC = 7 * 86400
VALID_ADMIN_RECEIPT_OUTCOMES = frozenset({"ok", "success", "completed", "failed", "blocked", "timeout", "unverified"})
VERIFIED_AUDIT_REF_PREFIXES = ("sudo-io:", "auditd:", "root-log:", "sha256:")
_ALLOWED_POLICY_KEYS = frozenset({"enabled", "lanes", "allowed_lanes", "allow_all_lanes", "allow_agent_origin", "mode", "note"})
_VALID_POLICY_MODES = frozenset({"deny", "lanes", "all", "worker"})
_LANE_SLUG_RE = re.compile(r"^(?:\*|[a-z0-9][a-z0-9._-]{0,63})$", re.ASCII)
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$", re.ASCII)
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$", re.ASCII)
_AUDIT_MSG_RE = re.compile(r"msg=audit\(([0-9]+(?:\.[0-9]+)?):([0-9]+)\):")
_KV_QUOTED_RE = re.compile(r'([A-Za-z0-9_]+)="([^"]*)"')
_KV_BARE_RE = re.compile(r"\b([A-Za-z0-9_]+)=([^\s\"']+)")
_BAD_REF_VALUES = frozenset({"", "none", "null", "missing", "unverified", "n/a", "na", "unknown", "pending"})
_SECRET_RE = re.compile(r"\b(ab[torw]_[A-Za-z0-9_-]{6,}|gh[pousr]_[A-Za-z0-9_]{10,}|sk-[A-Za-z0-9_-]{10,}|AIza[0-9A-Za-z_-]{10,})\b")
_KV_SECRET_RE = re.compile(r"((?:[A-Za-z0-9_]*_)?(?:TOKEN|API_KEY|SECRET_KEY|ACCESS_KEY|SECRET|PASSWORD|PASSWD)=)[^\s'\"]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"(\bBearer\s+)[^\s'\"]+", re.IGNORECASE)


def _redact_text(text: str, limit: int = 2000) -> str:
    s = _KV_SECRET_RE.sub(r"\1[REDACTED]", _BEARER_RE.sub(r"\1[REDACTED]", _SECRET_RE.sub("[REDACTED]", installs_mod.strip_query_urls(str(text or "")))))
    return s[:limit]

def is_owner_admin_approver(ident: Optional[Dict[str, Any]], auth_header: Optional[str] = None) -> bool:
    """True only for cryptographic ``abt_*`` owner tokens with human=True AND admin=True."""
    return installs_mod.is_owner_install_approver(ident, auth_header)

def _normalize_lane_list(val: Any, field: str) -> List[str]:
    if val is None or val == "":
        return []
    if isinstance(val, str):
        raw_items = [p.strip().lower() for p in val.split(",") if p.strip()]
    elif isinstance(val, (list, tuple, set)):
        raw_items = []
        for item in val:
            if not isinstance(item, str):
                raise _err(f"admin_policy '{field}' entries must be strings.", 400)
            if item.strip():
                raw_items.append(item.strip().lower())
    else:
        raise _err(f"admin_policy '{field}' must be a list or comma-separated string.", 400)
    out: List[str] = []
    for slug in raw_items:
        if not _LANE_SLUG_RE.match(slug):
            raise _err(f"Invalid lane '{slug}' in admin_policy.{field}.", 400)
        if slug not in out:
            out.append(slug)
    return out

def normalize_admin_policy(val: Any) -> Dict[str, Any]:
    """Validate and normalize a human-locked ``worker_profiles.admin_policy`` object."""
    if val is None or val == "":
        return {}
    if isinstance(val, str):
        try:
            val = json.loads(val)
        except ValueError as exc:
            raise _err("admin_policy must be a valid JSON object.", 400) from exc
    if not isinstance(val, dict):
        raise _err("admin_policy must be a JSON object.", 400)
    if not val:
        return {}
    extra = set(val.keys()) - _ALLOWED_POLICY_KEYS
    if extra:
        raise _err(f"Unknown admin_policy field(s): {', '.join(sorted(extra))}.", 400)
    mode = str(val.get("mode") or "").strip().lower()
    if mode and mode not in _VALID_POLICY_MODES:
        raise _err(f"Invalid admin_policy.mode '{mode}'. Must be one of: {', '.join(sorted(_VALID_POLICY_MODES))}.", 400)
    lanes: List[str] = []
    for k in ("lanes", "allowed_lanes"):
        if k in val:
            lanes.extend(s for s in _normalize_lane_list(val.get(k), k) if s not in lanes)
    allow_all = (_parse_bool(val["allow_all_lanes"], "admin_policy.allow_all_lanes") if "allow_all_lanes" in val else False) or ("*" in lanes) or (mode in ("all", "worker"))
    allow_agent_origin = _parse_bool(val["allow_agent_origin"], "admin_policy.allow_agent_origin") if "allow_agent_origin" in val else False
    enabled = False if mode == "deny" else (_parse_bool(val["enabled"], "admin_policy.enabled") if "enabled" in val else bool(allow_all or lanes))
    note = ""
    if val.get("note") not in (None, ""):
        if not isinstance(val.get("note"), str):
            raise _err("admin_policy.note must be a string.", 400)
        note = re.sub(r"\s+", " ", installs_mod.strip_query_urls(val["note"])).strip()[:200]
    if not enabled and not lanes and not allow_all and not note:
        return {}
    out: Dict[str, Any] = {"enabled": enabled, "lanes": sorted(set(lanes)), "allow_all_lanes": allow_all, "allow_agent_origin": allow_agent_origin}
    if note:
        out["note"] = note
    return out

def is_admin_policy_active(policy: Any) -> bool:
    return isinstance(policy, dict) and policy.get("enabled") is True and (policy.get("allow_all_lanes") is True or bool(policy.get("lanes")))

def policy_matches_card_conn(conn: sqlite3.Connection, policy: Any, task_like: Any) -> bool:
    """True iff ``policy`` covers ``task_like`` (fail-closed on non-human origin)."""
    if not is_admin_policy_active(policy):
        return False
    origin = str(_row_get(task_like, "origin", "human") or "human").strip().lower()
    if origin != "human" and not bool(policy.get("allow_agent_origin")):
        return False
    lanes = [str(ln).strip().lower() for ln in (policy.get("lanes") or []) if str(ln).strip()]
    if policy.get("allow_all_lanes") is True or "*" in lanes:
        return True
    raw_role = str(_row_get(task_like, "role", "general") or "general").strip().lower()
    resolved_role = profiles_mod._resolve_lane_safe(conn, raw_role)
    allowed_set: Set[str] = set()
    for ln in lanes:
        allowed_set.update((ln, profiles_mod._resolve_lane_safe(conn, ln)))
    return raw_role in allowed_set or resolved_role in allowed_set

def compute_admin_approval_hash(task_like: Any, *, board_id: str, approval_epoch: Optional[int] = None) -> str:
    """Compute domain-separated canonical full-card SHA-256 hash (S14)."""
    if not bool(_row_get(task_like, "needs_admin", 0)):
        return ""
    epoch = int(_row_get(task_like, "admin_approval_epoch", 0) or 0) if approval_epoch is None else int(approval_epoch)
    payload = {
        "board_id": str(board_id or ""), "task_id": str(_row_get(task_like, "id", "") or ""),
        "approval_epoch": epoch, "needs_admin": True,
        "role": str(_row_get(task_like, "role", "") or ""), "repo": str(_row_get(task_like, "repo", "") or ""),
        "branch_name": str(_row_get(task_like, "branch_name", "") or ""),
        "assigned_worker": str(_row_get(task_like, "assigned_worker", "") or ""),
        "assigned_harness": str(_row_get(task_like, "assigned_harness", "") or ""),
        "title": str(_row_get(task_like, "title", "") or ""), "body": str(_row_get(task_like, "body", "") or ""),
        "acceptance": str(_row_get(task_like, "acceptance", "") or ""),
    }
    return hashlib.sha256(ADMIN_HASH_DOMAIN.encode("utf-8") + _compact_json(payload).encode("utf-8")).hexdigest()

def has_unapproved_or_mismatched_admin(task_like: Any, *, board_id: str, now: Optional[int] = None) -> bool:
    if not bool(_row_get(task_like, "needs_admin", 0)):
        return False
    state = str(_row_get(task_like, "admin_approval_state", "none") or "none")
    if state == "declined":
        return False
    approved_by, approved_at = _row_get(task_like, "admin_approved_by"), _row_get(task_like, "admin_approved_at")
    stored_hash = str(_row_get(task_like, "admin_approval_hash", "") or "")
    if state != "approved" or not approved_by or not stored_hash or approved_at is None:
        return True
    if ((int(time.time()) if now is None else int(now)) - int(approved_at)) > ADMIN_APPROVAL_TTL_SEC:
        return True
    return not hmac.compare_digest(compute_admin_approval_hash(task_like, board_id=board_id), stored_hash)

def enrich_task_admin_fields(task_dict: Dict[str, Any], *, board_id: str) -> None:
    task_dict["needs_admin"] = bool(task_dict.get("needs_admin", 0))
    task_dict["admin_needs_approval"] = bool(task_dict["needs_admin"]) and has_unapproved_or_mismatched_admin(task_dict, board_id=board_id)

def invalidate_admin_approval_conn(conn: sqlite3.Connection, task_id: str, *, reason: str = "", now: Optional[int] = None) -> bool:
    row = conn.execute("SELECT needs_admin, admin_approval_state FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row or not bool(row["needs_admin"]):
        return False
    now_ts = int(time.time()) if now is None else int(now)
    conn.execute(
        "UPDATE tasks SET admin_approval_state='invalidated', admin_approved_by=NULL, admin_approved_at=NULL, "
        "admin_approval_hash=NULL, admin_approval_epoch=COALESCE(admin_approval_epoch, 0) + 1, updated_at=? WHERE id=?",
        (now_ts, task_id),
    )
    conn.execute(
        "INSERT INTO events(task_id, run_id, kind, payload, created_at) VALUES (?, NULL, 'admin_approval_invalidated', ?, ?)",
        (task_id, json.dumps({"reason": reason[:120], "prev_state": row["admin_approval_state"]}), now_ts),
    )
    return True

def _actor_key(ident: Dict[str, Any]) -> str:
    return str(ident.get("bound_worker_id") or ident.get("prefix") or ident.get("label") or ident.get("harness") or "agent").strip()[:128]

def extract_create_task_kwargs(body: Dict[str, Any], ident: Dict[str, Any]) -> Dict[str, Any]:
    from board.tokens import is_human
    kw = installs_mod.extract_create_task_kwargs(body, ident)
    if "needs_admin" in body and body.get("needs_admin") is not None:
        kw.update({"needs_admin": body.get("needs_admin"), "admin_requested_by": _actor_key(ident), "admin_requested_origin": "human" if is_human(ident) else "agent"})
    return kw

def extract_update_task_kwargs(body: Dict[str, Any], ident: Dict[str, Any]) -> Dict[str, Any]:
    from board.tokens import is_human
    kw = installs_mod.extract_update_task_kwargs(body, ident)
    if "needs_admin" in body:
        kw.update({"has_needs_admin": True, "needs_admin": body.get("needs_admin"), "admin_requested_by": _actor_key(ident), "admin_requested_origin": "human" if is_human(ident) else "agent"})
    return kw

def apply_create_admin_conn(
    conn: sqlite3.Connection, task_id: str, *, needs_admin: Any = False,
    admin_requested_by: str = "", admin_requested_origin: str = "", now: int = 0,
) -> bool:
    if not _parse_bool(needs_admin, "needs_admin"):
        return False
    origin = "human" if admin_requested_origin == "human" else "agent"
    actor = (admin_requested_by or "").strip() or origin
    conn.execute(
        "UPDATE tasks SET needs_admin=1, admin_requested_by=?, admin_requested_origin=?, "
        "admin_approval_state='pending', admin_approval_epoch=0 WHERE id=?",
        (actor, origin, task_id),
    )
    if origin != "human":
        conn.execute("INSERT INTO events(task_id, run_id, kind, payload, created_at) VALUES (?, NULL, 'admin_requested_agent', ?, ?)", (task_id, json.dumps({"by": actor}), int(now or time.time())))
    return True

def compute_admin_patch_conn(
    conn: sqlite3.Connection, row: sqlite3.Row, task_id: str, *, has_needs_admin: bool,
    needs_admin: Any, admin_requested_by: str, admin_requested_origin: str,
    hashed_field_changed: bool, author: str, is_human: bool, now: int,
) -> Dict[str, Any]:
    out: Dict[str, Any] = {"changes": [], "sql_parts": [], "sql_vals": []}
    if "needs_admin" not in set(row.keys()):
        return out
    old_needs = new_needs = int(bool(row["needs_admin"]))
    req_by, req_origin = str(row["admin_requested_by"] or ""), str(row["admin_requested_origin"] or "")
    state, approved_by, approved_at, app_hash = str(row["admin_approval_state"] or "none"), row["admin_approved_by"], row["admin_approved_at"], row["admin_approval_hash"]
    epoch, touched = int(row["admin_approval_epoch"] or 0), False
    if has_needs_admin:
        parsed_needs = int(_parse_bool(needs_admin, "needs_admin"))
        if old_needs == 1 and parsed_needs == 0:
            if not is_human:
                raise _err("Non-human tokens cannot clear needs_admin (S14).", 403)
            new_needs, state, approved_by, approved_at, app_hash, epoch, touched = 0, "none", None, None, None, epoch + 1, True
            out["changes"].append("needs_admin cleared")
        elif old_needs == 0 and parsed_needs == 1:
            eff_origin = "human" if (is_human or admin_requested_origin == "human") else "agent"
            new_needs, req_by, req_origin, state, approved_by, approved_at, app_hash, touched = 1, (admin_requested_by or author or eff_origin).strip()[:128], eff_origin, "pending", None, None, None, True
            out["changes"].append("needs_admin requested")
            if eff_origin != "human":
                conn.execute("INSERT INTO events(task_id, run_id, kind, payload, created_at) VALUES (?, NULL, 'admin_requested_agent', ?, ?)", (task_id, json.dumps({"by": req_by}), now))
    if old_needs == 1 and new_needs == 1 and hashed_field_changed and (approved_by is not None or state == "approved" or not is_human):
        state, approved_by, approved_at, app_hash, epoch, touched = "invalidated", None, None, None, epoch + 1, True
        out["changes"].append("admin approval invalidated")
    if touched:
        out["sql_parts"].append(", needs_admin=?, admin_requested_by=?, admin_requested_origin=?, admin_approval_state=?, admin_approved_by=?, admin_approved_at=?, admin_approval_hash=?, admin_approval_epoch=?")
        out["sql_vals"].extend([new_needs, req_by or None, req_origin or None, state, approved_by, approved_at, app_hash, epoch])
    return out

def _worker_denies_admin(conn: sqlite3.Connection, worker_id: str) -> bool:
    prof = profiles_mod.get_worker_profile_conn(conn, worker_id) or profiles_mod.default_profile_dict(worker_id)
    denied = set(prof.get("denied_capabilities") or [])
    return "admin" in denied or "*" in denied

def is_task_admin_claimable_conn(conn: sqlite3.Connection, row: Any, worker_id: str, *, board_id: str = "", now: Optional[int] = None) -> bool:
    if not bool(_row_get(row, "needs_admin", 0)):
        return True
    if _worker_denies_admin(conn, worker_id) or str(_row_get(row, "admin_approval_state", "none") or "none") != "approved":
        return False
    return not has_unapproved_or_mismatched_admin(row, board_id=board_id, now=now)

def pick_claimable_task_conn(
    conn: sqlite3.Connection, rows: List[sqlite3.Row], worker_id: str, *,
    is_direct_pin: bool = False, claim_lane: str = "", bound_worker_id: Optional[str] = None,
    supports_install_v1: bool = False, allowed_roles: Optional[Iterable[str]] = None,
    board_id: str = "", now: Optional[int] = None,
) -> Optional[sqlite3.Row]:
    admin_ok = [r for r in rows if is_task_admin_claimable_conn(conn, r, worker_id, board_id=board_id, now=now)]
    return None if not admin_ok else installs_mod.pick_claimable_task_conn(
        conn, admin_ok, worker_id, is_direct_pin=is_direct_pin, claim_lane=claim_lane,
        bound_worker_id=bound_worker_id, supports_install_v1=supports_install_v1,
        allowed_roles=allowed_roles, board_id=board_id, now=now,
    )

def evaluate_card_admin_grant_conn(conn: sqlite3.Connection, task_like: Any, worker_id: str, *, board_id: str = "", now: Optional[int] = None) -> Dict[str, Any]:
    """Decide S14 admin bypass (standing policy never bypasses an unapproved needs_admin card)."""
    if _worker_denies_admin(conn, worker_id):
        return {"admin_granted": False, "policy_source": "denied", "approval_hash": ""}
    if bool(_row_get(task_like, "needs_admin", 0)):
        if str(_row_get(task_like, "admin_approval_state", "none") or "none") == "approved" and not has_unapproved_or_mismatched_admin(task_like, board_id=board_id, now=now):
            return {"admin_granted": True, "policy_source": "card_approval", "approval_hash": str(_row_get(task_like, "admin_approval_hash", "") or "")}
        return {"admin_granted": False, "policy_source": "denied", "approval_hash": ""}
    prof = profiles_mod.get_worker_profile_conn(conn, worker_id) or profiles_mod.default_profile_dict(worker_id)
    if policy_matches_card_conn(conn, prof.get("admin_policy"), task_like):
        return {"admin_granted": True, "policy_source": "standing_policy", "approval_hash": ""}
    return {"admin_granted": False, "policy_source": "none", "approval_hash": ""}

def grant_and_record_admin_on_claim_conn(conn: sqlite3.Connection, task_row: Any, *, worker_id: str, run_id: int, board_id: str = "", now: Optional[int] = None) -> Dict[str, Any]:
    now_ts = int(time.time()) if now is None else int(now)
    grant = evaluate_card_admin_grant_conn(conn, task_row, worker_id, board_id=board_id, now=now_ts)
    if not grant["admin_granted"]:
        return {"admin_granted": False, "admin_policy_source": grant["policy_source"]}
    cur = conn.execute(
        "INSERT INTO admin_runs(task_id, run_id, worker_id, requested_by, requested_origin, approved_by, "
        "approved_at, approval_hash, policy_source, command_summary, status, started_at, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '', 'started', ?, ?)",
        (
            str(_row_get(task_row, "id", "")), int(run_id), str(worker_id or ""),
            str(_row_get(task_row, "admin_requested_by", "") or ""),
            str(_row_get(task_row, "admin_requested_origin", "") or str(_row_get(task_row, "origin", "human") or "human")),
            str(_row_get(task_row, "admin_approved_by", "") or ""), _row_get(task_row, "admin_approved_at"),
            grant["approval_hash"], grant["policy_source"], now_ts, now_ts,
        ),
    )
    return {"admin_granted": True, "admin_policy_source": grant["policy_source"], "admin_run_id": int(cur.lastrowid)}

def is_verified_audit_ref(ref: str) -> bool:
    s = str(ref or "").strip()
    if not s or len(s) > 512 or any(ch.isspace() or ord(ch) < 32 or ord(ch) >= 127 for ch in s):
        return False
    for prefix in VERIFIED_AUDIT_REF_PREFIXES:
        if s.startswith(prefix):
            val = s[len(prefix):]
            if val.lower() in _BAD_REF_VALUES:
                return False
            return bool(_HEX64_RE.match(val)) if prefix == "sha256:" else bool(val)
    return False

def parse_sudo_io_log_entry(text: str, *, log_path: str = "") -> Dict[str, Any]:
    """Parse classic sudo I/O ``log`` or sudo 1.9+ ``log.json`` entry (read-only helper)."""
    raw = str(text or "").strip()
    if not raw:
        return {}
    if raw.startswith("{"):
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        raw_ts = data.get("timestamp") or {}
        ts = int(raw_ts.get("seconds", 0)) if isinstance(raw_ts, dict) else int(raw_ts or 0)
        user, runas_user = str(data.get("submituser") or data.get("user") or ""), str(data.get("runuser") or data.get("runas_user") or "root")
        cwd, cmd_raw = str(data.get("submitcwd") or data.get("cwd") or ""), data.get("command") or data.get("runargv") or ""
        command = " ".join(str(x) for x in cmd_raw) if isinstance(cmd_raw, list) else str(cmd_raw)
    else:
        lines = raw.splitlines()
        hdr = lines[0].split(":")
        if len(hdr) < 3 or not hdr[0].isdigit():
            return {}
        ts, user, runas_user = int(hdr[0]), hdr[1], hdr[2]
        cwd, command = (lines[1].strip() if len(lines) >= 2 else ""), " ".join(ln.strip() for ln in lines[2:]).strip()
    ref_val = f"sudo-io:{log_path}" if log_path else f"sha256:{hashlib.sha256(raw.encode('utf-8')).hexdigest()}"
    return {"source": "sudo-io", "timestamp": ts, "user": user, "runas_user": runas_user, "cwd": _redact_text(cwd, 300), "command": _redact_text(command, 500), "audit_ref": ref_val}

def _decode_auditd_arg(val: str) -> str:
    if len(val) >= 2 and len(val) % 2 == 0 and _HEX_RE.match(val):
        try:
            decoded = bytes.fromhex(val).decode("utf-8", errors="replace")
            if all(32 <= ord(c) < 127 or c == "\t" for c in decoded):
                return decoded
        except ValueError:
            pass
    return val

def parse_auditd_execve_records(text: str) -> List[Dict[str, Any]]:
    """Parse ``auditd`` ``SYSCALL`` + ``EXECVE`` log lines into normalized audit entries."""
    grouped: Dict[str, Dict[str, Any]] = {}
    for line in str(text or "").splitlines():
        m = _AUDIT_MSG_RE.search(line)
        if not m:
            continue
        ts_float, serial = m.group(1), m.group(2)
        aid = f"{ts_float}:{serial}"
        rec = grouped.setdefault(aid, {"audit_id": aid, "timestamp": int(float(ts_float)), "args": {}, "uid": "", "euid": "", "auid": ""})
        if "type=EXECVE" in line:
            for k, v in _KV_QUOTED_RE.findall(line):
                if k.startswith("a") and k[1:].isdigit():
                    rec["args"][int(k[1:])] = v
            for k, v in _KV_BARE_RE.findall(line):
                if k.startswith("a") and k[1:].isdigit() and int(k[1:]) not in rec["args"]:
                    rec["args"][int(k[1:])] = _decode_auditd_arg(v)
        elif "type=SYSCALL" in line:
            kvs = dict(_KV_BARE_RE.findall(line))
            rec["uid"], rec["euid"], rec["auid"] = kvs.get("uid", rec["uid"]), kvs.get("euid", rec["euid"]), kvs.get("auid", rec["auid"])
    return [
        {
            "source": "auditd", "timestamp": r["timestamp"], "audit_id": r["audit_id"],
            "uid": r["uid"], "euid": r["euid"], "auid": r["auid"],
            "command": _redact_text(" ".join(r["args"][i] for i in sorted(r["args"])), 500),
            "audit_ref": f"auditd:{r['audit_id']}",
        }
        for r in sorted(grouped.values(), key=lambda x: (x["timestamp"], x["audit_id"])) if r["args"]
    ]

def collect_admin_audit_summary(*, sudo_io_dir: Optional[Path] = None, auditd_log: Optional[Path] = None, since_ts: int = 0, until_ts: Optional[int] = None) -> Dict[str, Any]:
    """Read-only collector over sudo I/O log directory and/or ``auditd`` log file."""
    entries: List[Dict[str, Any]] = []
    def _in_win(rec: Dict[str, Any]) -> bool:
        ts = int(rec.get("timestamp") or 0)
        return bool(rec) and ts >= int(since_ts) and (until_ts is None or ts <= int(until_ts))
    if sudo_io_dir is not None and Path(sudo_io_dir).is_dir():
        try:
            for cand in sorted(Path(sudo_io_dir).rglob("*")):
                if cand.name in ("log", "log.json") and cand.is_file():
                    try:
                        parsed = parse_sudo_io_log_entry(cand.read_text(encoding="utf-8", errors="replace"), log_path=str(cand))
                        if _in_win(parsed):
                            entries.append(parsed)
                    except OSError:
                        continue
        except OSError:
            pass
    if auditd_log is not None:
        try:
            if Path(auditd_log).is_file():
                entries.extend(r for r in parse_auditd_execve_records(Path(auditd_log).read_text(encoding="utf-8", errors="replace")) if _in_win(r))
        except OSError:
            pass
    entries.sort(key=lambda e: int(e.get("timestamp") or 0))
    return {"entries": entries, "command_summary": _redact_text(" | ".join(e.get("command", "") for e in entries[:10] if e.get("command")), 1500), "audit_ref": str(entries[0]["audit_ref"]) if entries else "", "verified": bool(entries)}

def evaluate_noc_n15_conn(conn: sqlite3.Connection, *, days: int = 7, grace_sec: int = 60, now: Optional[int] = None) -> Dict[str, Any]:
    """Deterministic NOC check N15: 7-day admin run visibility & missing/unverified audit flags."""
    now_ts, win_days = (int(time.time()) if now is None else int(now)), max(1, int(days))
    rows = [dict(r) for r in conn.execute("SELECT * FROM admin_runs WHERE created_at >= ? ORDER BY id DESC", (now_ts - win_days * 86400,)).fetchall()]
    started, terminal = {}, {}
    for r in rows:
        key = (str(r["task_id"]), int(r["run_id"]) if r["run_id"] is not None else None)
        if r["status"] == "started":
            started.setdefault(key, r)
        elif r["status"] in ("completed", "failed", "unverified"):
            terminal.setdefault(key, r)
    verified_runs = in_flight_runs = 0
    missing: List[Dict[str, Any]] = []
    unverified: List[Dict[str, Any]] = []
    for key in set(started.keys()) | set(terminal.keys()):
        tid, rid = key
        srow, trow = started.get(key), terminal.get(key)
        if trow is not None:
            ref = str(trow.get("audit_ref") or "")
            if trow["status"] == "unverified" or not is_verified_audit_ref(ref):
                unverified.append({"task_id": tid, "run_id": rid, "worker_id": (srow or trow)["worker_id"], "status": trow["status"], "audit_ref": ref})
            else:
                verified_runs += 1
            continue
        task_row = conn.execute("SELECT status FROM tasks WHERE id=?", (tid,)).fetchone()
        run_row = conn.execute("SELECT ended_at FROM runs WHERE id=? AND task_id=?", (rid, tid)).fetchone() if rid is not None else None
        task_running = bool(task_row and str(task_row["status"]) == "running")
        run_open = bool(run_row and run_row["ended_at"] is None)
        age = max(0, now_ts - int(srow.get("started_at") or srow.get("created_at") or now_ts))
        if task_running and (rid is None or run_open):
            in_flight_runs += 1
        elif age >= int(grace_sec) or (not task_running) or (run_row is not None and not run_open):
            missing.append({"task_id": tid, "run_id": rid, "worker_id": srow["worker_id"], "started_at": srow.get("started_at")})
        else:
            in_flight_runs += 1
    total, ok = len(set(started.keys()) | set(terminal.keys())), (not missing and not unverified)
    return {
        "code": "N15", "name": "admin_audit_trail", "severity": "ok" if ok else "red", "ok": ok,
        "window_days": win_days, "total_runs": total, "verified_runs": verified_runs, "in_flight_runs": in_flight_runs,
        "missing_receipt_count": len(missing), "unverified_receipt_count": len(unverified),
        "missing_receipts": missing, "unverified_receipts": unverified, "recent_runs": rows[:50],
        "summary": (f"N15 OK: {total} admin run(s) in last {win_days}d ({verified_runs} verified, {in_flight_runs} in-flight)." if ok else f"N15 RED: {len(missing)} missing receipt(s), {len(unverified)} unverified audit receipt(s) in last {win_days}d."),
        "recommended_action": "No action needed." if ok else "Inspect root-owned sudo I/O or auditd logs and reconcile missing/unverified admin_runs receipts.",
    }


class AdminCardsStoreMixin:
    """Mixin implementing S14 approve/decline/receipt/list/N15 operations on ``BoardStore``."""

    def approve_admin(self, task_id: str, *, approver: str, note: str = "", expected_hash: str = "", board_id: str = "", now: Optional[int] = None) -> Dict[str, Any]:
        now_ts, bid = (int(time.time()) if now is None else int(now)), installs_mod.resolve_board_id(self, board_id)
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise _err(f"Task '{task_id}' not found.", 404)
                if not bool(row["needs_admin"]):
                    raise _err(f"Task '{task_id}' does not request needs_admin.", 400)
                if row["status"] in ("running", "done", "archived"):
                    raise _err(f"Cannot approve admin while task is '{row['status']}'.", 409)
                digest = compute_admin_approval_hash(row, board_id=bid)
                if expected_hash and not hmac.compare_digest(expected_hash.strip().lower(), digest):
                    raise _err("Admin approval hash mismatch; card changed before approval.", 409)
                conn.execute("UPDATE tasks SET admin_approval_state='approved', admin_approved_by=?, admin_approved_at=?, admin_approval_hash=?, updated_at=? WHERE id=?", (approver, now_ts, digest, now_ts, task_id))
                conn.execute("INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)", (task_id, approver, f"[Admin approved] S14 admin approved (hash {digest[:12]})." + (f" {note.strip()}" if note.strip() else ""), now_ts))
                self._log_event(conn, task_id, "admin_approved", {"approver": approver, "hash": digest, "epoch": int(row["admin_approval_epoch"] or 0)})
                conn.execute("COMMIT")
                return {"ok": True, "task_id": task_id, "admin_approval_state": "approved", "admin_approved_by": approver, "admin_approval_hash": digest, "admin_approval_epoch": int(row["admin_approval_epoch"] or 0)}
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def decline_admin(self, task_id: str, *, approver: str, reason: str = "", now: Optional[int] = None) -> Dict[str, Any]:
        now_ts, clean_reason = (int(time.time()) if now is None else int(now)), (reason or "Declined by owner.").strip()[:400]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise _err(f"Task '{task_id}' not found.", 404)
                if not bool(row["needs_admin"]):
                    raise _err(f"Task '{task_id}' does not request needs_admin.", 400)
                if row["status"] == "running":
                    raise _err("Cannot decline admin while task is running.", 409)
                new_status = "blocked" if row["status"] == "ready" else str(row["status"])
                conn.execute(
                    "UPDATE tasks SET admin_approval_state='declined', admin_approved_by=NULL, admin_approved_at=NULL, admin_approval_hash=NULL, admin_approval_epoch=COALESCE(admin_approval_epoch, 0) + 1, status=?, block_kind=?, block_reason=?, updated_at=?, status_changed_at=? WHERE id=?",
                    (new_status, "needs_input" if new_status == "blocked" else row["block_kind"], f"Admin request declined by {approver}: {clean_reason}" if new_status == "blocked" else row["block_reason"], now_ts, now_ts if new_status != row["status"] else row["status_changed_at"], task_id),
                )
                conn.execute("INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)", (task_id, approver, f"[Admin declined] {clean_reason}", now_ts))
                self._log_event(conn, task_id, "admin_declined", {"approver": approver, "reason": clean_reason[:200]})
                conn.execute("COMMIT")
                return {"ok": True, "task_id": task_id, "admin_approval_state": "declined", "status": new_status}
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def record_admin_receipt(
        self, task_id: str, *, run_id: int, worker_id: str, bound_worker_id: Optional[str] = None,
        is_admin: bool = False, outcome: str = "ok", exit_code: int = 0, command_summary: str = "",
        audit_ref: str = "", audit_verified: Optional[bool] = None, now: Optional[int] = None,
    ) -> Dict[str, Any]:
        clean_outcome = str(outcome or "").strip().lower()
        if clean_outcome not in VALID_ADMIN_RECEIPT_OUTCOMES:
            raise _err(f"Invalid admin receipt outcome '{outcome}'.", 400)
        now_ts, clean_ref = (int(time.time()) if now is None else int(now)), str(audit_ref or "").strip()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute("SELECT 1 FROM tasks WHERE id=?", (task_id,)).fetchone():
                    raise _err(f"Task '{task_id}' not found.", 404)
                started = conn.execute("SELECT * FROM admin_runs WHERE task_id=? AND run_id=? AND status='started' ORDER BY id DESC LIMIT 1", (task_id, int(run_id))).fetchone()
                if not started:
                    raise _err("No started S14 admin run matches this task_id and run_id.", 409)
                started_w, req_w = str(started["worker_id"] or "").strip(), str(worker_id or "").strip()
                if not is_admin:
                    bound = str(bound_worker_id or "").strip()
                    if not bound or bound.lower() != started_w.lower():
                        raise _err("Admin receipt requires a matching bound_worker_id or admin token (S14).", 403)
                    if req_w and req_w.lower() != bound.lower():
                        raise _err(f"Token is bound to worker '{bound}'; cannot act as '{req_w}'.", 403)
                elif req_w and started_w and req_w.lower() != started_w.lower():
                    raise _err(f"Admin run belongs to worker '{started_w}', not '{req_w}'.", 409)
                if conn.execute("SELECT 1 FROM admin_runs WHERE task_id=? AND run_id=? AND status IN ('completed','failed','unverified') LIMIT 1", (task_id, int(run_id))).fetchone():
                    raise _err("Admin receipt already recorded for this run_id (append-only, S14).", 409)
                verified = (audit_verified is not False) and is_verified_audit_ref(clean_ref) and clean_outcome != "unverified"
                st = "unverified" if not verified else ("failed" if (clean_outcome in ("failed", "timeout") or int(exit_code) != 0) else "completed")
                cur = conn.execute(
                    "INSERT INTO admin_runs(task_id, run_id, worker_id, requested_by, requested_origin, approved_by, approved_at, approval_hash, policy_source, command_summary, status, started_at, ended_at, exit_code, outcome, audit_ref, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (task_id, int(run_id), started_w, str(started["requested_by"] or ""), str(started["requested_origin"] or "human"), str(started["approved_by"] or ""), started["approved_at"], str(started["approval_hash"] or ""), str(started["policy_source"] or ""), _redact_text(command_summary, 2000), st, started["started_at"], now_ts, int(exit_code), clean_outcome, clean_ref[:512], now_ts),
                )
                self._log_event(conn, task_id, "admin_receipt", {"run_id": int(run_id), "status": st, "verified": verified, "audit_ref": clean_ref[:120]}, int(run_id))
                conn.execute("COMMIT")
                return {"ok": True, "task_id": task_id, "run_id": int(run_id), "admin_run_id": int(cur.lastrowid), "status": st, "outcome": clean_outcome, "verified": verified, "audit_ref": clean_ref[:512]}
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def list_admin_runs(self, *, task_id: Optional[str] = None, days: int = 7, limit: int = 100, now: Optional[int] = None) -> Dict[str, Any]:
        now_ts = int(time.time()) if now is None else int(now)
        clauses, params = ["created_at >= ?"], [now_ts - max(1, int(days)) * 86400]
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        params.append(max(1, min(500, int(limit))))
        with self._lock:
            conn = self._connect()
            try:
                rows = [dict(r) for r in conn.execute(f"SELECT * FROM admin_runs WHERE {' AND '.join(clauses)} ORDER BY id DESC LIMIT ?", params).fetchall()]
                n15 = evaluate_noc_n15_conn(conn, days=days, now=now_ts)
                return {"admin_runs": rows, "noc_n15": n15, "missing_receipt_count": n15["missing_receipt_count"], "unverified_receipt_count": n15["unverified_receipt_count"]}
            finally:
                conn.close()

    def get_noc_n15(self, *, days: int = 7, grace_sec: int = 60, now: Optional[int] = None) -> Dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                return evaluate_noc_n15_conn(conn, days=days, grace_sec=grace_sec, now=now)
            finally:
                conn.close()
