#!/usr/bin/env python3
"""board/mcp_extra.py — Extra MCP tool definitions & handlers for parity, Phase 1.6 & Phase 2 Lead Agents (stdlib only).

Includes ``board_standup``, ``board_unblock``, ``board_reroute``, ``board_worker_heartbeat`` (A5),
``board_suggest_owner`` (A2/A5), ``board_playbook_save``, ``board_lead_context``,
``board_task_heartbeat``, ``execute_mcp_claim_next``, and ``resolve_open_mcp_run_id``.

Provenance:
- Assistant Involvement: Assisted by Google Antigravity
- Models: Gemini 4 Neon (High)
- Timestamp: 2026-12-31T00:55:00Z
- Ref: GBK-e2d6504a
"""

from __future__ import annotations

import inspect
import json
from typing import Any, Callable, Dict, List, Optional

from board import __version__, auth_guards, playbook_guards, reliability as rel_mod, routing as routing_mod
from board.playbooks import PlaybookManager
from board.profiles import origin_from_identity
from board.security import record_audit_event
from board.store import BoardError, BoardStore
from board.tokens import authorized_for_role, authorized_for_task_action, authorized_to_read, is_advisor
from board.workers_store import _UNSET

ADVISOR_EXTRA_TOOLS = frozenset({"board_standup"})

_SUGGEST_CARD_KEYS = (
    "role", "requires", "required_capabilities", "min_size", "allow_metered", "priority",
    "assigned_harness", "assigned_worker", "excluded_workers", "needs_admin",
)

_TIERS_GUIDE: Dict[str, Any] = {
    "order": ["silent", "notify", "pair", "review", "gate"],
    "silent": "Routine background hygiene; builder completes directly without alerting the owner.",
    "notify": "Autonomous build & completion; notifies the owner when done.",
    "pair": "Builder hands off to status='review'; a second distinct agent must verify and approve.",
    "review": "Post-work human review: agents may claim and build immediately (drafts, PRs, analyses), then hand off to status='review' for human sign-off before completion.",
    "gate": "Pre-start human approval: no worker can claim or start until a human approves (irreversible external sends, spend, production mutations, or cross-worker pull-worker delegation).",
}

MCP_EXTRA_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "board_standup",
        "description": "Daily or weekly standup recap: recent completions, currently running, in-review, and blocked tasks plus worker counts, scoped to your token's lanes.",
        "inputSchema": {"type": "object", "properties": {"hours": {"type": "integer", "default": 24, "minimum": 1, "maximum": 168}, "workspace": {"type": "string"}}},
    },
    {
        "name": "board_unblock",
        "description": "Requeue a blocked or review task back to ready so a worker can pick it up again (read-only advisor tokens cannot call this).",
        "inputSchema": {"type": "object", "properties": {"task_id": {"type": "string"}, "note": {"type": "string"}}, "required": ["task_id"]},
    },
    {
        "name": "board_reroute",
        "description": "Atomically reroute a running task you hold to another lane (cap 2; 3rd -> blocked/needs_input). Closes the active run as outcome='rerouted', appends you to excluded_workers, preserves observation, and refuses cards with install_request (S13) or needs_admin (S14).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"}, "run_id": {"type": "integer", "minimum": 1},
                "target_role": {"type": "string"}, "reason": {"type": "string"},
                "observation": {"type": "string"}, "worker_id": {"type": "string"},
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
                "capabilities": {"type": "array", "items": {"type": "string"}},
                "status": {"type": "string", "default": "idle"},
                "current_task_id": {"type": "string"},
                "last_action": {"type": "string"},
                "next_look_at": {"type": "integer", "description": "Unix timestamp of next scheduled check."},
                "defer_reason": {"type": "string", "enum": list(routing_mod.VALID_DEFER_REASONS)},
                "degraded_reason": {"type": "string", "enum": list(rel_mod.VALID_DEGRADED_REASONS)},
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
                "requires": {"type": "array", "items": {"type": "string"}},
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
    {
        "name": "board_playbook_save",
        "description": (
            "Create or update a custom reusable Swarm Playbook DAG template (requires admin or unbound "
            "orchestrator token). Supports clone_from to fork a built-in or existing playbook into a new playbook_id."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "playbook_id": {"type": "string", "description": "Lowercase slug (2-64 chars, e.g. 'weekly-triage')."},
                "clone_from": {"type": "string", "description": "Optional source playbook_id to fork before applying overrides."},
                "name": {"type": "string"},
                "description": {"type": "string"},
                "category": {"type": "string", "enum": ["engineering", "operations", "research", "general"]},
                "title_template": {"type": "string"},
                "body_template": {"type": "string"},
                "default_role": {"type": "string"},
                "default_priority": {"type": "integer", "minimum": 0, "maximum": 5},
                "default_repo": {"type": "string"},
                "params": {"type": "array", "items": {"type": "object"}},
                "steps": {"type": "array", "items": {"type": "object"}},
                "synthesis": {"type": "object"},
            },
            "required": ["playbook_id"],
        },
    },
    {
        "name": "board_lead_context",
        "description": (
            "Read-only orientation snapshot for Lead Agents (Claude Duet, Antigravity, ChatGPT, Cursor, Dot): "
            "returns board version, lead persona, orchestrator status, the 5-tier oversight guide (review vs gate), "
            "lane coverage, active fleet summary, and available playbooks."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "board_task_heartbeat",
        "description": "Extend an active task build or pair-review claim lease while long-running MCP work is in progress.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "worker_id": {"type": "string"},
                "run_id": {"type": "integer", "minimum": 1},
                "extend_sec": {"type": "integer", "minimum": 60, "maximum": 7200},
                "session_name": {"type": "string"},
            },
            "required": ["task_id"],
        },
    },
]


def resolve_open_mcp_run_id(
    store: Any,
    task_id: str,
    identity: Dict[str, Any],
    explicit_run_id: Any = None,
    explicit_worker_id: str = "",
) -> tuple[Optional[int], str]:
    """Resolve `(run_id, worker_id)` for MCP build/review mutations, auto-detecting open runs."""
    fallback_author = str((identity or {}).get("label") or (identity or {}).get("harness") or "mcp-agent").strip() or "mcp-agent"
    wid = auth_guards.assert_bound_worker_id(identity, explicit_worker_id, default=fallback_author)
    if explicit_run_id not in (None, ""):
        if isinstance(explicit_run_id, (bool, float)):
            raise BoardError("Invalid integer for 'run_id'.", 400)
        try:
            return int(explicit_run_id), wid
        except (TypeError, ValueError) as exc:
            raise BoardError("Invalid integer for 'run_id'.", 400) from exc
    tid = str(task_id or "").strip()
    if not tid or store is None or not wid:
        return None, wid
    conn = store._connect()
    try:
        row = conn.execute(
            "SELECT id FROM runs WHERE task_id=? AND ended_at IS NULL AND lower(COALESCE(worker_id, ''))=lower(?) ORDER BY id DESC LIMIT 1",
            (tid, wid),
        ).fetchone()
        return (int(row["id"]) if row else None), wid
    finally:
        conn.close()


def _parse_and_auth_lanes(
    raw: Any, field: str, identity: Dict[str, Any], store: BoardStore, *, is_admin: bool,
) -> List[str]:
    if isinstance(raw, str):
        items = [r.strip() for r in raw.split(",") if r.strip()]
    elif isinstance(raw, list):
        items = [str(r).strip() for r in raw if str(r).strip()]
    else:
        raise BoardError(f"'{field}' must be a list of lane names.", 400)
    for r in items:
        if r == "*" and not is_admin:
            raise BoardError(f"Non-admin MCP worker heartbeats cannot register wildcard '*' in '{field}' (S11/A5).", 403)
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
        if not authorized_for_role(identity, r, resolve_lane=store.resolve_lane):
            raise BoardError(f"Token not authorized to claim role '{r}'.", 403)
    wid = auth_guards.assert_bound_worker_id(identity, args.get("worker_id"), default=author)
    req_lease = mcp_int_fn(args["lease_sec"], 0, "lease_sec") if args.get("lease_sec") not in (None, "") else None
    conn = store._connect()
    try:
        lease_sec = routing_mod.compute_mcp_claim_lease_sec_conn(conn, wid, harness, requested_lease_sec=req_lease)
        worker_registered = bool(wid) and conn.execute("SELECT 1 FROM workers WHERE lower(id)=lower(?)", (wid,)).fetchone() is not None
    finally:
        conn.close()
    card = store.claim_next(
        roles=roles, harness=harness, worker_id=wid, lease_sec=lease_sec,
        include_reviews=bool(args.get("include_reviews", True)),
        principal=str(identity.get("prefix") or ""),
        bound_worker_id=auth_guards.get_bound_worker_id(identity),
        manual=bool(args.get("manual", False)),
        is_mcp=True, session_name=str(args.get("session_name") or ""),
        token_allowed_roles=rel_mod.token_allowed_roles_for_identity(store, identity),
        capabilities=args.get("capabilities"),
    )
    if not card:
        return {"claimed": False, "message": "No ready tasks available for your role(s)."}
    card["lease_sec"] = lease_sec
    card["worker_registered"] = worker_registered
    return card


def _execute_playbook_save(
    args: Dict[str, Any],
    identity: Dict[str, Any],
    store: BoardStore,
    *,
    author: str,
    mcp_int_fn: Callable[[Any, int, str], int],
) -> Dict[str, Any]:
    if is_advisor(identity):
        raise BoardError("Advisor tokens are read-only and cannot save playbooks.", 403)
    pid = str(args.get("playbook_id") or args.get("id") or "").strip().lower()
    if not pid:
        raise BoardError("playbook_id is required.", 400)
    mgr = PlaybookManager(store)
    try:
        existing = mgr.get_playbook(pid)
    except BoardError as exc:
        if getattr(exc, "status_code", 400) != 404:
            raise
        existing = None

    clone_from = str(args.get("clone_from") or "").strip().lower()
    if clone_from:
        if existing is not None:
            raise BoardError(f"Cannot clone_from '{clone_from}' into existing playbook '{pid}'; pick a new playbook_id.", 409)
        src = mgr.get_playbook(clone_from)
        raw_payload: Dict[str, Any] = {
            "id": pid,
            "name": f"{src['name']} ({pid})",
            "description": src.get("description") or "",
            "category": src.get("category") or "general",
            "title_template": src.get("title_template") or "",
            "body_template": src.get("body_template") or "",
            "default_role": src.get("default_role") or str(identity.get("role") or "general"),
            "default_priority": src.get("default_priority", 3),
            "default_repo": src.get("default_repo") or "",
            "params": json.loads(json.dumps(src.get("params") or [])),
            "steps": json.loads(json.dumps(src.get("steps") or [])),
            "synthesis": json.loads(json.dumps(src["synthesis"])) if src.get("synthesis") is not None else None,
        }
        for k, v in args.items():
            if k in ("playbook_id", "id", "clone_from"):
                continue
            if k == "synthesis" or v is not None:
                raw_payload[k] = v
    else:
        raw_payload = {k: v for k, v in args.items() if k != "clone_from"}
        if existing is None and "default_role" not in raw_payload:
            raw_payload["default_role"] = str(identity.get("role") or "general")

    clean = playbook_guards.validate_and_sanitize_playbook_write(
        raw_payload, identity=identity, store=store, existing=existing
    )
    pb_origin = origin_from_identity(identity)

    if existing is None:
        prio = mcp_int_fn(clean.get("default_priority"), 3, "default_priority")
        create_params = inspect.signature(mgr.create_playbook).parameters
        accepts_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in create_params.values())
        extra_create = {
            k: v for k, v in (("origin", pb_origin), ("updated_by", author)) if accepts_kw or k in create_params
        }
        pb = mgr.create_playbook(
            playbook_id=pid, name=str(clean.get("name") or pid),
            steps=clean.get("steps") if "steps" in clean else [],
            description=str(clean.get("description") or ""), category=str(clean.get("category") or "general"),
            title_template=str(clean.get("title_template") or ""), body_template=str(clean.get("body_template") or ""),
            default_role=str(clean.get("default_role") or "general"), default_priority=prio,
            default_repo=str(clean.get("default_repo") or ""), params=clean.get("params"),
            synthesis=clean.get("synthesis"), created_by=author, **extra_create,
        )
        if pb.get("origin") != pb_origin or pb.get("updated_by") != author:
            conn = store._connect()
            try:
                conn.execute("UPDATE playbooks SET origin=?, updated_by=? WHERE id=?", (pb_origin, author, pb["id"]))
                conn.commit()
            finally:
                conn.close()
            pb = mgr.get_playbook(pb["id"])
        audit_action = "playbook.created"
    else:
        upd_keys = (
            "name", "description", "category", "title_template", "body_template",
            "default_role", "default_repo", "params", "steps", "synthesis",
        )
        upd_fields: Dict[str, Any] = {k: clean[k] for k in upd_keys if k in clean}
        if "default_priority" in clean and clean["default_priority"] not in (None, ""):
            upd_fields["default_priority"] = mcp_int_fn(clean["default_priority"], existing["default_priority"], "default_priority")
        upd_fields["updated_by"] = author
        pb = mgr.update_playbook(pid, **upd_fields)
        if pb.get("updated_by") != author:
            conn = store._connect()
            try:
                conn.execute("UPDATE playbooks SET updated_by=? WHERE id=?", (author, pb["id"]))
                conn.commit()
            finally:
                conn.close()
            pb = mgr.get_playbook(pb["id"])
        audit_action = "playbook.updated"

    record_audit_event(
        store, action=audit_action, actor=author, target=pb["id"],
        detail={"origin": pb_origin, "clone_from": clone_from or None, "steps": len(pb.get("steps") or [])},
    )
    return {"ok": True, "created": existing is None, "cloned_from": clone_from or None, "playbook": pb}


def _execute_lead_context(identity: Dict[str, Any], store: BoardStore) -> Dict[str, Any]:
    lanes = [
        ln for ln in store.list_lanes()
        if authorized_to_read(identity, ln["name"], resolve_lane=store.resolve_lane)
    ]
    workers = store.list_workers()
    online_w = [w for w in workers if w.get("online")]
    pbs = PlaybookManager(store).list_playbooks()
    return {
        "board_version": __version__,
        "lead_persona": str(identity.get("lead_persona") or ""),
        "is_orchestrator": bool(identity.get("orchestrator")),
        "can_author_playbooks": playbook_guards.can_author_playbooks(identity),
        "tiers_guide": dict(_TIERS_GUIDE),
        "lanes": lanes,
        "workers_summary": {
            "total": len(workers),
            "online": len(online_w),
            "active_claims": sum(1 for w in online_w if w.get("status") == "running"),
            "paused": sum(1 for w in workers if w.get("paused")),
            "needs_signin": sum(1 for w in workers if w.get("auth_state") == "needs_signin"),
            "workers": [
                {
                    "id": w["id"], "harness": w["harness"], "agent_type": w.get("agent_type", "cli"),
                    "online": bool(w.get("online")), "status": w.get("status", "offline"),
                    "pull_mode": w.get("pull_mode", "auto"), "roles": w.get("roles", []),
                    "cost_model": w.get("cost_model", "flat"),
                    "size": (w.get("profile") or {}).get("size", "standard"),
                }
                for w in workers
            ],
        },
        "playbooks_summary": {
            "total": len(pbs),
            "builtin": sum(1 for p in pbs if p.get("builtin")),
            "custom": sum(1 for p in pbs if not p.get("builtin")),
            "playbooks": [
                {
                    "id": p["id"], "name": p["name"], "category": p.get("category", "general"),
                    "default_role": p.get("default_role", "general"), "builtin": bool(p.get("builtin")),
                    "origin": p.get("origin", "system" if p.get("builtin") else "human"),
                    "approved_by": p.get("approved_by"), "step_count": len(p.get("steps") or []),
                }
                for p in pbs
            ],
        },
    }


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
    """Execute parity, Phase 1.6 & Phase 2 MCP tools; return None when `name` is not handled here."""
    if name == "board_standup":
        hours = max(1, min(168, mcp_int_fn(args.get("hours"), 24, "hours")))
        ws = str(args.get("workspace") or "").strip() or None
        return store.standup_summary(hours=hours, allowed_roles=allowed_roles, workspace=ws)

    if name == "board_lead_context":
        return _execute_lead_context(identity, store)

    if name == "board_playbook_save":
        return _execute_playbook_save(args, identity, store, author=author, mcp_int_fn=mcp_int_fn)

    if name == "board_task_heartbeat":
        if is_advisor(identity):
            raise BoardError("Advisor tokens are read-only and cannot heartbeat tasks.", 403)
        tid = str(args.get("task_id") or "").strip()
        if not tid:
            raise BoardError("task_id is required.", 400)
        detail = store.get_task_detail(tid)
        if not authorized_for_task_action(identity, detail["task"], "heartbeat", resolve_lane=store.resolve_lane):
            raise BoardError("Token not authorized to heartbeat this task.", 403)
        rid, wid = resolve_open_mcp_run_id(
            store, tid, identity, args.get("run_id"), str(args.get("worker_id") or "")
        )
        ext_raw = args.get("extend_sec") if args.get("extend_sec") not in (None, "") else args.get("lease_sec")
        if ext_raw not in (None, ""):
            lease_sec = mcp_int_fn(ext_raw, 900, "extend_sec")
        else:
            conn = store._connect()
            try:
                lease_sec = routing_mod.compute_mcp_claim_lease_sec_conn(
                    conn, wid, auth_guards.effective_harness(identity, args.get("harness"))
                )
            finally:
                conn.close()
        sn = str(args["session_name"]) if args.get("session_name") is not None else None
        return store.heartbeat_task(tid, run_id=rid, lease_sec=lease_sec, worker_id=wid, session_name=sn)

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
        rel_mod.assert_can_unblock_task(store, identity, detail["task"])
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
            tid, run_id=run_id_val, target_role=str(args.get("target_role") or ""),
            reason=str(args.get("reason") or ""), observation=str(args.get("observation") or ""),
            author=author, worker_id=wid, harness=auth_guards.effective_harness(identity, args.get("harness")),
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
        degraded_reason: Any = _UNSET if "degraded_reason" not in args else args["degraded_reason"]
        capabilities: Any = _UNSET if "capabilities" not in args else args["capabilities"]
        meta_obj = args.get("meta")
        if meta_obj is not None and not isinstance(meta_obj, dict):
            raise BoardError("Worker meta must be a JSON object.", 400)
        board_access = (
            str(args["board_access"])
            if ("board_access" in args and args["board_access"] is not None)
            else ("mcp" if store.get_worker_profile(wid) is None else None)
        )
        worker = store.worker_heartbeat(
            worker_id=wid, hostname=str(args.get("hostname") or "cloud"), harness=harness,
            roles=roles, fallbacks=fallbacks, status=str(args.get("status") or "idle"),
            current_task_id=args.get("current_task_id"), last_action=str(args.get("last_action") or ""),
            version=str(args.get("version") or ""), agent_type=agent_type, meta=meta_obj,
            pull_mode=pull_mode, next_look_at=next_look_at, defer_reason=defer_reason,
            degraded_reason=degraded_reason, capabilities=capabilities,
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
