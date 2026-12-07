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

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402
from board.webhooks import sign_payload  # noqa: E402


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
        self.srv.store.complete_task(t1["id"], author="be-worker", is_admin=True)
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
            self.srv.store.complete_task(t["id"], author="tester", is_admin=True)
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


if __name__ == "__main__":
    unittest.main()
