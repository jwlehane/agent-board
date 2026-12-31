#!/usr/bin/env python3
"""board/profiles.py — Server-authoritative worker profiles, safety floors & S1 origin trail (stdlib only).

Enforces ``worker_profiles`` CRUD with human-locked field masks, hard safety floors
across lane-queue claims, direct-worker claims, pair reviews, coverage views, and
create/assign/PATCH HTTP 409 checks (``denied_capabilities`` overrides ``allowed_capabilities``;
``size='light'`` never codes; ``min_size``/``required_capabilities`` enforced; S10 metered
workers require ``allow_metered=1`` and never cover ``general`` or fallback-only lanes;
``human_notes`` is informational only), plus S1 origin trail (``origin``, ``root_id``, ``generation``).

Provenance:
- Assistant Involvement: Created with Google Antigravity
- Models: Gemini Neon (High) [design/plan], Gemini Helium (High) [build]
- Timestamp: 2026-12-30T20:36:00Z
- Ref: GBK-d5bea0c5
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Set, Tuple

VALID_SIZES = ("light", "standard", "heavy")
SIZE_RANK = {"light": 1, "standard": 2, "heavy": 3}
VALID_COST_MODELS = frozenset({"flat", "metered"})
VALID_BOARD_ACCESS = frozenset({"cli", "mcp", "none"})
VALID_ORIGINS = frozenset({"human", "orchestrator", "agent"})
VALID_PULL_MODES = frozenset({"auto", "look_on_wake", "manual", "maintenance_only", "session", "scheduled"})
PROFILE_LOCKABLE_FIELDS = frozenset({
    "allowed_capabilities", "denied_capabilities", "size", "budget_pool_id", "cost_model",
    "board_access", "allow_installs", "allow_sudo_installs", "admin_policy", "human_notes",
})
HUMAN_ONLY_ENABLE_FIELDS = ("allow_installs", "allow_sudo_installs", "admin_policy")
LANE_DEFAULT_CAPABILITIES: Dict[str, Tuple[str, ...]] = {
    "code": ("code",), "ops-light": ("scripts",), "docs-research": ("docs",),
    "accounting": ("accounting",), "marketing": ("marketing",),
}
MAX_WORKER_ID_LEN = 128
MAX_HUMAN_NOTES_LEN = 2000
_CAP_SLUG_RE = re.compile(r"^[a-z0-9*][a-z0-9._-]{0,63}$")
_UNSET: Any = object()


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


def _parse_json_list(raw: Any) -> List[str]:
    if raw is None or raw == "":
        return []
    if isinstance(raw, list):
        return [str(v).strip().lower() for v in raw if str(v).strip()]
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        try:
            parsed = json.loads(s)
        except ValueError:
            return [p.strip().lower() for p in s.split(",") if p.strip()]
        if isinstance(parsed, list):
            return [str(v).strip().lower() for v in parsed if str(v).strip()]
    return []


def _parse_bool_flag(val: Any, field: str) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, int) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("1", "true", "yes", "on"):
            return True
        if low in ("0", "false", "no", "off", ""):
            return False
    raise _err(f"Invalid boolean for '{field}'.", 400)


def _parse_optional_cost(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    if isinstance(val, bool):
        raise _err("max_cost_usd must be a non-negative number.", 400)
    try:
        num = float(val)
    except (TypeError, ValueError) as exc:
        raise _err("max_cost_usd must be a non-negative number.", 400) from exc
    if num < 0 or num != num or num == float("inf"):
        raise _err("max_cost_usd must be a non-negative finite number.", 400)
    return round(num, 6)


def normalize_cap_list(val: Any, field: str = "capabilities") -> List[str]:
    """Normalize a capability list (None, list, or comma-separated string)."""
    if val is None or val == "":
        return []
    if isinstance(val, str):
        items = [p.strip().lower() for p in val.split(",") if p.strip()]
    elif isinstance(val, (list, tuple, set)):
        items = []
        for item in val:
            if not isinstance(item, str):
                raise _err(f"'{field}' entries must be strings.", 400)
            if item.strip():
                items.append(item.strip().lower())
    else:
        raise _err(f"'{field}' must be a list of strings or a comma-separated string.", 400)
    out: List[str] = []
    for slug in items:
        if slug != "*" and ("*" in slug or not _CAP_SLUG_RE.match(slug)):
            raise _err(f"Invalid capability '{slug}' in '{field}'.", 400)
        if slug not in out:
            out.append(slug)
    return out


def _normalize_enum(val: Any, field: str, valid: Any, default: str) -> str:
    s = str(val or default).strip().lower()
    if s not in valid:
        raise _err(f"Invalid {field} '{val}'. Must be one of: {', '.join(sorted(valid))}.", 400)
    return s


def normalize_size(val: Any, *, allow_empty: bool = False) -> str:
    s = str(val or "").strip().lower()
    if not s:
        return "" if allow_empty else "standard"
    if s not in SIZE_RANK:
        raise _err(f"Invalid size '{val}'. Must be one of: {', '.join(VALID_SIZES)}.", 400)
    return s


def _max_size(a: str, b: str) -> str:
    if not a or not b:
        return a or b
    return a if SIZE_RANK[a] >= SIZE_RANK[b] else b


def normalize_cost_model(val: Any) -> str:
    return _normalize_enum(val, "cost_model", VALID_COST_MODELS, "flat")


def normalize_board_access(val: Any) -> str:
    return _normalize_enum(val, "board_access", VALID_BOARD_ACCESS, "cli")


def normalize_origin(val: Any) -> str:
    return _normalize_enum(val, "origin", VALID_ORIGINS, "human")


def normalize_admin_policy(val: Any) -> Dict[str, Any]:
    from board import admin_cards as admin_cards_mod

    return admin_cards_mod.normalize_admin_policy(val)


def normalize_locked_fields(val: Any) -> List[str]:
    if val is None or val == "":
        return []
    if isinstance(val, str):
        raw = [p.strip().lower() for p in val.split(",") if p.strip()]
    elif isinstance(val, (list, tuple, set)):
        raw = [str(p).strip().lower() for p in val if str(p).strip()]
    else:
        raise _err("locked_by_human must be a list of field names or a comma-separated string.", 400)
    if any(item in ("*", "all") for item in raw):
        return sorted(PROFILE_LOCKABLE_FIELDS)
    bad = [item for item in raw if item not in PROFILE_LOCKABLE_FIELDS]
    if bad:
        raise _err(f"Unknown lockable profile field '{bad[0]}'. Valid: {', '.join(sorted(PROFILE_LOCKABLE_FIELDS))}.", 400)
    return sorted(set(raw))


def default_profile_dict(worker_id: str) -> Dict[str, Any]:
    return {
        "worker_id": worker_id, "allowed_capabilities": [], "denied_capabilities": [],
        "effective_allowed_capabilities": [], "size": "standard", "budget_pool_id": "",
        "cost_model": "flat", "board_access": "cli", "allow_installs": False,
        "allow_sudo_installs": False, "admin_policy": {}, "human_notes": "",
        "locked_by_human": [], "updated_by": "", "created_at": 0, "updated_at": 0,
    }


def format_profile_row(row: sqlite3.Row) -> Dict[str, Any]:
    allowed = _parse_json_list(_row_get(row, "allowed_capabilities_json", "[]"))
    denied = _parse_json_list(_row_get(row, "denied_capabilities_json", "[]"))
    denied_set = set(denied)
    try:
        admin_pol = json.loads(_row_get(row, "admin_policy_json", "{}") or "{}")
        admin_pol = admin_pol if isinstance(admin_pol, dict) else {}
    except ValueError:
        admin_pol = {}
    locked = sorted({f for f in _parse_json_list(_row_get(row, "locked_by_human_json", "[]")) if f in PROFILE_LOCKABLE_FIELDS})
    size_val = str(_row_get(row, "size", "standard") or "standard").strip().lower()
    cost_val = str(_row_get(row, "cost_model", "flat") or "flat").strip().lower()
    access_val = str(_row_get(row, "board_access", "cli") or "cli").strip().lower()
    return {
        "worker_id": str(_row_get(row, "worker_id", "")),
        "allowed_capabilities": allowed, "denied_capabilities": denied,
        "effective_allowed_capabilities": [] if "*" in denied_set else [c for c in allowed if c not in denied_set],
        "size": size_val if size_val in SIZE_RANK else "standard",
        "budget_pool_id": str(_row_get(row, "budget_pool_id", "") or ""),
        "cost_model": cost_val if cost_val in VALID_COST_MODELS else "flat",
        "board_access": access_val if access_val in VALID_BOARD_ACCESS else "cli",
        "allow_installs": bool(_row_get(row, "allow_installs", 0)),
        "allow_sudo_installs": bool(_row_get(row, "allow_sudo_installs", 0)),
        "admin_policy": admin_pol, "human_notes": str(_row_get(row, "human_notes", "") or ""),
        "locked_by_human": locked, "updated_by": str(_row_get(row, "updated_by", "") or ""),
        "created_at": int(_row_get(row, "created_at", 0) or 0),
        "updated_at": int(_row_get(row, "updated_at", 0) or 0),
    }


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone())


def get_worker_profile_conn(conn: sqlite3.Connection, worker_id: str) -> Optional[Dict[str, Any]]:
    wid = (worker_id or "").strip()
    if not wid or not _has_table(conn, "worker_profiles"):
        return None
    row = conn.execute("SELECT * FROM worker_profiles WHERE lower(worker_id)=lower(?)", (wid,)).fetchone()
    return format_profile_row(row) if row else None


def list_worker_profiles_conn(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    if not _has_table(conn, "worker_profiles"):
        return []
    return [format_profile_row(r) for r in conn.execute("SELECT * FROM worker_profiles ORDER BY lower(worker_id) ASC").fetchall()]


def _resolve_canonical_worker_id(conn: sqlite3.Connection, worker_id: str) -> str:
    wid = (worker_id or "").strip()
    if not wid or len(wid) > MAX_WORKER_ID_LEN or any(ord(ch) < 32 for ch in wid):
        raise _err("A valid worker_id is required.", 400)
    prow = conn.execute("SELECT worker_id FROM worker_profiles WHERE lower(worker_id)=lower(?)", (wid,)).fetchone()
    if prow:
        return str(prow[0])
    wrow = conn.execute("SELECT id FROM workers WHERE lower(id)=lower(?)", (wid,)).fetchone()
    return str(wrow[0]) if wrow else wid


def upsert_worker_profile_conn(
    conn: sqlite3.Connection, worker_id: str, *, allowed_capabilities: Any = _UNSET,
    denied_capabilities: Any = _UNSET, size: Any = _UNSET, budget_pool_id: Any = _UNSET,
    cost_model: Any = _UNSET, board_access: Any = _UNSET, allow_installs: Any = _UNSET,
    allow_sudo_installs: Any = _UNSET, admin_policy: Any = _UNSET, human_notes: Any = _UNSET,
    locked_by_human: Any = _UNSET, lock_fields: bool = False, is_human: bool = False,
    actor: str = "", preserve_locked: bool = False,
) -> Dict[str, Any]:
    """Create or update a server-authoritative ``worker_profiles`` row."""
    canon_id = _resolve_canonical_worker_id(conn, worker_id)
    existing = get_worker_profile_conn(conn, canon_id)
    base = dict(existing) if existing else default_profile_dict(canon_id)
    existing_locks: Set[str] = set(base["locked_by_human"])
    now = int(time.time())

    normalizers = (
        ("allowed_capabilities", allowed_capabilities, lambda v: normalize_cap_list(v, "allowed_capabilities")),
        ("denied_capabilities", denied_capabilities, lambda v: normalize_cap_list(v, "denied_capabilities")),
        ("size", size, normalize_size),
        ("budget_pool_id", budget_pool_id, lambda v: str(v or "").strip()[:128]),
        ("cost_model", cost_model, normalize_cost_model),
        ("board_access", board_access, normalize_board_access),
        ("allow_installs", allow_installs, lambda v: _parse_bool_flag(v, "allow_installs")),
        ("allow_sudo_installs", allow_sudo_installs, lambda v: _parse_bool_flag(v, "allow_sudo_installs")),
        ("admin_policy", admin_policy, normalize_admin_policy),
        ("human_notes", human_notes, lambda v: str(v or "")[:MAX_HUMAN_NOTES_LEN]),
    )
    incoming = {name: fn(val) for name, val, fn in normalizers if val is not _UNSET}

    new_locks = set(existing_locks)
    if not is_human:
        if (locked_by_human is not _UNSET or lock_fields) and not preserve_locked:
            raise _err("Only a human can change locked_by_human fields.", 403)
        for field in HUMAN_ONLY_ENABLE_FIELDS:
            if field in incoming and incoming[field] != base[field] and (field == "admin_policy" or bool(incoming[field])):
                if preserve_locked:
                    incoming.pop(field)
                else:
                    raise _err("Only a human can enable allow_installs, allow_sudo_installs, or modify admin_policy.", 403)
        blocked: List[str] = []
        for field, val in list(incoming.items()):
            if field in existing_locks and val != base[field]:
                if preserve_locked:
                    incoming.pop(field)
                else:
                    blocked.append(field)
        if blocked:
            raise _err(f"Field(s) {', '.join(sorted(blocked))} on worker profile '{canon_id}' are locked by a human.", 403)
    else:
        if locked_by_human is not _UNSET:
            new_locks = set(normalize_locked_fields(locked_by_human))
        if lock_fields:
            new_locks.update(incoming.keys())
        if "admin_policy" in incoming and bool(incoming["admin_policy"]):
            new_locks.add("admin_policy")

    merged = {**base, **incoming, "locked_by_human": sorted(new_locks)}
    created_at = int(existing["created_at"]) if existing and existing.get("created_at") else now
    conn.execute(
        "INSERT INTO worker_profiles(worker_id, allowed_capabilities_json, denied_capabilities_json, size, "
        "budget_pool_id, cost_model, board_access, allow_installs, allow_sudo_installs, admin_policy_json, "
        "human_notes, locked_by_human_json, updated_by, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(worker_id) DO UPDATE SET "
        "allowed_capabilities_json=excluded.allowed_capabilities_json, denied_capabilities_json=excluded.denied_capabilities_json, "
        "size=excluded.size, budget_pool_id=excluded.budget_pool_id, cost_model=excluded.cost_model, "
        "board_access=excluded.board_access, allow_installs=excluded.allow_installs, "
        "allow_sudo_installs=excluded.allow_sudo_installs, admin_policy_json=excluded.admin_policy_json, "
        "human_notes=excluded.human_notes, locked_by_human_json=excluded.locked_by_human_json, "
        "updated_by=excluded.updated_by, updated_at=excluded.updated_at",
        (
            canon_id, json.dumps(merged["allowed_capabilities"]), json.dumps(merged["denied_capabilities"]),
            merged["size"], merged["budget_pool_id"], merged["cost_model"], merged["board_access"],
            int(bool(merged["allow_installs"])), int(bool(merged["allow_sudo_installs"])),
            json.dumps(merged["admin_policy"]), merged["human_notes"], json.dumps(merged["locked_by_human"]),
            str(actor or "")[:128], created_at, now,
        ),
    )
    return get_worker_profile_conn(conn, canon_id) or default_profile_dict(canon_id)


def delete_worker_profile_conn(conn: sqlite3.Connection, worker_id: str, *, is_human: bool = False) -> Dict[str, Any]:
    existing = get_worker_profile_conn(conn, worker_id)
    if not existing:
        raise _err(f"Worker profile '{worker_id}' not found.", 404)
    if existing["locked_by_human"] and not is_human:
        raise _err(f"Worker profile '{existing['worker_id']}' has human-locked fields and cannot be deleted by a non-human.", 403)
    conn.execute("DELETE FROM worker_profiles WHERE worker_id=?", (existing["worker_id"],))
    return {"ok": True, "deleted": existing["worker_id"]}


def _resolve_lane_safe(conn: sqlite3.Connection, role: str) -> str:
    raw = (role or "").strip().lower()
    if not raw or raw == "*" or not _has_table(conn, "lanes"):
        return raw or "general"
    rows = conn.execute("SELECT name, aliases_json FROM lanes").fetchall()
    for r in rows:
        if str(r[0] or "").lower() == raw:
            return str(r[0]).lower()
    for r in rows:
        if raw in _parse_json_list(r[1]):
            return str(r[0]).lower()
    return raw


def task_capability_requirements(task_like: Any) -> Tuple[Set[str], Set[str], str]:
    """Return ``(effective_caps, explicit_caps, effective_min_size)`` for a task row/dict."""
    role_low = str(_row_get(task_like, "role", "general") or "general").strip().lower()
    raw_req = _row_get(task_like, "required_capabilities_json", None)
    if raw_req is None:
        raw_req = _row_get(task_like, "requires", None)
    if raw_req is None:
        raw_req = _row_get(task_like, "required_capabilities", None)
    explicit_caps = set(_parse_json_list(raw_req))
    effective_caps = set(LANE_DEFAULT_CAPABILITIES.get(role_low, ())) | explicit_caps
    explicit_min = normalize_size(_row_get(task_like, "min_size", ""), allow_empty=True)
    lane_min = "standard" if (role_low == "code" or "code" in effective_caps) else ""
    return effective_caps, explicit_caps, _max_size(explicit_min, lane_min)


def check_worker_task_eligibility_conn(
    conn: sqlite3.Connection, worker_id: str, task_like: Any,
    *, is_direct_pin: bool = False, claim_lane: str = "", worker_capabilities: Any = None,
) -> Optional[str]:
    """Return a refusal reason if ``worker_id`` violates a hard safety floor for ``task_like``."""
    from board import reliability as rel_mod

    wid = (worker_id or "").strip()
    if not wid and worker_capabilities is None:
        return None
    if wid and wid.lower() in set(_parse_json_list(_row_get(task_like, "excluded_workers_json", "[]"))):
        return f"Worker '{wid}' is excluded from this card."

    # Never inspect or parse profile['human_notes'] — it is informational only.
    profile = (get_worker_profile_conn(conn, wid) if wid else None) or default_profile_dict(wid)
    role_low = _resolve_lane_safe(conn, str(_row_get(task_like, "role", "general") or "general"))
    claim_low = _resolve_lane_safe(conn, claim_lane) if claim_lane and claim_lane != "*" else ""
    effective_caps, explicit_caps, effective_min_size = task_capability_requirements({
        "role": role_low, "required_capabilities_json": _row_get(task_like, "required_capabilities_json"),
        "requires": _row_get(task_like, "requires"),
        "required_capabilities": _row_get(task_like, "required_capabilities"), "min_size": _row_get(task_like, "min_size"),
    })

    denied, allowed = set(profile["denied_capabilities"]), set(profile["allowed_capabilities"])
    if "*" in denied or role_low in denied or (effective_caps & denied):
        hit = "*" if "*" in denied else (role_low if role_low in denied else sorted(effective_caps & denied)[0])
        return f"Worker '{wid}' is denied capability/lane '{hit}' (hard safety floor)."

    w_size = profile["size"]
    if w_size == "light" and (role_low == "code" or "code" in effective_caps):
        return f"Worker '{wid}' has size='light' and cannot run 'code' cards (hard safety floor)."
    if effective_min_size and SIZE_RANK[w_size] < SIZE_RANK[effective_min_size]:
        return f"Worker '{wid}' has size='{w_size}', below required min_size='{effective_min_size}'."

    reported = rel_mod.get_worker_reported_capabilities_conn(conn, wid, worker_capabilities)
    eff_worker_caps = (reported | allowed) - denied
    if explicit_caps and "*" not in eff_worker_caps:
        missing_exp = sorted(explicit_caps - eff_worker_caps)
        if missing_exp:
            return f"Worker '{wid or 'caller'}' lacks required capability '{missing_exp[0]}'."
    lane_caps = effective_caps - explicit_caps
    if allowed and "*" not in allowed:
        missing = sorted(lane_caps - (allowed - denied))
        if missing:
            return f"Worker '{wid}' lacks required capability '{missing[0]}'."

    if profile["cost_model"] == "metered":
        if not bool(_row_get(task_like, "allow_metered", 0)):
            return f"Worker '{wid}' is metered (cost_model='metered'); card requires allow_metered=1 (S10)."
        if not is_direct_pin:
            if role_low == "general" or claim_low == "general":
                return f"Metered worker '{wid}' cannot cover lane 'general' (S10)."
            wrow = conn.execute("SELECT roles_json, fallbacks_json FROM workers WHERE lower(id)=lower(?)", (wid,)).fetchone()
            if wrow:
                primaries = {_resolve_lane_safe(conn, r) for r in _parse_json_list(wrow[0])}
                fallback_only = {_resolve_lane_safe(conn, r) for r in _parse_json_list(wrow[1])} - primaries
                if role_low in fallback_only or (claim_low and claim_low in fallback_only):
                    return f"Metered worker '{wid}' cannot cover fallback lane '{role_low or claim_low}' (S10)."
    return None


def assert_worker_assignment_allowed_conn(conn: sqlite3.Connection, assigned_worker: Optional[str], task_like: Any) -> None:
    if assigned_worker:
        reason = check_worker_task_eligibility_conn(conn, str(assigned_worker), task_like, is_direct_pin=True)
        if reason:
            raise _err(reason, 409)


def pick_eligible_task_conn(
    conn: sqlite3.Connection, rows: List[sqlite3.Row], worker_id: str,
    *, is_direct_pin: bool = False, claim_lane: str = "",
) -> Optional[sqlite3.Row]:
    for row in rows:
        if check_worker_task_eligibility_conn(conn, worker_id, row, is_direct_pin=is_direct_pin, claim_lane=claim_lane) is None:
            return row
    return None


def effective_worker_lanes_conn(conn: sqlite3.Connection, worker_row: sqlite3.Row) -> List[str]:
    """Compute lanes a worker can safely cover (S10 excludes metered general/fallbacks)."""
    wid = str(_row_get(worker_row, "id", "") or "")
    profile = get_worker_profile_conn(conn, wid) or default_profile_dict(wid)
    primaries = _parse_json_list(_row_get(worker_row, "roles_json", "[]"))
    fallbacks = _parse_json_list(_row_get(worker_row, "fallbacks_json", "[]"))
    raw_lanes = primaries if profile["cost_model"] == "metered" else (primaries + fallbacks)
    denied = set(profile["denied_capabilities"])
    out: List[str] = []
    for lane in raw_lanes:
        low = lane.strip().lower()
        if not low or low in out or (profile["cost_model"] == "metered" and low in ("general", "*")):
            continue
        lane_caps = set(LANE_DEFAULT_CAPABILITIES.get(low, ()))
        if "*" in denied or low in denied or (lane_caps & denied):
            continue
        if profile["size"] == "light" and (low == "code" or "code" in lane_caps):
            continue
        out.append(low)
    return out


def origin_from_identity(ident: Optional[Dict[str, Any]]) -> str:
    """Derive S1 origin strictly from authenticated identity (never request body)."""
    if not ident:
        return "agent"
    if ident.get("human"):
        return "human"
    if ident.get("orchestrator"):
        return "orchestrator"
    return "orchestrator" if str(ident.get("origin") or "").strip().lower() == "orchestrator" else "agent"


def compute_origin_trail_conn(
    conn: sqlite3.Connection, task_id: str, *, origin: str = "human", parent_id: Optional[str] = None,
) -> Tuple[str, str, int]:
    """Return ``(origin, root_id, generation)`` for a newly created task (S1)."""
    clean_origin = normalize_origin(origin)
    pid = (parent_id or "").strip() or None
    prow = conn.execute("SELECT id, root_id, generation FROM tasks WHERE id=?", (pid,)).fetchone() if pid else None
    root_id = str(prow[1] or prow[0]) if prow else (pid or task_id)
    parent_gen = int(prow[2] or 0) if prow else 0
    gen = 0 if clean_origin == "human" else ((parent_gen + 1) if pid else (1 if clean_origin == "agent" else 0))
    return clean_origin, root_id, gen


def prepare_create_task_conn(
    conn: sqlite3.Connection, *, task_id: str, role: str, parent_id: Optional[str],
    assigned_worker: Optional[str], origin: str = "human", required_capabilities: Any = None,
    min_size: str = "", allow_metered: bool = False, max_cost_usd: Any = None,
) -> Dict[str, Any]:
    """Normalize Phase 1.1 create-task fields, compute S1 trail, and enforce safety floors."""
    req_caps = normalize_cap_list(required_capabilities, "required_capabilities")
    clean_min_size = normalize_size(min_size, allow_empty=True)
    clean_allow_metered = int(_parse_bool_flag(allow_metered, "allow_metered"))
    clean_max_cost = _parse_optional_cost(max_cost_usd)
    clean_origin, root_id, generation = compute_origin_trail_conn(conn, task_id, origin=origin, parent_id=parent_id)
    assert_worker_assignment_allowed_conn(conn, assigned_worker, {
        "role": role, "required_capabilities_json": json.dumps(req_caps),
        "min_size": clean_min_size, "allow_metered": clean_allow_metered,
    })
    return {
        "origin": clean_origin, "root_id": root_id, "generation": generation,
        "required_capabilities_json": json.dumps(req_caps), "min_size": clean_min_size,
        "allow_metered": clean_allow_metered, "max_cost_usd": clean_max_cost,
    }


def extract_create_task_phase1_kwargs(body: Dict[str, Any], ident: Dict[str, Any]) -> Dict[str, Any]:
    from board import reliability as rel_mod
    has_req, merged_req = rel_mod.extract_body_requires(body)
    return {
        "origin": origin_from_identity(ident), "required_capabilities": merged_req if has_req else None,
        "min_size": str(body.get("min_size") or ""), "allow_metered": body.get("allow_metered", False),
        "max_cost_usd": body.get("max_cost_usd"),
    }


def extract_update_task_phase1_kwargs(body: Dict[str, Any]) -> Dict[str, Any]:
    from board import reliability as rel_mod
    has_req, merged_req = rel_mod.extract_body_requires(body)
    out: Dict[str, Any] = {"required_capabilities": merged_req} if has_req else {}
    if "min_size" in body:
        out["min_size"] = "" if body.get("min_size") is None else str(body.get("min_size"))
    if "allow_metered" in body:
        out["allow_metered"] = body.get("allow_metered")
    if "max_cost_usd" in body:
        out.update({"max_cost_usd": body.get("max_cost_usd"), "has_max_cost_usd": True})
    return out


def enrich_task_profile_fields(task_dict: Dict[str, Any]) -> None:
    caps = _parse_json_list(task_dict.get("required_capabilities_json"))
    task_dict.update({
        "required_capabilities": caps, "requires": list(caps),
        "excluded_workers": _parse_json_list(task_dict.get("excluded_workers_json")),
        "allow_metered": bool(task_dict.get("allow_metered", 0)), "needs_admin": bool(task_dict.get("needs_admin", 0)),
        "needs_input_locked": bool(task_dict.get("needs_input_locked", 0)),
    })


def parse_profile_payload(body: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(body, dict):
        raise _err("Request body must be a JSON object.", 400)
    out = {k: body[k] for k in (*PROFILE_LOCKABLE_FIELDS, "locked_by_human") if k in body}
    if "admin_policy" not in out and "admin_policy_json" in body:
        out["admin_policy"] = body["admin_policy_json"]
    if "lock_fields" in body:
        out["lock_fields"] = _parse_bool_flag(body.get("lock_fields"), "lock_fields")
    return out


class ProfilesStoreMixin:
    """Mixin exposing server-authoritative ``worker_profiles`` CRUD on ``BoardStore``."""

    def _with_profile_conn(self, write: bool, fn: Any) -> Any:
        with self._lock:
            conn = self._connect()
            try:
                if write:
                    conn.execute("BEGIN IMMEDIATE")
                res = fn(conn)
                if write:
                    conn.execute("COMMIT")
                return res
            except Exception:
                if write:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def get_worker_profile(self, worker_id: str) -> Optional[Dict[str, Any]]:
        return self._with_profile_conn(False, lambda c: get_worker_profile_conn(c, worker_id))

    def list_worker_profiles(self) -> List[Dict[str, Any]]:
        return self._with_profile_conn(False, list_worker_profiles_conn)

    def upsert_worker_profile(self, worker_id: str, **kwargs: Any) -> Dict[str, Any]:
        return self._with_profile_conn(True, lambda c: upsert_worker_profile_conn(c, worker_id, **kwargs))

    def delete_worker_profile(self, worker_id: str, *, is_human: bool = False) -> Dict[str, Any]:
        return self._with_profile_conn(True, lambda c: delete_worker_profile_conn(c, worker_id, is_human=is_human))
