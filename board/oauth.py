#!/usr/bin/env python3
"""board/oauth.py — OAuth 2.1 Authorization Code + PKCE + DCR bridge (stdlib only)."""

from __future__ import annotations

import base64
import hashlib
import html
import secrets
import time
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple
from urllib.parse import urlencode, urlparse

from board.auth_guards import validate_oauth_redirect_uri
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


def register_oauth_client(
    body: Dict[str, Any],
    store: Optional[BoardStore] = None,
    *,
    allowed_redirect_hosts: Optional[Iterable[str] | str] = None,
) -> Dict[str, Any]:
    raw_redirects = body.get("redirect_uris")
    if not isinstance(raw_redirects, list):
        raise BoardError("redirect_uris must be a non-empty list of allowed URIs.", 400)
    redirects = [str(u).strip() for u in raw_redirects if str(u).strip()]
    if not redirects:
        raise BoardError("redirect_uris must be a non-empty list of allowed URIs.", 400)
    for uri in redirects:
        validate_oauth_redirect_uri(uri, allowed_hosts=allowed_redirect_hosts)
    client_id = "ab_cli_" + secrets.token_hex(12)
    client_name = str(body.get("client_name") or "MCP Client")[:120]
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
    redir_host = (urlparse(params.get("redirect_uri", "")).hostname or "").strip()
    redir_html = (
        f'<p style="color:#f8fafc">Redirect destination: <strong>{html.escape(redir_host)}</strong></p>'
        if redir_host
        else ""
    )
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
<p>Paste an issued scoped non-admin board token (<code>abt_...</code>) to grant this MCP client access under that token's exact role and permissions.</p>
{redir_html}{err_html}
<form method="POST" action="/oauth/authorize">{hidden}
<label for="token">Board Lane Token</label>
<input id="token" name="board_token" type="password" placeholder="abt_..." required autofocus>
<button type="submit">Approve &amp; Connect</button>
</form></div></body></html>"""


def _is_valid_redirect_uri(
    redirect_uri: str,
    client_id: str = "",
    store: Optional[BoardStore] = None,
    *,
    allowed_hosts: Optional[Iterable[str] | str] = None,
) -> bool:
    try:
        validate_oauth_redirect_uri(redirect_uri, allowed_hosts=allowed_hosts)
    except BoardError:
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
    *,
    allowed_redirect_hosts: Optional[Iterable[str] | str] = None,
) -> Tuple[int, str, Optional[str]]:
    """Returns (http_status, body_or_redirect_url, content_type_if_html)."""
    identity = resolve_token(form.get("board_token"), tokens_path)
    if not identity:
        return 401, render_consent_html(form, "Invalid board token. Check your abt_... secret and try again."), "text/html; charset=utf-8"
    if identity.get("admin"):
        return (
            403,
            render_consent_html(
                form,
                "Admin tokens cannot be used to authorize OAuth clients (S11). Use a scoped non-admin token.",
            ),
            "text/html; charset=utf-8",
        )

    redirect_uri = form.get("redirect_uri", "")
    client_id = form.get("client_id", "")
    if not _is_valid_redirect_uri(redirect_uri, client_id=client_id, store=store, allowed_hosts=allowed_redirect_hosts):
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


# Aliases for callers referencing high-level OAuth handler names
render_authorize_page = render_consent_html
approve_authorize_request = handle_oauth_authorize_post
exchange_oauth_token = handle_oauth_token_post
