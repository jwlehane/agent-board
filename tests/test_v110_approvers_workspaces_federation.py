"""v1.1.0 tests: scoped human approvers, workspaces, and hub-and-spoke federation."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board import __version__  # noqa: E402
from board.federation import apply_migration_v16  # noqa: E402
from board.mcp import handle_mcp_jsonrpc  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import can_approve_role, create_invite, issue_token, redeem_invite, update_token  # noqa: E402

CLI_SCRIPT = str(REPO_DIR / "scripts" / "agent-board")


class TestV110ApproversWorkspacesFederation(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._servers: list[Dict[str, Any]] = []

    def tearDown(self) -> None:
        for entry in reversed(self._servers):
            self._stop_server(entry)
        self._tmp.cleanup()

    def _start_server(self, label: str, board_id: str) -> Dict[str, Any]:
        sub = self.root / label
        sub.mkdir(parents=True, exist_ok=True)
        store = BoardStore(sub / "board.db")
        tokens_path = sub / "tokens.json"
        srv = AgentBoardServer(("127.0.0.1", 0), store, tokens_path, board_name=label, board_id=board_id, scheduler_interval_sec=0)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        srv.public_url = base
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        entry = {"store": store, "tokens_path": tokens_path, "srv": srv, "thread": thread, "base": base, "closed": False}
        self._servers.append(entry)
        return entry

    def _stop_server(self, entry: Dict[str, Any]) -> None:
        if entry["closed"]:
            return
        entry["closed"] = True
        entry["srv"].shutdown()
        entry["srv"].server_close()
        entry["thread"].join(timeout=3)

    def _mint(self, tokens_path: Path, roles: Any, **kw: Any) -> Tuple[str, str]:
        res = issue_token(roles, path=tokens_path, **kw)
        return res["token"], res["record"]["prefix"]

    def _req(self, base: str, method: str, path: str, body: Optional[Dict[str, Any]] = None, token: str = "") -> Tuple[int, Any]:
        headers: Dict[str, str] = {"Authorization": f"Bearer {token}"} if token else {}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        try:
            with urlopen(Request(base + path, data=data, headers=headers, method=method), timeout=5) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"error": raw}

    def _mcp_call(self, identity: Dict[str, Any], store: BoardStore, tool_name: str, arguments: Optional[Dict[str, Any]] = None) -> Tuple[bool, Any]:
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool_name, "arguments": arguments or {}}}
        resp = handle_mcp_jsonrpc(req, identity, store)
        assert resp is not None
        res = resp["result"]
        text = res["content"][0]["text"]
        return (True, text) if res["isError"] else (False, json.loads(text))

    def _run_cli(self, db_path: Path, *args: str) -> Tuple[int, Any, str]:
        proc = subprocess.run(["bash", CLI_SCRIPT, "--db", str(db_path), "--json", *args], capture_output=True, text=True, timeout=10, check=False)
        parsed: Any = proc.stdout
        if proc.stdout.strip():
            try:
                parsed = json.loads(proc.stdout)
            except ValueError:
                parsed = proc.stdout
        return proc.returncode, parsed, proc.stderr

    def test_scoped_human_approvers_and_invites(self) -> None:
        node = self._start_server("approvers", "brd_approvers")
        base, tp = node["base"], node["tokens_path"]
        for lane in ("accounting", "backend"):
            node["store"].create_lane(lane, display_name=lane.title())

        owner, _ = self._mint(tp, ["*"], harness="web-ui", label="owner", admin=True, human=True)
        agent_admin, _ = self._mint(tp, ["*"], harness="claude", label="admin-agent", admin=True)
        acct_human, acct_prefix = self._mint(tp, ["*"], harness="web-ui", label="acct-lead", admin=True, human=True, approver_roles=["accounting"])

        # Direct helper sanity checks.
        self.assertTrue(can_approve_role({"human": True, "admin": True, "approver_roles": ["accounting"]}, "ACCOUNTING"))
        self.assertFalse(can_approve_role({"human": True, "admin": True, "approver_roles": ["accounting"]}, "backend"))
        self.assertFalse(can_approve_role({"human": False, "admin": True, "approver_roles": ["accounting"]}, "accounting"))
        self.assertTrue(can_approve_role({"human": True, "admin": True, "approver_roles": None}, "backend"))

        st, r_acct = self._req(base, "POST", "/api/tasks", {"title": "Close ledger", "role": "accounting", "tier": "gate", "priority": 4}, token=owner)
        self.assertEqual(st, 201)
        t_acct = r_acct["task"]["id"]
        st, r_back = self._req(base, "POST", "/api/tasks", {"title": "Deploy API", "role": "backend", "tier": "gate", "priority": 3}, token=owner)
        self.assertEqual(st, 201)
        t_back = r_back["task"]["id"]

        # GET /api/me exposes approver_roles.
        st, me = self._req(base, "GET", "/api/me", token=acct_human)
        self.assertEqual(st, 200)
        self.assertEqual(me["identity"]["approver_roles"], ["accounting"])

        # GET /api/today annotates can_approve per identity and lane scope.
        st, td_scoped = self._req(base, "GET", "/api/today?visible=10", token=acct_human)
        self.assertEqual(st, 200)
        by_tid = {it["task_ids"][0]: it for it in td_scoped["top"] if it["tier"] == "approval"}
        self.assertTrue(by_tid[t_acct]["can_approve"])
        self.assertFalse(by_tid[t_back]["can_approve"])

        st, td_agent = self._req(base, "GET", "/api/today?visible=10", token=agent_admin)
        self.assertEqual(st, 200)
        agent_by_tid = {it["task_ids"][0]: it for it in td_agent["top"] if it["tier"] == "approval"}
        self.assertFalse(agent_by_tid[t_acct]["can_approve"])
        self.assertFalse(agent_by_tid[t_back]["can_approve"])

        # Scoped human can approve accounting, refused on backend with needs_human_scope.
        st, _ = self._req(base, "POST", f"/api/tasks/{t_acct}/approve", {}, token=acct_human)
        self.assertEqual(st, 200)
        st, err = self._req(base, "POST", f"/api/tasks/{t_back}/approve", {}, token=acct_human)
        self.assertEqual(st, 403)
        self.assertTrue(err.get("needs_human_scope"))

        # Non-human admin cannot approve either.
        st, _ = self._req(base, "POST", f"/api/tasks/{t_back}/approve", {}, token=agent_admin)
        self.assertEqual(st, 403)

        # Invites preserve approver_roles across create + redeem.
        st, inv = self._req(base, "POST", "/api/invites", {"label": "acct-backup", "roles": "*", "admin": False, "approver_roles": ["accounting"]}, token=owner)
        self.assertEqual(st, 201)
        self.assertEqual(inv["record"]["approver_roles"], ["accounting"])
        st, redeemed = self._req(base, "POST", "/api/invites/redeem", {"code": inv["code"], "label": "acct-phone"})
        self.assertEqual(st, 201)
        inv_tok = redeemed["token"]
        self.assertEqual(redeemed["record"]["approver_roles"], ["accounting"])
        st, inv_me = self._req(base, "GET", "/api/me", token=inv_tok)
        self.assertEqual(st, 200)
        self.assertEqual(inv_me["identity"]["approver_roles"], ["accounting"])

        st, r_acct2 = self._req(base, "POST", "/api/tasks", {"title": "Approve invoice", "role": "accounting", "tier": "gate"}, token=owner)
        self.assertEqual(st, 201)
        st, _ = self._req(base, "POST", f"/api/tasks/{r_acct2['task']['id']}/approve", {}, token=inv_tok)
        self.assertEqual(st, 200)
        st, err2 = self._req(base, "POST", f"/api/tasks/{t_back}/approve", {}, token=inv_tok)
        self.assertEqual(st, 403)
        self.assertTrue(err2.get("needs_human_scope"))

        # Direct token-registry invite roundtrip also preserves approver_roles.
        direct_inv = create_invite(roles="*", label="direct-acct", admin=False, path=tp, approver_roles=["accounting"])
        direct_red = redeem_invite(direct_inv["code"], label="direct-phone", path=tp)
        self.assertEqual(direct_red["record"]["approver_roles"], ["accounting"])
        updated_direct = update_token(direct_red["record"]["prefix"], approver_roles=["accounting", "ops"], path=tp)
        self.assertEqual(updated_direct["approver_roles"], ["accounting", "ops"])

        # Unrestricted human owner can approve every lane.
        st, _ = self._req(base, "POST", f"/api/tasks/{t_back}/approve", {}, token=owner)
        self.assertEqual(st, 200)

        # Clearing approver_roles requires a human token and restores unrestricted approval.
        st, _ = self._req(base, "PATCH", f"/api/tokens/{acct_prefix}", {"approver_roles": None}, token=agent_admin)
        self.assertEqual(st, 403)
        st, patched = self._req(base, "PATCH", f"/api/tokens/{acct_prefix}", {"approver_roles": None}, token=owner)
        self.assertEqual(st, 200)
        self.assertIsNone(patched["token"]["approver_roles"])

        st, r_back2 = self._req(base, "POST", "/api/tasks", {"title": "Patch schema", "role": "backend", "tier": "gate"}, token=owner)
        self.assertEqual(st, 201)
        st, _ = self._req(base, "POST", f"/api/tasks/{r_back2['task']['id']}/approve", {}, token=acct_human)
        self.assertEqual(st, 200)

    def test_workspace_filtering_across_rest_schedules_swarms_mcp_and_cli(self) -> None:
        node = self._start_server("workspaces", "brd_ws")
        base, store, tp = node["base"], node["store"], node["tokens_path"]
        admin, _ = self._mint(tp, ["*"], harness="claude", label="ws-admin", admin=True)
        alpha_worker, _ = self._mint(tp, ["alpha_lane"], harness="agy", label="alpha-worker")

        # Migration v16 is idempotent on an already migrated DB.
        conn = store._connect()
        try:
            apply_migration_v16(conn)
            apply_migration_v16(conn)
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            self.assertIn("remote_boards", tables)
        finally:
            conn.close()

        # Lanes scoped to alpha and beta.
        st, l_alpha = self._req(base, "POST", "/api/lanes", {"name": "alpha_lane", "display_name": "Alpha Lane", "workspace": "alpha"}, token=admin)
        self.assertEqual(st, 201)
        self.assertEqual(l_alpha["lane"]["workspace"], "alpha")
        st, l_beta = self._req(base, "POST", "/api/lanes", {"name": "beta_lane", "display_name": "Beta Lane", "workspace": "beta"}, token=admin)
        self.assertEqual(st, 201)
        self.assertEqual(l_beta["lane"]["workspace"], "beta")

        # Schedules inherit workspace into created tasks.
        st, s_alpha = self._req(base, "POST", "/api/schedules", {"name": "Alpha Routine", "cadence": "daily@09:00", "title_template": "Alpha check {date}", "role": "alpha_lane", "workspace": "alpha"}, token=admin)
        self.assertEqual(st, 201)
        self.assertEqual(s_alpha["schedule"]["workspace"], "alpha")
        st, s_beta = self._req(base, "POST", "/api/schedules", {"name": "Beta Routine", "cadence": "daily@10:00", "title_template": "Beta check {date}", "role": "beta_lane", "workspace": "beta"}, token=admin)
        self.assertEqual(st, 201)
        self.assertEqual(s_beta["schedule"]["workspace"], "beta")
        st, run_alpha = self._req(base, "POST", f"/api/schedules/{s_alpha['schedule']['id']}/run", {}, token=admin)
        self.assertEqual(st, 200)
        self.assertEqual(run_alpha["task"]["workspace"], "alpha")

        # Swarms propagate workspace to parent, children, and synthesis.
        st, sw_alpha = self._req(base, "POST", "/api/swarms", {"title": "Alpha Goal", "role": "alpha_lane", "workspace": "alpha", "subtasks": [{"title": "Alpha Sub 1", "role": "alpha_lane"}], "synthesis": {"title": "Alpha Synth", "role": "alpha_lane"}}, token=admin)
        self.assertEqual(st, 201)
        self.assertEqual(sw_alpha["parent"]["workspace"], "alpha")
        self.assertEqual(sw_alpha["children"][0]["workspace"], "alpha")
        self.assertEqual(sw_alpha["synthesis"]["workspace"], "alpha")

        st, sw_beta = self._req(base, "POST", "/api/swarms", {"title": "Beta Goal", "role": "beta_lane", "workspace": "beta", "subtasks": [{"title": "Beta Sub 1", "role": "beta_lane"}]}, token=admin)
        self.assertEqual(st, 201)
        self.assertEqual(sw_beta["parent"]["workspace"], "beta")

        # Gate cards in alpha and beta for Today filtering, plus a done alpha card for standup.
        st, ga = self._req(base, "POST", "/api/tasks", {"title": "Alpha Gate", "role": "alpha_lane", "tier": "gate", "workspace": "alpha"}, token=admin)
        self.assertEqual(st, 201)
        st, gb = self._req(base, "POST", "/api/tasks", {"title": "Beta Gate", "role": "beta_lane", "tier": "gate", "workspace": "beta"}, token=admin)
        self.assertEqual(st, 201)
        t_beta_gate = gb["task"]["id"]
        st, da = self._req(base, "POST", "/api/tasks", {"title": "Alpha Done", "role": "alpha_lane", "tier": "silent", "workspace": "alpha"}, token=admin)
        self.assertEqual(st, 201)
        st, _ = self._req(base, "POST", f"/api/tasks/{da['task']['id']}/complete", {"evidence": "ok"}, token=admin)
        self.assertEqual(st, 200)

        # REST workspace filtering and /api/workspaces counts.
        st, alpha_list = self._req(base, "GET", "/api/tasks?workspace=alpha", token=admin)
        self.assertEqual(st, 200)
        self.assertEqual(len(alpha_list["tasks"]), 6)
        self.assertTrue(all(t["workspace"] == "alpha" for t in alpha_list["tasks"]))

        st, td_alpha = self._req(base, "GET", "/api/today?workspace=alpha&visible=10", token=admin)
        self.assertEqual(st, 200)
        alpha_today_ids = {tid for it in td_alpha["top"] for tid in it["task_ids"]}
        self.assertIn(ga["task"]["id"], alpha_today_ids)
        self.assertNotIn(t_beta_gate, alpha_today_ids)

        st, su_alpha = self._req(base, "GET", "/api/standup?workspace=alpha", token=admin)
        self.assertEqual(st, 200)
        self.assertEqual(su_alpha["counts"]["ready"], 5)
        self.assertEqual(su_alpha["counts"]["done"], 1)

        st, ws_admin = self._req(base, "GET", "/api/workspaces", token=admin)
        self.assertEqual(st, 200)
        ws_map = {w["name"]: w for w in ws_admin["workspaces"]}
        self.assertEqual(ws_map["alpha"], {"name": "alpha", "open_count": 5, "total_count": 6})
        self.assertEqual(ws_map["beta"], {"name": "beta", "open_count": 3, "total_count": 3})

        # Lane RBAC is enforced on /api/workspaces, /api/tasks, and /api/standup.
        st, ws_scoped = self._req(base, "GET", "/api/workspaces", token=alpha_worker)
        self.assertEqual(st, 200)
        self.assertEqual([w["name"] for w in ws_scoped["workspaces"]], ["alpha"])
        st, beta_scoped = self._req(base, "GET", "/api/tasks?workspace=beta", token=alpha_worker)
        self.assertEqual(st, 200)
        self.assertEqual(beta_scoped["tasks"], [])
        st, su_beta_scoped = self._req(base, "GET", "/api/standup?workspace=beta", token=alpha_worker)
        self.assertEqual(st, 200)
        self.assertEqual(su_beta_scoped["counts"]["ready"], 0)

        # PATCH updates workspace and remote_ref.
        st, patched = self._req(base, "PATCH", f"/api/tasks/{t_beta_gate}", {"workspace": "alpha", "remote_ref": "brd_ext:tsk_900"}, token=admin)
        self.assertEqual(st, 200)
        self.assertEqual(patched["task"]["workspace"], "alpha")
        self.assertEqual(patched["task"]["remote_ref"], "brd_ext:tsk_900")

        # MCP tools honor workspace and remote_ref.
        admin_ident = {"prefix": "abt_adm", "roles": ["*"], "role": "general", "harness": "claude", "admin": True, "human": False, "label": "mcp-admin"}
        scoped_ident = {"prefix": "abt_alp", "roles": ["alpha_lane"], "role": "alpha_lane", "harness": "agy", "admin": False, "human": False, "label": "mcp-alpha"}
        err, mc = self._mcp_call(admin_ident, store, "board_create", {"title": "MCP Gamma", "role": "alpha_lane", "tier": "gate", "workspace": "gamma", "remote_ref": "ext:42"})
        self.assertFalse(err)
        self.assertEqual((mc["workspace"], mc["remote_ref"]), ("gamma", "ext:42"))

        err, ml = self._mcp_call(admin_ident, store, "board_list", {"workspace": "gamma"})
        self.assertFalse(err)
        self.assertEqual([t["id"] for t in ml], [mc["id"]])

        err, mu = self._mcp_call(admin_ident, store, "board_update", {"task_id": mc["id"], "workspace": "delta", "remote_ref": "ext:99"})
        self.assertFalse(err)
        self.assertEqual((mu["task"]["workspace"], mu["task"]["remote_ref"]), ("delta", "ext:99"))

        err, mt = self._mcp_call(admin_ident, store, "board_today", {"workspace": "delta", "visible": 10})
        self.assertFalse(err)
        self.assertEqual([it["task_ids"][0] for it in mt["top"]], [mc["id"]])

        err, msw = self._mcp_call(admin_ident, store, "board_swarm", {"title": "MCP Epsilon", "role": "alpha_lane", "workspace": "epsilon", "subtasks": [{"title": "Eps Sub"}]})
        self.assertFalse(err)
        self.assertEqual(msw["parent"]["workspace"], "epsilon")
        self.assertEqual(msw["children"][0]["workspace"], "epsilon")

        err, ml_scoped = self._mcp_call(scoped_ident, store, "board_list", {"workspace": "beta"})
        self.assertFalse(err)
        self.assertEqual(ml_scoped, [])

        # Local CLI supports add/list/today/standup with --workspace and --remote-ref.
        db = store.db_path
        rc, added, stderr = self._run_cli(db, "add", "CLI Workspace Card", "--role", "alpha_lane", "--workspace", "cli_ws", "--remote-ref", "ext:cli1", "--tier", "gate")
        self.assertEqual(rc, 0, stderr)
        cli_tid = added["id"]
        rc, listed, stderr = self._run_cli(db, "list", "--workspace", "cli_ws")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual([(t["id"], t["workspace"], t["remote_ref"]) for t in listed], [(cli_tid, "cli_ws", "ext:cli1")])
        rc, cli_td, stderr = self._run_cli(db, "today", "--workspace", "cli_ws")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual([it["task_ids"][0] for it in cli_td["top"]], [cli_tid])
        rc, cli_su, stderr = self._run_cli(db, "standup", "--workspace", "cli_ws")
        self.assertEqual(rc, 0, stderr)
        self.assertEqual(cli_su["counts"]["ready"], 1)
        self.assertEqual(cli_su["counts"]["done"], 0)

    def test_hub_and_spoke_federation_today_dispatch_and_audit(self) -> None:
        hub = self._start_server("hub", "brd_hub")
        s1 = self._start_server("spoke-one", "brd_spoke1")
        s2 = self._start_server("spoke-two", "brd_spoke2")

        hub_admin, _ = self._mint(hub["tokens_path"], ["*"], harness="claude", label="hub-admin", admin=True)
        hub_scoped, _ = self._mint(hub["tokens_path"], ["general"], harness="agy", label="hub-scoped")
        s1_tok, _ = self._mint(s1["tokens_path"], ["*"], harness="claude", label="spoke1-sync", admin=True)
        s2_tok, _ = self._mint(s2["tokens_path"], ["*"], harness="claude", label="spoke2-sync", admin=True)

        # Register both spokes (Spoke 1 allows dispatch, Spoke 2 does not).
        st, r1 = self._req(hub["base"], "POST", "/api/federation/boards", {"name": "Spoke One", "url": s1["base"], "token": s1_tok, "workspace": "ops", "allow_dispatch": True}, token=hub_admin)
        self.assertEqual(st, 201)
        b1_id = r1["board"]["id"]
        st, r2 = self._req(hub["base"], "POST", "/api/federation/boards", {"name": "Spoke Two", "url": s2["base"], "token": s2_tok, "workspace": "sales", "allow_dispatch": False}, token=hub_admin)
        self.assertEqual(st, 201)
        b2_id = r2["board"]["id"]

        # GET /api/federation/boards redacts raw tokens.
        st, boards_resp = self._req(hub["base"], "GET", "/api/federation/boards", token=hub_admin)
        self.assertEqual(st, 200)
        raw_dump = json.dumps(boards_resp)
        self.assertNotIn(s1_tok, raw_dump)
        self.assertNotIn(s2_tok, raw_dump)
        b_map = {b["id"]: b for b in boards_resp["boards"]}
        self.assertTrue(b_map[b1_id]["has_token"])
        self.assertEqual(b_map[b1_id]["token_hint"], s1_tok[:8] + "...")
        self.assertTrue(b_map[b2_id]["has_token"])
        self.assertEqual(b_map[b2_id]["token_hint"], s2_tok[:8] + "...")

        # PATCH without token preserves token; clear_token removes it.
        st, p1 = self._req(hub["base"], "PATCH", f"/api/federation/boards/{b1_id}", {"name": "Spoke One Prime"}, token=hub_admin)
        self.assertEqual(st, 200)
        self.assertTrue(p1["board"]["has_token"])
        self.assertEqual(p1["board"]["token_hint"], s1_tok[:8] + "...")

        st, tmp_b = self._req(hub["base"], "POST", "/api/federation/boards", {"name": "Temp Spoke", "url": "http://127.0.0.1:19999", "token": "abt_tempsecret0123456789"}, token=hub_admin)
        self.assertEqual(st, 201)
        tmp_id = tmp_b["board"]["id"]
        st, cleared = self._req(hub["base"], "PATCH", f"/api/federation/boards/{tmp_id}", {"clear_token": True}, token=hub_admin)
        self.assertEqual(st, 200)
        self.assertFalse(cleared["board"]["has_token"])
        self.assertEqual(cleared["board"]["token_hint"], "")
        st, _ = self._req(hub["base"], "DELETE", f"/api/federation/boards/{tmp_id}", token=hub_admin)
        self.assertEqual(st, 200)

        # Connection test populates remote_version and identity_label.
        st, t1 = self._req(hub["base"], "POST", f"/api/federation/boards/{b1_id}/test", {}, token=hub_admin)
        self.assertEqual(st, 200)
        self.assertTrue(t1["ok"])
        self.assertEqual(t1["remote_version"], __version__)
        self.assertEqual(t1["identity_label"], "spoke1-sync")
        st, t2 = self._req(hub["base"], "POST", f"/api/federation/boards/{b2_id}/test", {}, token=hub_admin)
        self.assertEqual(st, 200)
        self.assertTrue(t2["ok"])
        self.assertEqual(t2["identity_label"], "spoke2-sync")

        # Seed cards across Hub, Spoke 1 (urgent gate), and Spoke 2 (needs_input).
        st, h_card = self._req(hub["base"], "POST", "/api/tasks", {"title": "Hub Low Gate", "role": "general", "tier": "gate", "priority": 1}, token=hub_admin)
        self.assertEqual(st, 201)
        st, s1_card = self._req(s1["base"], "POST", "/api/tasks", {"title": "Spoke 1 Urgent Gate", "role": "general", "tier": "gate", "priority": 5}, token=s1_tok)
        self.assertEqual(st, 201)
        st, s2_card = self._req(s2["base"], "POST", "/api/tasks", {"title": "Spoke 2 Input Card", "role": "general", "tier": "notify", "priority": 4}, token=s2_tok)
        self.assertEqual(st, 201)
        st, _ = self._req(s2["base"], "POST", f"/api/tasks/{s2_card['task']['id']}/block", {"kind": "needs_input", "reason": "Need owner choice"}, token=s2_tok)
        self.assertEqual(st, 200)

        # Merged federated Today is sorted by score DESC with deep_link and is_remote.
        st, fed = self._req(hub["base"], "GET", "/api/federation/today?visible=10", token=hub_admin)
        self.assertEqual(st, 200)
        self.assertEqual(fed["unreachable_count"], 0)
        scores = [float(it["score"]) for it in fed["items"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertEqual([it["rank"] for it in fed["items"]], list(range(1, len(fed["items"]) + 1)))
        self.assertEqual([it["title"] for it in fed["items"][:3]], ["Spoke 1 Urgent Gate", "Hub Low Gate", "Spoke 2 Input Card"])
        self.assertTrue(fed["items"][0]["is_remote"])
        self.assertEqual(fed["items"][0]["deep_link"], f"{s1['base']}/#task/{s1_card['task']['id']}")
        self.assertFalse(fed["items"][1]["is_remote"])
        self.assertEqual(fed["items"][1]["deep_link"], f"{hub['base']}/#task/{h_card['task']['id']}")
        self.assertTrue(fed["items"][2]["is_remote"])
        self.assertEqual(fed["items"][2]["deep_link"], f"{s2['base']}/#task/{s2_card['task']['id']}")

        # Non-admin non-human gets local-only Today.
        st, fed_local = self._req(hub["base"], "GET", "/api/federation/today?visible=10", token=hub_scoped)
        self.assertEqual(st, 200)
        self.assertTrue(all(not it["is_remote"] for it in fed_local["items"]))

        # Shut down Spoke 2 -> visible health / remote_unreachable alert.
        self._stop_server(s2)
        st, fed_down = self._req(hub["base"], "GET", "/api/federation/today?visible=10", token=hub_admin)
        self.assertEqual(st, 200)
        self.assertEqual(fed_down["unreachable_count"], 1)
        alerts = [it for it in fed_down["visible"] if it["tier"] == "health" and it["kind"] == "remote_unreachable"]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0]["board_id"], b2_id)

        # Dispatch disabled on Spoke 2 -> 403.
        st, _ = self._req(hub["base"], "POST", f"/api/federation/boards/{b2_id}/dispatch", {"title": "Blocked dispatch"}, token=hub_admin)
        self.assertEqual(st, 403)

        # Dispatch allowed on Spoke 1 with bidirectional remote_ref and [Federation] comment.
        st, disp = self._req(hub["base"], "POST", f"/api/federation/boards/{b1_id}/dispatch", {"title": "Escalated Task", "body": "Handle on spoke one", "role": "general", "priority": 3, "local_task_id": h_card["task"]["id"]}, token=hub_admin)
        self.assertEqual(st, 201)
        self.assertTrue(disp["ok"])
        rem_id = disp["remote_task"]["id"]
        st, s1_detail = self._req(s1["base"], "GET", f"/api/tasks/{rem_id}", token=s1_tok)
        self.assertEqual(st, 200)
        self.assertIn(f"brd_hub:{h_card['task']['id']}", s1_detail["task"]["remote_ref"])
        self.assertIn(f"{hub['base']}/#task/{h_card['task']['id']}", s1_detail["task"]["remote_ref"])
        st, h_detail = self._req(hub["base"], "GET", f"/api/tasks/{h_card['task']['id']}", token=hub_admin)
        self.assertEqual(st, 200)
        self.assertIn(f"{b1_id}:{rem_id}", h_detail["task"]["remote_ref"])
        self.assertTrue(any("[Federation]" in c["body"] for c in h_detail["comments"]))

        # Audit log records federation lifecycle events.
        st, audit = self._req(hub["base"], "GET", "/api/audit?limit=50", token=hub_admin)
        self.assertEqual(st, 200)
        actions = {ev["action"] for ev in audit["events"]}
        self.assertTrue({"federation.board_added", "federation.board_updated", "federation.dispatched"}.issubset(actions))

        # MCP federation tools.
        admin_ident = {"prefix": "abt_hub", "roles": ["*"], "role": "general", "harness": "claude", "admin": True, "human": False, "label": "mcp-hub"}
        scoped_ident = {"prefix": "abt_sc", "roles": ["general"], "role": "general", "harness": "agy", "admin": False, "human": False, "label": "mcp-sc"}
        err, _ = self._mcp_call(scoped_ident, hub["store"], "board_federation_boards")
        self.assertTrue(err)
        err, mb = self._mcp_call(admin_ident, hub["store"], "board_federation_boards")
        self.assertFalse(err)
        self.assertNotIn(s1_tok, json.dumps(mb))
        err, mft = self._mcp_call(admin_ident, hub["store"], "board_federation_today", {"visible": 10})
        self.assertFalse(err)
        self.assertEqual(mft["unreachable_count"], 1)
        err, mfd = self._mcp_call(admin_ident, hub["store"], "board_federation_dispatch", {"board_id": b1_id, "title": "MCP Dispatched"})
        self.assertFalse(err)
        self.assertTrue(mfd["ok"])
        st, s1_chk = self._req(s1["base"], "GET", f"/api/tasks/{mfd['remote_task']['id']}", token=s1_tok)
        self.assertEqual(st, 200)
        self.assertEqual(s1_chk["task"]["title"], "MCP Dispatched")

        # Local CLI federation add/list/delete (with --url/--token and redaction).
        cli_secret = "abt_clifederationsecret999999"
        rc, c_add, stderr = self._run_cli(hub["store"].db_path, "federation", "add", "--name", "CLI Spoke", "--url", "http://127.0.0.1:19998", "--token", cli_secret, "--workspace", "cli")
        self.assertEqual(rc, 0, stderr)
        cli_bid = c_add["board"]["id"]
        rc, c_list, stderr = self._run_cli(hub["store"].db_path, "federation", "list")
        self.assertEqual(rc, 0, stderr)
        self.assertNotIn(cli_secret, json.dumps(c_list))
        self.assertTrue(any(b["id"] == cli_bid and b["has_token"] for b in c_list["boards"]))
        rc, c_del, stderr = self._run_cli(hub["store"].db_path, "federation", "delete", cli_bid)
        self.assertEqual(rc, 0, stderr)
        self.assertTrue(c_del["deleted"])
        rc, c_list2, stderr = self._run_cli(hub["store"].db_path, "federation", "list")
        self.assertEqual(rc, 0, stderr)
        self.assertFalse(any(b["id"] == cli_bid for b in c_list2["boards"]))


if __name__ == "__main__":
    unittest.main()
