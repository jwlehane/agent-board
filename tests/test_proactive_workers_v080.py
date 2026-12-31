"""Regression tests for proactive worker claiming, gating signals, stale hygiene, and multi-port discovery."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import sys
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.discovery import discover_boards, parse_discovery_ports
from board.store import BoardStore
from board import today as today_mod


class ProactiveWorkersV080Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "board.db"
        self.store = BoardStore(str(self.db_path))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_claim_next_picks_direct_assigned_worker_across_lanes(self) -> None:
        # Card sits in 'muse' lane, assigned explicitly to worker 'dev-box' (harness 'agy').
        card = self.store.create_task(
            "Cross-lane voice card",
            role="muse",
            priority=1,
            assigned_harness="agy",
            assigned_worker="dev-box",
        )
        # Another card sits in the worker's own lane ('backend') with higher priority or same lane.
        self.store.create_task("Regular backend card", role="backend", priority=2)

        claimed = self.store.claim_next(roles=["backend"], harness="agy", worker_id="dev-box")
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertEqual(claimed["id"], card["id"])

        # A different worker on 'backend' does not get the card assigned to 'dev-box'.
        self.store.create_task("Second muse card", role="muse", assigned_worker="dev-box")
        other = self.store.claim_next(roles=["backend"], harness="agy", worker_id="other-box")
        self.assertIsNotNone(other)
        assert other is not None
        self.assertEqual(other["role"], "backend")

    def test_claim_next_never_claims_unapproved_gate_even_if_assigned(self) -> None:
        self.store.create_task(
            "Gated assigned card",
            role="muse",
            tier="gate",
            assigned_worker="dev-box",
        )
        claimed = self.store.claim_next(roles=["backend"], harness="agy", worker_id="dev-box")
        self.assertIsNone(claimed)

    def test_create_gate_task_emits_gate_pending_webhook(self) -> None:
        received = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                ln = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(ln)
                received.append(json.loads(body.decode("utf-8")))
                self.send_response(200)
                self.end_headers()

            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                pass

        srv = HTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with mock.patch.dict(
                os.environ,
                {"AGENT_BOARD_WEBHOOK_URL": f"http://127.0.0.1:{port}/hook", "AGENT_BOARD_WEBHOOK_SECRET": "s"},
            ):
                gate_card = self.store.create_task("Needs approval", role="ops", tier="gate", priority=4)
                self.store.create_task("Normal card", role="ops", tier="notify", priority=2)
                for _ in range(30):
                    if received:
                        break
                    time.sleep(0.05)
        finally:
            srv.shutdown()
            srv.server_close()

        self.assertEqual(len(received), 1)
        self.assertEqual(received[0]["event"], "task.gate_pending")
        self.assertEqual(received[0]["data"]["task_id"], gate_card["id"])
        self.assertEqual(received[0]["data"]["tier"], "gate")

    def test_sweep_stale_skips_pinned_and_uses_stale_block_kind(self) -> None:
        old = int(time.time()) - 15 * 86400
        pinned = self.store.create_task("[PINNED] Fleet guide", role="default")
        normal = self.store.create_task("Old ready card", role="default")
        conn = self.store._connect()
        try:
            conn.execute("UPDATE tasks SET created_at=?, updated_at=? WHERE id IN (?, ?)", (old, old, pinned["id"], normal["id"]))
            conn.execute("UPDATE events SET created_at=? WHERE task_id IN (?, ?)", (old, pinned["id"], normal["id"]))
            conn.commit()
        finally:
            conn.close()

        res = self.store.sweep_stale_tasks(stale_days=10, apply=True)
        self.assertEqual(res["expired_count"], 1)
        self.assertEqual(res["tasks"][0]["id"], normal["id"])

        pinned_after = self.store.get_task_detail(pinned["id"])["task"]
        normal_after = self.store.get_task_detail(normal["id"])["task"]
        self.assertEqual(pinned_after["status"], "ready")
        self.assertEqual(normal_after["status"], "blocked")
        self.assertEqual(normal_after["block_kind"], "stale")

        today = today_mod.build({"cards": self.store.list_tasks(), "workers": self.store.list_workers(), "claims": [], "health": []})
        tiers_by_id = {it["task_id"]: it["tier"] for it in (today.get("visible", []) + today.get("rest", [])) if it.get("task_id")}
        self.assertNotEqual(tiers_by_id.get(normal["id"]), "input")

    def test_multi_port_discovery_parsing_and_probing(self) -> None:
        self.assertEqual(parse_discovery_ports("8731, 8732,bad,8731,99999"), [8731, 8732])
        self.assertEqual(parse_discovery_ports("", fallback_port=8740), [8740])

        seen_urls = []

        def fake_probe(url: str, timeout: float):
            seen_urls.append(url)
            if url.endswith(":8732"):
                return {"url": url, "board_id": "b-8732", "board_name": "Remote", "enrollment_enabled": False}
            return None

        with mock.patch.dict(os.environ, {"AGENT_BOARD_DISCOVERY_PORTS": "8731,8732"}):
            found = discover_boards(
                http_port=8731,
                include_localhost=True,
                include_lan=False,
                include_tailscale=True,
                tailscale_peers=["100.64.0.10"],
                health_probe=fake_probe,
            )

        self.assertIn("http://127.0.0.1:8731", seen_urls)
        self.assertIn("http://127.0.0.1:8732", seen_urls)
        self.assertIn("http://100.64.0.10:8731", seen_urls)
        self.assertIn("http://100.64.0.10:8732", seen_urls)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["board_id"], "b-8732")

    def test_cli_wrapper_ignores_conflicting_cwd_board_package(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        wrapper = repo_root / "scripts" / "agent-board"
        with tempfile.TemporaryDirectory() as td:
            shadow = Path(td) / "board"
            shadow.mkdir()
            (shadow / "__init__.py").write_text("", encoding="utf-8")
            (shadow / "cli.py").write_text("raise RuntimeError('SHADOWED_BY_CWD')\n", encoding="utf-8")
            proc = subprocess.run([str(wrapper), "--help"], cwd=td, capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertIn("Vendor-agnostic multi-agent Kanban CLI", proc.stdout)
            self.assertNotIn("SHADOWED_BY_CWD", proc.stderr)


if __name__ == "__main__":
    unittest.main()
