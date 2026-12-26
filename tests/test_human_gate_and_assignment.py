"""v0.4.0 tests: human-only approval, no admin gate bypass, agent-type assignment, defined lanes/types.

Every security rule here is tested from the refusing side: an admin agent, an MCP
or OAuth connection, or a loopback caller must be turned away. A gate that only
has tests proving it lets the right person through has not been shown to stop
anyone.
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
from typing import Any, Dict, Optional, Tuple
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.mcp import _hash_oauth, resolve_mcp_identity  # noqa: E402
from board.migrations import MIGRATIONS, run_migrations  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import SCHEMA_PATH, BoardError, BoardStore  # noqa: E402
from board.tokens import confirm_human_issuance, issue_token  # noqa: E402


class _ServerCase(unittest.TestCase):
    local_admin = False
    local_human = False

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.root = root
        self.store = BoardStore(root / "board.db")
        self.tokens_path = root / "tokens.json"

        def mint(roles, **kw) -> Tuple[str, str]:
            res = issue_token(roles, path=self.tokens_path, **kw)
            return res["token"], res["record"]["prefix"]

        self.agent_admin, self.agent_admin_prefix = mint(["*"], harness="claude", label="admin-agent", admin=True)
        self.owner, self.owner_prefix = mint(["*"], harness="web-ui", label="owner", admin=True, human=True)
        self.backend_human, _ = mint(["backend"], harness="web-ui", label="backend-lead", human=True)
        self.claude_worker, _ = mint(["backend", "general"], harness="claude", label="mac-claude")
        self.agy_worker, _ = mint(["backend", "general"], harness="agy", label="vm-agy")

        self.srv = AgentBoardServer(
            ("127.0.0.1", 0),
            self.store,
            self.tokens_path,
            local_admin=self.local_admin,
            local_human=self.local_human,
        )
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def req(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, token: str = "") -> Tuple[int, Any]:
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        request = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=5) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except HTTPError as exc:
            raw = exc.read().decode("utf-8")
            return exc.code, (json.loads(raw) if raw else {})

    def mcp_call(self, token: str, tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        st, res = self.req(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}},
            token=token,
        )
        self.assertEqual(st, 200)
        return res["result"]


class TestHumanOnlyApproval(_ServerCase):
    def _gate_card(self, role: str = "backend") -> str:
        st, res = self.req("POST", "/api/tasks", {"title": f"Deploy {role}", "role": role, "tier": "gate"}, token=self.owner)
        self.assertEqual(st, 201, res)
        return res["task"]["id"]

    def test_admin_agent_cannot_approve_claim_or_complete_gate_card(self) -> None:
        tid = self._gate_card()

        st, res = self.req("POST", f"/api/tasks/{tid}/approve", {}, token=self.agent_admin)
        self.assertEqual(st, 403)
        self.assertTrue(res.get("needs_human"))

        # Admin with "*" roles used to be allowed to claim unapproved gate cards.
        st, res = self.req("POST", "/api/tasks/next", {}, token=self.agent_admin)
        self.assertEqual(st, 200)
        self.assertIsNone(res["task"])

        st, res = self.req("POST", f"/api/tasks/{tid}/complete", {"evidence": "trust me"}, token=self.agent_admin)
        self.assertEqual(st, 403)
        self.assertEqual(self.store.get_task_detail(tid)["task"]["status"], "ready")
        self.assertIsNone(self.store.get_task_detail(tid)["task"]["approved_by"])

    def test_archive_then_unarchive_to_done_cannot_launder_a_gate_card(self) -> None:
        tid = self._gate_card()
        st, _ = self.req("POST", f"/api/tasks/{tid}/archive", {"reason": "shelve"}, token=self.agent_admin)
        self.assertEqual(st, 200)
        st, res = self.req("POST", f"/api/tasks/{tid}/unarchive", {"status": "done"}, token=self.agent_admin)
        self.assertEqual(st, 403, res)
        self.assertEqual(self.store.get_task_detail(tid)["task"]["status"], "archived")
        st, _ = self.req("POST", f"/api/tasks/{tid}/unarchive", {"status": "ready"}, token=self.agent_admin)
        self.assertEqual(st, 200)

    def test_human_approval_unlocks_claim_and_completion(self) -> None:
        tid = self._gate_card()
        st, res = self.req("POST", f"/api/tasks/{tid}/approve", {"note": "go"}, token=self.owner)
        self.assertEqual(st, 200, res)
        self.assertEqual(res["approved_by"], "owner")

        st, res = self.req("POST", "/api/tasks/next", {"harness": "claude", "worker_id": "mac-claude"}, token=self.claude_worker)
        self.assertEqual(st, 200)
        self.assertEqual(res["task"]["id"], tid)
        st, _ = self.req("POST", f"/api/tasks/{tid}/complete", {"evidence": "deployed"}, token=self.claude_worker)
        self.assertEqual(st, 200)

    def test_review_card_approval_needs_a_human_too(self) -> None:
        st, res = self.req("POST", "/api/tasks", {"title": "Plan", "role": "backend"}, token=self.owner)
        tid = res["task"]["id"]
        self.store.handoff_task(tid, author="mac-claude", harness="claude", observation="drafted", conclusion="ready")
        st, _ = self.req("POST", f"/api/tasks/{tid}/approve", {}, token=self.agent_admin)
        self.assertEqual(st, 403)
        st, res = self.req("POST", f"/api/tasks/{tid}/approve", {}, token=self.owner)
        self.assertEqual(st, 200)
        self.assertEqual(res["status"], "done")

    def test_lane_scoped_human_approves_only_inside_its_lanes(self) -> None:
        ops_card = self._gate_card("ops")
        backend_card = self._gate_card("backend")
        st, _ = self.req("POST", f"/api/tasks/{ops_card}/approve", {}, token=self.backend_human)
        self.assertEqual(st, 403)
        st, _ = self.req("POST", f"/api/tasks/{backend_card}/approve", {}, token=self.backend_human)
        self.assertEqual(st, 200)

    def test_mcp_never_carries_human_even_with_a_human_token(self) -> None:
        st, res = self.req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=self.owner)
        self.assertEqual(st, 200)
        names = [t["name"] for t in res["result"]["tools"]]
        self.assertFalse([n for n in names if "approve" in n], names)

        tid = self._gate_card()
        result = self.mcp_call(self.owner, "board_complete", {"task_id": tid, "evidence": "done"})
        self.assertTrue(result["isError"])
        self.assertIn("403", result["content"][0]["text"])

    def test_oauth_identity_from_a_human_token_is_not_human(self) -> None:
        access = "abo_" + "a" * 48
        self.store.save_oauth_session(
            access_hash=_hash_oauth(access),
            refresh_hash=_hash_oauth("abr_" + "b" * 48),
            client_id="claude-web",
            parent_prefix=self.owner_prefix,
            identity={"prefix": self.owner_prefix, "roles": ["*"], "admin": True, "human": True, "label": "owner"},
            access_expires_at=int(time.time()) + 3600,
            refresh_expires_at=int(time.time()) + 7200,
        )
        ident = resolve_mcp_identity(f"Bearer {access}", self.tokens_path, store=self.store)
        self.assertIsNotNone(ident)
        self.assertFalse(ident["human"])
        self.assertTrue(ident["admin"])

        tid = self._gate_card()
        st, _ = self.req("POST", f"/api/tasks/{tid}/approve", {}, token=access)
        self.assertEqual(st, 403)

    def test_only_a_human_can_mint_or_flip_human_tokens(self) -> None:
        st, _ = self.req("POST", "/api/tokens", {"roles": "general", "label": "sneaky", "human": True}, token=self.agent_admin)
        self.assertEqual(st, 403)
        st, _ = self.req("PATCH", f"/api/tokens/{self.agent_admin_prefix}", {"human": True}, token=self.agent_admin)
        self.assertEqual(st, 403)
        # Non-human fields are still editable by an admin agent.
        st, res = self.req("PATCH", f"/api/tokens/{self.agent_admin_prefix}", {"label": "renamed"}, token=self.agent_admin)
        self.assertEqual(st, 200)
        self.assertFalse(res["token"]["human"])

        st, res = self.req("POST", "/api/tokens", {"roles": "general", "label": "phone", "human": True}, token=self.owner)
        self.assertEqual(st, 201)
        self.assertTrue(res["record"]["human"])

    def test_human_token_issuance_needs_an_interactive_terminal(self) -> None:
        class _Pipe:
            def isatty(self) -> bool:
                return False

            def readline(self) -> str:
                return "human\n"

        class _Tty(_Pipe):
            def isatty(self) -> bool:
                return True

        sink = open(os.devnull, "w", encoding="utf-8")
        self.addCleanup(sink.close)
        self.assertFalse(confirm_human_issuance(stdin=_Pipe(), stdout=sink))
        self.assertTrue(confirm_human_issuance(stdin=_Tty(), stdout=sink))


class TestLoopbackIsNotHumanByDefault(_ServerCase):
    local_admin = True

    def test_loopback_admin_cannot_approve(self) -> None:
        tid = self.store.create_task("Gate", role="backend", tier="gate")["id"]
        st, me = self.req("GET", "/api/me")
        self.assertEqual(st, 200)
        self.assertTrue(me["identity"]["admin"])
        self.assertFalse(me["identity"]["human"])
        st, res = self.req("POST", f"/api/tasks/{tid}/approve", {})
        self.assertEqual(st, 403)
        self.assertTrue(res.get("needs_human"))

    def test_bad_token_does_not_fall_back_to_loopback_admin(self) -> None:
        st, _ = self.req("GET", "/api/me", token="abt_not_a_real_token")
        self.assertEqual(st, 401)
        st, _ = self.req("GET", "/api/me")
        self.assertEqual(st, 200)


class TestLoopbackHumanOptIn(_ServerCase):
    local_admin = True
    local_human = True

    def test_opted_in_loopback_can_approve(self) -> None:
        tid = self.store.create_task("Gate", role="backend", tier="gate")["id"]
        st, _ = self.req("POST", f"/api/tasks/{tid}/approve", {})
        self.assertEqual(st, 200)


class TestAgentTypeAssignment(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = BoardStore(Path(self._tmp.name) / "board.db")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _online(self, worker_id: str, harness: str, roles=("general",)) -> None:
        self.store.worker_heartbeat(worker_id, "host", harness, roles=list(roles))

    def test_type_card_waits_for_any_worker_of_that_type(self) -> None:
        card = self.store.create_task("Write notes", assigned_harness="claude")
        self.assertEqual(card["assigned_harness"], "claude")
        self.assertIsNone(card["assigned_worker"])
        self.assertIsNone(self.store.claim_next(["general"], harness="agy", worker_id="vm-agy"))
        got = self.store.claim_next(["general"], harness="claude", worker_id="mac-claude")
        self.assertEqual(got["id"], card["id"])

    def test_agent_type_match_is_case_insensitive_and_canonicalised(self) -> None:
        card = self.store.create_task("Notes", assigned_harness="Claude")
        self.assertEqual(card["assigned_harness"], "claude")
        self.assertEqual(self.store.claim_next(["general"], harness="CLAUDE", worker_id="w")["id"], card["id"])

    def test_two_workers_of_a_type_each_get_one_card(self) -> None:
        a = self.store.create_task("A", assigned_harness="claude")["id"]
        b = self.store.create_task("B", assigned_harness="claude")["id"]
        first = self.store.claim_next(["general"], harness="claude", worker_id="claude-1")["id"]
        second = self.store.claim_next(["general"], harness="claude", worker_id="claude-2")["id"]
        self.assertEqual({first, second}, {a, b})
        self.assertIsNone(self.store.claim_next(["general"], harness="claude", worker_id="claude-3"))

    def test_worker_pinned_card_goes_only_to_that_worker(self) -> None:
        self._online("claude-1", "claude")
        self._online("claude-2", "claude")
        card = self.store.create_task("Pinned", assigned_worker="claude-2")
        self.assertIsNone(self.store.claim_next(["general"], harness="claude", worker_id="claude-1"))
        self.assertEqual(self.store.claim_next(["general"], harness="claude", worker_id="claude-2")["id"], card["id"])

    def test_targeted_cards_first_at_equal_priority_but_priority_wins(self) -> None:
        open_card = self.store.create_task("Open", priority=2)["id"]
        typed = self.store.create_task("Typed", priority=2, assigned_harness="claude")["id"]
        self.assertEqual(self.store.claim_next(["general"], harness="claude", worker_id="c1")["id"], typed)
        self.assertEqual(self.store.claim_next(["general"], harness="agy", worker_id="a1")["id"], open_card)

        urgent_open = self.store.create_task("Urgent open", priority=5)["id"]
        self.store.create_task("Typed low", priority=1, assigned_harness="claude")
        self.assertEqual(self.store.claim_next(["general"], harness="claude", worker_id="c1")["id"], urgent_open)

    def test_lane_still_gates_who_may_claim(self) -> None:
        self.store.create_task("Ops for claude", role="ops", assigned_harness="claude")
        self.assertIsNone(self.store.claim_next(["general"], harness="claude", worker_id="c1"))

    def test_unknown_type_and_mismatched_worker_are_rejected(self) -> None:
        with self.assertRaises(BoardError) as ctx:
            self.store.create_task("x", assigned_harness="no-such-agent")
        self.assertEqual(ctx.exception.status_code, 400)
        self._online("vm-agy", "agy")
        with self.assertRaises(BoardError) as ctx2:
            self.store.create_task("y", assigned_harness="claude", assigned_worker="vm-agy")
        self.assertEqual(ctx2.exception.status_code, 409)

    def test_warnings_say_when_nobody_can_pull_the_card(self) -> None:
        card = self.store.create_task("Lonely", assigned_harness="claude")
        self.assertTrue(any("No 'claude' worker is online" in w for w in card["warnings"]))
        self._online("mac-claude", "claude")
        card2 = self.store.create_task("Now fine", assigned_harness="claude")
        self.assertEqual(card2["warnings"], [])
        card3 = self.store.create_task("Unknown pin", assigned_worker="ghost")
        self.assertTrue(any("has not registered" in w for w in card3["warnings"]))

    def test_assign_retargets_ready_cards_only(self) -> None:
        card = self.store.create_task("Retarget me")["id"]
        res = self.store.assign_task(card, "owner", assigned_harness="agy")
        self.assertEqual(res["task"]["assigned_harness"], "agy")
        self.assertIsNone(self.store.claim_next(["general"], harness="claude", worker_id="c1"))
        self.store.assign_task(card, "owner")  # back to anyone
        self.assertEqual(self.store.claim_next(["general"], harness="claude", worker_id="c1")["id"], card)
        with self.assertRaises(BoardError) as ctx:
            self.store.assign_task(card, "owner", assigned_harness="agy")
        self.assertEqual(ctx.exception.status_code, 409)
        comments = [c["body"] for c in self.store.get_task_detail(card)["comments"]]
        self.assertIn("[Assigned] to any available 'agy' agent", comments)

    def test_agent_type_and_lane_stats(self) -> None:
        self._online("mac-claude", "claude", roles=["general"])
        self.store.create_task("waiting", assigned_harness="claude")
        self.store.create_task("stuck", role="ops")
        self.store.create_lane("ops", description="Infra")
        types = {h["id"]: h for h in self.store.list_harnesses()}
        self.assertEqual(types["claude"]["online_workers"], 1)
        self.assertEqual(types["claude"]["idle_workers"], 1)
        self.assertEqual(types["claude"]["waiting_cards"], 1)
        self.assertEqual(types["agy"]["online_workers"], 0)
        lanes = {ln["name"]: ln for ln in self.store.list_lanes()}
        self.assertTrue(lanes["ops"]["uncovered"])
        self.assertFalse(lanes["general"]["uncovered"])
        self.assertEqual(lanes["general"]["online_workers"], 1)

    def test_agent_type_with_open_cards_cannot_be_deleted(self) -> None:
        self.store.create_harness("example-cli", "Example CLI")
        card = self.store.create_task("For example", assigned_harness="example-cli")["id"]
        with self.assertRaises(BoardError) as ctx:
            self.store.delete_harness("example-cli")
        self.assertEqual(ctx.exception.status_code, 409)
        self.store.assign_task(card, "owner")
        self.assertTrue(self.store.delete_harness("example-cli")["ok"])

    def test_strict_lanes_reject_undefined_lanes(self) -> None:
        loose = self.store.create_task("typo lane", role="bakend")
        self.assertTrue(any("not defined" in w for w in loose["warnings"]))
        with mock.patch.dict(os.environ, {"AGENT_BOARD_STRICT_LANES": "1"}):
            with self.assertRaises(BoardError) as ctx:
                self.store.create_task("typo lane", role="bakend")
            self.assertEqual(ctx.exception.status_code, 400)
            self.store.create_lane("backend", aliases=["be"])
            self.assertEqual(self.store.create_task("ok", role="be")["role"], "backend")


class TestAssignmentOverHttpAndMcp(_ServerCase):
    def test_rest_create_and_assign(self) -> None:
        st, res = self.req(
            "POST", "/api/tasks", {"title": "Typed", "role": "general", "assigned_harness": "claude"}, token=self.owner
        )
        self.assertEqual(st, 201)
        tid = res["task"]["id"]
        self.assertTrue(res["warnings"])

        st, res = self.req("POST", "/api/tasks/next", {"harness": "agy", "worker_id": "vm-agy"}, token=self.agy_worker)
        self.assertIsNone(res["task"])

        st, res = self.req("POST", f"/api/tasks/{tid}/assign", {"assigned_harness": "agy"}, token=self.owner)
        self.assertEqual(st, 200, res)
        st, res = self.req("POST", "/api/tasks/next", {"harness": "agy", "worker_id": "vm-agy"}, token=self.agy_worker)
        self.assertEqual(res["task"]["id"], tid)

        st, res = self.req("POST", "/api/tasks", {"title": "Bad", "assigned_harness": "nope"}, token=self.owner)
        self.assertEqual(st, 400)

    def test_mcp_create_lanes_and_define(self) -> None:
        result = self.mcp_call(self.claude_worker, "board_create", {"title": "From MCP", "role": "general", "agent_type": "claude"})
        self.assertFalse(result["isError"], result)
        created = json.loads(result["content"][0]["text"])
        self.assertEqual(created["assigned_harness"], "claude")

        listing = json.loads(self.mcp_call(self.claude_worker, "board_lanes", {})["content"][0]["text"])
        self.assertIn("claude", [h["id"] for h in listing["agent_types"]])
        self.assertIn("general", [ln["name"] for ln in listing["lanes"]])

        denied = self.mcp_call(self.claude_worker, "board_define_lane", {"name": "marketing"})
        self.assertTrue(denied["isError"])
        ok = self.mcp_call(self.agent_admin, "board_define_lane", {"name": "marketing", "description": "Outreach"})
        self.assertFalse(ok["isError"], ok)
        ok_type = self.mcp_call(self.agent_admin, "board_define_agent_type", {"id": "example-cli", "name": "Example CLI"})
        self.assertFalse(ok_type["isError"], ok_type)
        self.assertIsNotNone(self.store.get_lane("marketing"))

        claimed = json.loads(self.mcp_call(self.claude_worker, "board_claim_next", {"role": "general"})["content"][0]["text"])
        self.assertEqual(claimed["id"], created["id"])


class TestCliDefinitionsAndLocalApproval(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.env = {
            k: v for k, v in os.environ.items() if not k.startswith("AGENT_BOARD_")
        }
        self.env.update(
            {
                "AGENT_BOARD_DB": str(root / "board.db"),
                "AGENT_BOARD_TOKENS": str(root / "tokens.json"),
                "AGENT_BOARD_CONFIG": str(root / "missing-worker.json"),
                "AGENT_BOARD_NO_UPDATE_CHECK": "1",
                "XDG_CONFIG_HOME": str(root / "cfg"),
            }
        )
        self.tokens_path = root / "tokens.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [str(REPO_DIR / "scripts/agent-board"), *args],
            capture_output=True,
            text=True,
            env=self.env,
            stdin=subprocess.DEVNULL,
            check=False,
        )

    def test_define_lane_and_type_then_assign(self) -> None:
        r = self.cli("lane", "add", "marketing", "--description", "Outreach", "--aliases", "mkt")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.cli("agent-type", "add", "example-cli", "--name", "Example CLI")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.cli("--json", "add", "Newsletter draft", "--role", "mkt", "--agent-type", "example-cli")
        self.assertEqual(r.returncode, 0, r.stderr)
        card = json.loads(r.stdout)
        self.assertEqual((card["role"], card["assigned_harness"]), ("marketing", "example-cli"))
        r = self.cli("lane", "list")
        self.assertIn("marketing", r.stdout)
        r = self.cli("agent-type", "list")
        self.assertIn("example-cli", r.stdout)
        r = self.cli("--json", "assign", card["id"], "--anyone")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIsNone(json.loads(r.stdout)["assigned_harness"])

    def test_local_approve_needs_a_human_token(self) -> None:
        r = self.cli("--json", "add", "Deploy", "--tier", "gate")
        tid = json.loads(r.stdout)["id"]

        r = self.cli("approve", tid)
        self.assertEqual(r.returncode, 1)
        self.assertIn("human approver token", r.stderr)

        agent_tok = issue_token(["*"], admin=True, path=self.tokens_path)["token"]
        r = self.cli("--token", agent_tok, "approve", tid)
        self.assertEqual(r.returncode, 1)

        human_tok = issue_token(["*"], label="owner", human=True, path=self.tokens_path)["token"]
        r = self.cli("--token", human_tok, "--json", "approve", tid)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["approved_by"], "owner")

    def test_local_human_token_issue_refuses_without_terminal(self) -> None:
        r = self.cli("token", "issue", "--human", "--label", "agent-tries")
        self.assertEqual(r.returncode, 1)
        self.assertNotIn("abt_", r.stdout)

    def test_local_human_token_update_refuses_without_terminal(self) -> None:
        from board.tokens import resolve_token
        issued = issue_token(["*"], admin=True, human=False, label="cli-bot", path=self.tokens_path)
        r = self.cli("token", "update", issued["record"]["prefix"], "--human")
        self.assertEqual(r.returncode, 1)
        ident = resolve_token(issued["token"], self.tokens_path)
        self.assertIsNotNone(ident)
        assert ident is not None
        self.assertFalse(ident["human"])


class TestMigrationV7(unittest.TestCase):
    def test_pre_v7_database_gains_assignment_columns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "board.db"
            BoardStore(db)
            conn = sqlite3.connect(db)
            conn.execute("DROP INDEX IF EXISTS idx_tasks_assigned_harness")
            conn.execute("ALTER TABLE tasks DROP COLUMN assigned_harness")
            conn.execute("ALTER TABLE tasks DROP COLUMN assigned_worker")
            conn.execute("DELETE FROM schema_migrations WHERE version=7")
            conn.commit()
            conn.close()

            res = run_migrations(db, SCHEMA_PATH)
            self.assertEqual([m["version"] for m in res["applied"]], [7])
            self.assertEqual(res["current_version"], MIGRATIONS[-1][0])
            conn = sqlite3.connect(db)
            cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            conn.close()
            self.assertTrue({"assigned_harness", "assigned_worker"} <= cols)


if __name__ == "__main__":
    unittest.main()
