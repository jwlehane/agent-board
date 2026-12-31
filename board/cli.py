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

import argparse, getpass, json, os, platform, shlex, shutil, socket, sqlite3, stat, subprocess, sys, time
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlparse, urlunparse
from urllib.request import Request, urlopen

from board import __version__, backup as backup_mod, collaboration as collab_mod, demo as demo_mod, hygiene_and_reroute as hr_mod, public_check, reliability as rel_mod, sessions as sessions_mod, worker_auth as worker_auth_mod
from board.discovery import DEFAULT_DISCOVERY_PORT, DEFAULT_HTTP_PORT, default_pending_enroll_path, default_worker_config_path, discover_boards, parse_discovery_ports, write_secure_json
from board.doctor import run_doctor
from board.federation_routes import add_federation_subparsers, run_federation_cli
from board.importer import parse_sprint_plan
from board.migrations import run_migrations
from board.notification_routes import add_notify_subparser, run_notify_cli
from board.onboarding import clear_demo_or_setup
from board.playbook_routes import add_playbook_subparsers, run_playbook_cli
from board.store import SCHEMA_PATH, BoardError, BoardStore, default_archive_days, default_db_path
from board.swarms import add_swarm_subparsers, run_swarm_cli
from board.tokens import (
    DEFAULT_INVITE_TTL_SEC, confirm_human_issuance, create_invite, default_tokens_path, is_human,
    issue_token, list_invites, list_tokens, resolve_token, revoke_invite, revoke_token, update_token,
)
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


def _print_today(out: Dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(out, indent=2))
        return
    top = out.get("top") or []
    print("=== Today ===")
    if not top:
        print(out.get("message") or "Nothing needs you right now.")
        return
    if out.get("message"):
        print(out["message"])
    for it in top:
        cards = it.get("task_ids") or []
        ref = f" [{cards[0]}]" if len(cards) == 1 else (f" [{len(cards)} cards]" if cards else "")
        print(f"{it['rank']}. ({it['tier']}) {it['title']}{ref}")
        print(f"   {it['why']}")
        if (it.get("action") or {}).get("label"):
            print(f"   -> {it['action']['label']}")
    more = len(out.get("more") or [])
    if more:
        print(f"... and {more} more (agent-board --json today for all).")


def _print_demo(out: Dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(out, indent=2))
        return
    print(f"Loaded the {out.get('business', 'business')} demo: {out.get('seeded_tasks', 0)} cards, "
          f"{out.get('seeded_workers', 0)} agents.")
    print("Open the board on your phone: Today lists what needs you. Walkthrough: docs/demo-walkthrough.md")


def _print_demo_clear(out: Dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(out, indent=2))
        return
    if out.get("scope") == "setup":
        print(f"Archived {out.get('archived_tasks', 0)} completed setup-wizard card(s).")
        return
    lanes = out.get("removed_lanes") or []
    lane_note = f", {len(lanes)} empty demo lane(s)" if lanes else ""
    print(f"Cleared demo data: {out.get('removed_tasks', 0)} card(s), {out.get('removed_workers', 0)} demo worker(s){lane_note}.")


def _print_import(out: Dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(out, indent=2))
        return
    mode = "DRY RUN, nothing written" if out.get("dry_run") else "imported"
    print(f"Plan '{out.get('plan')}': {len(out['created'])} new card(s), {len(out['skipped'])} already on the board ({mode}).")
    if out.get("lanes_created"):
        print(f"New lanes: {', '.join(out['lanes_created'])}")
    for t in out["created"]:
        tag = f" for:{t['assigned_harness']}" if t.get("assigned_harness") else ""
        print(f"  + [{t['id']}] ({t['lane']}, {t['tier']}, p{t['priority']}{tag}) {t['title']}")
    for t in out["skipped"]:
        print(f"  = [{t['task_id']}] ({t['lane']}) {t['title']}: {t['reason']}")
    for w in out.get("warnings") or []:
        print(f"Warning: {w}", file=sys.stderr)


def _read_plan_file(path: str) -> str:
    if path == "-":
        return sys.stdin.read()
    try:
        return Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise BoardError(f"Cannot read plan file '{path}': {exc}", 400) from exc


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


def _assignment_label(item: Dict[str, Any]) -> str:
    if item.get("assigned_worker"):
        return f"  for=worker:{item['assigned_worker']}"
    if item.get("assigned_harness"):
        return f"  for=any:{item['assigned_harness']}"
    return ""


def _print_warnings(data: Any) -> None:
    warnings = data.get("warnings") if isinstance(data, dict) else None
    for w in warnings or []:
        print(f"Warning: {w}", file=sys.stderr)


def _local_human_approver(token: str) -> Dict[str, Any]:
    """Resolve a human approver for local (direct SQLite) approvals.

    Local mode skips the HTTP server, so this is where the human check happens.
    Raw tokens are never stored on disk (only hashes), so an agent sharing this
    machine cannot read one; it has to be typed or passed by the person.
    """
    tok_path = default_tokens_path()
    ident = resolve_token(token, tok_path) if token else None
    if ident is None and sys.stdin.isatty():
        typed = getpass.getpass("Human approver token (abt_...): ").strip()
        ident = resolve_token(typed, tok_path) if typed else None
    if not is_human(ident):
        raise BoardError(
            "Approving needs a human approver token. Pass it with --token (or type it when prompted). "
            "Get one by opening an approver link: run 'agent-board token invite' in a terminal on the server.",
            403,
        )
    return ident  # type: ignore[return-value]


def _print_lanes(data: Dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2))
        return
    lanes = data.get("lanes") or []
    print("Lanes:")
    if not lanes:
        print("  (none defined)")
    for ln in lanes:
        aliases = f"  aliases={','.join(ln['aliases'])}" if ln.get("aliases") else ""
        flag = "  NO WORKER ONLINE" if ln.get("uncovered") else ""
        print(
            f"  {ln['name']:<16} ready={ln.get('ready_cards', 0):<3} workers={ln.get('online_workers', 0):<3}"
            f" tier={ln.get('default_tier', 'notify')}{aliases}{flag}"
        )


def _print_agent_types(data: Dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(data, indent=2))
        return
    types = data.get("harnesses") or []
    print("Agent types:")
    for h in types:
        print(
            f"  {h['id']:<16} kind={h.get('agent_type', 'cli'):<5} online={h.get('online_workers', 0):<3}"
            f" idle={h.get('idle_workers', 0):<3} waiting={h.get('waiting_cards', 0):<3} {h.get('name', '')}"
        )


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
                    f"role={item.get('role', '')}  tier={item.get('tier', '')}{_assignment_label(item)}  {item['title']}"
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


def _local_board_url() -> str:
    public = (os.environ.get("AGENT_BOARD_PUBLIC_URL") or "").strip().rstrip("/")
    if public:
        return public
    host = (os.environ.get("AGENT_BOARD_HOST") or "127.0.0.1").strip()
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    return f"http://{host}:{os.environ.get('AGENT_BOARD_PORT') or 8731}"


def _local_listen_url() -> str:
    """Where this machine's board listens (AGENT_BOARD_HOST/PORT), not its public address."""
    host = (os.environ.get("AGENT_BOARD_HOST") or "127.0.0.1").strip()
    if host in ("0.0.0.0", "::", ""):
        host = "127.0.0.1"
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"http://{host}:{os.environ.get('AGENT_BOARD_PORT') or 8731}"


def _board_answers(url: str, timeout: float = 2.0) -> bool:
    try:
        with urlopen(Request(url.rstrip("/") + "/health", method="GET"), timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def _fmt_utc(ts: Any) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(ts)))
    except (TypeError, ValueError):
        return "unknown time"


DESK_UPDATE_STEPS = "git pull --ff-only in the checkout you installed from, then sudo bash install.sh --profile desk"
DESK_UPDATE_HINT = (
    "This is a desk install: 'agent-board update' is for the personal install. "
    "To update a desk: " + DESK_UPDATE_STEPS + " (see docs/runbook.md)."
)


def _is_desk_install() -> bool:
    return os.environ.get("AGENT_BOARD_PROFILE", "").strip().lower() == "desk"


def _print_invite(res: Dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(res, indent=2))
        return
    rec = res.get("record") or {}
    hours = max(1, round((int(rec.get("expires_at") or 0) - int(rec.get("created_at") or 0)) / 3600))
    scope = "all lanes" if "*" in (rec.get("roles") or []) else ", ".join(rec.get("roles") or [])
    print(f"Approver link for '{rec.get('label') or 'approver'}' ({scope}; works once; expires in {hours}h):")
    print(f"  {res['url']}")
    print("Open it on the phone or browser this person will approve from. It creates their human approver")
    print("token right there, and the browser offers to save it in a password manager.")
    print(f"If that is not the board's address, open the board and add #invite={res['code']} to the end of it.")


def _print_invites(invites: List[Dict[str, Any]], as_json: bool) -> None:
    if as_json:
        print(json.dumps(invites, indent=2))
        return
    if not invites:
        print("No approver links.")
        return
    now = int(time.time())
    for inv in invites:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(int(inv.get("created_at") or 0)))
        extra = ""
        if inv["state"] == "pending":
            extra = f" expires in {max(0, int(inv['expires_at']) - now) // 3600}h"
        elif inv["state"] == "used":
            extra = f" -> {inv.get('used_by')}"
        print(f"{inv['id']}  {inv['state']:<8} {inv.get('label') or '-':<16} by {inv.get('created_by') or '-'} {when}{extra}")


def _detect_mem_avail_mb() -> Optional[int]:
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 2 and parts[1].isdigit():
                    return int(parts[1]) // 1024
    except OSError:
        pass
    return None


def _save_enrolled_worker_config(
    config_path: Path,
    *,
    board_url: str,
    token: str,
    worker_id: str,
    roles: List[str],
    fallbacks: List[str],
    harness: str,
    repo_dir: str = "",
) -> Path:
    existing: Dict[str, Any] = {}
    if config_path.is_file():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing = loaded
        except (OSError, ValueError):
            existing = {}
    data = dict(existing)
    data.update(
        {
            "board_url": board_url.rstrip("/"),
            "token": token,
            "worker_id": worker_id,
            "roles": roles or ["general"],
            "fallbacks": fallbacks or [],
            "harness": harness or "custom",
            "repo_dir": repo_dir if repo_dir else str(existing.get("repo_dir") or ""),
            "min_mem_mb": int(existing.get("min_mem_mb") or 512),
            "heartbeat_sec": int(existing.get("heartbeat_sec") or 240),
        }
    )
    return write_secure_json(config_path, data)


def _run_enroll(args: argparse.Namespace, cfg: Dict[str, Any]) -> int:
    config_path = Path(args.config) if args.config else default_worker_config_path()
    pending_path = default_pending_enroll_path(config_path)
    hostname = (args.hostname or socket.gethostname() or "worker").split(".")[0]
    harness = (args.harness or cfg.get("harness") or "agy").strip()
    worker_id = (args.worker_id or cfg.get("worker_id") or f"{hostname}-{harness}").strip()
    roles = [r.strip() for r in (args.roles or "").split(",") if r.strip()]
    if not roles:
        roles = list(cfg.get("roles") or ["general"])
    fallbacks = [r.strip() for r in (args.fallbacks or "").split(",") if r.strip()]
    if not fallbacks and not args.fallbacks:
        fallbacks = list(cfg.get("fallbacks") or [])
    repo_dir = args.repo if args.repo else str(cfg.get("repo_dir") or "")
    mem_mb = args.mem_avail_mb if args.mem_avail_mb is not None else _detect_mem_avail_mb()
    meta_obj: Dict[str, Any] = {}
    if args.meta_json:
        try:
            parsed_meta = json.loads(args.meta_json)
            if isinstance(parsed_meta, dict):
                meta_obj = parsed_meta
        except ValueError:
            raise BoardError("Invalid JSON for --meta-json.", 400)

    join_code = (args.join_code or "").strip()
    wait_sec = 0 if args.once else max(0, int(args.wait))
    poll_interval = max(0.2, float(args.poll_interval))
    now = time.time()

    active: List[Dict[str, Any]] = []
    if not join_code and pending_path.is_file():
        try:
            saved = json.loads(pending_path.read_text(encoding="utf-8"))
            if isinstance(saved, dict) and saved.get("worker_id") == worker_id:
                for item in saved.get("pending") or []:
                    if (
                        isinstance(item, dict)
                        and item.get("url")
                        and item.get("request_id")
                        and item.get("claim_secret")
                        and float(item.get("expires_at") or 0) > now + 5
                    ):
                        if not args.url or item["url"].rstrip("/") == args.url.rstrip("/"):
                            active.append(item)
        except (OSError, ValueError):
            active = []

    def _finish_approved(board_url: str, res: Dict[str, Any]) -> int:
        final_roles = list(res.get("roles") or roles)
        final_fb = list(res.get("fallbacks") or fallbacks)
        final_harness = str(res.get("harness") or harness)
        final_wid = str(res.get("worker_id") or worker_id)
        written = _save_enrolled_worker_config(
            config_path,
            board_url=board_url,
            token=str(res["token"]),
            worker_id=final_wid,
            roles=final_roles,
            fallbacks=final_fb,
            harness=final_harness,
            repo_dir=repo_dir,
        )
        try:
            pending_path.unlink(missing_ok=True)
        except OSError:
            pass
        summary = {
            "status": "approved",
            "board_url": board_url.rstrip("/"),
            "worker_id": final_wid,
            "roles": final_roles,
            "fallbacks": final_fb,
            "harness": final_harness,
            "token_prefix": str(res.get("token_prefix") or str(res["token"])[:12]),
            "config_path": str(written),
        }
        if args.as_json:
            print(json.dumps(summary, indent=2))
        else:
            print(
                f"✓ Enrolled worker '{final_wid}' on {summary['board_url']} "
                f"(roles={','.join(final_roles)}, token={summary['token_prefix']}…)"
            )
            print(f"  Saved worker config (0600): {written}")
        return 0

    def _poll_active() -> Optional[int]:
        still_pending: List[Dict[str, Any]] = []
        denied_msgs: List[str] = []
        for entry in active:
            client = HTTPClient(entry["url"], "")
            try:
                res = client._req(
                    "POST",
                    f"/api/workers/enroll/{quote(entry['request_id'], safe='')}/poll",
                    {"claim_secret": entry["claim_secret"]},
                )
            except BoardError as exc:
                if exc.status_code in (404, 410):
                    continue
                still_pending.append(entry)
                continue
            st = res.get("status")
            if st == "approved" and res.get("token"):
                return _finish_approved(entry["url"], res)
            if st == "denied":
                denied_msgs.append(f"{entry['url']}: {res.get('reason', 'denied')}")
                continue
            if st == "pending":
                entry["expires_at"] = time.time() + int(res.get("expires_in_sec") or 60)
                still_pending.append(entry)
        active[:] = still_pending
        if denied_msgs and not active:
            try:
                pending_path.unlink(missing_ok=True)
            except OSError:
                pass
            if args.as_json:
                print(json.dumps({"status": "denied", "reasons": denied_msgs}, indent=2))
            else:
                print(f"Enrollment denied: {'; '.join(denied_msgs)}", file=sys.stderr)
            return 1
        return None

    if active:
        done = _poll_active()
        if done is not None:
            return done

    if not active:
        target_boards: List[Dict[str, Any]] = []
        if args.cmd == "worker-recheck":
            return worker_auth_mod.run_worker_auth_cli(args, HTTPClient(args.url, args.token) if args.url else None, None if args.url else BoardStore(args.db))
        if args.cmd in ("run-show", "run-session"):
            return sessions_mod.run_session_cli(args, HTTPClient(args.url, args.token) if args.url else None, None if args.url else BoardStore(args.db))
        if args.cmd in ("incomplete-exit", "quarantine"):
            return rel_mod.run_reliability_cli(args, HTTPClient(args.url, args.token) if args.url else None, None if args.url else BoardStore(args.db))
        if args.url:
            target_boards.append({"url": args.url.rstrip("/"), "board_name": args.url.rstrip("/"), "enrollment_enabled": True, "source": "manual"})
        else:
            discovered = discover_boards(
                http_port=args.port,
                http_ports=parse_discovery_ports(getattr(args, "ports", None), fallback_port=args.port),
                discovery_port=args.discovery_port,
                include_localhost=not args.no_localhost,
                include_lan=not args.no_lan,
                include_tailscale=not args.no_tailscale,
                timeout=args.timeout,
            )
            target_boards = [b for b in discovered if b.get("enrollment_enabled")]

        if not target_boards:
            msg = "No agent-board servers with enrollment enabled found on the network."
            if args.as_json:
                print(json.dumps({"status": "no_boards", "message": msg}, indent=2))
            else:
                print(msg, file=sys.stderr)
            return 0 if args.once else 1

        knock_payload: Dict[str, Any] = {
            "worker_id": worker_id,
            "hostname": hostname,
            "harness": harness,
            "roles": roles,
            "fallbacks": fallbacks,
            "agent_type": "cli",
            "mem_avail_mb": mem_mb,
            "meta": meta_obj,
            "repo_dir": repo_dir,
        }
        if join_code:
            knock_payload["join_code"] = join_code
        enr_caps = [c.strip() for c in getattr(args, "capabilities", "").split(",") if c.strip()]
        if enr_caps:
            knock_payload["capabilities"] = enr_caps
        knock_errors: List[str] = []
        for board_info in target_boards:
            url = str(board_info["url"]).rstrip("/")
            client = HTTPClient(url, "")
            try:
                res = client._req("POST", "/api/workers/enroll", knock_payload)
            except BoardError as exc:
                knock_errors.append(f"{url}: {exc}")
                continue
            if res.get("status") == "approved" and res.get("token"):
                return _finish_approved(url, res)
            if res.get("status") == "pending" and res.get("request_id") and res.get("claim_secret"):
                active.append(
                    {
                        "url": url,
                        "board_name": board_info.get("board_name") or url,
                        "request_id": res["request_id"],
                        "code": res.get("code", ""),
                        "claim_secret": res["claim_secret"],
                        "expires_at": time.time() + int(res.get("expires_in_sec") or 600),
                    }
                )
                if not args.as_json:
                    print(
                        f"Knocked on {url} ({board_info.get('board_name') or url}) — "
                        f"verification code: {res.get('code', '')} (approve in Board UI → Workers)",
                        flush=True,
                    )

        if not active:
            err_detail = "; ".join(knock_errors) or "Unable to submit enrollment request."
            raise BoardError(err_detail, 503)

    if wait_sec <= 0:
        write_secure_json(pending_path, {"worker_id": worker_id, "pending": active})
        pub_pending = [
            {
                "url": p["url"],
                "board_name": p.get("board_name") or p["url"],
                "request_id": p["request_id"],
                "code": p.get("code", ""),
                "expires_in_sec": max(0, int(float(p.get("expires_at") or 0) - time.time())),
            }
            for p in active
        ]
        if args.as_json:
            print(json.dumps({"status": "pending", "worker_id": worker_id, "pending": pub_pending}, indent=2))
        else:
            for p in pub_pending:
                print(f"Waiting for approval on {p['url']} (code: {p['code']}, expires in {p['expires_in_sec']}s)")
        return 0

    deadline = time.monotonic() + wait_sec
    write_secure_json(pending_path, {"worker_id": worker_id, "pending": active})
    while active and time.monotonic() < deadline:
        time.sleep(min(poll_interval, max(0.05, deadline - time.monotonic())))
        done = _poll_active()
        if done is not None:
            return done

    if active:
        write_secure_json(pending_path, {"worker_id": worker_id, "pending": active})
        if args.as_json:
            print(
                json.dumps(
                    {
                        "status": "timeout",
                        "worker_id": worker_id,
                        "pending": [
                            {"url": p["url"], "request_id": p["request_id"], "code": p.get("code", "")}
                            for p in active
                        ],
                    },
                    indent=2,
                )
            )
        else:
            print(f"Timed out after {wait_sec}s waiting for board approval.", file=sys.stderr)
        return 1
    return 1


def _print_issued_token(
    token: str, board_url: str, roles: str, harness: str, label: str, advisor: bool = False
) -> None:
    url = (board_url or os.environ.get("AGENT_BOARD_PUBLIC_URL") or "http://127.0.0.1:8731").rstrip("/")
    if advisor:
        print(token)
        print()
        print("# Read-only advisor token: it reads every lane and can comment, nothing else.")
        print(f"# Open {url}/ and paste it, or add {url}/mcp as a connector in an assistant.")
        return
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


def _lane_payload(args: argparse.Namespace) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for attr in ("display_name", "description", "color", "default_tier"):
        val = getattr(args, attr, None)
        if val is not None:
            out[attr] = val
    if getattr(args, "aliases", None) is not None:
        out["aliases"] = [a.strip() for a in args.aliases.split(",") if a.strip()]
    if getattr(args, "alias_transform", None) is not None:
        out["alias_transforms"] = hr_mod.parse_cli_alias_transforms(args.alias_transform)
    return out


def _agent_type_payload(args: argparse.Namespace) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if getattr(args, "name", None) is not None:
        out["name"] = args.name
    if getattr(args, "kind", None) is not None:
        out["agent_type"] = args.kind
    for attr in ("adapter", "default_cmd", "description"):
        val = getattr(args, attr, None)
        if val is not None:
            out[attr] = val
    return out


def main(argv: Optional[List[str]] = None) -> int:
    cfg = load_worker_config()
    p = argparse.ArgumentParser(prog="agent-board", description="Vendor-agnostic multi-agent Kanban CLI")
    p.add_argument("--url", default=None, help="Remote board URL")
    p.add_argument("--token", default=None, help="Scoped bearer token")
    p.add_argument("--db", default=None, help="Local SQLite path (when --url is unset)")
    p.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output")

    sub = p.add_subparsers(dest="cmd", required=True)

    sp_list = sub.add_parser("list", help="List tasks")
    sp_list.add_argument("--status", default=None)
    sp_list.add_argument("--role", default=None)
    sp_list.add_argument("--workspace", default="", help="Filter by workspace")
    sp_list.add_argument("--include-archived", action="store_true", help="Include archived tasks when listing all statuses")

    sp_add = sub.add_parser("add", help="Create a new task")
    sp_add.add_argument("title")
    sp_add.add_argument("--body", default="")
    sp_add.add_argument("--role", default="general")
    sp_add.add_argument(
        "--tier", default="notify", choices=["silent", "notify", "pair", "review", "gate"],
        help="silent/notify: worker finishes; pair: 2nd agent reviews; review: human reviews result; gate: human approves start",
    )
    sp_add.add_argument(
        "--reviewer-type",
        default="",
        help="Pair cards: who may review (agent type id, 'other-type' for any type but the builder's; default any other agent)",
    )
    sp_add.add_argument("--priority", type=int, default=1)
    sp_add.add_argument("--repo", default="")
    sp_add.add_argument("--acceptance", default="")
    sp_add.add_argument(
        "--agent-type",
        default="",
        help="Agent type (harness id, e.g. claude, agy, codex): any available worker of this type may claim it",
    )
    sp_add.add_argument("--worker", default="", help="Specific worker id: only this worker may claim it")
    sp_add.add_argument("--model-tier", default="auto", choices=["auto", "fast", "standard", "deep"])
    sp_add.add_argument("--thinking", default="auto", choices=["auto", "low", "medium", "high"])
    sp_add.add_argument("--parent", default=None, help="Optional parent task ID for subtask hierarchy")
    sp_add.add_argument("--branch", default="", help="Optional git branch name")
    sp_add.add_argument("--workspace", default="", help="Optional workspace grouping")
    sp_add.add_argument("--remote-ref", default="", help="Optional federated remote reference")
    sp_add.add_argument(
        "--depends-on",
        action="append",
        default=[],
        help="Upstream task ID(s) that must finish first (comma-separated or repeatable)",
    )
    sp_add.add_argument("--requires", action="append", default=[], help="Required worker capability slug(s) (comma-separated or repeatable)")

    sp_asg = sub.add_parser("assign", help="Retarget a ready/blocked card to an agent type, a worker, or anyone")
    sp_asg.add_argument("task_id")
    sp_asg.add_argument("--agent-type", default="", help="Agent type (harness id)")
    sp_asg.add_argument("--worker", default="", help="Specific worker id")
    sp_asg.add_argument("--anyone", action="store_true", help="Clear the assignment (any agent in the lane)")

    sp_show = sub.add_parser("show", help="Show task details")
    sp_show.add_argument("task_id")

    sp_next = sub.add_parser("next", help="Atomically claim the next ready task")
    sp_next.add_argument("--role", default="")
    sp_next.add_argument("--roles", default="", help="Comma-separated ordered roles/fallbacks")
    sp_next.add_argument("--harness", default=cfg.get("harness", "cli"))
    sp_next.add_argument("--worker-id", default=cfg.get("worker_id", ""))
    sp_next.add_argument("--reviews", action="store_true", help="Also take pair-tier cards another agent built, to review (claim_kind=review)")
    sp_next.add_argument("--supports-install-v1", action="store_true", help="Advertise S13 pre-LLM install-v1 support when claiming cards")
    sp_next.add_argument("--manual", action="store_true", help="Explicitly claim as a human-triggered run (allows pull_mode=manual)")
    sp_next.add_argument("--session-name", default="", help="Optional §18 readable session name recorded on runs.session_name")
    sp_next.add_argument("--capabilities", default="", help="Comma-separated worker capabilities declared for this claim")

    sp_rev = sub.add_parser("review", help="Give a reviewer's verdict on a pair-tier card another agent built")
    sp_rev.add_argument("task_id")
    rev_grp = sp_rev.add_mutually_exclusive_group(required=True)
    rev_grp.add_argument("--approve", dest="verdict", action="store_const", const="approve", help="Agree it is done")
    rev_grp.add_argument("--changes", dest="verdict", action="store_const", const="changes", help="Send it back with notes")
    rev_grp.add_argument("--release", dest="verdict", action="store_const", const="release", help="Give the review back")
    sp_rev.add_argument("--notes", default="", help="What you checked, or exactly what must change (required with --changes)")
    sp_rev.add_argument("--run-id", type=int, default=None)
    sp_rev.add_argument("--reviewed-sha", default="", help="Optional commit SHA verified during pair review")
    sp_rev.add_argument("--worker-id", default=cfg.get("worker_id", ""))
    sp_rev.add_argument("--harness", default=cfg.get("harness", "cli"))

    sp_hb = sub.add_parser("heartbeat", help="Extend claim lease on a running task")
    sp_hb.add_argument("task_id")
    sp_hb.add_argument("--run-id", type=int, default=None)
    sp_hb.add_argument("--session-name", default="", help="Optional §18 readable session name to store on the run")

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
    sp_ho.add_argument("--deliverable", action="append", default=[])
    sp_ho.add_argument("--next-action", default="")
    sp_ho.add_argument("--base-sha", default="", help="Optional base commit SHA for git diff proof")
    sp_ho.add_argument("--git-evidence", action="store_true", help="Capture portable git commit/diff proof from current worktree")
    sp_ho.add_argument("--no-git-evidence", action="store_true", help="Skip automatic git commit/diff proof capture")
    sp_ho.add_argument("--run-id", type=int, default=None)

    sp_done = sub.add_parser("complete", help="Mark task done")
    sp_done.add_argument("task_id")
    sp_done.add_argument("--evidence", default="")
    sp_done.add_argument("--deliverable", action="append", default=[])
    sp_done.add_argument("--next-action", default="")
    sp_done.add_argument("--run-id", type=int, default=None)

    sp_ship = sub.add_parser("ship", help="Mark a done card shipped/cleared")
    sp_ship.add_argument("task_id")
    sp_ship.add_argument("--note", default="")

    sp_blk = sub.add_parser("block", help="Mark task blocked")
    sp_blk.add_argument("task_id")
    sp_blk.add_argument("--kind", default="needs_input", choices=["dependency", "needs_input", "capability", "transient", "auth_blocked"])
    sp_blk.add_argument("--reason", required=True)
    sp_blk.add_argument("--log-tail", default="", help="Optional log tail stored redacted in runs.notes (<=20 lines / 1500 chars)")
    sp_blk.add_argument("--failure-class", default="", help="Optional failure class (e.g. auth_required, timeout, oom)")
    sp_blk.add_argument("--exit-code", type=int, default=None, help="Optional adapter exit code (78 triggers needs_signin)")
    sp_blk.add_argument("--run-id", type=int, default=None)

    sp_rr = sub.add_parser("reroute", help="Atomically reroute a running task to another lane (cap 2; 3rd -> needs_input)")
    sp_rr.add_argument("task_id")
    sp_rr.add_argument("--run-id", type=int, required=True)
    sp_rr.add_argument("--to", "--target-role", dest="target_role", required=True, help="Target lane name or alias")
    sp_rr.add_argument("--reason", required=True)
    sp_rr.add_argument("--observation", default="")
    sp_rr.add_argument("--worker-id", default="")

    sp_unblk = sub.add_parser("unblock", help="Return blocked/review task to ready")
    sp_unblk.add_argument("task_id")
    sp_unblk.add_argument("--note", default="")

    sp_app = sub.add_parser("approve", help="Approve a gate-tier or review task (needs a human approver token)")
    sp_app.add_argument("task_id")
    sp_app.add_argument("--note", default="")

    sub.add_parser("workers", help="List connected worker nodes")
    sp_pub = sub.add_parser("public-check", help="Check the board's public HTTPS address from outside, as a hosted assistant sees it")
    sp_pub.add_argument("public_url", nargs="?", default=None,
                        help="Public address (default: AGENT_BOARD_PUBLIC_URL)")
    sp_pub.add_argument("--allow-http", action="store_true",
                        help="Allow http:// and local addresses (only for testing a local proxy)")
    sp_pub.add_argument("--timeout", type=float, default=public_check.DEFAULT_TIMEOUT, help="Seconds per request")
    sp_bak = sub.add_parser("backup", help="Back up the local board database and record the result for Today")
    sp_bak.add_argument("--dest", default=None, help="Backup directory (default: AGENT_BOARD_BACKUP_DIR or ~/.local/share/agent-board/backups)")
    sp_bak.add_argument("--keep", type=int, default=backup_mod.DEFAULT_KEEP, help="How many backups to keep (default 14)")
    sp_bak.add_argument(
        "--copy-cmd",
        default=os.environ.get("AGENT_BOARD_BACKUP_COPY_CMD", ""),
        help="Command that copies {file} offsite, e.g. 'rclone copy {file} drive:board' (no shell)",
    )
    sp_drill = sub.add_parser("drill", help="Restore the newest backup into a scratch dir and check it against the board")
    sp_drill.add_argument("--dest", default=None, help="Backup directory (same default as backup)")
    sp_rest = sub.add_parser("restore", help="Make a backup the live board again (stop the board first)")
    sp_rest.add_argument("backup", nargs="?", default=None,
                         help="Backup file name in the backup directory, or a path (default: the newest)")
    sp_rest.add_argument("--dest", default=None, help="Backup directory (same default as backup)")
    sp_rest.add_argument("--list", action="store_true", dest="list_backups", help="List the backups and exit")
    sp_rest.add_argument("--tokens", choices=list(backup_mod.TOKEN_MODES), default="auto",
                         help="auto: keep this machine's tokens if it has any, else restore the backup's; "
                              "keep: never touch them; backup: replace them with the backup's")
    sp_rest.add_argument("--yes", action="store_true", help="Restore without asking")
    sp_imp = sub.add_parser("import", help="Import a plan into lanes and cards")
    imp_sub = sp_imp.add_subparsers(dest="imp_cmd", required=True)
    imp_sp = imp_sub.add_parser(
        "sprint-plan",
        help="Markdown plan: ## headings become lanes, bullets become cards, [gate] marks gate cards",
    )
    imp_sp.add_argument("file", help="Markdown file ('-' reads stdin)")
    imp_sp.add_argument("--plan", default="", help="Plan name (default: the first # heading, else the file name)")
    imp_sp.add_argument("--dry-run", action="store_true", help="Show what would be created; write nothing")
    imp_sp.add_argument("--no-create-lanes", action="store_false", dest="create_lanes", help="Fail if a lane is not defined")
    imp_sp.add_argument("--lane-level", type=int, default=None, help="Heading level that marks a lane (default: 2, or 1 if no ## headings)")
    sp_demo = sub.add_parser("demo", help="Load or clear a demo board")
    sp_demo.add_argument("which", choices=["business", "clear"],
                         help="business: seed the landscaping walkthrough; clear: remove demo or completed setup items")
    sp_demo.add_argument("--scope", choices=["demo", "setup"], default="demo",
                         help="With 'clear': demo (default) removes demo cards/workers; setup archives completed setup cards")
    sp_today = sub.add_parser("today", help="Show the few things that need a person now, ranked (at most 5)")
    sp_today.add_argument("--visible", type=int, default=5, help="How many items to show (default 5)")
    sp_today.add_argument("--workspace", default="", help="Filter by workspace")
    sp_st = sub.add_parser("standup", help="Show daily standup digest of recent completions and active work")
    sp_st.add_argument("--hours", type=int, default=24, help="Lookback window in hours (default 24)")
    sp_st.add_argument("--workspace", default="", help="Filter by workspace")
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
    sp_doc = sub.add_parser("doctor", help="Run environment, config, and connectivity diagnostics (redacts secrets)")
    sp_doc.add_argument(
        "--refresh",
        action="store_true",
        help="Bypass the 24h update-check cache and query GitHub live",
    )

    sp_disc = sub.add_parser("discover", help="Probe localhost, LAN, and Tailscale peers for agent-board servers")
    sp_disc.add_argument("--port", type=int, default=int(os.environ.get("AGENT_BOARD_PORT", str(DEFAULT_HTTP_PORT))))
    sp_disc.add_argument("--ports", default=os.environ.get("AGENT_BOARD_DISCOVERY_PORTS", ""), help="Comma-separated HTTP ports to probe (e.g. 8731,8732)")
    sp_disc.add_argument("--discovery-port", type=int, default=int(os.environ.get("AGENT_BOARD_DISCOVERY_PORT", str(DEFAULT_DISCOVERY_PORT))))
    sp_disc.add_argument("--no-localhost", action="store_true")
    sp_disc.add_argument("--no-lan", action="store_true")
    sp_disc.add_argument("--no-tailscale", action="store_true")
    sp_disc.add_argument("--timeout", type=float, default=0.9)

    sp_enr = sub.add_parser("enroll", help="Discover a board (or use --url + --join-code) and obtain a scoped worker token")
    sp_enr.add_argument("--join-code", default="", help="Optional one-time worker join code (for HTTPS/tunnel boards)")
    sp_enr.add_argument("--worker-id", default="", help="Worker ID (default: <hostname>-<harness>)")
    sp_enr.add_argument("--hostname", default="", help="Host name reported to the board")
    sp_enr.add_argument("--harness", default="", help="Worker harness (agy, claude, codex, aider, opencode, muse, custom)")
    sp_enr.add_argument("--role", "--roles", dest="roles", default="", help="Requested primary lane(s), comma-separated")
    sp_enr.add_argument("--fallbacks", default="", help="Requested fallback lane(s), comma-separated")
    sp_enr.add_argument("--repo", default="", help="Default repo path for worker.json")
    sp_enr.add_argument("--mem-avail-mb", type=int, default=None)
    sp_enr.add_argument("--meta-json", default="")
    sp_enr.add_argument("--capabilities", default="", help="Comma-separated worker capabilities (e.g. browser_session,gpu)")
    sp_enr.add_argument("--port", type=int, default=int(os.environ.get("AGENT_BOARD_PORT", str(DEFAULT_HTTP_PORT))))
    sp_enr.add_argument("--ports", default=os.environ.get("AGENT_BOARD_DISCOVERY_PORTS", ""), help="Comma-separated HTTP ports to probe (e.g. 8731,8732)")
    sp_enr.add_argument("--discovery-port", type=int, default=int(os.environ.get("AGENT_BOARD_DISCOVERY_PORT", str(DEFAULT_DISCOVERY_PORT))))
    sp_enr.add_argument("--no-localhost", action="store_true")
    sp_enr.add_argument("--no-lan", action="store_true")
    sp_enr.add_argument("--no-tailscale", action="store_true")
    sp_enr.add_argument("--timeout", type=float, default=0.9)
    sp_enr.add_argument("--config", default="", help="Output path for worker.json (default: ~/.config/agent-board/worker.json)")
    sp_enr.add_argument("--wait", type=int, default=300, help="Seconds to wait for approval (default 300; 0 for single tick)")
    sp_enr.add_argument("--once", action="store_true", help="Non-blocking single knock/poll tick (for systemd timers)")
    sp_enr.add_argument("--poll-interval", type=float, default=2.5, help="Seconds between enrollment polls")

    sp_jc = sub.add_parser("join-code", help="Mint a one-time worker join code on a remote board (admin HTTP)")
    sp_jc.add_argument("--roles", default="general", help="Primary lane(s) for the joining worker")
    sp_jc.add_argument("--fallbacks", default="", help="Fallback lane(s) for the joining worker")
    sp_jc.add_argument("--harness", default="", help="Optional harness override (agy, claude, codex, ...)")
    sp_jc.add_argument("--label", default="", help="Optional worker ID / token label")
    sp_jc.add_argument("--ttl-minutes", type=int, default=15, help="Minutes until join code expires (default 15)")
    sp_jc.add_argument("--require-approval", action="store_true", help="Queue worker in Pending Requests even after join code")

    sp_mig = sub.add_parser("migrate", help="Apply pending SQLite schema migrations")
    sp_mig.add_argument("--dry-run", action="store_true", help="Show pending migrations without modifying the database")

    sp_upd = sub.add_parser("update", help="Pull latest release, run migrations, and restart services")
    sp_upd.add_argument("--force", action="store_true", help="Proceed even if the git working tree has uncommitted changes")
    sp_upd.add_argument("--tagged", action="store_true", help="Update to the latest tagged semver release instead of main")
    sp_upd.add_argument("--dry-run", action="store_true", help="Show what would be updated without making changes")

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
    sp_whb.add_argument("--supports-install-v1", action="store_true", help="Advertise S13 pre-LLM install-v1 support")
    sp_whb.add_argument("--agent-type", default="cli", help="Worker agent type (cli, gui, cloud)")
    sp_whb.add_argument("--pull-mode", default=None, help="Pull mode (auto, look_on_wake, manual, maintenance_only, session, scheduled)")
    sp_whb.add_argument("--next-look-at", type=int, default=None, help="Unix timestamp of next scheduled check")
    sp_whb.add_argument("--defer-reason", default=None, help="Admission defer reason ('', low_mem, avmc_pressure, disk_low)")
    sp_whb.add_argument("--degraded-reason", default=None, help="Host health degraded reason ('', disk_low, low_mem, avmc_pressure, auth_mismatch)")
    sp_whb.add_argument("--capabilities", default=None, help="Comma-separated worker capabilities")
    sp_whb.add_argument("--auth-state", choices=["ok", "needs_signin"], default=None, help="Report local auth state")
    sp_whb.add_argument("--cost-model", default=None, help="Worker cost model (flat, metered)")
    sp_whb.add_argument("--budget-pool-id", default=None, help="Shared budget pool id")

    sp_lane = sub.add_parser("lane", help="List or define lanes (lane add/update/remove need admin)")
    lane_sub = sp_lane.add_subparsers(dest="lane_cmd", required=True)
    lane_sub.add_parser("list")
    for lane_verb in ("add", "update"):
        lp = lane_sub.add_parser(lane_verb)
        lp.add_argument("name")
        lp.add_argument("--display-name", default=None)
        lp.add_argument("--description", default=None)
        lp.add_argument("--aliases", default=None, help="Comma-separated aliases")
        lp.add_argument("--alias-transform", action="append", default=None, help="Legacy alias transform alias=harness (repeatable)")
        lp.add_argument("--color", default=None, help="Hex colour, e.g. #38bdf8")
        lp.add_argument("--default-tier", default=None, choices=["silent", "notify", "pair", "review", "gate"])
    l_rm = lane_sub.add_parser("remove")
    l_rm.add_argument("name")

    sp_at = sub.add_parser("agent-type", help="List or define agent types (harnesses); add/update/remove need admin")
    at_sub = sp_at.add_subparsers(dest="at_cmd", required=True)
    at_sub.add_parser("list")
    for at_verb in ("add", "update"):
        ap = at_sub.add_parser(at_verb)
        ap.add_argument("id")
        ap.add_argument("--name", default=None)
        ap.add_argument("--kind", default=None, choices=["cli", "gui", "cloud"], help="How it runs (default cli)")
        ap.add_argument("--adapter", default=None)
        ap.add_argument("--cmd", dest="default_cmd", default=None, help="Default command for pull-workers")
        ap.add_argument("--description", default=None)
    at_rm = at_sub.add_parser("remove")
    at_rm.add_argument("id")

    sp_tok = sub.add_parser("token", help="Manage scoped tokens (local or admin HTTP)")
    tok_sub = sp_tok.add_subparsers(dest="tok_cmd", required=True)
    t_iss = tok_sub.add_parser("issue")
    t_iss.add_argument("--roles", default="general")
    t_iss.add_argument("--harness", default="generic")
    t_iss.add_argument("--label", default="")
    t_iss.add_argument("--admin", action="store_true")
    t_iss.add_argument(
        "--human",
        action="store_true",
        help="Human approver token for a person (approves gate cards). Never give one to an agent.",
    )
    t_iss.add_argument(
        "--advisor",
        action="store_true",
        help="Read-only advisor token: reads every lane and can comment, nothing else.",
    )
    t_iss.add_argument("--approver-roles", default=None, help="Comma-separated lanes this human token may approve")
    t_iss.add_argument("--orchestrator", action="store_true", help="Grant unbound Lead delegation & playbook authoring capability")
    t_iss.add_argument("--lead-persona", default="", choices=["", "chief_of_staff", "chief_engineer"])
    t_inv = tok_sub.add_parser(
        "invite", help="Create a one-time link that gives a person a human approver token in their browser"
    )
    t_inv.add_argument("--label", default="owner", help="Name for the new token (default: owner)")
    t_inv.add_argument("--roles", default="*", help="Lanes the approver covers (default: all)")
    t_inv.add_argument("--approver-roles", default=None, help="Comma-separated lanes this human invite may approve")
    t_inv.add_argument("--no-admin", dest="admin", action="store_false",
                       help="Approver without board-management rights")
    t_inv.add_argument("--hours", type=float, default=DEFAULT_INVITE_TTL_SEC / 3600,
                       help="Hours until the link expires (default 24, max 168)")
    t_invs = tok_sub.add_parser("invites", help="List approver links, or cancel one with --revoke ID")
    t_invs.add_argument("--revoke", default=None, metavar="ID", help="Cancel a pending link")
    tok_sub.add_parser("list")
    t_upd = tok_sub.add_parser("update")
    t_upd.add_argument("prefix")
    t_upd.add_argument("--roles", default=None)
    t_upd.add_argument("--approver-roles", default=None, help="Comma-separated lanes this human token may approve (empty clears)")
    t_upd.add_argument("--harness", default=None)
    t_upd.add_argument("--label", default=None)
    t_adm = t_upd.add_mutually_exclusive_group()
    t_adm.add_argument("--admin", dest="admin", action="store_true", default=None)
    t_adm.add_argument("--no-admin", dest="admin", action="store_false")
    t_hum = t_upd.add_mutually_exclusive_group()
    t_hum.add_argument("--human", dest="human", action="store_true", default=None)
    t_hum.add_argument("--no-human", dest="human", action="store_false")
    t_orc = t_upd.add_mutually_exclusive_group()
    t_orc.add_argument("--orchestrator", dest="orchestrator", action="store_true", default=None)
    t_orc.add_argument("--no-orchestrator", dest="orchestrator", action="store_false")
    t_upd.add_argument("--lead-persona", default=None, choices=["", "chief_of_staff", "chief_engineer"])
    t_rev = tok_sub.add_parser("revoke")
    t_rev.add_argument("prefix")
    add_notify_subparser(sub)
    add_swarm_subparsers(sub)
    add_playbook_subparsers(sub)
    add_federation_subparsers(sub); worker_auth_mod.add_worker_auth_subparsers(sub); sessions_mod.add_session_subparsers(sub); rel_mod.add_reliability_subparsers(sub)

    args = p.parse_args(argv)
    env_url = os.environ.get("AGENT_BOARD_URL") or ""
    env_db = os.environ.get("AGENT_BOARD_DB") or ""
    explicit_local = (args.db is not None or bool(env_db)) and args.url is None and not env_url
    if args.url is None:
        args.url = "" if explicit_local else (env_url or cfg.get("board_url", ""))
    if args.db is None:
        args.db = env_db or None
    if args.token is None:
        args.token = os.environ.get("AGENT_BOARD_TOKEN") or ("" if not args.url else cfg.get("token", ""))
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
            if _is_desk_install():
                raise BoardError(DESK_UPDATE_HINT, 2)
            update_script = Path(__file__).resolve().parent.parent / "update.sh"
            if not update_script.is_file():
                raise BoardError(f"Update script not found: {update_script}", 404)
            cmd = ["bash", str(update_script)]
            if args.force:
                cmd.append("--force")
            if args.tagged:
                cmd.append("--tagged")
            if args.dry_run:
                cmd.append("--dry-run")
            proc = subprocess.run(cmd)
            return proc.returncode

        if args.cmd == "public-check":
            target = args.public_url or os.environ.get("AGENT_BOARD_PUBLIC_URL", "")
            if not target:
                raise BoardError("Give the public address, e.g. agent-board public-check https://board.example.com", 2)
            checks = public_check.run_checks(target, timeout=args.timeout, allow_http=args.allow_http)
            if args.as_json:
                print(json.dumps({"url": target, "passed": public_check.passed(checks), "checks": checks}, indent=2))
            else:
                print(public_check.format_results(target, checks))
            return 0 if public_check.passed(checks) else 1

        if args.cmd in ("backup", "drill"):
            db_p = Path(args.db) if args.db else default_db_path()
            dest_p = Path(args.dest) if args.dest else None
            store_b = BoardStore(db_p)
            if args.cmd == "backup":
                name, label, max_age = backup_mod.BACKUP_CHECK, "Nightly backup", backup_mod.BACKUP_MAX_AGE_SEC
            else:
                name, label, max_age = backup_mod.DRILL_CHECK, "Restore drill", backup_mod.DRILL_MAX_AGE_SEC
            try:
                if args.cmd == "backup":
                    res_b = backup_mod.backup(db_p, dest_p, keep=args.keep, copy_cmd=args.copy_cmd,
                                              tokens_path=default_tokens_path())
                    m = res_b["manifest"]
                    tok_m = m.get("tokens")
                    detail = (f"{m['file']}: {m['cards']} cards, {m['bytes']} bytes, "
                              + (f"{tok_m['count']} tokens" if tok_m else "no token file") + (
                        f", copied with {res_b['copied_with']}" if res_b["copied_with"] else ""
                    ))
                else:
                    res_b = backup_mod.drill(db_p, dest_p)
                    detail = (
                        f"Restored {res_b['backup']}: {res_b['restored_cards']} cards; "
                        f"all {res_b['expected_cards']} cards created before the backup are present"
                    )
            except (RuntimeError, OSError, sqlite3.Error) as exc:
                store_b.record_health_check(name, False, str(exc), label=label, max_age_sec=max_age)
                print(f"Error: {label} failed: {exc}", file=sys.stderr)
                return 1
            store_b.record_health_check(name, True, detail, label=label, max_age_sec=max_age)
            if args.as_json:
                print(json.dumps(res_b, indent=2))
            else:
                print(f"OK: {label}. {detail}")
            return 0

        if args.cmd == "restore":
            dest_p = Path(args.dest) if args.dest else None
            if args.list_backups:
                items = backup_mod.describe_backups(dest_p)
                if args.as_json:
                    print(json.dumps(items, indent=2))
                elif not items:
                    print(f"No backups in {dest_p or backup_mod.default_backup_dir()}.")
                else:
                    for it in items:
                        if it["ok"]:
                            tok = f", {it['tokens']} tokens" if it["tokens"] is not None else ", no token file"
                            print(f"{it['file']}  {_fmt_utc(it['taken_at'])}  {it['cards']} cards{tok}")
                        else:
                            print(f"{it['file']}  NOT USABLE: {it.get('problem', '')}")
                return 0
            db_p = Path(args.db) if args.db else default_db_path()
            listen = _local_listen_url()
            if _board_answers(listen):
                raise BoardError(
                    f"The board is running at {listen}. Stop it first (sudo systemctl stop agent-board), "
                    "then run restore again.", 409)
            try:
                src = backup_mod.find_backup(dest_p, args.backup)
                manifest = backup_mod.verified_manifest(src)
            except RuntimeError as exc:
                raise BoardError(str(exc), 400) from exc
            if not args.yes:
                prompt = (f"Replace the board at {db_p} with {src.name} ({manifest.get('cards')} cards, taken "
                          f"{_fmt_utc(manifest.get('taken_at'))})? The current files are kept aside. [y/N] ")
                if not sys.stdin.isatty():
                    raise BoardError("Restore replaces the live board. Run it in a terminal, or add --yes.", 2)
                if input(prompt).strip().lower() not in ("y", "yes"):
                    print("Nothing changed.")
                    return 1
            try:
                res_r = backup_mod.restore(db_p, src, tokens_path=default_tokens_path(), tokens_mode=args.tokens)
            except (RuntimeError, OSError) as exc:
                raise BoardError(f"Restore failed, nothing changed: {exc}", 400) from exc
            if args.as_json:
                print(json.dumps(res_r, indent=2))
                return 0
            print(f"Restored {res_r['backup']} (taken {_fmt_utc(res_r['taken_at'])}): {res_r['cards']} cards.")
            if res_r["moved_aside"]:
                print(f"The board it replaced is in {res_r['moved_aside']}.")
            print({
                "kept": f"Tokens: kept this machine's {res_r['tokens_count']}.",
                "restored": f"Tokens: restored {res_r['tokens_count']} from the backup.",
                "none": "Tokens: none.",
            }[res_r["tokens"]])
            for w in res_r["warnings"]:
                print(f"! {w}")
            print("Next: sudo systemctl start agent-board, then: sudo agent-board doctor, "
                  "sudo agent-board backup and sudo agent-board drill.")
            return 0

        if args.cmd == "discover":
            extra = [args.url] if args.url else None
            boards = discover_boards(
                http_port=args.port,
                http_ports=parse_discovery_ports(getattr(args, "ports", None), fallback_port=args.port),
                discovery_port=args.discovery_port,
                include_localhost=not args.no_localhost,
                include_lan=not args.no_lan,
                include_tailscale=not args.no_tailscale,
                extra_urls=extra,
                timeout=args.timeout,
            )
            if args.as_json:
                print(json.dumps(boards, indent=2))
            elif not boards:
                print("No agent-board servers found on localhost, LAN, or Tailscale.")
            else:
                for b in boards:
                    enr = "enroll=on" if b.get("enrollment_enabled") else "enroll=off"
                    print(
                        f"{b['url']}  name={b.get('board_name', '')}  "
                        f"source={b.get('source', '')}  v{b.get('version', '')}  {enr}"
                    )
            return 0

        if args.cmd == "enroll":
            return _run_enroll(args, cfg)

        if args.cmd == "join-code":
            if not args.url:
                raise BoardError("join-code requires --url (or AGENT_BOARD_URL) pointing to a running board server.", 400)
            client = HTTPClient(args.url, args.token)
            res = client._req(
                "POST",
                "/api/workers/join-codes",
                {
                    "roles": args.roles,
                    "fallbacks": args.fallbacks,
                    "harness": args.harness,
                    "label": args.label,
                    "ttl_minutes": args.ttl_minutes,
                    "require_approval": bool(args.require_approval),
                },
            )
            if args.as_json:
                print(json.dumps(res, indent=2))
            else:
                burl = res.get("board_url") or args.url.rstrip("/")
                print(res["code"])
                print()
                print("# Run on the worker machine (expires in " + str(res.get("expires_in_sec", 900) // 60) + "m):")
                cmd = f"agent-worker --enroll --url {shlex.quote(burl)} --join-code {shlex.quote(res['code'])}"
                if args.label:
                    cmd += f" --worker-id {shlex.quote(args.label)}"
                print(cmd)
            return 0

        if args.cmd == "doctor":
            return run_doctor(
                args, cfg,
                redact_url_fn=_redact_url,
                local_listen_url_fn=_local_listen_url,
                is_desk_install_fn=_is_desk_install,
                desk_update_steps=DESK_UPDATE_STEPS,
            )

        if args.cmd == "worker-recheck":
            return worker_auth_mod.run_worker_auth_cli(args, HTTPClient(args.url, args.token) if args.url else None, None if args.url else BoardStore(args.db))
        if args.cmd in ("run-show", "run-session"):
            return sessions_mod.run_session_cli(args, HTTPClient(args.url, args.token) if args.url else None, None if args.url else BoardStore(args.db))
        if args.cmd in ("incomplete-exit", "quarantine"):
            return rel_mod.run_reliability_cli(args, HTTPClient(args.url, args.token) if args.url else None, None if args.url else BoardStore(args.db))
        if args.url:
            client = HTTPClient(args.url, args.token)
            if args.cmd == "list":
                q = {"status": args.status, "role": args.role, **({"workspace": args.workspace} if args.workspace else {})}
                if args.include_archived:
                    q["include_archived"] = "1"
                res = client._req("GET", "/api/tasks", query=q)
                _print_out(res.get("tasks", []), args.as_json)
            elif args.cmd == "add":
                deps = [d.strip() for raw in (args.depends_on or []) for d in raw.split(",") if d.strip()]
                payload_add: Dict[str, Any] = {
                    "title": args.title,
                    "body": args.body,
                    "role": args.role,
                    "tier": args.tier,
                    "priority": args.priority,
                    "repo": args.repo,
                    "acceptance": args.acceptance,
                    "assigned_harness": args.agent_type,
                    "assigned_worker": args.worker,
                    "reviewer_type": args.reviewer_type,
                    "model_tier": args.model_tier,
                    "thinking_level": args.thinking,
                    "parent_id": args.parent,
                    "branch_name": args.branch, "workspace": args.workspace, "remote_ref": args.remote_ref,
                }
                if deps:
                    payload_add["depends_on"] = deps
                reqs = [c.strip() for raw in (args.requires or []) for c in raw.split(",") if c.strip()]
                if reqs:
                    payload_add["requires"] = reqs
                res = client._req("POST", "/api/tasks", payload_add)
                _print_warnings(res)
                _print_out(res.get("task"), args.as_json)
            elif args.cmd == "assign":
                res = client._req(
                    "POST",
                    f"/api/tasks/{quote(args.task_id, safe='')}/assign",
                    {
                        "assigned_harness": "" if args.anyone else args.agent_type,
                        "assigned_worker": "" if args.anyone else args.worker,
                    },
                )
                _print_warnings(res)
                _print_out(res.get("task", res), args.as_json)
            elif args.cmd == "lane":
                if args.lane_cmd == "list":
                    _print_lanes(client._req("GET", "/api/lanes"), args.as_json)
                elif args.lane_cmd == "remove":
                    _print_out(client._req("DELETE", f"/api/lanes/{quote(args.name, safe='')}"), args.as_json)
                else:
                    payload_lane = _lane_payload(args)
                    if args.lane_cmd == "add":
                        payload_lane["name"] = args.name
                        res = client._req("POST", "/api/lanes", payload_lane)
                    else:
                        res = client._req("PATCH", f"/api/lanes/{quote(args.name, safe='')}", payload_lane)
                    _print_out(res.get("lane", res), args.as_json)
            elif args.cmd == "agent-type":
                if args.at_cmd == "list":
                    _print_agent_types(client._req("GET", "/api/harnesses"), args.as_json)
                elif args.at_cmd == "remove":
                    _print_out(client._req("DELETE", f"/api/harnesses/{quote(args.id, safe='')}"), args.as_json)
                else:
                    payload_at = _agent_type_payload(args)
                    if args.at_cmd == "add":
                        payload_at["id"] = args.id
                        payload_at.setdefault("name", args.id)
                        res = client._req("POST", "/api/harnesses", payload_at)
                    else:
                        res = client._req("PATCH", f"/api/harnesses/{quote(args.id, safe='')}", payload_at)
                    _print_out(res.get("harness", res), args.as_json)
            elif args.cmd == "show":
                _print_out(client._req("GET", f"/api/tasks/{quote(args.task_id, safe='')}"), args.as_json)
            elif args.cmd == "next":
                role_list = [r.strip() for r in args.roles.split(",") if r.strip()] if args.roles else ([args.role] if args.role else None)
                payload: Dict[str, Any] = {"harness": args.harness, "worker_id": args.worker_id}
                if args.reviews:
                    payload["reviews"] = True
                if args.supports_install_v1:
                    payload["supports_install_v1"] = True
                if args.manual: payload["manual"] = True
                if args.session_name: payload["session_name"] = args.session_name
                if args.capabilities: payload["capabilities"] = [c.strip() for c in args.capabilities.split(",") if c.strip()]
                if role_list: payload["roles"] = role_list
                res = client._req("POST", "/api/tasks/next", payload)
                _print_out(res.get("task") or {}, args.as_json)
            elif args.cmd == "heartbeat":
                hb_p = {"run_id": args.run_id, **({"session_name": args.session_name} if args.session_name else {})}
                _print_out(client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/heartbeat", hb_p), args.as_json)
            elif args.cmd == "comment":
                _print_out(client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/comment", {"body": args.body}), args.as_json)
            elif args.cmd == "handoff":
                ev_ho: Dict[str, Any] = {}
                if not args.no_git_evidence:
                    t_meta = client._req("GET", f"/api/tasks/{quote(args.task_id, safe='')}").get("task") or {}
                    want_git = bool(args.git_evidence or args.base_sha or os.environ.get("WORKER_WORKTREE") == "1" or t_meta.get("repo"))
                    if want_git:
                        try:
                            ev_ho = collab_mod.capture_local_git_evidence(base_sha_hint=args.base_sha, require_clean=(t_meta.get("tier") == "pair"))
                        except ValueError as exc:
                            raise BoardError(str(exc), 409) from exc
                ho_body: Dict[str, Any] = {
                    "observation": args.observation, "conclusion": args.conclusion, "logic_chain": args.logic_chain,
                    "caveats": args.caveats, "verification_method": args.verification_method, "artifacts": args.artifacts,
                    "deliverables": args.deliverable or None, "next_human_action": args.next_action, "run_id": args.run_id,
                }
                if ev_ho:
                    ho_body["evidence"] = ev_ho
                _print_out(client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/handoff", ho_body), args.as_json)
            elif args.cmd == "complete":
                _print_out(
                    client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/complete", {
                        "evidence": args.evidence, "run_id": args.run_id,
                        "deliverables": args.deliverable or None, "next_human_action": args.next_action,
                    }),
                    args.as_json,
                )
            elif args.cmd == "ship":
                _print_out(
                    client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/ship", {"note": args.note}),
                    args.as_json,
                )
            elif args.cmd == "review":
                payload_rev: Dict[str, Any] = {"verdict": args.verdict, "notes": args.notes, "run_id": args.run_id}
                if args.worker_id: payload_rev["worker_id"] = args.worker_id
                if args.harness: payload_rev["harness"] = args.harness
                if args.reviewed_sha: payload_rev["reviewed_sha"] = args.reviewed_sha
                _print_out(client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/review", payload_rev), args.as_json)
            elif args.cmd == "block":
                _print_out(
                    client._req(
                        "POST", f"/api/tasks/{quote(args.task_id, safe='')}/block",
                        {"kind": args.kind, "reason": args.reason, "run_id": args.run_id, "log_tail": args.log_tail, "failure_class": args.failure_class, "exit_code": args.exit_code},
                    ), args.as_json,
                )
            elif args.cmd == "reroute":
                rr_p: Dict[str, Any] = {"run_id": args.run_id, "target_role": args.target_role, "reason": args.reason, "observation": args.observation}
                if args.worker_id:
                    rr_p["worker_id"] = args.worker_id
                _print_out(client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/reroute", rr_p), args.as_json)
            elif args.cmd == "unblock":
                _print_out(client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/unblock", {"note": args.note}), args.as_json)
            elif args.cmd == "approve":
                _print_out(client._req("POST", f"/api/tasks/{quote(args.task_id, safe='')}/approve", {"note": args.note}), args.as_json)
            elif args.cmd == "workers":
                res = client._req("GET", "/api/workers")
                _print_out(res.get("workers", []), args.as_json)
            elif args.cmd == "standup":
                res = client._req("GET", "/api/standup", query={"hours": str(args.hours), **({"workspace": args.workspace} if args.workspace else {})})
                _print_standup(res, args.as_json)
            elif args.cmd == "today":
                _print_today(client._req("GET", "/api/today", query={"visible": str(args.visible), **({"workspace": args.workspace} if args.workspace else {})}), args.as_json)
            elif args.cmd == "demo":
                if args.which == "clear":
                    _print_demo_clear(client._req("POST", "/api/demo/clear", {"scope": args.scope}), args.as_json)
                else:
                    _print_demo(client._req("POST", "/api/demo/business", {}), args.as_json)
            elif args.cmd == "import":
                payload_imp: Dict[str, Any] = {
                    "markdown": _read_plan_file(args.file),
                    "plan": args.plan,
                    "source": args.file,
                    "dry_run": args.dry_run,
                    "create_lanes": args.create_lanes,
                }
                if args.lane_level is not None:
                    payload_imp["lane_level"] = args.lane_level
                _print_import(client._req("POST", "/api/import/sprint-plan", payload_imp), args.as_json)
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
            elif args.cmd == "notify":
                return run_notify_cli(args, None, client)
            elif args.cmd in ("edit", "task-update", "swarm"):
                return run_swarm_cli(args, None, client)
            elif args.cmd == "playbook":
                return run_playbook_cli(args, None, client)
            elif args.cmd == "federation":
                return run_federation_cli(args, None, client)
            elif args.cmd == "worker-heartbeat":
                hb_payload: Dict[str, Any] = {
                    "worker_id": args.worker_id,
                    "hostname": args.hostname,
                    "harness": args.harness,
                    "agent_type": args.agent_type,
                    "roles": [r.strip() for r in args.roles.split(",") if r.strip()],
                    "fallbacks": [r.strip() for r in args.fallbacks.split(",") if r.strip()],
                    "status": args.status,
                    "current_task_id": args.task_id,
                    "last_action": args.last_action,
                    "mem_avail_mb": args.mem_avail_mb,
                }
                for attr, key in (
                    ("pull_mode", "pull_mode"), ("next_look_at", "next_look_at"),
                    ("defer_reason", "defer_reason"), ("degraded_reason", "degraded_reason"),
                    ("auth_state", "auth_state"), ("cost_model", "cost_model"), ("budget_pool_id", "budget_pool_id"),
                ):
                    if getattr(args, attr, None) is not None:
                        hb_payload[key] = getattr(args, attr)
                if args.capabilities is not None:
                    hb_payload["capabilities"] = [c.strip() for c in args.capabilities.split(",") if c.strip()]
                if args.meta_json:
                    try:
                        parsed_meta = json.loads(args.meta_json)
                        if isinstance(parsed_meta, dict):
                            hb_payload["meta"] = parsed_meta
                    except ValueError:
                        raise BoardError("Invalid JSON for --meta-json.", 400)
                if args.supports_install_v1:
                    hb_payload["supports_install_v1"] = True
                    meta_d = dict(hb_payload.get("meta") or {})
                    meta_d["supports_install_v1"] = True
                    hb_payload["meta"] = meta_d
                res = client._req("POST", "/api/workers/heartbeat", hb_payload)
                _print_out(res.get("worker"), args.as_json)
            elif args.cmd == "token":
                if args.tok_cmd == "issue":
                    res = client._req(
                        "POST", "/api/tokens",
                        {
                            "roles": args.roles, "harness": args.harness, "label": args.label,
                            "admin": args.admin, "human": args.human, "advisor": args.advisor,
                            "orchestrator": args.orchestrator, "lead_persona": args.lead_persona,
                            **({"approver_roles": args.approver_roles} if args.approver_roles is not None else {}),
                        },
                    )
                    if args.as_json:
                        print(json.dumps(res, indent=2))
                    else:
                        _print_issued_token(res["token"], args.url, args.roles, args.harness, args.label, args.advisor)
                elif args.tok_cmd == "invite":
                    res = client._req(
                        "POST", "/api/invites",
                        {"label": args.label, "roles": args.roles, "admin": args.admin, "hours": args.hours, **({"approver_roles": args.approver_roles} if args.approver_roles is not None else {})},
                    )
                    _print_invite(res, args.as_json)
                elif args.tok_cmd == "invites":
                    if args.revoke:
                        _print_out(client._req("POST", f"/api/invites/{quote(args.revoke, safe='')}/revoke", {}),
                                   args.as_json)
                    else:
                        _print_invites(client._req("GET", "/api/invites").get("invites", []), args.as_json)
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
                    if args.human is not None:
                        payload["human"] = args.human
                    if args.approver_roles is not None: payload["approver_roles"] = args.approver_roles
                    if args.orchestrator is not None: payload["orchestrator"] = args.orchestrator
                    if args.lead_persona is not None: payload["lead_persona"] = args.lead_persona
                    res = client._req("PATCH", f"/api/tokens/{quote(args.prefix, safe='')}", payload)
                    _print_out(res.get("token", res), args.as_json)
                elif args.tok_cmd == "revoke":
                    _print_out(client._req("DELETE", f"/api/tokens/{quote(args.prefix, safe='')}"), args.as_json)
        else:
            store = BoardStore(args.db)
            if args.cmd == "list":
                _print_out(
                    store.list_tasks(status=args.status, role=args.role, include_archived=bool(args.include_archived), workspace=args.workspace or None),
                    args.as_json,
                )
            elif args.cmd == "add":
                deps = [d.strip() for raw in (args.depends_on or []) for d in raw.split(",") if d.strip()]
                reqs = [c.strip() for raw in (args.requires or []) for c in raw.split(",") if c.strip()]
                created = store.create_task(
                    args.title,
                    args.body,
                    args.role,
                    args.tier,
                    args.priority,
                    args.repo,
                    args.acceptance,
                    assigned_harness=args.agent_type,
                    assigned_worker=args.worker,
                    reviewer_type=args.reviewer_type,
                    depends_on=deps or None,
                    requires=reqs or None,
                    model_tier=args.model_tier,
                    thinking_level=args.thinking,
                    parent_id=args.parent, branch_name=args.branch, workspace=args.workspace, remote_ref=args.remote_ref,
                )
                _print_warnings(created)
                _print_out(created, args.as_json)
            elif args.cmd == "assign":
                res = store.assign_task(
                    args.task_id,
                    "local-cli",
                    assigned_harness="" if args.anyone else args.agent_type,
                    assigned_worker="" if args.anyone else args.worker,
                )
                _print_warnings(res)
                _print_out(res.get("task", res), args.as_json)
            elif args.cmd == "lane":
                if args.lane_cmd == "list":
                    _print_lanes({"lanes": store.list_lanes()}, args.as_json)
                elif args.lane_cmd == "remove":
                    _print_out(store.delete_lane(args.name), args.as_json)
                elif args.lane_cmd == "add":
                    fields = _lane_payload(args)
                    _print_out(store.create_lane(args.name, **fields), args.as_json)
                else:
                    _print_out(store.update_lane(args.name, **_lane_payload(args)), args.as_json)
            elif args.cmd == "agent-type":
                if args.at_cmd == "list":
                    _print_agent_types({"harnesses": store.list_harnesses()}, args.as_json)
                elif args.at_cmd == "remove":
                    _print_out(store.delete_harness(args.id), args.as_json)
                elif args.at_cmd == "add":
                    fields_at = _agent_type_payload(args)
                    _print_out(
                        store.create_harness(
                            args.id,
                            fields_at.pop("name", "") or args.id,
                            **fields_at,
                        ),
                        args.as_json,
                    )
                else:
                    _print_out(store.update_harness(args.id, **_agent_type_payload(args)), args.as_json)
            elif args.cmd == "show":
                _print_out(store.get_task_detail(args.task_id), args.as_json)
            elif args.cmd == "next":
                roles = [r.strip() for r in args.roles.split(",") if r.strip()] if args.roles else ([args.role] if args.role else ["*"])
                caps = [c.strip() for c in args.capabilities.split(",") if c.strip()] if args.capabilities else None
                _print_out(
                    store.claim_next(roles, args.harness, args.worker_id, include_reviews=args.reviews, supports_install_v1=args.supports_install_v1, manual=args.manual, session_name=args.session_name, capabilities=caps) or {}, args.as_json)
            elif args.cmd == "heartbeat":
                _print_out(store.heartbeat_task(args.task_id, run_id=args.run_id, session_name=args.session_name or None), args.as_json)
            elif args.cmd == "comment":
                _print_out(store.add_comment(args.task_id, "local-cli", args.body, is_human_comment=True), args.as_json)
            elif args.cmd == "handoff":
                ev_local: Dict[str, Any] = {}
                if not args.no_git_evidence:
                    t_meta_l = store.get_task_detail(args.task_id)["task"]
                    if bool(args.git_evidence or args.base_sha or os.environ.get("WORKER_WORKTREE") == "1" or t_meta_l.get("repo")):
                        try:
                            ev_local = collab_mod.capture_local_git_evidence(base_sha_hint=args.base_sha, require_clean=(t_meta_l.get("tier") == "pair"))
                        except ValueError as exc:
                            raise BoardError(str(exc), 409) from exc
                _print_out(
                    store.handoff_task(
                        args.task_id, "local-cli", "cli", args.observation, args.conclusion, args.logic_chain,
                        args.caveats, args.verification_method, args.artifacts, args.run_id,
                        deliverables=args.deliverable or None, next_human_action=args.next_action, evidence=ev_local or None,
                    ),
                    args.as_json,
                )
            elif args.cmd == "complete":
                _print_out(
                    store.complete_task(
                        args.task_id, "local-cli", args.evidence, args.run_id,
                        deliverables=args.deliverable or None, next_human_action=args.next_action,
                    ),
                    args.as_json,
                )
            elif args.cmd == "ship":
                _print_out(store.ship_task(args.task_id, "local-cli", args.note), args.as_json)
            elif args.cmd == "review":
                _print_out(
                    store.review_task(
                        args.task_id, reviewer=args.worker_id or "local-cli", verdict=args.verdict, notes=args.notes,
                        worker_id=args.worker_id or "local-cli", harness=args.harness, run_id=args.run_id,
                        reviewed_sha=args.reviewed_sha,
                    ),
                    args.as_json,
                )
            elif args.cmd == "block":
                _print_out(store.block_task(args.task_id, "local-cli", args.kind, args.reason, args.run_id, log_tail=args.log_tail, failure_class=args.failure_class, exit_code=args.exit_code), args.as_json)
            elif args.cmd == "reroute":
                _print_out(
                    store.reroute_task(
                        args.task_id, run_id=args.run_id, target_role=args.target_role,
                        reason=args.reason, observation=args.observation, author=args.worker_id or "local-cli", worker_id=args.worker_id,
                    ), args.as_json,
                )
            elif args.cmd == "unblock":
                _print_out(store.unblock_or_requeue(args.task_id, "local-cli", args.note), args.as_json)
            elif args.cmd == "approve":
                approver = _local_human_approver(args.token)
                _print_out(
                    store.approve_task(args.task_id, approver.get("label") or "local-human", note=args.note),
                    args.as_json,
                )
            elif args.cmd == "workers":
                _print_out(store.list_workers(), args.as_json)
            elif args.cmd == "standup":
                _print_standup(store.standup_summary(hours=args.hours, workspace=args.workspace or None), args.as_json)
            elif args.cmd == "today":
                _print_today(store.today(visible=max(1, min(args.visible, 50)), workspace=args.workspace), args.as_json)
            elif args.cmd == "demo":
                if args.which == "clear":
                    _print_demo_clear(clear_demo_or_setup(store, scope=args.scope), args.as_json)
                else:
                    _print_demo(demo_mod.seed_business_demo(store), args.as_json)
            elif args.cmd == "import":
                try:
                    parsed_plan = parse_sprint_plan(
                        _read_plan_file(args.file), plan=args.plan, source_name=args.file, lane_level=args.lane_level
                    )
                except ValueError as exc:
                    raise BoardError(str(exc), 400) from exc
                _print_import(
                    store.import_plan(parsed_plan, created_by="local-cli", dry_run=args.dry_run, create_lanes=args.create_lanes),
                    args.as_json,
                )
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
            elif args.cmd == "notify":
                return run_notify_cli(args, store, None)
            elif args.cmd in ("edit", "task-update", "swarm"):
                return run_swarm_cli(args, store, None)
            elif args.cmd == "playbook":
                return run_playbook_cli(args, store, None)
            elif args.cmd == "federation":
                return run_federation_cli(args, store, None)
            elif args.cmd == "worker-heartbeat":
                meta_obj: Optional[Dict[str, Any]] = None
                if args.meta_json:
                    try:
                        parsed_meta = json.loads(args.meta_json)
                        if isinstance(parsed_meta, dict):
                            meta_obj = parsed_meta
                    except ValueError:
                        raise BoardError("Invalid JSON for --meta-json.", 400)
                if args.supports_install_v1:
                    meta_obj = dict(meta_obj or {})
                    meta_obj["supports_install_v1"] = True
                hb_kw: Dict[str, Any] = {"agent_type": args.agent_type, "meta": meta_obj}
                for attr in ("pull_mode", "next_look_at", "defer_reason", "degraded_reason", "auth_state", "cost_model", "budget_pool_id"):
                    if getattr(args, attr, None) is not None:
                        hb_kw[attr] = getattr(args, attr)
                if args.capabilities is not None:
                    hb_kw["capabilities"] = [c.strip() for c in args.capabilities.split(",") if c.strip()]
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
                        **hb_kw,
                    ),
                    args.as_json,
                )
            elif args.cmd == "token":
                if args.tok_cmd == "issue":
                    if (args.human or args.orchestrator) and not confirm_human_issuance():
                        raise BoardError("Human/orchestrator token not minted.", 403)
                    try:
                        res = issue_token(
                            args.roles, args.harness, args.label, args.admin, human=args.human,
                            advisor=args.advisor, approver_roles=args.approver_roles,
                            orchestrator=args.orchestrator, lead_persona=args.lead_persona,
                        )
                    except ValueError as exc:
                        raise BoardError(str(exc), 400) from exc
                    if args.as_json:
                        print(json.dumps(res, indent=2))
                    else:
                        _print_issued_token(res["token"], args.url, args.roles, args.harness, args.label, args.advisor)
                elif args.tok_cmd == "invite":
                    # Same rule as minting a human token locally: a person at a terminal.
                    if not confirm_human_issuance():
                        raise BoardError("Approver link not created.", 403)
                    res = create_invite(args.roles, label=args.label, admin=args.admin, ttl_sec=int(args.hours * 3600), created_by="terminal", approver_roles=args.approver_roles)
                    res["url"] = f"{_local_board_url()}/#invite={res['code']}"
                    _print_invite(res, args.as_json)
                elif args.tok_cmd == "invites":
                    if args.revoke:
                        if not revoke_invite(args.revoke):
                            raise BoardError(f"No pending approver link '{args.revoke}'.", 404)
                        _print_out({"revoked": True, "id": args.revoke}, args.as_json)
                    else:
                        _print_invites(list_invites(), args.as_json)
                elif args.tok_cmd == "list":
                    _print_out(list_tokens(), args.as_json)
                elif args.tok_cmd == "update":
                    if (args.human or args.orchestrator) and not confirm_human_issuance():
                        raise BoardError("Human/orchestrator flag not granted.", 403)
                    try:
                        updated = update_token(
                            args.prefix, roles=args.roles, admin=args.admin, label=args.label, harness=args.harness,
                            human=args.human, approver_roles=args.approver_roles,
                            orchestrator=args.orchestrator, lead_persona=args.lead_persona,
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
