"""Tests for server-side 10-day stale expiry in maintenance_store and AgentBoardServer._sched_loop."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.maintenance_store import (  # noqa: E402
    DEFAULT_STALE_DAYS,
    DEFAULT_STALE_SWEEP_INTERVAL_SEC,
    STALE_DAYS_ENV,
    STALE_SWEEP_INTERVAL_ENV,
    default_stale_days,
    default_stale_sweep_interval_sec,
)
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402


class TestServerStaleExpiry(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "board.db"
        self.tokens_path = Path(self._tmp.name) / "tokens.json"
        self.store = BoardStore(self.db_path)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _backdate_task(self, task_id: str, ts: int, *, backdate_events: bool = True, backdate_comments: bool = True) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            with conn:
                conn.execute(
                    "UPDATE tasks SET created_at=?, updated_at=?, status_changed_at=? WHERE id=?",
                    (ts, ts, ts, task_id),
                )
                if backdate_events:
                    conn.execute("UPDATE events SET created_at=? WHERE task_id=?", (ts, task_id))
                if backdate_comments:
                    conn.execute("UPDATE comments SET created_at=? WHERE task_id=?", (ts, task_id))
        finally:
            conn.close()

    def _create_old_ready(self, title: str, role: str = "general", age_days: int = 12, now_ts: int | None = None) -> dict:
        base = int(time.time()) if now_ts is None else now_ts
        task = self.store.create_task(title, role=role)
        self._backdate_task(task["id"], base - age_days * 86400)
        return task

    def test_env_defaults_and_kill_switch_parsing(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(STALE_DAYS_ENV, None)
            os.environ.pop(STALE_SWEEP_INTERVAL_ENV, None)
            self.assertEqual(default_stale_days(), DEFAULT_STALE_DAYS)
            self.assertEqual(default_stale_sweep_interval_sec(), DEFAULT_STALE_SWEEP_INTERVAL_SEC)

        for raw in ("", "   ", "abc", "-1", "-50"):
            with mock.patch.dict(os.environ, {STALE_DAYS_ENV: raw, STALE_SWEEP_INTERVAL_ENV: raw}):
                self.assertEqual(default_stale_days(), 10)
                self.assertEqual(default_stale_sweep_interval_sec(), 3600)

        with mock.patch.dict(os.environ, {STALE_DAYS_ENV: "0", STALE_SWEEP_INTERVAL_ENV: "0"}):
            self.assertEqual(default_stale_days(), 0)
            self.assertEqual(default_stale_sweep_interval_sec(), 0)

        with mock.patch.dict(os.environ, {STALE_DAYS_ENV: "14", STALE_SWEEP_INTERVAL_ENV: "900"}):
            self.assertEqual(default_stale_days(), 14)
            self.assertEqual(default_stale_sweep_interval_sec(), 900)

    def test_zero_stale_days_disables_sweep_and_tick_without_clamping(self) -> None:
        now_ts = int(time.time())
        old = self._create_old_ready("Very old ready card", age_days=20, now_ts=now_ts)

        sw_dry = self.store.sweep_stale_tasks(stale_days=0, apply=False, now=now_ts)
        self.assertTrue(sw_dry["disabled"])
        self.assertTrue(sw_dry["dry_run"])
        self.assertEqual(sw_dry["expired_count"], 0)

        sw_app = self.store.sweep_stale_tasks(stale_days=0, apply=True, now=now_ts)
        self.assertTrue(sw_app["disabled"])
        self.assertFalse(sw_app["dry_run"])
        self.assertEqual(sw_app["expired_count"], 0)
        self.assertEqual(self.store.get_task_detail(old["id"])["task"]["status"], "ready")

        tick_arg = self.store.tick_stale_expiry(stale_days=0, interval_sec=0, now=now_ts)
        self.assertTrue(tick_arg["disabled"])
        self.assertTrue(tick_arg["skipped"])
        self.assertEqual(tick_arg["expired_count"], 0)

        with mock.patch.dict(os.environ, {STALE_DAYS_ENV: "0"}):
            tick_env = self.store.tick_stale_expiry(interval_sec=0, now=now_ts)
        self.assertTrue(tick_env["disabled"])
        self.assertTrue(tick_env["skipped"])
        self.assertEqual(self.store.get_task_detail(old["id"])["task"]["status"], "ready")

    def test_exact_log_wording_timestamps_and_expiry_only_semantics(self) -> None:
        base_ts = int(time.time()) - 20 * 86400
        exp_ts = base_ts + 12 * 86400

        old_ready = self.store.create_task("Stale ready card", role="general")
        self._backdate_task(old_ready["id"], base_ts)

        blocked_transient = self.store.create_task("Old blocked transient", role="general")
        self.store.block_task(blocked_transient["id"], author="worker-1", kind="transient", reason="temporary issue")
        self._backdate_task(blocked_transient["id"], base_ts)

        blocked_stale = self.store.create_task("Already stale blocked", role="general")
        self.store.block_task(blocked_stale["id"], author="scheduler", kind="stale", reason="Auto-expired after 10d untouched in ready queue")
        self._backdate_task(blocked_stale["id"], base_ts)

        done_task = self.store.create_task("Old done card", role="general")
        self.store.complete_task(done_task["id"], author="worker-1", evidence="done")
        self._backdate_task(done_task["id"], base_ts)

        res = self.store.tick_stale_expiry(stale_days=10, interval_sec=3600, author="scheduler", now=exp_ts)
        self.assertFalse(res["skipped"])
        self.assertEqual(res["expired_count"], 1)
        self.assertEqual([t["id"] for t in res["tasks"]], [old_ready["id"]])

        detail = self.store.get_task_detail(old_ready["id"])
        task = detail["task"]
        self.assertEqual(task["status"], "blocked")
        self.assertEqual(task["block_kind"], "stale")
        self.assertEqual(task["block_reason"], "Auto-expired after 10d untouched in ready queue")
        self.assertEqual(task["updated_at"], exp_ts)
        self.assertEqual(task["status_changed_at"], exp_ts)

        comments = detail["comments"]
        self.assertEqual(len(comments), 1)
        self.assertEqual(comments[0]["author"], "scheduler")
        self.assertEqual(comments[0]["body"], "[stale-sweep] Auto-expired after 10d untouched in ready queue. Requeue if still needed.")
        self.assertEqual(comments[0]["created_at"], exp_ts)

        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            ev = conn.execute(
                "SELECT kind, payload, created_at FROM events WHERE task_id=? AND kind='stale_expired'",
                (old_ready["id"],),
            ).fetchone()
        finally:
            conn.close()
        self.assertIsNotNone(ev)
        self.assertEqual(ev["created_at"], exp_ts)
        self.assertEqual(json.loads(ev["payload"]), {"stale_days": 10, "author": "scheduler"})

        # Expiry-only: non-ready cards are never requeued or modified.
        tr_after = self.store.get_task_detail(blocked_transient["id"])["task"]
        self.assertEqual(tr_after["status"], "blocked")
        self.assertEqual(tr_after["block_kind"], "transient")
        self.assertEqual(tr_after["block_reason"], "temporary issue")

        st_after = self.store.get_task_detail(blocked_stale["id"])["task"]
        self.assertEqual(st_after["status"], "blocked")
        self.assertEqual(st_after["block_kind"], "stale")

        self.assertEqual(self.store.get_task_detail(done_task["id"])["task"]["status"], "done")

    def test_pinned_whitespace_activity_and_stale_alert_event_rules(self) -> None:
        now_ts = int(time.time())
        old_ts = now_ts - 15 * 86400
        recent_ts = now_ts - 2 * 86400

        pinned_upper = self._create_old_ready("[PINNED] Keep open", age_days=15, now_ts=now_ts)
        pinned_lower = self._create_old_ready("[pinned] keep open too", age_days=15, now_ts=now_ts)
        pinned_ws = self._create_old_ready("  \t[Pinned] Leading whitespace", age_days=15, now_ts=now_ts)

        recent_cmt = self._create_old_ready("Has recent comment", age_days=15, now_ts=now_ts)
        self.store.add_comment(recent_cmt["id"], "tester", "still relevant")
        self._backdate_task(recent_cmt["id"], old_ts, backdate_comments=False)

        requeued = self._create_old_ready("Recently requeued card", age_days=15, now_ts=now_ts)
        self.store.block_task(requeued["id"], author="tester", kind="needs_input", reason="hold")
        self.store.unblock_or_requeue(requeued["id"], author="admin", note="go ahead")
        self._backdate_task(requeued["id"], old_ts, backdate_events=False)

        alerted_only = self._create_old_ready("Only stale_alert recently", age_days=15, now_ts=now_ts)
        conn = sqlite3.connect(str(self.db_path))
        try:
            with conn:
                conn.execute(
                    "INSERT INTO events(task_id, run_id, kind, payload, created_at) VALUES (?, NULL, 'stale_alert', '{}', ?)",
                    (alerted_only["id"], recent_ts),
                )
        finally:
            conn.close()

        res = self.store.sweep_stale_tasks(stale_days=10, apply=True, now=now_ts)
        self.assertEqual([t["id"] for t in res["tasks"]], [alerted_only["id"]])
        for keep in (pinned_upper, pinned_lower, pinned_ws, recent_cmt, requeued):
            self.assertEqual(self.store.get_task_detail(keep["id"])["task"]["status"], "ready")
        self.assertEqual(self.store.get_task_detail(alerted_only["id"])["task"]["status"], "blocked")

    def test_cooldown_empty_sweep_error_retry_zero_interval_and_clock_rollback(self) -> None:
        t0 = int(time.time())

        # Empty sweep still records _last_stale_sweep_at so idle boards skip within interval.
        r1 = self.store.tick_stale_expiry(stale_days=10, interval_sec=3600, now=t0)
        self.assertFalse(r1["skipped"])
        self.assertEqual(r1["expired_count"], 0)
        self.assertEqual(self.store._last_stale_sweep_at, t0)

        old = self._create_old_ready("Appears during cooldown", age_days=15, now_ts=t0)
        r_skip = self.store.tick_stale_expiry(stale_days=10, interval_sec=3600, now=t0 + 100)
        self.assertTrue(r_skip["skipped"])
        self.assertEqual(r_skip["expired_count"], 0)
        self.assertEqual(self.store.get_task_detail(old["id"])["task"]["status"], "ready")

        # After cooldown elapses, the sweep runs and expires the card.
        r_run = self.store.tick_stale_expiry(stale_days=10, interval_sec=3600, now=t0 + 3600)
        self.assertFalse(r_run["skipped"])
        self.assertEqual(r_run["expired_count"], 1)
        self.assertEqual(self.store.get_task_detail(old["id"])["task"]["status"], "blocked")

        # Error inside sweep does NOT advance _last_stale_sweep_at so the next tick retries.
        store2 = BoardStore(Path(self._tmp.name) / "board2.db")
        with mock.patch.object(store2, "_sweep_stale_tasks_locked", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                store2.tick_stale_expiry(stale_days=10, interval_sec=3600, now=t0)
        self.assertIsNone(store2._last_stale_sweep_at)
        r_retry = store2.tick_stale_expiry(stale_days=10, interval_sec=3600, now=t0 + 1)
        self.assertFalse(r_retry["skipped"])
        self.assertEqual(store2._last_stale_sweep_at, t0 + 1)

        # interval_sec=0 runs consecutive calls even at the exact same integer timestamp.
        c1 = self.store.tick_stale_expiry(stale_days=10, interval_sec=0, now=t0 + 5000)
        c2 = self.store.tick_stale_expiry(stale_days=10, interval_sec=0, now=t0 + 5000)
        self.assertFalse(c1["skipped"])
        self.assertFalse(c2["skipped"])

        # Backward wall-clock jump (now < last) does not wedge the next sweep.
        r_back = self.store.tick_stale_expiry(stale_days=10, interval_sec=3600, now=t0 + 1000)
        self.assertFalse(r_back["skipped"])
        self.assertEqual(self.store._last_stale_sweep_at, t0 + 1000)

    def test_emit_event_runs_outside_store_lock(self) -> None:
        now_ts = int(time.time())
        old = self._create_old_ready("Lock check card", age_days=12, now_ts=now_ts)
        emitted: list[tuple[str, dict, bool]] = []

        def fake_emit(event_name: str, payload: dict) -> None:
            acquired = [False]

            def probe() -> None:
                got = self.store._lock.acquire(timeout=1.0)
                acquired[0] = got
                if got:
                    self.store._lock.release()

            th = threading.Thread(target=probe)
            th.start()
            th.join(timeout=2.0)
            emitted.append((event_name, payload, acquired[0]))

        with mock.patch("board.maintenance_store.emit_event", side_effect=fake_emit):
            res = self.store.tick_stale_expiry(stale_days=10, interval_sec=0, now=now_ts)

        self.assertEqual(res["expired_count"], 1)
        self.assertEqual([e[0] for e in emitted], ["task.blocked", "task.stale"])
        self.assertTrue(all(e[2] for e in emitted), "store._lock was still held during emit_event")
        self.assertEqual(emitted[0][1]["task_id"], old["id"])
        self.assertEqual(emitted[0][1]["kind"], "stale")
        self.assertIn("auto-expired after", emitted[0][1]["reason"].lower())

    def test_server_sched_loop_expires_before_stale_alerts_without_double_fire(self) -> None:
        received: list[dict] = []
        lock = threading.Lock()

        class HookHandler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                with lock:
                    received.append(json.loads(raw.decode("utf-8")))
                self.send_response(200)
                self.end_headers()

        hook_srv = ThreadingHTTPServer(("127.0.0.1", 0), HookHandler)
        hook_port = hook_srv.server_address[1]
        threading.Thread(target=hook_srv.serve_forever, daemon=True).start()

        now_ts = int(time.time())
        old_ready = self._create_old_ready("Loop stale ready", age_days=12, now_ts=now_ts)
        old_pinned = self._create_old_ready("[PINNED] Loop pinned", age_days=12, now_ts=now_ts)
        fresh = self.store.create_task("Loop fresh ready", role="general")
        old_blocked = self.store.create_task("Loop blocked transient", role="general")
        self.store.block_task(old_blocked["id"], author="worker-1", kind="transient", reason="network glitch")
        self._backdate_task(old_blocked["id"], now_ts - 12 * 86400)

        srv = None
        try:
            with mock.patch.dict(os.environ, {"AGENT_BOARD_WEBHOOK_URL": f"http://127.0.0.1:{hook_port}/hook"}):
                srv = AgentBoardServer(
                    ("127.0.0.1", 0),
                    self.store,
                    self.tokens_path,
                    local_admin=False,
                    scheduler_interval_sec=0.05,
                    stale_days=10,
                    stale_sweep_interval_sec=0,
                )
                deadline = time.time() + 3.0
                while time.time() < deadline:
                    if self.store.get_task_detail(old_ready["id"])["task"]["status"] == "blocked":
                        break
                    time.sleep(0.05)
                # Give async webhook threads and at least one extra scheduler tick time to settle.
                time.sleep(0.25)
                srv.server_close()
                srv = None
        finally:
            if srv is not None:
                srv.server_close()
            hook_srv.shutdown()
            hook_srv.server_close()

        expired = self.store.get_task_detail(old_ready["id"])
        self.assertEqual(expired["task"]["status"], "blocked")
        self.assertEqual(expired["task"]["block_kind"], "stale")
        self.assertEqual(expired["task"]["block_reason"], "Auto-expired after 10d untouched in ready queue")
        self.assertTrue(any("[stale-sweep]" in c["body"] and "Auto-expired after 10d" in c["body"] for c in expired["comments"]))

        self.assertEqual(self.store.get_task_detail(old_pinned["id"])["task"]["status"], "ready")
        self.assertEqual(self.store.get_task_detail(fresh["id"])["task"]["status"], "ready")
        blk_after = self.store.get_task_detail(old_blocked["id"])["task"]
        self.assertEqual(blk_after["status"], "blocked")
        self.assertEqual(blk_after["block_kind"], "transient")

        with lock:
            for_expired = [ev for ev in received if ev.get("data", {}).get("task_id") == old_ready["id"]]
        self.assertEqual(sum(1 for ev in for_expired if ev.get("event") == "task.blocked"), 1)
        self.assertEqual(sum(1 for ev in for_expired if ev.get("event") == "task.stale"), 1, for_expired)

    def test_server_sched_loop_respects_stale_days_zero(self) -> None:
        old = self._create_old_ready("Disabled loop stale card", age_days=15)
        srv = AgentBoardServer(
            ("127.0.0.1", 0),
            self.store,
            self.tokens_path,
            local_admin=False,
            scheduler_interval_sec=0.05,
            stale_days=0,
            stale_sweep_interval_sec=0,
        )
        try:
            time.sleep(0.25)
        finally:
            srv.server_close()
        self.assertEqual(self.store.get_task_detail(old["id"])["task"]["status"], "ready")


if __name__ == "__main__":
    unittest.main()
