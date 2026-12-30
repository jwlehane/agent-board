#!/usr/bin/env python3
"""board/mcp_extra.py — Extra MCP tool definitions & handlers for parity and Phase 1.6 (stdlib only).

Includes ``board_standup``, ``board_unblock``, ``board_worker_heartbeat`` (A5 cloud/session
registration), ``board_suggest_owner`` (A2/A5 deterministic owner suggestion), and the
``execute_mcp_claim_next`` helper (session-appropriate leases & workerless fallback).

Provenance:
- Assistant Involvement: Updated with Google Antigravity
- Models: Gemini Neon (High) [design/plan], Gemini Helium (High) [build]
- Timestamp: 2026-12-30T21:42:00Z
- Ref: GBK-82c57348
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from board import auth_guards, routing as routing_mod
from board.store import BoardError, BoardStore
from board.tokens import authorized_for_role, authorized_for_task_action, authorized_to_read, is_advisor
from board.workers_store import _UNSET

ADVISOR_EXTRA_TOOLS = frozenset({"board_standup"})

_SUGGEST_CARD_KEYS = (
    "role",
    "required_capabilities",
    "min_size",
    "allow_metered",
    "priority",
    "assigned_harness",
    "assigned_worker",
    "excluded_workers",
    "needs_admin",
)

MCP_EXTRA_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "board_standup",
        "description": (
            "Daily or weekly standup recap: recent completions, currently running, in-review, "
            "and blocked tasks plus worker counts, scoped to your token's lanes."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "hours": {"type": "integer", "default": 24, "minimum": 1, "maximum": 168},
                "workspace": {"type": "string"},
            },
        },
    },
    {
        "name": "board_unblock",
        "description": (
            "Requeue a blocked or review task back to ready so a worker can pick it up again "
            "(read-only advisor tokens cannot call this)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "note": {"type": "string"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "board_reroute",
        "description": (
            "Atomically reroute a running task you hold to another lane (cap 2; 3rd -> blocked/needs_input). "
            "Closes the active run as outcome='rerouted', appends you to excluded_workers, preserves observation, "
            "and refuses cards with install_request (S13) or needs_admin (S14)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "run_id": {"type": "integer", "minimum": 1},
                "target_role": {"type": "string"},
                "reason": {"type": "string"},
                "observation": {"type": "string"},
                "worker_id": {"type": "string"},
            },
            "required": ["task_id", "run_id", "target_role", "reason"],
        },
    },
    {
        "name": "board_worker_heartbeat",
        "description": (
            "Register or refresh a cloud/scheduled/session worker record over MCP so its lanes "
            "show real coverage and expected next look time (A5). Advisor tokens cannot call this."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "worker_id": {"type": "string"},
                "hostname": {"type": "string"},
                "harness": {"type": "string"},
                "agent_type": {"type": "string", "enum": ["cloud", "gui", "cli"], "default": "cloud"},
                "pull_mode": {"type": "string", "enum": list(routing_mod.VALID_PULL_MODES)},
                "roles": {"type": "array", "items": {"type": "string"}},
                "fallbacks": {"type": "array", "items": {"type": "string"}},
                "status": {"type": "string", "default": "idle"},
                "current_task_id": {"type": "string"},
                "last_action": {"type": "string"},
                "next_look_at": {"type": "integer", "description": "Unix timestamp of next scheduled check."},
                "defer_reason": {"type": "string", "enum": list(routing_mod.VALID_DEFER_REASONS)},
                "cost_model": {"type": "string", "enum": ["flat", "metered"]},
                "budget_pool_id": {"type": "string"},
                "board_access": {"type": "string", "enum": ["mcp", "cli", "none"]},
                "version": {"type": "string"},
                "meta": {"type": "object"},
            },
        },
    },
    {
        "name": "board_suggest_owner",
        "description": (
            "Rank eligible workers for an existing task_id or inline card spec, filtering out "
            "benched, needs_signin, maintenance_only, manual, board_access='none', denied_capabilities, "
            "metered (unless allow_metered=true), and over-budget workers."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "card": {"type": "object"},
                "role": {"type": "string"},
                "required_capabilities": {"type": "array", "items": {"type": "string"}},
                "min_size": {"type": "string", "enum": ["", "light", "standard", "heavy"]},
                "allow_metered": {"type": "boolean"},
                "priority": {"type": "integer", "minimum": 0, "maximum": 5},
                "assigned_harness": {"type": "string"},
                "assigned_worker": {"type": "string"},
                "include_offline": {"type": "boolean", "default": False},
            },
        },
    },
]


def _parse_and_auth_lanes(
    raw: Any,
    field: str,
    identity: Dict[str, Any],
    store: BoardStore,
    *,
    is_admin: bool,
) -> List[str]:
    if isinstance(raw, str):
        items = [r.strip() for r in raw.split(",") if r.strip()]
    elif isinstance(raw, list):
        items = [str(r).strip() for r in raw if str(r).strip()]
    else:
        raise BoardError(f"'{field}' must be a list of lane names.", 400)
    for r in items:
        if r == "*" and not is_admin:
            raise BoardError(
                f"Non-admin MCP worker heartbeats cannot register wildcard '*' in '{field}' (S11/A5).",
                403,
            )
        if r != "*" and not is_admin and not authorized_for_role(identity, r, resolve_lane=store.resolve_lane):
            raise BoardError(f"Token not authorized to register worker for lane '{r}'.", 403)
    return items


def execute_mcp_claim_next(
    args: Dict[str, Any],
    identity: Dict[str, Any],
    store: BoardStore,
    *,
    author: str,
    harness: str,
    is_admin: bool,
    mcp_int_fn: Callable[[Any, int, str], int],
) -> Dict[str, Any]:
    """Handle ``board_claim_next`` with session-appropriate cloud leases & workerless fallback."""
    req_role = args.get("role")
    roles = [str(req_role)] if req_role else (["*"] if is_admin else list(identity.get("roles") or ["general"]))
    for r in roles:
        if r != "*" and not authorized_for_role(identity, r, resolve_lane=store.resolve_lane):
            raise BoardError(f"Token not authorized to claim role '{r}'.", 403)
    wid = auth_guards.assert_bound_worker_id(identity, args.get("worker_id"), default=author)
    req_lease = (
        mcp_int_fn(args["lease_sec"], 0, "lease_sec")
        if "lease_sec" in args and args["lease_sec"] not in (None, "")
        else None
    )
    conn = store._connect()
    try:
        lease_sec = routing_mod.compute_mcp_claim_lease_sec_conn(conn, wid, harness, requested_lease_sec=req_lease)
        worker_registered = (
            bool(wid)
            and conn.execute("SELECT 1 FROM workers WHERE lower(id)=lower(?)", (wid,)).fetchone() is not None
        )
    finally:
        conn.close()
    card = store.claim_next(
        roles=roles,
        harness=harness,
        worker_id=wid,
        lease_sec=lease_sec,
        include_reviews=bool(args.get("include_reviews", False)),
        principal=str(identity.get("prefix") or ""),
        bound_worker_id=auth_guards.get_bound_worker_id(identity),
        manual=bool(args.get("manual", False)),
        is_mcp=True,
        session_name=str(args.get("session_name") or ""),
    )
    if not card:
        return {"claimed": False, "message": "No ready tasks available for your role(s)."}
    card["lease_sec"] = lease_sec
    card["worker_registered"] = worker_registered
    return card


def execute_extra_mcp_tool(
    name: str,
    args: Dict[str, Any],
    identity: Dict[str, Any],
    store: BoardStore,
    *,
    author: str,
    is_admin: bool,
    allowed_roles: Optional[List[str]],
    mcp_int_fn: Callable[[Any, int, str], int],
) -> Optional[Dict[str, Any]]:
    """Execute parity and Phase 1.6 MCP tools; return None when `name` is not handled here."""
    if name == "board_standup":
        hours = max(1, min(168, mcp_int_fn(args.get("hours"), 24, "hours")))
        ws = str(args.get("workspace") or "").strip() or None
        return store.standup_summary(hours=hours, allowed_roles=allowed_roles, workspace=ws)

    if name == "board_unblock":
        if is_advisor(identity):
            raise BoardError("Advisor tokens are read-only and cannot unblock tasks.", 403)
        tid = str(args.get("task_id") or "").strip()
        if not tid:
            raise BoardError("task_id is required.", 400)
        detail = store.get_task_detail(tid)
        role = detail["task"]["role"]
        if not is_admin and not authorized_for_role(identity, role, resolve_lane=store.resolve_lane):
            raise BoardError(f"Token not authorized to unblock tasks in lane '{role}'.", 403)
        return store.unblock_or_requeue(tid, author=author, note=str(args.get("note") or ""))

    if name == "board_reroute":
        if is_advisor(identity):
            raise BoardError("Advisor tokens are read-only and cannot reroute tasks.", 403)
        tid = str(args.get("task_id") or "").strip()
        if not tid:
            raise BoardError("task_id is required.", 400)
        detail = store.get_task_detail(tid)
        if not authorized_for_task_action(identity, detail["task"], "reroute", resolve_lane=store.resolve_lane):
            raise BoardError("Token not authorized to reroute this task.", 403)
        wid = auth_guards.assert_bound_worker_id(identity, args.get("worker_id"), default=author)
        run_id_val = mcp_int_fn(args.get("run_id"), 0, "run_id")
        return store.reroute_task(
            tid,
            run_id=run_id_val,
            target_role=str(args.get("target_role") or ""),
            reason=str(args.get("reason") or ""),
            observation=str(args.get("observation") or ""),
            author=author,
            worker_id=wid,
            harness=auth_guards.effective_harness(identity, args.get("harness")),
        )

    if name == "board_worker_heartbeat":
        if is_advisor(identity):
            raise BoardError("Advisor tokens are read-only and cannot register workers.", 403)
        wid = auth_guards.assert_bound_worker_id(identity, args.get("worker_id"), default=author)
        harness = auth_guards.effective_harness(identity, args.get("harness"))
        agent_type = str(args.get("agent_type") or "cloud").strip().lower()
        if agent_type not in ("cli", "gui", "cloud"):
            raise BoardError(f"Invalid agent_type '{agent_type}'. Must be one of: cli, gui, cloud.", 400)
        if "next_look_at" not in args:
            next_look_at: Any = _UNSET
        elif args["next_look_at"] in (None, ""):
            next_look_at = None
        else:
            next_look_at = mcp_int_fn(args["next_look_at"], 0, "next_look_at")
        raw_pm = args.get("pull_mode")
        if raw_pm not in (None, ""):
            pull_mode = routing_mod.normalize_pull_mode(raw_pm)
        elif next_look_at not in (_UNSET, None, 0):
            pull_mode = "scheduled"
        else:
            pull_mode = "session" if agent_type == "cloud" else "auto"
        if "roles" in args and args["roles"] is not None:
            roles = _parse_and_auth_lanes(args["roles"], "roles", identity, store, is_admin=is_admin)
        else:
            roles = [r for r in (identity.get("roles") or []) if r != "*"] or ["general"]
        fallbacks = (
            _parse_and_auth_lanes(args["fallbacks"], "fallbacks", identity, store, is_admin=is_admin)
            if ("fallbacks" in args and args["fallbacks"] is not None)
            else None
        )
        defer_reason: Any = _UNSET if "defer_reason" not in args else args["defer_reason"]
        meta_obj = args.get("meta")
        if meta_obj is not None and not isinstance(meta_obj, dict):
            raise BoardError("Worker meta must be a JSON object.", 400)
        board_access = (
            str(args["board_access"])
            if ("board_access" in args and args["board_access"] is not None)
            else ("mcp" if store.get_worker_profile(wid) is None else None)
        )
        worker = store.worker_heartbeat(
            worker_id=wid,
            hostname=str(args.get("hostname") or "cloud"),
            harness=harness,
            roles=roles,
            fallbacks=fallbacks,
            status=str(args.get("status") or "idle"),
            current_task_id=args.get("current_task_id"),
            last_action=str(args.get("last_action") or ""),
            version=str(args.get("version") or ""),
            agent_type=agent_type,
            meta=meta_obj,
            pull_mode=pull_mode,
            next_look_at=next_look_at,
            defer_reason=defer_reason,
            cost_model=str(args["cost_model"]) if ("cost_model" in args and args["cost_model"] is not None) else None,
            budget_pool_id=str(args["budget_pool_id"]) if ("budget_pool_id" in args and args["budget_pool_id"] is not None) else None,
            board_access=board_access,
        )
        conn = store._connect()
        try:
            rec_lease = routing_mod.compute_mcp_claim_lease_sec_conn(conn, wid, harness)
        finally:
            conn.close()
        return {"worker": worker, "recommended_lease_sec": rec_lease}

    if name == "board_suggest_owner":
        tid = str(args.get("task_id") or "").strip()
        if tid:
            detail = store.get_task_detail(tid)
            if not authorized_for_task_action(identity, detail["task"], "read", resolve_lane=store.resolve_lane):
                raise BoardError("Token not authorized to view this task's role.", 403)
            card_spec = dict(detail["task"])
        else:
            card_arg = args.get("card")
            if card_arg is not None and not isinstance(card_arg, dict):
                raise BoardError("'card' must be a JSON object.", 400)
            card_spec = dict(card_arg or {})
            for key in _SUGGEST_CARD_KEYS:
                if key in args and args[key] is not None:
                    card_spec[key] = args[key]
            target_role = str(card_spec.get("role") or "general").strip()
            if not is_admin and not authorized_to_read(identity, target_role, resolve_lane=store.resolve_lane):
                raise BoardError(f"Token not authorized for role '{target_role}'.", 403)
        return store.suggest_owner(card_spec, include_offline=bool(args.get("include_offline", False)))

    return None
