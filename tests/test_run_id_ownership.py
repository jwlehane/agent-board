"""Tests for run_id ownership enforcement in board/store.py and board/reviews_store.py."""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardError, BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "board.db"
        self.store = BoardStore(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def expire_build_lease(self, task_id: str) -> None:
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE tasks SET lease_expires_at=? WHERE id=?", (int(time.time()) - 10, task_id))
        conn.commit()
        conn.close()

    def expire_review_lease(self, task_id: str) -> None:
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE tasks SET review_lease_expires_at=? WHERE id=?", (int(time.time()) - 10, task_id))
        conn.commit()
        conn.close()

    def assert_board_error(self, code: int, fn, *args, **kwargs) -> BoardError:
        with self.assertRaises(BoardError) as ctx:
            fn(*args, **kwargs)
        self.assertEqual(ctx.exception.status_code, code, str(ctx.exception))
        return ctx.exception

    def task_row(self, task_id: str) -> dict:
        return self.store.get_task_detail(task_id)["task"]

    def run_row(self, run_id: int) -> dict:
        conn = sqlite3.connect(self.db)
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM runs WHERE id=?", (int(run_id),)).fetchone()
        conn.close()
        assert row is not None
        return dict(row)


class TestRunIdOwnership(_StoreCase):
    def test_active_run_id_succeeds_on_all_verbs(self) -> None:
        for verb in ("heartbeat", "handoff", "complete", "block"):
            with self.subTest(verb=verb):
                t = self.store.create_task(f"Task {verb}", role="general")
                c = self.store.claim_next(["general"], harness="cli", worker_id="worker-a")
                assert c is not None
                rid = c["run_id"]
                if verb == "heartbeat":
                    res = self.store.heartbeat_task(t["id"], run_id=rid, lease_sec=600, worker_id="worker-a")
                    self.assertTrue(res["ok"])
                    self.assertIsNone(self.run_row(rid)["ended_at"])
                elif verb == "handoff":
                    res = self.store.handoff_task(
                        t["id"], "worker-a", "cli", observation="o", conclusion="c", run_id=rid, worker_id="worker-a"
                    )
                    self.assertEqual(res["status"], "review")
                    self.assertEqual(self.run_row(rid)["outcome"], "review")
                elif verb == "complete":
                    res = self.store.complete_task(
                        t["id"], "worker-a", evidence="done", run_id=rid, worker_id="worker-a"
                    )
                    self.assertEqual(res["status"], "done")
                    self.assertEqual(self.run_row(rid)["outcome"], "completed")
                elif verb == "block":
                    res = self.store.block_task(
                        t["id"], "worker-a", kind="transient", reason="retry", run_id=rid, worker_id="worker-a"
                    )
                    self.assertEqual(res["status"], "blocked")
                    self.assertEqual(self.run_row(rid)["outcome"], "blocked")

    def test_stale_run_id_after_lease_expiry_and_reclaim_is_refused(self) -> None:
        t = self.store.create_task("Long build", role="general")
        claim_a = self.store.claim_next(["general"], harness="cli", worker_id="worker-a")
        assert claim_a is not None
        run_a = claim_a["run_id"]

        self.expire_build_lease(t["id"])
        # Sweep happens via list_tasks; admin requeues; Worker B claims.
        self.store.list_tasks()
        self.store.unblock_or_requeue(t["id"], author="admin")
        claim_b = self.store.claim_next(["general"], harness="cli", worker_id="worker-b", lease_sec=1200)
        assert claim_b is not None
        run_b = claim_b["run_id"]
        self.assertNotEqual(run_a, run_b)
        lease_before = self.task_row(t["id"])["lease_expires_at"]

        self.assert_board_error(409, self.store.heartbeat_task, t["id"], run_id=run_a)
        self.assert_board_error(409, self.store.complete_task, t["id"], "worker-a", evidence="late", run_id=run_a)
        self.assert_board_error(
            409, self.store.block_task, t["id"], "worker-a", kind="transient", reason="deadman", run_id=run_a
        )
        self.assert_board_error(
            409, self.store.handoff_task, t["id"], "worker-a", "cli", observation="o", conclusion="c", run_id=run_a
        )

        # Worker B's active run and lease must be completely untouched.
        after = self.task_row(t["id"])
        self.assertEqual(after["status"], "running")
        self.assertEqual(after["worker_id"], "worker-b")
        self.assertEqual(after["lease_expires_at"], lease_before)
        self.assertIsNone(self.run_row(run_b)["ended_at"])

    def test_stale_run_id_after_lease_expiry_before_reclaim_is_refused(self) -> None:
        calls = [
            lambda tid, rid: self.store.heartbeat_task(tid, run_id=rid),
            lambda tid, rid: self.store.complete_task(tid, "worker-a", evidence="late", run_id=rid),
            lambda tid, rid: self.store.block_task(tid, "worker-a", kind="transient", reason="deadman", run_id=rid),
            lambda tid, rid: self.store.handoff_task(
                tid, "worker-a", "cli", observation="o", conclusion="c", run_id=rid
            ),
        ]
        for idx, fn in enumerate(calls):
            with self.subTest(case=idx):
                t = self.store.create_task(f"Expire before reclaim {idx}", role="general")
                c = self.store.claim_next(["general"], harness="cli", worker_id="worker-a")
                assert c is not None
                self.expire_build_lease(t["id"])
                err = self.assert_board_error(409, fn, t["id"], c["run_id"])
                self.assertIn("expired", str(err).lower())
                # Verify the stale call did not mutate the task to done/review or extend its lease.
                self.assertNotIn(self.task_row(t["id"])["status"], ("done", "review"))
                self.store.list_tasks()
                self.assertEqual(self.task_row(t["id"])["status"], "blocked")
                self.assertEqual(self.run_row(c["run_id"])["outcome"], "expired")

    def test_stale_run_id_after_requeue_even_same_worker_is_refused(self) -> None:
        t = self.store.create_task("Requeued task", role="general")
        c1 = self.store.claim_next(["general"], harness="cli", worker_id="worker-a")
        assert c1 is not None
        r1 = c1["run_id"]

        self.store.unblock_or_requeue(t["id"], author="admin", note="restart")
        self.assertEqual(self.run_row(r1)["outcome"], "requeued")
        c2 = self.store.claim_next(["general"], harness="cli", worker_id="worker-a")
        assert c2 is not None
        r2 = c2["run_id"]
        self.assertNotEqual(r1, r2)

        self.assert_board_error(409, self.store.heartbeat_task, t["id"], run_id=r1)
        self.assert_board_error(409, self.store.complete_task, t["id"], "worker-a", evidence="stale", run_id=r1)
        self.assert_board_error(409, self.store.block_task, t["id"], "worker-a", kind="transient", reason="stale", run_id=r1)
        self.assert_board_error(
            409, self.store.handoff_task, t["id"], "worker-a", "cli", observation="o", conclusion="c", run_id=r1
        )

        # Run 2 succeeds.
        res = self.store.complete_task(t["id"], "worker-a", evidence="fresh", run_id=r2, worker_id="worker-a")
        self.assertEqual(res["status"], "done")

    def test_nonexistent_cross_task_and_closed_task_run_ids_are_refused(self) -> None:
        t1 = self.store.create_task("Task 1", role="general")
        t2 = self.store.create_task("Task 2", role="general")
        c1 = self.store.claim_next(["general"], harness="cli", worker_id="worker-a")
        assert c1 is not None
        r1 = c1["run_id"]

        # Nonexistent run_id
        self.assert_board_error(409, self.store.heartbeat_task, t1["id"], run_id=999999)
        # Run id belonging to another task
        self.assert_board_error(409, self.store.heartbeat_task, t2["id"], run_id=r1)
        self.assert_board_error(409, self.store.complete_task, t2["id"], "worker-a", evidence="x", run_id=r1)

        # Closed task run_id (completed, blocked, archived)
        self.store.complete_task(t1["id"], "worker-a", evidence="done", run_id=r1)
        self.assert_board_error(409, self.store.heartbeat_task, t1["id"], run_id=r1)
        self.assert_board_error(409, self.store.complete_task, t1["id"], "worker-a", evidence="again", run_id=r1)
        self.assert_board_error(409, self.store.block_task, t1["id"], "worker-a", kind="transient", reason="x", run_id=r1)
        self.assert_board_error(
            409, self.store.handoff_task, t1["id"], "worker-a", "cli", observation="o", conclusion="c", run_id=r1
        )

        self.store.archive_task(t1["id"], author="admin", is_admin=True)
        self.assert_board_error(409, self.store.complete_task, t1["id"], "worker-a", evidence="arch", run_id=r1)

        t3 = self.store.create_task("Task 3", role="general", priority=5)
        c3 = self.store.claim_next(["general"], harness="cli", worker_id="worker-a")
        assert c3 is not None
        self.assertEqual(c3["id"], t3["id"])
        self.store.block_task(t3["id"], "worker-a", kind="needs_input", reason="q", run_id=c3["run_id"])
        self.assert_board_error(409, self.store.heartbeat_task, t3["id"], run_id=c3["run_id"])
        self.assert_board_error(409, self.store.complete_task, t3["id"], "worker-a", evidence="x", run_id=c3["run_id"])

    def test_mismatched_worker_id_with_and_without_run_id_is_refused(self) -> None:
        t = self.store.create_task("Owned task", role="general")
        c = self.store.claim_next(["general"], harness="cli", worker_id="worker-a")
        assert c is not None
        rid = c["run_id"]

        # With active run_id
        self.assert_board_error(409, self.store.heartbeat_task, t["id"], run_id=rid, worker_id="worker-b")
        self.assert_board_error(
            409, self.store.complete_task, t["id"], "worker-b", evidence="hijack", run_id=rid, worker_id="worker-b"
        )
        self.assert_board_error(
            409, self.store.block_task, t["id"], "worker-b", kind="transient", reason="h", run_id=rid, worker_id="worker-b"
        )
        self.assert_board_error(
            409,
            self.store.handoff_task,
            t["id"],
            "worker-b",
            "cli",
            observation="o",
            conclusion="c",
            run_id=rid,
            worker_id="worker-b",
        )

        # Without run_id on running card
        self.assert_board_error(409, self.store.heartbeat_task, t["id"], worker_id="worker-b")
        self.assert_board_error(
            409, self.store.complete_task, t["id"], "worker-b", evidence="hijack", worker_id="worker-b"
        )
        self.assert_board_error(
            409, self.store.block_task, t["id"], "worker-b", kind="transient", reason="h", worker_id="worker-b"
        )

        # Without run_id when card is ready, blocked, or done
        self.store.block_task(t["id"], "worker-a", kind="needs_input", reason="wait", run_id=rid)
        self.assert_board_error(409, self.store.complete_task, t["id"], "worker-a", evidence="x", worker_id="worker-a")
        self.store.unblock_or_requeue(t["id"], author="admin")
        self.assert_board_error(
            409, self.store.handoff_task, t["id"], "worker-a", "cli", observation="o", conclusion="c", worker_id="worker-a"
        )
        t_done = self.store.create_task("Already done", role="general")
        self.store.complete_task(t_done["id"], "admin", evidence="ok")
        self.assert_board_error(409, self.store.block_task, t_done["id"], "worker-a", worker_id="worker-a")

    def test_same_run_handoff_then_complete_and_gate_pair_precedence(self) -> None:
        # conclusion='review' must NOT break same-run handoff -> complete
        t = self.store.create_task("Handoff then complete", role="general", tier="notify")
        c = self.store.claim_next(["general"], harness="cli", worker_id="worker-a")
        assert c is not None
        r1 = c["run_id"]
        self.store.handoff_task(
            t["id"], "worker-a", "cli", observation="done", conclusion="review", run_id=r1, worker_id="worker-a"
        )
        # Other verbs are still refused after handoff.
        self.assert_board_error(409, self.store.heartbeat_task, t["id"], run_id=r1)
        self.assert_board_error(409, self.store.block_task, t["id"], "worker-a", kind="transient", reason="x", run_id=r1)
        self.assert_board_error(
            409, self.store.handoff_task, t["id"], "worker-a", "cli", observation="o", conclusion="c2", run_id=r1
        )
        # Same-run complete succeeds once and flips outcome to 'completed'.
        res = self.store.complete_task(t["id"], "worker-a", evidence="wrapped", run_id=r1, worker_id="worker-a")
        self.assertEqual(res["status"], "done")
        self.assertEqual(self.run_row(r1)["outcome"], "completed")
        # Replay fails.
        self.assert_board_error(409, self.store.complete_task, t["id"], "worker-a", evidence="replay", run_id=r1)

        # Cross-cycle spoof: handoff(R1) -> requeue -> handoff(None) -> complete(R1) must fail 409.
        t_spoof = self.store.create_task("Cross-cycle spoof", role="general", tier="notify")
        cs = self.store.claim_next(["general"], harness="cli", worker_id="worker-a")
        assert cs is not None
        rs = cs["run_id"]
        self.store.handoff_task(t_spoof["id"], "worker-a", "cli", observation="o1", conclusion="c1", run_id=rs)
        self.store.unblock_or_requeue(t_spoof["id"], author="admin")
        self.store.handoff_task(t_spoof["id"], "admin", "cli", observation="o2", conclusion="c2")
        self.assert_board_error(409, self.store.complete_task, t_spoof["id"], "worker-a", evidence="spoof", run_id=rs)

        # Gate precedence: active builder gets 403; stale run_id gets 409 (even pre-approved gate).
        t_gate = self.store.create_task("Gate card", role="general", tier="gate")
        self.store.approve_task(t_gate["id"], approver="owner", complete_if_review=False)
        cg = self.store.claim_next(["general"], harness="cli", worker_id="worker-a")
        assert cg is not None
        rg = cg["run_id"]
        self.store.unblock_or_requeue(t_gate["id"], author="admin")
        self.assert_board_error(409, self.store.complete_task, t_gate["id"], "worker-a", evidence="stale", run_id=rg)

        t_gate2 = self.store.create_task("Unapproved gate", role="general", tier="gate", priority=5)
        t_gate2_unapp_claim = self.store.create_task("Unapproved pair", role="general", tier="pair", priority=5)
        cp = self.store.claim_next(["general"], harness="cli", worker_id="worker-a")
        assert cp is not None
        self.assertEqual(cp["id"], t_gate2_unapp_claim["id"])
        self.assert_board_error(403, self.store.complete_task, t_gate2_unapp_claim["id"], "worker-a", run_id=cp["run_id"])
        self.assert_board_error(403, self.store.complete_task, t_gate2["id"], "worker-a")

    def test_pair_review_slot_ownership_and_isolation(self) -> None:
        t = self.store.create_task("Pair card", role="general", tier="pair")
        cb = self.store.claim_next(["general"], harness="claude", worker_id="builder-1")
        assert cb is not None
        rb = cb["run_id"]
        self.store.handoff_task(t["id"], "builder-1", "claude", observation="built", conclusion="ready", run_id=rb)

        # Reviewer claims Round 1 review.
        cr1 = self.store.claim_next(["general"], harness="agy", worker_id="reviewer-1", include_reviews=True)
        assert cr1 is not None
        self.assertEqual(cr1["claim_kind"], "review")
        rr1 = cr1["run_id"]

        # Active review run_id succeeds on review heartbeat.
        hb = self.store.heartbeat_task(t["id"], run_id=rr1, lease_sec=900, worker_id="reviewer-1")
        self.assertEqual(hb["claim_kind"], "review")

        # Build run_id cannot heartbeat review slot.
        self.assert_board_error(409, self.store.heartbeat_task, t["id"], run_id=rb)
        # Review run_id cannot perform build verbs.
        self.assert_board_error(
            409, self.store.handoff_task, t["id"], "reviewer-1", "agy", observation="o", conclusion="c", run_id=rr1
        )
        self.assert_board_error(409, self.store.complete_task, t["id"], "reviewer-1", evidence="x", run_id=rr1)
        self.assert_board_error(409, self.store.block_task, t["id"], "reviewer-1", kind="transient", reason="x", run_id=rr1)

        # Expire review lease -> stale rr1 refused on heartbeat & review_task even if same reviewer reclaims.
        self.expire_review_lease(t["id"])
        self.assert_board_error(409, self.store.heartbeat_task, t["id"], run_id=rr1)
        self.assert_board_error(
            409, self.store.review_task, t["id"], "reviewer-1", "approve", notes="late", worker_id="reviewer-1", run_id=rr1
        )

        cr2 = self.store.claim_next(["general"], harness="agy", worker_id="reviewer-1", include_reviews=True)
        assert cr2 is not None
        rr2 = cr2["run_id"]
        self.assertNotEqual(rr1, rr2)
        self.assert_board_error(
            409, self.store.review_task, t["id"], "reviewer-1", "approve", notes="old", worker_id="reviewer-1", run_id=rr1
        )
        ok = self.store.review_task(
            t["id"], "reviewer-1", "approve", notes="lgtm", worker_id="reviewer-1", harness="agy", run_id=rr2
        )
        self.assertEqual(ok["status"], "done")
        self.assert_board_error(409, self.store.heartbeat_task, t["id"], run_id=rr2)

    def test_admin_mutations_without_run_id_close_displaced_open_runs(self) -> None:
        for action in ("complete", "block", "handoff", "approve"):
            with self.subTest(action=action):
                t = self.store.create_task(f"Admin {action}", role="general")
                c = self.store.claim_next(["general"], harness="cli", worker_id="worker-a")
                assert c is not None
                rid = c["run_id"]

                if action == "complete":
                    self.store.complete_task(t["id"], author="admin", evidence="manual close")
                    self.assertEqual(self.run_row(rid)["outcome"], "superseded")
                elif action == "block":
                    self.store.block_task(t["id"], author="admin", kind="needs_input", reason="hold")
                    self.assertEqual(self.run_row(rid)["outcome"], "superseded")
                elif action == "handoff":
                    self.store.handoff_task(t["id"], author="admin", harness="cli", observation="o", conclusion="c")
                    self.assertEqual(self.run_row(rid)["outcome"], "superseded")
                elif action == "approve":
                    self.store.handoff_task(t["id"], author="worker-a", harness="cli", observation="o", conclusion="c", run_id=rid)
                    c2 = self.store.claim_next(["general"], harness="cli", worker_id="worker-a")
                    self.assertIsNone(c2)
                    # Open a review run via pair card to test approve closing it.
                    tp = self.store.create_task("Pair approve", role="general", tier="pair")
                    cpb = self.store.claim_next(["general"], harness="claude", worker_id="b1")
                    assert cpb is not None
                    self.store.handoff_task(tp["id"], "b1", "claude", observation="o", conclusion="c", run_id=cpb["run_id"])
                    cpr = self.store.claim_next(["general"], harness="agy", worker_id="r1", include_reviews=True)
                    assert cpr is not None
                    rid = cpr["run_id"]
                    t = tp
                    self.store.approve_task(t["id"], approver="owner", complete_if_review=True)
                    self.assertEqual(self.run_row(rid)["outcome"], "approved")

                self.assert_board_error(409, self.store.heartbeat_task, t["id"], run_id=rid)
                self.assert_board_error(409, self.store.complete_task, t["id"], "worker-a", evidence="late", run_id=rid)
                self.assert_board_error(
                    409, self.store.block_task, t["id"], "worker-a", kind="transient", reason="late", run_id=rid
                )
                self.assert_board_error(
                    409, self.store.handoff_task, t["id"], "worker-a", "cli", observation="o", conclusion="c", run_id=rid
                )

    def test_http_api_returns_409_for_stale_run_id_and_200_for_active_worker(self) -> None:
        tok_path = Path(self._tmp.name) / "tokens.json"
        tok = issue_token(["general"], harness="cli", label="workers", admin=True, path=tok_path)["token"]
        srv = AgentBoardServer(("127.0.0.1", 0), self.store, tok_path, local_admin=False)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            def post(path: str, payload: dict) -> tuple[int, dict]:
                req = Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urlopen(req, timeout=5) as resp:
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                except HTTPError as exc:
                    return exc.code, json.loads(exc.read().decode("utf-8"))

            t = self.store.create_task("HTTP CAS test", role="general")
            ca = self.store.claim_next(["general"], harness="cli", worker_id="worker-a")
            assert ca is not None
            run_a = ca["run_id"]
            self.store.unblock_or_requeue(t["id"], author="admin")
            cb = self.store.claim_next(["general"], harness="cli", worker_id="worker-b")
            assert cb is not None
            run_b = cb["run_id"]

            for verb, body in (
                ("heartbeat", {"run_id": run_a}),
                ("complete", {"run_id": run_a, "evidence": "stale"}),
                ("block", {"run_id": run_a, "kind": "transient", "reason": "stale"}),
                ("handoff", {"run_id": run_a, "observation": "o", "conclusion": "c"}),
            ):
                with self.subTest(verb=verb):
                    st, _ = post(f"/api/tasks/{t['id']}/{verb}", body)
                    self.assertEqual(st, 409)

            st_ok, res_ok = post(f"/api/tasks/{t['id']}/complete", {"run_id": run_b, "evidence": "worker-b done"})
            self.assertEqual(st_ok, 200)
            self.assertEqual(res_ok["status"], "done")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
