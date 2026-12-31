#!/usr/bin/env python3
"""board/auth_guards.py — S11 enrollment, token binding, OAuth allowlist & mutation guards (stdlib only)."""

from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

HARNESS_BRAND_MAP: Dict[str, str] = {
    "claude": "anthropic",
    "claude-gui": "anthropic",
    "claude-duet": "anthropic",
    "agy": "google",
    "agy-headless": "google",
    "agy-ide": "google",
    "gemini-cli": "google",
    "codex": "openai",
    "codex-web": "openai",
    "grok": "xai",
    "grokbot": "xai",
    "muse": "meta",
    "copilot-ide": "github",
    "copilot-cloud": "github",
    "devin": "cognition",
    "cursor": "cursor",
    "windsurf": "windsurf",
    "cline": "cline",
    "aider": "aider",
    "opencode": "opencode",
    "hermes": "hermes",
    "openclaw": "openclaw",
    "dot": "dot",
    "instinct": "instinct",
    "t3-code": "t3-code",
}

DEFAULT_OAUTH_REDIRECT_HOSTS: frozenset[str] = frozenset({
    "localhost",
    "127.0.0.1",
    "::1",
    "claude.ai",
    "claude.com",
    "console.anthropic.com",
    "chatgpt.com",
    "chat.openai.com",
    "platform.openai.com",
    "gemini.google.com",
    "aistudio.google.com",
    "github.com",
    "vscode.dev",
    "cursor.sh",
})

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
_CTRL_OR_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")

_MCP_BINDING_ACTIONS: Dict[str, str] = {
    "board_review": "review",
    "board_handoff": "handoff",
    "board_complete": "complete",
    "board_block": "block",
    "board_reroute": "reroute",
    "board_dead_end": "dead-end",
    "board_task_heartbeat": "heartbeat",
}


def harness_brand(harness: str) -> str:
    """Return the server-side brand string for a harness id."""
    low = str(harness or "").strip().lower()
    if not low:
        return "generic"
    return HARNESS_BRAND_MAP.get(low, low)


def effective_harness(identity: Optional[Dict[str, Any]], requested: Optional[str] = None) -> str:
    """Enforce server-recorded harness for non-admin scoped tokens (S11)."""
    tok_h = str((identity or {}).get("harness") or "").strip()
    is_admin = bool((identity or {}).get("admin"))
    if not is_admin and tok_h.lower() not in ("", "generic", "cli", "web-ui"):
        return tok_h
    return str(requested or tok_h or "generic").strip() or "generic"


def normalize_bound_worker_id(raw: Any) -> Optional[str]:
    """Validate and normalize a token's ``bound_worker_id``."""
    if raw is None:
        return None
    val = str(raw).strip()
    if not val:
        return None
    if len(val) > 128:
        raise ValueError("bound_worker_id must be <= 128 characters.")
    if _CTRL_OR_WS_RE.search(val):
        raise ValueError("bound_worker_id must not contain whitespace or control characters.")
    return val


def get_bound_worker_id(identity: Optional[Dict[str, Any]]) -> Optional[str]:
    """Return the bound worker id carried on an identity dict, or None if unbound."""
    if not identity:
        return None
    val = str(identity.get("bound_worker_id") or "").strip()
    return val or None


def token_matches_worker(
    tok_rec: Dict[str, Any], worker_id: str, extra_names: Iterable[str] = ()
) -> bool:
    """Match a token record to a worker, preferring ``bound_worker_id`` over legacy ``label``."""
    wid_low = str(worker_id or "").strip().lower()
    if not wid_low:
        return False
    bound = str(tok_rec.get("bound_worker_id") or "").strip().lower()
    if bound:
        return bound == wid_low
    names = {wid_low} | {str(n).strip().lower() for n in extra_names if str(n or "").strip()}
    return str(tok_rec.get("label") or "").strip().lower() in names


def assert_bound_worker_id(
    identity: Optional[Dict[str, Any]],
    worker_id: Optional[str] = None,
    *,
    default: str = "",
) -> str:
    """Enforce that a bound token cannot assert a mismatched ``worker_id`` (HTTP 403)."""
    from board.store import BoardError

    bound = get_bound_worker_id(identity)
    req = str(worker_id or "").strip()
    if bound:
        if req and req.lower() != bound.lower():
            raise BoardError(f"Token is bound to worker '{bound}'; cannot act as '{req}'.", 403)
        return bound
    return req or default


def check_task_mutation_binding(
    identity: Optional[Dict[str, Any]],
    task: Dict[str, Any],
    action: str,
    body: Optional[Dict[str, Any]] = None,
) -> None:
    """Reject bound-token mutations against tasks claimed by a different worker (HTTP 403)."""
    from board.store import BoardError

    bound = get_bound_worker_id(identity)
    if not bound:
        return
    if body and body.get("worker_id") not in (None, ""):
        assert_bound_worker_id(identity, str(body.get("worker_id")))
    if action not in ("heartbeat", "handoff", "complete", "block", "dead-end", "review", "reroute"):
        return
    status = str(task.get("status") or "")
    tw = str(task.get("worker_id") or "").strip()
    rw = str(task.get("reviewer_worker") or "").strip()
    b_low = bound.lower()
    if action == "review":
        if rw and rw.lower() != b_low:
            raise BoardError(f"Token bound to worker '{bound}' cannot review card assigned to '{rw}'.", 403)
    elif action == "heartbeat":
        if status == "running" and tw and tw.lower() != b_low:
            raise BoardError(f"Token bound to worker '{bound}' cannot heartbeat card claimed by '{tw}'.", 403)
        if status == "review" and rw and rw.lower() != b_low:
            raise BoardError(f"Token bound to worker '{bound}' cannot heartbeat review claimed by '{rw}'.", 403)
    else:
        if status == "running" and tw and tw.lower() != b_low:
            raise BoardError(f"Token bound to worker '{bound}' cannot mutate card claimed by '{tw}'.", 403)


def check_mcp_binding(identity: Dict[str, Any], tool_name: str, args: Dict[str, Any], store: Any) -> None:
    """Enforce ``bound_worker_id`` for MCP tool calls."""
    bound = get_bound_worker_id(identity)
    if not bound:
        return
    if args.get("worker_id") not in (None, ""):
        assert_bound_worker_id(identity, str(args.get("worker_id")))
    action = _MCP_BINDING_ACTIONS.get(tool_name)
    if action and args.get("task_id"):
        detail = store.get_task_detail(str(args["task_id"]))
        check_task_mutation_binding(identity, detail["task"], action, args)


def _split_items(raw: Any) -> List[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        return [item.strip() for item in raw.split(",") if item.strip()]
    return [str(item).strip() for item in raw if str(item).strip()]


def parse_allowed_lanes(raw: Optional[Iterable[str] | str]) -> Optional[set[str]]:
    """Parse an enrollment lane allowlist, always stripping wildcard ``*``."""
    if raw is None:
        return None
    if isinstance(raw, str) and not raw.strip():
        return None
    out = {s.lower() for s in _split_items(raw) if s.lower() != "*"}
    return out


def _read_store_lanes(store: Any) -> Dict[str, set[str]]:
    """Return ``{canon_name_lower: {canon_name_lower, alias_lower, ...}}`` from the DB."""
    if store is None:
        return {}
    conn = store._connect()
    try:
        rows = conn.execute("SELECT name, aliases_json FROM lanes").fetchall()
    except Exception:
        return {}
    finally:
        conn.close()
    mapping: Dict[str, set[str]] = {}
    for r in rows:
        name = str(r["name"] or "").strip().lower()
        if not name:
            continue
        names = {name}
        try:
            aliases = json.loads(r["aliases_json"] or "[]")
            if isinstance(aliases, list):
                names.update(str(a).strip().lower() for a in aliases if str(a).strip())
        except ValueError:
            pass
        mapping[name] = names
    return mapping


def get_enrollment_allowed_lanes(
    store: Any = None, explicit: Optional[Iterable[str] | str] = None
) -> set[str]:
    """Resolve the allowed lane set for S11 enrollment validation (never includes ``*``)."""
    source = explicit if explicit is not None else (os.environ.get("AGENT_BOARD_ENROLL_ALLOWED_LANES", "").strip() or None)
    parsed = parse_allowed_lanes(source)
    lane_map = _read_store_lanes(store)
    if parsed is not None:
        allowed = set(parsed)
        for names in lane_map.values():
            if allowed & names:
                allowed.update(names)
        allowed.discard("*")
        return allowed
    if lane_map:
        allowed = {"general"}
        for names in lane_map.values():
            allowed.update(names)
        allowed.discard("*")
        return allowed
    return {"general"}


def validate_enrollment_roles(
    roles: List[str] | str | None,
    fallbacks: List[str] | str | None,
    *,
    store: Any = None,
    allowed_lanes: Optional[Iterable[str] | str] = None,
) -> Tuple[List[str], List[str]]:
    """Refuse ``*`` and lanes outside the allowed enrollment list (S11)."""
    from board.store import BoardError

    role_list = _split_items(roles) or ["general"]
    fb_list = _split_items(fallbacks)
    if "*" in role_list or "*" in fb_list:
        raise BoardError("Wildcard '*' is not allowed in worker enrollment (S11).", 400)
    allowed = get_enrollment_allowed_lanes(store=store, explicit=allowed_lanes)
    for r in role_list + fb_list:
        if r.lower() not in allowed:
            raise BoardError(f"Lane '{r}' is not on the allowed enrollment lane list (S11).", 400)
    return role_list, fb_list


def worker_exists_case_insensitive(store: Any, worker_id: str) -> bool:
    """Return True if a worker with the same ID (case-insensitive) is already registered."""
    wid = str(worker_id or "").strip()
    if store is None or not wid:
        return False
    conn = store._connect()
    try:
        return conn.execute("SELECT 1 FROM workers WHERE lower(id)=lower(?) LIMIT 1", (wid,)).fetchone() is not None
    except Exception:
        return False
    finally:
        conn.close()


def get_oauth_allowed_redirect_hosts(explicit: Optional[Iterable[str] | str] = None) -> frozenset[str]:
    """Return the explicit lowercase OAuth redirect host allowlist (never includes ``*``)."""
    source = explicit if explicit is not None else (os.environ.get("AGENT_BOARD_OAUTH_REDIRECT_HOSTS", "").strip() or None)
    if source is None:
        return DEFAULT_OAUTH_REDIRECT_HOSTS
    hosts = {s.lower() for s in _split_items(source) if s.lower() != "*"}
    return frozenset(hosts)


def validate_oauth_redirect_uri(
    redirect_uri: str, *, allowed_hosts: Optional[Iterable[str] | str] = None
) -> str:
    """Validate an OAuth redirect URI against the S11 host allowlist and return its hostname."""
    from board.store import BoardError

    uri = str(redirect_uri or "").strip()
    if not uri or any(ch.isspace() for ch in uri):
        raise BoardError("Invalid OAuth redirect_uri.", 400)
    parsed = urlparse(uri)
    if parsed.fragment or "@" in (parsed.netloc or ""):
        raise BoardError("OAuth redirect_uri must not contain fragments or userinfo.", 400)
    scheme = parsed.scheme.lower()
    host = (parsed.hostname or "").strip().lower()
    if not scheme or not host:
        raise BoardError("Invalid OAuth redirect_uri: missing scheme or host.", 400)
    if host in _LOOPBACK_HOSTS:
        if scheme not in ("http", "https"):
            raise BoardError("Loopback OAuth redirect_uri must use http or https.", 400)
    elif scheme != "https":
        raise BoardError("Non-loopback OAuth redirect_uri must use https.", 400)
    allowed = get_oauth_allowed_redirect_hosts(allowed_hosts)
    if host not in allowed:
        raise BoardError(f"OAuth redirect host '{host}' is not on the allowed redirect host list (S11).", 400)
    return host


def check_tier_downgrade(old_tier: str, new_tier: str, *, is_human: bool) -> None:
    """Reject non-human task tier downgrades across the 5-tier lattice (silent < notify < pair < review < gate)."""
    from board.lead_policy import TIER_RANK
    from board.store import BoardError

    if is_human:
        return
    old_l = str(old_tier or "").strip().lower()
    new_l = str(new_tier or "").strip().lower()
    if old_l in TIER_RANK and new_l in TIER_RANK and TIER_RANK[new_l] < TIER_RANK[old_l]:
        raise BoardError(f"Non-human tokens cannot downgrade task tier from '{old_l}' to '{new_l}'.", 403)
