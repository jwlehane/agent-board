"""Tests for configurable done -> archived lifecycle, v3 migration, REST, MCP, and CLI."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.mcp import handle_mcp_jsonrpc  # noqa: E402
from board.migrations import MIGRATIONS, run_migrations  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardError, BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402


def _http_json(url: str, token: str, method: str = "GET", payload: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, method=method, headers=headers)
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestArchiveLifecycle(unittest.TestCase):
    def test_v2_to_v3_migration_adds_archived_at_with_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v2.db"
            # Seed a v2 DB without archived_at
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE tasks (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ready', role TEXT NOT NULL DEFAULT 'general',
                    harness TEXT, worker_id TEXT, tier TEXT NOT NULL DEFAULT 'notify',
                    priority INTEGER NOT NULL DEFAULT 1, repo TEXT, branch_name TEXT,
                    acceptance TEXT, block_kind TEXT, block_reason TEXT,
                    approved_by TEXT, approved_at INTEGER, created_by TEXT NOT NULL DEFAULT 'human',
                    created_at INTEGER NOT NULL, started_at INTEGER, completed_at INTEGER,
                    heartbeat_at INTEGER, lease_expires_at INTEGER
                );
                CREATE TABLE comments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL);
                CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, worker_id TEXT, harness TEXT, started_at INTEGER NOT NULL, ended_at INTEGER, outcome TEXT, notes TEXT, heartbeat_at INTEGER);
                CREATE TABLE handoffs (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER, harness TEXT, author TEXT, observation TEXT NOT NULL, logic_chain TEXT NOT NULL DEFAULT '', caveats TEXT NOT NULL DEFAULT '', conclusion TEXT NOT NULL, verification_method TEXT NOT NULL DEFAULT '', artifacts TEXT NOT NULL DEFAULT '', verified_by TEXT, verified_at INTEGER, verify_outcome TEXT, verify_notes TEXT, created_at INTEGER NOT NULL);
                CREATE TABLE dead_ends (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, harness TEXT, author TEXT, approach TEXT NOT NULL, why_failed TEXT NOT NULL, evidence TEXT, created_at INTEGER NOT NULL);
                CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER, kind TEXT NOT NULL, payload TEXT, created_at INTEGER NOT NULL);
                CREATE TABLE workers (id TEXT PRIMARY KEY, hostname TEXT NOT NULL, harness TEXT NOT NULL, agent_type TEXT NOT NULL DEFAULT 'cli', roles_json TEXT NOT NULL DEFAULT '["general"]', fallbacks_json TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'idle', paused INTEGER NOT NULL DEFAULT 0, current_task_id TEXT, last_action TEXT NOT NULL DEFAULT '', last_action_at INTEGER, mem_avail_mb INTEGER, version TEXT NOT NULL DEFAULT '', started_at INTEGER NOT NULL, last_seen_at INTEGER NOT NULL, config_updated_at INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at INTEGER NOT NULL);
                INSERT INTO schema_migrations VALUES (1, 'baseline_schema', 1000), (2, 'workers_agent_type_column', 1000);
                """
            )
            conn.commit()
            conn.close()

            res = run_migrations(db_path)
            self.assertEqual(res["current_version"], MIGRATIONS[-1][0])
            self.assertEqual([a["version"] for a in res["applied"]], [m[0] for m in MIGRATIONS if m[0] > 2])
            self.assertTrue(Path(res["backup_path"]).is_file())

            c2 = sqlite3.connect(str(db_path))
            cols = {r[1] for r in c2.execute("PRAGMA table_info(tasks)").fetchall()}
            c2.close()
            self.assertIn("archived_at", cols)

    def test_auto_archive_default_custom_and_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            now = int(time.time())
            db_path = Path(tmp) / "board.db"
            store = BoardStore(db_path)  # default 7d
            self.assertEqual(store.archive_days, 7)

            old_done = store.create_task("Old done task", role="backend")
            recent_done = store.create_task("Recent done task", role="backend")
            ready_task = store.create_task("Active ready task", role="backend")
            store.complete_task(old_done["id"], "dev", is_admin=True)
            store.complete_task(recent_done["id"], "dev", is_admin=True)

            # Backdate old_done to 9 days ago, recent_done to 4 days ago
            conn = sqlite3.connect(str(db_path))
            conn.execute("UPDATE tasks SET completed_at=? WHERE id=?", (now - 9 * 86400, old_done["id"]))
            conn.execute("UPDATE tasks SET completed_at=? WHERE id=?", (now - 4 * 86400, recent_done["id"]))
            conn.commit()
            conn.close()

            # Disabled store (archive_days=0) leaves old_done untouched
            disabled = BoardStore(db_path, archive_days=0)
            listed_disabled = disabled.list_tasks()
            self.assertEqual({t["id"] for t in listed_disabled}, {old_done["id"], recent_done["id"], ready_task["id"]})

            # Default 7d store auto-archives old_done on list_tasks and excludes archived by default
            listed_default = store.list_tasks()
            self.assertEqual({t["id"] for t in listed_default}, {recent_done["id"], ready_task["id"]})

            # include_archived=True and status='archived' surface old_done
            all_tasks = store.list_tasks(include_archived=True)
            self.assertEqual({t["id"] for t in all_tasks}, {old_done["id"], recent_done["id"], ready_task["id"]})
            arch_only = store.list_tasks(status="archived")
            self.assertEqual([t["id"] for t in arch_only], [old_done["id"]])
            self.assertIsNotNone(arch_only[0]["archived_at"])

            # Standup includes archived count and still reports completed_recent in 24h window
            standup = store.standup_summary(hours=24)
            self.assertEqual(standup["counts"]["archived"], 1)
            self.assertEqual(standup["counts"]["done"], 1)

            # Custom 3d window archives recent_done (4 days old)
            custom = BoardStore(db_path, archive_days=3)
            self.assertEqual([t["id"] for t in custom.list_tasks()], [ready_task["id"]])
            self.assertEqual(len(custom.list_tasks(status="archived")), 2)

    def test_manual_archive_unarchive_gate_guard_and_webhook(self) -> None:
        received: list[dict] = []

        class _Hook(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length") or "0")
                received.append(json.loads(self.rfile.read(length).decode("utf-8")))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                return

        hook_srv = HTTPServer(("127.0.0.1", 0), _Hook)
        threading.Thread(target=hook_srv.serve_forever, daemon=True).start()
        prev_url = os.environ.get("AGENT_BOARD_WEBHOOK_URL")
        os.environ["AGENT_BOARD_WEBHOOK_URL"] = f"http://127.0.0.1:{hook_srv.server_address[1]}/hook"
        try:
            with tempfile.TemporaryDirectory() as tmp:
                store = BoardStore(Path(tmp) / "board.db", archive_days=0)
                gate = store.create_task("Gate task", role="ops", tier="gate")
                normal = store.create_task("Normal task", role="ops", tier="notify")

                with self.assertRaises(BoardError) as ctx:
                    store.archive_task(gate["id"], author="worker", reason="nope", is_admin=False)
                self.assertEqual(ctx.exception.status_code, 403)

                res = store.archive_task(normal["id"], author="operator", reason="superseded")
                self.assertEqual(res["status"], "archived")
                self.assertEqual(store.get_task_detail(normal["id"])["task"]["status"], "archived")

                # Unarchive back to done, then archive and reopen to ready
                u1 = store.unarchive_task(normal["id"], author="operator", target_status="done", note="check")
                self.assertEqual(u1["status"], "done")
                self.assertIsNone(store.get_task_detail(normal["id"])["task"]["archived_at"])

                store.archive_task(normal["id"], author="operator")
                u2 = store.unarchive_task(normal["id"], author="operator", target_status="ready", note="reopen")
                self.assertEqual(u2["status"], "ready")
                self.assertIsNone(store.get_task_detail(normal["id"])["task"]["completed_at"])

                time.sleep(0.15)
                self.assertTrue(any(ev.get("event") == "task.archived" for ev in received))
        finally:
            if prev_url is None:
                os.environ.pop("AGENT_BOARD_WEBHOOK_URL", None)
            else:
                os.environ["AGENT_BOARD_WEBHOOK_URL"] = prev_url
            hook_srv.shutdown()
            hook_srv.server_close()

    def test_rest_mcp_and_cli_archive_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "board.db"
            tokens_path = root / "tokens.json"
            admin_tok = issue_token(["*"], harness="cli", label="admin", admin=True, path=tokens_path)["token"]
            lane_tok = issue_token(["backend"], harness="claude", label="worker", admin=False, path=tokens_path)["token"]
            store = BoardStore(db_path, archive_days=7)
            srv = AgentBoardServer(("127.0.0.1", 0), store, tokens_path, local_admin=False)
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                # /api/me exposes archive_days
                code, me = _http_json(f"{base}/api/me", admin_tok)
                self.assertEqual(code, 200)
                self.assertEqual(me["archive_days"], 7)

                t1 = store.create_task("Old via API", role="backend")
                t2 = store.create_task("Manual via MCP", role="backend")
                store.complete_task(t1["id"], "dev", is_admin=True)
                conn = sqlite3.connect(str(db_path))
                conn.execute("UPDATE tasks SET completed_at=? WHERE id=?", (int(time.time()) - 12 * 86400, t1["id"]))
                conn.commit()
                conn.close()

                # /api/maintenance/archive requires admin
                c_forb, _ = _http_json(f"{base}/api/maintenance/archive", lane_tok, "POST", {"archive_days": 7, "apply": False})
                self.assertEqual(c_forb, 403)

                # Dry-run maintenance archive, then apply via CLI
                c_dry, d_dry = _http_json(f"{base}/api/maintenance/archive", admin_tok, "POST", {"archive_days": 7, "apply": False})
                self.assertEqual(c_dry, 200)
                self.assertEqual(d_dry["count"], 1)
                self.assertEqual(d_dry["archived_count"], 0)

                # Invalid include_archived returns 400
                c_bad, _ = _http_json(f"{base}/api/tasks?include_archived=maybe", admin_tok)
                self.assertEqual(c_bad, 400)

                # CLI archive bulk apply & list --include-archived & unarchive
                env = dict(os.environ)
                env["AGENT_BOARD_CONFIG"] = str(root / "none.json")
                env["AGENT_BOARD_NO_UPDATE_CHECK"] = "1"
                r_bulk = subprocess.run(
                    [str(REPO_DIR / "scripts/agent-board"), "--url", base, "--token", admin_tok, "--json", "archive", "--older-than", "7", "--apply"],
                    capture_output=True, text=True, env=env, check=False,
                )
                self.assertEqual(r_bulk.returncode, 0, r_bulk.stderr)
                self.assertEqual(json.loads(r_bulk.stdout)["archived_count"], 1)

                r_def = subprocess.run(
                    [str(REPO_DIR / "scripts/agent-board"), "--url", base, "--token", admin_tok, "--json", "list"],
                    capture_output=True, text=True, env=env, check=False,
                )
                self.assertEqual([x["id"] for x in json.loads(r_def.stdout)], [t2["id"]])

                r_inc = subprocess.run(
                    [str(REPO_DIR / "scripts/agent-board"), "--url", base, "--token", admin_tok, "--json", "list", "--include-archived"],
                    capture_output=True, text=True, env=env, check=False,
                )
                self.assertEqual({x["id"] for x in json.loads(r_inc.stdout)}, {t1["id"], t2["id"]})

                # MCP board_archive + board_list(include_archived) + board_unarchive
                ident_lane = {"roles": ["backend"], "admin": False, "harness": "claude-duet", "label": "duet"}
                m_arch = handle_mcp_jsonrpc(
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "board_archive", "arguments": {"task_id": t2["id"], "reason": "done via mcp"}}},
                    ident_lane, store,
                )
                self.assertFalse(m_arch["result"]["isError"])

                m_list = handle_mcp_jsonrpc(
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "board_list", "arguments": {"include_archived": True}}},
                    ident_lane, store,
                )
                listed_ids = {item["id"] for item in json.loads(m_list["result"]["content"][0]["text"])}
                self.assertEqual(listed_ids, {t1["id"], t2["id"]})

                m_unarch = handle_mcp_jsonrpc(
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "board_unarchive", "arguments": {"task_id": t2["id"], "status": "ready"}}},
                    ident_lane, store,
                )
                self.assertFalse(m_unarch["result"]["isError"])
                self.assertEqual(store.get_task_detail(t2["id"])["task"]["status"], "ready")
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
