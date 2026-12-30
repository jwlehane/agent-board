#!/usr/bin/env python3
"""board/installs.py — S13 software install gate validation, canonical hash & ticket signing (stdlib only).

Implements server-side S13 validation, owner-only approval checks, domain-separated
canonical full-card hashing, target_worker pin immutability, bound_worker_id &
``supports_install_v1`` claim enforcement, agent proposal rate caps, and board-signed
short-TTL ``install_ticket`` minting (``sudo=true`` ``apt`` only).

Provenance:
- Assistant Involvement: Assisted by Google Antigravity
- Models: Gemini Neon (High) [planning], Gemini Helium (High) [execution]
- Date: 2026-12-30
- Ref: GBK-274df6c0
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urlparse

from board import profiles as profiles_mod

INSTALL_SCHEMA_VERSION = 1
INSTALL_HASH_DOMAIN = "agent-board:s13:v1\0"
INSTALL_TICKET_DOMAIN = "agent-board:s13-ticket:v1\0"
MAX_INSTALL_ITEMS = 5
APPROVAL_TTL_SEC = 7 * 86400
INSTALL_TICKET_TTL_SEC = 300
AGENT_MAX_OPEN_PER_ACTOR = 2
AGENT_MAX_PER_HOUR_BOARD = 3
DISTRO_SIGNED_CURRENT = "distro-signed-current"
VALID_INSTALL_SOURCES = frozenset({"apt", "pypi", "npm", "brew", "vendor_archive"})
VALID_RECEIPT_OUTCOMES = frozenset({"ok", "success", "install_failed", "install_security_failed"})
ALLOWED_TOP_KEYS = frozenset({"schema_version", "target_worker", "items"})
ALLOWED_ITEM_KEYS = frozenset({"source", "package", "version", "sudo", "why", "url", "artifact_sha256", "extract_binaries"})
DEFAULT_VENDOR_ALLOWLIST = frozenset({
    "github.com", "objects.githubusercontent.com", "releases.hashicorp.com",
    "nodejs.org", "go.dev", "dl.google.com", "astral.sh",
})
PROTECTED_BINARIES = frozenset({
    "git", "ssh", "sudo", "bash", "sh", "zsh", "python", "python3", "curl", "wget",
    "gh", "agy", "claude", "codex", "aider", "grok", "muse", "opencode",
    "agent-board", "agent-worker", "board", "systemctl",
})
_PROTECTED_PREFIXES = ("python", "agy", "agent-board")
_SHELL_EXTS = (".sh", ".bash", ".zsh", ".bat", ".ps1", ".cmd")

_PKG_REGEXES: Dict[str, re.Pattern[str]] = {
    "apt": re.compile(r"^[a-z0-9][a-z0-9+.-]{0,127}$", re.ASCII),
    "pypi": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", re.ASCII),
    "npm": re.compile(r"^(?:@[a-z0-9][a-z0-9._-]{0,63}/)?[a-z0-9][a-z0-9._-]{0,127}$", re.ASCII),
    "brew": re.compile(r"^[a-z0-9][a-z0-9@+._-]{0,127}$", re.ASCII),
    "vendor_archive": re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", re.ASCII),
}
_VER_REGEXES: Dict[str, re.Pattern[str]] = {
    "apt": re.compile(r"^[0-9][A-Za-z0-9.+:~-]{0,63}$", re.ASCII),
    "brew": re.compile(r"^[0-9][A-Za-z0-9._+-]{0,63}$", re.ASCII),
    "pypi": re.compile(r"^[0-9][A-Za-z0-9.!+-]{0,63}$", re.ASCII),
    "npm": re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?(?:\+[A-Za-z0-9.-]+)?$", re.ASCII),
    "vendor_archive": re.compile(r"^[vV]?[0-9][A-Za-z0-9._+-]{0,63}$", re.ASCII),
}
_BIN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", re.ASCII)
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$", re.ASCII)
_CTRL_OR_WS_RE = re.compile(r"[\s\x00-\x1f\x7f]")
_CTRL_BIDI_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200e\u200f\u202a-\u202e\u2066-\u2069]")
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_URL_QUERY_RE = re.compile(r"(https?://[^\s?#]+)\?[^\s#]*", re.IGNORECASE)


def _err(msg: str, status_code: int = 400) -> Exception:
    from board.store import BoardError
    return BoardError(msg, status_code)

def _row_get(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    try:
        return obj[key] if key in obj.keys() else default
    except (AttributeError, KeyError, IndexError):
        return default

def _compact_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)

def _is_ascii_clean(val: str) -> bool:
    return bool(val) and all(32 <= ord(ch) < 127 for ch in val)


def _is_disallowed_host(host: str) -> bool:
    h = (host or "").strip().lower().rstrip(".")
    if not h or h in ("localhost", "*") or h.endswith((".localhost", ".local", ".ts.net", ".internal")):
        return True
    try:
        ipaddress.ip_address(h)
        return True
    except ValueError:
        return False


def get_vendor_allowlist(explicit: Optional[Iterable[str] | str] = None) -> frozenset[str]:
    raw = explicit if explicit is not None else os.environ.get("AGENT_BOARD_VENDOR_ALLOWLIST", "").strip()
    if not raw:
        return DEFAULT_VENDOR_ALLOWLIST
    items = [s.strip() for s in (raw.split(",") if isinstance(raw, str) else raw) if str(s).strip()]
    out = set()
    for item in items:
        try:
            norm = item.encode("idna").decode("ascii").lower().rstrip(".")
        except UnicodeError:
            continue
        if not _is_disallowed_host(norm) and "*" not in norm:
            out.add(norm)
    return frozenset(out)


def strip_query_urls(text: str) -> str:
    """Strip query strings from URLs in persisted text (S9)."""
    return _URL_QUERY_RE.sub(r"\1", str(text or ""))


def _clean_why(raw: Any) -> str:
    if not isinstance(raw, str):
        raise _err("install_request item 'why' must be a single-line plain-text string (1..140 chars).", 400)
    s = _CTRL_BIDI_RE.sub("", raw).replace("\r", " ").replace("\n", " ").replace("\t", " ")
    s = re.sub(r"\s+", " ", _URL_RE.sub("", s)).strip()
    if not (1 <= len(s) <= 140):
        raise _err("install_request item 'why' must be 1..140 single-line plain-text characters (URLs stripped).", 400)
    return s


def _validate_vendor_url(raw_url: Any) -> str:
    if not isinstance(raw_url, str) or not raw_url.strip():
        raise _err("vendor_archive requires an allowlisted https:// URL.", 400)
    url = raw_url.strip()
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise _err("vendor_archive URL must not contain whitespace or control characters.", 400)
    if "?" in url or "#" in url:
        raise _err("vendor_archive URL must not contain query strings or fragments (S9/S13).", 400)
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise _err("vendor_archive URL must use https:// with a valid host.", 400)
    if parsed.query or parsed.fragment or "@" in parsed.netloc or parsed.username or parsed.password:
        raise _err("vendor_archive URL must not contain userinfo, query strings, or fragments.", 400)
    try:
        host = (parsed.hostname or "").encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError as exc:
        raise _err("vendor_archive URL has an invalid hostname.", 400) from exc
    if _is_disallowed_host(host) or host not in get_vendor_allowlist():
        raise _err(f"vendor_archive host '{host}' is not on the vendor allowlist (S13).", 400)
    low_path = (parsed.path or "").lower()
    if not low_path or low_path == "/" or low_path.endswith(_SHELL_EXTS):
        raise _err("vendor_archive URL must point to a pinned archive/binary, never a shell script (.sh).", 400)
    return url


def _validate_extract_binaries(raw_bins: Any) -> List[str]:
    if not isinstance(raw_bins, list) or not (1 <= len(raw_bins) <= 4):
        raise _err("vendor_archive requires 1..4 extract_binaries basenames.", 400)
    out: List[str] = []
    seen = set()
    for b in raw_bins:
        if not isinstance(b, str) or "/" in b or "\\" in b or ".." in b or not _BIN_RE.match(b):
            raise _err(f"Invalid extract_binaries entry '{b}'.", 400)
        low = b.lower()
        if low.endswith(_SHELL_EXTS):
            raise _err(f"extract_binaries entry '{b}' must not be a shell script.", 400)
        if low in PROTECTED_BINARIES or any(low.startswith(p) for p in _PROTECTED_PREFIXES):
            raise _err(f"extract_binaries entry '{b}' collides with a protected binary (S13).", 400)
        if low in seen:
            raise _err(f"Duplicate extract_binaries entry '{b}'.", 400)
        seen.add(low)
        out.append(b)
    return sorted(out)


def _validate_item(raw: Any, *, is_agent: bool) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        raise _err("Each install_request item must be a JSON object.", 400)
    extra = set(raw.keys()) - ALLOWED_ITEM_KEYS
    if extra:
        raise _err(f"Unknown install_request item field(s): {', '.join(sorted(extra))}.", 400)
    source = raw.get("source")
    if not isinstance(source, str) or source not in VALID_INSTALL_SOURCES:
        raise _err(f"Invalid install source '{source}'. Allowed: {', '.join(sorted(VALID_INSTALL_SOURCES))}.", 400)
    if is_agent and (source == "vendor_archive" or raw.get("url") not in (None, "")):
        raise _err("Agent-originated install_request cannot use vendor_archive or direct URLs (S13).", 400)
    pkg = raw.get("package")
    if not isinstance(pkg, str) or not _is_ascii_clean(pkg) or pkg.startswith("-") or "://" in pkg:
        raise _err(f"Invalid package name '{pkg}' for source '{source}'.", 400)
    if source == "brew" and "/" in pkg:
        raise _err("brew package must not contain '/' (third-party taps forbidden, S13).", 400)
    if not _PKG_REGEXES[source].match(pkg):
        raise _err(f"Package '{pkg}' does not match strict ASCII regex for '{source}'.", 400)
    ver = raw.get("version")
    if not isinstance(ver, str) or not _is_ascii_clean(ver) or ver.lower() in ("latest", "*", ""):
        raise _err(f"Exact version is required for '{source}' (no 'latest' or wildcards).", 400)
    if ver == DISTRO_SIGNED_CURRENT:
        if source not in ("apt", "brew"):
            raise _err(f"'{DISTRO_SIGNED_CURRENT}' is allowed only for 'apt' or 'brew', not '{source}'.", 400)
    elif not _VER_REGEXES[source].match(ver):
        raise _err(f"Invalid version '{ver}' for source '{source}'.", 400)
    sudo_raw = raw.get("sudo", False)
    if not isinstance(sudo_raw, bool):
        raise _err("install_request item 'sudo' must be a boolean.", 400)
    if sudo_raw and source != "apt":
        raise _err("sudo=true is valid only for source='apt' (S13).", 400)
    item: Dict[str, Any] = {"source": source, "package": pkg, "version": ver, "sudo": sudo_raw, "why": _clean_why(raw.get("why"))}
    if source == "vendor_archive":
        sha = raw.get("artifact_sha256")
        if not isinstance(sha, str) or not _SHA256_RE.match(sha.strip()):
            raise _err("vendor_archive requires a 64-hex artifact_sha256.", 400)
        item["url"] = _validate_vendor_url(raw.get("url"))
        item["artifact_sha256"] = sha.strip().lower()
        item["extract_binaries"] = _validate_extract_binaries(raw.get("extract_binaries"))
    else:
        for forbidden in ("url", "artifact_sha256", "extract_binaries"):
            if raw.get(forbidden) not in (None, "", []):
                raise _err(f"Field '{forbidden}' is only valid for source='vendor_archive'.", 400)
    return item


def validate_install_request(raw: Any, *, is_agent: bool = False) -> Dict[str, Any]:
    """Validate and canonicalize an S13 ``install_request`` payload."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise _err("install_request must be a valid JSON object.", 400) from exc
    if not isinstance(raw, dict):
        raise _err("install_request must be a JSON object.", 400)
    extra = set(raw.keys()) - ALLOWED_TOP_KEYS
    if extra:
        raise _err(f"Unknown install_request field(s): {', '.join(sorted(extra))}.", 400)
    ver = raw.get("schema_version")
    if type(ver) is not int or ver != INSTALL_SCHEMA_VERSION:
        raise _err(f"install_request.schema_version must be integer {INSTALL_SCHEMA_VERSION}.", 400)
    target = raw.get("target_worker")
    if not isinstance(target, str) or not (1 <= len(target.strip()) <= 128) or _CTRL_OR_WS_RE.search(target.strip()):
        raise _err("install_request.target_worker must be a valid worker id (1..128 chars, ASCII).", 400)
    target = target.strip()
    if not all(32 < ord(ch) < 127 for ch in target):
        raise _err("install_request.target_worker must be ASCII without whitespace.", 400)
    items = raw.get("items")
    if not isinstance(items, list) or not (1 <= len(items) <= MAX_INSTALL_ITEMS):
        raise _err(f"install_request.items must contain 1..{MAX_INSTALL_ITEMS} items.", 400)
    canonical_items = sorted((_validate_item(it, is_agent=is_agent) for it in items), key=_compact_json)
    return {"schema_version": INSTALL_SCHEMA_VERSION, "target_worker": target, "items": canonical_items}


def parse_install_request_json(raw_json: Any) -> Optional[Dict[str, Any]]:
    if not raw_json:
        return None
    if isinstance(raw_json, dict):
        return raw_json
    try:
        parsed = json.loads(str(raw_json))
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None

def _has_sudo_item(req: Dict[str, Any]) -> bool:
    return any(bool(it.get("sudo")) for it in (req.get("items") or []))

def is_owner_install_approver(ident: Optional[Dict[str, Any]], auth_header: Optional[str] = None) -> bool:
    """True only for cryptographic ``abt_*`` owner tokens with human=True AND admin=True."""
    if not isinstance(ident, dict) or ident.get("advisor") or ident.get("via"):
        return False
    if not str(ident.get("prefix") or "").startswith("abt_") or ident.get("human") is not True or ident.get("admin") is not True:
        return False
    app_roles = ident.get("approver_roles")
    if isinstance(app_roles, list) and app_roles and "*" not in app_roles:
        return False
    if auth_header is not None:
        tok = auth_header.strip()
        if tok.lower().startswith("bearer "):
            tok = tok[7:].strip()
        if not tok.startswith("abt_"):
            return False
    return True

def resolve_board_id(store: Any, explicit: str = "") -> str:
    val = (explicit or str(getattr(store, "board_id", "") or "")).strip()
    return val or ("brd_" + hashlib.sha256(str(getattr(store, "db_path", "agent-board")).encode("utf-8")).hexdigest()[:12])


def assert_install_profile_allowed_conn(conn: sqlite3.Connection, target_worker: str, install_req: Dict[str, Any]) -> None:
    prof = profiles_mod.get_worker_profile_conn(conn, target_worker) or profiles_mod.default_profile_dict(target_worker)
    if not prof["allow_installs"]:
        raise _err(f"Worker '{target_worker}' has allow_installs=0 (S13 default-deny).", 409)
    if _has_sudo_item(install_req) and not prof["allow_sudo_installs"]:
        raise _err(f"Worker '{target_worker}' has allow_sudo_installs=0 (S13 default-deny).", 409)


def enforce_agent_install_caps_conn(
    conn: sqlite3.Connection, *, actor_key: str, exclude_task_id: str = "", now: Optional[int] = None,
) -> None:
    now_ts = int(time.time()) if now is None else int(now)
    open_cnt = int(conn.execute(
        "SELECT COUNT(*) FROM tasks WHERE install_request_json IS NOT NULL AND install_requested_origin='agent' "
        "AND status NOT IN ('done','archived') AND COALESCE(install_approval_state,'') != 'declined' "
        "AND lower(COALESCE(install_requested_by,''))=lower(?) AND id != ?",
        (actor_key, exclude_task_id),
    ).fetchone()[0])
    if open_cnt >= AGENT_MAX_OPEN_PER_ACTOR:
        raise _err(f"Agent install proposal cap reached: max {AGENT_MAX_OPEN_PER_ACTOR} open per worker/token (S13).", 429)
    hr_cnt = int(conn.execute("SELECT COUNT(*) FROM events WHERE kind='install_requested_agent' AND created_at >= ?", (now_ts - 3600,)).fetchone()[0])
    if hr_cnt >= AGENT_MAX_PER_HOUR_BOARD:
        raise _err(f"Board-wide agent install proposal cap reached: max {AGENT_MAX_PER_HOUR_BOARD}/hr (S13).", 429)


def reject_install_request_in_payload(payload: Any, source_name: str) -> None:
    """Recursively reject install_request / install_request_json in disallowed spawners (HTTP 400)."""
    if isinstance(payload, dict):
        for k, v in payload.items():
            if k in ("install_request", "install_request_json") and v is not None:
                raise _err(f"install_request is not allowed in {source_name} (S13).", 400)
            reject_install_request_in_payload(v, source_name)
    elif isinstance(payload, list):
        for item in payload:
            reject_install_request_in_payload(item, source_name)


def compute_install_approval_hash(
    task_like: Any, *, board_id: str, approval_epoch: Optional[int] = None,
    install_request: Optional[Dict[str, Any]] = None,
) -> str:
    """Compute domain-separated canonical full-card SHA-256 hash (S13)."""
    req = install_request if install_request is not None else parse_install_request_json(_row_get(task_like, "install_request_json"))
    if not req:
        return ""
    epoch = int(_row_get(task_like, "install_approval_epoch", 0) or 0) if approval_epoch is None else int(approval_epoch)
    payload = {
        "board_id": str(board_id or ""), "task_id": str(_row_get(task_like, "id", "") or ""),
        "approval_epoch": epoch, "target_worker": str(req.get("target_worker") or ""),
        "role": str(_row_get(task_like, "role", "") or ""), "repo": str(_row_get(task_like, "repo", "") or ""),
        "branch_name": str(_row_get(task_like, "branch_name", "") or ""), "title": str(_row_get(task_like, "title", "") or ""),
        "body": str(_row_get(task_like, "body", "") or ""), "acceptance": str(_row_get(task_like, "acceptance", "") or ""),
        "items": sorted(list(req.get("items") or []), key=_compact_json),
    }
    return hashlib.sha256(INSTALL_HASH_DOMAIN.encode("utf-8") + _compact_json(payload).encode("utf-8")).hexdigest()


def has_unapproved_or_mismatched_install(task_like: Any, *, board_id: str, now: Optional[int] = None) -> bool:
    req = parse_install_request_json(_row_get(task_like, "install_request_json"))
    if not req:
        return False
    state = str(_row_get(task_like, "install_approval_state", "none") or "none")
    if state == "declined":
        return False
    approved_by, approved_at = _row_get(task_like, "install_approved_by"), _row_get(task_like, "install_approved_at")
    stored_hash = str(_row_get(task_like, "install_approval_hash", "") or "")
    if state != "approved" or not approved_by or not stored_hash or approved_at is None:
        return True
    now_ts = int(time.time()) if now is None else int(now)
    if (now_ts - int(approved_at)) > APPROVAL_TTL_SEC:
        return True
    return not hmac.compare_digest(compute_install_approval_hash(task_like, board_id=board_id, install_request=req), stored_hash)


def enrich_task_install_fields(task_dict: Dict[str, Any], *, board_id: str) -> None:
    req = parse_install_request_json(task_dict.get("install_request_json"))
    task_dict["install_request"] = req
    task_dict["install_needs_approval"] = bool(req) and has_unapproved_or_mismatched_install(task_dict, board_id=board_id)


def assert_install_pin_immutable(row: Any, assigned_worker: Optional[str]) -> None:
    req = parse_install_request_json(_row_get(row, "install_request_json"))
    if not req:
        return
    target, cand = str(req.get("target_worker") or "").strip(), str(assigned_worker or "").strip()
    if not cand or cand.lower() != target.lower():
        raise _err(f"Install card is permanently pinned to target_worker '{target}' (S13).", 409)


def invalidate_install_approval_conn(conn: sqlite3.Connection, task_id: str, *, reason: str = "", now: Optional[int] = None) -> bool:
    row = conn.execute("SELECT install_request_json, install_approval_state FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row or not row["install_request_json"]:
        return False
    now_ts = int(time.time()) if now is None else int(now)
    conn.execute(
        "UPDATE tasks SET install_approval_state='invalidated', install_approved_by=NULL, install_approved_at=NULL, "
        "install_approval_hash=NULL, install_consumed_run_id=NULL, "
        "install_approval_epoch=COALESCE(install_approval_epoch, 0) + 1, updated_at=? WHERE id=?",
        (now_ts, task_id),
    )
    conn.execute(
        "INSERT INTO events(task_id, run_id, kind, payload, created_at) VALUES (?, NULL, 'install_approval_invalidated', ?, ?)",
        (task_id, json.dumps({"reason": reason[:120], "prev_state": row["install_approval_state"]}), now_ts),
    )
    return True


def parse_supports_install_v1(body: Dict[str, Any], headers: Any = None) -> bool:
    if isinstance(body, dict):
        if body.get("supports_install_v1") in (True, 1, "1", "true"):
            return True
        caps = body.get("capabilities")
        if isinstance(caps, (list, tuple, set)) and any(str(c).strip().lower() in ("install-v1", "supports-install-v1", "supports_install_v1") for c in caps):
            return True
    return headers is not None and str(headers.get("X-Worker-Supports-Install-V1") or "").strip().lower() in ("1", "true", "yes")


def _actor_key_from_identity(ident: Dict[str, Any]) -> str:
    return str(ident.get("bound_worker_id") or ident.get("prefix") or ident.get("label") or ident.get("harness") or "agent").strip()[:128]


def extract_create_task_kwargs(body: Dict[str, Any], ident: Dict[str, Any]) -> Dict[str, Any]:
    from board.tokens import is_human
    kw = profiles_mod.extract_create_task_phase1_kwargs(body, ident)
    if body.get("install_request") is not None or body.get("install_request_json") is not None:
        kw["install_request"] = body.get("install_request") if body.get("install_request") is not None else body.get("install_request_json")
        kw["install_requested_by"] = _actor_key_from_identity(ident)
        kw["install_requested_origin"] = "human" if is_human(ident) else "agent"
    return kw

def extract_update_task_kwargs(body: Dict[str, Any], ident: Dict[str, Any]) -> Dict[str, Any]:
    from board.tokens import is_human
    kw = profiles_mod.extract_update_task_phase1_kwargs(body)
    if "install_request" in body or "install_request_json" in body:
        kw["has_install_request"] = True
        kw["install_request"] = body.get("install_request") if "install_request" in body else body.get("install_request_json")
        kw["install_requested_by"] = _actor_key_from_identity(ident)
        kw["install_requested_origin"] = "human" if is_human(ident) else "agent"
    return kw


def prepare_create_install_conn(
    conn: sqlite3.Connection, *, install_request: Any, assigned_worker: Optional[str],
    install_requested_by: str, install_requested_origin: str, now: int,
) -> Optional[Dict[str, Any]]:
    if install_request is None:
        return None
    origin = "human" if install_requested_origin == "human" else "agent"
    canon_req = validate_install_request(install_request, is_agent=(origin != "human"))
    target = canon_req["target_worker"]
    if assigned_worker and assigned_worker.strip().lower() != target.lower():
        raise _err(f"assigned_worker '{assigned_worker}' conflicts with install_request.target_worker '{target}'.", 409)
    assert_install_profile_allowed_conn(conn, target, canon_req)
    actor = (install_requested_by or "").strip() or origin
    if origin != "human":
        enforce_agent_install_caps_conn(conn, actor_key=actor, now=now)
    return {"request": canon_req, "json": _compact_json(canon_req), "target_worker": target, "by": actor, "origin": origin}


def apply_create_install_conn(conn: sqlite3.Connection, task_id: str, inst: Optional[Dict[str, Any]], now: int) -> None:
    if not inst:
        return
    conn.execute(
        "UPDATE tasks SET install_request_json=?, install_requested_by=?, install_requested_origin=?, "
        "install_approval_state='pending', install_approval_epoch=0 WHERE id=?",
        (inst["json"], inst["by"], inst["origin"], task_id),
    )
    if inst["origin"] != "human":
        conn.execute(
            "INSERT INTO events(task_id, run_id, kind, payload, created_at) VALUES (?, NULL, 'install_requested_agent', ?, ?)",
            (task_id, json.dumps({"by": inst["by"], "target_worker": inst["target_worker"]}), now),
        )


def compute_install_patch_conn(
    conn: sqlite3.Connection, row: sqlite3.Row, task_id: str, *, has_install_request: bool,
    install_request: Any, install_requested_by: str, install_requested_origin: str,
    assigned_worker: Optional[str], hashed_field_changed: bool, author: str, is_human: bool, now: int,
) -> Dict[str, Any]:
    """Compute S13 install state updates for ``update_task_conn`` (invalidation, caps, pin immutability)."""
    row_keys = set(row.keys())
    existing_json = str(row["install_request_json"] or "") if "install_request_json" in row_keys else ""
    st: Dict[str, Any] = {
        "json": existing_json, "by": str(row["install_requested_by"] or "") if "install_requested_by" in row_keys else "",
        "origin": str(row["install_requested_origin"] or "") if "install_requested_origin" in row_keys else "",
        "state": str(row["install_approval_state"] or "none") if "install_approval_state" in row_keys else "none",
        "approved_by": row["install_approved_by"] if "install_approved_by" in row_keys else None,
        "approved_at": row["install_approved_at"] if "install_approved_at" in row_keys else None,
        "hash": row["install_approval_hash"] if "install_approval_hash" in row_keys else None,
        "epoch": int(row["install_approval_epoch"] or 0) if "install_approval_epoch" in row_keys else 0,
        "consumed": row["install_consumed_run_id"] if "install_consumed_run_id" in row_keys else None,
        "target_worker": "", "changed": False, "agent_event": False, "changes": [], "sql_parts": [], "sql_vals": [],
    }
    if "install_request_json" not in row_keys:
        return st
    if has_install_request:
        if install_request is None:
            if existing_json:
                if not is_human:
                    raise _err("Non-human tokens cannot remove an existing install_request (S13).", 403)
                st.update({"json": "", "state": "none", "approved_by": None, "approved_at": None, "hash": None, "consumed": None, "epoch": st["epoch"] + 1, "changed": True})
                st["changes"].append("install_request cleared")
        else:
            eff_origin = "human" if (is_human or install_requested_origin == "human") else "agent"
            canon = validate_install_request(install_request, is_agent=(eff_origin != "human"))
            st["target_worker"] = canon["target_worker"]
            if existing_json:
                prev_target = str((parse_install_request_json(existing_json) or {}).get("target_worker") or "").strip()
                if prev_target and prev_target.lower() != st["target_worker"].lower():
                    raise _err(f"Install card is permanently pinned to target_worker '{prev_target}' (S13).", 409)
            assert_install_profile_allowed_conn(conn, st["target_worker"], canon)
            actor_key = (install_requested_by or author or eff_origin).strip()[:128]
            if eff_origin != "human":
                enforce_agent_install_caps_conn(conn, actor_key=actor_key, exclude_task_id=task_id, now=now)
                st["agent_event"] = True
            cand = _compact_json(canon)
            st.update({"json": cand, "by": actor_key, "origin": eff_origin, "changed": cand != existing_json})
            if not existing_json:
                st["state"] = "pending"
                st["changes"].append("install_request added")
            elif st["changed"]:
                st["changes"].append("install_request updated")
    elif existing_json:
        st["target_worker"] = str((parse_install_request_json(existing_json) or {}).get("target_worker") or "").strip()
    if st["target_worker"] and assigned_worker is not None and assigned_worker.strip().lower() != st["target_worker"].lower():
        raise _err(f"Install card is permanently pinned to target_worker '{st['target_worker']}' (S13).", 409)
    any_hash_change = hashed_field_changed or st["changed"]
    if existing_json and st["json"] and any_hash_change and (st["approved_by"] is not None or st["state"] == "approved" or not is_human):
        st.update({"state": "invalidated", "approved_by": None, "approved_at": None, "hash": None, "consumed": None, "epoch": st["epoch"] + 1})
        st["changes"].append("install approval invalidated")
    if has_install_request or (existing_json and any_hash_change):
        st["sql_parts"].append(", install_request_json=?, install_requested_by=?, install_requested_origin=?, install_approval_state=?, install_approved_by=?, install_approved_at=?, install_approval_hash=?, install_approval_epoch=?, install_consumed_run_id=?")
        st["sql_vals"].extend([st["json"] or None, st["by"] or None, st["origin"] or None, st["state"], st["approved_by"], st["approved_at"], st["hash"], st["epoch"], st["consumed"]])
    return st


def pick_claimable_task_conn(
    conn: sqlite3.Connection, rows: List[sqlite3.Row], worker_id: str, *,
    is_direct_pin: bool = False, claim_lane: str = "", bound_worker_id: Optional[str] = None,
    supports_install_v1: bool = False, allowed_roles: Optional[Iterable[str]] = None,
    board_id: str = "", now: Optional[int] = None,
) -> Optional[sqlite3.Row]:
    now_ts = int(time.time()) if now is None else int(now)
    bound, wid_low = str(bound_worker_id or "").strip().lower(), str(worker_id or "").strip().lower()
    allowed_set = {str(r).strip().lower() for r in allowed_roles if str(r).strip()} if allowed_roles is not None else None
    for row in rows:
        if profiles_mod.check_worker_task_eligibility_conn(conn, worker_id, row, is_direct_pin=is_direct_pin, claim_lane=claim_lane) is not None:
            continue
        req = parse_install_request_json(_row_get(row, "install_request_json"))
        if not req:
            return row
        target = str(req.get("target_worker") or "").strip().lower()
        if not supports_install_v1 or not bound or bound != target or wid_low != target:
            continue
        if allowed_set is not None and "*" not in allowed_set and str(row["role"] or "").strip().lower() not in allowed_set:
            continue
        if row["install_consumed_run_id"] is not None or has_unapproved_or_mismatched_install(row, board_id=board_id, now=now_ts):
            continue
        try:
            assert_install_profile_allowed_conn(conn, req["target_worker"], req)
        except Exception:
            continue
        return row
    return None


def get_install_signing_key(db_path: Path) -> bytes:
    env_key = os.environ.get("AGENT_BOARD_INSTALL_SIGNING_KEY", "").strip()
    if env_key:
        return env_key.encode("utf-8")
    key_path = Path(db_path).parent / "install_signing.key"
    if key_path.is_file():
        return key_path.read_bytes().strip()
    key = secrets.token_hex(32).encode("ascii")
    fd = os.open(str(key_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, key + b"\n")
    finally:
        os.close(fd)
    return key

def mint_install_ticket(
    *, db_path: Path, board_id: str, task_id: str, run_id: int, worker_id: str,
    approval_hash: str, items: List[Dict[str, Any]], now: int,
) -> Dict[str, Any]:
    apt_pkgs = [{"package": it["package"], "version": it["version"]} for it in items if it.get("source") == "apt" and it.get("sudo")]
    payload = {
        "v": 1, "nonce": secrets.token_hex(16), "board_id": board_id, "task_id": task_id,
        "run_id": int(run_id), "worker_id": worker_id, "approval_hash": approval_hash,
        "apt_packages": apt_pkgs, "issued_at": int(now), "expires_at": int(now) + INSTALL_TICKET_TTL_SEC,
    }
    sig = hmac.new(get_install_signing_key(db_path), INSTALL_TICKET_DOMAIN.encode("utf-8") + _compact_json(payload).encode("utf-8"), hashlib.sha256).hexdigest()
    return {"payload": payload, "signature": sig}

def verify_install_ticket(ticket: Dict[str, Any], *, secret_key: bytes, now: Optional[int] = None) -> Tuple[bool, str]:
    if not isinstance(ticket, dict) or not isinstance(ticket.get("payload"), dict) or not isinstance(ticket.get("signature"), str):
        return False, "malformed_ticket"
    payload = ticket["payload"]
    if payload.get("v") != 1 or not payload.get("nonce") or not payload.get("apt_packages"):
        return False, "invalid_payload"
    expected = hmac.new(secret_key, INSTALL_TICKET_DOMAIN.encode("utf-8") + _compact_json(payload).encode("utf-8"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, ticket["signature"]):
        return False, "bad_signature"
    return (False, "expired") if int(payload.get("expires_at") or 0) < (int(time.time()) if now is None else int(now)) else (True, "ok")
