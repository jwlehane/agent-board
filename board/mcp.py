#!/usr/bin/env python3
"""board/mcp.py — Streamable HTTP MCP (JSON-RPC 2.0) + OAuth 2.1 bridge (stdlib only).

Allows hosted/cloud/web/mobile AI agents (Claude web/mobile/Duet, MCP-capable IDE
agents, etc.) to connect directly to `https://<your-board>/mcp` using either:
  1. Static `Authorization: Bearer abt_*` header, OR
  2. OAuth 2.1 Authorization Code + PKCE (consent page validates an issued `abt_*`
     board token so there is no second password to drift).

Every MCP tool call executes strictly under the resolved token's role/admin scope.

Provenance:
- Assistant Involvement: Created with Google Antigravity Assistant
- Timestamp: 2026-12-05T18:47:00Z
- Origin Host: workstation
- Conversation ID: 8e542eca-25e2-4fe4-90ca-84ae01523612
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from board import __version__, auth_guards, reliability as rel_mod
from board.mcp_extra import ADVISOR_EXTRA_TOOLS, MCP_EXTRA_TOOLS, execute_extra_mcp_tool, execute_mcp_claim_next, resolve_open_mcp_run_id
from board.oauth import (  # noqa: F401
    ACCESS_TTL_SEC, CODE_TTL_SEC, REFRESH_TTL_SEC, _OAUTH_CLIENTS, _OAUTH_TOKENS, _PENDING_CODES,
    _as_agent_identity, _hash_oauth, _is_valid_redirect_uri, _pkce_s256, handle_oauth_authorize_post,
    handle_oauth_token_post, oauth_authorization_server, oauth_protected_resource, register_oauth_client,
    render_consent_html, resolve_mcp_identity,
)
from board.profiles import origin_from_identity
from board.store import BoardError, BoardStore
from board.tokens import allowed_roles_for_read, authorized_for_role, authorized_for_task_action, authorized_to_read, is_advisor

MCP_PROTOCOL_VERSION = "2025-03-26"


# Tools an advisor token may call: reads, plus commenting. Everything else is refused.
ADVISOR_TOOLS = frozenset({"board_list", "board_show", "board_today", "board_workers", "board_lanes", "board_comment"}) | ADVISOR_EXTRA_TOOLS

MCP_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "board_today",
        "description": (
            "What needs a person on this board right now: at most five items, ranked. Gate cards waiting on a "
            "human approval come first, then decisions agents asked for, cards blocked on a person, lanes nobody "
            "is taking, and stale cards. Use it to tell the owner what needs them; you cannot approve anything."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"visible": {"type": "integer", "default": 5, "minimum": 1, "maximum": 50}, "workspace": {"type": "string"}},
        },
    },
    {
        "name": "board_list",
        "description": "List tasks on the agent board, optionally filtered by status or role.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {"type": "string", "enum": ["ready", "running", "review", "blocked", "done", "archived"]},
                "role": {"type": "string"},
                "workspace": {"type": "string"},
                "limit": {"type": "integer", "default": 50},
                "include_archived": {"type": "boolean", "default": False},
            },
        },
    },
    {
        "name": "board_show",
        "description": "Get full task details including comments, runs, and handoffs.",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "board_create",
        "description": (
            "Create a new task card on the board. Format 'body' as concise human-readable Markdown using: "
            "## Summary (what & why), ## Details / Constraints (key files, limits, links), and "
            "## Decision / Action Needed (specific review or approval requested, if any)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "body": {
                    "type": "string",
                    "description": "Concise Markdown using sections: ## Summary, ## Details / Constraints, ## Decision / Action Needed.",
                },
                "role": {"type": "string", "default": "general"},
                "tier": {
                    "type": "string",
                    "enum": ["silent", "notify", "pair", "review", "gate"],
                    "default": "notify",
                    "description": (
                        "silent/notify: agent completes autonomously. pair: second agent verifies. "
                        "review: agent runs immediately, human approves result. gate: human approves before starting."
                    ),
                },
                "reviewer_type": {
                    "type": "string",
                    "description": (
                        "Pair cards only. Who may review: an agent type id (e.g. 'codex'), 'other-type' (any type "
                        "except the builder's), or omit for any agent other than the builder."
                    ),
                },
                "priority": {"type": "integer", "minimum": 0, "maximum": 5, "default": 1},
                "acceptance": {"type": "string"},
                "agent_type": {
                    "type": "string",
                    "description": (
                        "Optional agent type (harness id from board_lanes, e.g. 'claude', 'agy', 'codex'). "
                        "The card stays unassigned to any one worker and the first available worker of this type claims it."
                    ),
                },
                "assigned_worker": {
                    "type": "string",
                    "description": "Optional specific worker id; only that worker may claim the card.",
                },
                "depends_on": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional upstream task IDs that must finish (done/archived) before this card becomes claimable.",
                },
                "requires": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Required worker capabilities (e.g. ['interactive_oauth', 'browser_session', 'gpu']).",
                },
                "parent_id": {"type": "string", "description": "Optional parent task ID for subtask hierarchy."},
                "workspace": {"type": "string"},
                "remote_ref": {"type": "string"},
                "model_tier": {"type": "string", "enum": ["auto", "fast", "standard", "deep"], "default": "auto"},
                "thinking_level": {"type": "string", "enum": ["auto", "low", "medium", "high"], "default": "auto"},
            },
            "required": ["title"],
        },
    },
    {
        "name": "board_swarm",
        "description": "Spawn a parent goal card (or attach to parent_id), parallel child subtasks, and an optional synthesis card.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "parent_id": {"type": "string"},
                "title": {"type": "string"},
                "body": {"type": "string"},
                "role": {"type": "string", "default": "general"},
                "priority": {"type": "integer", "minimum": 0, "maximum": 5, "default": 3},
                "repo": {"type": "string"},
                "workspace": {"type": "string"},
                "subtasks": {"type": "array", "items": {"type": "object"}},
                "synthesis": {"type": "object"},
            },
            "required": ["subtasks"],
        },
    },
    {
        "name": "board_playbooks",
        "description": "List reusable parameterized Swarm Playbooks (DAG templates).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "board_playbook_launch",
        "description": "Preview (dry_run=true) or launch a reusable Swarm Playbook DAG template.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "playbook_id": {"type": "string"},
                "params": {"type": "object"},
                "role": {"type": "string"},
                "priority": {"type": "integer", "minimum": 0, "maximum": 5},
                "repo": {"type": "string"},
                "parent_id": {"type": "string"},
                "dry_run": {"type": "boolean", "default": False},
            },
            "required": ["playbook_id"],
        },
    },
    {
        "name": "board_assign",
        "description": (
            "Retarget a ready or blocked card: to an agent type (any available worker of that type), "
            "to one specific worker, or back to anyone in the lane (omit both)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "agent_type": {"type": "string"},
                "assigned_worker": {"type": "string"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "board_lanes",
        "description": (
            "List the board's defined lanes and agent types, with how many ready cards each holds and how many "
            "workers are online to pull them. Use it before creating or assigning a card."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "board_define_lane",
        "description": "Define a new lane (admin only). Cards and worker roles route by lane.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Lowercase slug, e.g. 'marketing'."},
                "display_name": {"type": "string"},
                "description": {"type": "string"},
                "aliases": {"type": "array", "items": {"type": "string"}},
                "alias_transforms": {"type": "object", "description": "Optional alias -> {assigned_harness} rules."},
                "default_tier": {"type": "string", "enum": ["silent", "notify", "pair", "review", "gate"], "default": "notify"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "board_define_agent_type",
        "description": "Define a new agent type / harness (admin only), so cards can be assigned to it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {"type": "string", "description": "Lowercase slug, e.g. 'gemini-cli'."},
                "name": {"type": "string"},
                "kind": {"type": "string", "enum": ["cli", "gui", "cloud"], "default": "cli"},
                "description": {"type": "string"},
            },
            "required": ["id", "name"],
        },
    },
    {
        "name": "board_claim_next",
        "description": (
            "Atomically claim the next ready task matching your authorized roles. Cards assigned to your agent type "
            "or to your worker id come first; cards assigned to other types or workers are skipped. "
            "Unapproved gate-tier cards are never claimable. With include_reviews, you may instead get a pair-tier "
            "card another agent built, to review: the result's claim_kind is 'review', and you finish it with "
            "board_review rather than board_complete."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "role": {"type": "string"},
                "worker_id": {"type": "string"},
                "include_reviews": {"type": "boolean", "default": True},
                "lease_sec": {"type": "integer", "minimum": 60, "maximum": 7200},
                "manual": {"type": "boolean", "default": False},
                "session_name": {"type": "string"},
                "capabilities": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    {
        "name": "board_comment",
        "description": "Append a progress comment to a task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["task_id", "body"],
        },
    },
    {
        "name": "board_handoff",
        "description": (
            "Submit a concise human-readable structured handoff and transition the task to 'review'. "
            "Write 'observation' (what was found/changed), 'conclusion' (1-2 sentence recommendation or decision needed), "
            "'verification_method' (tests/checks run), plus optional 'caveats' (risks/open questions) and 'artifacts' (PR/file links)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "observation": {"type": "string"},
                "conclusion": {"type": "string"},
                "logic_chain": {"type": "string"},
                "caveats": {"type": "string"},
                "verification_method": {"type": "string"},
                "artifacts": {"type": "string"},
                "deliverables": {"type": "array", "description": "Optional PR/deploy URLs or {url,label,kind} objects."},
                "next_human_action": {"type": "string", "description": "Optional release action needed from a human."},
                "git_evidence": {"type": "object", "description": "Optional portable git proof ({base_sha, head_sha, branch_name, changed_files, diff_stat, patch_snapshot})."},
                "run_id": {"type": "integer", "minimum": 1},
                "worker_id": {"type": "string"},
            },
            "required": ["task_id", "observation", "conclusion"],
        },
    },
    {
        "name": "board_review",
        "description": (
            "Give your verdict on a pair-tier card that a different agent built and handed off. Check the work "
            "yourself first (read the handoff, run the tests, read the diff). 'approve' means you agree it is done "
            "and the card closes; 'changes' sends it back to the builder with your notes; 'release' gives the "
            "review back without a verdict. You cannot review a card you built."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "verdict": {"type": "string", "enum": ["approve", "changes", "release"]},
                "notes": {
                    "type": "string",
                    "description": "What you checked and why it is done, or exactly what must change. Required for 'changes'.",
                },
                "worker_id": {"type": "string"},
                "run_id": {"type": "integer", "minimum": 1},
                "reviewed_sha": {"type": "string", "description": "Optional commit SHA verified during pair review."},
            },
            "required": ["task_id", "verdict"],
        },
    },
    {
        "name": "board_complete",
        "description": (
            "Mark a silent or notify task (or a human-approved gate task) as done with evidence. Pair-tier tasks "
            "need a second agent's review instead: hand them off. Approval itself is a human action in the board's "
            "web UI and is not available over MCP."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "evidence": {"type": "string"},
                "deliverables": {"type": "array", "description": "Optional PR/deploy URLs or {url,label,kind} objects."},
                "next_human_action": {"type": "string", "description": "Optional release action needed from a human."},
                "run_id": {"type": "integer", "minimum": 1},
                "worker_id": {"type": "string"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "board_ship",
        "description": "Mark a completed (done) card as shipped/cleared so it leaves Today Awaiting Ship.",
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
        "name": "board_block",
        "description": "Block a task with a structured reason.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "kind": {"type": "string", "enum": ["dependency", "needs_input", "capability", "transient", "auth_blocked"], "default": "needs_input"},
                "reason": {"type": "string"},
                "run_id": {"type": "integer"},
                "log_tail": {"type": "string", "description": "Optional tail stored redacted in runs.notes (<=20 lines / 1500 chars)."},
                "failure_class": {"type": "string", "description": "Optional failure classification (e.g. auth_required, timeout, oom)."},
                "exit_code": {"type": "integer", "description": "Optional adapter exit code (78 marks worker needs_signin)."},
            },
            "required": ["task_id", "reason"],
        },
    },
    {
        "name": "board_archive",
        "description": "Archive a task card (hides it from default Kanban view while preserving history).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "board_unarchive",
        "description": "Restore an archived task card back to 'done' or reopen it to 'ready'.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "status": {"type": "string", "enum": ["done", "ready"], "default": "done"},
                "note": {"type": "string"},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "board_workers",
        "description": "List connected worker nodes, their harness/brand, status, uptime, and last action.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "board_update",
        "description": "Edit a task card's lane, title, body, priority, tier, acceptance criteria, repo, or depends_on IDs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "role": {"type": "string"},
                "title": {"type": "string"},
                "body": {"type": "string"},
                "priority": {"type": "integer", "minimum": 0, "maximum": 5},
                "tier": {"type": "string", "enum": ["silent", "notify", "pair", "review", "gate"]},
                "acceptance": {"type": "string"},
                "repo": {"type": "string"},
                "branch_name": {"type": "string"},
                "workspace": {"type": "string"},
                "remote_ref": {"type": "string"},
                "parent_id": {"type": "string"},
                "model_tier": {"type": "string", "enum": ["auto", "fast", "standard", "deep"]},
                "thinking_level": {"type": "string", "enum": ["auto", "low", "medium", "high"]},
                "agent_type": {"type": "string"},
                "assigned_worker": {"type": "string"},
                "depends_on": {"type": "array", "items": {"type": "string"}},
                "requires": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "board_dead_end",
        "description": "Record a failed approach on a card so future agents do not repeat it.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "approach": {"type": "string"},
                "why_failed": {"type": "string"},
                "evidence": {"type": "string"},
            },
            "required": ["task_id", "approach", "why_failed"],
        },
    },
    {
        "name": "board_schedules",
        "description": "List recurring routines (schedules) configured on the board.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "board_schedule_create",
        "description": "Create a recurring routine that automatically spawns a task card on a UTC cadence (admin only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "cadence": {"type": "string", "description": "every:6h | daily@09:00 | weekdays@13:00 | weekly:mon@12:00 | monthly:1@08:00 (UTC)"},
                "title_template": {"type": "string", "description": "Supports {date} and {iso_date} placeholders."},
                "body_template": {"type": "string"},
                "role": {"type": "string", "default": "general"},
                "tier": {"type": "string", "enum": ["silent", "notify", "pair", "review", "gate"], "default": "notify"},
                "priority": {"type": "integer", "minimum": 0, "maximum": 5, "default": 1},
                "model_tier": {"type": "string", "enum": ["auto", "fast", "standard", "deep"], "default": "auto"},
                "thinking_level": {"type": "string", "enum": ["auto", "low", "medium", "high"], "default": "auto"},
                "skip_if_open": {"type": "boolean", "default": True},
            },
            "required": ["name", "cadence", "title_template"],
        },
    },
    {
        "name": "board_notifications",
        "description": "List configured push notification channels (redacted, admin only).",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "board_notification_test",
        "description": "Send a test notification to a configured channel (admin only).",
        "inputSchema": {
            "type": "object",
            "properties": {"channel_id": {"type": "string"}},
            "required": ["channel_id"],
        },
    },
    {"name": "board_federation_boards", "description": "List registered remote spoke boards (tokens redacted, admin only).", "inputSchema": {"type": "object", "properties": {}}},
    {
        "name": "board_federation_today",
        "description": "Ranked Today items across local and enabled remote spoke boards (local only for non-admin).",
        "inputSchema": {"type": "object", "properties": {"visible": {"type": "integer", "default": 10, "minimum": 1, "maximum": 50}, "workspace": {"type": "string"}}},
    },
    {
        "name": "board_federation_dispatch",
        "description": "Dispatch a task to an opted-in remote spoke board (admin only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "board_id": {"type": "string"}, "title": {"type": "string"}, "body": {"type": "string"},
                "role": {"type": "string", "default": "general"}, "tier": {"type": "string", "enum": ["silent", "notify", "pair", "gate"], "default": "notify"},
                "priority": {"type": "integer", "minimum": 0, "maximum": 5, "default": 2}, "workspace": {"type": "string"}, "local_task_id": {"type": "string"},
            },
            "required": ["board_id", "title"],
        },
    },
]
MCP_TOOLS.extend(MCP_EXTRA_TOOLS)


def _mcp_int(val: Any, default: int, name: str) -> int:
    if val is None or val == "":
        return default
    if isinstance(val, (bool, float)):
        raise BoardError(f"Invalid integer for '{name}'.", 400)
    try:
        return int(val)
    except (TypeError, ValueError):
        raise BoardError(f"Invalid integer for '{name}'.", 400)


def _execute_mcp_tool(name: str, args: Dict[str, Any], identity: Dict[str, Any], store: BoardStore) -> Any:
    identity = _as_agent_identity(identity, via=identity.get("via") or "mcp")
    author = identity.get("label") or identity.get("harness") or "mcp-agent"
    harness = auth_guards.effective_harness(identity, args.get("harness"))
    auth_guards.check_mcp_binding(identity, name, args, store)
    is_admin = bool(identity.get("admin")) and not is_advisor(identity)
    allowed_roles = allowed_roles_for_read(identity, expand_roles=store.expand_role_aliases)

    if is_advisor(identity) and name not in ADVISOR_TOOLS:
        raise BoardError(
            "Advisor tokens are read-only. They can read every lane and comment on cards, nothing else.",
            403,
        )

    if name == "board_today":
        visible = _mcp_int(args.get("visible"), 5, "visible")
        return store.today(allowed_roles=allowed_roles, visible=max(1, min(visible, 50)), workspace=str(args.get("workspace") or ""), identity=identity)

    if name == "board_list":
        req_role = args.get("role")
        if req_role and not authorized_to_read(identity, str(req_role), resolve_lane=store.resolve_lane):
            raise BoardError(f"Token not authorized for role '{req_role}'.", 403)
        return store.list_tasks(
            status=args.get("status"),
            role=req_role,
            allowed_roles=allowed_roles,
            limit=_mcp_int(args.get("limit"), 50, "limit"),
            include_archived=bool(args.get("include_archived", False)),
            workspace=str(args["workspace"]) if args.get("workspace") else None,
        )

    if name == "board_show":
        detail = store.get_task_detail(str(args["task_id"]), allowed_roles=allowed_roles)
        if not authorized_for_task_action(identity, detail["task"], "read", resolve_lane=store.resolve_lane):
            raise BoardError("Token not authorized to view this task's role.", 403)
        return detail

    if name == "board_create":
        role = str(args.get("role") or identity.get("role") or "general")
        if not authorized_for_role(identity, role, resolve_lane=store.resolve_lane):
            raise BoardError(f"Token not authorized to create tasks in role '{role}'.", 403)
        tier_exp = "tier" in args and args.get("tier") not in (None, "")
        return store.create_task(
            title=str(args["title"]), body=str(args.get("body") or ""), role=role,
            tier=str(args.get("tier") or "notify"), priority=_mcp_int(args.get("priority"), 1, "priority"),
            acceptance=str(args.get("acceptance") or ""), created_by=author,
            assigned_harness=str(args.get("agent_type") or ""), assigned_worker=str(args.get("assigned_worker") or ""),
            reviewer_type=str(args.get("reviewer_type") or ""), depends_on=args.get("depends_on"),
            parent_id=str(args["parent_id"]) if args.get("parent_id") is not None else None,
            model_tier=str(args.get("model_tier") or "auto"), thinking_level=str(args.get("thinking_level") or "auto"),
            workspace=str(args.get("workspace") or ""), remote_ref=str(args.get("remote_ref") or ""),
            origin=origin_from_identity(identity), identity=identity, tier_explicit=tier_exp,
            requires=args.get("requires"),
        )

    if name == "board_swarm":
        pid = str(args.get("parent_id") or "").strip() or None
        if pid:
            parent_role = store.get_task_detail(pid)["task"]["role"]
            if not authorized_for_role(identity, parent_role, resolve_lane=store.resolve_lane):
                raise BoardError("Token not authorized for this parent task's role.", 403)
        else:
            parent_role = str(args.get("role") or identity.get("role") or "general")
            if not authorized_for_role(identity, parent_role, resolve_lane=store.resolve_lane):
                raise BoardError(f"Token not authorized to spawn swarm in role '{parent_role}'.", 403)
        subtasks = args.get("subtasks")
        if isinstance(subtasks, list):
            for st in subtasks:
                if isinstance(st, dict):
                    sr = str(st.get("role") or "").strip() or parent_role
                    if not authorized_for_role(identity, sr, resolve_lane=store.resolve_lane):
                        raise BoardError(f"Token not authorized to create subtask in role '{sr}'.", 403)
        synthesis = args.get("synthesis")
        if isinstance(synthesis, dict):
            syn_r = str(synthesis.get("role") or "").strip() or parent_role
            if not authorized_for_role(identity, syn_r, resolve_lane=store.resolve_lane):
                raise BoardError(f"Token not authorized to create synthesis task in role '{syn_r}'.", 403)
        return store.spawn_swarm(
            parent_id=pid, title=str(args.get("title") or ""), body=str(args.get("body") or ""), role=parent_role,
            priority=_mcp_int(args.get("priority"), 3, "priority"), repo=str(args.get("repo") or ""),
            workspace=str(args.get("workspace") or ""), subtasks=subtasks, synthesis=synthesis,
            created_by=author, origin=origin_from_identity(identity), identity=identity,
        )

    if name == "board_assign":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_role(identity, detail["task"]["role"], resolve_lane=store.resolve_lane):
            raise BoardError("Token not authorized for this task's role.", 403)
        return store.assign_task(
            str(args["task_id"]),
            author=author,
            assigned_harness=str(args.get("agent_type") or ""),
            assigned_worker=str(args.get("assigned_worker") or ""),
        )

    if name == "board_lanes":
        return {"lanes": store.list_lanes(), "agent_types": store.list_harnesses()}

    if name == "board_define_lane":
        if not is_admin:
            raise BoardError("Defining lanes requires an admin token.", 403)
        aliases = args.get("aliases")
        return store.create_lane(
            name=str(args.get("name") or ""), display_name=str(args.get("display_name") or ""),
            description=str(args.get("description") or ""), aliases=aliases if isinstance(aliases, (list, str)) else None,
            default_tier=str(args.get("default_tier") or "notify"), alias_transforms=args.get("alias_transforms"),
        )

    if name == "board_define_agent_type":
        if not is_admin:
            raise BoardError("Defining agent types requires an admin token.", 403)
        return store.create_harness(
            harness_id=str(args.get("id") or ""),
            name=str(args.get("name") or ""),
            agent_type=str(args.get("kind") or "cli"),
            description=str(args.get("description") or ""),
        )

    if name == "board_claim_next":
        return execute_mcp_claim_next(args, identity, store, author=author, harness=harness, is_admin=is_admin, mcp_int_fn=_mcp_int)

    if name == "board_review":
        tid = str(args["task_id"])
        detail = store.get_task_detail(tid)
        if not authorized_for_task_action(identity, detail["task"], "review", resolve_lane=store.resolve_lane):
            raise BoardError("Token not authorized for this task's role.", 403)
        rid, wid = resolve_open_mcp_run_id(store, tid, identity, args.get("run_id"), str(args.get("worker_id") or ""))
        return store.review_task(
            tid, reviewer=author, verdict=str(args.get("verdict") or ""), notes=str(args.get("notes") or ""),
            worker_id=wid, harness=harness, principal=str(identity.get("prefix") or ""),
            run_id=rid, reviewed_sha=str(args.get("reviewed_sha") or ""),
        )

    if name == "board_comment":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_task_action(identity, detail["task"], "comment", resolve_lane=store.resolve_lane):
            raise BoardError("Token not authorized for this task's role.", 403)
        return store.add_comment(str(args["task_id"]), author=author, body=str(args["body"]), is_human_comment=bool(identity.get("human")))

    if name == "board_handoff":
        tid = str(args["task_id"])
        detail = store.get_task_detail(tid)
        if not authorized_for_task_action(identity, detail["task"], "handoff", resolve_lane=store.resolve_lane):
            raise BoardError("Token not authorized for this task's role.", 403)
        rid, wid = resolve_open_mcp_run_id(store, tid, identity, args.get("run_id"), str(args.get("worker_id") or ""))
        eff_wid = wid if (rid is not None or args.get("worker_id") or identity.get("bound_worker_id")) else ""
        return store.handoff_task(
            task_id=tid, author=author, harness=harness, observation=str(args["observation"]),
            conclusion=str(args["conclusion"]), logic_chain=str(args.get("logic_chain") or ""),
            caveats=str(args.get("caveats") or ""), verification_method=str(args.get("verification_method") or ""),
            artifacts=str(args.get("artifacts") or ""), run_id=rid, principal=str(identity.get("prefix") or ""),
            deliverables=args.get("deliverables"), next_human_action=str(args.get("next_human_action") or ""),
            evidence=args.get("git_evidence"), worker_id=eff_wid,
        )

    if name == "board_complete":
        tid = str(args["task_id"])
        detail = store.get_task_detail(tid)
        if not authorized_for_task_action(identity, detail["task"], "complete", resolve_lane=store.resolve_lane):
            raise BoardError("Token not authorized for this task's role.", 403)
        rid, wid = resolve_open_mcp_run_id(store, tid, identity, args.get("run_id"), str(args.get("worker_id") or ""))
        eff_wid = wid if (rid is not None or args.get("worker_id") or identity.get("bound_worker_id")) else ""
        return store.complete_task(
            task_id=tid, author=author, evidence=str(args.get("evidence") or ""), run_id=rid,
            deliverables=args.get("deliverables"), next_human_action=str(args.get("next_human_action") or ""),
            worker_id=eff_wid,
        )

    if name == "board_ship":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_role(identity, detail["task"]["role"], resolve_lane=store.resolve_lane):
            raise BoardError("Token not authorized for this task's role.", 403)
        return store.ship_task(
            task_id=str(args["task_id"]),
            actor=author,
            note=str(args.get("note") or ""),
        )

    if name == "board_block":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_task_action(identity, detail["task"], "block", resolve_lane=store.resolve_lane):
            raise BoardError("Token not authorized for this task's role.", 403)
        return store.block_task(
            task_id=str(args["task_id"]), author=author, kind=str(args.get("kind") or "needs_input"),
            reason=str(args["reason"]), run_id=_mcp_int(args["run_id"], 0, "run_id") if args.get("run_id") not in (None, "") else None,
            log_tail=str(args.get("log_tail") or ""), failure_class=str(args.get("failure_class") or ""),
            exit_code=_mcp_int(args["exit_code"], 0, "exit_code") if args.get("exit_code") not in (None, "") else None,
        )

    if name == "board_archive":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_role(identity, detail["task"]["role"], resolve_lane=store.resolve_lane):
            raise BoardError("Token not authorized for this task's role.", 403)
        return store.archive_task(
            task_id=str(args["task_id"]),
            author=author,
            reason=str(args.get("reason") or ""),
            is_admin=is_admin,
        )

    if name == "board_unarchive":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_role(identity, detail["task"]["role"], resolve_lane=store.resolve_lane):
            raise BoardError("Token not authorized for this task's role.", 403)
        tgt_st = str(args.get("status") or "done")
        if tgt_st.strip().lower() == "ready":
            rel_mod.assert_can_unblock_task(store, identity, detail["task"])
        return store.unarchive_task(task_id=str(args["task_id"]), author=author, target_status=tgt_st, note=str(args.get("note") or ""))

    if name == "board_workers":
        return store.list_workers()

    if name == "board_update":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_role(identity, detail["task"]["role"], resolve_lane=store.resolve_lane):
            raise BoardError("Token not authorized for this task's role.", 403)
        if "role" in args and args["role"] is not None:
            target_role = str(args["role"]).strip()
            if not authorized_for_role(identity, target_role, resolve_lane=store.resolve_lane):
                raise BoardError(f"Token not authorized to move tasks into role '{target_role}'.", 403)
        return store.update_task(
            str(args["task_id"]),
            role=str(args["role"]) if args.get("role") is not None else None,
            title=str(args["title"]) if args.get("title") is not None else None,
            body=str(args["body"]) if args.get("body") is not None else None,
            priority=_mcp_int(args.get("priority"), 1, "priority") if "priority" in args and args["priority"] is not None else None,
            tier=str(args["tier"]) if args.get("tier") is not None else None,
            acceptance=str(args["acceptance"]) if args.get("acceptance") is not None else None,
            repo=str(args["repo"]) if args.get("repo") is not None else None,
            branch_name=str(args["branch_name"]) if args.get("branch_name") is not None else None,
            workspace=str(args["workspace"]) if args.get("workspace") is not None else None,
            remote_ref=str(args["remote_ref"]) if args.get("remote_ref") is not None else None,
            parent_id=str(args["parent_id"]) if args.get("parent_id") is not None else None,
            has_parent_id=("parent_id" in args),
            model_tier=str(args["model_tier"]) if args.get("model_tier") is not None else None,
            thinking_level=str(args["thinking_level"]) if args.get("thinking_level") is not None else None,
            assigned_harness=str(args["agent_type"]) if args.get("agent_type") is not None else None,
            assigned_worker=str(args["assigned_worker"]) if args.get("assigned_worker") is not None else None,
            depends_on=args.get("depends_on"),
            has_depends_on=("depends_on" in args),
            requires=args.get("requires") if "requires" in args else None,
            author=author,
            is_human=False,
        )

    if name == "board_dead_end":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_task_action(identity, detail["task"], "dead-end", resolve_lane=store.resolve_lane):
            raise BoardError("Token not authorized for this task's role.", 403)
        return store.record_dead_end(
            str(args["task_id"]),
            author=author,
            harness=harness,
            approach=str(args["approach"]),
            why_failed=str(args["why_failed"]),
            evidence=str(args.get("evidence") or ""),
        )

    if name == "board_schedules":
        from board.schedules import ScheduleManager

        return {"schedules": ScheduleManager(store).list_schedules()}

    if name == "board_schedule_create":
        if not is_admin:
            raise BoardError("Creating schedules requires an admin token.", 403)
        from board.schedules import ScheduleManager

        return ScheduleManager(store).create_schedule(
            name=str(args["name"]),
            cadence=str(args["cadence"]),
            title_template=str(args["title_template"]),
            body_template=str(args.get("body_template") or ""),
            role=str(args.get("role") or "general"),
            tier=str(args.get("tier") or "notify"),
            priority=_mcp_int(args.get("priority"), 1, "priority"),
            model_tier=str(args.get("model_tier") or "auto"),
            thinking_level=str(args.get("thinking_level") or "auto"),
            skip_if_open=bool(args.get("skip_if_open", True)),
            created_by=author,
        )

    if name == "board_notifications":
        if not is_admin:
            raise BoardError("Listing notification channels requires an admin token.", 403)
        from board.notifications import NotificationManager

        return {"channels": NotificationManager(store).list_channels()}

    if name == "board_notification_test":
        if not is_admin:
            raise BoardError("Testing notification channels requires an admin token.", 403)
        from board.notifications import NotificationManager

        return NotificationManager(store).test_channel(str(args["channel_id"]))

    if name == "board_playbooks":
        from board.playbooks import PlaybookManager

        return {"playbooks": PlaybookManager(store).list_playbooks()}

    if name == "board_playbook_launch":
        from board.playbooks import PlaybookManager

        mgr = PlaybookManager(store)
        pid = str(args.get("playbook_id") or "")
        params_obj = args.get("params") if isinstance(args.get("params"), dict) else {}
        prio = _mcp_int(args["priority"], 3, "priority") if args.get("priority") is not None else None
        kw = {
            "params": params_obj,
            "role": str(args["role"]) if args.get("role") not in (None, "") else None,
            "priority": prio,
            "repo": str(args["repo"]) if args.get("repo") is not None else None,
            "parent_id": str(args["parent_id"]) if args.get("parent_id") is not None else None,
        }
        if args.get("dry_run"):
            return {"plan": mgr.render_plan(pid, **kw)}
        return mgr.launch(
            pid, created_by=author, launcher_origin=origin_from_identity(identity), identity=identity,
            authorize_role_fn=lambda r: authorized_for_role(identity, r, resolve_lane=store.resolve_lane),
            **kw,
        )

    if name == "board_federation_boards":
        if not is_admin:
            raise BoardError("Listing remote boards requires an admin token.", 403)
        from board.federation import FederationManager
        return {"boards": FederationManager(store).list_boards()}

    if name == "board_federation_today":
        from board.federation import FederationManager, annotate_local_today
        from board.webhooks import get_board_context
        vis = max(1, min(_mcp_int(args.get("visible"), 10, "visible"), 50))
        ws = str(args.get("workspace") or "").strip()
        board_url, board_name = get_board_context(store.db_path)
        local_td = store.today(allowed_roles=allowed_roles, visible=vis, workspace=ws, identity=identity)
        kw = {"local_today": local_td, "local_board_id": "local", "local_board_name": board_name or "Local Board", "local_board_url": board_url, "visible": vis, "workspace": ws}
        return FederationManager(store).aggregate_today(**kw) if is_admin else annotate_local_today(**kw)

    if name == "board_federation_dispatch":
        if not is_admin:
            raise BoardError("Dispatching to remote boards requires an admin token.", 403)
        from board.federation import FederationManager
        from board.webhooks import get_board_context
        board_url, _ = get_board_context(store.db_path)
        return FederationManager(store).dispatch_to_board(
            str(args["board_id"]), title=str(args["title"]), body=str(args.get("body") or ""),
            role=str(args.get("role") or "general"), tier=str(args.get("tier") or "notify"),
            priority=_mcp_int(args.get("priority"), 2, "priority"), workspace=str(args.get("workspace") or ""),
            local_task_id=str(args.get("local_task_id") or ""), local_board_id="local", local_board_url=board_url, actor=author,
        )

    extra = execute_extra_mcp_tool(
        name, args, identity, store,
        author=author, is_admin=is_admin, allowed_roles=allowed_roles, mcp_int_fn=_mcp_int,
    )
    if extra is not None:
        return extra

    raise BoardError(f"Unknown MCP tool: {name}", 404)


def handle_mcp_jsonrpc(req: Dict[str, Any], identity: Dict[str, Any], store: BoardStore) -> Optional[Dict[str, Any]]:
    """Process a single MCP JSON-RPC 2.0 request. Returns None for notifications."""
    req_id = req.get("id")
    method = req.get("method", "")
    params = req.get("params") or {}

    if method == "notifications/initialized":
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "agent-board", "version": __version__},
            },
        }

    if method == "tools/list":
        tools = MCP_TOOLS
        if is_advisor(identity):
            tools = [t for t in MCP_TOOLS if t["name"] in ADVISOR_TOOLS]
        return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": tools}}

    if method == "tools/call":
        tool_name = str(params.get("name") or "")
        tool_args = params.get("arguments") or {}
        try:
            result = _execute_mcp_tool(tool_name, tool_args, identity, store)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result, indent=2)}],
                    "isError": False,
                },
            }
        except BoardError as exc:
            if exc.status_code == 403 and isinstance(tool_args, dict):
                rel_mod.maybe_auto_quarantine_on_http_403(
                    store, identity, str(tool_args.get("task_id") or ""), str(exc),
                    explicit_worker_id=str(tool_args.get("worker_id") or ""),
                )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Error ({exc.status_code}): {exc}"}],
                    "isError": True,
                },
            }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }
