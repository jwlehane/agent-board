#!/usr/bin/env python3
"""board/tokens.py — Scoped per-lane, bound-worker & admin bearer token registry (stdlib only).

Tokens are prefixed with `abt_` (agent-board token). Only SHA-256 hashes and a
non-secret display prefix are persisted on disk (0600 permissions); raw tokens
are returned exactly once at issuance time.

Capabilities: ``admin`` (board management; agents may hold it), ``human`` (gate/review
approval; never for agents/MCP/OAuth), ``advisor`` (read-only every lane + comment;
never admin/human/lanes). Human tokens may be claimed via one-time ``abi_*`` invites.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from board.auth_guards import (  # noqa: F401
    assert_bound_worker_id, get_bound_worker_id, harness_brand, normalize_bound_worker_id,
)

_REGISTRY_LOCK = threading.Lock()
_LAST_USED_CACHE: Dict[tuple[str, str], int] = {}
_LAST_USED_FLUSH_SEC = 30

INVITE_PREFIX = "abi_"
DEFAULT_INVITE_TTL_SEC = 24 * 3600
MIN_INVITE_TTL_SEC = 10 * 60
MAX_INVITE_TTL_SEC = 7 * 24 * 3600
_INVITE_KEEP_SEC = 30 * 24 * 3600  # finished invites stay listed this long
VALID_LEAD_PERSONAS = frozenset({"", "chief_of_staff", "chief_engineer"})


def _normalize_lead_persona(raw: Optional[str]) -> str:
    val = str(raw or "").strip().lower()
    if val not in VALID_LEAD_PERSONAS:
        raise ValueError("lead_persona must be '', 'chief_of_staff', or 'chief_engineer'.")
    return val


def default_tokens_path() -> Path:
    env = os.environ.get("AGENT_BOARD_TOKENS")
    if env:
        return Path(env)
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return xdg / "agent-board/tokens.json"


def _cache_key(path: Path | str | None, prefix: str) -> tuple[str, str]:
    p = Path(path) if path else default_tokens_path()
    try:
        resolved = str(p.resolve())
    except OSError:
        resolved = str(p)
    return (resolved, prefix)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def load_registry(path: Path | str | None = None) -> Dict[str, Any]:
    p = Path(path) if path else default_tokens_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("tokens"), list):
            return data
    except (OSError, ValueError):
        pass
    return {"tokens": []}


def save_registry(registry: Dict[str, Any], path: Path | str | None = None) -> None:
    p = Path(path) if path else default_tokens_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(registry, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def _normalize_approver_roles(raw: Optional[List[str] | str]) -> Optional[List[str]]:
    """Normalize approver_roles CSV/list into a deduplicated lowercase list, or None if empty."""
    if raw is None:
        return None
    items = raw.split(",") if isinstance(raw, str) else list(raw)
    out: List[str] = []
    seen: set[str] = set()
    for item in items:
        clean = str(item).strip().lower()
        if clean and clean not in seen:
            seen.add(clean)
            out.append(clean)
    return out or None


def issue_token(
    roles: List[str] | str,
    harness: str = "generic",
    label: str = "",
    admin: bool = False,
    path: Path | str | None = None,
    human: bool = False,
    advisor: bool = False,
    approver_roles: Optional[List[str] | str] = None,
    bound_worker_id: Optional[str] = None,
    orchestrator: bool = False,
    lead_persona: str = "",
) -> Dict[str, Any]:
    """Mint a new scoped token, store its SHA-256 hash, and return the raw token once."""
    if advisor and (admin or human or orchestrator):
        raise ValueError("An advisor token is read-only; it cannot also be admin, human, or orchestrator.")
    norm_bound = normalize_bound_worker_id(bound_worker_id)
    if advisor and norm_bound:
        raise ValueError("An advisor token cannot be bound to a worker_id.")
    if orchestrator and norm_bound:
        raise ValueError("An orchestrator token cannot be bound to a worker_id.")
    clean_persona = _normalize_lead_persona(lead_persona)
    if advisor and clean_persona:
        raise ValueError("An advisor token cannot carry a lead_persona.")
    role_list = [r.strip() for r in (roles.split(",") if isinstance(roles, str) else roles) if str(r).strip()]
    role_list = [] if advisor else (role_list or (["admin"] if admin else ["general"]))

    app_roles = _normalize_approver_roles(approver_roles) if (human and not advisor) else None
    raw_token, rec = _new_token_record(
        role_list, harness, label, admin, human, advisor,
        approver_roles=app_roles, bound_worker_id=norm_bound,
        orchestrator=orchestrator, lead_persona=clean_persona,
    )
    with _REGISTRY_LOCK:
        reg = load_registry(path)
        reg["tokens"].append(rec)
        save_registry(reg, path)
    return {"token": raw_token, "record": {k: v for k, v in rec.items() if k != "sha256"}}


def _new_token_record(
    role_list: List[str], harness: str, label: str, admin: bool, human: bool, advisor: bool,
    approver_roles: Optional[List[str]] = None, bound_worker_id: Optional[str] = None,
    orchestrator: bool = False, lead_persona: str = "",
) -> tuple[str, Dict[str, Any]]:
    raw_token = "abt_" + secrets.token_hex(24)
    eff_h = harness or "generic"
    rec = {
        "prefix": raw_token[:12], "sha256": _hash_token(raw_token), "roles": role_list,
        "harness": eff_h, "brand": harness_brand(eff_h), "bound_worker_id": bound_worker_id,
        "admin": bool(admin), "human": bool(human), "advisor": bool(advisor),
        "orchestrator": bool(orchestrator), "lead_persona": lead_persona,
        "approver_roles": None if (advisor or not human) else approver_roles,
        "label": label, "created_at": int(time.time()), "last_used_at": None,
    }
    return raw_token, rec


def _invite_state(inv: Dict[str, Any], now: int) -> str:
    if inv.get("used_at"):
        return "used"
    if inv.get("revoked_at"):
        return "revoked"
    if now >= int(inv.get("expires_at") or 0):
        return "expired"
    return "pending"


def _public_invite(inv: Dict[str, Any], now: int) -> Dict[str, Any]:
    item = {k: v for k, v in inv.items() if k != "sha256"}
    item["approver_roles"] = _normalize_approver_roles(item.get("approver_roles"))
    item["state"] = _invite_state(inv, now)
    return item


def create_invite(
    roles: List[str] | str = "*",
    label: str = "",
    admin: bool = True,
    ttl_sec: int = DEFAULT_INVITE_TTL_SEC,
    created_by: str = "",
    path: Path | str | None = None,
    now: Optional[int] = None,
    approver_roles: Optional[List[str] | str] = None,
) -> Dict[str, Any]:
    """Create a one-time link code that mints a human approver token when opened.

    Callers decide who may create one: the server allows only a human approver
    with admin rights (the same people who may mint a human token directly), and
    the local CLI asks for an interactive terminal first. The raw ``abi_`` code is
    returned once; only its SHA-256 is stored.
    """
    now = int(now if now is not None else time.time())
    if isinstance(roles, str):
        role_list = [r.strip() for r in roles.split(",") if r.strip()]
    else:
        role_list = [str(r).strip() for r in roles if str(r).strip()]
    role_list = role_list or ["*"]
    ttl = max(MIN_INVITE_TTL_SEC, min(MAX_INVITE_TTL_SEC, int(ttl_sec)))
    code = INVITE_PREFIX + secrets.token_urlsafe(24)
    inv = {
        "id": "inv_" + secrets.token_hex(4),
        "sha256": _hash_token(code),
        "label": (label or "").strip()[:80],
        "roles": role_list,
        "approver_roles": _normalize_approver_roles(approver_roles),
        "admin": bool(admin),
        "created_by": (created_by or "").strip()[:80],
        "created_at": now,
        "expires_at": now + ttl,
        "used_at": None,
        "used_by": None,
        "revoked_at": None,
    }
    with _REGISTRY_LOCK:
        reg = load_registry(path)
        kept = [
            i for i in reg.get("invites") or []
            if _invite_state(i, now) == "pending"
            or now - int(i.get("used_at") or i.get("revoked_at") or i.get("expires_at") or 0) < _INVITE_KEEP_SEC
        ]
        kept.append(inv)
        reg["invites"] = kept
        save_registry(reg, path)
    return {"code": code, "record": _public_invite(inv, now)}


def list_invites(path: Path | str | None = None, now: Optional[int] = None) -> List[Dict[str, Any]]:
    """Every invite still on record, newest first, without its hash."""
    now = int(now if now is not None else time.time())
    reg = load_registry(path)
    out = [_public_invite(i, now) for i in reg.get("invites") or []]
    out.sort(key=lambda i: int(i.get("created_at") or 0), reverse=True)
    return out


def revoke_invite(invite_id: str, path: Path | str | None = None, now: Optional[int] = None) -> bool:
    """Cancel a pending invite. Returns False if there is no pending invite with that id."""
    now = int(now if now is not None else time.time())
    with _REGISTRY_LOCK:
        reg = load_registry(path)
        for inv in reg.get("invites") or []:
            if inv.get("id") == invite_id and _invite_state(inv, now) == "pending":
                inv["revoked_at"] = now
                save_registry(reg, path)
                return True
    return False


def redeem_invite(
    code: str,
    label: str = "",
    path: Path | str | None = None,
    now: Optional[int] = None,
) -> Dict[str, Any]:
    """Spend an invite code: mint its human token and mark the invite used, in one write.

    Raises ``ValueError`` with a plain reason when the code is unknown, used,
    revoked or expired. A code works once, even if two requests race.
    """
    now = int(now if now is not None else time.time())
    code = (code or "").strip()
    if not code.startswith(INVITE_PREFIX):
        raise ValueError("That is not an approver link code.")
    digest = _hash_token(code)
    with _REGISTRY_LOCK:
        reg = load_registry(path)
        match = None
        for inv in reg.get("invites") or []:
            if hmac.compare_digest(str(inv.get("sha256") or ""), digest):
                match = inv
        if match is None:
            raise ValueError("This approver link is not valid. Ask for a new one.")
        state = _invite_state(match, now)
        if state != "pending":
            raise ValueError(f"This approver link was already {state}. Ask for a new one.")
        name = (label or "").strip()[:80] or match.get("label") or "approver"
        raw_token, rec = _new_token_record(
            list(match.get("roles") or ["*"]), "web-ui", name, bool(match.get("admin")), True, False,
            approver_roles=_normalize_approver_roles(match.get("approver_roles")),
        )
        rec["created_via"] = match["id"]
        reg["tokens"].append(rec)
        match["used_at"] = now
        match["used_by"] = rec["prefix"]
        save_registry(reg, path)
    return {"token": raw_token, "record": {k: v for k, v in rec.items() if k != "sha256"}, "invite": _public_invite(match, now)}


def touch_token_usage(
    prefix: str, path: Path | str | None = None, now: Optional[int] = None, min_interval_sec: int = _LAST_USED_FLUSH_SEC,
) -> None:
    """Record token activity in memory immediately and flush to disk at most once per interval."""
    pref = (prefix or "").strip()
    if not pref:
        return
    ts = int(time.time()) if now is None else int(now)
    key = _cache_key(path, pref)
    with _REGISTRY_LOCK:
        prev_cached = _LAST_USED_CACHE.get(key)
        if prev_cached is None or ts > prev_cached:
            _LAST_USED_CACHE[key] = ts
        reg = load_registry(path)
        for rec in reg["tokens"]:
            if rec.get("prefix") == pref:
                prev = rec.get("last_used_at")
                should_flush = (
                    prev is None
                    or (min_interval_sec <= 0 and ts > int(prev))
                    or (min_interval_sec > 0 and ts - int(prev) >= min_interval_sec)
                )
                if should_flush:
                    rec["last_used_at"] = ts if prev is None else max(ts, int(prev))
                    save_registry(reg, path)
                break


def _record_to_identity(rec: Dict[str, Any]) -> Dict[str, Any]:
    advisor = bool(rec.get("advisor", False))
    # An advisor identity never carries admin, human, orchestrator or lanes, even if
    # tokens.json was edited by hand. Downstream checks fail closed from here.
    roles = [] if advisor else list(rec.get("roles") or [])
    human = False if advisor else bool(rec.get("human", False))
    app_roles = _normalize_approver_roles(rec.get("approver_roles")) if (human and not advisor) else None
    default_role = next((r for r in roles if r != "*"), "general")
    eff_h = rec.get("harness", "generic")
    bound_w = None if advisor else (str(rec.get("bound_worker_id") or "").strip() or None)
    orch = False if (advisor or bound_w) else bool(rec.get("orchestrator", False))
    raw_lp = str(rec.get("lead_persona") or "").strip().lower()
    lp = "" if advisor else (raw_lp if raw_lp in VALID_LEAD_PERSONAS else "")
    return {
        "prefix": rec.get("prefix", ""), "roles": roles, "role": default_role,
        "harness": eff_h, "brand": str(rec.get("brand") or harness_brand(eff_h)),
        "bound_worker_id": bound_w, "admin": False if advisor else bool(rec.get("admin", False)),
        "human": human, "advisor": advisor, "orchestrator": orch, "lead_persona": lp,
        "approver_roles": app_roles, "label": rec.get("label", ""),
    }


def _public_token_record(rec: Dict[str, Any], path: Path | str | None, now: int) -> Dict[str, Any]:
    item = {k: v for k, v in rec.items() if k != "sha256"}
    item["human"] = bool(item.get("human", False))
    item["advisor"] = bool(item.get("advisor", False))
    item["brand"] = str(item.get("brand") or harness_brand(item.get("harness") or "generic"))
    item["bound_worker_id"] = None if item["advisor"] else (str(item.get("bound_worker_id") or "").strip() or None)
    item["orchestrator"] = False if (item["advisor"] or item["bound_worker_id"]) else bool(item.get("orchestrator", False))
    raw_lp = str(item.get("lead_persona") or "").strip().lower()
    item["lead_persona"] = "" if item["advisor"] else (raw_lp if raw_lp in VALID_LEAD_PERSONAS else "")
    item["approver_roles"] = (
        _normalize_approver_roles(item.get("approver_roles"))
        if (item["human"] and not item["advisor"])
        else None
    )
    disk_lu = item.get("last_used_at")
    cached_lu = _LAST_USED_CACHE.get(_cache_key(path, str(item.get("prefix", ""))))
    if disk_lu is not None and cached_lu is not None:
        last_used: Optional[int] = max(int(disk_lu), int(cached_lu))
    elif disk_lu is not None:
        last_used = int(disk_lu)
    elif cached_lu is not None:
        last_used = int(cached_lu)
    else:
        last_used = None
    item["last_used_at"] = last_used
    item["last_used_age_sec"] = max(0, now - last_used) if last_used is not None else None
    return item


def resolve_token(token: Optional[str], path: Path | str | None = None, record_usage: bool = True) -> Optional[Dict[str, Any]]:
    """Resolve a bearer token to its identity dict, or None if invalid."""
    if not token:
        return None
    tok = token.strip()
    if tok.lower().startswith("bearer "):
        tok = tok[7:].strip()
    if not tok:
        return None
    digest = _hash_token(tok)
    reg = load_registry(path)
    for rec in reg["tokens"]:
        stored = rec.get("sha256", "")
        if stored and hmac.compare_digest(stored, digest):
            pref = rec.get("prefix", "")
            if record_usage and pref:
                touch_token_usage(pref, path)
            return _record_to_identity(rec)
    return None


def get_token_by_prefix(prefix: str, path: Path | str | None = None) -> Optional[Dict[str, Any]]:
    """Return live identity dict for an exact token prefix, or None if missing/revoked."""
    pref = (prefix or "").strip()
    if not pref:
        return None
    with _REGISTRY_LOCK:
        reg = load_registry(path)
        for rec in reg["tokens"]:
            if str(rec.get("prefix", "")) == pref:
                return _record_to_identity(rec)
    return None


def update_token(
    prefix: str,
    roles: Optional[List[str] | str] = None,
    admin: Optional[bool] = None,
    label: Optional[str] = None,
    harness: Optional[str] = None,
    path: Path | str | None = None,
    human: Optional[bool] = None,
    approver_roles: Optional[List[str] | str] = None,
    bound_worker_id: Optional[str] = None,
    orchestrator: Optional[bool] = None,
    lead_persona: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Update roles, admin/human/orchestrator flags, lead_persona, label, harness, approver_roles, or bound_worker_id."""
    pref = (prefix or "").strip()
    if len(pref) < 6:
        return None
    now = int(time.time())
    with _REGISTRY_LOCK:
        reg = load_registry(path)
        target = next((r for r in reg["tokens"] if str(r.get("prefix", "")) == pref), None)
        if target is None:
            matches = [r for r in reg["tokens"] if str(r.get("prefix", "")).startswith(pref)]
            if len(matches) > 1:
                raise ValueError("Ambiguous token prefix.")
            target = matches[0] if matches else None
        if target is None:
            return None

        if target.get("advisor") and (
            bool(admin) or bool(human) or bool(orchestrator)
            or (lead_persona is not None and str(lead_persona).strip() != "")
            or roles is not None or approver_roles is not None
        ):
            raise ValueError("An advisor token stays read-only: it cannot gain admin, human, orchestrator or lanes.")

        eff_bound = (
            normalize_bound_worker_id(bound_worker_id)
            if bound_worker_id is not None
            else (str(target.get("bound_worker_id") or "").strip() or None)
        )
        eff_orch = bool(orchestrator) if orchestrator is not None else bool(target.get("orchestrator", False))
        if target.get("advisor") and eff_bound:
            raise ValueError("An advisor token cannot be bound to a worker_id.")
        if eff_orch and eff_bound:
            raise ValueError("An orchestrator token cannot be bound to a worker_id.")

        if roles is not None:
            role_list = [str(r).strip() for r in (roles.split(",") if isinstance(roles, str) else roles) if str(r).strip()]
            if not role_list:
                raise ValueError("At least one role is required.")
            target["roles"] = role_list
        if admin is not None:
            target["admin"] = bool(admin)
        if human is not None:
            target["human"] = bool(human)
        if orchestrator is not None:
            target["orchestrator"] = bool(orchestrator)
        if lead_persona is not None:
            target["lead_persona"] = _normalize_lead_persona(lead_persona)
        if not target.get("human") or target.get("advisor"):
            target["approver_roles"] = None
        elif approver_roles is not None:
            target["approver_roles"] = _normalize_approver_roles(approver_roles)
        if label is not None:
            target["label"] = str(label)
        if harness is not None and str(harness).strip():
            target["harness"] = str(harness).strip()
            target["brand"] = harness_brand(target["harness"])
        if bound_worker_id is not None:
            target["bound_worker_id"] = eff_bound

        save_registry(reg, path)
        return _public_token_record(target, path, now)


def list_tokens(path: Path | str | None = None) -> List[Dict[str, Any]]:
    now = int(time.time())
    with _REGISTRY_LOCK:
        reg = load_registry(path)
        out = [_public_token_record(rec, path, now) for rec in reg["tokens"]]
    out.sort(
        key=lambda r: (
            0 if r.get("last_used_at") is not None else 1,
            -(int(r["last_used_at"]) if r.get("last_used_at") is not None else 0),
            -int(r.get("created_at") or 0),
        )
    )
    return out


def revoke_token(prefix: str, path: Path | str | None = None) -> int:
    if not prefix or len(prefix.strip()) < 6:
        return 0
    pref = prefix.strip()
    with _REGISTRY_LOCK:
        reg = load_registry(path)
        before = len(reg["tokens"])
        kept = []
        removed_prefixes = []
        for r in reg["tokens"]:
            rp = str(r.get("prefix", ""))
            if rp.startswith(pref):
                removed_prefixes.append(rp)
            else:
                kept.append(r)
        removed = before - len(kept)
        if removed:
            reg["tokens"] = kept
            save_registry(reg, path)
            for rp in removed_prefixes:
                _LAST_USED_CACHE.pop(_cache_key(path, rp), None)
    return removed


def token_prefix_active(prefix: str, path: Path | str | None = None) -> bool:
    """Return True if an issued token with this exact prefix is still present in tokens.json."""
    pref = (prefix or "").strip()
    if not pref:
        return False
    reg = load_registry(path)
    return any(str(r.get("prefix", "")) == pref for r in reg["tokens"])


def is_human(identity: Optional[Dict[str, Any]]) -> bool:
    """True only for an identity that carries the human approver capability."""
    return bool(identity and identity.get("human"))


def confirm_human_issuance(
    stdin: Any = None,
    stdout: Any = None,
) -> bool:
    """Ask a person at a terminal to confirm minting a human approver token locally.

    Local minting bypasses the server's "only a human may mint a human" check,
    because whoever runs it already has the tokens file. Requiring an
    interactive terminal stops an agent from minting one by accident from a
    non-interactive shell. It is a speed bump, not a boundary: for a hard
    boundary run the board as a separate OS user (see SECURITY.md).
    """
    stdin = stdin if stdin is not None else sys.stdin
    stdout = stdout if stdout is not None else sys.stderr
    try:
        interactive = bool(stdin.isatty())
    except (AttributeError, ValueError):
        interactive = False
    if not interactive:
        print(
            "Refusing to mint a human approver token without an interactive terminal.\n"
            "Human tokens approve gate cards, so a person must create them. "
            "Run this command yourself in a terminal.",
            file=stdout,
        )
        return False
    print(
        "A human approver token can approve gate-tier work. Keep it in a password manager "
        "and never give it to an agent.\nType 'human' to confirm: ",
        end="",
        file=stdout,
        flush=True,
    )
    try:
        answer = stdin.readline().strip().lower()
    except (OSError, ValueError):
        return False
    return answer == "human"


def is_advisor(identity: Optional[Dict[str, Any]]) -> bool:
    """True for a read-only advisor identity."""
    return bool(identity and identity.get("advisor"))


def reads_all_lanes(identity: Optional[Dict[str, Any]]) -> bool:
    """Admins and advisors read every lane; everyone else reads their own lanes."""
    return bool(identity and (identity.get("admin") or identity.get("advisor")))


def _role_matches(granted: Iterable[str], role: Optional[str], resolve_lane: Optional[Callable[[str], str]] = None) -> bool:
    """True if any role in ``granted`` matches ``role`` directly or via ``resolve_lane``."""
    target = str(role or "").strip().lower()
    if not target:
        return False
    target_canon = resolve_lane(target).strip().lower() if resolve_lane else target
    for g in granted:
        g_raw = str(g or "").strip().lower()
        if not g_raw:
            continue
        if g_raw == "*" or g_raw in (target, target_canon) or (resolve_lane and resolve_lane(g_raw).strip().lower() in (target, target_canon)):
            return True
    return False


def is_active_claimer(
    identity: Optional[Dict[str, Any]], task: Optional[Dict[str, Any]], *,
    claim_kind: str = "any", worker_id: Optional[str] = None, now: Optional[int] = None,
) -> bool:
    """True if ``identity`` holds a live build or pair-review claim on ``task``."""
    if not identity or not isinstance(task, dict) or identity.get("advisor"):
        return False
    now_ts = int(time.time()) if now is None else int(now)
    prefix = str(identity.get("prefix") or "").strip()
    ident_w = str(worker_id or identity.get("bound_worker_id") or identity.get("worker_id") or identity.get("label") or "").strip().lower()
    def _matches(p: str, w: str) -> bool:
        return (bool(prefix) and prefix == p) if p else (bool(w) and bool(ident_w) and w == ident_w)
    if claim_kind in ("any", "build") and task.get("status") == "running":
        exp = task.get("lease_expires_at")
        if (exp is None or int(exp) >= now_ts) and _matches(str(task.get("claim_principal") or "").strip(), str(task.get("worker_id") or "").strip().lower()):
            return True
    if claim_kind in ("any", "review") and task.get("status") == "review" and task.get("tier") == "pair":
        rexp = task.get("review_lease_expires_at")
        if (rexp is None or int(rexp) >= now_ts) and _matches(str(task.get("reviewer_principal") or "").strip(), str(task.get("reviewer_worker") or "").strip().lower()):
            return True
    return False


def authorized_for_role(
    identity: Dict[str, Any], role: Optional[str], *, resolve_lane: Optional[Callable[[str], str]] = None,
    task: Optional[Dict[str, Any]] = None, claim_kind: str = "any", worker_id: Optional[str] = None, now: Optional[int] = None,
) -> bool:
    """May this identity act on cards in ``role``? Advisors may not act anywhere."""
    if identity.get("advisor"):
        return False
    if identity.get("admin") or _role_matches(identity.get("roles") or [], role, resolve_lane=resolve_lane):
        return True
    return task is not None and is_active_claimer(identity, task, claim_kind=claim_kind, worker_id=worker_id, now=now)


def can_approve_role(identity: Optional[Dict[str, Any]], role: Optional[str], *, resolve_lane: Optional[Callable[[str], str]] = None) -> bool:
    """May this human identity approve gate cards in ``role``? (Never bypassed by claims.)"""
    if not identity or not is_human(identity) or is_advisor(identity):
        return False
    app_roles = _normalize_approver_roles(identity.get("approver_roles"))
    return _role_matches(app_roles, role, resolve_lane=resolve_lane) if app_roles else authorized_for_role(identity, role, resolve_lane=resolve_lane)


def authorized_to_read(
    identity: Dict[str, Any], role: Optional[str], *, resolve_lane: Optional[Callable[[str], str]] = None,
    task: Optional[Dict[str, Any]] = None, worker_id: Optional[str] = None, now: Optional[int] = None,
) -> bool:
    """May this identity read (and comment on) cards in ``role``?"""
    return reads_all_lanes(identity) or authorized_for_role(identity, role, resolve_lane=resolve_lane, task=task, worker_id=worker_id, now=now)


def authorized_for_task_action(
    identity: Dict[str, Any], task: Dict[str, Any], action: str, *, resolve_lane: Optional[Callable[[str], str]] = None, now: Optional[int] = None,
) -> bool:
    """Authorize a task-scoped action using lane aliases and (for active work) claim ownership."""
    role = task.get("role")
    if action == "approve":
        return can_approve_role(identity, role, resolve_lane=resolve_lane)
    if action in ("read", "comment"):
        return authorized_to_read(identity, role, resolve_lane=resolve_lane, task=task, now=now)
    kind = "any" if action == "heartbeat" else ("build" if action in ("dead-end", "handoff", "complete", "block", "reroute") else ("review" if action == "review" else None))
    return authorized_for_role(identity, role, resolve_lane=resolve_lane, task=(task if kind else None), claim_kind=(kind or "any"), now=now)


def allowed_roles_for_read(
    identity: Dict[str, Any], *, resolve_lane: Optional[Callable[[str], str]] = None, expand_roles: Optional[Callable[[List[str]], List[str]]] = None,
) -> Optional[List[str]]:
    """Return expanded lane list for read filters, or None for admin/advisor."""
    if reads_all_lanes(identity):
        return None
    raw = [str(r).strip() for r in (identity.get("roles") or []) if str(r).strip()]
    if "*" in raw or not raw:
        return raw
    return expand_roles(raw) if expand_roles is not None else (list(dict.fromkeys(raw + [resolve_lane(r) for r in raw])) if resolve_lane is not None else raw)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="agent-board-tokens", description="Manage scoped agent-board tokens")
    sub = p.add_subparsers(dest="cmd", required=True)

    ai = sub.add_parser("issue", help="Mint a scoped lane or admin token")
    ai.add_argument("--roles", default="general", help="Comma-separated roles/lanes (default: general)")
    ai.add_argument("--harness", default="generic", help="Worker harness name (agy, claude, codex, aider, opencode, muse, custom)")
    ai.add_argument("--label", default="", help="Human-friendly label (e.g. 'macbook-claude')")
    ai.add_argument("--admin", action="store_true", help="Grant cross-lane admin privileges")
    ai.add_argument("--human", action="store_true", help="Mark as a human approver token (can approve gate cards; requires an interactive terminal)")
    ai.add_argument("--advisor", action="store_true", help="Read-only advisor token: reads every lane and can comment, nothing else")
    ai.add_argument("--orchestrator", action="store_true", help="Lead orchestrator token: cross-worker delegation and custom playbook authoring")
    ai.add_argument("--lead-persona", default="", help="Optional lead persona ('chief_of_staff' or 'chief_engineer')")
    ai.add_argument("--path", default=None, help="Path to tokens.json")

    av = sub.add_parser("invite", help="Create a one-time link that gives a person a human approver token (interactive terminal)")
    av.add_argument("--label", default="owner", help="Suggested name for the token (default: owner)")
    av.add_argument("--roles", default="*", help="Lanes the token may approve in (default: all)")
    av.add_argument("--no-admin", dest="admin", action="store_false", help="Approver without board-management rights")
    av.add_argument("--hours", type=float, default=24, help="Hours until the link expires (default 24, max 168)")
    av.add_argument("--path", default=None, help="Path to tokens.json")

    al = sub.add_parser("list", help="List issued tokens (prefixes only, no secrets)")
    al.add_argument("--path", default=None)

    ar = sub.add_parser("revoke", help="Revoke token(s) by prefix")
    ar.add_argument("prefix", help="Token prefix (at least 6 characters, e.g. abt_1a2b3c4d)")
    ar.add_argument("--path", default=None)

    args = p.parse_args(argv)
    if args.cmd == "issue":
        if args.human and not confirm_human_issuance():
            return 1
        try:
            res = issue_token(
                args.roles, args.harness, args.label, args.admin, args.path,
                human=args.human, advisor=args.advisor, orchestrator=args.orchestrator, lead_persona=args.lead_persona,
            )
        except ValueError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2
        print(res["token"])
        return 0
    if args.cmd == "invite":
        if not confirm_human_issuance():
            return 1
        res = create_invite(args.roles, label=args.label, admin=args.admin, ttl_sec=int(args.hours * 3600), created_by="terminal", path=args.path)
        print(res["code"])
        return 0
    if args.cmd == "list":
        for rec in list_tokens(args.path):
            lu = f"{rec['last_used_age_sec']}s_ago" if rec.get("last_used_age_sec") is not None else "never"
            print(f"{rec['prefix']}… roles={','.join(rec['roles'])} harness={rec['harness']} admin={rec['admin']} human={rec.get('human', False)} advisor={rec.get('advisor', False)} last_used={lu} label={rec.get('label', '')}")
        return 0
    if args.cmd == "revoke":
        n = revoke_token(args.prefix, args.path)
        print(f"Revoked {n} token(s).")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
