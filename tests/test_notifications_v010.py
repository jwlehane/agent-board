"""Tests for v0.10.0 (P1) multi-channel proactive push notifications.

Covers:
- Migration 12 (`notification_channels` and `notification_deliveries`).
- All 5 adapters (Telegram, Slack, Discord, ntfy, custom HMAC webhook) against a
  local mock HTTP server (zero external network calls).
- All 5 proactive events (`task.gate_pending`, `task.review`, `task.blocked`,
  `task.unblocked` via dependency completion and manual unblock/requeue,
  `task.stale` via check-stale with cooldown dedupe and sweep_stale_tasks).
- Role & priority filtering, secret redaction, secret preservation & clear_secret.
- Admin/auth guards, SSRF/scheme/CRLF header validation.
- Synchronous test delivery, delivery history, static `/notifications.js`, CLI `notify`,
  MCP `board_notifications` / `board_notification_test`, env-webhook backwards compat,
  and `LINT_BUDGET.md` line ceilings.
"""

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
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.mcp import handle_mcp_jsonrpc  # noqa: E402
from board.migrations import MIGRATIONS, run_migrations  # noqa: E402
from board.notifications import NotificationManager  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402
from board.webhooks import sign_payload  # noqa: E402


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


class _MockReceiver:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.lock = threading.Lock()
        self.event = threading.Event()
        self.status_code = 200
        self.response_body = b'{"ok":true}'
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                with parent.lock:
                    parent.requests.append(
                        {
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "raw": raw,
                        }
                    )
                    parent.event.set()
                self.send_response(parent.status_code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(parent.response_body)))
                self.end_headers()
                self.wfile.write(parent.response_body)

        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def clear(self) -> None:
        with self.lock:
            self.requests.clear()
            self.event.clear()

    def wait_for(self, count: int, timeout: float = 3.0) -> list[dict]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self.lock:
                if len(self.requests) >= count:
                    return list(self.requests)
            time.sleep(0.03)
        with self.lock:
            return list(self.requests)

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


class TestNotificationsV010(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)
        self.admin_tok = issue_token(["*"], harness="cli", label="ops-admin", admin=True, path=self.tokens_path)["token"]
        self.lane_tok = issue_token(["ops"], harness="claude", label="ops-agent", admin=False, path=self.tokens_path)["token"]
        self.advisor_tok = issue_token(["*"], harness="advisor", label="adv", advisor=True, path=self.tokens_path)["token"]
        self.srv = AgentBoardServer(
            ("127.0.0.1", 0),
            self.store,
            self.tokens_path,
            public_url="https://board.example.test",
            board_name="DemoBoard",
            local_admin=False,
            scheduler_interval_sec=0,
        )
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.recv = _MockReceiver()

    def tearDown(self) -> None:
        self.recv.close()
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def _create_channel(self, payload: dict) -> dict:
        st, body = _http(f"{self.base}/api/notifications", "POST", payload, token=self.admin_tok)
        self.assertEqual(st, 201, body)
        return body["channel"]

    def test_migration_12_upgrades_older_db(self) -> None:
        legacy_db = self.root / "legacy.db"
        conn = sqlite3.connect(str(legacy_db))
        with conn:
            conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at INTEGER NOT NULL)")
            for v in range(1, 12):
                conn.execute("INSERT INTO schema_migrations VALUES (?, ?, 0)", (v, f"m{v}"))
        conn.close()
        res = run_migrations(legacy_db)
        self.assertEqual(res["current_version"], MIGRATIONS[-1][0])
        self.assertIn(12, [m["version"] for m in res["applied"]])
        conn = sqlite3.connect(str(legacy_db))
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        conn.close()
        self.assertIn("notification_channels", tables)
        self.assertIn("notification_deliveries", tables)

    def test_all_five_adapters_delivery_and_telegram_soft_error(self) -> None:
        # 1. Telegram
        tg_ch = self._create_channel({
            "name": "TG Ops",
            "kind": "telegram",
            "config": {"bot_token": "123456:SECRET_TG_TOKEN", "chat_id": "-100999", "api_base": self.recv.base_url},
        })
        st, res = _http(f"{self.base}/api/notifications/{tg_ch['id']}/test", "POST", {}, token=self.admin_tok)
        self.assertEqual(st, 200)
        self.assertTrue(res["ok"], res)
        req = self.recv.wait_for(1)[0]
        self.assertEqual(req["path"], "/bot123456:SECRET_TG_TOKEN/sendMessage")
        tg_body = json.loads(req["raw"].decode("utf-8"))
        self.assertEqual(tg_body["chat_id"], "-100999")
        self.assertEqual(tg_body["parse_mode"], "HTML")
        self.assertIn("DemoBoard", tg_body["text"])
        self.assertIn("https://board.example.test/#task=t_test", tg_body["text"])

        # Telegram HTTP 200 with ok=false must be treated as failure
        self.recv.clear()
        self.recv.response_body = b'{"ok":false,"description":"Bad Request: chat not found"}'
        st_f, res_f = _http(f"{self.base}/api/notifications/{tg_ch['id']}/test", "POST", {}, token=self.admin_tok)
        self.assertEqual(st_f, 200)
        self.assertFalse(res_f["ok"])
        self.assertIn("chat not found", res_f["error"])
        self.recv.response_body = b'{"ok":true}'

        # 2. Slack
        self.recv.clear()
        sl_ch = self._create_channel({"name": "Slack", "kind": "slack", "config": {"webhook_url": f"{self.recv.base_url}/slack/abc123"}})
        st, res = _http(f"{self.base}/api/notifications/{sl_ch['id']}/test", "POST", {}, token=self.admin_tok)
        self.assertTrue(res["ok"], res)
        sl_body = json.loads(self.recv.wait_for(1)[0]["raw"].decode("utf-8"))
        self.assertIn("blocks", sl_body)
        self.assertIn("DemoBoard", sl_body["text"])

        # 3. Discord
        self.recv.clear()
        dc_ch = self._create_channel({"name": "Discord", "kind": "discord", "config": {"webhook_url": f"{self.recv.base_url}/discord/xyz789", "username": "FleetBot"}})
        st, res = _http(f"{self.base}/api/notifications/{dc_ch['id']}/test", "POST", {}, token=self.admin_tok)
        self.assertTrue(res["ok"], res)
        dc_body = json.loads(self.recv.wait_for(1)[0]["raw"].decode("utf-8"))
        self.assertEqual(dc_body["username"], "FleetBot")
        self.assertEqual(dc_body["embeds"][0]["footer"]["text"], "agent-board · notification.test")

        # 4. ntfy
        self.recv.clear()
        nt_ch = self._create_channel({
            "name": "ntfy",
            "kind": "ntfy",
            "config": {"server_url": self.recv.base_url, "topic": "fleet-alerts", "auth_token": "tk_ntfy_secret_token"},
        })
        st, res = _http(f"{self.base}/api/notifications/{nt_ch['id']}/test", "POST", {}, token=self.admin_tok)
        self.assertTrue(res["ok"], res)
        nt_req = self.recv.wait_for(1)[0]
        self.assertEqual(nt_req["path"], "/fleet-alerts")
        self.assertEqual(nt_req["headers"].get("authorization"), "Bearer tk_ntfy_secret_token")
        self.assertIn("Title".lower(), nt_req["headers"])
        self.assertIn("click", nt_req["headers"])

        # 5. Custom HMAC webhook
        self.recv.clear()
        wh_ch = self._create_channel({
            "name": "Custom WH",
            "kind": "webhook",
            "config": {"url": f"{self.recv.base_url}/custom", "secret": "wh-hmac-secret-123", "headers": {"X-Team": "ops"}},
        })
        st, res = _http(f"{self.base}/api/notifications/{wh_ch['id']}/test", "POST", {}, token=self.admin_tok)
        self.assertTrue(res["ok"], res)
        wh_req = self.recv.wait_for(1)[0]
        self.assertEqual(wh_req["headers"].get("x-agent-board-event"), "notification.test")
        self.assertEqual(wh_req["headers"].get("x-team"), "ops")
        self.assertEqual(wh_req["headers"].get("x-agent-board-signature"), sign_payload(wh_req["raw"], "wh-hmac-secret-123"))

        # Delivery history recorded
        st_h, hist = _http(f"{self.base}/api/notifications/{tg_ch['id']}/deliveries?limit=10", token=self.admin_tok)
        self.assertEqual(st_h, 200)
        self.assertEqual(len(hist["deliveries"]), 2)
        self.assertFalse(hist["deliveries"][0]["ok"])
        self.assertTrue(hist["deliveries"][1]["ok"])

    def test_five_proactive_events_and_stale_cooldown_and_sweep(self) -> None:
        self._create_channel({
            "name": "All Events WH",
            "kind": "webhook",
            "config": {"url": f"{self.recv.base_url}/events", "secret": "ev-secret"},
        })
        # 1. task.gate_pending
        g = self.store.create_task("Deploy prod", role="ops", tier="gate", priority=4)
        # 2. task.review
        self.store.handoff_task(g["id"], author="worker-1", harness="claude", observation="Checked", conclusion="Ready")
        # 3. task.blocked
        b = self.store.create_task("Fix DNS", role="ops", priority=3)
        self.store.block_task(b["id"], author="worker-1", kind="needs_input", reason="Need zone ID")
        # 4a. task.unblocked via manual unblock/requeue
        self.store.unblock_or_requeue(b["id"], author="owner", note="Zone ID added")
        # 4b. task.unblocked via dependency completion
        up = self.store.create_task("Upstream", role="ops")
        down = self.store.create_task("Downstream", role="ops", depends_on=[up["id"]])
        self.store.complete_task(up["id"], author="worker-1")

        reqs = self.recv.wait_for(5, timeout=4.0)
        events = [json.loads(r["raw"].decode("utf-8"))["event"] for r in reqs]
        for expected in ("task.gate_pending", "task.review", "task.blocked", "task.unblocked"):
            self.assertIn(expected, events, f"Missing {expected} in {events}")
        self.assertGreaterEqual(events.count("task.unblocked"), 2, f"Expected 2 task.unblocked events, got {events}")
        self.assertTrue(any(json.loads(r["raw"].decode("utf-8"))["data"].get("task_id") == down["id"] for r in reqs))

        # 5a. task.stale via check-stale (skips [PINNED], deduplicates inside cooldown)
        self.recv.clear()
        old_ts = int(time.time()) - 15 * 86400
        pinned = self.store.create_task("[PINNED] Runbook", role="ops")
        stale = self.store.create_task("Idle task", role="ops")
        conn = self.store._connect()
        try:
            with conn:
                conn.execute("UPDATE tasks SET created_at=?, updated_at=?, status_changed_at=? WHERE id IN (?, ?)", (old_ts, old_ts, old_ts, pinned["id"], stale["id"]))
                conn.execute("UPDATE events SET created_at=? WHERE task_id IN (?, ?)", (old_ts, pinned["id"], stale["id"]))
        finally:
            conn.close()
        st1, c1 = _http(f"{self.base}/api/notifications/check-stale", "POST", {"cooldown_hours": 24}, token=self.admin_tok)
        self.assertEqual(st1, 200)
        self.assertEqual([a["task_id"] for a in c1["alerted"]], [stale["id"]])
        stale_reqs = self.recv.wait_for(1)
        self.assertEqual(json.loads(stale_reqs[0]["raw"].decode("utf-8"))["event"], "task.stale")

        # Second check-stale inside cooldown sends nothing
        st2, c2 = _http(f"{self.base}/api/notifications/check-stale", "POST", {"cooldown_hours": 24}, token=self.admin_tok)
        self.assertEqual(st2, 200)
        self.assertEqual(c2["alerted"], [])

        # 5b. sweep_stale_tasks(apply=True) also emits task.stale
        self.recv.clear()
        sw = self.store.sweep_stale_tasks(stale_days=10, apply=True)
        self.assertEqual(sw["expired_count"], 1)
        sw_reqs = self.recv.wait_for(2)
        sw_events = {json.loads(r["raw"].decode("utf-8"))["event"] for r in sw_reqs}
        self.assertIn("task.blocked", sw_events)
        self.assertIn("task.stale", sw_events)

    def test_role_priority_filter_redaction_secret_preserve_and_guards(self) -> None:
        ch = self._create_channel({
            "name": "Ops High",
            "kind": "webhook",
            "config": {"url": f"{self.recv.base_url}/filtered?api_key=leak", "secret": "supersecret-hmac-key", "headers": {"Authorization": "Bearer secret-hdr-token"}},
            "roles": ["ops"],
            "min_priority": 4,
        })
        # Redaction check
        st_l, listed = _http(f"{self.base}/api/notifications", token=self.admin_tok)
        self.assertEqual(st_l, 200)
        raw_listed = json.dumps(listed)
        self.assertNotIn("supersecret-hmac-key", raw_listed)
        self.assertNotIn("secret-hdr-token", raw_listed)
        self.assertNotIn("api_key=leak", raw_listed)
        self.assertTrue(listed["channels"][0]["config"]["has_secret"])

        # Preserve secret on PATCH with blank secret
        st_p, p_res = _http(
            f"{self.base}/api/notifications/{ch['id']}",
            "PATCH",
            {"name": "Ops Critical", "config": {"url": f"{self.recv.base_url}/filtered", "secret": ""}},
            token=self.admin_tok,
        )
        self.assertEqual(st_p, 200)
        self.assertTrue(p_res["channel"]["config"]["has_secret"])

        # Role + priority filtering
        self.store.create_task("Other lane", role="docs", tier="gate", priority=5)
        self.store.create_task("Low prio ops", role="ops", tier="gate", priority=2)
        high_ops = self.store.create_task("Critical ops", role="ops", tier="gate", priority=5)
        reqs = self.recv.wait_for(1)
        time.sleep(0.15)
        self.assertEqual(len(self.recv.requests), 1)
        self.assertEqual(json.loads(reqs[0]["raw"].decode("utf-8"))["data"]["task_id"], high_ops["id"])
        self.assertEqual(reqs[0]["headers"].get("x-agent-board-signature"), sign_payload(reqs[0]["raw"], "supersecret-hmac-key"))

        # clear_secret removes optional secret
        st_c, c_res = _http(
            f"{self.base}/api/notifications/{ch['id']}",
            "PATCH",
            {"config": {"url": f"{self.recv.base_url}/filtered", "secret": ""}, "clear_secret": True},
            token=self.admin_tok,
        )
        self.assertEqual(st_c, 200)
        self.assertFalse(c_res["channel"]["config"]["has_secret"])

        # Auth & admin guards
        self.assertEqual(_http(f"{self.base}/api/notifications")[0], 401)
        self.assertEqual(_http(f"{self.base}/api/notifications", token=self.lane_tok)[0], 403)
        self.assertEqual(_http(f"{self.base}/api/notifications", token=self.advisor_tok)[0], 403)
        self.assertEqual(_http(f"{self.base}/api/notifications", "POST", {"name": "x", "kind": "ntfy", "config": {"topic": "a"}}, token=self.lane_tok)[0], 403)

        # SSRF / scheme / topic / CRLF header validation
        for bad in (
            {"name": "bad1", "kind": "slack", "config": {"webhook_url": "file:///etc/passwd"}},
            {"name": "bad2", "kind": "discord", "config": {"webhook_url": "ftp://example.com/hook"}},
            {"name": "bad3", "kind": "webhook", "config": {"url": "javascript:alert(1)"}},
            {"name": "bad4", "kind": "ntfy", "config": {"topic": "bad topic/slash"}},
            {"name": "bad5", "kind": "webhook", "config": {"url": "https://example.com/h", "headers": {"X-Bad": "a\nb"}}},
            {"name": "bad6", "kind": "telegram", "config": {"bot_token": "bad token/x", "chat_id": "123"}},
        ):
            self.assertEqual(_http(f"{self.base}/api/notifications", "POST", bad, token=self.admin_tok)[0], 400, bad)

    def test_static_ui_cli_mcp_env_compat_and_lint_budget(self) -> None:
        st_js, js = _http(f"{self.base}/notifications.js")
        self.assertEqual(st_js, 200)
        self.assertIn("export function initNotifications", js)
        st_html, html_doc = _http(f"{self.base}/")
        self.assertEqual(st_html, 200)
        self.assertIn("notifications-card", html_doc)
        self.assertIn("/notifications.js", html_doc)

        # CLI notify add/list/test/delete/check-stale
        cli_env = {k: v for k, v in os.environ.items() if not k.startswith(("WORKER_", "AGENT_BOARD_", "CUSTOM_"))}
        def run_cli(*args: str) -> dict:
            proc = subprocess.run(
                [str(REPO_DIR / "scripts/agent-board"), "--url", self.base, "--token", self.admin_tok, *args],
                env=cli_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            return json.loads(proc.stdout)

        added = run_cli("notify", "add", "--name", "CLI WH", "--kind", "webhook", "--config", json.dumps({"url": f"{self.recv.base_url}/cli"}))
        cid = added["channel"]["id"]
        self.assertEqual(len(run_cli("notify", "list")["channels"]), 1)
        self.assertTrue(run_cli("notify", "test", cid)["ok"])
        self.assertEqual(run_cli("notify", "check-stale", "--dry-run")["checked"], 0)

        # MCP tools
        admin_ident = {"prefix": "abt_adm", "roles": ["*"], "role": "general", "harness": "claude", "admin": True, "human": False, "advisor": False, "label": "mcp"}
        lane_ident = {"prefix": "abt_op", "roles": ["ops"], "role": "ops", "harness": "claude", "admin": False, "human": False, "advisor": False, "label": "op"}
        m_list = handle_mcp_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "board_notifications", "arguments": {}}}, admin_ident, self.store)
        self.assertFalse(m_list["result"]["isError"])
        self.assertEqual(len(json.loads(m_list["result"]["content"][0]["text"])["channels"]), 1)
        m_forb = handle_mcp_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "board_notifications", "arguments": {}}}, lane_ident, self.store)
        self.assertTrue(m_forb["result"]["isError"])
        m_test = handle_mcp_jsonrpc({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "board_notification_test", "arguments": {"channel_id": cid}}}, admin_ident, self.store)
        self.assertFalse(m_test["result"]["isError"])
        self.assertTrue(run_cli("notify", "delete", cid)["deleted"])

        # Backwards compatibility: env-var webhook works alongside DB channels
        self.recv.clear()
        self._create_channel({"name": "DB WH", "kind": "webhook", "config": {"url": f"{self.recv.base_url}/db"}})
        with mock.patch.dict(os.environ, {"AGENT_BOARD_WEBHOOK_URL": f"{self.recv.base_url}/env", "AGENT_BOARD_WEBHOOK_SECRET": "env-sec"}):
            self.store.create_task("Dual webhook", role="ops", tier="gate")
            reqs = self.recv.wait_for(2)
        paths = {r["path"] for r in reqs}
        self.assertEqual(paths, {"/env", "/db"})

        # LINT_BUDGET ceilings
        self.assertLess(len((REPO_DIR / "board/web/index.html").read_text(encoding="utf-8").splitlines()), 4000)
        self.assertLess(len((REPO_DIR / "board/store.py").read_text(encoding="utf-8").splitlines()), 3100)
        self.assertLess(len((REPO_DIR / "board/server.py").read_text(encoding="utf-8").splitlines()), 1600)
        self.assertLess(len((REPO_DIR / "board/migrations.py").read_text(encoding="utf-8").splitlines()), 500)
        self.assertLess(len((REPO_DIR / "board/notifications.py").read_text(encoding="utf-8").splitlines()), 600)
        self.assertLess(len((REPO_DIR / "board/notification_adapters.py").read_text(encoding="utf-8").splitlines()), 600)


if __name__ == "__main__":
    unittest.main()
