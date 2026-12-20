"""board/notification_routes.py — REST API & CLI helpers for push notifications (stdlib only)."""

from __future__ import annotations

import json
import os
from http import HTTPStatus
from typing import Any, Dict, Optional
from urllib.parse import unquote

from board.notifications import ALL_EVENTS, DEFAULT_EVENTS, VALID_CHANNEL_KINDS, NotificationManager
from board.webhooks import is_valid_webhook_url


def handle_notification_route(handler: Any, method: str, path: str, qs: Dict[str, str], ident: Dict[str, Any]) -> bool:
    """Handle /api/notifications* routes. Returns True if matched."""
    if not path.startswith("/api/notifications"):
        return False
    if not handler._require_admin(ident):
        return True

    from board.server import _parse_bool, _parse_int

    mgr: NotificationManager = handler.server.notifications
    parts = path.strip("/").split("/")  # ["api", "notifications", ...]
    author = str(ident.get("label") or ident.get("harness") or "admin")
    board_url = handler._base_url()
    board_name = handler.server.board_name

    if method == "GET":
        if len(parts) == 2:
            handler._send_json(
                HTTPStatus.OK,
                {
                    "channels": mgr.list_channels(),
                    "supported_kinds": list(VALID_CHANNEL_KINDS),
                    "default_events": list(DEFAULT_EVENTS),
                    "all_events": list(ALL_EVENTS),
                    "env_webhook_configured": is_valid_webhook_url(os.environ.get("AGENT_BOARD_WEBHOOK_URL") or ""),
                },
            )
            return True
        if len(parts) == 4 and parts[3] == "deliveries":
            cid = unquote(parts[2])
            limit = _parse_int(qs["limit"], "limit", minimum=1, maximum=100) if "limit" in qs else 20
            handler._send_json(HTTPStatus.OK, {"deliveries": mgr.list_deliveries(cid, limit=limit)})
            return True
        if len(parts) == 3:
            handler._send_json(HTTPStatus.OK, {"channel": mgr.get_channel(unquote(parts[2]))})
            return True
        handler._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
        return True

    if method == "POST":
        body = handler._read_json()
        if len(parts) == 2:
            cfg = body.get("config") if isinstance(body.get("config"), dict) else {}
            min_prio = _parse_int(body["min_priority"], "min_priority", minimum=0, maximum=5) if "min_priority" in body and body["min_priority"] not in (None, "") else 0
            enabled = _parse_bool(body["enabled"], "enabled") if "enabled" in body else True
            ch = mgr.create_channel(
                name=str(body.get("name") or ""),
                kind=str(body.get("kind") or ""),
                config=cfg,
                events=body.get("events"),
                roles=body.get("roles"),
                min_priority=min_prio,
                enabled=enabled,
                created_by=author,
            )
            handler._send_json(HTTPStatus.CREATED, {"channel": ch})
            return True
        if len(parts) == 3 and parts[2] == "check-stale":
            dry_run = _parse_bool(body["dry_run"], "dry_run") if "dry_run" in body else False
            cooldown_h = _parse_int(body["cooldown_hours"], "cooldown_hours", minimum=1, maximum=720) if body.get("cooldown_hours") not in (None, "") else 24
            res = mgr.check_stale_alerts(cooldown_sec=cooldown_h * 3600, dry_run=dry_run, board_url=board_url, board_name=board_name)
            handler._send_json(HTTPStatus.OK, res)
            return True
        if len(parts) == 4 and parts[3] == "test":
            cid = unquote(parts[2])
            res = mgr.test_channel(cid, board_url=board_url, board_name=board_name)
            handler._send_json(HTTPStatus.OK, res)
            return True
        handler._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
        return True

    if method == "PATCH" and len(parts) == 3:
        cid = unquote(parts[2])
        body = handler._read_json()
        fields: Dict[str, Any] = {}
        for key in ("name", "config", "events", "roles"):
            if key in body:
                fields[key] = body[key]
        if "min_priority" in body and body["min_priority"] not in (None, ""):
            fields["min_priority"] = _parse_int(body["min_priority"], "min_priority", minimum=0, maximum=5)
        if "enabled" in body:
            fields["enabled"] = _parse_bool(body["enabled"], "enabled")
        if "clear_secret" in body:
            fields["clear_secret"] = _parse_bool(body["clear_secret"], "clear_secret")
        ch = mgr.update_channel(cid, **fields)
        handler._send_json(HTTPStatus.OK, {"ok": True, "channel": ch})
        return True

    if method == "DELETE" and len(parts) == 3:
        handler._send_json(HTTPStatus.OK, mgr.delete_channel(unquote(parts[2])))
        return True

    handler._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
    return True


def add_notify_subparser(sub: Any) -> None:
    sp = sub.add_parser("notify", help="Manage multi-channel push notifications (admin)")
    nsub = sp.add_subparsers(dest="notify_cmd", required=True)
    nsub.add_parser("list", help="List configured notification channels (redacted)")
    p_add = nsub.add_parser("add", help="Add a notification channel")
    p_add.add_argument("--name", required=True)
    p_add.add_argument("--kind", required=True, choices=VALID_CHANNEL_KINDS)
    p_add.add_argument("--config", required=True, help="JSON object with provider config")
    p_add.add_argument("--events", default="", help="Comma-separated events (default: gate_pending,review,blocked,unblocked,stale)")
    p_add.add_argument("--roles", default="*", help="Comma-separated lane filter (default: *)")
    p_add.add_argument("--min-priority", type=int, default=0)
    p_test = nsub.add_parser("test", help="Send a test notification to a channel")
    p_test.add_argument("id")
    p_del = nsub.add_parser("delete", help="Delete a notification channel")
    p_del.add_argument("id")
    p_stale = nsub.add_parser("check-stale", help="Check and emit stale task alerts")
    p_stale.add_argument("--dry-run", action="store_true")
    p_stale.add_argument("--cooldown-hours", type=int, default=24)


def run_notify_cli(args: Any, store: Optional[Any], client: Optional[Any]) -> int:
    subcmd = args.notify_cmd
    if client is not None:
        if subcmd == "list":
            res = client._req("GET", "/api/notifications")
        elif subcmd == "add":
            cfg = json.loads(args.config)
            body: Dict[str, Any] = {
                "name": args.name,
                "kind": args.kind,
                "config": cfg,
                "roles": args.roles,
                "min_priority": args.min_priority,
            }
            if args.events:
                body["events"] = args.events
            res = client._req("POST", "/api/notifications", body)
        elif subcmd == "test":
            res = client._req("POST", f"/api/notifications/{args.id}/test", {})
        elif subcmd == "delete":
            res = client._req("DELETE", f"/api/notifications/{args.id}")
        else:
            res = client._req("POST", "/api/notifications/check-stale", {"dry_run": bool(args.dry_run), "cooldown_hours": args.cooldown_hours})
        print(json.dumps(res, indent=2))
        return 0

    mgr = NotificationManager(store)
    if subcmd == "list":
        res = {"channels": mgr.list_channels()}
    elif subcmd == "add":
        res = {
            "channel": mgr.create_channel(
                name=args.name,
                kind=args.kind,
                config=json.loads(args.config),
                events=args.events or None,
                roles=args.roles,
                min_priority=args.min_priority,
                created_by="cli",
            )
        }
    elif subcmd == "test":
        res = mgr.test_channel(args.id)
    elif subcmd == "delete":
        res = mgr.delete_channel(args.id)
    else:
        res = mgr.check_stale_alerts(cooldown_sec=args.cooldown_hours * 3600, dry_run=bool(args.dry_run))
    print(json.dumps(res, indent=2))
    return 0
