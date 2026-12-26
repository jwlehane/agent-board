"""Owner's Desk primitives: the ranked Today list and the read-only advisor token.

Today is tested twice: as a pure function over hand-built snapshots, where every
ranking rule can be pinned down, and end to end over a real board, where the
"done when" from the plan has to hold. The advisor scope is tested from the
refusing side: each write an advisor might try is refused, and the card is
unchanged afterwards.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any, Dict, List

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from board import today as today_mod  # noqa: E402
from board.mcp import _hash_oauth, resolve_mcp_identity  # noqa: E402
from board.migrations import MIGRATIONS, run_migrations  # noqa: E402
from board.store import SCHEMA_PATH, BoardError, BoardStore  # noqa: E402
from board.tokens import issue_token, load_registry, save_registry, update_token  # noqa: E402
from test_human_gate_and_assignment import _ServerCase  # noqa: E402

DAY = 86400
NOW = 1_800_000_000


def card(cid: str, **kw: Any) -> Dict[str, Any]:
    base = {
        "id": cid,
        "title": f"Card {cid}",
        "role": "ops",
        "tier": "notify",
        "status": "ready",
        "priority": 1,
        "in_status_sec": 2 * DAY,
        "idle_sec": 2 * DAY,
        "stale_level": "ok",
        "approved_by": None,
        "assigned_harness": None,
        "assigned_worker": None,
        "block_kind": None,
        "block_reason": None,
        "reviewer_worker": None,
        "latest_handoff_conclusion": "",
    }
    base.update(kw)
    return base


def snap(cards: List[Dict[str, Any]], workers: Any = None, claims: Any = None, health: Any = None) -> Dict[str, Any]:
    return {
        "cards": cards,
        "workers": [] if workers is None else workers,
        "claims": [] if claims is None else claims,
        "health": [] if health is None else health,
    }


def kinds(out: Dict[str, Any]) -> List[str]:
    return [i["kind"] for i in out["top"] + out["more"]]


class TestTodayRanking(unittest.TestCase):
    def test_plan_done_when_order_gate_then_needs_input_then_uncovered_lane(self) -> None:
        out = today_mod.build(
            snap(
                [
                    card("u1", role="books", priority=5),
                    card("b1", status="blocked", block_kind="needs_input", block_reason="Which supplier?", priority=0),
                    card("g1", tier="gate", priority=0),
                ]
            ),
            now=NOW,
        )
        self.assertEqual([i["tier"] for i in out["top"]], ["approval", "input", "uncovered"])
        self.assertEqual(out["top"][0]["task_ids"], ["g1"])
        self.assertEqual(out["top"][0]["kind"], "approve_start")
        self.assertEqual(out["top"][2]["lane"], "books")
        self.assertEqual([i["rank"] for i in out["top"]], [1, 2, 3])
        self.assertFalse(out["blind"])

    def test_priority_never_lifts_an_item_into_a_higher_tier(self) -> None:
        out = today_mod.build(
            snap(
                [
                    card("s1", priority=5, stale_level="danger", idle_sec=400 * DAY, in_status_sec=400 * DAY),
                    card("i1", status="blocked", block_kind="needs_input", priority=0, in_status_sec=0),
                ],
                workers=[{"id": "w", "harness": "agy", "lanes": ["*"], "online": True, "paused": False}],
            ),
            now=NOW,
        )
        self.assertEqual(kinds(out), ["input", "stale_idle"])
        self.assertLess(out["top"][1]["score"], out["top"][0]["score"])

    def test_within_a_tier_priority_then_wait_orders_items(self) -> None:
        out = today_mod.build(
            snap(
                [
                    card("old", tier="gate", priority=1, in_status_sec=30 * DAY),
                    card("hi", tier="gate", priority=3, in_status_sec=60),
                    card("new", tier="gate", priority=1, in_status_sec=60),
                ]
            ),
            now=NOW,
        )
        self.assertEqual([i["task_ids"][0] for i in out["top"]], ["hi", "old", "new"])

    def test_at_most_five_visible_and_the_rest_are_kept(self) -> None:
        cards = [card(f"g{i}", tier="gate", priority=i % 3) for i in range(8)]
        out = today_mod.build(snap(cards), now=NOW)
        self.assertEqual(len(out["top"]), 5)
        self.assertEqual(len(out["more"]), 3)
        self.assertEqual(out["total"], 8)
        self.assertEqual(out["counts"]["approval"], 8)

    def test_empty_board_says_nothing_needs_you(self) -> None:
        out = today_mod.build(snap([]), now=NOW)
        self.assertEqual(out["top"], [])
        self.assertEqual(out["total"], 0)
        self.assertIn("Nothing needs you", out["message"])
        self.assertFalse(out["blind"])

    def test_unreadable_source_is_an_item_not_a_silent_zero(self) -> None:
        out = today_mod.build(snap([], workers={"error": "no such table: workers"}), now=NOW)
        self.assertEqual(out["total"], 1)
        self.assertEqual(out["top"][0]["kind"], "blind")
        self.assertEqual(out["top"][0]["tier"], "health")
        self.assertIn("which agents are online", out["top"][0]["title"])
        self.assertTrue(out["blind"])
        self.assertNotIn("Nothing needs you", out["message"])

    def test_unreadable_cards_still_reports_the_blind_spot(self) -> None:
        out = today_mod.build({"cards": {"error": "disk I/O error"}, "workers": [], "claims": [], "health": []}, now=NOW)
        self.assertEqual(kinds(out), ["blind"])
        self.assertIn("disk I/O error", out["top"][0]["why"])

    def test_without_worker_or_claim_data_no_lane_is_called_uncovered(self) -> None:
        out = today_mod.build(snap([card("u1")], claims={"error": "boom"}), now=NOW)
        self.assertEqual(kinds(out), ["blind"])

    def test_gate_card_awaiting_start_is_approval_only_never_uncovered_or_stale(self) -> None:
        out = today_mod.build(
            snap([card("g1", tier="gate", stale_level="danger", in_status_sec=30 * DAY, idle_sec=30 * DAY)]),
            now=NOW,
        )
        self.assertEqual(kinds(out), ["approve_start"])

    def test_approved_gate_card_in_review_needs_the_result_approved(self) -> None:
        out = today_mod.build(
            snap(
                [
                    card(
                        "g2",
                        tier="gate",
                        status="review",
                        approved_by="owner",
                        latest_handoff_conclusion="Price list sent to 40 customers.",
                    )
                ]
            ),
            now=NOW,
        )
        self.assertEqual(kinds(out), ["approve_result"])
        self.assertIn("Price list sent", out["top"][0]["why"])

    def test_approved_gate_card_in_ready_is_ordinary_work(self) -> None:
        out = today_mod.build(snap([card("g3", tier="gate", approved_by="owner", role="sales")]), now=NOW)
        self.assertEqual(kinds(out), ["uncovered_lane"])

    def test_notify_card_in_review_is_a_decision(self) -> None:
        out = today_mod.build(
            snap([card("d1", status="review", latest_handoff_conclusion="Two quotes; pick one.")]), now=NOW
        )
        self.assertEqual(kinds(out), ["decision"])
        self.assertEqual(out["top"][0]["why"], "Two quotes; pick one.")

    def test_capability_block_needs_a_person_but_dependency_block_does_not(self) -> None:
        out = today_mod.build(
            snap(
                [
                    card("c1", status="blocked", block_kind="capability", block_reason="Needs a GPU"),
                    card("d1", status="blocked", block_kind="dependency", block_reason="Waits on c1"),
                ]
            ),
            now=NOW,
        )
        self.assertEqual(kinds(out), ["input"])
        self.assertIn("No agent here can do this", out["top"][0]["why"])

    def test_lane_covered_by_an_online_worker_is_not_uncovered(self) -> None:
        w = {"id": "vm-agy", "harness": "agy", "lanes": ["ops"], "online": True, "paused": False}
        self.assertEqual(kinds(today_mod.build(snap([card("u1")], workers=[w]), now=NOW)), [])

    def test_paused_or_offline_or_other_lane_worker_does_not_cover(self) -> None:
        for w in (
            {"id": "a", "harness": "agy", "lanes": ["ops"], "online": True, "paused": True},
            {"id": "b", "harness": "agy", "lanes": ["ops"], "online": False, "paused": False},
            {"id": "c", "harness": "agy", "lanes": ["sales"], "online": True, "paused": False},
        ):
            with self.subTest(worker=w["id"]):
                self.assertEqual(kinds(today_mod.build(snap([card("u1")], workers=[w]), now=NOW)), ["uncovered_lane"])

    def test_a_recent_claim_counts_as_coverage_for_hosted_assistants(self) -> None:
        claims = [{"worker_id": "claude-web", "harness": "claude-duet", "role": "ops"}]
        self.assertEqual(kinds(today_mod.build(snap([card("u1")], claims=claims), now=NOW)), [])

    def test_a_card_younger_than_the_grace_period_is_not_uncovered(self) -> None:
        out = today_mod.build(snap([card("u1", in_status_sec=3600)]), now=NOW)
        self.assertEqual(kinds(out), [])

    def test_typed_card_needs_that_type_not_just_any_worker(self) -> None:
        other = {"id": "vm-agy", "harness": "agy", "lanes": ["*"], "online": True, "paused": False}
        out = today_mod.build(snap([card("t1", assigned_harness="claude")], workers=[other]), now=NOW)
        self.assertEqual(kinds(out), ["uncovered_type"])
        self.assertIn("No claude agent", out["top"][0]["title"])
        same = {"id": "mac", "harness": "claude", "lanes": ["ops"], "online": True, "paused": False}
        self.assertEqual(kinds(today_mod.build(snap([card("t1", assigned_harness="claude")], workers=[same]), now=NOW)), [])

    def test_pinned_card_waits_for_its_worker(self) -> None:
        other = {"id": "vm-agy", "harness": "agy", "lanes": ["*"], "online": True, "paused": False}
        out = today_mod.build(snap([card("p1", assigned_worker="mac-claude")], workers=[other]), now=NOW)
        self.assertEqual(kinds(out), ["uncovered_worker"])
        self.assertIn("mac-claude", out["top"][0]["title"])

    def test_uncovered_cards_group_by_lane(self) -> None:
        out = today_mod.build(snap([card("a", role="books"), card("b", role="books"), card("c", role="sales")]), now=NOW)
        titles = sorted(i["title"] for i in out["top"])
        self.assertEqual(len(titles), 2)
        self.assertTrue(any("books cards (2 waiting)" in t for t in titles), titles)

    def test_pair_card_without_a_second_agent_is_uncovered(self) -> None:
        out = today_mod.build(snap([card("p1", tier="pair", status="review")]), now=NOW)
        self.assertEqual(kinds(out), ["uncovered_reviewer"])
        held = card("p2", tier="pair", status="review", reviewer_worker="vm-agy")
        self.assertEqual(kinds(today_mod.build(snap([held]), now=NOW)), [])

    def test_stalled_and_stuck_cards_are_stale_items(self) -> None:
        out = today_mod.build(
            snap(
                [
                    card("s1", status="blocked", block_kind="transient", block_reason="Claim lease expired"),
                    card("s2", status="blocked", block_kind="dependency", stale_level="warn"),
                    card("s3", status="blocked", block_kind="dependency", stale_level="ok"),
                ]
            ),
            now=NOW,
        )
        self.assertEqual(sorted(kinds(out)), ["stale_stalled", "stale_stuck"])

    def test_stale_ready_card_already_grouped_as_uncovered_is_not_counted_twice(self) -> None:
        out = today_mod.build(snap([card("u1", stale_level="danger")]), now=NOW)
        self.assertEqual(kinds(out), ["uncovered_lane"])

    def test_failed_or_overdue_check_is_a_health_item(self) -> None:
        checks = [
            {"name": "restore_drill", "label": "Restore drill", "ok": 0, "detail": "12 cards live, 11 restored",
             "checked_at": NOW - 3600, "max_age_sec": 8 * DAY},
            {"name": "backup", "label": "Nightly backup", "ok": 1, "detail": "", "checked_at": NOW - 3 * DAY,
             "max_age_sec": 2 * DAY},
            {"name": "fresh", "label": "Fresh", "ok": 1, "detail": "", "checked_at": NOW - 60, "max_age_sec": DAY},
        ]
        out = today_mod.build(snap([card("g1", tier="gate", priority=5)], health=checks), now=NOW)
        self.assertEqual(kinds(out)[:2], ["check_failed", "check_overdue"])
        self.assertIn("11 restored", out["top"][0]["why"])
        self.assertEqual(out["top"][2]["kind"], "approve_start")


class TestTodayOnARealBoard(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "board.db"
        self.store = BoardStore(self.db)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _scenario(self) -> Dict[str, str]:
        s = self.store
        gate = s.create_task(title="Email the spring price list", role="sales", tier="gate", priority=1)
        ask = s.create_task(title="Pick a supplier", role="ops", tier="notify", priority=1)
        s.claim_next(roles=["ops"], harness="claude", worker_id="mac-claude")
        s.block_task(ask["id"], "mac-claude", "needs_input", "Supplier A or B?")
        idle = s.create_task(title="Reconcile November", role="books", tier="notify", priority=3)
        return {"gate": gate["id"], "ask": ask["id"], "idle": idle["id"]}

    def test_plan_done_when_on_a_real_board(self) -> None:
        ids = self._scenario()
        out = self.store.today(now=int(time.time()) + 2 * DAY)
        tiers = [i["tier"] for i in out["top"]]
        self.assertEqual(tiers, ["approval", "input", "uncovered"])
        self.assertEqual(out["top"][0]["task_ids"], [ids["gate"]])
        self.assertEqual(out["top"][1]["task_ids"], [ids["ask"]])
        self.assertEqual(out["top"][2]["task_ids"], [ids["idle"]])
        # The ops claim covers ops, so only books is called uncovered; sales holds only the gate card.
        self.assertEqual(out["top"][2]["lane"], "books")

    def test_unreadable_source_on_a_real_board(self) -> None:
        ids = self._scenario()
        conn = sqlite3.connect(self.db)
        try:
            with conn:
                conn.execute("DROP TABLE workers")
        finally:
            conn.close()
        out = self.store.today(now=int(time.time()) + 2 * DAY)
        self.assertTrue(out["blind"])
        self.assertEqual(out["top"][0]["kind"], "blind")
        self.assertIn("no such table", out["top"][0]["why"])
        # The sources that still read are still ranked; no lane is called uncovered blind.
        self.assertIn(ids["gate"], [t for i in out["top"] for t in i["task_ids"]])
        self.assertNotIn("uncovered", [i["tier"] for i in out["top"] + out["more"]])

    def test_role_scope_hides_other_lanes(self) -> None:
        self._scenario()
        out = self.store.today(allowed_roles=["ops"], now=int(time.time()) + 2 * DAY)
        self.assertEqual([i["tier"] for i in out["top"]], ["input"])
        self.assertEqual(self.store.today(allowed_roles=[], now=int(time.time()) + 2 * DAY)["total"], 0)

    def test_health_check_round_trip(self) -> None:
        self.store.record_health_check("restore_drill", False, "Restored copy has 3 cards, live has 4",
                                       label="Restore drill", max_age_sec=8 * DAY)
        out = self.store.today()
        self.assertEqual(out["top"][0]["kind"], "check_failed")
        self.store.record_health_check("restore_drill", True, "4 cards match", label="Restore drill",
                                       max_age_sec=8 * DAY)
        self.assertEqual(self.store.today()["total"], 0)
        row = self.store.list_health_checks()[0]
        self.assertTrue(row["ok"])
        self.assertIsNotNone(row["last_ok_at"])
        with self.assertRaises(BoardError):
            self.store.record_health_check("Bad Name!", True)

    def test_migration_v9_adds_health_checks_to_an_older_board(self) -> None:
        conn = sqlite3.connect(self.db)
        try:
            with conn:
                conn.execute("DROP TABLE health_checks")
                conn.execute("DELETE FROM schema_migrations WHERE version=9")
        finally:
            conn.close()
        res = run_migrations(self.db, SCHEMA_PATH)
        self.assertEqual(res["current_version"], MIGRATIONS[-1][0])
        self.assertIn({"version": 9, "name": "health_checks_table"}, res["applied"])
        self.store.record_health_check("backup", True, "ok")
        self.assertEqual(len(self.store.list_health_checks()), 1)


class TestTodayOverHttpAndMcp(_ServerCase):
    def test_today_route_and_scope(self) -> None:
        st, res = self.req("POST", "/api/tasks", {"title": "Ship it", "role": "general", "tier": "gate"}, token=self.owner)
        self.assertEqual(st, 201)
        st, res = self.req("POST", "/api/tasks", {"title": "Backend ship", "role": "backend", "tier": "gate"}, token=self.owner)
        self.assertEqual(st, 201)

        st, out = self.req("GET", "/api/today", token=self.owner)
        self.assertEqual(st, 200)
        self.assertEqual(out["counts"]["approval"], 2)

        lane_only, _ = issue_token(["backend"], path=self.tokens_path, label="backend-only")["token"], None
        st, out = self.req("GET", "/api/today", token=lane_only)
        self.assertEqual(st, 200)
        self.assertEqual([i["title"] for i in out["top"]], ["Backend ship"])

        st, _ = self.req("GET", "/api/today?visible=0", token=self.owner)
        self.assertEqual(st, 400)
        st, _ = self.req("GET", "/api/today")
        self.assertEqual(st, 401)

    def test_board_today_mcp_tool(self) -> None:
        self.req("POST", "/api/tasks", {"title": "Ship it", "role": "backend", "tier": "gate"}, token=self.owner)
        result = self.mcp_call(self.claude_worker, "board_today", {})
        self.assertFalse(result["isError"])
        payload = json.loads(result["content"][0]["text"])
        self.assertEqual(payload["top"][0]["kind"], "approve_start")


class TestAdvisorTokens(_ServerCase):
    def setUp(self) -> None:
        super().setUp()
        res = issue_token("ignored", path=self.tokens_path, label="jlc-advisor", advisor=True)
        self.advisor, self.advisor_prefix = res["token"], res["record"]["prefix"]
        self.assertEqual(res["record"]["roles"], [])
        st, res = self.req("POST", "/api/tasks", {"title": "Backend deploy", "role": "backend", "tier": "gate"}, token=self.owner)
        self.gate_id = res["task"]["id"]
        st, res = self.req("POST", "/api/tasks", {"title": "Write the FAQ", "role": "general"}, token=self.owner)
        self.open_id = res["task"]["id"]

    def _snapshot(self) -> Dict[str, Any]:
        rows = {}
        for tid in (self.gate_id, self.open_id):
            t = self.store.get_task_detail(tid)["task"]
            rows[tid] = (t["status"], t["approved_by"], t["worker_id"], t["assigned_harness"], t["tier"])
        return rows

    def test_advisor_cannot_be_admin_or_human(self) -> None:
        with self.assertRaises(ValueError):
            issue_token("x", path=self.tokens_path, advisor=True, admin=True)
        with self.assertRaises(ValueError):
            issue_token("x", path=self.tokens_path, advisor=True, human=True)
        with self.assertRaises(ValueError):
            update_token(self.advisor_prefix, admin=True, path=self.tokens_path)
        with self.assertRaises(ValueError):
            update_token(self.advisor_prefix, roles="backend", path=self.tokens_path)
        st, _ = self.req("POST", "/api/tokens", {"advisor": True, "admin": True, "label": "x"}, token=self.owner)
        self.assertEqual(st, 400)
        st, _ = self.req("PATCH", f"/api/tokens/{self.advisor_prefix}", {"admin": True}, token=self.owner)
        self.assertEqual(st, 400)
        # Label edits stay allowed.
        st, res = self.req("PATCH", f"/api/tokens/{self.advisor_prefix}", {"label": "advisor-2"}, token=self.owner)
        self.assertEqual(st, 200, res)
        self.assertTrue(res["token"]["advisor"])

    def test_advisor_reads_every_lane(self) -> None:
        st, me = self.req("GET", "/api/me", token=self.advisor)
        self.assertEqual(st, 200)
        self.assertTrue(me["identity"]["advisor"])
        self.assertFalse(me["identity"]["admin"])
        st, res = self.req("GET", "/api/tasks", token=self.advisor)
        self.assertEqual(st, 200)
        self.assertEqual({t["role"] for t in res["tasks"]}, {"backend", "general"})
        st, _ = self.req("GET", "/api/tasks?role=backend", token=self.advisor)
        self.assertEqual(st, 200)
        st, _ = self.req("GET", f"/api/tasks/{self.gate_id}", token=self.advisor)
        self.assertEqual(st, 200)
        st, out = self.req("GET", "/api/today", token=self.advisor)
        self.assertEqual(st, 200)
        self.assertEqual(out["counts"]["approval"], 1)
        st, stand = self.req("GET", "/api/standup", token=self.advisor)
        self.assertEqual(st, 200)
        self.assertEqual(stand["counts"]["ready"], 2)
        for path in ("/api/workers", "/api/lanes", "/api/harnesses"):
            st, _ = self.req("GET", path, token=self.advisor)
            self.assertEqual(st, 200, path)

    def test_advisor_can_comment_on_any_lane(self) -> None:
        st, res = self.req("POST", f"/api/tasks/{self.gate_id}/comment", {"body": "Ask about the budget."}, token=self.advisor)
        self.assertEqual(st, 200, res)
        comments = self.store.get_task_detail(self.gate_id)["comments"]
        self.assertEqual(comments[-1]["author"], "jlc-advisor")

    def test_every_write_is_refused_and_nothing_changes(self) -> None:
        before = self._snapshot()
        tid = self.gate_id
        writes = [
            ("POST", "/api/tasks", {"title": "x", "role": "general"}),
            ("POST", "/api/tasks/next", {}),
            ("POST", "/api/tasks/next", {"reviews": True}),
            ("POST", f"/api/tasks/{tid}/heartbeat", {}),
            ("POST", f"/api/tasks/{tid}/handoff", {"observation": "o", "conclusion": "c"}),
            ("POST", f"/api/tasks/{tid}/review", {"verdict": "approve"}),
            ("POST", f"/api/tasks/{tid}/complete", {"evidence": "e"}),
            ("POST", f"/api/tasks/{tid}/assign", {"assigned_harness": "claude"}),
            ("POST", f"/api/tasks/{tid}/block", {"reason": "r"}),
            ("POST", f"/api/tasks/{self.open_id}/unblock", {}),
            ("POST", f"/api/tasks/{tid}/approve", {}),
            ("POST", f"/api/tasks/{tid}/archive", {"reason": "r"}),
            ("POST", f"/api/tasks/{tid}/unarchive", {}),
            ("POST", "/api/workers/heartbeat", {"worker_id": "spy", "roles": ["*"]}),
            ("POST", "/api/workers/spy/config", {"paused": True}),
            ("POST", "/api/maintenance/sweep", {"apply": True}),
            ("POST", "/api/maintenance/archive", {"apply": True}),
            ("POST", "/api/demo/seed", {}),
            ("POST", "/api/lanes", {"name": "spylane"}),
            ("POST", "/api/harnesses", {"id": "spy", "name": "Spy"}),
            ("POST", "/api/tokens", {"roles": "*", "admin": True}),
            ("PATCH", "/api/lanes/general", {"description": "x"}),
            ("PATCH", f"/api/tokens/{self.advisor_prefix}", {"label": "x"}),
            ("DELETE", f"/api/tokens/{self.owner_prefix}", None),
            ("DELETE", "/api/lanes/general", None),
            ("GET", "/api/tokens", None),
        ]
        for method, path, body in writes:
            with self.subTest(method=method, path=path):
                st, res = self.req(method, path, body, token=self.advisor)
                self.assertEqual(st, 403, (path, res))
        self.assertEqual(self._snapshot(), before)
        self.assertEqual(self.store.list_workers(), [])
        self.assertIsNone(self.store.get_lane("spylane"))

    def test_hand_edited_advisor_record_still_cannot_write(self) -> None:
        reg = load_registry(self.tokens_path)
        for rec in reg["tokens"]:
            if rec["prefix"] == self.advisor_prefix:
                rec.update({"admin": True, "human": True, "roles": ["*"]})
        save_registry(reg, self.tokens_path)
        before = self._snapshot()
        st, _ = self.req("POST", f"/api/tasks/{self.gate_id}/approve", {}, token=self.advisor)
        self.assertEqual(st, 403)
        st, _ = self.req("POST", "/api/tasks", {"title": "x", "role": "general"}, token=self.advisor)
        self.assertEqual(st, 403)
        st, _ = self.req("GET", "/api/tokens", token=self.advisor)
        self.assertEqual(st, 403)
        result = self.mcp_call(self.advisor, "board_define_lane", {"name": "spy"})
        self.assertTrue(result["isError"])
        self.assertEqual(self._snapshot(), before)

    def test_advisor_over_mcp_sees_and_calls_only_read_tools(self) -> None:
        st, res = self.req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=self.advisor)
        self.assertEqual(st, 200)
        names = {t["name"] for t in res["result"]["tools"]}
        self.assertEqual(names, {"board_list", "board_show", "board_today", "board_standup", "board_workers", "board_lanes", "board_comment"})

        before = self._snapshot()
        refused = {
            "board_create": {"title": "x", "role": "general"},
            "board_claim_next": {},
            "board_handoff": {"task_id": self.gate_id, "observation": "o", "conclusion": "c"},
            "board_review": {"task_id": self.gate_id, "verdict": "approve"},
            "board_complete": {"task_id": self.gate_id},
            "board_block": {"task_id": self.gate_id, "reason": "r"},
            "board_assign": {"task_id": self.gate_id, "agent_type": "claude"},
            "board_archive": {"task_id": self.gate_id},
            "board_unarchive": {"task_id": self.gate_id},
            "board_define_lane": {"name": "spy"},
            "board_define_agent_type": {"id": "spy", "name": "Spy"},
        }
        for tool, args in refused.items():
            with self.subTest(tool=tool):
                result = self.mcp_call(self.advisor, tool, args)
                self.assertTrue(result["isError"], tool)
                self.assertIn("403", result["content"][0]["text"])
                # Refused by the advisor rule itself, before any tool-specific check runs.
                self.assertIn("Advisor tokens are read-only", result["content"][0]["text"])
        self.assertEqual(self._snapshot(), before)

        listed = json.loads(self.mcp_call(self.advisor, "board_list", {})["content"][0]["text"])
        self.assertEqual({t["role"] for t in listed}, {"backend", "general"})
        shown = self.mcp_call(self.advisor, "board_show", {"task_id": self.gate_id})
        self.assertFalse(shown["isError"])
        today = json.loads(self.mcp_call(self.advisor, "board_today", {})["content"][0]["text"])
        self.assertEqual(today["counts"]["approval"], 1)
        commented = self.mcp_call(self.advisor, "board_comment", {"task_id": self.open_id, "body": "Looks good."})
        self.assertFalse(commented["isError"])

    def test_advisor_through_oauth_stays_an_advisor(self) -> None:
        access = "abo_" + "c" * 48
        self.store.save_oauth_session(
            access_hash=_hash_oauth(access),
            refresh_hash=_hash_oauth("abr_" + "d" * 48),
            client_id="claude-web",
            parent_prefix=self.advisor_prefix,
            identity={"prefix": self.advisor_prefix, "roles": ["*"], "admin": True, "label": "jlc-advisor"},
            access_expires_at=int(time.time()) + 3600,
            refresh_expires_at=int(time.time()) + 7200,
        )
        ident = resolve_mcp_identity(f"Bearer {access}", self.tokens_path, store=self.store)
        self.assertTrue(ident["advisor"])
        self.assertFalse(ident["admin"])
        self.assertEqual(ident["roles"], [])
        st, _ = self.req("POST", "/api/tasks/next", {}, token=access)
        self.assertEqual(st, 403)
        st, _ = self.req("GET", "/api/today", token=access)
        self.assertEqual(st, 200)

    def test_cli_mints_advisor_tokens_and_refuses_advisor_admin(self) -> None:
        env = dict(os.environ)
        env.update({"AGENT_BOARD_TOKENS": str(self.root / "cli-tokens.json"),
                    "AGENT_BOARD_DB": str(self.root / "cli.db"),
                    "AGENT_BOARD_CONFIG": str(self.root / "missing-worker.json"),
                    "XDG_CONFIG_HOME": str(self.root / "cfg")})
        env.pop("AGENT_BOARD_URL", None)
        env.pop("AGENT_BOARD_TOKEN", None)
        cli = [sys.executable, "-m", "board.cli"]
        bad = subprocess.run(cli + ["token", "issue", "--advisor", "--admin"], cwd=REPO_DIR, env=env,
                             capture_output=True, text=True, timeout=30)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("read-only", bad.stderr)
        ok = subprocess.run(cli + ["token", "issue", "--advisor", "--label", "jlc"], cwd=REPO_DIR, env=env,
                            capture_output=True, text=True, timeout=30)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("Read-only advisor token", ok.stdout)
        recs = load_registry(self.root / "cli-tokens.json")["tokens"]
        self.assertEqual(len(recs), 1)
        self.assertTrue(recs[0]["advisor"])
        self.assertEqual(recs[0]["roles"], [])

        today = subprocess.run(cli + ["today"], cwd=REPO_DIR, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(today.returncode, 0, today.stderr)
        self.assertIn("Nothing needs you", today.stdout)


class TestAdvisorGuardsHoldAlone(unittest.TestCase):
    """Each advisor guard on its own, for an identity that claims admin and every lane.

    Over HTTP these guards back each other up, so a request test passes even when one
    of them is broken. These pin each one down directly.
    """

    TAMPERED = {"prefix": "abt_x", "advisor": True, "admin": True, "human": True, "roles": ["*"]}

    def test_identity_from_a_tampered_record_has_no_admin_human_or_lanes(self) -> None:
        from board.tokens import _record_to_identity

        ident = _record_to_identity(dict(self.TAMPERED))
        self.assertTrue(ident["advisor"])
        self.assertFalse(ident["admin"])
        self.assertFalse(ident["human"])
        self.assertEqual(ident["roles"], [])

    def test_role_check_refuses_an_advisor_that_claims_admin(self) -> None:
        from board.tokens import authorized_for_role, authorized_to_read

        ident = {"advisor": True, "admin": True, "roles": ["*"]}
        self.assertFalse(authorized_for_role(ident, "general"))
        self.assertTrue(authorized_to_read(ident, "general"))

    def test_admin_check_refuses_an_advisor_that_claims_admin(self) -> None:
        from board.server import BoardHTTPHandler

        sent: List[Any] = []

        class _Stub:
            def _send_json(self, status: Any, body: Any) -> None:
                sent.append((int(status), body))

        self.assertFalse(BoardHTTPHandler._require_admin(_Stub(), {"admin": True, "advisor": True}))
        self.assertEqual(sent[0][0], 403)
        self.assertTrue(BoardHTTPHandler._require_admin(_Stub(), {"admin": True}))


if __name__ == "__main__":
    unittest.main()
