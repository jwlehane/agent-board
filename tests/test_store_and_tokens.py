"""Unit tests for board/store.py and board/tokens.py."""

from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.store import BoardError, BoardStore  # noqa: E402
from board.tokens import authorized_for_role, issue_token, list_tokens, resolve_token, revoke_token  # noqa: E402


class TestStoreAndTokens(unittest.TestCase):
    def test_token_hashing_resolution_and_revocation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tok_path = Path(tmp) / "tokens.json"
            issued = issue_token(["backend", "general"], harness="claude", label="mac-claude", admin=False, path=tok_path)
            raw = issued["token"]
            self.assertTrue(raw.startswith("abt_"))

            # Raw secret must never be stored on disk
            disk_txt = tok_path.read_text(encoding="utf-8")
            self.assertNotIn(raw, disk_txt)

            ident = resolve_token(f"Bearer {raw}", tok_path)
            self.assertIsNotNone(ident)
            assert ident is not None
            self.assertEqual(ident["harness"], "claude")
            self.assertFalse(ident["admin"])
            self.assertTrue(authorized_for_role(ident, "backend"))
            self.assertFalse(authorized_for_role(ident, "finance"))

            self.assertEqual(len(list_tokens(tok_path)), 1)
            self.assertEqual(revoke_token(issued["record"]["prefix"], tok_path), 1)
            self.assertIsNone(resolve_token(raw, tok_path))

    def test_atomic_claim_gate_enforcement_and_lease_expiry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BoardStore(Path(tmp) / "board.db")
            t_low = store.create_task("Low prio", role="backend", priority=1)
            t_high = store.create_task("High prio", role="backend", priority=4)
            t_gate = store.create_task("Gate task", role="backend", tier="gate", priority=5)

            # Non-admin worker cannot claim unapproved gate task; gets highest ready non-gate
            claimed = store.claim_next(["backend"], harness="agy", worker_id="w1", allow_gate=False)
            self.assertIsNotNone(claimed)
            assert claimed is not None
            self.assertEqual(claimed["id"], t_high["id"])
            self.assertEqual(claimed["status"], "running")

            # Gate task cannot be completed by non-admin before approval
            with self.assertRaises(BoardError) as ctx:
                store.complete_task(t_gate["id"], author="w1", is_admin=False)
            self.assertEqual(ctx.exception.status_code, 403)

            # Force lease expiry and confirm automatic sweep blocks card as transient
            conn = store._connect()
            conn.execute("UPDATE tasks SET lease_expires_at=? WHERE id=?", (int(time.time()) - 10, t_high["id"]))
            conn.close()

            tasks = store.list_tasks()
            by_id = {t["id"]: t for t in tasks}
            self.assertEqual(by_id[t_high["id"]]["status"], "blocked")
            self.assertEqual(by_id[t_high["id"]]["block_kind"], "transient")

            # Handoff + admin approve transitions to done
            store.handoff_task(t_low["id"], "w1", "agy", observation="Checked", conclusion="Ready to merge")
            self.assertEqual(store.get_task_detail(t_low["id"])["task"]["status"], "review")
            res = store.approve_task(t_low["id"], approver="admin")
            self.assertEqual(res["status"], "done")

    def test_worker_heartbeat_and_remote_config_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BoardStore(Path(tmp) / "board.db")
            w = store.worker_heartbeat("box-1", "chromebox", "agy", roles=["general"], fallbacks=[], mem_avail_mb=1200)
            self.assertEqual(w["status"], "idle")
            self.assertTrue(w["online"])
            self.assertEqual(w["mem_avail_mb"], 1200)

            # Admin pauses worker and updates roles
            upd = store.update_worker_config("box-1", paused=True, roles=["backend"], fallbacks=["general"])
            self.assertTrue(upd["paused"])
            self.assertEqual(upd["roles"], ["backend"])

            # Subsequent worker heartbeat preserves server-side pause and role override
            w2 = store.worker_heartbeat("box-1", "chromebox", "agy", roles=["general"], status="idle")
            self.assertTrue(w2["paused"])
            self.assertEqual(w2["status"], "paused")
            self.assertEqual(w2["roles"], ["backend"])


if __name__ == "__main__":
    unittest.main()
