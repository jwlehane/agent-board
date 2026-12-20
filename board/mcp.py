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

import base64
import hashlib
import html
import json
import secrets
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlencode, urlparse

from board import __version__
from board.store import BoardError, BoardStore
from board.tokens import (
    authorized_for_role,
    authorized_to_read,
    get_token_by_prefix,
    is_advisor,
    reads_all_lanes,
    resolve_token,
    token_prefix_active,
    touch_token_usage,
)

MCP_PROTOCOL_VERSION = "2025-03-26"
CODE_TTL_SEC = 300
ACCESS_TTL_SEC = 86400
REFRESH_TTL_SEC = 90 * 86400

_PENDING_CODES: Dict[str, Dict[str, Any]] = {}
_OAUTH_TOKENS: Dict[str, Dict[str, Any]] = {}
_OAUTH_CLIENTS: Dict[str, Dict[str, Any]] = {}


def _hash_oauth(tok: str) -> str:
    return hashlib.sha256(tok.encode("utf-8")).hexdigest()


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def resolve_mcp_identity(
    auth_header: Optional[str],
    tokens_path: Path | str | None,
    store: Optional[BoardStore] = None,
) -> Optional[Dict[str, Any]]:
    """Resolve either a static `abt_*` token or an OAuth 2.1 access token."""
    if not auth_header:
        return None
    tok = auth_header.strip()
    if tok.lower().startswith("bearer "):
        tok = tok[7:].strip()
    if not tok:
        return None
    if tok.startswith("abo_"):
        rec: Optional[Dict[str, Any]] = None
        if store is not None:
            rec = store.lookup_oauth_access(_hash_oauth(tok))
        if rec is None:
            mem = _OAUTH_TOKENS.get(tok)
            if mem and mem["expires_at"] >= time.time():
                rec = {"identity": mem["identity"], "parent_prefix": mem["identity"].get("prefix", "")}
            elif mem:
                _OAUTH_TOKENS.pop(tok, None)
        if not rec:
            return None
        parent_prefix = rec.get("parent_prefix") or rec["identity"].get("prefix", "")
        if parent_prefix and tokens_path is not None:
            live_ident = get_token_by_prefix(parent_prefix, tokens_path)
            if live_ident is None:
                if store is not None:
                    store.revoke_oauth_by_parent_prefix(parent_prefix)
                _OAUTH_TOKENS.pop(tok, None)
                return None
            touch_token_usage(parent_prefix, tokens_path)
            return _as_agent_identity(live_ident, via="oauth")
        return _as_agent_identity(dict(rec["identity"]), via="oauth")
    return resolve_token(tok, tokens_path)


def _as_agent_identity(identity: Dict[str, Any], via: str) -> Dict[str, Any]:
    """Strip the human approver capability from an identity reached through an agent channel.

    OAuth access tokens are how hosted assistants (Claude, ChatGPT, Codex Web...) hold
    a board connection, and MCP is how every assistant talks to the board. Neither is
    a person, so neither may approve gate work, even when a human token authorised the
    connection in the first place.
    """
    out = dict(identity)
    out["human"] = False
    out["via"] = via
    return out


def oauth_protected_resource(base_url: str) -> Dict[str, Any]:
    base = base_url.rstrip("/")
    return {
        "resource": f"{base}/mcp",
        "authorization_servers": [base],
        "bearer_methods_supported": ["header"],
    }


def oauth_authorization_server(base_url: str) -> Dict[str, Any]:
    base = base_url.rstrip("/")
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none"],
    }


def register_oauth_client(body: Dict[str, Any], store: Optional[BoardStore] = None) -> Dict[str, Any]:
    client_id = "ab_cli_" + secrets.token_hex(12)
    client_name = str(body.get("client_name") or "MCP Client")[:120]
    redirects = [str(u) for u in (body.get("redirect_uris") or []) if str(u).strip()]
    if store is not None:
        store.save_oauth_client(client_id, client_name, redirects)
    rec = {
        "client_id": client_id,
        "client_name": client_name,
        "redirect_uris": redirects,
        "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
    }
    _OAUTH_CLIENTS[client_id] = rec
    return rec


def render_consent_html(params: Dict[str, str], error: str = "") -> str:
    err_html = f'<p style="color:#ef4444;font-weight:600">{html.escape(error)}</p>' if error else ""
    hidden = "".join(
        f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
        for k, v in params.items()
        if k in ("client_id", "redirect_uri", "state", "code_challenge", "code_challenge_method", "response_type")
    )
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Authorize Agent Board MCP</title>
<style>
body{{font-family:system-ui,sans-serif;background:#0b1120;color:#f8fafc;display:grid;place-items:center;min-height:100vh;margin:0;padding:1rem}}
.box{{max-width:440px;width:100%;background:#111827;border:1px solid #334155;border-radius:14px;padding:1.5rem}}
h1{{margin:0 0 .5rem;font-size:1.15rem}} p{{color:#94a3b8;font-size:.9rem;line-height:1.45}}
label{{display:block;font-size:.82rem;font-weight:600;margin:1rem 0 .35rem}}
input[type=password]{{width:100%;box-sizing:border-box;padding:.6rem;border-radius:8px;border:1px solid #334155;background:#0b1120;color:#f8fafc;font-family:monospace}}
button{{margin-top:1rem;width:100%;padding:.65rem;border:0;border-radius:8px;background:#38bdf8;color:#0b1120;font-weight:700;cursor:pointer}}
</style></head><body><div class="box">
<h1>Authorize Agent Board MCP</h1>
<p>Paste an issued scoped board token (<code>abt_...</code>) to grant this MCP client access under that token's exact role and permissions.</p>
{err_html}
<form method="POST" action="/oauth/authorize">{hidden}
<label for="token">Board Lane Token</label>
<input id="token" name="board_token" type="password" placeholder="abt_..." required autofocus>
<button type="submit">Approve &amp; Connect</button>
</form></div></body></html>"""


def _is_valid_redirect_uri(redirect_uri: str, client_id: str = "", store: Optional[BoardStore] = None) -> bool:
    if not redirect_uri or any(ch.isspace() for ch in redirect_uri):
        return False
    parsed = urlparse(redirect_uri)
    scheme = parsed.scheme.lower()
    if scheme == "https":
        valid_origin = bool(parsed.netloc)
    elif scheme == "http":
        valid_origin = parsed.hostname in ("localhost", "127.0.0.1", "::1")
    else:
        valid_origin = False
    if not valid_origin:
        return False
    if client_id:
        client_rec = store.get_oauth_client(client_id) if store is not None else None
        if client_rec is None:
            client_rec = _OAUTH_CLIENTS.get(client_id)
        if client_rec is not None:
            registered = client_rec.get("redirect_uris") or []
            if registered and redirect_uri not in registered:
                return False
    return True


def handle_oauth_authorize_post(
    form: Dict[str, str],
    tokens_path: Path | str | None,
    store: Optional[BoardStore] = None,
) -> Tuple[int, str, Optional[str]]:
    """Returns (http_status, body_or_redirect_url, content_type_if_html)."""
    identity = resolve_token(form.get("board_token"), tokens_path)
    if not identity:
        return 401, render_consent_html(form, "Invalid board token. Check your abt_... secret and try again."), "text/html; charset=utf-8"

    redirect_uri = form.get("redirect_uri", "")
    client_id = form.get("client_id", "")
    if not _is_valid_redirect_uri(redirect_uri, client_id=client_id, store=store):
        return 400, render_consent_html(form, "Invalid redirect_uri."), "text/html; charset=utf-8"

    code = "abc_" + secrets.token_hex(20)
    _PENDING_CODES[code] = {
        "identity": identity,
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "code_challenge": form.get("code_challenge", ""),
        "expires_at": time.time() + CODE_TTL_SEC,
    }
    qs = {"code": code}
    if form.get("state"):
        qs["state"] = form["state"]
    sep = "&" if "?" in redirect_uri else "?"
    return 302, f"{redirect_uri}{sep}{urlencode(qs)}", None


def handle_oauth_token_post(
    form: Dict[str, str],
    tokens_path: Path | str | None = None,
    store: Optional[BoardStore] = None,
) -> Tuple[int, Dict[str, Any]]:
    grant_type = form.get("grant_type") or "authorization_code"
    now = int(time.time())
    if grant_type == "refresh_token":
        if store is None:
            return 400, {"error": "invalid_grant", "error_description": "Refresh token store unavailable."}
        raw_refresh = form.get("refresh_token", "")
        if not raw_refresh.startswith("abr_"):
            return 400, {"error": "invalid_grant", "error_description": "Invalid refresh token."}
        old_hash = _hash_oauth(raw_refresh)
        existing = store.lookup_oauth_refresh(old_hash)
        if not existing:
            return 400, {"error": "invalid_grant", "error_description": "Refresh token invalid or expired."}
        parent_prefix = existing.get("parent_prefix") or existing["identity"].get("prefix", "")
        if parent_prefix and tokens_path is not None and not token_prefix_active(parent_prefix, tokens_path):
            store.revoke_oauth_by_parent_prefix(parent_prefix)
            return 400, {"error": "invalid_grant", "error_description": "Parent token has been revoked."}
        new_access = "abo_" + secrets.token_hex(24)
        new_refresh = "abr_" + secrets.token_hex(24)
        rotated = store.rotate_oauth_refresh(
            old_refresh_hash=old_hash,
            new_access_hash=_hash_oauth(new_access),
            new_refresh_hash=_hash_oauth(new_refresh),
            new_access_exp=now + ACCESS_TTL_SEC,
            new_refresh_exp=now + REFRESH_TTL_SEC,
            client_id=form.get("client_id", ""),
        )
        if not rotated:
            return 400, {"error": "invalid_grant", "error_description": "Refresh token invalid, expired, or client_id mismatch."}
        return 200, {
            "access_token": new_access,
            "refresh_token": new_refresh,
            "token_type": "Bearer",
            "expires_in": ACCESS_TTL_SEC,
        }

    if grant_type != "authorization_code":
        return 400, {"error": "unsupported_grant_type", "error_description": "Supported grants: authorization_code, refresh_token."}
    code = form.get("code", "")
    rec = _PENDING_CODES.pop(code, None)
    if not rec or rec["expires_at"] < time.time():
        return 400, {"error": "invalid_grant", "error_description": "Authorization code invalid or expired."}
    if form.get("client_id") and rec["client_id"] and form["client_id"] != rec["client_id"]:
        return 400, {"error": "invalid_grant", "error_description": "client_id mismatch."}
    if form.get("redirect_uri") and form["redirect_uri"] != rec["redirect_uri"]:
        return 400, {"error": "invalid_grant", "error_description": "redirect_uri mismatch."}
    if rec["code_challenge"]:
        verifier = form.get("code_verifier", "")
        if not verifier or _pkce_s256(verifier) != rec["code_challenge"]:
            return 400, {"error": "invalid_grant", "error_description": "PKCE verification failed."}

    access_token = "abo_" + secrets.token_hex(24)
    refresh_token = "abr_" + secrets.token_hex(24)
    if store is not None:
        store.save_oauth_session(
            access_hash=_hash_oauth(access_token),
            refresh_hash=_hash_oauth(refresh_token),
            client_id=rec["client_id"],
            parent_prefix=str(rec["identity"].get("prefix") or ""),
            identity=rec["identity"],
            access_expires_at=now + ACCESS_TTL_SEC,
            refresh_expires_at=now + REFRESH_TTL_SEC,
        )
    else:
        _OAUTH_TOKENS[access_token] = {
            "identity": rec["identity"],
            "expires_at": time.time() + ACCESS_TTL_SEC,
        }
    return 200, {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL_SEC,
    }


# Tools an advisor token may call: reads, plus commenting. Everything else is refused.
ADVISOR_TOOLS = frozenset({"board_list", "board_show", "board_today", "board_workers", "board_lanes", "board_comment"})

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
            "properties": {"visible": {"type": "integer", "default": 5, "minimum": 1, "maximum": 50}},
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
                    "enum": ["silent", "notify", "pair", "gate"],
                    "default": "notify",
                    "description": (
                        "silent/notify: the agent that does the work may finish it. pair: a different agent must "
                        "review it and agree it is done. gate: a person must approve it."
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
            },
            "required": ["title"],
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
                "default_tier": {"type": "string", "enum": ["silent", "notify", "pair", "gate"], "default": "notify"},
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
                "include_reviews": {"type": "boolean", "default": False},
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
                "kind": {"type": "string", "enum": ["dependency", "needs_input", "capability", "transient"], "default": "needs_input"},
                "reason": {"type": "string"},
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
                "tier": {"type": "string", "enum": ["silent", "notify", "pair", "gate"]},
                "acceptance": {"type": "string"},
                "repo": {"type": "string"},
                "agent_type": {"type": "string"},
                "assigned_worker": {"type": "string"},
                "depends_on": {"type": "array", "items": {"type": "string"}},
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
                "tier": {"type": "string", "enum": ["silent", "notify", "pair", "gate"], "default": "notify"},
                "priority": {"type": "integer", "minimum": 0, "maximum": 5, "default": 1},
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
]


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
    harness = identity.get("harness") or "mcp"
    is_admin = bool(identity.get("admin")) and not is_advisor(identity)
    allowed_roles = None if reads_all_lanes(identity) else list(identity.get("roles") or [])

    if is_advisor(identity) and name not in ADVISOR_TOOLS:
        raise BoardError(
            "Advisor tokens are read-only. They can read every lane and comment on cards, nothing else.",
            403,
        )

    if name == "board_today":
        visible = _mcp_int(args.get("visible"), 5, "visible")
        return store.today(allowed_roles=allowed_roles, visible=max(1, min(visible, 50)))

    if name == "board_list":
        req_role = args.get("role")
        if req_role:
            resolved_req = store.resolve_lane(str(req_role))
            if not (authorized_to_read(identity, str(req_role)) or authorized_to_read(identity, resolved_req)):
                raise BoardError(f"Token not authorized for role '{req_role}'.", 403)
        return store.list_tasks(
            status=args.get("status"),
            role=req_role,
            allowed_roles=allowed_roles,
            limit=_mcp_int(args.get("limit"), 50, "limit"),
            include_archived=bool(args.get("include_archived", False)),
        )

    if name == "board_show":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_to_read(identity, detail["task"]["role"]):
            raise BoardError("Token not authorized to view this task's role.", 403)
        return detail

    if name == "board_create":
        role = str(args.get("role") or identity.get("role") or "general")
        resolved_role = store.resolve_lane(role)
        if not (authorized_for_role(identity, role) or authorized_for_role(identity, resolved_role)):
            raise BoardError(f"Token not authorized to create tasks in role '{role}'.", 403)
        return store.create_task(
            title=str(args["title"]),
            body=str(args.get("body") or ""),
            role=role,
            tier=str(args.get("tier") or "notify"),
            priority=_mcp_int(args.get("priority"), 1, "priority"),
            acceptance=str(args.get("acceptance") or ""),
            created_by=author,
            assigned_harness=str(args.get("agent_type") or ""),
            assigned_worker=str(args.get("assigned_worker") or ""),
            reviewer_type=str(args.get("reviewer_type") or ""),
            depends_on=args.get("depends_on"),
        )

    if name == "board_assign":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_role(identity, detail["task"]["role"]):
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
            name=str(args.get("name") or ""),
            display_name=str(args.get("display_name") or ""),
            description=str(args.get("description") or ""),
            aliases=aliases if isinstance(aliases, (list, str)) else None,
            default_tier=str(args.get("default_tier") or "notify"),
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
        req_role = args.get("role")
        roles = [str(req_role)] if req_role else (["*"] if is_admin else list(identity.get("roles") or ["general"]))
        for r in roles:
            if r != "*":
                resolved_r = store.resolve_lane(r)
                if not (authorized_for_role(identity, r) or authorized_for_role(identity, resolved_r)):
                    raise BoardError(f"Token not authorized to claim role '{r}'.", 403)
        card = store.claim_next(
            roles=roles,
            harness=harness,
            worker_id=str(args.get("worker_id") or author),
            include_reviews=bool(args.get("include_reviews", False)),
            principal=str(identity.get("prefix") or ""),
        )
        return card or {"claimed": False, "message": "No ready tasks available for your role(s)."}

    if name == "board_review":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_role(identity, detail["task"]["role"]):
            raise BoardError("Token not authorized for this task's role.", 403)
        return store.review_task(
            str(args["task_id"]),
            reviewer=author,
            verdict=str(args.get("verdict") or ""),
            notes=str(args.get("notes") or ""),
            worker_id=str(args.get("worker_id") or author),
            harness=harness,
            principal=str(identity.get("prefix") or ""),
        )

    if name == "board_comment":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_to_read(identity, detail["task"]["role"]):
            raise BoardError("Token not authorized for this task's role.", 403)
        return store.add_comment(str(args["task_id"]), author=author, body=str(args["body"]))

    if name == "board_handoff":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_role(identity, detail["task"]["role"]):
            raise BoardError("Token not authorized for this task's role.", 403)
        return store.handoff_task(
            task_id=str(args["task_id"]),
            author=author,
            harness=harness,
            observation=str(args["observation"]),
            conclusion=str(args["conclusion"]),
            logic_chain=str(args.get("logic_chain") or ""),
            caveats=str(args.get("caveats") or ""),
            verification_method=str(args.get("verification_method") or ""),
            artifacts=str(args.get("artifacts") or ""),
            principal=str(identity.get("prefix") or ""),
        )

    if name == "board_complete":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_role(identity, detail["task"]["role"]):
            raise BoardError("Token not authorized for this task's role.", 403)
        return store.complete_task(
            task_id=str(args["task_id"]),
            author=author,
            evidence=str(args.get("evidence") or ""),
        )

    if name == "board_block":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_role(identity, detail["task"]["role"]):
            raise BoardError("Token not authorized for this task's role.", 403)
        return store.block_task(
            task_id=str(args["task_id"]),
            author=author,
            kind=str(args.get("kind") or "needs_input"),
            reason=str(args["reason"]),
        )

    if name == "board_archive":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_role(identity, detail["task"]["role"]):
            raise BoardError("Token not authorized for this task's role.", 403)
        return store.archive_task(
            task_id=str(args["task_id"]),
            author=author,
            reason=str(args.get("reason") or ""),
            is_admin=is_admin,
        )

    if name == "board_unarchive":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_role(identity, detail["task"]["role"]):
            raise BoardError("Token not authorized for this task's role.", 403)
        return store.unarchive_task(
            task_id=str(args["task_id"]),
            author=author,
            target_status=str(args.get("status") or "done"),
            note=str(args.get("note") or ""),
        )

    if name == "board_workers":
        return store.list_workers()

    if name == "board_update":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_role(identity, detail["task"]["role"]):
            raise BoardError("Token not authorized for this task's role.", 403)
        if "role" in args and args["role"] is not None:
            target_role = str(args["role"]).strip()
            resolved_target = store.resolve_lane(target_role)
            if not (authorized_for_role(identity, target_role) or authorized_for_role(identity, resolved_target)):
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
            assigned_harness=str(args["agent_type"]) if args.get("agent_type") is not None else None,
            assigned_worker=str(args["assigned_worker"]) if args.get("assigned_worker") is not None else None,
            depends_on=args.get("depends_on"),
            has_depends_on=("depends_on" in args),
            author=author,
            is_human=False,
        )

    if name == "board_dead_end":
        detail = store.get_task_detail(str(args["task_id"]))
        if not authorized_for_role(identity, detail["task"]["role"]):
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
