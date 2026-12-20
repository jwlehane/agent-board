"""Tests for v0.9.0 proactive multi-agent collaboration features.

Covers:
- Task DAG dependencies (`depends_on`), cycle rejection, claim_next gating,
  upstream_handoffs injection, and task.unblocked webhook emission.
- First-class card editing & lane re-routing (PATCH /api/tasks/<id> + MCP board_update),
  including gate-approval reset when non-humans mutate gated content.
- First-class dead-end recording (POST /api/tasks/<id>/dead-end + MCP board_dead_end)
  and inclusion in claim_next payloads.
- Native recurring routines (ScheduleManager cadences, skip_if_open anti-pileup,
  REST CRUD + /run, and MCP board_schedules / board_schedule_create).
- Static /app.css serving and LINT_BUDGET line-count ceilings.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.mcp import handle_mcp_jsonrpc  # noqa: E402
from board.schedules import compute_next_run  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardError, BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402


def _http(url: str, method: str = "GET", body=None, token: str = ""):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            ctype = resp.headers.get("Content-Type", "")
            return resp.status, (json.loads(raw) if "json" in ctype else raw)
    except HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, json.loads(raw)


class TestProactiveCollaborationV090(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)
        self.store.create_lane("research", display_name="Research")
        self.store.create_lane("build", display_name="Build")

        self.admin_tok = issue_token(["*"], harness="cli", label="ops-admin", admin=True, path=self.tokens_path)["token"]
        self.human_tok = issue_token(["*"], harness="web-ui", label="owner", admin=True, human=True, path=self.tokens_path)["token"]
        self.research_tok = issue_token(["research"], harness="claude", label="res-agent", admin=False, path=self.tokens_path)["token"]

        self.srv = AgentBoardServer(
            ("127.0.0.1", 0),
            self.store,
            self.tokens_path,
            local_admin=False,
            scheduler_interval_sec=0,
        )
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def test_dependencies_block_claim_prevent_cycles_and_inject_upstream_handoffs(self) -> None:
        t1 = self.store.create_task("Research API options", role="research", priority=3)
        t2 = self.store.create_task(
            "Implement chosen API",
            role="build",
            priority=5,
            depends_on=[t1["id"]],
        )
        self.assertEqual(t2["depends_on"], [t1["id"]])
        self.assertEqual(len(t2["unmet_dependencies"]), 1)

        # Self-dep and cycle rejected
        st_self, _ = _http(f"{self.base}/api/tasks/{t1['id']}", "PATCH", {"depends_on": [t1["id"]]}, token=self.admin_tok)
        self.assertEqual(st_self, 400)
        st_cyc, _ = _http(f"{self.base}/api/tasks/{t1['id']}", "PATCH", {"depends_on": [t2["id"]]}, token=self.admin_tok)
        self.assertEqual(st_cyc, 400)

        # Downstream card cannot be claimed while upstream is open (even with direct worker pin!)
        self.store.assign_task(t2["id"], author="admin", assigned_worker="builder-1")
        self.assertIsNone(self.store.claim_next(["build"], harness="claude", worker_id="builder-1"))

        # Complete upstream with a handoff; verify task.unblocked webhook fires
        claimed_t1 = self.store.claim_next(["research"], harness="claude", worker_id="researcher-1")
        self.assertEqual(claimed_t1["id"], t1["id"])
        self.store.handoff_task(
            t1["id"],
            author="researcher-1",
            harness="claude",
            observation="Evaluated 3 libraries.",
            conclusion="Use stdlib urllib with exponential backoff.",
            artifacts="docs/api-notes.md",
            run_id=claimed_t1["run_id"],
        )

        emitted = []
        with patch("board.store.emit_event", side_effect=lambda ev, data: emitted.append((ev, data))):
            done_res = self.store.complete_task(t1["id"], author="researcher-1", evidence="Done", run_id=claimed_t1["run_id"])
        self.assertEqual(done_res["unblocked"], [t2["id"]])
        self.assertTrue(any(ev == "task.unblocked" and d["task_id"] == t2["id"] for ev, d in emitted))

        # Now downstream IS claimable and carries upstream_handoffs automatically
        claimed_t2 = self.store.claim_next(["build"], harness="claude", worker_id="builder-1")
        self.assertIsNotNone(claimed_t2)
        self.assertEqual(claimed_t2["id"], t2["id"])
        self.assertEqual(len(claimed_t2["upstream_handoffs"]), 1)
        self.assertIn("stdlib urllib", claimed_t2["upstream_handoffs"][0]["conclusion"])

    def test_patch_task_moves_lane_and_resets_gate_approval_for_non_human(self) -> None:
        t = self.store.create_task("Send email draft", role="research", tier="gate", priority=2)
        st_app, _ = _http(f"{self.base}/api/tasks/{t['id']}/approve", "POST", {"note": "Approved"}, token=self.human_tok)
        self.assertEqual(st_app, 200)

        # Non-human agent moving lane without changing gated content keeps approval
        st_mv, mv = _http(f"{self.base}/api/tasks/{t['id']}", "PATCH", {"role": "build"}, token=self.admin_tok)
        self.assertEqual(st_mv, 200, mv)
        self.assertEqual(mv["task"]["role"], "build")
        self.assertIsNotNone(mv["task"]["approved_by"])

        # Non-human agent changing body of approved gate card resets approval!
        st_edit, ed = _http(f"{self.base}/api/tasks/{t['id']}", "PATCH", {"body": "Changed recipient!"}, token=self.admin_tok)
        self.assertEqual(st_edit, 200, ed)
        self.assertIsNone(ed["task"]["approved_by"])

        # Scoped token cannot move card into an unauthorized lane
        t_r = self.store.create_task("Research only", role="research")
        st_403, _ = _http(f"{self.base}/api/tasks/{t_r['id']}", "PATCH", {"role": "build"}, token=self.research_tok)
        self.assertEqual(st_403, 403)

        # MCP board_update works cleanly
        ident = {"prefix": "abt_adm", "roles": ["*"], "role": "general", "harness": "claude", "admin": True, "human": False, "advisor": False, "label": "mcp-adm"}
        rpc = handle_mcp_jsonrpc(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "board_update", "arguments": {"task_id": t_r["id"], "priority": 4}}},
            ident,
            self.store,
        )
        self.assertFalse(rpc["result"]["isError"], rpc)
        updated_detail = self.store.get_task_detail(t_r["id"])
        self.assertEqual(updated_detail["task"]["priority"], 4)

    def test_dead_end_api_mcp_and_claim_next_injection(self) -> None:
        t = self.store.create_task("Fix flaky retry", role="build")
        st, de = _http(
            f"{self.base}/api/tasks/{t['id']}/dead-end",
            "POST",
            {"approach": "Infinite retry loop", "why_failed": "Wedged worker lock", "evidence": "log line 42"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, de)
        self.assertEqual(de["approach"], "Infinite retry loop")

        ident = {"prefix": "abt_adm", "roles": ["*"], "role": "general", "harness": "codex", "admin": True, "human": False, "advisor": False, "label": "codex-1"}
        rpc = handle_mcp_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "board_dead_end", "arguments": {"task_id": t["id"], "approach": "Sleep 600s", "why_failed": "Hit timeout"}},
            },
            ident,
            self.store,
        )
        self.assertFalse(rpc["result"]["isError"], rpc)

        claimed = self.store.claim_next(["build"], harness="claude", worker_id="w1")
        self.assertEqual(claimed["id"], t["id"])
        self.assertEqual(len(claimed["dead_ends"]), 2)
        approaches = {d["approach"] for d in claimed["dead_ends"]}
        self.assertEqual(approaches, {"Infinite retry loop", "Sleep 600s"})

    def test_schedules_cadence_anti_pileup_rest_and_mcp(self) -> None:
        base_ts = 1_700_000_000
        self.assertEqual(compute_next_run("every:6h", base_ts), base_ts + 6 * 3600)
        self.assertEqual(compute_next_run("every:15m", base_ts), base_ts + 15 * 60)
        self.assertGreater(compute_next_run("daily@09:00", base_ts), base_ts)
        self.assertGreater(compute_next_run("weekdays@13:00", base_ts), base_ts)
        self.assertGreater(compute_next_run("weekly:mon@12:00", base_ts), base_ts)
        self.assertGreater(compute_next_run("monthly:1@08:00", base_ts), base_ts)
        with self.assertRaises(BoardError):
            compute_next_run("every:1m", base_ts)
        with self.assertRaises(BoardError):
            compute_next_run("not-a-cadence", base_ts)

        st_c, c_res = _http(
            f"{self.base}/api/schedules",
            "POST",
            {
                "name": "Daily Triage",
                "cadence": "daily@09:00",
                "role": "research",
                "tier": "notify",
                "title_template": "Daily triage ({date})",
                "skip_if_open": True,
            },
            token=self.admin_tok,
        )
        self.assertEqual(st_c, 201, c_res)
        sid = c_res["schedule"]["id"]

        # Force due and tick once -> spawns 1 task
        conn = self.store._connect()
        try:
            with conn:
                conn.execute("UPDATE schedules SET next_run_at=? WHERE id=?", (100, sid))
        finally:
            conn.close()
        t1 = self.srv.schedules.tick_due_schedules(now=200)
        self.assertEqual(t1["triggered"], [sid])
        self.assertEqual(t1["skipped"], [])

        # Force due again while previous card is still open -> skip_if_open skips duplicate!
        conn = self.store._connect()
        try:
            with conn:
                conn.execute("UPDATE schedules SET next_run_at=? WHERE id=?", (150, sid))
        finally:
            conn.close()
        t2 = self.srv.schedules.tick_due_schedules(now=250)
        self.assertEqual(t2["triggered"], [])
        self.assertEqual(t2["skipped"], [sid])

        # Manual run ignores skip_if_open and spawns immediately
        st_r, r_res = _http(f"{self.base}/api/schedules/{sid}/run", "POST", {}, token=self.admin_tok)
        self.assertEqual(st_r, 200, r_res)
        self.assertFalse(r_res["skipped"])

        # MCP list & create
        ident = {"prefix": "abt_adm", "roles": ["*"], "role": "general", "harness": "claude", "admin": True, "human": False, "advisor": False, "label": "mcp-adm"}
        rpc_list = handle_mcp_jsonrpc(
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "board_schedules", "arguments": {}}},
            ident,
            self.store,
        )
        self.assertFalse(rpc_list["result"]["isError"])
        self.assertEqual(len(json.loads(rpc_list["result"]["content"][0]["text"])["schedules"]), 1)

        # Pause and delete via REST
        st_p, p_res = _http(f"{self.base}/api/schedules/{sid}", "PATCH", {"enabled": False}, token=self.admin_tok)
        self.assertEqual(st_p, 200)
        self.assertFalse(p_res["schedule"]["enabled"])
        st_d, _ = _http(f"{self.base}/api/schedules/{sid}", "DELETE", token=self.admin_tok)
        self.assertEqual(st_d, 200)

    def test_app_css_served_and_lint_budget_respected(self) -> None:
        st, css = _http(f"{self.base}/app.css")
        self.assertEqual(st, 200)
        self.assertIn("--surface", css)
        html_lines = len((REPO_DIR / "board" / "web" / "index.html").read_text(encoding="utf-8").splitlines())
        store_lines = len((REPO_DIR / "board" / "store.py").read_text(encoding="utf-8").splitlines())
        self.assertLess(html_lines, 4000)
        self.assertLess(store_lines, 3100)

    def test_cli_add_depends_on_local_and_http(self) -> None:
        cli_bin = str(REPO_DIR / "scripts/agent-board")
        base_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("AGENT_BOARD_URL", "AGENT_BOARD_TOKEN", "AGENT_BOARD_DB")
        }
        base_env["AGENT_BOARD_NO_UPDATE_CHECK"] = "1"
        base_env["AGENT_BOARD_CONFIG"] = str(self.root / "no-worker.json")

        # Local SQLite mode: comma-separated & repeatable --depends-on
        local_db = self.root / "cli_deps.db"
        loc_env = dict(base_env, AGENT_BOARD_DB=str(local_db))
        r1 = subprocess.run([cli_bin, "--json", "add", "Upstream 1", "--role", "general"], env=loc_env, capture_output=True, text=True, check=False)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        u1 = json.loads(r1.stdout)["id"]
        r2 = subprocess.run([cli_bin, "--json", "add", "Upstream 2", "--role", "general"], env=loc_env, capture_output=True, text=True, check=False)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        u2 = json.loads(r2.stdout)["id"]
        r3 = subprocess.run(
            [cli_bin, "--json", "add", "Downstream local", "--role", "general", "--priority", "5", "--depends-on", f"{u1},{u2}"],
            env=loc_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)
        d_local = json.loads(r3.stdout)
        self.assertEqual(set(d_local["depends_on"]), {u1, u2})
        self.assertEqual({u["id"] for u in d_local["unmet_dependencies"]}, {u1, u2})

        loc_store = BoardStore(local_db)
        claimed = loc_store.claim_next(["general"], "claude", "w-loc")
        self.assertIsNotNone(claimed)
        self.assertIn(claimed["id"], {u1, u2})
        loc_store.complete_task(claimed["id"], "w-loc", "done")
        claimed2 = loc_store.claim_next(["general"], "claude", "w-loc")
        self.assertIsNotNone(claimed2)
        self.assertEqual({claimed["id"], claimed2["id"]}, {u1, u2})
        loc_store.complete_task(claimed2["id"], "w-loc", "done")
        claimed3 = loc_store.claim_next(["general"], "claude", "w-loc")
        self.assertIsNotNone(claimed3)
        self.assertEqual(claimed3["id"], d_local["id"])

        # HTTP mode: repeatable --depends-on flags
        http_env = dict(base_env, AGENT_BOARD_URL=self.base, AGENT_BOARD_TOKEN=self.admin_tok)
        h1 = subprocess.run([cli_bin, "--json", "add", "HTTP up 1", "--role", "build"], env=http_env, capture_output=True, text=True, check=False)
        self.assertEqual(h1.returncode, 0, h1.stderr)
        hu1 = json.loads(h1.stdout)["id"]
        h2 = subprocess.run([cli_bin, "--json", "add", "HTTP up 2", "--role", "build"], env=http_env, capture_output=True, text=True, check=False)
        self.assertEqual(h2.returncode, 0, h2.stderr)
        hu2 = json.loads(h2.stdout)["id"]
        h3 = subprocess.run(
            [cli_bin, "--json", "add", "HTTP down", "--role", "build", "--priority", "5", "--depends-on", hu1, "--depends-on", hu2],
            env=http_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(h3.returncode, 0, h3.stderr)
        d_http = json.loads(h3.stdout)
        self.assertEqual(set(d_http["depends_on"]), {hu1, hu2})
        self.assertEqual({u["id"] for u in d_http["unmet_dependencies"]}, {hu1, hu2})


if __name__ == "__main__":
    unittest.main()
