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
from board.tokens import (  # noqa: E402
    authorized_for_role,
    get_token_by_prefix,
    issue_token,
    list_tokens,
    load_registry,
    resolve_token,
    revoke_token,
    touch_token_usage,
    update_token,
)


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

    def test_list_tasks_prioritizes_active_statuses_over_many_done_cards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BoardStore(Path(tmp) / "board.db")
            # Insert 210 high-priority done tasks that would previously crowd out active tasks
            for i in range(210):
                t = store.create_task(f"Done #{i}", role="general", priority=5)
                store.complete_task(t["id"], author="worker", is_admin=True)
            t_ready = store.create_task("Active ready", role="general", priority=0)
            t_blocked = store.create_task("Active blocked", role="general", priority=0)
            store.block_task(t_blocked["id"], author="worker", kind="needs_input", reason="wait")
            t_review = store.create_task("Active review", role="general", priority=0)
            store.handoff_task(t_review["id"], author="worker", harness="agy", observation="o", conclusion="c")

            listed = store.list_tasks(limit=200)
            self.assertEqual(len(listed), 200)
            ids = {t["id"] for t in listed}
            self.assertIn(t_ready["id"], ids)
            self.assertIn(t_blocked["id"], ids)
            self.assertIn(t_review["id"], ids)
            # Active tasks must appear before done tasks
            self.assertEqual(listed[0]["status"], "review")
            self.assertEqual(listed[1]["status"], "blocked")
            self.assertEqual(listed[2]["status"], "ready")

    def test_token_last_used_tracking_and_sorting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tok_path = Path(tmp) / "tokens.json"
            t_unused = issue_token(["general"], harness="cli", label="unused", path=tok_path)
            t_older = issue_token(["backend"], harness="claude", label="older", path=tok_path)
            t_recent = issue_token(["frontend"], harness="agy", label="recent", path=tok_path)

            initial = list_tokens(tok_path)
            self.assertEqual(len(initial), 3)
            for rec in initial:
                self.assertIsNone(rec["last_used_at"])
                self.assertIsNone(rec["last_used_age_sec"])

            older_pref = t_older["record"]["prefix"]
            recent_pref = t_recent["record"]["prefix"]
            unused_pref = t_unused["record"]["prefix"]

            touch_token_usage(older_pref, tok_path, now=int(time.time()) - 120, min_interval_sec=0)
            ident = resolve_token(t_recent["token"], tok_path)
            self.assertIsNotNone(ident)

            ordered = list_tokens(tok_path)
            self.assertEqual([r["prefix"] for r in ordered], [recent_pref, older_pref, unused_pref])
            self.assertIsNotNone(ordered[0]["last_used_at"])
            self.assertGreaterEqual(ordered[0]["last_used_age_sec"], 0)
            self.assertIsNotNone(ordered[1]["last_used_at"])
            self.assertGreaterEqual(ordered[1]["last_used_age_sec"], 115)
            self.assertIsNone(ordered[2]["last_used_at"])
            self.assertIsNone(ordered[2]["last_used_age_sec"])

            reg = load_registry(tok_path)
            disk_by_pref = {r["prefix"]: r for r in reg["tokens"]}
            self.assertIsNotNone(disk_by_pref[recent_pref]["last_used_at"])
            self.assertIsNotNone(disk_by_pref[older_pref]["last_used_at"])
            self.assertIsNone(disk_by_pref[unused_pref]["last_used_at"])

    def test_update_token_roles_and_wildcard_default_role(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tok_path = Path(tmp) / "tokens.json"
            issued = issue_token(["backend"], harness="claude", label="duet", admin=False, path=tok_path)
            pref = issued["record"]["prefix"]

            updated = update_token(pref, roles=["*"], admin=False, label="duet-all", path=tok_path)
            self.assertIsNotNone(updated)
            assert updated is not None
            self.assertEqual(updated["roles"], ["*"])
            self.assertFalse(updated["admin"])
            self.assertEqual(updated["label"], "duet-all")

            ident = get_token_by_prefix(pref, tok_path)
            self.assertIsNotNone(ident)
            assert ident is not None
            self.assertEqual(ident["roles"], ["*"])
            self.assertEqual(ident["role"], "general")
            self.assertTrue(authorized_for_role(ident, "frontend"))
            self.assertTrue(authorized_for_role(ident, "chromebox"))
            self.assertFalse(ident["admin"])

            with self.assertRaises(ValueError):
                update_token(pref, roles=[], path=tok_path)


if __name__ == "__main__":
    unittest.main()
