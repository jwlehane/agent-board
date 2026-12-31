"""End-to-end adversarial collaboration & UX revamp tests (schema v19, 5-tier ladder, git proof, lead delegation)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.playbooks import PlaybookManager  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardError, BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402


class TestZeroTheatreCollaboration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)
        self.owner_tok = issue_token(
            roles=["*"], harness="web", label="owner-human", admin=True, human=True, path=self.tokens_path
        )["token"]
        self.lead_tok = issue_token(
            roles=["general", "backend", "research"],
            harness="claude",
            label="chief-of-staff",
            admin=False,
            human=False,
            orchestrator=True,
            lead_persona="chief_of_staff",
            path=self.tokens_path,
        )["token"]
        self.builder_tok = issue_token(
            roles=["general", "backend", "research"],
            harness="claude",
            label="builder-worker",
            bound_worker_id="builder-w1",
            path=self.tokens_path,
        )["token"]
        self.reviewer_tok = issue_token(
            roles=["general", "backend", "research"],
            harness="agy",
            label="reviewer-worker",
            bound_worker_id="reviewer-w2",
            path=self.tokens_path,
        )["token"]
        self.server = AgentBoardServer(
            ("127.0.0.1", 0),
            self.store,
            self.tokens_path,
            local_admin=False,
            scheduler_interval_sec=0,
        )
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None, token: str | None = None) -> tuple[int, dict | str]:
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=8) as resp:
                raw = resp.read().decode("utf-8")
                ctype = resp.headers.get("Content-Type", "")
                return resp.status, (json.loads(raw) if "application/json" in ctype else raw)
        except HTTPError as exc:
            raw = exc.read().decode("utf-8")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, raw

    def _mcp_call(self, tool_name: str, arguments: dict, token: str) -> tuple[bool, dict | str]:
        code, payload = self._req(
            "POST",
            "/mcp",
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool_name, "arguments": arguments},
            },
            token=token,
        )
        self.assertEqual(code, 200, payload)
        assert isinstance(payload, dict)
        res = payload["result"]
        txt = res["content"][0]["text"]
        if res.get("isError"):
            return True, txt
        return False, json.loads(txt)

    def _worker_env(self, worker_id: str, harness: str, token: str, **extra: str) -> dict[str, str]:
        env = os.environ.copy()
        wdir = self.root / f"worker_{worker_id}"
        wdir.mkdir(parents=True, exist_ok=True)
        env["HOME"] = str(wdir / "home")
        env["AGENT_BOARD_CONFIG"] = str(wdir / "nonexistent.json")
        env["XDG_CONFIG_HOME"] = str(wdir / "cfg")
        env["XDG_STATE_HOME"] = str(wdir / "state")
        env["XDG_RUNTIME_DIR"] = str(wdir)
        env["AGENT_BOARD_URL"] = self.base_url
        env["AGENT_BOARD_TOKEN"] = token
        env["WORKER_ID"] = worker_id
        env["WORKER_HARNESS"] = harness
        env["WORKER_ROLES"] = "general,backend,research"
        env["MIN_MEM_MB"] = "1"
        env.update(extra)
        return env

    def test_upstream_context_delivery_parent_guard_and_s12_fence(self) -> None:
        mgr = PlaybookManager(self.store)
        # 1. Downstream gate step with unmet dependencies must NOT prematurely appear in Today approve_start
        outreach = mgr.launch(
            "outreach-batch",
            params={"campaign": "Spring catalog", "audience": "Regional distributors"},
            role="general",
            created_by="owner",
            launcher_origin="human",
        )
        outreach_steps = {s["step_key"]: s for s in outreach["children"]}
        send_step_id = outreach_steps["gate"]["id"]
        td = self.store.today()
        approve_ids = {tid for it in td["top"] + td["more"] if it["kind"] == "approve_start" for tid in it["task_ids"]}
        self.assertNotIn(send_step_id, approve_ids)

        # 2. Launch parallel-research; verify parent container is never claimed ahead of Step 1
        launched = mgr.launch(
            "parallel-research",
            params={"topic": "Compare industrial label printers"},
            role="research",
            created_by="owner",
            launcher_origin="human",
        )
        parent_id = launched["parent"]["id"]
        sub_ids = [s["id"] for s in launched["children"]]
        syn_id = launched["synthesis"]["id"]
        self.assertEqual(launched["synthesis"]["tier"], "review")
        parent_detail = self.store.get_task_detail(parent_id)["task"]
        self.assertTrue(len(parent_detail["unmet_dependencies"]) >= 1)

        # Claim & complete parallel notify steps using complete_task ONLY (no handoff_task!)
        c1 = self.store.claim_next(["research"], "claude", "builder-w1", principal="abt_b1")
        self.assertIn(c1["id"], sub_ids)
        self.assertNotEqual(c1["id"], parent_id)
        self.store.complete_task(c1["id"], "builder-w1", evidence="Option A findings: Zebra ZT411 at $1,450", run_id=c1["run_id"])

        c2 = self.store.claim_next(["research"], "agy", "reviewer-w2", principal="abt_r2")
        self.assertIn(c2["id"], sub_ids)
        self.store.complete_task(c2["id"], "reviewer-w2", evidence="Option B findings: Honeywell PM45 at $1,390", run_id=c2["run_id"])

        # If parallel-research has >2 parallel steps, finish any remaining notify steps before synthesis
        while True:
            nxt = self.store.claim_next(["research"], "claude", "builder-w1", principal="abt_b1")
            self.assertIsNotNone(nxt)
            if nxt["id"] == syn_id:
                syn_claim = nxt
                break
            self.store.complete_task(nxt["id"], "builder-w1", evidence="Extra angle findings: 3yr warranty standard", run_id=nxt["run_id"])

        ups = syn_claim["claim_context"]["upstream_outputs"]
        conclusions = " | ".join(u["conclusion"] for u in ups)
        self.assertIn("Zebra ZT411", conclusions)
        self.assertIn("Honeywell PM45", conclusions)
        self.assertTrue(all(u.get("step_key") for u in ups))
        self.store.handoff_task(syn_id, "builder-w1", "claude", "Compared all options", "Recommend Honeywell PM45", run_id=syn_claim["run_id"])

        # 3. Verify agent-worker.sh injects complete_task upstream output inside S12 UNTRUSTED CARD DATA fence
        t_up = self.store.create_task("Step 1 gather", role="backend", tier="notify")
        c_up = self.store.claim_next(["backend"], "claude", "builder-w1")
        self.assertEqual(c_up["id"], t_up["id"])
        self.store.complete_task(t_up["id"], "builder-w1", evidence="UPSTREAM_SECRET_MARKER_42", run_id=c_up["run_id"])
        t_down = self.store.create_task("Step 2 consume", role="backend", tier="notify", depends_on=[t_up["id"]], priority=5)

        captured_prompt = self.root / "captured_prompt.txt"
        env = self._worker_env(
            "reviewer-w2",
            "custom",
            self.reviewer_tok,
            WORKER_ROLES="backend",
            CUSTOM_AGENT_CMD=f'cp "$PROMPT_FILE" "{captured_prompt}" && "$BOARD_CLI" complete "$CARD_ID" --run-id "$RUN_ID" --evidence "consumed upstream"',
        )
        run_res = subprocess.run(["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(run_res.returncode, 0, run_res.stderr)
        self.assertEqual(self.store.get_task_detail(t_down["id"])["task"]["status"], "done")
        prompt_text = captured_prompt.read_text(encoding="utf-8")
        begin_idx = prompt_text.index("BEGIN UNTRUSTED CARD DATA")
        end_idx = prompt_text.index("END UNTRUSTED CARD DATA")
        marker_idx = prompt_text.index("UPSTREAM_SECRET_MARKER_42")
        self.assertGreater(marker_idx, begin_idx)
        self.assertLess(marker_idx, end_idx)

    def test_pair_review_git_proof_detached_worktree_replay_and_anti_lgtm(self) -> None:
        builder_repo = self.root / "builder_repo"
        builder_repo.mkdir()
        for cmd in (
            ["git", "init", "-b", "main"],
            ["git", "config", "user.email", "ci@example.com"],
            ["git", "config", "user.name", "CI Tester"],
        ):
            subprocess.run(cmd, cwd=builder_repo, check=True, capture_output=True)
        (builder_repo / "README.md").write_text("# Demo Repo\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=builder_repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Initial commit"], cwd=builder_repo, check=True, capture_output=True)

        # Separate reviewer clone at initial main commit (does NOT have builder's upcoming feature commit!)
        reviewer_repo = self.root / "reviewer_repo"
        subprocess.run(["git", "clone", str(builder_repo), str(reviewer_repo)], check=True, capture_output=True)

        card = self.store.create_task(
            "Implement widget helper",
            role="backend",
            tier="pair",
            repo=str(reviewer_repo),
            branch_name="feat/widget",
            priority=5,
        )
        cid = card["id"]
        cli_bin = str(REPO_DIR / "scripts/agent-board")
        b_env = os.environ.copy()
        b_env["AGENT_BOARD_URL"] = self.base_url
        b_env["AGENT_BOARD_TOKEN"] = self.builder_tok

        claim_proc = subprocess.run(
            [cli_bin, "--json", "next", "--roles", "backend", "--worker-id", "builder-w1", "--harness", "claude"],
            env=b_env, capture_output=True, text=True, check=True,
        )
        claim_data = json.loads(claim_proc.stdout)
        self.assertEqual(claim_data["id"], cid)
        run_id = str(claim_data["run_id"])

        subprocess.run(["git", "checkout", "-b", "feat/widget"], cwd=builder_repo, check=True, capture_output=True)
        (builder_repo / "widget.py").write_text("def widget() -> str:\n    return 'ready'\n", encoding="utf-8")

        # Uncommitted dirty tree on pair card MUST be rejected by CLI handoff
        dirty_proc = subprocess.run(
            [cli_bin, "handoff", cid, "--run-id", run_id, "--obs", "edited widget", "--conclusion", "done", "--git-evidence"],
            cwd=builder_repo, env=b_env, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(dirty_proc.returncode, 0)

        # Commit cleanly -> handoff captures head_sha, base_sha, changed_files & patch_snapshot
        subprocess.run(["git", "add", "widget.py"], cwd=builder_repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-m", "Add widget helper"], cwd=builder_repo, check=True, capture_output=True)
        head_sha = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=builder_repo, check=True, capture_output=True, text=True
        ).stdout.strip()

        clean_proc = subprocess.run(
            [cli_bin, "handoff", cid, "--run-id", run_id, "--obs", "Added widget.py", "--conclusion", "Implemented widget()", "--git-evidence"],
            cwd=builder_repo, env=b_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(clean_proc.returncode, 0, clean_proc.stderr)

        detail = self.store.get_task_detail(cid)
        ev = json.loads(detail["handoffs"][-1]["evidence_json"])
        self.assertEqual(ev["head_sha"], head_sha)
        self.assertTrue(any("widget.py" in f for f in ev["changed_files"]))
        self.assertIn("+def widget()", ev["patch_snapshot"])

        # Rubber-stamp "lgtm" & mismatched SHA must be rejected before reviewer worker runs
        with self.assertRaises(BoardError) as e_lgtm:
            self.store.review_task(cid, "reviewer-w2", "approve", notes="lgtm", worker_id="reviewer-w2", harness="agy", principal="abt_rev")
        self.assertEqual(e_lgtm.exception.status_code, 400)

        with self.assertRaises(BoardError) as e_sha:
            self.store.review_task(
                cid, "reviewer-w2", "approve",
                notes="Checked widget.py implementation and unit behavior thoroughly.",
                worker_id="reviewer-w2", harness="agy", principal="abt_rev", reviewed_sha="deadbeef",
            )
        self.assertEqual(e_sha.exception.status_code, 409)

        # Reviewer worker runs with --worktree on separate clone: detached worktree replays patch_snapshot & preserves branch_name!
        r_env = self._worker_env(
            "reviewer-w2",
            "custom",
            self.reviewer_tok,
            WORKER_ROLES="backend",
            TARGET_REPO_DIR=str(reviewer_repo),
            CUSTOM_AGENT_CMD=(
                'test "$CLAIM_KIND" = "review" && '
                'test -f widget.py && '
                '"$BOARD_CLI" review "$CARD_ID" --run-id "$RUN_ID" --approve '
                '--reviewed-sha "$REVIEW_HEAD_SHA" '
                '--notes "Verified replayed widget.py patch in detached review worktree"'
            ),
        )
        rev_proc = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/agent-worker.sh"), "--worktree"],
            env=r_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(rev_proc.returncode, 0, rev_proc.stderr + "\n" + rev_proc.stdout)

        final_detail = self.store.get_task_detail(cid)
        self.assertEqual(final_detail["task"]["status"], "done")
        self.assertEqual(final_detail["task"]["branch_name"], "feat/widget")
        rev_runs = [r for r in final_detail["runs"] if r["worker_id"] == "reviewer-w2"]
        self.assertEqual(len(rev_runs), 1)
        self.assertEqual(rev_runs[0]["outcome"], "approved")

    def test_review_tier_vs_gate_and_lead_delegation_and_playbook_save(self) -> None:
        # 1. tier='review' starts immediately without pre-approval, refuses complete_task, and finishes in 1 human approve
        code, created = self._req(
            "POST", "/api/tasks",
            {"title": "Draft Q2 pricing memo", "role": "general", "tier": "review"},
            token=self.lead_tok,
        )
        self.assertEqual(code, 201, created)
        rev_tid = created["task"]["id"]

        claim = self.store.claim_next(["general"], "claude", "builder-w1", principal="abt_b1")
        self.assertEqual(claim["id"], rev_tid)
        with self.assertRaises(BoardError) as ctx_comp:
            self.store.complete_task(rev_tid, "builder-w1", run_id=claim["run_id"])
        self.assertEqual(ctx_comp.exception.status_code, 403)

        self.store.handoff_task(rev_tid, "builder-w1", "claude", "Analyzed 12 SKUs", "Proposed +4% margin tier", run_id=claim["run_id"])
        self.assertEqual(self.store.get_task_detail(rev_tid)["task"]["status"], "review")

        _, td = self._req("GET", "/api/today", token=self.owner_tok)
        kinds = {it["key"]: it["kind"] for it in td["top"] + td["more"]}
        self.assertEqual(kinds.get(f"approval:{rev_tid}"), "approve_result")

        # Lead orchestrator CANNOT approve review/gate cards
        l_code, _ = self._req("POST", f"/api/tasks/{rev_tid}/approve", {}, token=self.lead_tok)
        self.assertEqual(l_code, 403)

        # Human approves once -> moves straight from review to done!
        h_code, h_res = self._req("POST", f"/api/tasks/{rev_tid}/approve", {}, token=self.owner_tok)
        self.assertEqual(h_code, 200, h_res)
        self.assertEqual(h_res["status"], "done")

        # 2. tier='gate': pre-run lock; single-step complete works after start approval, whereas handoff clears exit approval
        g1 = self.store.create_task("Send wire transfer batch", role="general", tier="gate")
        self.assertIsNone(self.store.claim_next(["general"], "claude", "builder-w1"))
        self._req("POST", f"/api/tasks/{g1['id']}/approve", {}, token=self.owner_tok)
        g1_claim = self.store.claim_next(["general"], "claude", "builder-w1")
        self.assertEqual(g1_claim["id"], g1["id"])
        g1_done = self.store.complete_task(g1["id"], "builder-w1", evidence="Sent batch #104", run_id=g1_claim["run_id"])
        self.assertEqual(g1_done["status"], "done")

        g2 = self.store.create_task("Prepare & stage tax filing", role="general", tier="gate")
        self._req("POST", f"/api/tasks/{g2['id']}/approve", {}, token=self.owner_tok)
        g2_claim = self.store.claim_next(["general"], "claude", "builder-w1")
        self.store.handoff_task(g2["id"], "builder-w1", "claude", "Prepared return", "Ready for final sign-off", run_id=g2_claim["run_id"])
        g2_after = self.store.get_task_detail(g2["id"])["task"]
        self.assertEqual(g2_after["status"], "review")
        self.assertIsNotNone(g2_after["start_approved_by"])
        self.assertIsNone(g2_after["approved_by"])
        h2_code, h2_res = self._req("POST", f"/api/tasks/{g2['id']}/approve", {}, token=self.owner_tok)
        self.assertEqual(h2_code, 200)
        self.assertEqual(h2_res["status"], "done")

        # 3. Orchestrator Lead delegation & board_playbook_save Origin-Meet
        c_code, delegated = self._req(
            "POST", "/api/tasks",
            {"title": "Routine competitor check", "role": "general"},
            token=self.lead_tok,
        )
        self.assertEqual(c_code, 201, delegated)
        self.assertEqual(delegated["task"]["tier"], "notify")  # NOT forced to gate!

        m_code, _ = self._req(
            "POST", "/api/tasks",
            {"title": "Metered spend attempt", "role": "general", "allow_metered": True},
            token=self.lead_tok,
        )
        self.assertEqual(m_code, 403)

        is_err_w, _ = self._mcp_call(
            "board_playbook_save",
            {"id": "worker-rogue-pb", "name": "Rogue", "clone_from": "parallel-research"},
            token=self.builder_tok,
        )
        self.assertTrue(is_err_w)

        is_err_ctx, lead_ctx = self._mcp_call("board_lead_context", {}, token=self.lead_tok)
        self.assertFalse(is_err_ctx)
        self.assertTrue(lead_ctx["is_orchestrator"])
        self.assertTrue(lead_ctx["can_author_playbooks"])

        is_err_pb, saved = self._mcp_call(
            "board_playbook_save",
            {"id": "weekly-vendor-scan", "name": "Weekly Vendor Scan", "clone_from": "parallel-research"},
            token=self.lead_tok,
        )
        self.assertFalse(is_err_pb, saved)
        self.assertEqual(saved["playbook"]["origin"], "orchestrator")
        self.assertIsNone(saved["playbook"]["approved_by"])

        # Human launches unapproved orchestrator playbook -> Origin-Meet keeps task origin='orchestrator'
        l1_code, l1 = self._req(
            "POST", "/api/playbooks/weekly-vendor-scan/launch",
            {"params": {"topic": "Packaging rates"}},
            token=self.owner_tok,
        )
        self.assertEqual(l1_code, 201, l1)
        self.assertEqual(l1["parent"]["origin"], "orchestrator")

        # Human approves playbook -> subsequent human launch gets origin='human'
        ap_code, ap_res = self._req("POST", "/api/playbooks/weekly-vendor-scan/approve", {}, token=self.owner_tok)
        self.assertEqual(ap_code, 200, ap_res)
        self.assertIsNotNone(ap_res["playbook"]["approved_by"])
        l2_code, l2 = self._req(
            "POST", "/api/playbooks/weekly-vendor-scan/launch",
            {"params": {"topic": "Freight rates"}},
            token=self.owner_tok,
        )
        self.assertEqual(l2_code, 201, l2)
        self.assertEqual(l2["parent"]["origin"], "human")

    def test_mcp_default_reviews_clean_run_closure_wizard_guard_and_new_assets(self) -> None:
        # Setup-wizard checklist cards are never hijacked by pull-workers
        wiz = self.store.create_task("Owner setup checklist item", role="general", tier="notify", created_by="setup-wizard")
        self.assertIsNone(self.store.claim_next(["general"], "claude", "builder-w1"))
        self.store.archive_task(wiz["id"], author="owner", is_admin=True)

        # MCP claim -> handoff -> MCP review claim (default include_reviews=True) -> MCP review approve
        p_card = self.store.create_task("MCP pair workflow", role="backend", tier="pair")
        pid = p_card["id"]

        err1, b_claim = self._mcp_call("board_claim_next", {"role": "backend", "session_name": "Claude Lead"}, token=self.builder_tok)
        self.assertFalse(err1, b_claim)
        self.assertEqual(b_claim["id"], pid)

        err2, _ = self._mcp_call(
            "board_handoff",
            {"task_id": pid, "observation": "Updated schema", "conclusion": "Ready for peer check"},
            token=self.builder_tok,
        )
        self.assertFalse(err2)

        # Omit include_reviews -> defaults to True so MCP reviewers don't leave pair cards stranded!
        err3, r_claim = self._mcp_call("board_claim_next", {"role": "backend"}, token=self.reviewer_tok)
        self.assertFalse(err3, r_claim)
        self.assertEqual(r_claim["id"], pid)
        self.assertEqual(r_claim["claim_kind"], "review")

        err4, r_verdict = self._mcp_call(
            "board_review",
            {"task_id": pid, "verdict": "approve", "notes": "Reviewed schema update and verified invariants"},
            token=self.reviewer_tok,
        )
        self.assertFalse(err4, r_verdict)
        self.assertEqual(r_verdict["status"], "done")

        runs = self.store.get_task_detail(pid)["runs"]
        outcomes = [r["outcome"] for r in sorted(runs, key=lambda x: x["id"])]
        self.assertEqual(outcomes, ["review", "approved"])
        self.assertNotIn("superseded", outcomes)

        # 8 starter playbooks (including first-handoff cross-worker routing) & 3 calm UI assets exist
        mgr = PlaybookManager(self.store)
        pbs = {p["id"] for p in mgr.list_playbooks()}
        self.assertTrue(
            {
                "first-handoff", "outreach-batch", "parallel-research", "weekly-business-checkup",
                "content-studio", "code-feature", "bug-triage", "security-red-team",
            }.issubset(pbs)
        )
        self.store.worker_heartbeat("claude-w1", "host-a", "claude", roles=["general"])
        self.store.worker_heartbeat("muse-w2", "host-b", "muse", roles=["general"])
        fh = mgr.launch(
            "first-handoff",
            params={"request": "Year-end customer thank-you note", "worker_a": "claude-w1", "worker_b": "muse-w2"},
            created_by="owner",
            launcher_origin="human",
        )
        step_draft, step_rev = fh["children"]
        self.assertEqual(step_draft["assigned_worker"], "claude-w1")
        self.assertEqual(step_draft["tier"], "notify")
        self.assertEqual(step_rev["assigned_worker"], "muse-w2")
        self.assertEqual(step_rev["tier"], "review")
        self.assertEqual(step_rev["depends_on"], [step_draft["id"]])
        for asset in ("/focus.css", "/decision-modal.js", "/playbook-editor.js"):
            st, body = self._req("GET", asset)
            self.assertEqual(st, 200, asset)
            self.assertTrue(len(str(body)) > 100)


if __name__ == "__main__":
    unittest.main()
