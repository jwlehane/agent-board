#!/usr/bin/env python3
"""board/cli.py — Thin CLI client for agent-board (HTTP API or direct local SQLite).

Works anywhere Python 3 is installed (zero external dependencies):
  - Set AGENT_BOARD_URL + AGENT_BOARD_TOKEN (or ~/.config/agent-board/worker.json)
    to talk to a remote board over HTTP/HTTPS.
  - Omit AGENT_BOARD_URL to operate directly against the local SQLite database.

Provenance:
- Assistant Involvement: Created with Google Antigravity Assistant
- Timestamp: 2026-12-05T18:52:00Z
- Origin Host: workstation
- Conversation ID: 8e542eca-25e2-4fe4-90ca-84ae01523612
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse, urlunparse
from urllib.request import Request, urlopen

from board import __version__
from board.migrations import run_migrations
from board.store import SCHEMA_PATH, BoardError, BoardStore, default_archive_days, default_db_path
from board.tokens import default_tokens_path, issue_token, list_tokens, revoke_token, update_token
from board.updater import check_for_update


def load_worker_config() -> Dict[str, Any]:
    cfg_env = os.environ.get("AGENT_BOARD_CONFIG")
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    cfg_path = Path(cfg_env) if cfg_env else (xdg / "agent-board/worker.json")
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, ValueError):
            pass
    return {}


class HTTPClient:
    def __init__(self, base_url: str, token: str):
        self.base_url = base_url.rstrip("/")
        self.token = token

    def _req(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, query: Optional[Dict[str, str]] = None) -> Any:
        url = self.base_url + path
        if query:
            clean_q = {k: v for k, v in query.items() if v is not None and v != ""}
            if clean_q:
                url += "?" + urlencode(clean_q)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = Request(url, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=20) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                err = json.loads(raw).get("error", raw)
            except ValueError:
                err = raw
            raise BoardError(f"HTTP {exc.code}: {err}", exc.code)
        except URLError as exc:
            raise BoardError(f"Connection failed ({self.base_url}): {exc.reason}", 503)


def _redact_url(raw_url: str) -> str:
    if not raw_url:
        return ""
    parsed = urlparse(raw_url)
    if parsed.username or parsed.password:
        netloc = parsed.hostname or ""
        if parsed.port:
            netloc = f"{netloc}:{parsed.port}"
        return urlunparse(parsed._replace(netloc=netloc))
    return raw_url


def _print_standup(out: Dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(out, indent=2))
        return
    c = out["counts"]
    w = out["workers"]
    print(f"=== Agent Board Standup (last {out['window_hours']}h) ===")
    print(
        f"Counts:  ready={c['ready']}  running={c['running']}  review={c['review']}  "
        f"blocked={c['blocked']}  done={c['done']}  archived={c.get('archived', 0)}"
    )
    print(f"Workers: {w['online']}/{w['total']} online ({w['paused']} paused)")
    if out.get("completed_recent"):
        print(f"\nCompleted in last {out['window_hours']}h ({len(out['completed_recent'])}):")
        for t in out["completed_recent"][:10]:
            print(f"  - [{t['id']}] ({t['role']}) {t['title']}")
    if out.get("in_review"):
        print(f"\nAwaiting Review ({len(out['in_review'])}):")
        for t in out["in_review"]:
            print(f"  - [{t['id']}] ({t['role']}) {t['title']}")
    if out.get("blocked"):
        print(f"\nBlocked ({len(out['blocked'])}):")
        for t in out["blocked"]:
            reason = t.get("block_reason") or t.get("block_kind") or ""
            print(f"  - [{t['id']}] ({t['role']}) {t['title']}{' — ' + reason if reason else ''}")


def _print_sweep(out: Dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(out, indent=2))
        return
    mode = "DRY-RUN" if out.get("dry_run") else "APPLIED"
    print(f"Stale sweep ({mode}, >{out['stale_days']}d): {out['count']} card(s) matched, {out['expired_count']} expired.")
    for t in out.get("tasks", [])[:20]:
        print(f"  - [{t['id']}] ({t['role']}) {t['title']}")


def _print_archive(out: Dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(out, indent=2))
        return
    if out.get("disabled"):
        print("Auto-archive is disabled (archive_days=0).")
        return
    mode = "DRY-RUN" if out.get("dry_run") else "APPLIED"
    print(f"Archive sweep ({mode}, >{out['archive_days']}d): {out['count']} card(s) matched, {out['archived_count']} archived.")
    for t in out.get("tasks", [])[:20]:
        print(f"  - [{t['id']}] ({t['role']}) {t['title']}")


def _print_out(data: Any, as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2))
        return
    if isinstance(data, list):
        if not data:
            print("(none)")
            return
        for item in data:
            if "title" in item:
                print(
                    f"{item['id']}  [{item['status']:<7}]  p{item.get('priority', 1)}  "
                    f"role={item.get('role', '')}  tier={item.get('tier', '')}  {item['title']}"
                )
            elif "hostname" in item:
                print(
                    f"{item['id']}  [{item['status']:<7}]  harness={item['harness']}  "
                    f"host={item['hostname']}  roles={','.join(item.get('roles', []))}  "
                    f"last={item.get('last_action', '')}"
                )
            else:
                print(json.dumps(item))
    else:
        print(json.dumps(data, indent=2))


def _print_issued_token(token: str, board_url: str, roles: str, harness: str, label: str) -> None:
    url = (board_url or os.environ.get("AGENT_BOARD_PUBLIC_URL") or "http://127.0.0.1:8731").rstrip("/")
    role_list = [r.strip() for r in (roles or "general").split(",") if r.strip()]
    primary_role = role_list[0] if role_list else "general"
    fallbacks = ",".join(role_list[1:]) if len(role_list) > 1 else ""
    worker_id = label.strip() if label and label.strip() else f"worker-{harness}"
    cmd_parts = [
        "bash worker-install.sh",
        f"--url {shlex.quote(url)}",
        f"--token {shlex.quote(token)}",
        f"--worker-id {shlex.quote(worker_id)}",
        f"--role {shlex.quote(primary_role)}",
    ]
    if fallbacks:
        cmd_parts.append(f"--fallbacks {shlex.quote(fallbacks)}")
    cmd_parts.append(f"--harness {shlex.quote(harness or 'generic')}")
    print(token)
    print()
    print("# Connect a worker with this token:")
    print(" ".join(cmd_parts))


def main(argv: Optional[List[str]] = None) -> int:
    cfg = load_worker_config()
    p = argparse.ArgumentParser(prog="agent-board", description="Vendor-agnostic multi-agent Kanban CLI")
    p.add_argument("--url", default=os.environ.get("AGENT_BOARD_URL") or cfg.get("board_url", ""), help="Remote board URL")
    p.add_argument("--token", default=os.environ.get("AGENT_BOARD_TOKEN") or cfg.get("token", ""), help="Scoped bearer token")
    p.add_argument("--db", default=os.environ.get("AGENT_BOARD_DB"), help="Local SQLite path (when --url is unset)")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    sub = p.add_subparsers(dest="cmd", required=True)

    sp_list = sub.add_parser("list", help="List tasks")
    sp_list.add_argument("--status", default=None)
    sp_list.add_argument("--role", default=None)
    sp_list.add_argument("--include-archived", action="store_true", help="Include archived tasks when listing all statuses")

    sp_add = sub.add_parser("add", help="Create a new task")
    sp_add.add_argument("title")
    sp_add.add_argument("--body", default="")
    sp_add.add_argument("--role", default="general")
    sp_add.add_argument("--tier", default="notify", choices=["silent", "notify", "gate"])
    sp_add.add_argument("--priority", type=int, default=1)
    sp_add.add_argument("--repo", default="")
    sp_add.add_argument("--acceptance", default="")

    sp_show = sub.add_parser("show", help="Show task details")
    sp_show.add_argument("task_id")

    sp_next = sub.add_parser("next", help="Atomically claim the next ready task")
    sp_next.add_argument("--role", default="")
    sp_next.add_argument("--roles", default="", help="Comma-separated ordered roles/fallbacks")
    sp_next.add_argument("--harness", default=cfg.get("harness", "cli"))
    sp_next.add_argument("--worker-id", default=cfg.get("worker_id", ""))

    sp_hb = sub.add_parser("heartbeat", help="Extend claim lease on a running task")
    sp_hb.add_argument("task_id")
    sp_hb.add_argument("--run-id", type=int, default=None)

    sp_cmt = sub.add_parser("comment", help="Add a comment to a task")
    sp_cmt.add_argument("task_id")
    sp_cmt.add_argument("body")

    sp_ho = sub.add_parser("handoff", help="Submit structured handoff for review")
    sp_ho.add_argument("task_id")
    sp_ho.add_argument("--observation", required=True)
    sp_ho.add_argument("--conclusion", required=True)
    sp_ho.add_argument("--logic-chain", default="")
    sp_ho.add_argument("--caveats", default="")
    sp_ho.add_argument("--verification-method", default="")
    sp_ho.add_argument("--artifacts", default="")
    sp_ho.add_argument("--run-id", type=int, default=None)

    sp_done = sub.add_parser("complete", help="Mark task done")
    sp_done.add_argument("task_id")
    sp_done.add_argument("--evidence", default="")
    sp_done.add_argument("--run-id", type=int, default=None)

    sp_blk = sub.add_parser("block", help="Mark task blocked")
    sp_blk.add_argument("task_id")
    sp_blk.add_argument("--kind", default="needs_input", choices=["dependency", "needs_input", "capability", "transient"])
    sp_blk.add_argument("--reason", required=True)
    sp_blk.add_argument("--run-id", type=int, default=None)

    sp_unblk = sub.add_parser("unblock", help="Return blocked/review task to ready")
    sp_unblk.add_argument("task_id")
    sp_unblk.add_argument("--note", default="")

    sp_app = sub.add_parser("approve", help="Approve gate-tier or review task (admin)")
    sp_app.add_argument("task_id")
    sp_app.add_argument("--note", default="")

    sub.add_parser("workers", help="List connected worker nodes")
    sp_st = sub.add_parser("standup", help="Show daily standup digest of recent completions and active work")
    sp_st.add_argument("--hours", type=int, default=24, help="Lookback window in hours (default 24)")
    sp_sw = sub.add_parser("sweep", help="Find or expire untouched stale ready tasks")
    sp_sw.add_argument("--stale-days", type=int, default=10, help="Age threshold in days (default 10)")
    sp_sw.add_argument("--apply", action="store_true", help="Expire stale cards to blocked (default: dry-run)")
    sp_arch = sub.add_parser("archive", help="Archive a task or sweep old done tasks to archived")
    sp_arch.add_argument("task_id", nargs="?", default=None, help="Optional single task ID to archive immediately")
    sp_arch.add_argument("--reason", default="", help="Archive reason (for single-task archive)")
    sp_arch.add_argument("--older-than", type=int, default=None, help="Bulk-archive done tasks older than N days (default: AGENT_BOARD_ARCHIVE_DAYS / 7)")
    sp_arch.add_argument("--apply", action="store_true", help="Apply bulk archive (default: dry-run)")
    sp_unarch = sub.add_parser("unarchive", help="Restore an archived task to done or ready")
    sp_unarch.add_argument("task_id")
    sp_unarch.add_argument("--to", choices=["done", "ready"], default="done", help="Target status (default: done)")
    sp_unarch.add_argument("--note", default="")
    sub.add_parser("doctor", help="Run environment, config, and connectivity diagnostics (redacts secrets)")

    sp_mig = sub.add_parser("migrate", help="Apply pending SQLite schema migrations")
    sp_mig.add_argument("--dry-run", action="store_true", help="Show pending migrations without modifying the database")

    sp_upd = sub.add_parser("update", help="Pull latest release, run migrations, and restart services")
    sp_upd.add_argument("--force", action="store_true", help="Proceed even if the git working tree has uncommitted changes")

    sp_whb = sub.add_parser("worker-heartbeat", help="Report worker liveness and pull desired config")
    sp_whb.add_argument("--worker-id", required=True)
    sp_whb.add_argument("--hostname", default="")
    sp_whb.add_argument("--harness", default="custom")
    sp_whb.add_argument("--roles", default="general")
    sp_whb.add_argument("--fallbacks", default="")
    sp_whb.add_argument("--status", default="idle")
    sp_whb.add_argument("--task-id", default=None)
    sp_whb.add_argument("--last-action", default="")
    sp_whb.add_argument("--mem-avail-mb", type=int, default=None)
    sp_whb.add_argument("--meta-json", default="", help="Optional JSON object of host guardrail telemetry")

    sp_tok = sub.add_parser("token", help="Manage scoped tokens (local or admin HTTP)")
    tok_sub = sp_tok.add_subparsers(dest="tok_cmd", required=True)
    t_iss = tok_sub.add_parser("issue")
    t_iss.add_argument("--roles", default="general")
    t_iss.add_argument("--harness", default="generic")
    t_iss.add_argument("--label", default="")
    t_iss.add_argument("--admin", action="store_true")
    tok_sub.add_parser("list")
    t_upd = tok_sub.add_parser("update")
    t_upd.add_argument("prefix")
    t_upd.add_argument("--roles", default=None)
    t_upd.add_argument("--harness", default=None)
    t_upd.add_argument("--label", default=None)
    t_adm = t_upd.add_mutually_exclusive_group()
    t_adm.add_argument("--admin", dest="admin", action="store_true", default=None)
    t_adm.add_argument("--no-admin", dest="admin", action="store_false")
    t_rev = tok_sub.add_parser("revoke")
    t_rev.add_argument("prefix")

    args = p.parse_args(argv)
    try:
        if args.cmd == "migrate":
            db_p = Path(args.db) if args.db else default_db_path()
            res = run_migrations(db_p, SCHEMA_PATH, dry_run=args.dry_run)
            if args.as_json:
                print(json.dumps(res, indent=2))
            else:
                if args.dry_run:
                    pending = res.get("pending", [])
                    print(f"SQLite schema version: v{res['current_version']} (dry-run)")
                    if pending:
                        print("Pending migrations:")
                        for m in pending:
                            print(f"  v{m['version']}: {m['name']}")
                    else:
                        print("No pending migrations.")
                else:
                    applied = res.get("applied", [])
                    if res.get("backup_path"):
                        print(f"Backup created: {res['backup_path']}")
                    if applied:
                        for m in applied:
                            print(f"Applied v{m['version']}: {m['name']}")
                    else:
                        print("Database schema is already up to date.")
                    print(f"Current schema version: v{res['current_version']}")
            return 0

        if args.cmd == "update":
            update_script = Path(__file__).resolve().parent.parent / "update.sh"
            if not update_script.is_file():
                raise BoardError(f"Update script not found: {update_script}", 404)
            cmd = ["bash", str(update_script)]
            if args.force:
                cmd.append("--force")
            proc = subprocess.run(cmd)
            return proc.returncode

        if args.cmd == "doctor":
            db_p = Path(args.db) if args.db else default_db_path()
            tok_p = default_tokens_path()
            tok_mode = oct(stat.S_IMODE(tok_p.stat().st_mode)) if tok_p.is_file() else None
            safe_url = _redact_url(args.url) if args.url else ""
            probe_url = (safe_url or "http://127.0.0.1:8731").rstrip("/")
            health_ok = False
            health_detail = ""
            try:
                raw_probe = (args.url or "http://127.0.0.1:8731").rstrip("/")
                with urlopen(Request(raw_probe + "/health", method="GET"), timeout=3) as resp:
                    health_detail = resp.read().decode("utf-8", errors="replace").strip()
                    health_ok = resp.status == 200
            except Exception as exc:
                health_detail = str(exc)

            found_bins = [
                b for b in ("claude", "agy", "agy-headless", "codex", "aider", "opencode", "muse", "cloudflared", "tailscale")
                if shutil.which(b)
            ]
            upd = check_for_update(__version__)
            arch_days = default_archive_days()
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
                "worker_config_loaded": bool(cfg),
                "update": upd,
            }
            if args.as_json:
                print(json.dumps(report, indent=2))
            else:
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
                if upd.get("disabled"):
                    print("  Updates:       disabled (AGENT_BOARD_NO_UPDATE_CHECK)")
                elif upd.get("update_available"):
                    print(f"  Updates:       v{upd['latest']} available -> {upd.get('url', '')} (run: agent-board update)")
                elif upd.get("checked"):
                    print(f"  Updates:       up to date (latest v{upd.get('latest')})")
                else:
                    print("  Updates:       check skipped (offline or unavailable)")
            return 0

        if args.url:
            client = HTTPClient(args.url, args.token)
            if args.cmd == "list":
                q = {"status": args.status, "role": args.role}
                if args.include_archived:
                    q["include_archived"] = "1"
                res = client._req("GET", "/api/tasks", query=q)
                _print_out(res.get("tasks", []), args.as_json)
            elif args.cmd == "add":
                res = client._req(
                    "POST",
                    "/api/tasks",
                    {
                        "title": args.title,
                        "body": args.body,
                        "role": args.role,
                        "tier": args.tier,
                        "priority": args.priority,
                        "repo": args.repo,
                        "acceptance": args.acceptance,
                    },
                )
                _print_out(res.get("task"), args.as_json)
            elif args.cmd == "show":
                _print_out(client._req("GET", f"/api/tasks/{quote(args.task_id, safe='')}"), args.as_json)
            elif args.cmd == "next":
                role_list = [r.strip() for r in args.roles.split(",") if r.strip()] if args.roles else ([args.role] if args.role else None)
                payload: Dict[str, Any] = {"harness": args.harness, "worker_id": args.worker_id}
                if role_list:
                    payload["roles"] = role_list
                res = client._req("POST", "/api/tasks/next", payload)
                _print_out(res.get("task") or {}, args.as_json)
            elif args.cmd == "heartbeat":
                _print_out(client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/heartbeat", {"run_id": args.run_id}), args.as_json)
            elif args.cmd == "comment":
                _print_out(client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/comment", {"body": args.body}), args.as_json)
            elif args.cmd == "handoff":
                _print_out(
                    client._req(
                        "POST",
                        f"/api/tasks/{quote(args.task_id, safe='')}/handoff",
                        {
                            "observation": args.observation,
                            "conclusion": args.conclusion,
                            "logic_chain": args.logic_chain,
                            "caveats": args.caveats,
                            "verification_method": args.verification_method,
                            "artifacts": args.artifacts,
                            "run_id": args.run_id,
                        },
                    ),
                    args.as_json,
                )
            elif args.cmd == "complete":
                _print_out(
                    client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/complete", {"evidence": args.evidence, "run_id": args.run_id}),
                    args.as_json,
                )
            elif args.cmd == "block":
                _print_out(
                    client._req(
                        "POST",
                        f"/api/tasks/{quote(args.task_id, safe='')}/block",
                        {"kind": args.kind, "reason": args.reason, "run_id": args.run_id},
                    ),
                    args.as_json,
                )
            elif args.cmd == "unblock":
                _print_out(client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/unblock", {"note": args.note}), args.as_json)
            elif args.cmd == "approve":
                _print_out(client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/approve", {"note": args.note}), args.as_json)
            elif args.cmd == "workers":
                res = client._req("GET", "/api/workers")
                _print_out(res.get("workers", []), args.as_json)
            elif args.cmd == "standup":
                res = client._req("GET", "/api/standup", query={"hours": str(args.hours)})
                _print_standup(res, args.as_json)
            elif args.cmd == "sweep":
                res = client._req("POST", "/api/maintenance/sweep", {"stale_days": args.stale_days, "apply": bool(args.apply)})
                _print_sweep(res, args.as_json)
            elif args.cmd == "archive":
                if args.task_id:
                    res = client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/archive", {"reason": args.reason})
                    _print_out(res, args.as_json)
                else:
                    payload_arch: Dict[str, Any] = {"apply": bool(args.apply)}
                    if args.older_than is not None:
                        payload_arch["archive_days"] = args.older_than
                    res = client._req("POST", "/api/maintenance/archive", payload_arch)
                    _print_archive(res, args.as_json)
            elif args.cmd == "unarchive":
                res = client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/unarchive", {"status": args.to, "note": args.note})
                _print_out(res, args.as_json)
            elif args.cmd == "worker-heartbeat":
                hb_payload: Dict[str, Any] = {
                    "worker_id": args.worker_id,
                    "hostname": args.hostname,
                    "harness": args.harness,
                    "roles": [r.strip() for r in args.roles.split(",") if r.strip()],
                    "fallbacks": [r.strip() for r in args.fallbacks.split(",") if r.strip()],
                    "status": args.status,
                    "current_task_id": args.task_id,
                    "last_action": args.last_action,
                    "mem_avail_mb": args.mem_avail_mb,
                }
                if args.meta_json:
                    try:
                        parsed_meta = json.loads(args.meta_json)
                        if isinstance(parsed_meta, dict):
                            hb_payload["meta"] = parsed_meta
                    except ValueError:
                        raise BoardError("Invalid JSON for --meta-json.", 400)
                res = client._req("POST", "/api/workers/heartbeat", hb_payload)
                _print_out(res.get("worker"), args.as_json)
            elif args.cmd == "token":
                if args.tok_cmd == "issue":
                    res = client._req(
                        "POST",
                        "/api/tokens",
                        {"roles": args.roles, "harness": args.harness, "label": args.label, "admin": args.admin},
                    )
                    if args.as_json:
                        print(json.dumps(res, indent=2))
                    else:
                        _print_issued_token(res["token"], args.url, args.roles, args.harness, args.label)
                elif args.tok_cmd == "list":
                    res = client._req("GET", "/api/tokens")
                    _print_out(res.get("tokens", []), args.as_json)
                elif args.tok_cmd == "update":
                    payload: Dict[str, Any] = {}
                    if args.roles is not None:
                        payload["roles"] = args.roles
                    if args.harness is not None:
                        payload["harness"] = args.harness
                    if args.label is not None:
                        payload["label"] = args.label
                    if args.admin is not None:
                        payload["admin"] = args.admin
                    res = client._req("PATCH", f"/api/tokens/{quote(args.prefix, safe='')}", payload)
                    _print_out(res.get("token", res), args.as_json)
                elif args.tok_cmd == "revoke":
                    _print_out(client._req("DELETE", f"/api/tokens/{quote(args.prefix, safe='')}"), args.as_json)
        else:
            store = BoardStore(args.db)
            if args.cmd == "list":
                _print_out(
                    store.list_tasks(status=args.status, role=args.role, include_archived=bool(args.include_archived)),
                    args.as_json,
                )
            elif args.cmd == "add":
                _print_out(
                    store.create_task(args.title, args.body, args.role, args.tier, args.priority, args.repo, args.acceptance),
                    args.as_json,
                )
            elif args.cmd == "show":
                _print_out(store.get_task_detail(args.task_id), args.as_json)
            elif args.cmd == "next":
                roles = [r.strip() for r in args.roles.split(",") if r.strip()] if args.roles else ([args.role] if args.role else ["*"])
                _print_out(store.claim_next(roles, args.harness, args.worker_id, allow_gate=True) or {}, args.as_json)
            elif args.cmd == "heartbeat":
                _print_out(store.heartbeat_task(args.task_id, run_id=args.run_id), args.as_json)
            elif args.cmd == "comment":
                _print_out(store.add_comment(args.task_id, "local-cli", args.body), args.as_json)
            elif args.cmd == "handoff":
                _print_out(
                    store.handoff_task(
                        args.task_id,
                        "local-cli",
                        "cli",
                        args.observation,
                        args.conclusion,
                        args.logic_chain,
                        args.caveats,
                        args.verification_method,
                        args.artifacts,
                        args.run_id,
                    ),
                    args.as_json,
                )
            elif args.cmd == "complete":
                _print_out(store.complete_task(args.task_id, "local-cli", args.evidence, args.run_id, is_admin=True), args.as_json)
            elif args.cmd == "block":
                _print_out(store.block_task(args.task_id, "local-cli", args.kind, args.reason, args.run_id), args.as_json)
            elif args.cmd == "unblock":
                _print_out(store.unblock_or_requeue(args.task_id, "local-cli", args.note), args.as_json)
            elif args.cmd == "approve":
                _print_out(store.approve_task(args.task_id, "local-cli", note=args.note), args.as_json)
            elif args.cmd == "workers":
                _print_out(store.list_workers(), args.as_json)
            elif args.cmd == "standup":
                _print_standup(store.standup_summary(hours=args.hours), args.as_json)
            elif args.cmd == "sweep":
                _print_sweep(store.sweep_stale_tasks(stale_days=args.stale_days, apply=bool(args.apply)), args.as_json)
            elif args.cmd == "archive":
                if args.task_id:
                    _print_out(store.archive_task(args.task_id, "local-cli", args.reason, is_admin=True), args.as_json)
                else:
                    _print_archive(
                        store.archive_done_tasks(archive_days=args.older_than, apply=bool(args.apply)),
                        args.as_json,
                    )
            elif args.cmd == "unarchive":
                _print_out(store.unarchive_task(args.task_id, "local-cli", args.to, args.note), args.as_json)
            elif args.cmd == "worker-heartbeat":
                meta_obj: Optional[Dict[str, Any]] = None
                if args.meta_json:
                    try:
                        parsed_meta = json.loads(args.meta_json)
                        if isinstance(parsed_meta, dict):
                            meta_obj = parsed_meta
                    except ValueError:
                        raise BoardError("Invalid JSON for --meta-json.", 400)
                _print_out(
                    store.worker_heartbeat(
                        args.worker_id,
                        args.hostname or "localhost",
                        args.harness,
                        [r.strip() for r in args.roles.split(",") if r.strip()],
                        [r.strip() for r in args.fallbacks.split(",") if r.strip()],
                        args.status,
                        args.task_id,
                        args.last_action,
                        args.mem_avail_mb,
                        meta=meta_obj,
                    ),
                    args.as_json,
                )
            elif args.cmd == "token":
                if args.tok_cmd == "issue":
                    res = issue_token(args.roles, args.harness, args.label, args.admin)
                    if args.as_json:
                        print(json.dumps(res, indent=2))
                    else:
                        _print_issued_token(res["token"], args.url, args.roles, args.harness, args.label)
                elif args.tok_cmd == "list":
                    _print_out(list_tokens(), args.as_json)
                elif args.tok_cmd == "update":
                    try:
                        updated = update_token(
                            args.prefix,
                            roles=args.roles,
                            admin=args.admin,
                            label=args.label,
                            harness=args.harness,
                        )
                    except ValueError as exc:
                        raise BoardError(str(exc), 400) from exc
                    if updated is None:
                        raise BoardError(f"Token '{args.prefix}' not found.", 404)
                    _print_out(updated, args.as_json)
                elif args.tok_cmd == "revoke":
                    n_rev = revoke_token(args.prefix)
                    if n_rev:
                        store.revoke_oauth_by_parent_prefix(args.prefix)
                    _print_out({"revoked": n_rev}, args.as_json)
        return 0
    except BoardError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
