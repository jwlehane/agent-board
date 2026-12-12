#!/usr/bin/env python3
"""board/tokens.py — Scoped per-lane & admin bearer token registry (stdlib only).

Tokens are prefixed with `abt_` (agent-board token). Only SHA-256 hashes and a
non-secret display prefix are persisted on disk (0600 permissions); raw tokens
are returned exactly once at issuance time.

Provenance:
- Assistant Involvement: Created with Google Antigravity Assistant
- Timestamp: 2026-12-05T18:43:00Z
- Origin Host: workstation
- Conversation ID: 8e542eca-25e2-4fe4-90ca-84ae01523612
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import secrets
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


def default_tokens_path() -> Path:
    env = os.environ.get("AGENT_BOARD_TOKENS")
    if env:
        return Path(env)
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return xdg / "agent-board/tokens.json"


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


def issue_token(
    roles: List[str] | str,
    harness: str = "generic",
    label: str = "",
    admin: bool = False,
    path: Path | str | None = None,
) -> Dict[str, Any]:
    """Mint a new scoped token, store its SHA-256 hash, and return the raw token once."""
    if isinstance(roles, str):
        role_list = [r.strip() for r in roles.split(",") if r.strip()]
    else:
        role_list = [r.strip() for r in roles if str(r).strip()]
    if not role_list:
        role_list = ["admin"] if admin else ["general"]

    raw_token = "abt_" + secrets.token_hex(24)
    prefix = raw_token[:12]
    rec = {
        "prefix": prefix,
        "sha256": _hash_token(raw_token),
        "roles": role_list,
        "harness": harness or "generic",
        "admin": bool(admin),
        "label": label,
        "created_at": int(time.time()),
    }
    reg = load_registry(path)
    reg["tokens"].append(rec)
    save_registry(reg, path)
    return {"token": raw_token, "record": {k: v for k, v in rec.items() if k != "sha256"}}


def resolve_token(token: Optional[str], path: Path | str | None = None) -> Optional[Dict[str, Any]]:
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
            return {
                "prefix": rec.get("prefix", ""),
                "roles": list(rec.get("roles") or []),
                "role": (rec.get("roles") or ["general"])[0],
                "harness": rec.get("harness", "generic"),
                "admin": bool(rec.get("admin", False)),
                "label": rec.get("label", ""),
            }
    return None


def list_tokens(path: Path | str | None = None) -> List[Dict[str, Any]]:
    reg = load_registry(path)
    out = []
    for rec in sorted(reg["tokens"], key=lambda r: r.get("created_at", 0)):
        out.append({k: v for k, v in rec.items() if k != "sha256"})
    return out


def revoke_token(prefix: str, path: Path | str | None = None) -> int:
    if not prefix or len(prefix.strip()) < 6:
        return 0
    pref = prefix.strip()
    reg = load_registry(path)
    before = len(reg["tokens"])
    reg["tokens"] = [r for r in reg["tokens"] if not str(r.get("prefix", "")).startswith(pref)]
    removed = before - len(reg["tokens"])
    if removed:
        save_registry(reg, path)
    return removed


def token_prefix_active(prefix: str, path: Path | str | None = None) -> bool:
    """Return True if an issued token with this exact prefix is still present in tokens.json."""
    pref = (prefix or "").strip()
    if not pref:
        return False
    reg = load_registry(path)
    return any(str(r.get("prefix", "")) == pref for r in reg["tokens"])


def authorized_for_role(identity: Dict[str, Any], role: Optional[str]) -> bool:
    if identity.get("admin"):
        return True
    if not role:
        return False
    roles = set(identity.get("roles") or [])
    return "*" in roles or role in roles


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="agent-board-tokens", description="Manage scoped agent-board tokens")
    sub = p.add_subparsers(dest="cmd", required=True)

    ai = sub.add_parser("issue", help="Mint a scoped lane or admin token")
    ai.add_argument("--roles", default="general", help="Comma-separated roles/lanes (default: general)")
    ai.add_argument("--harness", default="generic", help="Worker harness name (agy, claude, codex, aider, opencode, muse, custom)")
    ai.add_argument("--label", default="", help="Human-friendly label (e.g. 'macbook-claude')")
    ai.add_argument("--admin", action="store_true", help="Grant cross-lane admin privileges")
    ai.add_argument("--path", default=None, help="Path to tokens.json")

    al = sub.add_parser("list", help="List issued tokens (prefixes only, no secrets)")
    al.add_argument("--path", default=None)

    ar = sub.add_parser("revoke", help="Revoke token(s) by prefix")
    ar.add_argument("prefix", help="Token prefix (at least 6 characters, e.g. abt_1a2b3c4d)")
    ar.add_argument("--path", default=None)

    args = p.parse_args(argv)
    if args.cmd == "issue":
        res = issue_token(args.roles, args.harness, args.label, args.admin, args.path)
        print(res["token"])
        return 0
    if args.cmd == "list":
        for rec in list_tokens(args.path):
            print(
                f"{rec['prefix']}… roles={','.join(rec['roles'])} harness={rec['harness']} "
                f"admin={rec['admin']} label={rec.get('label', '')}"
            )
        return 0
    if args.cmd == "revoke":
        n = revoke_token(args.prefix, args.path)
        print(f"Revoked {n} token(s).")
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
