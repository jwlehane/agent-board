#!/usr/bin/env python3
"""board/doctor.py — Environment, config, CLI version & connectivity diagnostics (stdlib only)."""

from __future__ import annotations

import json
import platform
import re
import shutil
import sqlite3
import stat
import subprocess
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.request import Request, urlopen

from board import __version__
from board.store import default_archive_days, default_db_path
from board.tokens import default_tokens_path, list_tokens
from board.updater import check_for_update

DETECTED_CLIS: Tuple[str, ...] = (
    "claude",
    "agy",
    "agy-headless",
    "gemini",
    "codex",
    "grok",
    "aider",
    "opencode",
    "muse",
    "cloudflared",
    "tailscale",
)
_SEMVER_RE = re.compile(r"(?<![A-Za-z0-9])v?(\d+)\.(\d+)\.(\d+)\b")
AGENTVIEW_MIN_VER: Tuple[int, int, int] = (1, 6, 1)
HUB_MIN_VER: Tuple[int, int, int] = (1, 6, 2)


def parse_agy_version(raw: str) -> Optional[Tuple[int, int, int]]:
    """Extract the first X.Y.Z semver tuple from `agy --version` output."""
    match = _SEMVER_RE.search(str(raw or ""))
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def probe_agy_cli() -> Dict[str, Any]:
    """Check installed Antigravity CLI version for `--hub` and `agentview` support."""
    bin_name = "agy" if shutil.which("agy") else ("agy-headless" if shutil.which("agy-headless") else None)
    if not bin_name:
        return {
            "found": False,
            "binary": None,
            "version": None,
            "supports_agentview": False,
            "supports_hub": False,
            "update_hint": "",
        }
    bin_path = shutil.which(bin_name) or bin_name
    ver_str: Optional[str] = None
    ver_tuple: Optional[Tuple[int, int, int]] = None
    try:
        proc = subprocess.run([bin_path, "--version"], capture_output=True, text=True, timeout=3, check=False)
        combined = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
        ver_tuple = parse_agy_version(combined)
        if ver_tuple:
            ver_str = ".".join(str(n) for n in ver_tuple)
    except Exception:
        ver_tuple = None
    return {
        "found": True,
        "binary": bin_name,
        "version": ver_str,
        "supports_agentview": bool(ver_tuple and ver_tuple >= AGENTVIEW_MIN_VER),
        "supports_hub": bool(ver_tuple and ver_tuple >= HUB_MIN_VER),
        "update_hint": "agy update" if (ver_tuple and ver_tuple < HUB_MIN_VER) else "",
    }


def run_doctor(
    args: Any,
    cfg: Dict[str, Any],
    *,
    redact_url_fn: Callable[[str], str],
    local_listen_url_fn: Callable[[], str],
    is_desk_install_fn: Callable[[], bool],
    desk_update_steps: str,
) -> int:
    """Execute `agent-board doctor` and return process exit code (0)."""
    db_p = Path(args.db) if args.db else default_db_path()
    tok_p = default_tokens_path()
    tok_mode = oct(stat.S_IMODE(tok_p.stat().st_mode)) if tok_p.is_file() else None
    safe_url = redact_url_fn(args.url) if args.url else ""
    probe_url = (safe_url or local_listen_url_fn()).rstrip("/")
    health_ok = False
    health_detail = ""
    try:
        raw_probe = (args.url or local_listen_url_fn()).rstrip("/")
        with urlopen(Request(raw_probe + "/health", method="GET"), timeout=3) as resp:
            health_detail = resp.read().decode("utf-8", errors="replace").strip()
            health_ok = resp.status == 200
    except Exception as exc:
        health_detail = str(exc)

    found_bins = [b for b in DETECTED_CLIS if shutil.which(b)]
    agy_cli = probe_agy_cli()
    upd = check_for_update(__version__, force=bool(args.refresh))
    arch_days = default_archive_days()
    checks: List[Dict[str, Any]] = []
    checks_error = ""
    if db_p.is_file():
        try:
            conn_d = sqlite3.connect(f"file:{db_p}?mode=ro", uri=True, timeout=5.0)
            try:
                conn_d.row_factory = sqlite3.Row
                has_tbl = conn_d.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='health_checks'"
                ).fetchone()
                if has_tbl:
                    checks = [dict(r) for r in conn_d.execute("SELECT * FROM health_checks ORDER BY name")]
            finally:
                conn_d.close()
        except sqlite3.Error as exc:
            checks_error = str(exc)

    report = {
        "version": __version__,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "board_url": safe_url or "(local sqlite mode)",
        "token_configured": bool(args.token),
        "db_path": str(db_p),
        "db_exists": db_p.is_file(),
        "tokens_path": str(tok_p),
        "tokens_exists": tok_p.is_file(),
        "tokens_mode": tok_mode,
        "tokens_count": len(list_tokens(tok_p)) if tok_p.is_file() else 0,
        "archive_days": arch_days,
        "health_url": probe_url + "/health",
        "health_ok": health_ok,
        "health_detail": health_detail[:200],
        "detected_binaries": found_bins,
        "agy_cli": agy_cli,
        "worker_config_loaded": bool(cfg),
        "update": upd,
        "checks": checks,
        "checks_error": checks_error,
    }
    if args.as_json:
        print(json.dumps(report, indent=2))
        return 0

    print(f"agent-board doctor (v{report['version']})")
    print(f"  Python / OS:   {report['python']} / {report['platform']}")
    print(f"  Board URL:     {report['board_url']} (token={'set (redacted)' if report['token_configured'] else 'not set'})")
    print(f"  Health Check:  {'OK' if health_ok else 'UNREACHABLE'} ({report['health_url']})")
    if not health_ok:
        print(f"                 {report['health_detail']}")
    print(f"  SQLite DB:     {report['db_path']} ({'exists' if report['db_exists'] else 'not created yet'})")
    print(f"  Tokens File:   {report['tokens_path']} ({report['tokens_count']} issued, mode={tok_mode or 'n/a'})")
    print(f"  Auto-Archive:  {f'{arch_days}d' if arch_days > 0 else 'disabled (0)'} (AGENT_BOARD_ARCHIVE_DAYS)")
    print(f"  Detected CLIs: {', '.join(found_bins) if found_bins else '(none on PATH)'}")
    if agy_cli["found"]:
        ver_lbl = f"v{agy_cli['version']}" if agy_cli["version"] else "unknown version"
        if agy_cli["supports_hub"]:
            print(f"  Antigravity:   {agy_cli['binary']} {ver_lbl} (--hub & agentview ready)")
        elif agy_cli["supports_agentview"]:
            print(f"  Antigravity:   {agy_cli['binary']} {ver_lbl} (agentview ready; run '{agy_cli['update_hint']}' for --hub v1.6.2+)")
        elif agy_cli["update_hint"]:
            print(f"  Antigravity:   {agy_cli['binary']} {ver_lbl} (run '{agy_cli['update_hint']}' for --hub & agentview)")
        else:
            print(f"  Antigravity:   {agy_cli['binary']} ({ver_lbl})")
    if checks_error:
        print(f"  Board checks:  could not read them ({checks_error})")
    elif not checks:
        print("  Board checks:  none recorded (agent-board backup / drill, or the desk profile's timers)")
    for c in checks:
        age = max(0, int(time.time()) - int(c.get("checked_at") or 0))
        overdue = bool(c.get("max_age_sec")) and age > int(c["max_age_sec"])
        state = "FAILED" if not c.get("ok") else ("OVERDUE" if overdue else "OK")
        label_c = str(c.get("label") or c["name"]) + ":"
        print(f"  {label_c:<16}{state} ({age // 3600}h ago) {str(c.get('detail') or '')[:100]}")
    if upd.get("disabled"):
        print("  Updates:       disabled (AGENT_BOARD_NO_UPDATE_CHECK)")
    elif upd.get("update_available"):
        how = desk_update_steps if is_desk_install_fn() else "agent-board update"
        print(f"  Updates:       v{upd['latest']} available -> {upd.get('url', '')} (run: {how})")
    elif upd.get("checked"):
        print(f"  Updates:       up to date (latest v{upd.get('latest')})")
    else:
        print("  Updates:       check skipped (offline or unavailable)")
    return 0
