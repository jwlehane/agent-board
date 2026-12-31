"""Tests for Awaiting-Ship deliverables, pinned Status/Next Action, PR extraction, and mark-shipped."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from board import cli, deliverables, mcp, server, store, tokens


class TestDeliverablesAndShipping(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "board.db"
        self.tok_path = self.root / "tokens.json"
        self.store = store.BoardStore(self.db_path, archive_days=7)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_extract_and_sanitize_deliverables(self) -> None:
        items = deliverables.extract_deliverables(
            text="Opened https://github.com/org/app/pull/42 and https://github.com/org/lib/pull/7. Also see javascript:alert(1) and file:///etc/passwd",
            explicit=[
                {"url": "https://github.com/org/app/pull/42", "label": "app#42"},
                {"url": "https://example.com/deploy", "kind": "deploy", "label": "Staging"},
                "data:text/html,<script>alert(1)</script>",
            ],
        )
        urls = [i["url"] for i in items]
        self.assertEqual(urls, [
            "https://github.com/org/app/pull/42",
            "https://example.com/deploy",
            "https://github.com/org/lib/pull/7",
        ])
        self.assertEqual(items[0]["kind"], "pr")
        self.assertEqual(items[0]["number"], 42)
        self.assertEqual(items[1]["kind"], "deploy")
        self.assertEqual(items[2]["kind"], "pr")

    def test_migration_v14_adds_columns_to_existing_db(self) -> None:
        legacy_db = self.root / "legacy.db"
        conn = sqlite3.connect(str(legacy_db))
        conn.execute(
            "CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'ready', "
            "role TEXT NOT NULL DEFAULT 'general', created_at INTEGER NOT NULL)"
        )
        conn.execute("INSERT INTO tasks(id, title, status, role, created_at) VALUES ('t_old', 'Old', 'done', 'backend', 100)")
        conn.commit()
        deliverables.apply_migration_v14(conn)
        deliverables.apply_migration_v14(conn)  # idempotent
        cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        conn.close()
        self.assertTrue({"deliverables_json", "next_human_action", "shipped_at", "shipped_by"} <= cols)

    def test_complete_with_pr_surfaces_in_today_blocks_auto_archive_and_ships(self) -> None:
        t = self.store.create_task("Ship mobile overhaul", role="web", tier="notify", priority=3)
        tid = t["id"]

        res = self.store.complete_task(
            tid,
            author="worker-1",
            evidence="Opened https://github.com/org/site/pull/110 and https://github.com/org/site/pull/111",
        )
        self.assertTrue(res["awaiting_ship"])
        self.assertEqual(len(res["deliverables"]), 2)
        self.assertIn("site#110", res["next_human_action"])

        detail = self.store.get_task_detail(tid)
        self.assertTrue(detail["task"]["awaiting_ship"])
        self.assertIsNone(detail["task"]["shipped_at"])

        # Backdate completed_at beyond 7d archive window — awaiting_ship must NOT auto-archive!
        old_ts = int(time.time()) - 10 * 86400
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("UPDATE tasks SET completed_at=? WHERE id=?", (old_ts, tid))
        conn.commit()
        conn.close()

        today_res = self.store.today()
        ship_items = [it for it in (today_res["top"] + today_res["more"]) if it["kind"] == "awaiting_ship"]
        self.assertEqual(len(ship_items), 1)
        self.assertEqual(ship_items[0]["tier"], "decision")
        self.assertEqual(ship_items[0]["task_ids"], [tid])
        self.assertEqual(self.store.get_task_detail(tid)["task"]["status"], "done")

        # Mark shipped clears awaiting_ship and removes it from Today
        shipped = self.store.ship_task(tid, actor="owner", note="Merged both PRs")
        self.assertTrue(shipped["ok"])
        self.assertFalse(shipped["awaiting_ship"])
        detail2 = self.store.get_task_detail(tid)
        self.assertFalse(detail2["task"]["awaiting_ship"])
        self.assertIsNotNone(detail2["task"]["shipped_at"])
        self.assertTrue(any("[Shipped]" in c["body"] for c in detail2["comments"]))

        today_after = self.store.today()
        self.assertFalse(any(it["kind"] == "awaiting_ship" for it in (today_after["top"] + today_after["more"])))

    def test_handoff_preserves_deliverables_and_next_action_through_completion(self) -> None:
        t = self.store.create_task("Gate release", role="ops", tier="notify", priority=2)
        tid = t["id"]
        self.store.handoff_task(
            tid,
            author="agent-a",
            harness="cli",
            observation="Ready to merge",
            conclusion="Awaiting merge",
            artifacts="https://github.com/org/ops/pull/9",
            next_human_action="Merge ops#9 and run deploy",
        )
        res = self.store.complete_task(tid, author="agent-a", evidence="Handed off earlier")
        self.assertTrue(res["awaiting_ship"])
        self.assertEqual(res["next_human_action"], "Merge ops#9 and run deploy")
        self.assertEqual(res["deliverables"][0]["label"], "ops#9")

    def test_http_static_ship_advisor_403_and_mcp(self) -> None:
        t = self.store.create_task("API ship test", role="backend", tier="notify", priority=2)
        tid = t["id"]
        self.store.complete_task(
            tid,
            author="bot",
            evidence="PR https://github.com/org/backend/pull/55",
            next_human_action="Merge backend#55",
        )

        adv_raw = tokens.issue_token(roles=["*"], label="advisor", advisor=True, path=self.tok_path)["token"]
        wrk_raw = tokens.issue_token(roles=["backend"], label="worker", path=self.tok_path)["token"]

        httpd = server.AgentBoardServer(
            ("127.0.0.1", 0),
            self.store,
            self.tok_path,
            local_admin=False,
        )
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            # Static JS module served cleanly
            with urlopen(f"http://127.0.0.1:{port}/deliverables.js", timeout=5) as r:
                self.assertEqual(r.status, 200)
                self.assertIn(b"renderStatusBanner", r.read())

            # Advisor token cannot ship (403)
            adv_req = Request(
                f"http://127.0.0.1:{port}/api/tasks/{tid}/ship",
                data=b"{}",
                headers={"Authorization": f"Bearer {adv_raw}", "Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(HTTPError) as ctx:
                urlopen(adv_req, timeout=5)
            self.assertEqual(ctx.exception.code, 403)

            # Lane worker/human can ship via HTTP
            ok_req = Request(
                f"http://127.0.0.1:{port}/api/tasks/{tid}/ship",
                data=json.dumps({"note": "Merged"}).encode("utf-8"),
                headers={"Authorization": f"Bearer {wrk_raw}", "Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(ok_req, timeout=5) as r:
                self.assertEqual(r.status, 200)
                body = json.loads(r.read().decode("utf-8"))
                self.assertTrue(body["ok"])
                self.assertFalse(body["awaiting_ship"])
        finally:
            httpd.shutdown()
            httpd.server_close()

        # MCP board_ship works and advisor does not see it
        self.assertNotIn("board_ship", mcp.ADVISOR_TOOLS)
        t2 = self.store.create_task("MCP ship test", role="backend", tier="notify", priority=1)
        r1 = mcp.handle_mcp_jsonrpc(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "board_complete",
                "arguments": {"task_id": t2["id"], "evidence": "https://github.com/org/backend/pull/56"},
            }},
            {"label": "agent", "roles": ["backend"], "admin": False, "advisor": False},
            self.store,
        )
        self.assertNotIn("error", r1)
        r2 = mcp.handle_mcp_jsonrpc(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "board_ship",
                "arguments": {"task_id": t2["id"], "note": "Shipped via MCP"},
            }},
            {"label": "owner", "roles": ["*"], "admin": True, "advisor": False},
            self.store,
        )
        res_mcp = json.loads(r2["result"]["content"][0]["text"])
        self.assertTrue(res_mcp["ok"])
        self.assertFalse(res_mcp["awaiting_ship"])

    def test_cli_local_ship_and_deliverable_flags(self) -> None:
        t = self.store.create_task("CLI ship test", role="cli", tier="notify", priority=1)
        tid = t["id"]
        rc1 = cli.main([
            "--db", str(self.db_path), "complete", tid,
            "--evidence", "done",
            "--deliverable", "https://github.com/org/cli/pull/88",
            "--next-action", "Merge cli#88",
        ])
        self.assertEqual(rc1, 0)
        self.assertTrue(self.store.get_task_detail(tid)["task"]["awaiting_ship"])
        rc2 = cli.main(["--db", str(self.db_path), "ship", tid, "--note", "Released"])
        self.assertEqual(rc2, 0)
        self.assertFalse(self.store.get_task_detail(tid)["task"]["awaiting_ship"])


if __name__ == "__main__":
    unittest.main()
