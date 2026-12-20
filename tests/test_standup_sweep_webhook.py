"""Tests for /api/standup, /api/maintenance/sweep, CLI standup/sweep, and outbound HMAC webhooks."""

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
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402
from board.webhooks import emit_event, is_valid_webhook_url, sign_payload  # noqa: E402


class TestStandupSweepAndWebhooks(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "board.db"
        self.tokens_path = Path(self._tmp.name) / "tokens.json"
        self.admin_tok = issue_token(["*"], "cli", "test-admin", admin=True, path=self.tokens_path)["token"]
        self.lane_tok = issue_token(["backend"], "claude", "be-worker", admin=False, path=self.tokens_path)["token"]
        self.srv = AgentBoardServer(("127.0.0.1", 0), BoardStore(self.db_path), self.tokens_path, local_admin=False)
        self.port = self.srv.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def _req(self, method: str, path: str, token: str, body: dict | None = None):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Authorization": f"Bearer {token}"}
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=raw, headers=headers)
        resp = conn.getresponse()
        data = json.loads(resp.read().decode("utf-8"))
        conn.close()
        return resp.status, data

    def test_standup_endpoint_and_role_scoping(self) -> None:
        t1 = self.srv.store.create_task("Backend finished", role="backend")
        self.srv.store.complete_task(t1["id"], author="be-worker")
        t2 = self.srv.store.create_task("Ops blocked", role="ops")
        self.srv.store.block_task(t2["id"], author="ops-worker", kind="needs_input", reason="need key")

        st, admin_res = self._req("GET", "/api/standup?hours=24", self.admin_tok)
        self.assertEqual(st, 200)
        self.assertEqual(admin_res["counts"]["done"], 1)
        self.assertEqual(admin_res["counts"]["blocked"], 1)
        self.assertEqual(len(admin_res["completed_recent"]), 1)

        # Lane token sees only backend tasks
        st2, lane_res = self._req("GET", "/api/standup?hours=24", self.lane_tok)
        self.assertEqual(st2, 200)
        self.assertEqual(lane_res["counts"]["done"], 1)
        self.assertEqual(lane_res["counts"]["blocked"], 0)

        # CLI standup works cleanly
        cli = subprocess.run(
            [str(REPO_DIR / "scripts/agent-board"), "--url", self.base, "--token", self.admin_tok, "standup"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertIn("Agent Board Standup", cli.stdout)
        self.assertIn("Backend finished", cli.stdout)

    def test_stale_sweep_dry_run_apply_and_admin_guard(self) -> None:
        old = self.srv.store.create_task("Ancient untouched task", role="general")
        fresh = self.srv.store.create_task("Fresh task", role="general")
        # Backdate old task + its creation event by 15 days
        old_ts = int(time.time()) - 15 * 86400
        conn = sqlite3.connect(str(self.db_path))
        with conn:
            conn.execute("UPDATE tasks SET created_at=? WHERE id=?", (old_ts, old["id"]))
            conn.execute("UPDATE events SET created_at=? WHERE task_id=?", (old_ts, old["id"]))
        conn.close()

        # Non-admin rejected
        st_forbid, _ = self._req("POST", "/api/maintenance/sweep", self.lane_tok, {"stale_days": 10, "apply": False})
        self.assertEqual(st_forbid, 403)

        # Dry-run finds only the old card, mutates nothing
        st_dry, dry = self._req("POST", "/api/maintenance/sweep", self.admin_tok, {"stale_days": 10, "apply": False})
        self.assertEqual(st_dry, 200)
        self.assertTrue(dry["dry_run"])
        self.assertEqual([t["id"] for t in dry["tasks"]], [old["id"]])
        self.assertEqual(self.srv.store.get_task_detail(old["id"])["task"]["status"], "ready")

        # Apply transitions old card to blocked, leaves fresh card ready
        st_app, applied = self._req("POST", "/api/maintenance/sweep", self.admin_tok, {"stale_days": 10, "apply": True})
        self.assertEqual(st_app, 200)
        self.assertFalse(applied["dry_run"])
        self.assertEqual(applied["expired_count"], 1)
        self.assertEqual(self.srv.store.get_task_detail(old["id"])["task"]["status"], "blocked")
        self.assertEqual(self.srv.store.get_task_detail(fresh["id"])["task"]["status"], "ready")

    def test_outbound_webhook_hmac_delivery(self) -> None:
        received: list[tuple[dict, bytes]] = []
        evt_done = threading.Event()

        class HookHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                received.append((dict(self.headers), raw))
                self.send_response(200)
                self.end_headers()
                evt_done.set()

        hook_srv = ThreadingHTTPServer(("127.0.0.1", 0), HookHandler)
        hook_port = hook_srv.server_address[1]
        threading.Thread(target=hook_srv.serve_forever, daemon=True).start()

        prev_url = os.environ.get("AGENT_BOARD_WEBHOOK_URL")
        prev_sec = os.environ.get("AGENT_BOARD_WEBHOOK_SECRET")
        try:
            os.environ["AGENT_BOARD_WEBHOOK_URL"] = f"http://127.0.0.1:{hook_port}/hook"
            os.environ["AGENT_BOARD_WEBHOOK_SECRET"] = "topsecret-hmac-key"
            t = self.srv.store.create_task("Webhook test card", role="general")
            self.srv.store.complete_task(t["id"], author="tester")
            self.assertTrue(evt_done.wait(timeout=3.0), "Webhook was not received within 3s")
        finally:
            if prev_url is None:
                os.environ.pop("AGENT_BOARD_WEBHOOK_URL", None)
            else:
                os.environ["AGENT_BOARD_WEBHOOK_URL"] = prev_url
            if prev_sec is None:
                os.environ.pop("AGENT_BOARD_WEBHOOK_SECRET", None)
            else:
                os.environ["AGENT_BOARD_WEBHOOK_SECRET"] = prev_sec
            hook_srv.shutdown()
            hook_srv.server_close()

        headers, raw = received[0]
        lower_h = {k.lower(): v for k, v in headers.items()}
        self.assertEqual(lower_h.get("x-agent-board-event"), "task.done")
        self.assertEqual(lower_h.get("x-agent-board-signature"), sign_payload(raw, "topsecret-hmac-key"))
        payload = json.loads(raw.decode("utf-8"))
        self.assertEqual(payload["event"], "task.done")
        self.assertEqual(payload["data"]["title"], "Webhook test card")

    def test_webhook_url_scheme_validation(self) -> None:
        self.assertTrue(is_valid_webhook_url("http://127.0.0.1:8080/hook"))
        self.assertTrue(is_valid_webhook_url("https://hooks.example.com/events"))
        self.assertFalse(is_valid_webhook_url(""))
        self.assertFalse(is_valid_webhook_url("file:///etc/passwd"))
        self.assertFalse(is_valid_webhook_url("FILE:///etc/shadow"))
        self.assertFalse(is_valid_webhook_url("ftp://example.com/hook"))
        self.assertFalse(is_valid_webhook_url("javascript:alert(1)"))
        self.assertFalse(is_valid_webhook_url("http://"))
        self.assertFalse(is_valid_webhook_url("https://example.com/bad path"))

        with mock.patch.dict(os.environ, {"AGENT_BOARD_WEBHOOK_URL": "file:///etc/passwd"}):
            with mock.patch("board.webhooks.urlopen") as mock_open:
                emit_event("task.done", {"task_id": "t_123"})
                mock_open.assert_not_called()

    def test_block_and_approve_emit_webhooks(self) -> None:
        received: list[tuple[dict, bytes]] = []
        all_done = threading.Event()

        class HookHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                received.append((dict(self.headers), raw))
                self.send_response(200)
                self.end_headers()
                if len(received) >= 4:
                    all_done.set()

        hook_srv = ThreadingHTTPServer(("127.0.0.1", 0), HookHandler)
        hook_port = hook_srv.server_address[1]
        threading.Thread(target=hook_srv.serve_forever, daemon=True).start()

        try:
            with mock.patch.dict(
                os.environ,
                {
                    "AGENT_BOARD_WEBHOOK_URL": f"http://127.0.0.1:{hook_port}/hook",
                    "AGENT_BOARD_WEBHOOK_SECRET": "block-approve-secret",
                },
            ):
                t_blk = self.srv.store.create_task("Block webhook card", role="backend")
                self.srv.store.block_task(t_blk["id"], author="worker-1", kind="needs_input", reason="Missing env var")

                t_app = self.srv.store.create_task("Approve webhook card", role="backend", tier="gate")
                self.srv.store.handoff_task(
                    t_app["id"],
                    author="worker-1",
                    harness="claude",
                    observation="Ready for sign-off",
                    conclusion="Approve merge",
                )
                self.srv.store.approve_task(t_app["id"], approver="lead-admin", note="LGTM")
                self.assertTrue(all_done.wait(timeout=3.0), f"Expected 4 webhooks, got {len(received)}")
        finally:
            hook_srv.shutdown()
            hook_srv.server_close()

        events_by_name = {}
        for headers, raw in received:
            lower_h = {k.lower(): v for k, v in headers.items()}
            self.assertEqual(lower_h.get("x-agent-board-signature"), sign_payload(raw, "block-approve-secret"))
            payload = json.loads(raw.decode("utf-8"))
            events_by_name[payload["event"]] = payload["data"]

        self.assertIn("task.blocked", events_by_name)
        self.assertEqual(events_by_name["task.blocked"]["kind"], "needs_input")
        self.assertEqual(events_by_name["task.blocked"]["reason"], "Missing env var")
        self.assertIn("task.gate_pending", events_by_name)
        self.assertIn("task.review", events_by_name)
        self.assertIn("task.approved", events_by_name)
        self.assertEqual(events_by_name["task.approved"]["approver"], "lead-admin")
        self.assertEqual(events_by_name["task.approved"]["status"], "done")

    def test_invalid_query_and_maintenance_params_return_400(self) -> None:
        for bad_path in (
            "/api/standup?hours=abc",
            "/api/standup?hours=0",
            "/api/tasks?limit=abc",
            "/api/tasks?limit=-5",
        ):
            st, body = self._req("GET", bad_path, self.admin_tok)
            self.assertEqual(st, 400, f"Expected 400 for {bad_path}, got {st}: {body}")

        for bad_sweep in (
            {"stale_days": "abc", "apply": False},
            {"stale_days": 0, "apply": False},
            {"stale_days": -2, "apply": False},
            {"stale_days": None, "apply": False},
            {"stale_days": True, "apply": False},
            {"stale_days": 10, "apply": "maybe"},
        ):
            st, body = self._req("POST", "/api/maintenance/sweep", self.admin_tok, bad_sweep)
            self.assertEqual(st, 400, f"Expected 400 for sweep {bad_sweep}, got {st}: {body}")

        # String "false" must remain dry_run=True (never coerced to True via bool("false"))
        st_str_false, str_false_body = self._req("POST", "/api/maintenance/sweep", self.admin_tok, {"stale_days": 10, "apply": "false"})
        self.assertEqual(st_str_false, 200)
        self.assertTrue(str_false_body["dry_run"])

        st_prio, _ = self._req("POST", "/api/tasks", self.admin_tok, {"title": "Bad prio", "priority": "high"})
        self.assertEqual(st_prio, 400)


if __name__ == "__main__":
    unittest.main()
