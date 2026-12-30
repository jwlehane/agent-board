"""Tests for v0.4 upgrades: timing/idle enrichment, lanes/harnesses CRUD, worker meta_json, avmc admission & redaction."""

from __future__ import annotations

import http.client
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.mcp import MCP_TOOLS  # noqa: E402
from board.migrations import BUILTIN_HARNESSES, MIGRATIONS, run_migrations  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import SCHEMA_PATH, BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402


def _http_json(port: int, method: str, path: str, body: dict | None = None, token: str = "") -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    raw = None
    if body is not None:
        raw = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
        headers["Content-Length"] = str(len(raw))
    conn.request(method, path, body=raw, headers=headers)
    resp = conn.getresponse()
    data = resp.read().decode("utf-8", errors="replace")
    conn.close()
    try:
        parsed = json.loads(data) if data else {}
    except ValueError:
        parsed = {"raw": data}
    return resp.status, parsed


class TestV04MigrationsAndTiming(unittest.TestCase):
    def test_v4_to_v6_migration_backfills_timing_and_seeds_harnesses(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "v4.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at INTEGER NOT NULL);
                INSERT INTO schema_migrations VALUES (1,'baseline_schema',1700000000),(2,'workers_agent_type_column',1700000000),(3,'tasks_archived_at_column',1700000000),(4,'oauth_persistent_tables',1700000000);
                CREATE TABLE tasks (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ready', role TEXT NOT NULL DEFAULT 'general',
                    harness TEXT, worker_id TEXT, tier TEXT NOT NULL DEFAULT 'notify',
                    priority INTEGER NOT NULL DEFAULT 1, repo TEXT, branch_name TEXT, acceptance TEXT,
                    block_kind TEXT, block_reason TEXT, approved_by TEXT, approved_at INTEGER,
                    created_by TEXT NOT NULL DEFAULT 'human', created_at INTEGER NOT NULL,
                    started_at INTEGER, completed_at INTEGER, archived_at INTEGER,
                    heartbeat_at INTEGER, lease_expires_at INTEGER
                );
                CREATE TABLE workers (
                    id TEXT PRIMARY KEY, hostname TEXT NOT NULL, harness TEXT NOT NULL,
                    agent_type TEXT NOT NULL DEFAULT 'cli', roles_json TEXT NOT NULL DEFAULT '["general"]',
                    fallbacks_json TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'idle',
                    paused INTEGER NOT NULL DEFAULT 0, current_task_id TEXT, last_action TEXT NOT NULL DEFAULT '',
                    last_action_at INTEGER, mem_avail_mb INTEGER, version TEXT NOT NULL DEFAULT '',
                    started_at INTEGER NOT NULL, last_seen_at INTEGER NOT NULL, config_updated_at INTEGER NOT NULL DEFAULT 0
                );
                INSERT INTO tasks(id, title, status, created_at, started_at, completed_at, archived_at)
                VALUES
                  ('t_old_ready', 'Ready old', 'ready', 1700000100, NULL, NULL, NULL),
                  ('t_old_done',  'Done old',  'done',  1700000100, 1700000200, 1700000500, NULL),
                  ('t_old_arch',  'Arch old',  'archived', 1700000100, 1700000200, 1700000500, 1700000900);
                """
            )
            conn.commit()
            conn.close()

            res = run_migrations(db_path, SCHEMA_PATH, dry_run=False)
            self.assertEqual([m["version"] for m in res["applied"]], [m[0] for m in MIGRATIONS if m[0] > 4])
            self.assertEqual(res["current_version"], MIGRATIONS[-1][0])
            self.assertIsNotNone(res["backup_path"])

            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            rows = {r["id"]: dict(r) for r in conn.execute("SELECT id, updated_at, status_changed_at FROM tasks").fetchall()}
            self.assertEqual(rows["t_old_ready"]["updated_at"], 1700000100)
            self.assertEqual(rows["t_old_done"]["updated_at"], 1700000500)
            self.assertEqual(rows["t_old_arch"]["status_changed_at"], 1700000900)

            w_cols = {r[1] for r in conn.execute("PRAGMA table_info(workers)").fetchall()}
            self.assertIn("meta_json", w_cols)

            h_ids = {r[0] for r in conn.execute("SELECT id FROM harnesses").fetchall()}
            self.assertEqual(len(h_ids), len(BUILTIN_HARNESSES))
            self.assertIn("hermes", h_ids)
            self.assertIn("agy-headless", h_ids)
            self.assertIn("claude", h_ids)
            self.assertIn("claude-duet", h_ids)

            lanes = [r[0] for r in conn.execute("SELECT name FROM lanes").fetchall()]
            self.assertIn("general", lanes)
            conn.close()

    def test_enrichment_days_idle_stale_levels_and_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = BoardStore(Path(td) / "board.db", archive_days=0)
            now = int(time.time())

            t_ready_warn = store.create_task("Ready 4d old", role="general")
            t_ready_danger = store.create_task("Ready 8d old", role="general")
            t_review_warn = store.create_task("Review 30h", role="general")
            t_review_danger = store.create_task("Review 80h", role="general")
            t_blocked_warn = store.create_task("Blocked 3d", role="general")
            t_blocked_danger = store.create_task("Blocked 6d", role="general")
            t_running_stale = store.create_task("Running hb 12m", role="general")
            t_done_old = store.create_task("Done 30d old", role="general")

            long_conclusion = "X" * 160
            store.handoff_task(t_review_warn["id"], "w1", "claude", "obs1", long_conclusion)
            store.handoff_task(t_review_danger["id"], "w1", "claude", "obs2", "Needs decision now")
            store.block_task(t_blocked_warn["id"], "w1", "needs_input", "Waiting on key")
            store.block_task(t_blocked_danger["id"], "w1", "dependency", "Upstream API down")
            store.add_comment(t_ready_warn["id"], "human", "Initial note")
            store.complete_task(t_done_old["id"], "admin", "Shipped")

            # Backdate timestamps deterministically to test every threshold
            conn = sqlite3.connect(str(store.db_path))
            def _age(tid: str, age_s: int, status: str | None = None, hb_age_s: int | None = None) -> None:
                ts = now - age_s
                conn.execute("UPDATE tasks SET created_at=?, updated_at=?, status_changed_at=? WHERE id=?", (ts, ts, ts, tid))
                conn.execute("UPDATE comments SET created_at=? WHERE task_id=?", (ts, tid))
                conn.execute("UPDATE handoffs SET created_at=? WHERE task_id=?", (ts, tid))
                conn.execute("UPDATE events SET created_at=? WHERE task_id=?", (ts, tid))
                if status == "running":
                    hb_ts = now - (hb_age_s if hb_age_s is not None else age_s)
                    conn.execute(
                        "UPDATE tasks SET status='running', started_at=?, heartbeat_at=?, lease_expires_at=? WHERE id=?",
                        (ts, hb_ts, now + 600, tid),
                    )
                elif status == "done":
                    conn.execute("UPDATE tasks SET completed_at=? WHERE id=?", (ts, tid))

            _age(t_ready_warn["id"], 4 * 86400)
            _age(t_ready_danger["id"], 8 * 86400)
            _age(t_review_warn["id"], 30 * 3600)
            _age(t_review_danger["id"], 80 * 3600)
            _age(t_blocked_warn["id"], 3 * 86400)
            _age(t_blocked_danger["id"], 6 * 86400)
            _age(t_running_stale["id"], 12 * 60, status="running", hb_age_s=12 * 60)
            _age(t_done_old["id"], 30 * 86400, status="done")
            conn.commit()
            conn.close()

            by_id = {t["id"]: t for t in store.list_tasks(include_archived=True)}
            self.assertEqual(by_id[t_ready_warn["id"]]["stale_level"], "warn")
            self.assertEqual(by_id[t_ready_warn["id"]]["days_idle"], 4.0)
            self.assertEqual(by_id[t_ready_warn["id"]]["comment_count"], 1)

            self.assertEqual(by_id[t_ready_danger["id"]]["stale_level"], "danger")
            self.assertEqual(by_id[t_review_warn["id"]]["stale_level"], "warn")
            self.assertEqual(by_id[t_review_warn["id"]]["handoff_count"], 1)
            self.assertLessEqual(len(by_id[t_review_warn["id"]]["latest_handoff_conclusion"]), 120)
            self.assertTrue(by_id[t_review_warn["id"]]["latest_handoff_conclusion"].endswith("…"))

            self.assertEqual(by_id[t_review_danger["id"]]["stale_level"], "danger")
            self.assertEqual(by_id[t_blocked_warn["id"]]["stale_level"], "warn")
            self.assertEqual(by_id[t_blocked_danger["id"]]["stale_level"], "danger")
            self.assertEqual(by_id[t_running_stale["id"]]["stale_level"], "warn")
            self.assertEqual(by_id[t_done_old["id"]]["stale_level"], "ok")

            # Verify get_task_detail and standup_summary return matching enrichment
            detail = store.get_task_detail(t_review_warn["id"])["task"]
            self.assertEqual(detail["stale_level"], "warn")
            self.assertEqual(detail["handoff_count"], 1)
            self.assertEqual(detail["latest_handoff_conclusion"], by_id[t_review_warn["id"]]["latest_handoff_conclusion"])

            standup = store.standup_summary(hours=24)
            rev_map = {t["id"]: t for t in standup["in_review"]}
            self.assertEqual(rev_map[t_review_warn["id"]]["stale_level"], "warn")
            self.assertEqual(rev_map[t_review_danger["id"]]["stale_level"], "danger")
            blk_map = {t["id"]: t for t in standup["blocked"]}
            self.assertEqual(blk_map[t_blocked_danger["id"]]["days_idle"], 6.0)

            # Adding a comment updates updated_at and clears idle age
            store.add_comment(t_ready_danger["id"], "human", "Still active")
            refreshed = store.get_task_detail(t_ready_danger["id"])["task"]
            self.assertEqual(refreshed["stale_level"], "ok")
            self.assertEqual(refreshed["days_idle"], 0.0)


class TestV04LanesHarnessesAndAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        root = Path(self._td.name)
        self.store = BoardStore(root / "board.db")
        self.tokens_path = root / "tokens.json"
        self.admin_tok = issue_token("*", harness="admin", label="adm", admin=True, path=self.tokens_path)["token"]
        self.lane_tok = issue_token("backend", harness="claude", label="be-worker", admin=False, path=self.tokens_path)["token"]
        self.srv = AgentBoardServer(("127.0.0.1", 0), self.store, self.tokens_path, local_admin=False)
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._td.cleanup()

    def test_lanes_and_harnesses_crud_rbac_and_alias_resolution(self) -> None:
        # Non-admin can read lanes & harnesses, cannot write
        st, d_lanes = _http_json(self.port, "GET", "/api/lanes", token=self.lane_tok)
        self.assertEqual(st, 200)
        self.assertTrue(any(l["name"] == "general" for l in d_lanes["lanes"]))

        st, d_h = _http_json(self.port, "GET", "/api/harnesses", token=self.lane_tok)
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(d_h["harnesses"]), 19)

        st, _ = _http_json(self.port, "POST", "/api/lanes", {"name": "backend"}, token=self.lane_tok)
        self.assertEqual(st, 403)
        st, _ = _http_json(self.port, "POST", "/api/harnesses", {"id": "goose", "name": "Goose"}, token=self.lane_tok)
        self.assertEqual(st, 403)

        # Admin creates lane with aliases
        st, created_ln = _http_json(
            self.port,
            "POST",
            "/api/lanes",
            {
                "name": "backend",
                "display_name": "Backend API",
                "aliases": ["be", "api"],
                "color": "#10b981",
                "default_tier": "notify",
                "min_mem_mb": 1024,
            },
            token=self.admin_tok,
        )
        self.assertEqual(st, 201, created_ln)
        self.assertEqual(created_ln["lane"]["aliases"], ["be", "api"])

        # Conflicting alias rejected with 409
        st, _ = _http_json(
            self.port,
            "POST",
            "/api/lanes",
            {"name": "platform", "aliases": ["be"]},
            token=self.admin_tok,
        )
        self.assertEqual(st, 409)

        # Alias resolution on create_task & claim_next using lane-scoped token (authorized for 'backend')
        st, created_task = _http_json(
            self.port,
            "POST",
            "/api/tasks",
            {"title": "Fix API latency", "role": "be"},
            token=self.lane_tok,
        )
        self.assertEqual(st, 201, created_task)
        self.assertEqual(created_task["task"]["role"], "backend")

        st, claimed = _http_json(
            self.port,
            "POST",
            "/api/tasks/next",
            {"roles": ["api"], "harness": "claude", "worker_id": "be-worker"},
            token=self.lane_tok,
        )
        self.assertEqual(st, 200, claimed)
        self.assertEqual(claimed["task"]["id"], created_task["task"]["id"])

        # Update and delete lane
        st, upd_ln = _http_json(
            self.port,
            "PATCH",
            "/api/lanes/backend",
            {"description": "Core services", "aliases": ["be", "srv"]},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, upd_ln)
        self.assertEqual(upd_ln["lane"]["description"], "Core services")

        st, del_ln = _http_json(self.port, "DELETE", "/api/lanes/backend", token=self.admin_tok)
        self.assertEqual(st, 200, del_ln)

        # Custom harness CRUD & built-in delete protection
        st, created_h = _http_json(
            self.port,
            "POST",
            "/api/harnesses",
            {"id": "goose", "name": "Goose CLI", "agent_type": "cli", "adapter": "custom", "default_cmd": "goose"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 201, created_h)
        st, upd_h = _http_json(
            self.port,
            "PATCH",
            "/api/harnesses/goose",
            {"description": "Block Goose autonomous agent"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, upd_h)
        self.assertEqual(upd_h["harness"]["description"], "Block Goose autonomous agent")

        st, del_builtin = _http_json(self.port, "DELETE", "/api/harnesses/claude", token=self.admin_tok)
        self.assertEqual(st, 400, del_builtin)
        st, del_custom = _http_json(self.port, "DELETE", "/api/harnesses/goose", token=self.admin_tok)
        self.assertEqual(st, 200, del_custom)

    def test_worker_meta_json_roundtrip_and_ui_mcp_contracts(self) -> None:
        meta = {
            "cgroup_version": 1,
            "swap_total_mb": 4096,
            "avmc_tier": "generous",
            "avmc_open_issues": 0,
            "node_heap_cap_mb": 4096,
            "agy_bin": "agy-headless",
        }
        st, hb = _http_json(
            self.port,
            "POST",
            "/api/workers/heartbeat",
            {"worker_id": "w-meta", "hostname": "dev-vm", "harness": "agy-headless", "meta": meta},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, hb)
        self.assertEqual(hb["worker"]["meta"], meta)

        st, w_list = _http_json(self.port, "GET", "/api/workers", token=self.admin_tok)
        self.assertEqual(st, 200)
        w = next(x for x in w_list["workers"] if x["id"] == "w-meta")
        self.assertEqual(w["meta"]["agy_bin"], "agy-headless")
        self.assertEqual(w["meta"]["cgroup_version"], 1)

        # Check UI includes Markdown renderer, datalist, lanes/harnesses UI, and --with-avmc
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/")
        resp_html = conn.getresponse()
        self.assertEqual(resp_html.status, 200)
        html_txt = resp_html.read().decode("utf-8")
        js_chunks = []
        for asset in ("/app.js", "/ui-utils.js", "/workers-ui.js", "/tokens-ui.js"):
            conn.request("GET", asset)
            resp_js = conn.getresponse()
            self.assertEqual(resp_js.status, 200, asset)
            js_chunks.append(resp_js.read().decode("utf-8"))
        conn.close()
        all_js_txt = "\n".join(p.read_text(encoding="utf-8") for p in sorted((REPO_DIR / "board" / "web").glob("*.js")))
        combined_ui = html_txt + "\n" + "\n".join(js_chunks) + "\n" + all_js_txt
        for needle in ("renderMarkdown", "lanes-datalist", "aw-with-avmc", "btn-add-lane", "btn-add-harness", "btn-stale-sweep", "## Summary", "## Decision / Action Needed"):
            self.assertIn(needle, combined_ui)

        # Check MCP card-writing contract
        tools_by_name = {t["name"]: t for t in MCP_TOOLS}
        self.assertIn("## Summary", tools_by_name["board_create"]["description"])
        self.assertIn("## Decision / Action Needed", tools_by_name["board_create"]["description"])
        self.assertIn("caveats", tools_by_name["board_handoff"]["description"])


class TestV04WorkerResilienceAndAvmc(unittest.TestCase):
    def test_worker_avmc_admission_telemetry_and_redacted_deadman_tail(self) -> None:
        mock_status = {"payload": {}}

        class MockAvmcHandler(BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                return

            def do_GET(self):
                body = json.dumps(mock_status["payload"]).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        avmc_srv = ThreadingHTTPServer(("127.0.0.1", 0), MockAvmcHandler)
        avmc_port = avmc_srv.server_address[1]
        threading.Thread(target=avmc_srv.serve_forever, daemon=True).start()

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            store = BoardStore(root / "board.db")
            tokens_path = root / "tokens.json"
            tok = issue_token(["general"], harness="custom", label="avmc-w", admin=False, path=tokens_path)["token"]
            srv = AgentBoardServer(("127.0.0.1", 0), store, tokens_path, local_admin=False)
            port = srv.server_address[1]
            threading.Thread(target=srv.serve_forever, daemon=True).start()

            try:
                t1 = store.create_task("Crash with secret log", role="general", priority=2)
                base_env = os.environ.copy()
                base_env["HOME"] = str(root / "home")
                base_env["AGENT_BOARD_CONFIG"] = str(root / "none.json")
                base_env["XDG_CONFIG_HOME"] = str(root / "cfg")
                base_env["XDG_RUNTIME_DIR"] = str(root)
                base_env["AGENT_BOARD_LOG_DIR"] = str(root / "logs")
                base_env["AGENT_BOARD_URL"] = f"http://127.0.0.1:{port}"
                base_env["AGENT_BOARD_TOKEN"] = tok
                base_env["WORKER_ID"] = "avmc-worker-1"
                base_env["WORKER_HARNESS"] = "custom"
                base_env["WORKER_ROLES"] = "general"
                base_env["MIN_MEM_MB"] = "1"
                base_env["AVMC_STATUS_URL"] = f"http://127.0.0.1:{avmc_port}/api/status"

                # 1. avmc reports critical RAM pressure -> worker defers claim cleanly
                mock_status["payload"] = {
                    "system_profile": {"recommended": {"tier": "compact"}, "effective": {"heap_cap_mb": 2048}},
                    "issues_summary": {"open_count": 1},
                    "issues": [{"fingerprint": "live:ram_pressure", "status": "open", "severity": "danger", "title": "RAM 95% full"}],
                }
                r_defer = subprocess.run(
                    ["bash", str(REPO_DIR / "scripts/agent-worker.sh")],
                    env=base_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(r_defer.returncode, 0, r_defer.stderr)
                self.assertIn("avmc admission", r_defer.stdout)
                self.assertEqual(store.get_task_detail(t1["id"])["task"]["status"], "ready")

                # Worker heartbeat recorded avmc meta telemetry and defer_reason
                w = store.list_workers()[0]
                self.assertEqual(w["meta"]["avmc_tier"], "compact")
                self.assertEqual(w["meta"]["avmc_open_issues"], 1)
                self.assertIn("cgroup_version", w["meta"])
                self.assertEqual(w["defer_reason"], "avmc_pressure")

                # 2. avmc healthy -> worker claims, writes log with secret, exits 1 -> deadman redacts secret
                mock_status["payload"] = {
                    "system_profile": {"recommended": {"tier": "generous"}, "effective": {"heap_cap_mb": 4096}},
                    "issues_summary": {"open_count": 0},
                    "issues": [],
                }
                crash_env = dict(base_env)
                crash_env["CUSTOM_AGENT_CMD"] = (
                    'echo "Starting build"; '
                    'echo "AGENT_BOARD_TOKEN=abt_supersecret12345678"; '
                    'echo "Authorization: Bearer secretbearer999"; '
                    'echo "Fatal crash line 42"; '
                    'exit 1'
                )
                r_crash = subprocess.run(
                    ["bash", str(REPO_DIR / "scripts/agent-worker.sh")],
                    env=crash_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(r_crash.returncode, 0, r_crash.stderr)
                detail_obj = store.get_task_detail(t1["id"])
                detail = detail_obj["task"]
                self.assertEqual(detail["status"], "blocked")
                self.assertEqual(detail["block_kind"], "transient")
                self.assertNotIn("\n", detail["block_reason"])
                self.assertNotIn("Fatal crash line 42", detail["block_reason"])
                self.assertNotIn("abt_supersecret12345678", detail["block_reason"])
                self.assertNotIn("secretbearer999", detail["block_reason"])
                run_notes = detail_obj["runs"][0]["notes"]
                self.assertIn("Fatal crash line 42", run_notes)
                self.assertNotIn("abt_supersecret12345678", run_notes)
                self.assertNotIn("secretbearer999", run_notes)
                self.assertIn("[REDACTED]", run_notes)
                self.assertEqual(store.list_workers()[0]["defer_reason"], "")
            finally:
                srv.shutdown()
                srv.server_close()
                avmc_srv.shutdown()
                avmc_srv.server_close()

    def test_worker_install_envfile_and_agy_headless_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_home = root / "home"
            fake_bin = root / "bin"
            fake_home.mkdir()
            fake_bin.mkdir()
            for cmd in ("systemctl", "loginctl"):
                shim = fake_bin / cmd
                shim.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
                shim.chmod(0o755)

            env = os.environ.copy()
            env["HOME"] = str(fake_home)
            env["XDG_CONFIG_HOME"] = str(fake_home / ".config")
            env["PATH"] = f"{fake_bin}:/usr/bin:/bin"
            res = subprocess.run(
                [
                    "bash",
                    str(REPO_DIR / "worker-install.sh"),
                    "--url",
                    "https://board.example.com",
                    "--token",
                    "abt_test999",
                    "--worker-id",
                    "agy-box",
                    "--harness",
                    "agy",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("agy-headless", res.stderr)
            self.assertIn("--with-avmc", res.stderr)
            svc_txt = (fake_home / ".config/systemd/user/agent-board-worker.service").read_text(encoding="utf-8")
            self.assertIn("EnvironmentFile=-%h/.config/agent-board/worker.env", svc_txt)


if __name__ == "__main__":
    unittest.main()
