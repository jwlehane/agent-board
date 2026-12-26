#!/usr/bin/env python3
"""board/mcp_extra.py — Extra MCP tool definitions & handlers for parity (stdlib only)."""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional

from board.store import BoardError, BoardStore
from board.tokens import authorized_for_role, is_advisor

ADVISOR_EXTRA_TOOLS = frozenset({"board_standup"})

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
]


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
    """Execute parity MCP tools; return None when `name` is not handled here."""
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
        if (
            not is_admin
            and not authorized_for_role(identity, role)
            and not authorized_for_role(identity, store.resolve_lane(role))
        ):
            raise BoardError(f"Token not authorized to unblock tasks in lane '{role}'.", 403)
        return store.unblock_or_requeue(tid, author=author, note=str(args.get("note") or ""))

    return None
