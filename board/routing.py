#!/usr/bin/env python3
"""board/routing.py — Pull modes (A1), cost/budget pools (A2), cloud registration (A5) & owner suggestion (stdlib only).

Centralizes Phase 1.6 routing helpers so ``board/store.py``, ``board/mcp.py``, and
``board/catalog_store.py`` stay within ``LINT_BUDGET.md`` ceilings:
  - 6 pull modes (``auto``, ``look_on_wake``, ``manual``, ``maintenance_only``, ``session``, ``scheduled``)
  - ``next_look_at`` scheduled-worker liveness and ``defer_reason`` (``low_mem``, ``avmc_pressure``)
  - ``cost_model`` / shared ``budget_pool_id`` exhaustion and 80% priority reserve hooks (A2, S10)
  - Wildcard read-only token coverage exclusion (§6.3, §13 Risk 15)
  - Explicit workerless MCP claim capability/health fallback and session-appropriate leases
  - ``suggest_owner_conn()`` deterministic owner ranking with full filter diagnostics

Provenance:
- Assistant Involvement: Created with Google Antigravity
- Models: Gemini Neon (High) [design/plan], Gemini Helium (High) [build]
- Timestamp: 2026-12-30T21:40:00Z
- Ref: GBK-82c57348
"""

from __future__ import annotations

import json
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

from board import profiles as profiles_mod

VALID_PULL_MODES = ("auto", "look_on_wake", "manual", "maintenance_only", "session", "scheduled")
VALID_PULL_MODE_SET = frozenset(VALID_PULL_MODES)
VALID_DEFER_REASONS = ("", "low_mem", "avmc_pressure", "disk_low")
VALID_DEFER_REASON_SET = frozenset(VALID_DEFER_REASONS)

SCHEDULED_LOOK_GRACE_SEC = 900
MAX_NEXT_LOOK_HORIZON_SEC = 30 * 86400
MAX_SCHEDULED_STALE_SEC = 7 * 86400
CLOUD_SESSION_LEASE_SEC = 3600
DEFAULT_CLI_LEASE_SEC = 900
BUDGET_PRIORITY_RESERVE_PCT = 80
BUDGET_RESERVE_LOW_PRIORITY_MAX = 2
_POOL_ACTIVE_WINDOW_SEC = 86400
_PULL_MODE_RANK = {"auto": 0, "look_on_wake": 1, "scheduled": 2, "session": 3}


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
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(v).strip().lower() for v in raw if str(v).strip()]
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        try:
            parsed = json.loads(s)
            return [str(v).strip().lower() for v in parsed if str(v).strip()] if isinstance(parsed, list) else []
        except ValueError:
            return [p.strip().lower() for p in s.split(",") if p.strip()]
    return []


def _to_float(val: Any) -> Optional[float]:
    if val is None or isinstance(val, bool) or val == "":
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return None if (num != num or num in (float("inf"), float("-inf"))) else num


def _to_int(val: Any) -> Optional[int]:
    if val is None or isinstance(val, (bool, float)) or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def normalize_pull_mode(val: Any, default: str = "auto") -> str:
    """Validate and normalize a worker ``pull_mode`` value (A1)."""
    s = str(val if val is not None and str(val).strip() else default).strip().lower()
    if s not in VALID_PULL_MODE_SET:
        raise _err(f"Invalid pull_mode '{val}'. Must be one of: {', '.join(VALID_PULL_MODES)}.", 400)
    return s


def is_autonomous_pull_mode(pull_mode: Any) -> bool:
    """Return True when ``pull_mode`` autonomously drains lanes without human/session wake."""
    return str(pull_mode or "auto").strip().lower() == "auto"


def normalize_defer_reason(val: Any) -> str:
    """Validate and normalize a worker ``defer_reason`` value."""
    s = "" if val is None else str(val).strip().lower()
    if s not in VALID_DEFER_REASON_SET:
        raise _err(f"Invalid defer_reason '{val}'. Must be one of: '', low_mem, avmc_pressure, disk_low.", 400)
    return s


def normalize_next_look_at(val: Any, now: Optional[int] = None) -> Optional[int]:
    """Validate a worker ``next_look_at`` Unix timestamp (0/empty/None clears)."""
    if val is None or val == "":
        return None
    if isinstance(val, (bool, float)):
        raise _err("next_look_at must be an integer Unix timestamp.", 400)
    try:
        ts = int(val)
    except (TypeError, ValueError) as exc:
        raise _err("next_look_at must be an integer Unix timestamp.", 400) from exc
    if ts == 0:
        return None
    if ts < 0:
        raise _err("next_look_at must be a non-negative Unix timestamp.", 400)
    now_ts = int(time.time()) if now is None else int(now)
    if ts > now_ts + MAX_NEXT_LOOK_HORIZON_SEC:
        raise _err("next_look_at cannot be more than 30 days in the future.", 400)
    return ts


def parse_worker_meta(row_or_meta: Any) -> Dict[str, Any]:
    """Decode a worker row's ``meta_json`` or accept a raw meta dict."""
    if isinstance(row_or_meta, dict) and "meta_json" not in row_or_meta:
        return row_or_meta
    raw = _row_get(row_or_meta, "meta_json", "{}")
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def worker_is_online(row: Any, now: int, offline_sec: int = 180) -> bool:
    """Return True if a worker is within its heartbeat window or scheduled ``next_look_at``."""
    last_seen = int(_row_get(row, "last_seen_at", 0) or 0)
    if last_seen > 0 and (now - last_seen) <= offline_sec:
        return True
    pull_mode = str(_row_get(row, "pull_mode", "auto") or "auto").strip().lower()
    agent_type = str(_row_get(row, "agent_type", "cli") or "cli").strip().lower()
    next_look = _to_int(_row_get(row, "next_look_at", None))
    if next_look and next_look > 0 and (
        pull_mode == "scheduled" or (agent_type == "cloud" and pull_mode in ("scheduled", "session"))
    ):
        return last_seen > 0 and (now - last_seen) <= MAX_SCHEDULED_STALE_SEC and now <= (next_look + SCHEDULED_LOOK_GRACE_SEC)
    return False


def filter_active_token_entries(
    active_tokens: Optional[List[Dict[str, Any]]],
    now: int,
    window_sec: int = 86400,
) -> List[Dict[str, Any]]:
    """Project recently used, scoped, non-wildcard, unbound agent tokens as passive session coverage.

    Wildcard (``roles=["*"]``), ``human``, ``advisor``, ``read_only``, ``orchestrator``, and
    ``bound_worker_id`` tokens are excluded so they never fabricate ghost worker coverage.
    """
    out: List[Dict[str, Any]] = []
    for tok in active_tokens or []:
        if (
            tok.get("advisor")
            or tok.get("human")
            or tok.get("read_only")
            or bool(tok.get("orchestrator"))
            or bool(str(tok.get("bound_worker_id") or "").strip())
        ):
            continue
        lu = tok.get("last_used_at")
        if lu is None or (now - int(lu)) > window_sec:
            continue
        h = str(tok.get("harness") or "").strip().lower()
        if h in ("", "web-ui", "cli", "generic"):
            continue
        roles = [str(r).strip().lower() for r in (tok.get("roles") or []) if str(r).strip()]
        if not roles or "*" in roles:
            continue
        ident_id = str(tok.get("label") or tok.get("prefix") or "").strip()
        if not ident_id:
            continue
        out.append({"id": ident_id, "harness": h, "lanes": roles, "online": True, "paused": False, "pull_mode": "session"})
    return out


def meta_indicates_budget_exhausted(
    meta: Dict[str, Any],
    now: int,
) -> Tuple[bool, Optional[float], Optional[int], str]:
    """Inspect optional worker budget telemetry in ``meta`` (A2/S10)."""
    exhausted = False
    reasons: List[str] = []
    usage_pct = _to_float(meta.get("budget_pct"))
    cooldown_raw = _to_int(meta.get("budget_cooldown_until"))
    cooldown_until: Optional[int] = cooldown_raw if (cooldown_raw and cooldown_raw > now) else None
    flag = meta.get("budget_exhausted")
    if flag in (True, 1, "1", "true", "True"):
        exhausted = True
        reasons.append("budget_exhausted")
    if usage_pct is not None and usage_pct >= 100.0:
        exhausted = True
        reasons.append(f"budget_pct={usage_pct:g}")
    rem_usd = _to_float(meta.get("budget_remaining_usd"))
    if rem_usd is not None and rem_usd <= 0.0:
        exhausted = True
        reasons.append(f"budget_remaining_usd={rem_usd:g}")
    if cooldown_until is not None:
        exhausted = True
        reasons.append(f"cooldown_until={cooldown_until}")
    return exhausted, usage_pct, cooldown_until, ", ".join(reasons)


def get_worker_budget_status_conn(conn: sqlite3.Connection, worker_id: str, *, now: Optional[int] = None) -> Dict[str, Any]:
    """Compute budget pool status for ``worker_id`` across any shared ``budget_pool_id``."""
    now_ts = int(time.time()) if now is None else int(now)
    wid = (worker_id or "").strip()
    profile = profiles_mod.get_worker_profile_conn(conn, wid) or profiles_mod.default_profile_dict(wid)
    pool_id, cost_model = str(profile.get("budget_pool_id") or "").strip(), str(profile.get("cost_model") or "flat").strip().lower()
    rows_to_check: List[sqlite3.Row] = []
    seen_ids: set[str] = set()
    own_row = conn.execute("SELECT * FROM workers WHERE lower(id)=lower(?)", (wid,)).fetchone() if wid else None
    if own_row is not None:
        rows_to_check.append(own_row)
        seen_ids.add(str(own_row["id"]).lower())
    if pool_id and profiles_mod._has_table(conn, "worker_profiles"):
        for (pid,) in conn.execute("SELECT worker_id FROM worker_profiles WHERE lower(budget_pool_id)=lower(?)", (pool_id,)).fetchall():
            if str(pid).lower() in seen_ids:
                continue
            prow = conn.execute("SELECT * FROM workers WHERE lower(id)=lower(?)", (str(pid),)).fetchone()
            last_seen = int(_row_get(prow, "last_seen_at", 0) or 0) if prow is not None else 0
            if prow is not None and (worker_is_online(prow, now_ts) or (last_seen > 0 and (now_ts - last_seen) <= _POOL_ACTIVE_WINDOW_SEC)):
                rows_to_check.append(prow)
                seen_ids.add(str(pid).lower())
    exhausted, usage_pct, cooldown_until, reasons = False, None, None, []
    for row in rows_to_check:
        r_exh, r_pct, r_cd, r_reason = meta_indicates_budget_exhausted(parse_worker_meta(row), now_ts)
        if r_exh:
            exhausted = True
            reasons.append(f"{row['id']}: {r_reason or 'exhausted'}")
        if r_pct is not None and (usage_pct is None or r_pct > usage_pct):
            usage_pct = r_pct
        if r_cd is not None and (cooldown_until is None or r_cd > cooldown_until):
            cooldown_until = r_cd
    return {
        "worker_id": wid, "cost_model": cost_model, "budget_pool_id": pool_id,
        "exhausted": exhausted, "usage_pct": usage_pct, "cooldown_until": cooldown_until, "reason": "; ".join(reasons),
    }


def check_budget_for_priority(budget_status: Dict[str, Any], priority: Any) -> Optional[str]:
    """Return a refusal reason if budget is exhausted or >=80% reserve blocks low priority."""
    if budget_status.get("exhausted"):
        return f"over_budget: {budget_status.get('reason') or 'budget pool exhausted'}"
    pct = budget_status.get("usage_pct")
    try:
        prio = int(priority if priority is not None else 0)
    except (TypeError, ValueError):
        prio = 0
    if pct is not None and pct >= BUDGET_PRIORITY_RESERVE_PCT and prio <= BUDGET_RESERVE_LOW_PRIORITY_MAX:
        return f"budget_priority_reserve: pool at {pct:g}% (>= {BUDGET_PRIORITY_RESERVE_PCT}%); reserved for priority >= {BUDGET_RESERVE_LOW_PRIORITY_MAX + 1}"
    return None


def worker_is_covering_conn(conn: sqlite3.Connection, row: Any, now: int, offline_sec: int = 180) -> bool:
    """Return True if a registered worker actively covers its lanes right now."""
    if not worker_is_online(row, now, offline_sec):
        return False
    wid = str(_row_get(row, "id", "") or "").strip()
    return check_worker_claim_gate_conn(conn, wid, manual=False, now=now) is None


def check_worker_claim_gate_conn(
    conn: sqlite3.Connection, worker_id: str, *, manual: bool = False, is_mcp: bool = False, now: Optional[int] = None,
) -> Optional[str]:
    """Return a refusal reason when a worker is barred from claiming, else None."""
    wid = (worker_id or "").strip()
    if not wid:
        return None
    now_ts = int(time.time()) if now is None else int(now)
    profile = profiles_mod.get_worker_profile_conn(conn, wid)
    if profile and profile.get("board_access") == "none":
        return "board_access='none'"
    wrow = conn.execute("SELECT * FROM workers WHERE lower(id)=lower(?)", (wid,)).fetchone()
    if wrow is not None:
        pm = str(_row_get(wrow, "pull_mode", "auto") or "auto").strip().lower()
        if pm == "maintenance_only" or int(_row_get(wrow, "paused", 0) or 0):
            return "paused_for_claims"
        if pm == "manual" and not manual:
            return "pull_mode='manual' requires explicit manual claim"
        if str(_row_get(wrow, "auth_state", "ok") or "ok").strip().lower() == "needs_signin":
            return "auth_state='needs_signin'"
        deg = str(_row_get(wrow, "degraded_reason", "") or _row_get(wrow, "defer_reason", "") or "").strip().lower()
        if deg == "disk_low" and not manual:
            return "degraded_reason='disk_low'"
        bu = _to_int(_row_get(wrow, "bench_until", None))
        if bu is not None and bu > now_ts:
            return "benched"
    bstat = get_worker_budget_status_conn(conn, wid, now=now_ts)
    if bstat["exhausted"]:
        return f"over_budget: {bstat['reason']}" if bstat.get("reason") else "over_budget"
    return None


def filter_claimable_rows_conn(
    conn: sqlite3.Connection, rows: List[sqlite3.Row], worker_id: str, *, is_mcp: bool = False, now: Optional[int] = None,
) -> List[sqlite3.Row]:
    """Filter candidate ready rows for budget priority reserve and workerless MCP fallback."""
    if not rows:
        return []
    wid, now_ts = (worker_id or "").strip(), (int(time.time()) if now is None else int(now))
    bstat = get_worker_budget_status_conn(conn, wid, now=now_ts) if wid else {"exhausted": False, "usage_pct": None}
    has_worker_row = bool(wid) and conn.execute("SELECT 1 FROM workers WHERE lower(id)=lower(?)", (wid,)).fetchone() is not None
    out: List[sqlite3.Row] = []
    for row in rows:
        if check_budget_for_priority(bstat, _row_get(row, "priority", 0)) is not None:
            continue
        if is_mcp and not has_worker_row and (bool(_row_get(row, "needs_admin", 0)) or _row_get(row, "install_request_json")):
            continue
        out.append(row)
    return out


def compute_mcp_claim_lease_sec_conn(
    conn: sqlite3.Connection, worker_id: str, harness: str, requested_lease_sec: Optional[int] = None,
) -> int:
    """Choose a session-appropriate lease duration for MCP claims (A5)."""
    if requested_lease_sec is not None:
        return max(60, min(7200, int(requested_lease_sec)))
    wid = (worker_id or "").strip()
    wrow = conn.execute("SELECT agent_type, pull_mode FROM workers WHERE lower(id)=lower(?)", (wid,)).fetchone() if wid else None
    if wrow is not None:
        atype = str(_row_get(wrow, "agent_type", "cli") or "cli").strip().lower()
        pm = str(_row_get(wrow, "pull_mode", "auto") or "auto").strip().lower()
        return CLOUD_SESSION_LEASE_SEC if (atype == "cloud" or pm in ("scheduled", "session")) else DEFAULT_CLI_LEASE_SEC
    h_clean = (harness or "").strip().lower()
    hrow = conn.execute("SELECT agent_type FROM harnesses WHERE lower(id)=?", (h_clean,)).fetchone() if h_clean else None
    if hrow and str(hrow[0] or "").strip().lower() == "cloud":
        return CLOUD_SESSION_LEASE_SEC
    return CLOUD_SESSION_LEASE_SEC


def _check_install_eligibility(profile: Dict[str, Any], worker_id: str, install_raw: Any) -> Optional[str]:
    if not install_raw:
        return None
    req = install_raw if isinstance(install_raw, dict) else None
    if req is None and isinstance(install_raw, str):
        try:
            parsed = json.loads(install_raw)
            req = parsed if isinstance(parsed, dict) else None
        except ValueError:
            req = None
    if not req:
        return None
    target = str(req.get("target_worker") or "").strip()
    if target and target.lower() != worker_id.lower():
        return f"install_target_mismatch: requires '{target}'"
    if not profile.get("allow_installs"):
        return "allow_installs=0"
    items = req.get("items") or []
    if any(isinstance(it, dict) and bool(it.get("sudo")) for it in items) and not profile.get("allow_sudo_installs"):
        return "allow_sudo_installs=0"
    return None


def suggest_owner_conn(
    conn: sqlite3.Connection,
    card_spec: Dict[str, Any],
    *,
    include_offline: bool = False,
    now: Optional[int] = None,
    offline_sec: int = 180,
) -> Dict[str, Any]:
    """Deterministically rank eligible workers for a card and explain filtered-out workers."""
    now_ts = int(time.time()) if now is None else int(now)
    spec = dict(card_spec or {})
    tid = str(spec.get("task_id") or spec.get("id") or "").strip()
    if tid and "role" not in spec:
        trow = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not trow:
            raise _err(f"Task '{tid}' not found.", 404)
        spec = dict(trow)

    from board import reliability as rel_mod

    card_role = profiles_mod._resolve_lane_safe(conn, str(spec.get("role") or "general"))
    has_req, merged_req = rel_mod.extract_body_requires(spec)
    req_caps = merged_req if has_req and merged_req is not None else []
    min_size = profiles_mod.normalize_size(spec.get("min_size", ""), allow_empty=True)
    allow_metered = bool(spec.get("allow_metered", False))
    try:
        card_priority = int(spec.get("priority") if spec.get("priority") is not None else 1)
    except (TypeError, ValueError):
        card_priority = 1
    req_harness = str(spec.get("assigned_harness") or "").strip().lower()
    pinned_worker = str(spec.get("assigned_worker") or "").strip()
    excl_raw = spec.get("excluded_workers") if "excluded_workers" in spec else spec.get("excluded_workers_json")
    excl_list = _parse_json_list(excl_raw)
    needs_admin = bool(spec.get("needs_admin", False))
    install_raw = spec.get("install_request") if "install_request" in spec else spec.get("install_request_json")

    card_like = {
        "role": card_role,
        "required_capabilities_json": json.dumps(req_caps),
        "min_size": min_size,
        "allow_metered": int(allow_metered),
        "excluded_workers_json": json.dumps(excl_list),
    }

    worker_rows = conn.execute("SELECT * FROM workers ORDER BY lower(id) ASC").fetchall()
    candidates: List[Tuple[tuple, Dict[str, Any]]] = []
    filtered_out: List[Dict[str, Any]] = []

    for wrow in worker_rows:
        wid = str(wrow["id"])
        profile = profiles_mod.get_worker_profile_conn(conn, wid) or profiles_mod.default_profile_dict(wid)
        pm = str(_row_get(wrow, "pull_mode", "auto") or "auto").strip().lower()
        paused = bool(_row_get(wrow, "paused", 0))
        auth_state = str(_row_get(wrow, "auth_state", "ok") or "ok").strip().lower()
        bench_until = _to_int(_row_get(wrow, "bench_until", None))
        benched = bench_until is not None and bench_until > now_ts
        online = worker_is_online(wrow, now_ts, offline_sec)
        defer_reason = str(_row_get(wrow, "defer_reason", "") or "").strip().lower()
        degraded_reason = str(_row_get(wrow, "degraded_reason", "") or ("disk_low" if defer_reason == "disk_low" else "")).strip().lower()
        status = str(_row_get(wrow, "status", "idle") or "idle").strip().lower()
        wharness = str(_row_get(wrow, "harness", "") or "").strip().lower()
        cost_model = str(profile.get("cost_model") or "flat").strip().lower()
        board_access = str(profile.get("board_access") or "cli").strip().lower()
        bstat = get_worker_budget_status_conn(conn, wid, now=now_ts)
        is_direct_pin = bool(pinned_worker) and wid.lower() == pinned_worker.lower()

        reasons: List[str] = []
        if pm == "maintenance_only":
            reasons.append("pull_mode='maintenance_only'")
        elif pm == "manual":
            reasons.append("pull_mode='manual'")
        if paused and pm != "maintenance_only":
            reasons.append("paused")
        if auth_state == "needs_signin":
            reasons.append("auth_state='needs_signin'")
        if degraded_reason == "disk_low":
            reasons.append("degraded_reason='disk_low'")
        if tid and rel_mod.is_worker_quarantined_conn(conn, {"id": tid, "role": card_role}, wid):
            reasons.append("auth_quarantined")
        if benched:
            reasons.append("benched")
        if board_access == "none":
            reasons.append("board_access='none'")
        if not online and not include_offline:
            reasons.append("offline")
        if pinned_worker and not is_direct_pin:
            reasons.append(f"pinned_to='{pinned_worker}'")
        if req_harness and wharness != req_harness:
            reasons.append("harness_mismatch")

        elig_err = profiles_mod.check_worker_task_eligibility_conn(
            conn, wid, card_like, is_direct_pin=is_direct_pin, claim_lane=card_role,
        )
        if elig_err:
            reasons.append(elig_err)

        budget_err = check_budget_for_priority(bstat, card_priority)
        if budget_err:
            reasons.append(budget_err)

        denied = set(profile.get("denied_capabilities") or [])
        if needs_admin and ("admin" in denied or "*" in denied):
            reasons.append("denied_admin")

        inst_err = _check_install_eligibility(profile, wid, install_raw)
        if inst_err:
            reasons.append(inst_err)

        primaries = {profiles_mod._resolve_lane_safe(conn, r) for r in _parse_json_list(_row_get(wrow, "roles_json", "[]"))}
        eff_lanes = {profiles_mod._resolve_lane_safe(conn, r) for r in profiles_mod.effective_worker_lanes_conn(conn, wrow)}
        primary_match = "*" in primaries or card_role in primaries
        lane_match = "*" in eff_lanes or card_role in eff_lanes
        if not is_direct_pin and not lane_match:
            reasons.append(f"lane_not_covered: '{card_role}'")

        if reasons:
            filtered_out.append({"worker_id": wid, "reasons": reasons})
            continue

        size = str(profile.get("size") or "standard").strip().lower()
        usage_pct = bstat.get("usage_pct")
        sort_key = (
            0 if is_direct_pin else 1, 0 if cost_model == "flat" else 1, 0 if online else 1,
            0 if not defer_reason else 1, _PULL_MODE_RANK.get(pm, 4), 0 if primary_match else 1,
            0 if status == "idle" else 1, float(usage_pct) if usage_pct is not None else 0.0,
            -profiles_mod.SIZE_RANK.get(size, 2), wid.lower(),
        )
        candidates.append((sort_key, {
            "worker_id": wid, "harness": str(_row_get(wrow, "harness", "") or ""),
            "agent_type": str(_row_get(wrow, "agent_type", "cli") or "cli"), "pull_mode": pm,
            "next_look_at": _row_get(wrow, "next_look_at", None), "defer_reason": defer_reason,
            "online": online, "status": status, "cost_model": cost_model,
            "budget_pool_id": bstat.get("budget_pool_id") or "", "budget_usage_pct": usage_pct,
            "size": size, "primary_lane_match": primary_match,
        }))

    candidates.sort(key=lambda pair: pair[0])
    ranked = [c for _, c in candidates]
    return {
        "suggested_owner": ranked[0]["worker_id"] if ranked else None,
        "candidates": ranked, "filtered_out": filtered_out,
        "card": {
            "task_id": tid or None, "role": card_role, "required_capabilities": req_caps, "requires": list(req_caps),
            "min_size": min_size, "allow_metered": allow_metered, "priority": card_priority,
            "assigned_harness": req_harness or None, "assigned_worker": pinned_worker or None,
            "needs_admin": needs_admin,
        },
    }


def extract_worker_config_kwargs(body: Dict[str, Any]) -> Dict[str, Any]:
    """Extract optional Phase 1.6 & v0.2.0 worker config fields from an HTTP JSON body."""
    out: Dict[str, Any] = {}
    if body.get("pull_mode") not in (None, ""):
        out["pull_mode"] = str(body["pull_mode"])
    for key in ("next_look_at", "defer_reason", "degraded_reason", "capabilities"):
        if key in body:
            out[key] = body[key]
    return out


def extract_heartbeat_kwargs(body: Dict[str, Any]) -> Dict[str, Any]:
    """Extract ``meta`` (incl. ``meta_json`` / ``supports_install_v1``) and Phase 1.6 heartbeat fields."""
    meta: Optional[Dict[str, Any]] = None
    if isinstance(body.get("meta"), dict):
        meta = body["meta"]
    elif isinstance(body.get("meta_json"), str) and body["meta_json"].strip():
        try:
            parsed = json.loads(body["meta_json"])
        except ValueError as exc:
            raise _err("Invalid JSON in 'meta_json'.", 400) from exc
        if not isinstance(parsed, dict):
            raise _err("meta_json must decode to a JSON object.", 400)
        meta = parsed
    elif isinstance(body.get("meta_json"), dict):
        meta = body["meta_json"]
    if body.get("supports_install_v1") in (True, 1, "1", "true"):
        meta = {**(meta or {}), "supports_install_v1": True}
    out = extract_worker_config_kwargs(body)
    out["meta"] = meta
    for key in ("cost_model", "budget_pool_id", "board_access", "auth_state"):
        raw = body.get(key)
        if raw is not None:
            val = str(raw).strip()
            if val:
                out[key] = val
    return out
