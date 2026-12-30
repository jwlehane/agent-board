#!/usr/bin/env python3
"""Root-owned helper for S13 ticketed `apt-get` installs (stdlib only).

Shipped in-repo for installation at `/usr/local/libexec/agent-board-install`
(root:root 0755). Validates a board-signed, single-use, <=300s `install_ticket`,
consumes its nonce atomically in SQLite, and executes `apt-get install -y
--no-install-recommends -- <pkg...>` with shell=False and a scrubbed env.

Provenance: Assisted by Google Antigravity | Models: Gemini Neon (High) [planning],
Gemini Helium (High) [execution] | 2026-12-30 | Ref: GBK-5d92124d
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

INSTALL_TICKET_DOMAIN = "agent-board:s13-ticket:v1\0"
MAX_TICKET_TTL_SEC = 300
MAX_PACKAGES = 5
CLOCK_SKEW_SEC = 30
NONCE_RETENTION_SEC = 7 * 86400
DISTRO_SIGNED_CURRENT = "distro-signed-current"

DEFAULT_KEY_FILE = "/etc/agent-board/install_signing.key"
DEFAULT_CONSUMED_DB = "/var/lib/agent-board-installer/consumed.db"
DEFAULT_APT_GET = "/usr/bin/apt-get"

APT_PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{0,127}$", re.ASCII)
APT_VER_RE = re.compile(r"^[0-9][A-Za-z0-9.+:~-]{0,63}$", re.ASCII)
NONCE_RE = re.compile(r"^[A-Za-z0-9_-]{16,128}$", re.ASCII)


class HelperError(Exception):
    """Structured ticket verification or execution error."""

    def __init__(self, code: str, message: str, exit_code: int = 2):
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_code = exit_code


def _compact_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _load_signing_key(key_path: Path, *, running_as_root: bool) -> bytes:
    if not key_path.is_file():
        raise HelperError("missing_key", f"Signing key file not found: {key_path}")
    st = key_path.stat()
    if running_as_root:
        if st.st_uid != 0:
            raise HelperError("insecure_key", "Signing key must be owned by root.")
        if (stat.S_IMODE(st.st_mode) & 0o027) != 0:
            raise HelperError("insecure_key", "Signing key permissions are too broad (require 0600 or 0640).")
    raw = key_path.read_bytes().strip()
    if len(raw) < 16:
        raise HelperError("invalid_key", "Signing key material is too short.")
    return raw


def _validate_and_verify_ticket(
    ticket: Any,
    *,
    secret_key: bytes,
    now_ts: int,
) -> Tuple[Dict[str, Any], List[str]]:
    if not isinstance(ticket, dict):
        raise HelperError("malformed_ticket", "Ticket must be a JSON object.")
    payload = ticket.get("payload")
    sig = ticket.get("signature")
    if not isinstance(payload, dict) or not isinstance(sig, str) or not sig:
        raise HelperError("malformed_ticket", "Ticket requires 'payload' object and 'signature' string.")
    if type(payload.get("v")) is not int or payload.get("v") != 1:
        raise HelperError("invalid_payload", "Unsupported ticket version.")

    nonce = payload.get("nonce")
    if not isinstance(nonce, str) or not NONCE_RE.match(nonce):
        raise HelperError("invalid_nonce", "Ticket nonce is missing or malformed.")

    issued_at = payload.get("issued_at")
    expires_at = payload.get("expires_at")
    if type(issued_at) is not int or type(expires_at) is not int:
        raise HelperError("invalid_ttl", "Ticket issued_at/expires_at must be integers.")
    ttl = expires_at - issued_at
    if ttl <= 0 or ttl > MAX_TICKET_TTL_SEC:
        raise HelperError("invalid_ttl", f"Ticket TTL must be in 1..{MAX_TICKET_TTL_SEC}s.")

    raw_pkgs = payload.get("apt_packages")
    if not isinstance(raw_pkgs, list) or not (1 <= len(raw_pkgs) <= MAX_PACKAGES):
        raise HelperError("invalid_packages", f"Ticket must specify 1..{MAX_PACKAGES} apt packages.")

    pkg_specs: List[str] = []
    seen = set()
    for entry in raw_pkgs:
        if not isinstance(entry, dict):
            raise HelperError("invalid_packages", "Each apt_packages entry must be an object.")
        pkg = entry.get("package")
        ver = entry.get("version")
        if not isinstance(pkg, str) or pkg.startswith("-") or not APT_PKG_RE.match(pkg):
            raise HelperError("invalid_package", f"Invalid apt package name: {pkg!r}.")
        if not isinstance(ver, str) or (ver != DISTRO_SIGNED_CURRENT and not APT_VER_RE.match(ver)):
            raise HelperError("invalid_version", f"Invalid apt version for '{pkg}': {ver!r}.")
        if pkg in seen:
            raise HelperError("invalid_packages", f"Duplicate apt package '{pkg}'.")
        seen.add(pkg)
        pkg_specs.append(pkg if ver == DISTRO_SIGNED_CURRENT else f"{pkg}={ver}")

    msg = INSTALL_TICKET_DOMAIN.encode("utf-8") + _compact_json(payload).encode("utf-8")
    expected_sig = hmac.new(secret_key, msg, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_sig, sig.strip().lower()):
        raise HelperError("bad_signature", "Ticket signature verification failed.")

    if issued_at > now_ts + CLOCK_SKEW_SEC:
        raise HelperError("not_yet_valid", "Ticket issued_at is in the future.")
    if expires_at < now_ts:
        raise HelperError("expired", "Ticket has expired.")

    return payload, pkg_specs


def _consume_nonce(db_path: Path, payload: Dict[str, Any], *, now_ts: int) -> None:
    parent = db_path.parent
    if not parent.exists():
        parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS consumed_nonces ("
            "nonce TEXT PRIMARY KEY, "
            "task_id TEXT, "
            "run_id INTEGER, "
            "worker_id TEXT, "
            "consumed_at INTEGER, "
            "expires_at INTEGER)"
        )
        conn.execute(
            "DELETE FROM consumed_nonces WHERE expires_at < ?",
            (now_ts - NONCE_RETENTION_SEC,),
        )
        try:
            conn.execute(
                "INSERT INTO consumed_nonces(nonce, task_id, run_id, worker_id, consumed_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    str(payload["nonce"]),
                    str(payload.get("task_id") or ""),
                    int(payload.get("run_id") or 0),
                    str(payload.get("worker_id") or ""),
                    now_ts,
                    int(payload["expires_at"]),
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise HelperError("nonce_replayed", "Ticket nonce has already been consumed.") from exc
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def _parse_args(argv: List[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Validate signed S13 install ticket and run apt-get.")
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--ticket-stdin", action="store_true", help="Read ticket JSON from stdin")
    src.add_argument("--ticket-file", default="", help="Path to ticket JSON file")
    ap.add_argument("--key-file", default=DEFAULT_KEY_FILE)
    ap.add_argument("--consumed-db", default=DEFAULT_CONSUMED_DB)
    ap.add_argument("--apt-get", default=DEFAULT_APT_GET)
    ap.add_argument("--now", type=int, default=None, help="Override clock (non-root tests only)")
    return ap.parse_args(argv)


def _read_ticket(args: argparse.Namespace) -> Any:
    raw = sys.stdin.read() if args.ticket_stdin else Path(args.ticket_file).read_text(encoding="utf-8")
    if len(raw) > 65536:
        raise HelperError("malformed_ticket", "Ticket payload exceeds 64 KiB.")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise HelperError("malformed_ticket", "Ticket is not valid JSON.") from exc


def main(argv: List[str] | None = None) -> int:
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    as_root = os.geteuid() == 0
    # When running as root via sudo, ignore caller-supplied paths and clock overrides.
    key_path = Path(DEFAULT_KEY_FILE if as_root else args.key_file)
    db_path = Path(DEFAULT_CONSUMED_DB if as_root else args.consumed_db)
    apt_bin = DEFAULT_APT_GET if as_root else args.apt_get
    now_ts = int(time.time()) if (as_root or args.now is None) else int(args.now)

    try:
        if not os.path.isabs(apt_bin) or not os.access(apt_bin, os.X_OK):
            raise HelperError("missing_apt", f"apt-get binary is not executable: {apt_bin}")
        ticket = _read_ticket(args)
        secret_key = _load_signing_key(key_path, running_as_root=as_root)
        payload, pkg_specs = _validate_and_verify_ticket(ticket, secret_key=secret_key, now_ts=now_ts)
        _consume_nonce(db_path, payload, now_ts=now_ts)

        clean_env = {
            "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
            "DEBIAN_FRONTEND": "noninteractive",
            "LANG": "C.UTF-8",
        }
        cmd = [apt_bin, "install", "-y", "--no-install-recommends", "--", *pkg_specs]
        proc = subprocess.run(
            cmd,
            cwd="/tmp",
            env=clean_env,
            shell=False,
            timeout=MAX_TICKET_TTL_SEC,
            capture_output=True,
            text=True,
            check=False,
        )
        tail = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()[-1500:]
        result = {
            "ok": proc.returncode == 0,
            "packages": pkg_specs,
            "exit_code": int(proc.returncode),
            "output_tail": tail,
        }
        stream = sys.stdout if proc.returncode == 0 else sys.stderr
        print(_compact_json(result), file=stream)
        return 0 if proc.returncode == 0 else 1
    except HelperError as exc:
        print(_compact_json({"ok": False, "error": exc.code, "message": exc.message}), file=sys.stderr)
        return exc.exit_code
    except subprocess.TimeoutExpired:
        print(_compact_json({"ok": False, "error": "timeout", "message": "apt-get timed out."}), file=sys.stderr)
        return 124
    except OSError as exc:
        print(_compact_json({"ok": False, "error": "os_error", "message": str(exc)}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
