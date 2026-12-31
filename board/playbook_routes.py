"""board/playbook_routes.py — HTTP routes & CLI subcommands for Swarm Playbooks (stdlib only)."""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import Any, Dict, List
from urllib.parse import quote, unquote

from board.playbooks import PlaybookManager
from board.profiles import origin_from_identity
from board.tokens import authorized_for_role


def _make_role_checker(store: Any, ident: Dict[str, Any]):
    def _check(role: str) -> bool:
        return authorized_for_role(ident, role, resolve_lane=store.resolve_lane)

    return _check


def _require_playbook_author(handler: Any, ident: Dict[str, Any]) -> bool:
    from board import playbook_guards as pg

    if pg.can_author_playbooks(ident):
        return True
    handler._send_json(HTTPStatus.FORBIDDEN, {"error": "Playbook authoring requires a human admin or unbound orchestrator token."})
    return False


def handle_playbook_route(handler: Any, method: str, path: str, qs: Dict[str, Any], ident: Dict[str, Any]) -> bool:
    """Handle /api/playbooks* REST endpoints. Returns True if matched."""
    if not path.startswith("/api/playbooks"):
        return False

    from board import installs as installs_mod, playbook_guards as pg
    from board.server import _parse_int

    mgr: PlaybookManager = handler.server.playbooks
    store = handler.server.store
    parts = path.strip("/").split("/")  # ["api", "playbooks", ...]
    author = str(ident.get("label") or ident.get("harness") or "agent")

    if method == "GET":
        if len(parts) == 2:
            handler._send_json(HTTPStatus.OK, {"playbooks": mgr.list_playbooks()})
            return True
        if len(parts) == 3:
            handler._send_json(HTTPStatus.OK, {"playbook": mgr.get_playbook(unquote(parts[2]))})
            return True
        handler._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
        return True

    if method == "POST":
        if len(parts) == 4 and parts[3] == "approve":
            if not handler._require_human(ident, "Approving a playbook"):
                return True
            pb = mgr.approve_playbook(unquote(parts[2]), author)
            handler._send_json(HTTPStatus.OK, {"ok": True, "playbook": pb})
            return True

        body = handler._read_json()
        installs_mod.reject_install_request_in_payload(body, "playbooks")
        if len(parts) == 2:
            if not _require_playbook_author(handler, ident):
                return True
            clean = pg.validate_and_sanitize_playbook_write(dict(body), identity=ident, store=store, existing=None)
            raw_prio = clean.get("default_priority")
            prio = _parse_int(raw_prio, "default_priority", minimum=0, maximum=5) if raw_prio not in (None, "") else 3
            pb = mgr.create_playbook(
                playbook_id=str(clean.get("id") or ""),
                name=str(clean.get("name") or ""),
                description=str(clean.get("description") or ""),
                category=str(clean.get("category") or "general"),
                title_template=str(clean.get("title_template") or ""),
                body_template=str(clean.get("body_template") or ""),
                default_role=str(clean.get("default_role") or "general"),
                default_priority=prio,
                default_repo=str(clean.get("default_repo") or ""),
                params=clean.get("params"),
                steps=clean.get("steps"),
                synthesis=clean.get("synthesis"),
                created_by=author,
                origin=origin_from_identity(ident),
                updated_by=author,
                approved_by=author if ident.get("human") else None,
            )
            handler._send_json(HTTPStatus.CREATED, {"playbook": pb})
            return True

        if len(parts) == 4 and parts[3] == "preview":
            pid = unquote(parts[2])
            prio = _parse_int(body["priority"], "priority", minimum=0, maximum=5) if body.get("priority") not in (None, "") else None
            plan = mgr.render_plan(
                pid,
                params=body.get("params"),
                role=str(body["role"]) if body.get("role") not in (None, "") else None,
                priority=prio,
                repo=str(body["repo"]) if body.get("repo") is not None else None,
                parent_id=str(body["parent_id"]) if body.get("parent_id") is not None else None,
            )
            handler._send_json(HTTPStatus.OK, {"plan": plan})
            return True

        if len(parts) == 4 and parts[3] == "launch":
            pid = unquote(parts[2])
            prio = _parse_int(body["priority"], "priority", minimum=0, maximum=5) if body.get("priority") not in (None, "") else None
            res = mgr.launch(
                pid,
                params=body.get("params"),
                role=str(body["role"]) if body.get("role") not in (None, "") else None,
                priority=prio,
                repo=str(body["repo"]) if body.get("repo") is not None else None,
                parent_id=str(body["parent_id"]) if body.get("parent_id") is not None else None,
                created_by=str(body.get("created_by") or author),
                launcher_origin=origin_from_identity(ident),
                identity=ident,
                authorize_role_fn=_make_role_checker(store, ident),
            )
            handler._send_json(HTTPStatus.CREATED, res)
            return True

        handler._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
        return True

    if method == "PATCH" and len(parts) == 3:
        if not _require_playbook_author(handler, ident):
            return True
        pid = unquote(parts[2])
        body = handler._read_json()
        installs_mod.reject_install_request_in_payload(body, "playbooks")
        existing = mgr.get_playbook(pid)
        fields: Dict[str, Any] = {}
        for key in (
            "name", "description", "category", "title_template", "body_template",
            "default_role", "default_repo", "params", "steps", "synthesis",
        ):
            if key in body:
                fields[key] = body[key]
        if "default_priority" in body and body["default_priority"] not in (None, ""):
            fields["default_priority"] = _parse_int(body["default_priority"], "default_priority", minimum=0, maximum=5)
        clean = pg.validate_and_sanitize_playbook_write(fields, identity=ident, store=store, existing=existing)
        pb = mgr.update_playbook(
            pid,
            updated_by=author,
            approved_by=author if ident.get("human") else None,
            **clean,
        )
        handler._send_json(HTTPStatus.OK, {"ok": True, "playbook": pb})
        return True

    if method == "DELETE" and len(parts) == 3:
        if not _require_playbook_author(handler, ident):
            return True
        pid = unquote(parts[2])
        existing = mgr.get_playbook(pid)
        pg.validate_playbook_delete(existing, ident)
        handler._send_json(HTTPStatus.OK, mgr.delete_playbook(pid))
        return True

    handler._send_json(HTTPStatus.NOT_FOUND, {"error": f"Not found: {path}"})
    return True


def _parse_kv_params(items: List[str]) -> Dict[str, str]:
    from board.store import BoardError

    out: Dict[str, str] = {}
    for raw in items or []:
        if "=" not in raw:
            raise BoardError(f"Invalid --param '{raw}'. Expected key=value.", 400)
        k, v = raw.split("=", 1)
        key = k.strip()
        if not key:
            raise BoardError(f"Empty key in --param '{raw}'.", 400)
        out[key] = v
    return out


def _parse_json_flag(raw: str, label: str, expect_type: type) -> Any:
    from board.store import BoardError

    try:
        val = json.loads(raw)
    except ValueError as exc:
        raise BoardError(f"Invalid JSON for {label}: {exc}", 400) from exc
    if not isinstance(val, expect_type):
        raise BoardError(f"{label} must decode to a JSON {expect_type.__name__}.", 400)
    return val


def add_playbook_subparsers(sub: Any) -> None:
    """Register 'agent-board playbook ...' CLI subcommands."""
    sp = sub.add_parser("playbook", help="List, create, preview, launch, approve, or delete reusable Swarm Playbooks")
    pb_sub = sp.add_subparsers(dest="pb_cmd", required=True)

    pb_sub.add_parser("list", help="List available Swarm Playbooks")

    sp_show = pb_sub.add_parser("show", help="Show a playbook definition and DAG steps")
    sp_show.add_argument("playbook_id")

    sp_launch = pb_sub.add_parser("launch", help="Launch (or --dry-run preview) a playbook")
    sp_launch.add_argument("playbook_id")
    sp_launch.add_argument("--param", action="append", default=[], help="Parameter override as key=value (repeatable)")
    sp_launch.add_argument("--role", default=None)
    sp_launch.add_argument("--priority", type=int, default=None)
    sp_launch.add_argument("--repo", default=None)
    sp_launch.add_argument("--parent", default=None)
    sp_launch.add_argument("--dry-run", action="store_true", help="Preview resolved DAG without creating tasks")

    sp_create = pb_sub.add_parser("create", help="Create a custom reusable Swarm Playbook")
    sp_create.add_argument("--id", required=True, dest="playbook_id")
    sp_create.add_argument("--name", required=True)
    sp_create.add_argument("--steps-json", required=True)
    sp_create.add_argument("--params-json", default="")
    sp_create.add_argument("--synthesis-json", default="")
    sp_create.add_argument("--description", default="")
    sp_create.add_argument("--category", default="general")
    sp_create.add_argument("--title-template", default="")
    sp_create.add_argument("--body-template", default="")
    sp_create.add_argument("--role", default="general")
    sp_create.add_argument("--priority", type=int, default=3)
    sp_create.add_argument("--repo", default="")

    sp_app = pb_sub.add_parser("approve", help="Human-approve a custom Swarm Playbook")
    sp_app.add_argument("playbook_id")

    sp_del = pb_sub.add_parser("delete", help="Delete a custom playbook (built-ins are protected)")
    sp_del.add_argument("playbook_id")


def run_playbook_cli(args: Any, store: Any, client: Any) -> int:
    """Execute 'agent-board playbook ...' via remote HTTP client or local SQLite store."""
    from board.store import BoardError

    cmd = args.pb_cmd
    mgr = PlaybookManager(store) if store is not None else None

    if cmd == "list":
        res = client._req("GET", "/api/playbooks") if client is not None else {"playbooks": mgr.list_playbooks()}
        print(json.dumps(res, indent=2))
        return 0

    if cmd == "show":
        pid = args.playbook_id
        res = client._req("GET", f"/api/playbooks/{quote(pid, safe='')}") if client is not None else {"playbook": mgr.get_playbook(pid)}
        print(json.dumps(res, indent=2))
        return 0

    if cmd == "launch":
        pid = args.playbook_id
        payload: Dict[str, Any] = {"params": _parse_kv_params(args.param)}
        for attr, key in (("role", "role"), ("priority", "priority"), ("repo", "repo"), ("parent", "parent_id")):
            val = getattr(args, attr, None)
            if val is not None:
                payload[key] = val
        if client is not None:
            suffix = "preview" if args.dry_run else "launch"
            res = client._req("POST", f"/api/playbooks/{quote(pid, safe='')}/{suffix}", body=payload)
        elif args.dry_run:
            res = {"plan": mgr.render_plan(pid, **payload)}
        else:
            res = mgr.launch(pid, created_by="local-cli", **payload)
        print(json.dumps(res, indent=2))
        return 0

    if cmd == "create":
        steps = _parse_json_flag(args.steps_json, "--steps-json", list)
        params = _parse_json_flag(args.params_json, "--params-json", list) if args.params_json else []
        synthesis = _parse_json_flag(args.synthesis_json, "--synthesis-json", dict) if args.synthesis_json else None
        payload = {
            "id": args.playbook_id, "name": args.name, "description": args.description,
            "category": args.category, "title_template": args.title_template,
            "body_template": args.body_template, "default_role": args.role,
            "default_priority": args.priority, "default_repo": args.repo,
            "params": params, "steps": steps, "synthesis": synthesis,
        }
        if client is not None:
            res = client._req("POST", "/api/playbooks", body=payload)
        else:
            pb = mgr.create_playbook(
                playbook_id=args.playbook_id, name=args.name, description=args.description,
                category=args.category, title_template=args.title_template,
                body_template=args.body_template, default_role=args.role,
                default_priority=args.priority, default_repo=args.repo,
                params=params, steps=steps, synthesis=synthesis, created_by="local-cli",
            )
            res = {"playbook": pb}
        print(json.dumps(res, indent=2))
        return 0

    if cmd == "approve":
        pid = args.playbook_id
        if client is not None:
            res = client._req("POST", f"/api/playbooks/{quote(pid, safe='')}/approve", body={})
        else:
            from board.cli import _local_human_approver
            approver = _local_human_approver(getattr(args, "token", ""))
            res = {"ok": True, "playbook": mgr.approve_playbook(pid, approver.get("label") or "local-human")}
        print(json.dumps(res, indent=2))
        return 0

    if cmd == "delete":
        pid = args.playbook_id
        res = client._req("DELETE", f"/api/playbooks/{quote(pid, safe='')}") if client is not None else mgr.delete_playbook(pid)
        print(json.dumps(res, indent=2))
        return 0

    raise BoardError(f"Unsupported playbook subcommand '{cmd}'.", 400)
