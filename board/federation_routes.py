"""board/federation_routes.py — REST API & CLI helpers for multi-board federation (stdlib only)."""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import Any, Dict, List, Optional
from urllib.parse import quote, unquote

from board.federation import DEFAULT_VISIBLE_ITEMS, MAX_VISIBLE_ITEMS, FederationManager, annotate_local_today
from board.security import record_audit_event
from board.tokens import allowed_roles_for_read, is_advisor, is_human, list_tokens
from board.webhooks import get_board_context


def _qs_first(qs: Dict[str, Any], key: str, default: str = "") -> str:
    val = qs.get(key)
    if isinstance(val, (list, tuple)):
        return str(val[0]) if val else default
    return default if val is None else str(val)


def _merge_workspaces(local_ws: Any, remote_boards: List[Dict[str, Any]]) -> List[Any]:
    items = list(local_ws) if isinstance(local_ws, list) else []
    use_dicts = any(isinstance(it, dict) for it in items)
    seen = {str(it.get("name") if isinstance(it, dict) else it or "").strip().lower() for it in items}
    seen.discard("")
    for b in remote_boards:
        ws = str(b.get("workspace") or "").strip()
        if not ws or ws.lower() in seen:
            continue
        seen.add(ws.lower())
        items.append({"name": ws, "source": "remote"} if use_dicts else ws)
    return items


def _call_local_today(
    store: Any, *, allowed_roles: Optional[List[str]], visible: int, active_tokens: Any, workspace: str,
    identity: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    try:
        return store.today(allowed_roles=allowed_roles, visible=visible, active_tokens=active_tokens, workspace=workspace, identity=identity)
    except TypeError:
        try:
            return store.today(allowed_roles=allowed_roles, visible=visible, active_tokens=active_tokens, workspace=workspace)
        except TypeError:
            return store.today(allowed_roles=allowed_roles, visible=visible, active_tokens=active_tokens)


def handle_federation_route(handler: Any, method: str, path: str, qs: Dict[str, List[str]], ident: Dict[str, Any]) -> bool:
    """Handle /api/workspaces and /api/federation/* routes. Returns True if matched."""
    if path != "/api/workspaces" and not path.startswith("/api/federation"):
        return False

    from board.server import _parse_bool, _parse_int

    store = handler.server.store
    mgr: FederationManager = handler.server.federation
    actor = str(ident.get("label") or ident.get("harness") or "admin")
    client_ip = handler._client_ip()
    is_admin_user = bool(ident.get("admin")) and not is_advisor(ident)

    if path == "/api/workspaces" and method == "GET":
        allowed = allowed_roles_for_read(ident, expand_roles=store.expand_role_aliases)
        local_ws = store.list_workspaces(allowed_roles=allowed)
        handler._send_json(HTTPStatus.OK, {"workspaces": _merge_workspaces(local_ws, mgr.list_boards()) if is_admin_user else local_ws})
        return True

    if path == "/api/federation/today" and method == "GET":
        raw_vis = _qs_first(qs, "visible", "")
        visible = _parse_int(raw_vis, "visible", minimum=1, maximum=MAX_VISIBLE_ITEMS) if raw_vis != "" else DEFAULT_VISIBLE_ITEMS
        workspace = _qs_first(qs, "workspace", "").strip()
        allowed = allowed_roles_for_read(ident, expand_roles=store.expand_role_aliases)
        local_today = _call_local_today(
            store, allowed_roles=allowed, visible=visible, active_tokens=list_tokens(handler.server.tokens_path),
            workspace=workspace, identity=ident,
        )
        kwargs = {
            "local_today": local_today,
            "local_board_id": str(getattr(handler.server, "board_id", "") or "local"),
            "local_board_name": str(getattr(handler.server, "board_name", "") or "Local Board"),
            "local_board_url": handler._base_url(),
            "visible": visible,
            "workspace": workspace,
        }
        payload = mgr.aggregate_today(**kwargs) if (is_admin_user or is_human(ident)) else annotate_local_today(**kwargs)
        handler._send_json(HTTPStatus.OK, payload)
        return True

    if not path.startswith("/api/federation/boards"):
        handler._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
        return True

    if not handler._require_admin(ident):
        return True

    parts = path.strip("/").split("/")  # ["api", "federation", "boards", ...]

    if method == "GET" and len(parts) == 3:
        handler._send_json(HTTPStatus.OK, {"boards": mgr.list_boards()})
        return True

    if method == "POST" and len(parts) == 3:
        body = handler._read_json()
        board = mgr.create_board(
            name=str(body.get("name") or ""),
            url=str(body.get("url") or ""),
            token=str(body.get("token") or ""),
            workspace=str(body.get("workspace") or ""),
            enabled=_parse_bool(body["enabled"], "enabled") if "enabled" in body else True,
            allow_dispatch=_parse_bool(body["allow_dispatch"], "allow_dispatch") if "allow_dispatch" in body else False,
            created_by=actor,
        )
        detail = {"name": board["name"], "url": board["url"], "workspace": board["workspace"], "allow_dispatch": board["allow_dispatch"]}
        record_audit_event(store, action="federation.board_added", actor=actor, target=board["id"], client_ip=client_ip, detail=detail)
        handler._send_json(HTTPStatus.CREATED, {"board": board})
        return True

    if method == "PATCH" and len(parts) == 4:
        bid = unquote(parts[3])
        body = handler._read_json()
        fields: Dict[str, Any] = {k: body[k] for k in ("name", "url", "token", "workspace") if k in body}
        for flag in ("enabled", "allow_dispatch"):
            if flag in body:
                fields[flag] = _parse_bool(body[flag], flag)
        clear_token = _parse_bool(body["clear_token"], "clear_token") if "clear_token" in body else False
        board = mgr.update_board(bid, clear_token=clear_token, **fields)
        record_audit_event(store, action="federation.board_updated", actor=actor, target=bid, client_ip=client_ip, detail={"fields": sorted(fields), "clear_token": clear_token})
        handler._send_json(HTTPStatus.OK, {"ok": True, "board": board})
        return True

    if method == "DELETE" and len(parts) == 4:
        bid = unquote(parts[3])
        res = mgr.delete_board(bid)
        record_audit_event(store, action="federation.board_deleted", actor=actor, target=bid, client_ip=client_ip, detail={"deleted": True})
        handler._send_json(HTTPStatus.OK, res)
        return True

    if method == "POST" and len(parts) == 5 and parts[4] == "test":
        handler._send_json(HTTPStatus.OK, mgr.test_board(unquote(parts[3])))
        return True

    if method == "POST" and len(parts) == 5 and parts[4] == "dispatch":
        from board import installs as installs_mod
        bid = unquote(parts[3])
        body = handler._read_json()
        installs_mod.reject_install_request_in_payload(body, "federation")
        priority = _parse_int(body["priority"], "priority", minimum=0, maximum=5) if body.get("priority") not in (None, "") else 2
        local_task_id = str(body.get("local_task_id") or "")
        res = mgr.dispatch_to_board(
            bid,
            title=str(body.get("title") or ""),
            body=str(body.get("body") or ""),
            role=str(body.get("role") or "general"),
            tier=str(body.get("tier") or "notify"),
            priority=priority,
            workspace=str(body.get("workspace") or ""),
            local_task_id=local_task_id,
            local_board_id=str(getattr(handler.server, "board_id", "") or "local"),
            local_board_url=handler._base_url(),
            actor=actor,
        )
        remote_task = res.get("remote_task") if isinstance(res.get("remote_task"), dict) else {}
        record_audit_event(
            store, action="federation.dispatched", actor=actor, target=bid, client_ip=client_ip,
            detail={"board_id": bid, "remote_task_id": str(remote_task.get("id") or ""), "local_task_id": local_task_id},
        )
        handler._send_json(HTTPStatus.CREATED, res)
        return True

    handler._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
    return True


def add_federation_subparsers(sub: Any) -> None:
    """Register 'agent-board federation ...' CLI subcommands."""
    sp = sub.add_parser("federation", help="Manage federated remote boards, rollup Today, and dispatch tasks")
    fsub = sp.add_subparsers(dest="fed_cmd", required=True)
    fsub.add_parser("list", help="List configured remote boards (tokens redacted)")
    p_add = fsub.add_parser("add", help="Register a remote spoke board")
    p_add.add_argument("--name", required=True)
    p_add.add_argument("--board-url", "--url", dest="board_url", required=True, help="Remote spoke board base URL")
    p_add.add_argument("--board-token", "--token", dest="board_token", default="", help="Remote spoke bearer token (abt_*)")
    p_add.add_argument("--workspace", default="")
    p_add.add_argument("--allow-dispatch", action="store_true")
    fsub.add_parser("test", help="Test connectivity and token auth for a remote board").add_argument("id")
    fsub.add_parser("delete", help="Delete a remote board registration").add_argument("id")
    p_today = fsub.add_parser("today", help="Show federated Today queue across local and remote boards")
    p_today.add_argument("--visible", type=int, default=DEFAULT_VISIBLE_ITEMS)
    p_today.add_argument("--workspace", default="")
    p_disp = fsub.add_parser("dispatch", help="Create a task on an opted-in remote board")
    p_disp.add_argument("id")
    p_disp.add_argument("--title", required=True)
    p_disp.add_argument("--body", default="")
    p_disp.add_argument("--role", default="general")
    p_disp.add_argument("--tier", default="notify")
    p_disp.add_argument("--priority", type=int, default=2)
    p_disp.add_argument("--workspace", default="")
    p_disp.add_argument("--local-task-id", default="")


def run_federation_cli(args: Any, store: Any, client: Any) -> int:
    """Execute 'agent-board federation ...' via remote HTTP client or local SQLite store."""
    cmd = args.fed_cmd
    if client is not None:
        if cmd == "list":
            res = client._req("GET", "/api/federation/boards")
        elif cmd == "add":
            body = {"name": args.name, "url": args.board_url, "token": args.board_token, "workspace": args.workspace, "allow_dispatch": bool(args.allow_dispatch)}
            res = client._req("POST", "/api/federation/boards", body)
        elif cmd == "test":
            res = client._req("POST", f"/api/federation/boards/{quote(args.id, safe='')}/test", {})
        elif cmd == "delete":
            res = client._req("DELETE", f"/api/federation/boards/{quote(args.id, safe='')}")
        elif cmd == "today":
            qs = f"visible={max(1, min(MAX_VISIBLE_ITEMS, int(args.visible)))}" + (f"&workspace={quote(args.workspace, safe='')}" if args.workspace else "")
            res = client._req("GET", f"/api/federation/today?{qs}")
        else:
            body = {
                "title": args.title, "body": args.body, "role": args.role, "tier": args.tier,
                "priority": args.priority, "workspace": args.workspace, "local_task_id": args.local_task_id,
            }
            res = client._req("POST", f"/api/federation/boards/{quote(args.id, safe='')}/dispatch", body)
        print(json.dumps(res, indent=2))
        return 0

    mgr = FederationManager(store)
    if cmd == "list":
        res = {"boards": mgr.list_boards()}
    elif cmd == "add":
        res = {"board": mgr.create_board(name=args.name, url=args.board_url, token=args.board_token, workspace=args.workspace, allow_dispatch=bool(args.allow_dispatch), created_by="local-cli")}
    elif cmd == "test":
        res = mgr.test_board(args.id)
    elif cmd == "delete":
        res = mgr.delete_board(args.id)
    elif cmd == "today":
        board_url, board_name = get_board_context(store.db_path)
        local_today = _call_local_today(store, allowed_roles=None, visible=args.visible, active_tokens=None, workspace=args.workspace)
        res = mgr.aggregate_today(local_today=local_today, local_board_id="local", local_board_name=board_name or "Local Board", local_board_url=board_url, visible=args.visible, workspace=args.workspace)
    else:
        board_url, _ = get_board_context(store.db_path)
        res = mgr.dispatch_to_board(
            args.id, title=args.title, body=args.body, role=args.role, tier=args.tier, priority=args.priority,
            workspace=args.workspace, local_task_id=args.local_task_id, local_board_id="local", local_board_url=board_url, actor="local-cli",
        )
    print(json.dumps(res, indent=2))
    return 0
