#!/usr/bin/env python3
"""board/lead_policy.py — 5-tier oversight lattice, lane tier floors, S2 delegation & S3/S4/S14 quotas (stdlib only).

Defines the monotonic 5-tier oversight lattice (`silent < notify < pair < review < gate`),
resolves lane-level default tier floors, enforces S2 pull-worker stay-home vs.
`orchestrator` fleet delegation, S3 delegation depth caps, S4 per-tree and rolling
creation rate caps, S10 metered spend opt-in guard, and S14 non-human `needs_admin`
proposal quotas.

Provenance:
- Assistant Involvement: Assisted by Google Antigravity
- Models: Gemini 4 Neon (High)
- Timestamp: 2026-12-31T00:55:00Z
- Ref: GBK-e2d6504a
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any, Dict, Optional, Tuple

TIER_RANK: Dict[str, int] = {
    "silent": 0,
    "notify": 1,
    "pair": 2,
    "review": 3,
    "gate": 4,
}
VALID_TIERS: frozenset[str] = frozenset(TIER_RANK.keys())
SIGNOFF_TIERS: Tuple[str, ...] = ("gate", "review", "pair")

DEFAULT_MAX_GENERATION = 3
DEFAULT_ROOT_TASK_CAP = 32
DEFAULT_AGENT_HOURLY_CAP = 10
DEFAULT_AGENT_OPEN_CAP = 20
DEFAULT_ORCHESTRATOR_HOURLY_CAP = 40
DEFAULT_ORCHESTRATOR_OPEN_CAP = 60
AGENT_ADMIN_MAX_OPEN_PER_ACTOR = 2
AGENT_ADMIN_MAX_PER_HOUR_BOARD = 3


def _err(msg: str, status_code: int = 400) -> Exception:
    from board.store import BoardError

    return BoardError(msg, status_code)


def _env_int(name: str, default: int, *, minimum: int = 0) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(minimum, int(raw))
    except ValueError:
        return default


def _has_table(conn: sqlite3.Connection, table_name: str) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        ).fetchone()
    )


def max_tier(tier_a: str, tier_b: str) -> str:
    """Return the stricter of two valid oversight tiers."""
    a = str(tier_a or "notify").strip().lower()
    b = str(tier_b or "notify").strip().lower()
    ra = TIER_RANK.get(a, TIER_RANK["notify"])
    rb = TIER_RANK.get(b, TIER_RANK["notify"])
    return a if ra >= rb else b


def lane_default_tier_conn(conn: sqlite3.Connection, role: str) -> str:
    """Return the target lane's `default_tier` (resolving lane aliases; fallback `'notify'`)."""
    raw = str(role or "general").strip().lower() or "general"
    if raw == "*" or not _has_table(conn, "lanes"):
        return "notify"
    rows = conn.execute("SELECT name, aliases_json, default_tier FROM lanes").fetchall()
    matched = None
    for row in rows:
        if str(row["name"] or "").strip().lower() == raw:
            matched = row
            break
    if matched is None:
        for row in rows:
            try:
                aliases = json.loads(row["aliases_json"] or "[]")
            except ValueError:
                aliases = []
            if isinstance(aliases, list) and any(str(a).strip().lower() == raw for a in aliases):
                matched = row
                break
    if matched is None:
        return "notify"
    dt = str(matched["default_tier"] or "notify").strip().lower()
    return dt if dt in TIER_RANK else "notify"


def resolve_create_tier_conn(
    conn: sqlite3.Connection,
    role: str,
    requested_tier: Optional[str],
    *,
    is_human_caller: bool,
    tier_explicit: bool = True,
) -> str:
    """Resolve effective card creation tier against the lane's `default_tier` floor.

    When `tier_explicit` is False or `requested_tier` is empty, defaults to the
    lane's `default_tier`. Non-human callers are monotonically clamped so
    `TIER_RANK[tier] >= TIER_RANK[lane_default_tier]`.
    """
    lane_tier = lane_default_tier_conn(conn, role)
    req = str(requested_tier or "").strip().lower()
    if not tier_explicit or not req:
        tier = lane_tier
    else:
        if req not in TIER_RANK:
            raise _err(
                f"Invalid tier '{requested_tier}'. Must be one of: {', '.join(sorted(VALID_TIERS))}.",
                400,
            )
        tier = req
    if not is_human_caller and TIER_RANK[tier] < TIER_RANK[lane_tier]:
        return lane_tier
    return tier


def enforce_creation_policy_conn(
    conn: sqlite3.Connection,
    *,
    identity: Optional[Dict[str, Any]],
    origin: str,
    author: str,
    parent_id: Optional[str],
    root_id: Optional[str],
    generation: int,
    role: str,
    tier: str,
    assigned_worker: str = "",
    assigned_harness: str = "",
    allow_metered: bool = False,
    has_orthogonal_gate: bool = False,
    batch_size: int = 1,
    now: Optional[int] = None,
) -> str:
    """Enforce S10 metered opt-in, S3 depth cap, pull-worker lease parent, S4 quotas & S2 delegation.

    Returns the effective `tier` (coerced to `'gate'` when a bound pull-worker
    creates an unpinned or cross-worker card under S2) or raises `BoardError`.
    """
    del assigned_harness
    eff_tier = str(tier or "notify").strip().lower()
    if eff_tier not in TIER_RANK:
        raise _err(f"Invalid tier '{tier}'. Must be one of: {', '.join(sorted(VALID_TIERS))}.", 400)

    clean_origin = str(origin or "human").strip().lower() or "human"
    if identity is None or clean_origin == "human" or bool(identity.get("human")):
        return eff_tier

    eff_tier = resolve_create_tier_conn(
        conn, role, eff_tier, is_human_caller=False, tier_explicit=True
    )

    # S10 Metered Spend Guard: only human tokens may opt cards into metered compute.
    if bool(allow_metered):
        raise _err("Enabling allow_metered requires a human token.", 403)

    # S3 Generation Cap.
    max_gen = _env_int("AGENT_BOARD_MAX_GENERATION", DEFAULT_MAX_GENERATION, minimum=0)
    if int(generation) > max_gen:
        raise _err(f"Maximum delegation depth ({max_gen}) exceeded.", 409)

    now_ts = int(time.time()) if now is None else int(now)
    bound_wid = str(identity.get("bound_worker_id") or "").strip()

    # Pull-Worker Mandatory Active-Lease parent_id (exempt when S13 install or S14 needs_admin owner gate locks execution).
    if bound_wid and clean_origin == "agent" and not has_orthogonal_gate:
        pid = str(parent_id or "").strip()
        if not pid:
            raise _err(
                "Autonomous pull-workers must attach parent_id of their active claimed task when creating child cards.",
                403,
            )
        prow = conn.execute(
            "SELECT status, worker_id, lease_expires_at FROM tasks WHERE id=?",
            (pid,),
        ).fetchone()
        if (
            not prow
            or str(prow["status"] or "") != "running"
            or str(prow["worker_id"] or "").strip().lower() != bound_wid.lower()
            or (prow["lease_expires_at"] is not None and int(prow["lease_expires_at"]) < now_ts)
        ):
            raise _err(
                f"Pull-worker '{bound_wid}' can only create child cards under an active running task it holds (parent_id='{pid}').",
                403,
            )

    # S4 Tree & Rolling Rate Caps.
    batch = max(1, int(batch_size or 1))
    rid = str(root_id or "").strip()
    if rid:
        root_cap = _env_int("AGENT_BOARD_ROOT_TASK_CAP", DEFAULT_ROOT_TASK_CAP, minimum=1)
        tree_cnt = int(
            conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE root_id=? AND COALESCE(origin, 'human') != 'human'",
                (rid,),
            ).fetchone()[0]
        )
        if tree_cnt + batch > root_cap:
            raise _err(f"Root task delegation cap ({root_cap} non-human cards) exceeded.", 429)

    if clean_origin == "orchestrator":
        hourly_cap = _env_int("AGENT_BOARD_ORCHESTRATOR_HOURLY_CAP", DEFAULT_ORCHESTRATOR_HOURLY_CAP, minimum=1)
        open_cap = _env_int("AGENT_BOARD_ORCHESTRATOR_OPEN_CAP", DEFAULT_ORCHESTRATOR_OPEN_CAP, minimum=1)
    else:
        hourly_cap = _env_int("AGENT_BOARD_AGENT_HOURLY_CAP", DEFAULT_AGENT_HOURLY_CAP, minimum=1)
        open_cap = _env_int("AGENT_BOARD_AGENT_OPEN_CAP", DEFAULT_AGENT_OPEN_CAP, minimum=1)

    clean_author = str(author or "").strip()
    if clean_author:
        hr_cnt = int(
            conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE COALESCE(origin, 'human') != 'human' "
                "AND lower(COALESCE(created_by, '')) = lower(?) AND created_at >= ?",
                (clean_author, now_ts - 3600),
            ).fetchone()[0]
        )
        if hr_cnt + batch > hourly_cap:
            raise _err(
                f"Hourly {clean_origin} card creation cap ({hourly_cap}/hr) exceeded for '{clean_author}'.",
                429,
            )
        open_cnt = int(
            conn.execute(
                "SELECT COUNT(*) FROM tasks WHERE COALESCE(origin, 'human') != 'human' "
                "AND lower(COALESCE(created_by, '')) = lower(?) AND status NOT IN ('done', 'archived')",
                (clean_author,),
            ).fetchone()[0]
        )
        if open_cnt + batch > open_cap:
            raise _err(
                f"Open {clean_origin} card cap ({open_cap} open) exceeded for '{clean_author}'.",
                429,
            )

    # S2 Stay-Home vs. orchestrator Fleet Delegation.
    if clean_origin == "orchestrator" or bool(identity.get("admin")):
        return eff_tier
    if clean_origin == "agent" and bound_wid:
        aw = str(assigned_worker or "").strip()
        if not aw or aw.lower() != bound_wid.lower():
            return "gate"
    return eff_tier


def enforce_agent_admin_caps_conn(
    conn: sqlite3.Connection,
    *,
    actor: str,
    origin: str,
    needs_admin: bool,
    exclude_task_id: str = "",
    now: Optional[int] = None,
) -> None:
    """Enforce S14 non-human `needs_admin` proposal caps (max 2 open/actor, max 3/hr board-wide)."""
    if not bool(needs_admin):
        return
    clean_origin = str(origin or "human").strip().lower() or "human"
    if clean_origin == "human":
        return

    now_ts = int(time.time()) if now is None else int(now)
    clean_actor = str(actor or "").strip() or clean_origin
    open_cnt = int(
        conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE COALESCE(needs_admin, 0) = 1 "
            "AND status NOT IN ('done', 'archived') "
            "AND COALESCE(admin_approval_state, 'none') NOT IN ('approved', 'declined') "
            "AND lower(COALESCE(admin_requested_by, '')) = lower(?) AND id != ?",
            (clean_actor, exclude_task_id),
        ).fetchone()[0]
    )
    if open_cnt >= AGENT_ADMIN_MAX_OPEN_PER_ACTOR:
        raise _err(
            f"Agent needs_admin proposal cap reached: max {AGENT_ADMIN_MAX_OPEN_PER_ACTOR} open unapproved cards per actor (S14).",
            429,
        )

    hr_tasks = int(
        conn.execute(
            "SELECT COUNT(*) FROM tasks WHERE COALESCE(needs_admin, 0) = 1 "
            "AND COALESCE(admin_requested_origin, '') IN ('agent', 'orchestrator') "
            "AND created_at >= ? AND id != ?",
            (now_ts - 3600, exclude_task_id),
        ).fetchone()[0]
    )
    hr_events = 0
    if _has_table(conn, "events"):
        hr_events = int(
            conn.execute(
                "SELECT COUNT(DISTINCT task_id) FROM events "
                "WHERE kind='admin_requested_agent' AND created_at >= ? AND task_id != ?",
                (now_ts - 3600, exclude_task_id),
            ).fetchone()[0]
        )
    if max(hr_tasks, hr_events) >= AGENT_ADMIN_MAX_PER_HOUR_BOARD:
        raise _err(
            f"Board-wide agent needs_admin proposal cap reached: max {AGENT_ADMIN_MAX_PER_HOUR_BOARD}/hr (S14).",
            429,
        )
