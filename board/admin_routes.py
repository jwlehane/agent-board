#!/usr/bin/env python3
"""board/admin_routes.py — Modular HTTP routes for audit, schedules, lanes, harnesses, tokens & invites (stdlib only)."""

from __future__ import annotations

import json
from http import HTTPStatus
from typing import Any, Dict, List, Optional
from urllib.parse import unquote

from board import admin_cards as admin_cards_mod, profiles as profiles_mod
from board.security import list_audit_events, record_audit_event
from board.store import BoardError
from board.tokens import (
    create_invite,
    get_token_by_prefix,
    is_human,
    issue_token,
    list_invites,
    list_tokens,
    revoke_invite,
    revoke_token,
    update_token,
)


def _qs_first(qs: Dict[str, Any], key: str) -> Optional[str]:
    val = qs.get(key)
    if isinstance(val, list):
        return str(val[0]) if val else None
    return str(val) if val is not None else None


def _client_ip(handler: Any) -> str:
    addr = getattr(handler, "client_address", None)
    return str(addr[0]) if addr else ""


def _parse_default_env(env_val: Any, *, require_dict: bool = False) -> Any:
    if isinstance(env_val, str) and env_val.strip():
        try:
            env_val = json.loads(env_val)
        except ValueError as exc:
            raise BoardError("Invalid JSON in 'default_env'.", 400) from exc
    if require_dict and env_val is not None and not isinstance(env_val, dict):
        raise BoardError("'default_env' must be a JSON object.", 400)
    return env_val


def _lane_int_fields(body: Dict[str, Any], *, is_create: bool = False) -> Dict[str, Any]:
    from board.server import _parse_int

    specs = (("min_mem_mb", 0, 512), ("stale_warn_hours", 1, None), ("stale_expire_days", 1, None), ("archive_days", 0, None))
    out: Dict[str, Any] = {}
    for key, minimum, default in specs:
        if is_create or key in body:
            val = body.get(key)
            out[key] = _parse_int(val, key, minimum=minimum) if val not in (None, "") else default
    return out


def _handle_get(handler: Any, path: str, qs: Dict[str, Any], ident: Dict[str, Any]) -> bool:
    from board.server import _parse_int

    if path == "/api/audit":
        if not handler._require_admin(ident):
            return True
        limit_raw = _qs_first(qs, "limit")
        limit = _parse_int(limit_raw, "limit", minimum=1, maximum=500) if limit_raw not in (None, "") else 100
        action = (_qs_first(qs, "action") or "").strip()
        events = list_audit_events(handler.server.store, limit=limit, action=action)
        handler._send_json(HTTPStatus.OK, {"events": events})
        return True

    if path == "/api/lanes":
        toks = list_tokens(handler.server.tokens_path)
        handler._send_json(HTTPStatus.OK, {"lanes": handler.server.store.list_lanes(active_tokens=toks)})
        return True

    if path == "/api/harnesses":
        toks = list_tokens(handler.server.tokens_path)
        handler._send_json(HTTPStatus.OK, {"harnesses": handler.server.store.list_harnesses(active_tokens=toks)})
        return True

    if path == "/api/tokens":
        if not handler._require_admin(ident):
            return True
        handler._send_json(HTTPStatus.OK, {"tokens": list_tokens(handler.server.tokens_path)})
        return True

    if path == "/api/invites":
        if not handler._require_admin(ident):
            return True
        handler._send_json(HTTPStatus.OK, {"invites": list_invites(handler.server.tokens_path)})
        return True

    if path == "/api/schedules":
        handler._send_json(HTTPStatus.OK, {"schedules": handler.server.schedules.list_schedules()})
        return True

    if path == "/api/worker-profiles":
        handler._send_json(HTTPStatus.OK, {"profiles": handler.server.store.list_worker_profiles()})
        return True

    parts = path.strip("/").split("/")
    wid = unquote(parts[2]) if (len(parts) == 3 and parts[:2] == ["api", "worker-profiles"]) else (
        unquote(parts[2]) if (len(parts) == 4 and parts[:2] == ["api", "workers"] and parts[3] == "profile") else ""
    )
    if wid:
        profile = handler.server.store.get_worker_profile(wid)
        if profile is None:
            raise BoardError(f"Worker profile '{wid}' not found.", 404)
        handler._send_json(HTTPStatus.OK, {"profile": profile})
        return True

    return False


def _require_owner_for_admin_policy(handler: Any, ident: Dict[str, Any], body: Optional[Dict[str, Any]] = None, existing_profile: Optional[Dict[str, Any]] = None) -> bool:
    needs_owner = False
    if isinstance(body, dict) and ("admin_policy" in body or "admin_policy_json" in body):
        needs_owner = True
    if existing_profile is not None and bool(existing_profile.get("admin_policy")):
        needs_owner = True
    if needs_owner and not admin_cards_mod.is_owner_admin_approver(ident, handler.headers.get("Authorization")):
        handler._send_json(HTTPStatus.FORBIDDEN, {
            "error": "Modifying or deleting worker admin_policy requires a cryptographic owner abt_* token with human=true and admin=true.",
            "needs_owner_token": True,
        })
        return False
    return True


def _handle_post(
    handler: Any, path: str, parts: List[str], ident: Dict[str, Any], actor: str, author: str, cip: str
) -> bool:
    from board.server import _parse_bool, _parse_int

    if path == "/api/lanes":
        if not handler._require_admin(ident):
            return True
        body = handler._read_json()
        lane = handler.server.store.create_lane(
            name=str(body.get("name") or ""),
            display_name=str(body.get("display_name") or ""),
            description=str(body.get("description") or ""),
            aliases=body.get("aliases"),
            alias_transforms=body.get("alias_transforms"),
            color=str(body.get("color") or ""),
            default_tier=str(body.get("default_tier") or "notify"),
            default_prompt=str(body.get("default_prompt") or ""),
            workspace=str(body.get("workspace") or ""),
            **_lane_int_fields(body, is_create=True),
        )
        handler._send_json(HTTPStatus.CREATED, {"lane": lane})
        return True

    if path == "/api/harnesses":
        if not handler._require_admin(ident):
            return True
        body = handler._read_json()
        env_val = _parse_default_env(body.get("default_env"), require_dict=True)
        h = handler.server.store.create_harness(
            harness_id=str(body.get("id") or ""),
            name=str(body.get("name") or ""),
            agent_type=str(body.get("agent_type") or "cli"),
            adapter=str(body.get("adapter") or "custom"),
            default_cmd=str(body.get("default_cmd") or ""),
            description=str(body.get("description") or ""),
            default_env=env_val,
        )
        handler._send_json(HTTPStatus.CREATED, {"harness": h})
        return True

    if path == "/api/tokens":
        if not handler._require_admin(ident):
            return True
        body = handler._read_json()
        is_tok_admin = _parse_bool(body["admin"], "admin") if "admin" in body else False
        is_tok_human = _parse_bool(body["human"], "human") if "human" in body else False
        is_tok_advisor = _parse_bool(body["advisor"], "advisor") if "advisor" in body else False
        if is_tok_human and not handler._require_human(ident, "Minting a human approver token"):
            return True
        app_roles = body.get("approver_roles")
        if app_roles is not None and not isinstance(app_roles, (str, list)):
            raise BoardError("approver_roles must be a list or comma-separated string.", 400)
        try:
            res = issue_token(
                roles=body.get("roles") or "general",
                harness=str(body.get("harness") or "generic"),
                label=str(body.get("label") or ""),
                admin=is_tok_admin,
                path=handler.server.tokens_path,
                human=is_tok_human,
                advisor=is_tok_advisor,
                approver_roles=app_roles,
                bound_worker_id=body.get("bound_worker_id"),
            )
        except ValueError as exc:
            raise BoardError(str(exc), 400) from exc
        rec = res.get("record") or {}
        record_audit_event(
            handler.server.store, action="token.issued", actor=actor, target=str(rec.get("prefix") or res.get("prefix") or ""), client_ip=cip,
            detail={"label": rec.get("label", res.get("label", "")), "harness": rec.get("harness", res.get("harness", "")),
                    "brand": rec.get("brand", ""), "bound_worker_id": rec.get("bound_worker_id"),
                    "roles": rec.get("roles", res.get("roles", [])), "admin": bool(rec.get("admin", res.get("admin"))),
                    "human": bool(rec.get("human", res.get("human"))), "advisor": bool(rec.get("advisor", res.get("advisor"))),
                    "approver_roles": rec.get("approver_roles")},
        )
        handler._send_json(HTTPStatus.CREATED, res)
        return True

    if path == "/api/schedules":
        if not handler._require_admin(ident):
            return True
        from board import installs as installs_mod
        body = handler._read_json()
        installs_mod.reject_install_request_in_payload(body, "schedules")
        prio = _parse_int(body["priority"], "priority") if "priority" in body else 1
        skip_open = _parse_bool(body["skip_if_open"], "skip_if_open") if "skip_if_open" in body else True
        enabled = _parse_bool(body["enabled"], "enabled") if "enabled" in body else True
        extra_sched: Dict[str, Any] = {}
        if "model_tier" in body:
            extra_sched["model_tier"] = str(body.get("model_tier") or "")
        if "thinking_level" in body:
            extra_sched["thinking_level"] = str(body.get("thinking_level") or "")
        if "workspace" in body:
            extra_sched["workspace"] = str(body.get("workspace") or "")
        sched = handler.server.schedules.create_schedule(
            name=str(body.get("name") or ""),
            cadence=str(body.get("cadence") or ""),
            title_template=str(body.get("title_template") or ""),
            body_template=str(body.get("body_template") or ""),
            role=str(body.get("role") or "general"),
            tier=str(body.get("tier") or "notify"),
            priority=prio,
            assigned_harness=str(body.get("assigned_harness") or ""),
            assigned_worker=str(body.get("assigned_worker") or ""),
            repo=str(body.get("repo") or ""),
            acceptance=str(body.get("acceptance") or ""),
            skip_if_open=skip_open,
            enabled=enabled,
            created_by=author,
            **extra_sched,
        )
        handler._send_json(HTTPStatus.CREATED, {"schedule": sched})
        return True

    if path.startswith("/api/schedules/") and path.endswith("/run") and len(parts) == 4:
        if not handler._require_admin(ident):
            return True
        res = handler.server.schedules.run_schedule_now(unquote(parts[2]), author=author, force=True)
        handler._send_json(HTTPStatus.OK, res)
        return True

    if path == "/api/invites":
        if not handler._require_admin(ident) or not handler._require_human(ident, "Creating an approver link"):
            return True
        body = handler._read_json()
        is_inv_admin = _parse_bool(body["admin"], "admin") if "admin" in body else True
        try:
            hours = float(body.get("hours", 24))
        except (TypeError, ValueError) as exc:
            raise BoardError("'hours' must be a number.", 400) from exc
        app_roles_inv = body.get("approver_roles")
        if app_roles_inv is not None and not isinstance(app_roles_inv, (str, list)):
            raise BoardError("approver_roles must be a list or comma-separated string.", 400)
        res = create_invite(
            roles=body.get("roles") or "*",
            label=str(body.get("label") or ""),
            admin=is_inv_admin,
            ttl_sec=int(hours * 3600),
            created_by=str(ident.get("label") or ident.get("prefix") or ""),
            path=handler.server.tokens_path,
            approver_roles=app_roles_inv,
        )
        res["url"] = f"{handler._base_url()}/#invite={res['code']}"
        inv_rec = res.get("record") or {}
        record_audit_event(
            handler.server.store, action="invite.created", actor=actor, target=str(inv_rec.get("id") or res.get("id") or ""), client_ip=cip,
            detail={"label": inv_rec.get("label", res.get("label", "")), "roles": inv_rec.get("roles", res.get("roles", [])),
                    "admin": bool(inv_rec.get("admin", res.get("admin"))), "expires_at": inv_rec.get("expires_at", res.get("expires_at")),
                    "approver_roles": inv_rec.get("approver_roles")},
        )
        handler._send_json(HTTPStatus.CREATED, res)
        return True

    if path == "/api/worker-profiles":
        if not handler._require_admin(ident):
            return True
        body = handler._read_json()
        if not _require_owner_for_admin_policy(handler, ident, body):
            return True
        wid = str(body.get("worker_id") or body.get("id") or "").strip()
        profile = handler.server.store.upsert_worker_profile(
            wid, is_human=is_human(ident), actor=actor, **profiles_mod.parse_profile_payload(body)
        )
        record_audit_event(
            handler.server.store, action="worker_profile.upserted", actor=actor,
            target=profile["worker_id"], client_ip=cip,
            detail={"size": profile["size"], "cost_model": profile["cost_model"],
                    "denied_capabilities": profile["denied_capabilities"],
                    "locked_by_human": profile["locked_by_human"]},
        )
        handler._send_json(HTTPStatus.CREATED, {"profile": profile})
        return True

    if len(parts) == 4 and parts[:2] == ["api", "invites"] and parts[3] == "revoke":
        if not handler._require_admin(ident) or not handler._require_human(ident, "Cancelling an approver link"):
            return True
        inv_id = unquote(parts[2])
        if not revoke_invite(inv_id, path=handler.server.tokens_path):
            raise BoardError(f"No pending approver link '{inv_id}'.", 404)
        record_audit_event(handler.server.store, action="invite.revoked", actor=actor, target=inv_id, client_ip=cip)
        handler._send_json(HTTPStatus.OK, {"revoked": True, "id": inv_id})
        return True

    return False


def _handle_patch(handler: Any, path: str, parts: List[str], ident: Dict[str, Any], actor: str, cip: str) -> bool:
    from board.server import _parse_bool, _parse_int

    if path.startswith("/api/schedules/") and len(parts) == 3:
        if not handler._require_admin(ident):
            return True
        from board import installs as installs_mod
        sid = unquote(parts[2])
        body = handler._read_json()
        installs_mod.reject_install_request_in_payload(body, "schedules")
        fields_s: Dict[str, Any] = {}
        for key in (
            "name", "cadence", "role", "tier", "title_template", "body_template",
            "acceptance", "repo", "workspace", "assigned_harness", "assigned_worker",
            "model_tier", "thinking_level",
        ):
            if key in body:
                fields_s[key] = body[key]
        if "priority" in body and body["priority"] not in (None, ""):
            fields_s["priority"] = _parse_int(body["priority"], "priority")
        if "skip_if_open" in body:
            fields_s["skip_if_open"] = _parse_bool(body["skip_if_open"], "skip_if_open")
        if "enabled" in body:
            fields_s["enabled"] = _parse_bool(body["enabled"], "enabled")
        sched = handler.server.schedules.update_schedule(sid, **fields_s)
        handler._send_json(HTTPStatus.OK, {"ok": True, "schedule": sched})
        return True

    if path.startswith("/api/lanes/") and len(parts) == 3:
        if not handler._require_admin(ident):
            return True
        lane_name = unquote(parts[2])
        body = handler._read_json()
        fields: Dict[str, Any] = {
            k: body[k] for k in ("display_name", "description", "aliases", "alias_transforms", "color", "default_tier", "default_prompt", "workspace") if k in body
        }
        fields.update(_lane_int_fields(body, is_create=False))
        lane = handler.server.store.update_lane(lane_name, **fields)
        handler._send_json(HTTPStatus.OK, {"ok": True, "lane": lane})
        return True

    if path.startswith("/api/harnesses/") and len(parts) == 3:
        if not handler._require_admin(ident):
            return True
        hid = unquote(parts[2])
        body = handler._read_json()
        fields = {k: body[k] for k in ("name", "agent_type", "adapter", "default_cmd", "description") if k in body}
        if "default_env" in body:
            fields["default_env"] = _parse_default_env(body["default_env"])
        harness_obj = handler.server.store.update_harness(hid, **fields)
        handler._send_json(HTTPStatus.OK, {"ok": True, "harness": harness_obj})
        return True

    if path.startswith("/api/tokens/") and len(parts) == 3:
        if not handler._require_admin(ident):
            return True
        prefix = unquote(parts[2])
        body = handler._read_json()
        roles_val: Any = None
        if "roles" in body:
            raw_roles = body["roles"]
            if isinstance(raw_roles, str):
                if not [r.strip() for r in raw_roles.split(",") if r.strip()]:
                    raise BoardError("roles must be a non-empty string or list.", 400)
                roles_val = raw_roles
            elif isinstance(raw_roles, list):
                clean_roles = [str(r).strip() for r in raw_roles if str(r).strip()]
                if not clean_roles:
                    raise BoardError("roles must be a non-empty string or list.", 400)
                roles_val = clean_roles
            else:
                raise BoardError("roles must be a non-empty string or list.", 400)
        admin_val = _parse_bool(body["admin"], "admin") if "admin" in body else None
        human_val = _parse_bool(body["human"], "human") if "human" in body else None
        has_app_roles = "approver_roles" in body
        app_roles_val: Any = None
        if has_app_roles:
            raw_ar = body["approver_roles"]
            if raw_ar is not None and not isinstance(raw_ar, (str, list)):
                raise BoardError("approver_roles must be a list or comma-separated string.", 400)
            app_roles_val = "" if raw_ar is None else raw_ar
        if human_val is not None and not handler._require_human(ident, "Changing a token's human approver flag"):
            return True
        if has_app_roles and human_val is None:
            target_rec = get_token_by_prefix(prefix, handler.server.tokens_path)
            if target_rec is None:
                matches = [t for t in list_tokens(handler.server.tokens_path) if str(t.get("prefix", "")).startswith(prefix)]
                target_rec = matches[0] if len(matches) == 1 else None
            if target_rec and target_rec.get("human") and not handler._require_human(ident, "Changing a token's approver lanes"):
                return True
        label_val = str(body["label"]) if "label" in body else None
        harness_val = str(body["harness"]) if "harness" in body else None
        bound_val = ("" if body["bound_worker_id"] is None else str(body["bound_worker_id"])) if "bound_worker_id" in body else None
        try:
            updated = update_token(
                prefix,
                roles=roles_val,
                admin=admin_val,
                label=label_val,
                harness=harness_val,
                path=handler.server.tokens_path,
                human=human_val,
                approver_roles=app_roles_val,
                bound_worker_id=bound_val,
            )
        except ValueError as exc:
            raise BoardError(str(exc), 400)
        if updated is None:
            raise BoardError(f"Token '{prefix}' not found.", 404)
        record_audit_event(
            handler.server.store, action="token.updated", actor=actor, target=str(updated.get("prefix") or prefix), client_ip=cip,
            detail={"roles": updated.get("roles", []), "admin": bool(updated.get("admin")), "human": bool(updated.get("human")),
                    "approver_roles": updated.get("approver_roles"), "label": updated.get("label", ""),
                    "harness": updated.get("harness", ""), "brand": updated.get("brand", ""),
                    "bound_worker_id": updated.get("bound_worker_id")},
        )
        handler._send_json(HTTPStatus.OK, {"ok": True, "token": updated})
        return True

    prof_wid = unquote(parts[2]) if (len(parts) == 3 and parts[:2] == ["api", "worker-profiles"]) else (
        unquote(parts[2]) if (len(parts) == 4 and parts[:2] == ["api", "workers"] and parts[3] == "profile") else ""
    )
    if prof_wid:
        if not handler._require_admin(ident):
            return True
        body = handler._read_json()
        if not _require_owner_for_admin_policy(handler, ident, body):
            return True
        profile = handler.server.store.upsert_worker_profile(
            prof_wid, is_human=is_human(ident), actor=actor, **profiles_mod.parse_profile_payload(body)
        )
        record_audit_event(
            handler.server.store, action="worker_profile.updated", actor=actor,
            target=profile["worker_id"], client_ip=cip,
            detail={"size": profile["size"], "cost_model": profile["cost_model"],
                    "denied_capabilities": profile["denied_capabilities"],
                    "locked_by_human": profile["locked_by_human"]},
        )
        handler._send_json(HTTPStatus.OK, {"ok": True, "profile": profile})
        return True

    return False


def _handle_delete(handler: Any, path: str, parts: List[str], ident: Dict[str, Any], actor: str, cip: str) -> bool:
    prof_wid = unquote(parts[2]) if (len(parts) == 3 and parts[:2] == ["api", "worker-profiles"]) else (
        unquote(parts[2]) if (len(parts) == 4 and parts[:2] == ["api", "workers"] and parts[3] == "profile") else ""
    )
    if prof_wid:
        if not handler._require_admin(ident):
            return True
        existing_prof = handler.server.store.get_worker_profile(prof_wid)
        if not _require_owner_for_admin_policy(handler, ident, None, existing_profile=existing_prof):
            return True
        res = handler.server.store.delete_worker_profile(prof_wid, is_human=is_human(ident))
        record_audit_event(
            handler.server.store, action="worker_profile.deleted", actor=actor, target=prof_wid, client_ip=cip
        )
        handler._send_json(HTTPStatus.OK, res)
        return True
    if len(parts) != 3:
        return False
    item_id = unquote(parts[2])

    if path.startswith("/api/tokens/"):
        if not handler._require_admin(ident):
            return True
        n = revoke_token(item_id, handler.server.tokens_path)
        if n:
            handler.server.store.revoke_oauth_by_parent_prefix(item_id)
            record_audit_event(
                handler.server.store, action="token.revoked", actor=actor, target=item_id, client_ip=cip, detail={"revoked": n}
            )
        handler._send_json(HTTPStatus.OK, {"ok": True, "revoked": n})
        return True

    if path.startswith("/api/invites/"):
        if not handler._require_admin(ident) or not handler._require_human(ident, "Cancelling an approver link"):
            return True
        if not revoke_invite(item_id, path=handler.server.tokens_path):
            raise BoardError(f"No pending approver link '{item_id}'.", 404)
        record_audit_event(handler.server.store, action="invite.revoked", actor=actor, target=item_id, client_ip=cip)
        handler._send_json(HTTPStatus.OK, {"revoked": True, "id": item_id})
        return True

    for prefix_path, fn in (
        ("/api/lanes/", handler.server.store.delete_lane),
        ("/api/harnesses/", handler.server.store.delete_harness),
        ("/api/schedules/", handler.server.schedules.delete_schedule),
    ):
        if path.startswith(prefix_path):
            if not handler._require_admin(ident):
                return True
            handler._send_json(HTTPStatus.OK, fn(item_id))
            return True

    return False


def handle_admin_route(
    handler: Any,
    method: str,
    path: str,
    qs: Dict[str, List[str]],
    ident: Dict[str, Any],
) -> bool:
    """Handle /api/audit, /api/schedules*, /api/lanes*, /api/harnesses*, /api/tokens*, /api/invites*, /api/worker-profiles*.

    Returns True if handled, False otherwise.
    """
    if path in ("/api/invites/claim", "/api/invites/redeem"):
        return False

    parts = path.strip("/").split("/")
    actor = str(ident.get("label") or ident.get("prefix") or ident.get("harness") or "admin")
    author = str(ident.get("label") or ident.get("harness") or "agent")
    cip = _client_ip(handler)

    if method == "GET":
        return _handle_get(handler, path, qs, ident)
    if method == "POST":
        return _handle_post(handler, path, parts, ident, actor, author, cip)
    if method == "PATCH":
        return _handle_patch(handler, path, parts, ident, actor, cip)
    if method == "DELETE":
        return _handle_delete(handler, path, parts, ident, actor, cip)
    return False
