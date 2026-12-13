"""Pair-tier tests: a builder agent and a different reviewer agent must agree a card is done.

As with the human gate, each rule is tested from the refusing side first: the
builder, the builder's token under another worker id, an agent of the wrong type,
or a second reviewer while one holds the slot must all be turned away.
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
from pathlib import Path
from typing import Any, Dict
from unittest import mock

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from board.mcp import MCP_TOOLS  # noqa: E402
from board.migrations import MIGRATIONS, run_migrations  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import PAIR_MAX_ROUNDS_ENV, SCHEMA_PATH, BoardError, BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402
from test_human_gate_and_assignment import _ServerCase  # noqa: E402

TOK_BUILDER = "abt_builder01"
TOK_REVIEWER = "abt_reviewer1"
TOK_OTHER = "abt_other0001"


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "board.db"
        self.store = BoardStore(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def online(self, worker_id: str, harness: str, roles=("general",)) -> None:
        self.store.worker_heartbeat(worker_id, "host", harness, roles=list(roles))

    def built_card(self, **create_kw: Any) -> str:
        """A pair card built by builder-1 (claude, TOK_BUILDER) and handed off for review."""
        tid = self.store.create_task("Pair job", role="general", tier="pair", **create_kw)["id"]
        claimed = self.store.claim_next(["general"], "claude", "builder-1", principal=TOK_BUILDER)
        self.assertEqual(claimed["id"], tid)
        self.assertEqual(claimed["claim_kind"], "build")
        self.store.handoff_task(tid, "builder-1", "claude", "Changed X", "Done", principal=TOK_BUILDER)
        return tid

    def status(self, tid: str) -> Dict[str, Any]:
        return self.store.get_task_detail(tid)["task"]

    def assertRefused(self, code: int, fn, *args, **kwargs) -> BoardError:
        with self.assertRaises(BoardError) as ctx:
            fn(*args, **kwargs)
        self.assertEqual(ctx.exception.status_code, code, str(ctx.exception))
        return ctx.exception


class TestPairNeedsASecondAgent(_StoreCase):
    def test_builder_cannot_complete_a_pair_card(self) -> None:
        tid = self.store.create_task("Pair job", role="general", tier="pair")["id"]
        self.store.claim_next(["general"], "claude", "builder-1", principal=TOK_BUILDER)
        self.assertRefused(403, self.store.complete_task, tid, "builder-1")
        self.store.handoff_task(tid, "builder-1", "claude", "obs", "concl", principal=TOK_BUILDER)
        self.assertRefused(403, self.store.complete_task, tid, "builder-1")
        self.assertEqual(self.status(tid)["status"], "review")

    def test_builder_cannot_review_its_own_card(self) -> None:
        tid = self.built_card()
        self.assertIsNone(
            self.store.claim_next(["general"], "claude", "builder-1", include_reviews=True, principal=TOK_BUILDER)
        )
        self.assertRefused(
            403, self.store.review_task, tid, "builder-1", "approve", worker_id="builder-1", harness="claude"
        )
        self.assertEqual(self.status(tid)["status"], "review")

    def test_builder_token_under_another_worker_id_cannot_review(self) -> None:
        tid = self.built_card()
        self.assertIsNone(
            self.store.claim_next(["general"], "claude", "sock-puppet", include_reviews=True, principal=TOK_BUILDER)
        )
        err = self.assertRefused(
            403,
            self.store.review_task,
            tid,
            "sock-puppet",
            "approve",
            worker_id="sock-puppet",
            harness="claude",
            principal=TOK_BUILDER,
        )
        self.assertIn("token", str(err))

    def test_token_that_claimed_the_build_cannot_review_even_if_another_handed_off(self) -> None:
        tid = self.store.create_task("Pair job", role="general", tier="pair")["id"]
        self.store.claim_next(["general"], "claude", "builder-1", principal=TOK_BUILDER)
        self.store.handoff_task(tid, "helper", "claude", "obs", "concl", principal=TOK_OTHER)
        for tok in (TOK_BUILDER, TOK_OTHER):
            self.assertRefused(
                403, self.store.review_task, tid, "x", "approve", worker_id=f"fresh-{tok}", harness="agy", principal=tok
            )

    def test_reviews_are_only_offered_to_workers_that_ask(self) -> None:
        self.built_card()
        self.assertIsNone(self.store.claim_next(["general"], "agy", "reviewer-1", principal=TOK_REVIEWER))

    def test_second_agent_approves_and_card_is_done_with_both_names(self) -> None:
        tid = self.built_card()
        review = self.store.claim_next(["general"], "agy", "reviewer-1", include_reviews=True, principal=TOK_REVIEWER)
        self.assertEqual(review["id"], tid)
        self.assertEqual(review["claim_kind"], "review")
        self.assertEqual(review["reviewer_worker"], "reviewer-1")
        self.assertEqual(review["status"], "review")

        res = self.store.review_task(
            tid, "reviewer-1", "approve", "Ran tests", worker_id="reviewer-1", harness="agy",
            principal=TOK_REVIEWER, run_id=review["run_id"],
        )
        self.assertEqual(res["status"], "done")
        detail = self.store.get_task_detail(tid)
        task = detail["task"]
        self.assertEqual(task["status"], "done")
        self.assertEqual(task["approved_by"], "pair: builder-1 + reviewer-1")
        self.assertEqual(detail["handoffs"][-1]["verified_by"], "reviewer-1")
        self.assertEqual(detail["handoffs"][-1]["verify_outcome"], "approved")
        self.assertTrue(any("[Pair approved]" in c["body"] for c in detail["comments"]))
        review_run = [r for r in detail["runs"] if r["id"] == review["run_id"]][0]
        self.assertEqual(review_run["outcome"], "approved")

    def test_human_approval_still_overrides(self) -> None:
        tid = self.built_card()
        res = self.store.approve_task(tid, "owner")
        self.assertEqual(res["status"], "done")


class TestReviewerType(_StoreCase):
    def test_specific_reviewer_type(self) -> None:
        tid = self.built_card(reviewer_type="codex")
        self.assertIsNone(
            self.store.claim_next(["general"], "agy", "agy-1", include_reviews=True, principal=TOK_REVIEWER)
        )
        self.assertRefused(
            403, self.store.review_task, tid, "agy-1", "approve", worker_id="agy-1", harness="agy", principal=TOK_REVIEWER
        )
        ok = self.store.claim_next(["general"], "CODEX", "codex-1", include_reviews=True, principal=TOK_REVIEWER)
        self.assertEqual(ok["id"], tid)

    def test_other_type_excludes_the_builders_type(self) -> None:
        tid = self.built_card(reviewer_type="other-type")
        self.assertIsNone(
            self.store.claim_next(["general"], "claude", "claude-2", include_reviews=True, principal=TOK_REVIEWER)
        )
        self.assertRefused(
            403, self.store.review_task, tid, "claude-2", "approve", worker_id="claude-2", harness="claude",
            principal=TOK_REVIEWER,
        )
        ok = self.store.claim_next(["general"], "agy", "agy-1", include_reviews=True, principal=TOK_REVIEWER)
        self.assertEqual(ok["id"], tid)

    def test_reviewer_type_is_validated(self) -> None:
        self.assertRefused(400, self.store.create_task, "x", role="general", tier="pair", reviewer_type="nope")
        self.assertRefused(400, self.store.create_task, "x", role="general", tier="notify", reviewer_type="codex")
        alias = self.store.create_task("x", role="general", tier="pair", reviewer_type="different")
        self.assertEqual(alias["reviewer_type"], "other-type")

    def test_pair_card_warns_when_two_agents_are_not_online(self) -> None:
        warned = self.store.create_task("x", role="general", tier="pair")
        self.assertTrue(any("two different agents" in w for w in warned["warnings"]))
        self.online("w1", "claude")
        self.online("w2", "agy")
        quiet = self.store.create_task("y", role="general", tier="pair")
        self.assertEqual(quiet["warnings"], [])


class TestChangesRequested(_StoreCase):
    def test_changes_need_notes_and_send_the_card_back_to_its_online_builder(self) -> None:
        self.online("builder-1", "claude")
        tid = self.built_card()
        self.assertRefused(
            400, self.store.review_task, tid, "reviewer-1", "changes", "", worker_id="reviewer-1", harness="agy",
            principal=TOK_REVIEWER,
        )
        res = self.store.review_task(
            tid, "reviewer-1", "changes", "Add a test for the empty case", worker_id="reviewer-1", harness="agy",
            principal=TOK_REVIEWER,
        )
        self.assertEqual((res["status"], res["review_round"], res["assigned_worker"]), ("ready", 1, "builder-1"))
        task = self.status(tid)
        self.assertEqual(task["assigned_worker"], "builder-1")
        self.assertIsNone(task["reviewer_worker"])
        self.assertIsNone(self.store.claim_next(["general"], "agy", "reviewer-1", principal=TOK_REVIEWER))
        again = self.store.claim_next(["general"], "claude", "builder-1", principal=TOK_BUILDER)
        self.assertEqual((again["id"], again["review_round"]), (tid, 1))

    def test_changes_leave_assignment_alone_when_builder_is_offline(self) -> None:
        tid = self.built_card()
        res = self.store.review_task(
            tid, "reviewer-1", "changes", "Fix it", worker_id="reviewer-1", harness="agy", principal=TOK_REVIEWER
        )
        self.assertIsNone(res["assigned_worker"])

    def test_disagreement_goes_to_a_person_after_max_rounds(self) -> None:
        with mock.patch.dict(os.environ, {PAIR_MAX_ROUNDS_ENV: "2"}):
            tid = self.built_card()
            first = self.store.review_task(
                tid, "r", "changes", "Round one", worker_id="reviewer-1", harness="agy", principal=TOK_REVIEWER
            )
            self.assertEqual(first["status"], "ready")
            self.store.claim_next(["general"], "claude", "builder-1", principal=TOK_BUILDER)
            self.store.handoff_task(tid, "builder-1", "claude", "obs", "concl", principal=TOK_BUILDER)
            second = self.store.review_task(
                tid, "r", "changes", "Round two", worker_id="reviewer-1", harness="agy", principal=TOK_REVIEWER
            )
        self.assertEqual((second["status"], second["review_round"]), ("blocked", 2))
        task = self.status(tid)
        self.assertEqual(task["block_kind"], "needs_input")
        self.assertIn("did not agree", task["block_reason"])


class TestReviewSlot(_StoreCase):
    def test_one_reviewer_at_a_time_until_the_lease_expires(self) -> None:
        tid = self.built_card()
        first = self.store.claim_next(["general"], "agy", "reviewer-1", include_reviews=True, principal=TOK_REVIEWER)
        self.assertEqual(first["id"], tid)
        self.assertIsNone(
            self.store.claim_next(["general"], "codex", "reviewer-2", include_reviews=True, principal=TOK_OTHER)
        )
        self.assertRefused(
            409, self.store.review_task, tid, "reviewer-2", "approve", worker_id="reviewer-2", harness="codex",
            principal=TOK_OTHER,
        )
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE tasks SET review_lease_expires_at=? WHERE id=?", (int(time.time()) - 5, tid))
        conn.commit()
        conn.close()
        second = self.store.claim_next(["general"], "codex", "reviewer-2", include_reviews=True, principal=TOK_OTHER)
        self.assertEqual(second["id"], tid)
        self.assertEqual(second["reviewer_worker"], "reviewer-2")

    def test_an_expired_review_claim_does_not_block_a_direct_verdict(self) -> None:
        tid = self.built_card()
        self.store.claim_next(["general"], "agy", "reviewer-1", include_reviews=True, principal=TOK_REVIEWER)
        conn = sqlite3.connect(self.db)
        conn.execute("UPDATE tasks SET review_lease_expires_at=? WHERE id=?", (int(time.time()) - 5, tid))
        conn.commit()
        conn.close()
        res = self.store.review_task(
            tid, "reviewer-2", "approve", "Checked", worker_id="reviewer-2", harness="codex", principal=TOK_OTHER
        )
        self.assertEqual(res["approved_by"], "pair: builder-1 + reviewer-2")
        conn = sqlite3.connect(self.db)
        kinds = [r[0] for r in conn.execute("SELECT kind FROM events WHERE task_id=?", (tid,)).fetchall()]
        conn.close()
        self.assertIn("review_lease_expired", kinds)

    def test_release_gives_the_review_back(self) -> None:
        tid = self.built_card()
        self.store.claim_next(["general"], "agy", "reviewer-1", include_reviews=True, principal=TOK_REVIEWER)
        self.assertRefused(
            409, self.store.review_task, tid, "reviewer-2", "release", worker_id="reviewer-2", harness="codex"
        )
        res = self.store.review_task(tid, "reviewer-1", "release", "No access", worker_id="reviewer-1", harness="agy")
        self.assertEqual(res["status"], "review")
        self.assertIsNone(self.status(tid)["reviewer_worker"])

    def test_heartbeat_extends_the_review_lease(self) -> None:
        tid = self.built_card()
        claim = self.store.claim_next(
            ["general"], "agy", "reviewer-1", include_reviews=True, principal=TOK_REVIEWER, lease_sec=60
        )
        before = self.status(tid)["review_lease_expires_at"]
        hb = self.store.heartbeat_task(tid, run_id=claim["run_id"], lease_sec=3600)
        self.assertEqual(hb["claim_kind"], "review")
        self.assertGreater(self.status(tid)["review_lease_expires_at"], before)

    def test_review_beats_a_build_of_equal_priority_but_not_a_higher_one(self) -> None:
        pair_id = self.built_card()
        build_same = self.store.create_task("Same priority build", role="general", priority=1)["id"]
        got = self.store.claim_next(["general"], "agy", "reviewer-1", include_reviews=True, principal=TOK_REVIEWER)
        self.assertEqual(got["id"], pair_id)
        self.store.review_task(pair_id, "reviewer-1", "release", worker_id="reviewer-1", harness="agy")
        urgent = self.store.create_task("Urgent build", role="general", priority=4)["id"]
        got2 = self.store.claim_next(["general"], "agy", "reviewer-1", include_reviews=True, principal=TOK_REVIEWER)
        self.assertEqual((got2["id"], got2["claim_kind"]), (urgent, "build"))
        self.assertNotEqual(got2["id"], build_same)

    def test_verdicts_are_checked(self) -> None:
        tid = self.built_card()
        self.assertRefused(400, self.store.review_task, tid, "r", "lgtm", worker_id="reviewer-1")
        notify = self.store.create_task("Plain", role="general")["id"]
        self.assertRefused(409, self.store.review_task, notify, "r", "approve", worker_id="reviewer-1")
        fresh = self.store.create_task("Not built yet", role="general", tier="pair")["id"]
        self.assertRefused(409, self.store.review_task, fresh, "r", "approve", worker_id="reviewer-1")


class TestPairCannotBeLaundered(_StoreCase):
    def test_archive_and_restore_does_not_skip_the_review(self) -> None:
        tid = self.built_card()
        self.assertRefused(403, self.store.archive_task, tid, "builder-1", is_admin=False)
        self.store.archive_task(tid, "admin", is_admin=True)
        self.assertRefused(403, self.store.unarchive_task, tid, "builder-1", target_status="done")
        self.assertEqual(self.store.unarchive_task(tid, "builder-1", target_status="ready")["status"], "ready")

    def test_requeue_clears_a_held_review(self) -> None:
        tid = self.built_card()
        self.store.claim_next(["general"], "agy", "reviewer-1", include_reviews=True, principal=TOK_REVIEWER)
        self.store.unblock_or_requeue(tid, "owner")
        task = self.status(tid)
        self.assertEqual(task["status"], "ready")
        self.assertIsNone(task["reviewer_worker"])


class TestPairOverHttpAndMcp(_ServerCase):
    def test_full_pair_flow_over_http(self) -> None:
        st, res = self.req(
            "POST", "/api/tasks", {"title": "Ship it", "role": "general", "tier": "pair", "reviewer_type": "agy"},
            token=self.claude_worker,
        )
        self.assertEqual(st, 201, res)
        tid = res["task"]["id"]
        st, claim = self.req("POST", "/api/tasks/next", {"worker_id": "mac-claude", "reviews": True}, token=self.claude_worker)
        self.assertEqual((claim["task"]["id"], claim["task"]["claim_kind"]), (tid, "build"))
        st, _ = self.req("POST", f"/api/tasks/{tid}/complete", {"evidence": "trust me"}, token=self.claude_worker)
        self.assertEqual(st, 403)
        st, _ = self.req(
            "POST", f"/api/tasks/{tid}/handoff", {"observation": "did", "conclusion": "done"}, token=self.claude_worker
        )
        self.assertEqual(st, 200)

        st, own = self.req("POST", "/api/tasks/next", {"worker_id": "other-id", "reviews": True}, token=self.claude_worker)
        self.assertIsNone(own["task"])
        st, res = self.req(
            "POST", f"/api/tasks/{tid}/review", {"verdict": "approve", "worker_id": "other-id", "harness": "agy"},
            token=self.claude_worker,
        )
        self.assertEqual(st, 403, res)
        st, res = self.req(
            "POST", f"/api/tasks/{tid}/review", {"verdict": "approve", "worker_id": "x"}, token=self.agent_admin
        )
        self.assertEqual(st, 403, res)

        st, rev = self.req("POST", "/api/tasks/next", {"worker_id": "vm-agy", "reviews": True}, token=self.agy_worker)
        self.assertEqual((rev["task"]["id"], rev["task"]["claim_kind"]), (tid, "review"))
        st, res = self.req(
            "POST", f"/api/tasks/{tid}/review",
            {"verdict": "approve", "notes": "Tests pass", "worker_id": "vm-agy", "run_id": rev["task"]["run_id"]},
            token=self.agy_worker,
        )
        self.assertEqual(st, 200, res)
        self.assertEqual(res["approved_by"], "pair: mac-claude + vm-agy")

    def test_mcp_exposes_review_and_refuses_the_builder(self) -> None:
        names = {t["name"] for t in MCP_TOOLS}
        self.assertIn("board_review", names)
        create = next(t for t in MCP_TOOLS if t["name"] == "board_create")
        self.assertIn("pair", create["inputSchema"]["properties"]["tier"]["enum"])
        self.assertNotIn("board_approve", names)

        made = json.loads(
            self.mcp_call(self.claude_worker, "board_create", {"title": "MCP pair", "role": "general", "tier": "pair"})[
                "content"
            ][0]["text"]
        )
        tid = made["id"]
        self.mcp_call(self.claude_worker, "board_claim_next", {"role": "general"})
        self.mcp_call(self.claude_worker, "board_handoff", {"task_id": tid, "observation": "o", "conclusion": "c"})
        denied = self.mcp_call(
            self.claude_worker, "board_review", {"task_id": tid, "verdict": "approve", "worker_id": "fresh-name"}
        )
        self.assertTrue(denied["isError"])
        claim = json.loads(
            self.mcp_call(self.agy_worker, "board_claim_next", {"role": "general", "include_reviews": True})["content"][0][
                "text"
            ]
        )
        self.assertEqual(claim["claim_kind"], "review")
        ok = self.mcp_call(self.agy_worker, "board_review", {"task_id": tid, "verdict": "approve", "notes": "Checked"})
        self.assertFalse(ok["isError"], ok)
        self.assertEqual(self.store.get_task_detail(tid)["task"]["status"], "done")


class TestPairCli(unittest.TestCase):
    def test_local_cli_add_and_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, AGENT_BOARD_DB=str(Path(tmp) / "b.db"), AGENT_BOARD_CONFIG=str(Path(tmp) / "none.json"))
            env.pop("AGENT_BOARD_URL", None)
            env.pop("AGENT_BOARD_TOKEN", None)

            def cli(*argv: str) -> subprocess.CompletedProcess:
                return subprocess.run(
                    [sys.executable, "-m", "board.cli", "--json", *argv], cwd=REPO_DIR, env=env,
                    capture_output=True, text=True, check=False,
                )

            made = cli("add", "Pair via CLI", "--role", "general", "--tier", "pair", "--reviewer-type", "other-type")
            self.assertEqual(made.returncode, 0, made.stderr)
            tid = json.loads(made.stdout)["id"]
            built = cli("next", "--roles", "general", "--harness", "claude", "--worker-id", "b1")
            self.assertEqual(json.loads(built.stdout)["claim_kind"], "build")
            self.assertEqual(cli("handoff", tid, "--observation", "o", "--conclusion", "c").returncode, 0)
            same_type = cli("review", tid, "--approve", "--worker-id", "b2", "--harness", "claude")
            self.assertNotEqual(same_type.returncode, 0)
            ok = cli("review", tid, "--approve", "--notes", "Looks right", "--worker-id", "r1", "--harness", "agy")
            self.assertEqual(ok.returncode, 0, ok.stderr)
            self.assertEqual(json.loads(ok.stdout)["status"], "done")


class TestPairWorkerScript(unittest.TestCase):
    def test_two_workers_build_then_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = BoardStore(root / "board.db")
            tokens_path = root / "tokens.json"
            tok_b = issue_token(["general"], harness="custom", label="builder", path=tokens_path)["token"]
            tok_r = issue_token(["general"], harness="custom", label="reviewer", path=tokens_path)["token"]
            srv = AgentBoardServer(("127.0.0.1", 0), store, tokens_path, local_admin=False)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                tid = store.create_task("Pair through workers", role="general", tier="pair")["id"]
                base_env = dict(
                    os.environ,
                    HOME=str(root / "home"),
                    AGENT_BOARD_CONFIG=str(root / "none.json"),
                    XDG_CONFIG_HOME=str(root / "cfg"),
                    XDG_RUNTIME_DIR=str(root),
                    AGENT_BOARD_URL=f"http://127.0.0.1:{srv.server_address[1]}",
                    WORKER_HARNESS="custom",
                    WORKER_ROLES="general",
                    MIN_MEM_MB="1",
                )

                def run(worker: str, token: str, cmd: str) -> None:
                    env = dict(base_env, WORKER_ID=worker, AGENT_BOARD_TOKEN=token, CUSTOM_AGENT_CMD=cmd)
                    r = subprocess.run(
                        ["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env, capture_output=True, text=True,
                        check=False,
                    )
                    self.assertEqual(r.returncode, 0, r.stderr)

                run("ci-builder", tok_b,
                    '"$BOARD_CLI" handoff "$CARD_ID" --run-id "$RUN_ID" --observation built --conclusion done')
                self.assertEqual(store.get_task_detail(tid)["task"]["status"], "review")

                # The builder's next tick must not pick up its own card for review.
                run("ci-builder", tok_b, 'echo "should not run" >&2; exit 3')
                self.assertIsNone(store.get_task_detail(tid)["task"]["reviewer_worker"])

                # A reviewer that exits without a verdict gives the review back.
                run("ci-reviewer", tok_r, "exit 1")
                after_crash = store.get_task_detail(tid)["task"]
                self.assertEqual(after_crash["status"], "review")
                self.assertIsNone(after_crash["reviewer_worker"])

                run("ci-reviewer", tok_r,
                    '"$BOARD_CLI" review "$CARD_ID" --run-id "$RUN_ID" --worker-id ci-reviewer --harness custom '
                    '--approve --notes "checked"')
                done = store.get_task_detail(tid)["task"]
                self.assertEqual(done["status"], "done")
                self.assertEqual(done["approved_by"], "pair: ci-builder + ci-reviewer")
            finally:
                srv.shutdown()
                srv.server_close()


class TestMigrationV8(unittest.TestCase):
    def test_pre_v8_database_gains_pair_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "board.db"
            BoardStore(db)
            conn = sqlite3.connect(db)
            for col in ("reviewer_type", "builder_worker", "reviewer_worker", "review_round", "claim_principal"):
                conn.execute(f"ALTER TABLE tasks DROP COLUMN {col}")
            conn.execute("DELETE FROM schema_migrations WHERE version=8")
            conn.commit()
            conn.close()
            res = run_migrations(db, SCHEMA_PATH)
            self.assertEqual([m["version"] for m in res["applied"]], [8])
            self.assertEqual(res["current_version"], MIGRATIONS[-1][0])
            conn = sqlite3.connect(db)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            conn.close()
            self.assertTrue({"reviewer_type", "builder_worker", "reviewer_worker", "review_round", "claim_principal"} <= cols)


if __name__ == "__main__":
    unittest.main()
