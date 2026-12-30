"""Tests for bidirectional lane-alias resolution and active-claimer auth (Phase 0b.2)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.mcp import handle_mcp_jsonrpc  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import (  # noqa: E402
    allowed_roles_for_read,
    authorized_for_role,
    authorized_for_task_action,
    authorized_to_read,
    can_approve_role,
    is_active_claimer,
    issue_token,
    resolve_token,
)


def _mock_resolve(role: str) -> str:
    low = (role or "general").strip().lower()
    if low in ("code", "alias-a", "alias-b"):
        return "code"
    return role or "general"


class TestTokensAliasAndActiveClaimerUnit(unittest.TestCase):
    def test_bidirectional_alias_resolution_and_empty_string_trap(self) -> None:
        alias_ident = {"prefix": "abt_a1", "roles": ["alias-a"], "admin": False, "human": False, "advisor": False}
        canon_ident = {"prefix": "abt_c1", "roles": ["code"], "admin": False, "human": False, "advisor": False}

        # Alias token works on canonical, self, sibling alias, and mixed case.
        for role in ("code", "CODE", "alias-a", "Alias-A", "alias-b", "ALIAS-B"):
            self.assertTrue(authorized_for_role(alias_ident, role, resolve_lane=_mock_resolve), role)
            self.assertTrue(authorized_to_read(alias_ident, role, resolve_lane=_mock_resolve), role)

        # Canonical token works on alias and mixed case.
        for role in ("code", "alias-a", "alias-b", "Alias-B"):
            self.assertTrue(authorized_for_role(canon_ident, role, resolve_lane=_mock_resolve), role)

        # Unrelated lane denied.
        self.assertFalse(authorized_for_role(alias_ident, "accounting", resolve_lane=_mock_resolve))
        self.assertFalse(authorized_to_read(alias_ident, "accounting", resolve_lane=_mock_resolve))

        # Empty-string trap: store.resolve_lane("") returns "general", must never authorize!
        empty_role_ident = {"prefix": "abt_e1", "roles": [""], "admin": False, "human": False, "advisor": False}
        self.assertFalse(authorized_for_role(empty_role_ident, "general", resolve_lane=_mock_resolve))
        self.assertFalse(authorized_for_role(alias_ident, "", resolve_lane=_mock_resolve))
        self.assertFalse(authorized_for_role(alias_ident, None, resolve_lane=_mock_resolve))

    def test_can_approve_role_aliases_and_no_claimer_bypass(self) -> None:
        human_alias = {
            "prefix": "abt_h1",
            "roles": ["alias-a"],
            "approver_roles": ["alias-a"],
            "admin": False,
            "human": True,
            "advisor": False,
        }
        non_human_admin = {
            "prefix": "abt_adm",
            "roles": ["*"],
            "admin": True,
            "human": False,
            "advisor": False,
        }
        advisor = {
            "prefix": "abt_adv",
            "roles": [],
            "admin": False,
            "human": False,
            "advisor": True,
        }
        self.assertTrue(can_approve_role(human_alias, "code", resolve_lane=_mock_resolve))
        self.assertTrue(can_approve_role(human_alias, "alias-b", resolve_lane=_mock_resolve))
        self.assertFalse(can_approve_role(human_alias, "accounting", resolve_lane=_mock_resolve))
        self.assertFalse(can_approve_role(non_human_admin, "code", resolve_lane=_mock_resolve))
        self.assertFalse(can_approve_role(advisor, "code", resolve_lane=_mock_resolve))

        # Active claimer never gains approval authority via authorized_for_task_action.
        task = {"role": "accounting", "status": "running", "claim_principal": "abt_adm", "worker_id": "worker-a"}
        self.assertFalse(authorized_for_task_action(non_human_admin, task, "approve", resolve_lane=_mock_resolve))
        # Human scoped only to alias-a cannot approve accounting even if holding claim_principal.
        task_human = {"role": "accounting", "status": "running", "claim_principal": "abt_h1", "worker_id": "h1"}
        self.assertFalse(authorized_for_task_action(human_alias, task_human, "approve", resolve_lane=_mock_resolve))
        task_code = {"role": "code", "status": "running", "claim_principal": "abt_h1", "worker_id": "h1"}
        self.assertTrue(authorized_for_task_action(human_alias, task_code, "approve", resolve_lane=_mock_resolve))

    def test_is_active_claimer_boundaries(self) -> None:
        now = 1_800_000_000
        tok_a = {"prefix": "abt_w1", "roles": ["alias-a"], "label": "worker-a", "harness": "agy", "admin": False, "advisor": False}
        tok_same_label = {"prefix": "abt_w2", "roles": ["alias-a"], "label": "worker-a", "harness": "agy", "admin": False, "advisor": False}
        tok_empty_label = {"prefix": "abt_w3", "roles": ["alias-a"], "label": "", "harness": "agy", "admin": False, "advisor": False}
        advisor = {"prefix": "abt_adv", "roles": [], "label": "worker-a", "harness": "agy", "admin": False, "advisor": True}

        running_task = {
            "role": "accounting",
            "status": "running",
            "tier": "notify",
            "claim_principal": "abt_w1",
            "worker_id": "worker-a",
            "lease_expires_at": now + 60,
        }
        # Strict principal match rejects a different token with the same label.
        self.assertTrue(is_active_claimer(tok_a, running_task, claim_kind="build", now=now))
        self.assertFalse(is_active_claimer(tok_same_label, running_task, claim_kind="build", now=now))
        self.assertFalse(is_active_claimer(advisor, running_task, claim_kind="build", now=now))

        # Expired lease rejected.
        expired_task = dict(running_task, lease_expires_at=now - 1)
        self.assertFalse(is_active_claimer(tok_a, expired_task, claim_kind="build", now=now))

        # Non-active statuses rejected even with claim_principal intact.
        for st in ("ready", "blocked", "done", "archived"):
            self.assertFalse(is_active_claimer(tok_a, dict(running_task, status=st), claim_kind="any", now=now), st)

        # Legacy claim without principal matches non-empty worker_id against label, never harness.
        legacy_task = {"role": "accounting", "status": "running", "claim_principal": None, "worker_id": "worker-a", "lease_expires_at": now + 60}
        self.assertTrue(is_active_claimer(tok_a, legacy_task, claim_kind="build", now=now))
        self.assertFalse(is_active_claimer(tok_empty_label, legacy_task, claim_kind="build", now=now))

        # Critical regression: unclaimed pair review card with empty label token must return False!
        unclaimed_pair = {
            "role": "accounting",
            "status": "review",
            "tier": "pair",
            "reviewer_principal": None,
            "reviewer_worker": None,
            "review_lease_expires_at": None,
        }
        self.assertFalse(is_active_claimer(tok_empty_label, unclaimed_pair, claim_kind="any", now=now))
        self.assertFalse(is_active_claimer(tok_empty_label, unclaimed_pair, claim_kind="review", now=now))

        # Active pair reviewer separated from builder actions.
        claimed_pair = {
            "role": "accounting",
            "status": "review",
            "tier": "pair",
            "claim_principal": "abt_w1",
            "worker_id": "worker-a",
            "reviewer_principal": "abt_w2",
            "reviewer_worker": "worker-b",
            "review_lease_expires_at": now + 60,
        }
        self.assertTrue(is_active_claimer(tok_same_label, claimed_pair, claim_kind="review", now=now))
        self.assertFalse(is_active_claimer(tok_same_label, claimed_pair, claim_kind="build", now=now))
        self.assertFalse(is_active_claimer(tok_a, claimed_pair, claim_kind="review", now=now))
        self.assertFalse(
            is_active_claimer(tok_same_label, dict(claimed_pair, review_lease_expires_at=now - 5), claim_kind="review", now=now)
        )

        # Management actions never bypass lane authorization via active claim.
        for act in ("assign", "ship", "unblock", "archive", "unarchive", "update", "swarm"):
            self.assertFalse(authorized_for_task_action(tok_a, running_task, act, resolve_lane=_mock_resolve, now=now), act)
        for act in ("read", "comment", "heartbeat", "dead-end", "handoff", "complete", "block"):
            self.assertTrue(authorized_for_task_action(tok_a, running_task, act, resolve_lane=_mock_resolve, now=now), act)
        self.assertFalse(authorized_for_task_action(tok_a, running_task, "review", resolve_lane=_mock_resolve, now=now))

    def test_allowed_roles_for_read_expansion(self) -> None:
        ident = {"prefix": "abt_1", "roles": ["alias-a"], "admin": False, "advisor": False}
        self.assertEqual(allowed_roles_for_read(ident, resolve_lane=_mock_resolve), ["alias-a", "code"])
        self.assertEqual(
            allowed_roles_for_read(ident, expand_roles=lambda rs: ["alias-a", "code", "alias-b"]),
            ["alias-a", "code", "alias-b"],
        )
        self.assertIsNone(allowed_roles_for_read({"admin": True, "roles": ["alias-a"]}))
        self.assertIsNone(allowed_roles_for_read({"advisor": True, "roles": []}))


class TestAliasesAndActiveClaimerIntegration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.store = BoardStore(self.root / "board.db")
        self.tokens_path = self.root / "tokens.json"
        self.store.create_lane("code", display_name="Code", aliases=["alias-a", "alias-b"])
        self.store.create_lane("accounting", display_name="Accounting", aliases=["finance"])
        self.srv = AgentBoardServer(("127.0.0.1", 0), self.store, self.tokens_path, scheduler_interval_sec=0)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.srv.public_url = self.base
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

        self.admin_tok = issue_token(["*"], harness="admin", label="admin", admin=True, path=self.tokens_path)["token"]
        self.alias_a_tok = issue_token(["alias-a"], harness="agy", label="worker-a", path=self.tokens_path)["token"]
        self.alias_a_same_label_tok = issue_token(["alias-a"], harness="agy", label="worker-a", path=self.tokens_path)["token"]
        self.alias_b_tok = issue_token(["alias-a"], harness="claude", label="worker-b", path=self.tokens_path)["token"]
        self.canon_tok = issue_token(["code"], harness="agy", label="worker-c", path=self.tokens_path)["token"]
        self.human_alias_tok = issue_token(
            ["alias-a"], harness="web-ui", label="owner-code", human=True, approver_roles=["alias-a"], path=self.tokens_path
        )["token"]

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, token: str = "") -> Tuple[int, Any]:
        headers: Dict[str, str] = {"Authorization": f"Bearer {token}"} if token else {}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        try:
            with urlopen(Request(self.base + path, data=data, headers=headers, method=method), timeout=5) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"error": raw}

    def _mcp(self, token: str, tool: str, args: Optional[Dict[str, Any]] = None) -> Tuple[bool, Any]:
        ident = resolve_token(token, self.tokens_path, record_usage=False)
        assert ident is not None
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args or {}}}
        resp = handle_mcp_jsonrpc(req, ident, self.store)
        assert resp is not None
        res = resp["result"]
        txt = res["content"][0]["text"]
        return (True, txt) if res["isError"] else (False, json.loads(txt))

    def test_http_alias_403_lockout_regression(self) -> None:
        # Card filed under alias-a is stored under canonical 'code'.
        st, created = self._req("POST", "/api/tasks", {"title": "Alias work", "role": "alias-a", "workspace": "ws-code"}, self.alias_a_tok)
        self.assertEqual(st, 201, created)
        tid = created["task"]["id"]
        self.assertEqual(created["task"]["role"], "code")

        # Also create an unrelated accounting card.
        st_acc, acc = self._req("POST", "/api/tasks", {"title": "Acct work", "role": "accounting", "workspace": "ws-acct"}, self.admin_tok)
        self.assertEqual(st_acc, 201)

        # Alias token reads all views cleanly without 403 and sees only code workspace/task.
        for path in ("/api/tasks", "/api/tasks?role=code", "/api/tasks?role=alias-b", "/api/today", "/api/standup"):
            code, payload = self._req("GET", path, token=self.alias_a_tok)
            self.assertEqual(code, 200, (path, payload))
            if path.startswith("/api/tasks"):
                ids = {t["id"] for t in payload["tasks"]}
                self.assertIn(tid, ids)
                self.assertNotIn(acc["task"]["id"], ids)

        code, ws = self._req("GET", "/api/workspaces", token=self.alias_a_tok)
        self.assertEqual(code, 200)
        ws_names = {w["name"] for w in ws["workspaces"]}
        self.assertIn("ws-code", ws_names)
        self.assertNotIn("ws-acct", ws_names)

        # Creating directly in canonical 'code' and canonical token creating in 'alias-a' both succeed.
        st2, created2 = self._req("POST", "/api/tasks", {"title": "Canon work", "role": "code"}, self.alias_a_tok)
        self.assertEqual(st2, 201, created2)
        st3, created3 = self._req("POST", "/api/tasks", {"title": "Reverse alias", "role": "alias-a"}, self.canon_tok)
        self.assertEqual(st3, 201, created3)
        self.assertEqual(created3["task"]["role"], "code")

        # Unrelated lane remains forbidden.
        st_deny, _ = self._req("GET", f"/api/tasks/{acc['task']['id']}", token=self.alias_a_tok)
        self.assertEqual(st_deny, 403)
        st_deny_create, _ = self._req("POST", "/api/tasks", {"title": "Nope", "role": "accounting"}, self.alias_a_tok)
        self.assertEqual(st_deny_create, 403)

        # Full claim -> read -> heartbeat -> comment -> dead-end -> complete flow under alias token.
        st, nxt = self._req("POST", "/api/tasks/next", {"roles": ["alias-a"], "worker_id": "worker-a"}, self.alias_a_tok)
        self.assertEqual(st, 200, nxt)
        claimed = nxt["task"]
        self.assertIsNotNone(claimed)
        cid, run_id = claimed["id"], claimed["run_id"]
        self.assertEqual(self._req("GET", f"/api/tasks/{cid}", token=self.alias_a_tok)[0], 200)
        self.assertEqual(self._req("POST", f"/api/tasks/{cid}/heartbeat", {"run_id": run_id}, self.alias_a_tok)[0], 200)
        self.assertEqual(self._req("POST", f"/api/tasks/{cid}/comment", {"body": "working"}, self.alias_a_tok)[0], 200)
        self.assertEqual(
            self._req("POST", f"/api/tasks/{cid}/dead-end", {"approach": "x", "why_failed": "y"}, self.alias_a_tok)[0], 200
        )
        self.assertEqual(self._req("POST", f"/api/tasks/{cid}/complete", {"run_id": run_id, "evidence": "done"}, self.alias_a_tok)[0], 200)

    def test_http_active_claimer_survives_mid_card_reroute(self) -> None:
        _, created = self._req("POST", "/api/tasks", {"title": "Reroute me", "role": "code"}, self.admin_tok)
        tid = created["task"]["id"]
        st, nxt = self._req("POST", "/api/tasks/next", {"roles": ["alias-a"], "worker_id": "worker-a"}, self.alias_a_tok)
        self.assertEqual(st, 200)
        run_id = nxt["task"]["run_id"]

        # Admin PATCH on a running card is rejected with 409 (Phase 1.2 guard).
        st_patch, _ = self._req("PATCH", f"/api/tasks/{tid}", {"role": "accounting"}, self.admin_tok)
        self.assertEqual(st_patch, 409)
        # Simulate an external lane change directly in SQLite to verify active-claimer survival.
        conn = self.store._connect()
        try:
            conn.execute("UPDATE tasks SET role='accounting' WHERE id=?", (tid,))
            conn.commit()
        finally:
            conn.close()

        # Active claimer keeps working access.
        self.assertEqual(self._req("GET", f"/api/tasks/{tid}", token=self.alias_a_tok)[0], 200)
        self.assertEqual(self._req("POST", f"/api/tasks/{tid}/heartbeat", {"run_id": run_id}, self.alias_a_tok)[0], 200)
        self.assertEqual(self._req("POST", f"/api/tasks/{tid}/comment", {"body": "still on it"}, self.alias_a_tok)[0], 200)
        self.assertEqual(
            self._req("POST", f"/api/tasks/{tid}/dead-end", {"approach": "a", "why_failed": "b"}, self.alias_a_tok)[0], 200
        )

        # Another token with the SAME label is denied (strict principal check).
        self.assertEqual(self._req("GET", f"/api/tasks/{tid}", token=self.alias_a_same_label_tok)[0], 403)
        self.assertEqual(self._req("POST", f"/api/tasks/{tid}/complete", {"run_id": run_id}, self.alias_a_same_label_tok)[0], 403)

        # Active claimer cannot perform management/approval actions on the rerouted card.
        self.assertEqual(self._req("PATCH", f"/api/tasks/{tid}", {"title": "hijack"}, self.alias_a_tok)[0], 403)
        self.assertEqual(self._req("POST", f"/api/tasks/{tid}/archive", {"reason": "no"}, self.alias_a_tok)[0], 403)
        self.assertEqual(self._req("POST", f"/api/tasks/{tid}/approve", {}, self.alias_a_tok)[0], 403)

        # Completing succeeds; afterward active-claimer access ends.
        self.assertEqual(self._req("POST", f"/api/tasks/{tid}/complete", {"run_id": run_id, "evidence": "ok"}, self.alias_a_tok)[0], 200)
        self.assertEqual(self._req("GET", f"/api/tasks/{tid}", token=self.alias_a_tok)[0], 403)
        self.assertEqual(self._req("POST", f"/api/tasks/{tid}/comment", {"body": "late"}, self.alias_a_tok)[0], 403)

    def test_http_expired_lease_and_cross_lane_direct_claim(self) -> None:
        _, created = self._req("POST", "/api/tasks", {"title": "Direct", "role": "accounting", "assigned_worker": "worker-a"}, self.admin_tok)
        tid = created["task"]["id"]
        st, nxt = self._req("POST", "/api/tasks/next", {"roles": ["alias-a"], "worker_id": "worker-a"}, self.alias_a_tok)
        self.assertEqual(st, 200)
        self.assertEqual(nxt["task"]["id"], tid)
        run_id = nxt["task"]["run_id"]
        self.assertEqual(self._req("GET", f"/api/tasks/{tid}", token=self.alias_a_tok)[0], 200)
        self.assertEqual(self._req("POST", f"/api/tasks/{tid}/heartbeat", {"run_id": run_id}, self.alias_a_tok)[0], 200)
        self.assertEqual(self._req("POST", f"/api/tasks/{tid}/comment", {"body": "direct ok"}, self.alias_a_tok)[0], 200)
        self.assertEqual(self._req("POST", f"/api/tasks/{tid}/complete", {"run_id": run_id, "evidence": "done"}, self.alias_a_tok)[0], 200)

        # Expired lease removes active-claimer access immediately.
        _, c2 = self._req("POST", "/api/tasks", {"title": "Expire", "role": "accounting", "assigned_worker": "worker-a"}, self.admin_tok)
        tid2 = c2["task"]["id"]
        self._req("POST", "/api/tasks/next", {"roles": ["alias-a"], "worker_id": "worker-a"}, self.alias_a_tok)
        conn = self.store._connect()
        conn.execute("UPDATE tasks SET lease_expires_at=? WHERE id=?", (int(time.time()) - 30, tid2))
        conn.close()
        self.assertEqual(self._req("GET", f"/api/tasks/{tid2}", token=self.alias_a_tok)[0], 403)

    def test_http_active_pair_reviewer_after_reroute(self) -> None:
        _, created = self._req("POST", "/api/tasks", {"title": "Pair work", "role": "code", "tier": "pair"}, self.admin_tok)
        tid = created["task"]["id"]
        st, nxt = self._req("POST", "/api/tasks/next", {"roles": ["alias-a"], "worker_id": "worker-a"}, self.alias_a_tok)
        self.assertEqual(st, 200)
        self.assertEqual(
            self._req(
                "POST", f"/api/tasks/{tid}/handoff",
                {"run_id": nxt["task"]["run_id"], "observation": "built", "conclusion": "ready"},
                self.alias_a_tok,
            )[0],
            200,
        )
        # Worker B claims pair review, then admin reroutes card to accounting.
        st_rev, rev_nxt = self._req(
            "POST", "/api/tasks/next", {"roles": ["alias-a"], "worker_id": "worker-b", "reviews": True}, self.alias_b_tok
        )
        self.assertEqual(st_rev, 200, rev_nxt)
        self.assertEqual(rev_nxt["task"]["claim_kind"], "review")
        rev_run_id = rev_nxt["task"]["run_id"]
        self.assertEqual(self._req("PATCH", f"/api/tasks/{tid}", {"role": "accounting"}, self.admin_tok)[0], 200)

        # Reviewer can read, heartbeat, comment, and submit review — not build-only actions.
        self.assertEqual(self._req("GET", f"/api/tasks/{tid}", token=self.alias_b_tok)[0], 200)
        self.assertEqual(self._req("POST", f"/api/tasks/{tid}/heartbeat", {"run_id": rev_run_id}, self.alias_b_tok)[0], 200)
        self.assertEqual(self._req("POST", f"/api/tasks/{tid}/comment", {"body": "reviewing"}, self.alias_b_tok)[0], 200)
        self.assertEqual(self._req("POST", f"/api/tasks/{tid}/block", {"reason": "no"}, self.alias_b_tok)[0], 403)
        self.assertEqual(
            self._req("POST", f"/api/tasks/{tid}/handoff", {"observation": "no", "conclusion": "no"}, self.alias_b_tok)[0], 403
        )
        self.assertEqual(
            self._req("POST", f"/api/tasks/{tid}/review", {"run_id": rev_run_id, "verdict": "approve", "notes": "lgtm"}, self.alias_b_tok)[0],
            200,
        )
        # Once approved/done, reviewer access ends.
        self.assertEqual(self._req("GET", f"/api/tasks/{tid}", token=self.alias_b_tok)[0], 403)

    def test_http_human_approver_alias_scope(self) -> None:
        _, g_code = self._req("POST", "/api/tasks", {"title": "Gate code", "role": "code", "tier": "gate"}, self.admin_tok)
        _, g_acct = self._req("POST", "/api/tasks", {"title": "Gate acct", "role": "accounting", "tier": "gate"}, self.admin_tok)

        st_today, today = self._req("GET", "/api/today", token=self.human_alias_tok)
        self.assertEqual(st_today, 200)
        approvals = [it for it in today["top"] + today["more"] if it["tier"] == "approval"]
        self.assertEqual(len(approvals), 1)
        self.assertEqual(approvals[0]["task_ids"], [g_code["task"]["id"]])
        self.assertTrue(approvals[0]["can_approve"])

        self.assertEqual(self._req("POST", f"/api/tasks/{g_code['task']['id']}/approve", {}, self.human_alias_tok)[0], 200)
        st_deny, deny_body = self._req("POST", f"/api/tasks/{g_acct['task']['id']}/approve", {}, self.human_alias_tok)
        self.assertEqual(st_deny, 403)
        self.assertTrue(deny_body.get("needs_human_scope"))

    def test_mcp_aliases_and_active_claimer_reroute(self) -> None:
        err, created = self._mcp(self.alias_a_tok, "board_create", {"title": "MCP alias", "role": "code"})
        self.assertFalse(err, created)
        tid = created["id"]

        for tool, args in (
            ("board_list", {"role": "alias-b"}),
            ("board_today", {}),
            ("board_standup", {}),
        ):
            err, res = self._mcp(self.alias_a_tok, tool, args)
            self.assertFalse(err, (tool, res))

        err, claimed = self._mcp(self.alias_a_tok, "board_claim_next", {"role": "alias-a", "worker_id": "worker-a"})
        self.assertFalse(err, claimed)
        self.assertEqual(claimed["id"], tid)

        # Simulate a lane change while running (PATCH on running returns 409).
        conn = self.store._connect()
        try:
            conn.execute("UPDATE tasks SET role='accounting' WHERE id=?", (tid,))
            conn.commit()
        finally:
            conn.close()

        for tool, args in (
            ("board_show", {"task_id": tid}),
            ("board_comment", {"task_id": tid, "body": "mcp active ok"}),
            ("board_dead_end", {"task_id": tid, "approach": "d1", "why_failed": "w1"}),
        ):
            err, res = self._mcp(self.alias_a_tok, tool, args)
            self.assertFalse(err, (tool, res))

        # Management tools refused on rerouted card.
        for tool, args in (
            ("board_update", {"task_id": tid, "title": "nope"}),
            ("board_archive", {"task_id": tid, "reason": "nope"}),
        ):
            err, _ = self._mcp(self.alias_a_tok, tool, args)
            self.assertTrue(err, tool)

        # Block -> cannot unblock on accounting -> reroute back -> unblock via alias works.
        err, _ = self._mcp(self.alias_a_tok, "board_block", {"task_id": tid, "reason": "pause"})
        self.assertFalse(err)
        err, _ = self._mcp(self.alias_a_tok, "board_show", {"task_id": tid})
        self.assertTrue(err)

        self.store.update_task(tid, role="code", author="admin", is_human=True)
        err, _ = self._mcp(self.alias_a_tok, "board_unblock", {"task_id": tid, "note": "back"})
        self.assertFalse(err)
        err, c2 = self._mcp(self.alias_a_tok, "board_claim_next", {"role": "alias-a", "worker_id": "worker-a"})
        self.assertFalse(err)
        self.assertEqual(c2["id"], tid)

        conn = self.store._connect()
        try:
            conn.execute("UPDATE tasks SET role='accounting' WHERE id=?", (tid,))
            conn.commit()
        finally:
            conn.close()
        err, _ = self._mcp(self.alias_a_tok, "board_complete", {"task_id": tid, "evidence": "mcp done"})
        self.assertFalse(err)
        err, _ = self._mcp(self.alias_a_tok, "board_show", {"task_id": tid})
        self.assertTrue(err)

        # Handoff works while active on rerouted card.
        err, t2 = self._mcp(self.alias_a_tok, "board_create", {"title": "MCP handoff", "role": "code"})
        self.assertFalse(err)
        err, c3 = self._mcp(self.alias_a_tok, "board_claim_next", {"role": "alias-a", "worker_id": "worker-a"})
        self.assertFalse(err)
        self.assertEqual(c3["id"], t2["id"])
        conn = self.store._connect()
        try:
            conn.execute("UPDATE tasks SET role='accounting' WHERE id=?", (t2["id"],))
            conn.commit()
        finally:
            conn.close()
        err, _ = self._mcp(self.alias_a_tok, "board_handoff", {"task_id": t2["id"], "observation": "o", "conclusion": "c"})
        self.assertFalse(err)


if __name__ == "__main__":
    unittest.main()
