"""End-to-end tests for HANDOFF-01 v0.2.0 reliability specs (Specs 1 through 4).

Covers:
  - Spec 1: Single-session `agy -p` background-task prompt guardrail (preserving line-1 session name)
            + daemon post-exit `incomplete_exit` verification, retry context injection, and 2-retry cap.
  - Spec 2: Server-side `/claim` token role/ACL filtering (including wildcard `*` guard and out-of-scope
            direct-pin filtering for bound pull-workers) + `(card_id, worker_id)` HTTP 401/403 quarantine
            (`auth_blocked` / `auth_mismatch`) and auto-clearing on lane/token-scope updates.
  - Spec 3: `card.requires` <-> `worker.capabilities` subset matching on build & pair-review claims +
            sticky `needs_input` lock (refusing headless auto-claims and pull-worker `unblock` calls,
            with human unblock and optional `auto_unblock_on_comment`).
  - Spec 4: Deterministic zero-LLM pre-claim host disk health gate (`min_free_disk_mb=500`,
            `max_disk_used_pct=90`), single-shot `pre_claim_cleanup_hook`, and `degraded_reason="disk_low"`
            reporting on worker heartbeats and Today health items.

Provenance: Assisted by Google Antigravity (Gemini Carbon (High)) · 2026-12-31 · Ref: GBK-b9830292
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.mcp import handle_mcp_jsonrpc  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardError, BoardStore  # noqa: E402
from board.tokens import issue_token, resolve_token, update_token  # noqa: E402


class TestHandoff01Reliability(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)
        self.admin_tok = issue_token(
            ["*"], harness="web-ui", label="owner", admin=True, human=True, path=self.tokens_path
        )["token"]
        self.srv = AgentBoardServer(("127.0.0.1", 0), self.store, self.tokens_path, local_admin=False)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def _http(
        self, method: str, path: str, body: Optional[Dict[str, Any]] = None, token: str = ""
    ) -> tuple[int, Dict[str, Any]]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8", errors="replace") or "{}")

    def _worker_env(self, worker_id: str, token: str, **extra: str) -> Dict[str, str]:
        drop = (
            "AGENT_BOARD_",
            "WORKER_",
            "CUSTOM_",
            "MIN_MEM_MB",
            "MIN_FREE_DISK_MB",
            "MAX_DISK_USED_PCT",
            "PRE_CLAIM_CLEANUP_HOOK",
            "AVMC_",
        )
        env = {k: v for k, v in os.environ.items() if not any(k.startswith(p) for p in drop)}
        w_home = self.root / f"home_{worker_id}"
        w_home.mkdir(parents=True, exist_ok=True)
        env.update(
            HOME=str(w_home),
            XDG_CONFIG_HOME=str(w_home / ".config"),
            XDG_STATE_HOME=str(w_home / ".state"),
            XDG_RUNTIME_DIR=str(self.root),
            AGENT_BOARD_CONFIG=str(w_home / "worker.json"),
            AGENT_BOARD_URL=self.base,
            AGENT_BOARD_TOKEN=token,
            WORKER_ID=worker_id,
            WORKER_HARNESS="custom",
            WORKER_ROLES="general",
            MIN_MEM_MB="1",
            AVMC_STATUS_URL="off",
            WORKER_SANDBOX_MODE="none",
        )
        env.update(extra)
        return env

    # ------------------------------------------------------------------
    # Spec 1: Headless `agy -p` Prompt Guardrail + `incomplete_exit` Cap
    # ------------------------------------------------------------------
    def test_spec1_prompt_guardrail_in_sandbox_and_agy_adapter(self) -> None:
        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        cap_prompt = self.root / "captured_prompt.txt"
        stub = fake_bin / "agy-headless"
        stub.write_text(
            f'#!/usr/bin/env bash\n'
            f'prev=""\n'
            f'for a in "$@"; do\n'
            f'  if [[ "$prev" == "-p" ]]; then printf "%s" "$a" > "{cap_prompt}"; fi\n'
            f'  prev="$a"\n'
            f'done\n',
            encoding="utf-8",
        )
        stub.chmod(0o755)

        raw_pf = self.root / "raw_prompt.txt"
        raw_pf.write_text("Implement task t_demo", encoding="utf-8")
        env = {k: v for k, v in os.environ.items() if not k.startswith(("AGY_", "ADAPTER_", "SESSION_"))}
        env.update(
            PATH=f"{fake_bin}:/usr/bin:/bin",
            HOME=str(self.root),
            PROMPT_FILE=str(raw_pf),
            CARD_ID="t_demo",
            ADAPTER_AUTH_CHECK="0",
            SESSION_NAME="t_demo · Demo session header",
        )
        res = subprocess.run(
            ["bash", str(REPO_DIR / "adapters/agy.sh")], env=env, capture_output=True, text=True, check=False
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        delivered = cap_prompt.read_text(encoding="utf-8")
        self.assertEqual(delivered.splitlines()[0], "t_demo · Demo session header")
        self.assertIn("non-interactive single-session mode (agy -p)", delivered)
        self.assertIn("Never yield a turn while any background command or task is still running", delivered)
        self.assertIn("always transition the card (done, review, or blocked)", delivered)

        # Also verify build_worker_prompt() in scripts/worker-sandbox.sh injects the rule directly
        sb_pf = self.root / "sandbox_out"
        cmd = (
            f'source "{REPO_DIR / "scripts/worker-health.sh"}" && '
            f'source "{REPO_DIR / "scripts/worker-sandbox.sh"}" && '
            f'LOG_DIR="{sb_pf}" CARD_ID="t_sb" WORKER_ID="w1" WORKER_HARNESS="agy" HOST_SHORT="node1" '
            f'RUN_ID="7" CARD_ROLE="code" CARD_TIER="notify" CARD_TITLE="Check prompt" '
            f'REAL_BOARD_CLI="{REPO_DIR / "scripts/agent-board"}" && '
            f'prepare_run_scratch && build_worker_prompt && cat "$PROMPT_FILE" && teardown_run_scratch'
        )
        r_sb = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, check=False)
        self.assertEqual(r_sb.returncode, 0, r_sb.stderr)
        self.assertIn("non-interactive single-session mode", r_sb.stdout)
        self.assertIn("Never yield a turn while any background command or task is still running", r_sb.stdout)

    def test_spec1_daemon_incomplete_exit_retries_with_context_and_caps_at_two(self) -> None:
        w_tok = issue_token(
            ["general"], harness="custom", label="w-agy", bound_worker_id="w-agy", path=self.tokens_path
        )["token"]
        card = self.store.create_task("Run async test trap card", role="general", priority=3)
        tid = card["id"]

        prompts_dir = self.root / "prompts"
        prompts_dir.mkdir()
        counter_file = self.root / "attempt_counter.txt"
        mock_cmd = (
            f'n=$(cat "{counter_file}" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "{counter_file}"; '
            f'cp "$PROMPT_FILE" "{prompts_dir}/attempt_${{n}}.txt"; '
            f'echo "Tool is running as a background task with task id: conv/task-42"; '
            f'echo "Launched test suite with Bearer secret_token_xyz987 — waiting for wakeup."; '
            f'exit 0'
        )
        env = self._worker_env("w-agy", w_tok, CUSTOM_AGENT_CMD=mock_cmd)

        # Attempt 1 (initial run): exits 0 without closing -> incomplete_exit #1, requeued to ready
        r1 = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env, capture_output=True, text=True, check=False
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        d1 = self.store.get_task_detail(tid)
        self.assertEqual(d1["task"]["status"], "ready")
        self.assertEqual(d1["task"]["failure_class"], "incomplete_exit")
        self.assertEqual(d1["runs"][0]["outcome"], "incomplete_exit")
        self.assertIn("active_bg_tasks=1", d1["runs"][0]["notes"])
        self.assertNotIn("secret_token_xyz987", d1["runs"][0]["notes"])
        self.assertIn("[REDACTED]", d1["runs"][0]["notes"])

        # Attempt 2 (auto-retry 1/2): receives PRIOR RUN INCOMPLETE EXIT diagnostic note, exits 0 -> ready
        r2 = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env, capture_output=True, text=True, check=False
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        p2_txt = (prompts_dir / "attempt_2.txt").read_text(encoding="utf-8")
        self.assertIn("CRITICAL RETRY DIAGNOSTIC — PRIOR RUN INCOMPLETE EXIT (retry 1/2)", p2_txt)
        self.assertIn("active_background_tasks=1", p2_txt)
        self.assertNotIn("secret_token_xyz987", p2_txt)
        self.assertEqual(self.store.get_task_detail(tid)["task"]["status"], "ready")

        # Attempt 3 (auto-retry 2/2): hits max_auto_retries=2 cap -> blocked (incomplete_exit_limit)
        r3 = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env, capture_output=True, text=True, check=False
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)
        p3_txt = (prompts_dir / "attempt_3.txt").read_text(encoding="utf-8")
        self.assertIn("PRIOR RUN INCOMPLETE EXIT (retry 2/2)", p3_txt)
        d3 = self.store.get_task_detail(tid)
        self.assertEqual(d3["task"]["status"], "blocked")
        self.assertEqual(d3["task"]["block_kind"], "needs_input")
        self.assertTrue(d3["task"]["needs_input_locked"])
        self.assertEqual(d3["task"]["failure_class"], "incomplete_exit_limit")
        self.assertIn("incomplete_exit_limit", d3["task"]["block_reason"])
        with self.store._connect() as conn:
            blk_rows = conn.execute(
                "SELECT payload FROM events WHERE task_id=? AND kind='blocked'", (tid,)
            ).fetchall()
        self.assertEqual(len(blk_rows), 1)
        self.assertEqual(json.loads(blk_rows[0]["payload"])["reason"], "incomplete_exit_limit")

        # Attempt 4: blocked card is never re-claimed
        r4 = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env, capture_output=True, text=True, check=False
        )
        self.assertEqual(r4.returncode, 0, r4.stderr)
        self.assertEqual(int(counter_file.read_text(encoding="utf-8").strip()), 3)

    # ------------------------------------------------------------------
    # Spec 2: HTTP 401/403 Role & Scope Filtering + Worker Quarantine
    # ------------------------------------------------------------------
    def test_spec2_claim_filters_token_scope_and_blocks_wildcard_bypass(self) -> None:
        self.store.create_lane("backend", display_name="Backend")
        scoped = issue_token(
            ["general"], harness="custom", label="w-gen", bound_worker_id="w-gen", path=self.tokens_path
        )
        w_gen_tok = scoped["token"]

        # Scoped non-admin token requesting wildcard "*" on /api/tasks/next or MCP board_claim_next gets 403
        st_wc, _ = self._http("POST", "/api/tasks/next", {"roles": ["*"], "worker_id": "w-gen"}, token=w_gen_tok)
        self.assertEqual(st_wc, 403)
        ident_gen = resolve_token(w_gen_tok, self.tokens_path)
        assert ident_gen is not None
        mcp_wc = handle_mcp_jsonrpc(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "board_claim_next", "arguments": {"role": "*"}}},
            ident_gen,
            self.store,
        )
        self.assertTrue(mcp_wc["result"]["isError"])
        self.assertIn("403", mcp_wc["result"]["content"][0]["text"])

        # Out-of-scope card directly pinned to bound worker w-gen is filtered out on /claim before lease issuance
        pinned_oob = self.store.create_task("Backend task pinned to general worker", role="backend", assigned_worker="w-gen")
        st_cl, cl_body = self._http("POST", "/api/tasks/next", {"roles": ["general"], "worker_id": "w-gen"}, token=w_gen_tok)
        self.assertEqual(st_cl, 200)
        self.assertIsNone(cl_body["task"])
        self.assertEqual(self.store.get_task_detail(pinned_oob["id"])["task"]["status"], "ready")

    def test_spec2_http_403_quarantines_worker_card_and_clears_on_scope_or_lane_fix(self) -> None:
        self.store.create_lane("backend", display_name="Backend")
        w1_rec = issue_token(["general"], harness="custom", label="w-1", path=self.tokens_path)
        w1_tok = w1_rec["token"]
        w2_tok = issue_token(
            ["backend"], harness="custom", label="w-2", bound_worker_id="w-2", path=self.tokens_path
        )["token"]

        # Cross-lane direct pin claimed by unbound general-scoped worker w-1; card update hits HTTP 403!
        card = self.store.create_task(
            "Scoped backend service fix", role="backend", priority=4, assigned_worker="w-1"
        )
        tid = card["id"]

        cmd_403 = '"$BOARD_CLI" edit "$CARD_ID" --priority 5'
        env1 = self._worker_env("w-1", w1_tok, WORKER_ROLES="general", CUSTOM_AGENT_CMD=cmd_403)
        r1 = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env1, capture_output=True, text=True, check=False
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)

        # Card is moved to auth_blocked (auth_mismatch) and (tid, w-1) is quarantined
        detail = self.store.get_task_detail(tid)
        self.assertEqual(detail["task"]["status"], "blocked")
        self.assertEqual(detail["task"]["block_kind"], "auth_blocked")
        self.assertEqual(detail["task"]["failure_class"], "auth_mismatch")
        self.assertIn("w-1", detail["task"]["quarantined_workers"])

        w1_info = self.store.get_worker("w-1")
        assert w1_info is not None
        self.assertEqual(w1_info["quarantined_count"], 1)
        td = self.store.today(visible=10)
        td_kinds = [it["kind"] for it in td["top"]]
        self.assertIn("worker_auth_mismatch", td_kinds)

        # Even if card is unblocked and w-1 tries to claim, quarantine blocks w-1 while allowing authorized w-2
        self.store.unblock_or_requeue(tid, "owner", "Re-opened to test quarantine")
        st_q, q_cl = self._http("POST", "/api/tasks/next", {"roles": ["general"], "worker_id": "w-1"}, token=w1_tok)
        self.assertEqual(st_q, 200)
        self.assertIsNone(q_cl["task"])

        # Restore "backend" scope to a fresh token for w-1 -> quarantine auto-clears when token scopes change!
        w1_fixed_tok = issue_token(
            ["general", "backend"], harness="custom", label="w-1", bound_worker_id="w-1", path=self.tokens_path
        )["token"]
        st_ok, ok_cl = self._http(
            "POST", "/api/tasks/next", {"roles": ["backend"], "worker_id": "w-1"}, token=w1_fixed_tok
        )
        self.assertEqual(st_ok, 200, ok_cl)
        self.assertEqual(ok_cl["task"]["id"], tid)
        self.assertEqual(self.store.get_task_detail(tid)["task"]["quarantined_workers"], [])

        # Also verify lane change clears quarantine immediately
        self.store.quarantine_worker_card(tid, "w-2", http_status=403, reason="lane mismatch", transition_if_holder=False)
        self.assertIn("w-2", self.store.get_task_detail(tid)["task"]["quarantined_workers"])
        self.store.unblock_or_requeue(tid, "owner")
        self.store.update_task(tid, role="general", author="owner", is_human=True)
        self.assertEqual(self.store.get_task_detail(tid)["task"]["quarantined_workers"], [])
        _ = w2_tok

    # ------------------------------------------------------------------
    # Spec 3: Capability Preflight (`requires` vs `capabilities`) & Sticky `needs_input`
    # ------------------------------------------------------------------
    def test_spec3_requires_vs_worker_capabilities_and_sticky_needs_input(self) -> None:
        w_headless_tok = issue_token(
            ["general"], harness="custom", label="w-headless", bound_worker_id="w-headless", path=self.tokens_path
        )["token"]
        w_oauth_tok = issue_token(
            ["general"], harness="custom", label="w-oauth", bound_worker_id="w-oauth", path=self.tokens_path
        )["token"]

        st_cr, cr = self._http(
            "POST",
            "/api/tasks",
            {"title": "Export Drive audit doc", "role": "general", "requires": ["interactive_oauth", "browser_session"]},
            token=self.admin_tok,
        )
        self.assertEqual(st_cr, 201, cr)
        tid = cr["task"]["id"]
        self.assertEqual(cr["task"]["requires"], ["interactive_oauth", "browser_session"])

        # Headless worker without capabilities cannot claim
        self._http(
            "POST", "/api/workers/heartbeat",
            {"worker_id": "w-headless", "hostname": "h1", "harness": "custom", "roles": ["general"], "capabilities": []},
            token=w_headless_tok,
        )
        _, cl_none = self._http("POST", "/api/tasks/next", {"roles": ["general"], "worker_id": "w-headless"}, token=w_headless_tok)
        self.assertIsNone(cl_none["task"])

        # Partial capability match (only interactive_oauth, missing browser_session) still cannot claim
        self._http(
            "POST", "/api/workers/heartbeat",
            {"worker_id": "w-oauth", "hostname": "h2", "harness": "custom", "roles": ["general"], "capabilities": ["interactive_oauth"]},
            token=w_oauth_tok,
        )
        _, cl_partial = self._http("POST", "/api/tasks/next", {"roles": ["general"], "worker_id": "w-oauth"}, token=w_oauth_tok)
        self.assertIsNone(cl_partial["task"])

        # Full superset capabilities match -> claims cleanly
        self._http(
            "POST", "/api/workers/heartbeat",
            {
                "worker_id": "w-oauth", "hostname": "h2", "harness": "custom", "roles": ["general"],
                "capabilities": ["interactive_oauth", "browser_session", "gpu"],
            },
            token=w_oauth_tok,
        )
        _, cl_full = self._http("POST", "/api/tasks/next", {"roles": ["general"], "worker_id": "w-oauth"}, token=w_oauth_tok)
        self.assertIsNotNone(cl_full["task"])
        self.assertEqual(cl_full["task"]["id"], tid)
        run_id = cl_full["task"]["run_id"]

        # Worker blocks card as `needs_input` -> sticky needs_input_locked=True
        st_blk, _ = self._http(
            "POST", f"/api/tasks/{tid}/block",
            {"kind": "needs_input", "reason": "Need human OAuth consent", "run_id": run_id},
            token=w_oauth_tok,
        )
        self.assertEqual(st_blk, 200)
        self.assertTrue(self.store.get_task_detail(tid)["task"]["needs_input_locked"])

        # Headless pull-worker is refused HTTP 403 if it tries to self-unblock a sticky needs_input card
        st_ub_w, ub_err = self._http("POST", f"/api/tasks/{tid}/unblock", {"note": "auto retry"}, token=w_oauth_tok)
        self.assertEqual(st_ub_w, 403, ub_err)

        # Agent comment NEVER auto-unblocks even when auto_unblock_on_comment=True
        self.store.auto_unblock_on_comment = True
        self._http("POST", f"/api/tasks/{tid}/comment", {"body": "Agent ping"}, token=w_oauth_tok)
        self.assertEqual(self.store.get_task_detail(tid)["task"]["status"], "blocked")
        self.assertTrue(self.store.get_task_detail(tid)["task"]["needs_input_locked"])

        # Human comment WITH auto_unblock_on_comment=False keeps sticky lock intact
        self.store.auto_unblock_on_comment = False
        self._http("POST", f"/api/tasks/{tid}/comment", {"body": "Checking shortly"}, token=self.admin_tok)
        self.assertEqual(self.store.get_task_detail(tid)["task"]["status"], "blocked")

        # Human comment WITH auto_unblock_on_comment=True unlocks sticky needs_input and requeues to ready!
        self.store.auto_unblock_on_comment = True
        st_hc, hc_res = self._http("POST", f"/api/tasks/{tid}/comment", {"body": "OAuth completed, go ahead!"}, token=self.admin_tok)
        self.assertEqual(st_hc, 200, hc_res)
        self.assertTrue(hc_res.get("unblocked"))
        d_ready = self.store.get_task_detail(tid)["task"]
        self.assertEqual(d_ready["status"], "ready")
        self.assertFalse(d_ready["needs_input_locked"])

    # ------------------------------------------------------------------
    # Spec 4: Pre-Claim Host Disk Health Gate & Zero-LLM Supervision
    # ------------------------------------------------------------------
    def test_spec4_preclaim_disk_gate_cleanup_hook_and_degraded_reason(self) -> None:
        w_tok = issue_token(
            ["general"], harness="custom", label="w-disk", bound_worker_id="w-disk", path=self.tokens_path
        )["token"]
        card = self.store.create_task("Build artifact when disk healthy", role="general", priority=3)
        tid = card["id"]

        adapter_ran = self.root / "adapter_ran.txt"
        hook_calls = self.root / "hook_calls.txt"
        disk_state = self.root / "disk_state.txt"

        # 1) < 500 MiB free & cleanup hook fails to recover -> skips /claim (0 LLM runs) & reports degraded_reason=disk_low
        disk_state.write_text("280 82\n", encoding="utf-8")
        env_low = self._worker_env(
            "w-disk",
            w_tok,
            WORKER_TEST_DISK_FREE_MB="280",
            WORKER_TEST_DISK_USED_PCT="82",
            WORKER_TEST_DISK_STATE_FILE=str(disk_state),
            PRE_CLAIM_CLEANUP_HOOK=f'echo hook >> "{hook_calls}"',
            CUSTOM_AGENT_CMD=f'echo ran >> "{adapter_ran}"; "$BOARD_CLI" complete "$CARD_ID" --run-id "$RUN_ID"',
        )
        r_low = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env_low, capture_output=True, text=True, check=False
        )
        self.assertEqual(r_low.returncode, 0, r_low.stderr)
        self.assertFalse(adapter_ran.exists(), "Adapter must NOT run when disk gate fails")
        self.assertEqual(len(hook_calls.read_text(encoding="utf-8").splitlines()), 1)
        self.assertEqual(self.store.get_task_detail(tid)["task"]["status"], "ready")

        w_state = self.store.get_worker("w-disk")
        assert w_state is not None
        self.assertEqual(w_state["degraded_reason"], "disk_low")
        self.assertEqual(w_state["defer_reason"], "disk_low")
        self.assertEqual(w_state["meta"]["disk_free_mb"], 280)

        # Direct server-side claim_next is also blocked while degraded_reason == 'disk_low'
        self.assertIsNone(self.store.claim_next(["general"], harness="custom", worker_id="w-disk"))

        # Today view surfaces worker_disk_low health item
        td = self.store.today(visible=10)
        self.assertIn("worker_disk_low", [it["kind"] for it in td["top"]])

        # 2) > 90% used threshold breach -> also skips /claim even if free MB >= 500
        disk_state.write_text("1200 94\n", encoding="utf-8")
        env_pct = self._worker_env(
            "w-disk",
            w_tok,
            WORKER_TEST_DISK_FREE_MB="1200",
            WORKER_TEST_DISK_USED_PCT="94",
            WORKER_TEST_DISK_STATE_FILE=str(disk_state),
            CUSTOM_AGENT_CMD=f'echo ran >> "{adapter_ran}"',
        )
        r_pct = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env_pct, capture_output=True, text=True, check=False
        )
        self.assertEqual(r_pct.returncode, 0, r_pct.stderr)
        self.assertFalse(adapter_ran.exists())
        self.assertEqual(self.store.get_worker("w-disk")["degraded_reason"], "disk_low")

        # 3) pre_claim_cleanup_hook recovers disk space (280 MiB -> 4096 MiB, 45% used) -> clears disk_low & completes card!
        disk_state.write_text("280 95\n", encoding="utf-8")
        hook_calls.write_text("", encoding="utf-8")
        env_recover = self._worker_env(
            "w-disk",
            w_tok,
            WORKER_TEST_DISK_STATE_FILE=str(disk_state),
            PRE_CLAIM_CLEANUP_HOOK=f'echo recover >> "{hook_calls}"; printf "4096 45\\n" > "{disk_state}"',
            CUSTOM_AGENT_CMD=f'echo ran >> "{adapter_ran}"; "$BOARD_CLI" complete "$CARD_ID" --run-id "$RUN_ID" --evidence "ok"',
        )
        r_rec = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env_recover, capture_output=True, text=True, check=False
        )
        self.assertEqual(r_rec.returncode, 0, r_rec.stderr)
        self.assertEqual(len(hook_calls.read_text(encoding="utf-8").splitlines()), 1)
        self.assertTrue(adapter_ran.exists())
        self.assertEqual(self.store.get_task_detail(tid)["task"]["status"], "done")
        self.assertEqual(self.store.get_worker("w-disk")["degraded_reason"], "")

    def test_cli_mcp_pair_review_and_http_401_local_quarantine(self) -> None:
        # 1) MCP board_create / board_update `requires` + board_worker_heartbeat `capabilities` & `degraded_reason`
        ident_admin = resolve_token(self.admin_tok, self.tokens_path)
        assert ident_admin is not None
        r_cr = handle_mcp_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "board_create",
                    "arguments": {
                        "title": "Pair GPU verification",
                        "role": "general",
                        "tier": "pair",
                        "requires": ["gpu"],
                    },
                },
            },
            ident_admin,
            self.store,
        )
        self.assertFalse(r_cr["result"]["isError"], r_cr)
        created_pair = json.loads(r_cr["result"]["content"][0]["text"])
        pair_id = created_pair["id"]
        self.assertEqual(created_pair["requires"], ["gpu"])

        # Builder with `gpu` claims and hands off to `review`
        self.store.worker_heartbeat("w-build-gpu", "h1", "claude", roles=["general"], capabilities=["gpu"])
        c_b = self.store.claim_next(["general"], harness="claude", worker_id="w-build-gpu")
        assert c_b is not None and c_b["id"] == pair_id
        self.store.handoff_task(
            pair_id, "w-build-gpu", "claude", "Built CUDA kernel", "Ready for GPU peer review",
            run_id=c_b["run_id"], worker_id="w-build-gpu",
        )

        # Reviewer WITHOUT `gpu` capability cannot claim the pair review; reviewer WITH `gpu` claims it!
        self.store.worker_heartbeat("w-rev-cpu", "h2", "codex", roles=["general"], capabilities=["browser_session"])
        self.assertIsNone(self.store.claim_next(["general"], harness="codex", worker_id="w-rev-cpu", include_reviews=True))

        self.store.worker_heartbeat("w-rev-gpu", "h3", "codex", roles=["general"], capabilities=["gpu"])
        # If w-rev-gpu is quarantined on pair_id, it cannot claim review until cleared
        self.store.quarantine_worker_card(pair_id, "w-rev-gpu", http_status=403, reason="prior 403", transition_if_holder=False)
        self.assertIsNone(self.store.claim_next(["general"], harness="codex", worker_id="w-rev-gpu", include_reviews=True))
        self.store.clear_worker_quarantine(pair_id, "w-rev-gpu")

        c_rev = self.store.claim_next(["general"], harness="codex", worker_id="w-rev-gpu", include_reviews=True)
        self.assertIsNotNone(c_rev)
        self.assertEqual(c_rev["claim_kind"], "review")
        self.assertEqual(c_rev["id"], pair_id)

        # 2) CLI `add --requires` and `edit --requires`
        cli_env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BOARD_")}
        r_cli_add = subprocess.run(
            [
                str(REPO_DIR / "scripts/agent-board"),
                "--db", str(self.db_path), "--json",
                "add", "CLI capability card", "--requires", "browser_session,interactive_oauth",
            ],
            env=cli_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_cli_add.returncode, 0, r_cli_add.stderr)
        cli_card = json.loads(r_cli_add.stdout)
        self.assertEqual(cli_card["requires"], ["browser_session", "interactive_oauth"])

        r_cli_edit = subprocess.run(
            [
                str(REPO_DIR / "scripts/agent-board"),
                "--db", str(self.db_path), "--json",
                "edit", cli_card["id"], "--requires", "gpu",
            ],
            env=cli_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_cli_edit.returncode, 0, r_cli_edit.stderr)
        self.assertEqual(self.store.get_task_detail(cli_card["id"])["task"]["requires"], ["gpu"])

        # 3) HTTP 401 mid-run (token revoked while card running) writes local quarantine cache & aborts multi-card drain
        w401_rec = issue_token(
            ["general"], harness="custom", label="w-401", bound_worker_id="w-401", path=self.tokens_path
        )
        w401_tok, w401_pref = w401_rec["token"], w401_rec["record"]["prefix"]
        t_first = self.store.create_task("Card hitting 401 mid-run", role="general", priority=5)
        t_second = self.store.create_task("Second card must not be claimed after 401", role="general", priority=4)
        revoke_py = self.root / "revoke_self.py"
        revoke_py.write_text(
            f"import sys; sys.path.insert(0, {str(REPO_DIR)!r})\n"
            f"from pathlib import Path\n"
            f"from board.tokens import revoke_token\n"
            f"revoke_token({w401_pref!r}, path=Path({str(self.tokens_path)!r}))\n",
            encoding="utf-8",
        )
        env_401 = self._worker_env(
            "w-401",
            w401_tok,
            WORKER_MAX_CARDS_PER_RUN="3",
            CUSTOM_AGENT_CMD=f'"{sys.executable}" "{revoke_py}" && "$BOARD_CLI" complete "$CARD_ID" --run-id "$RUN_ID"',
        )
        r_401 = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env_401, capture_output=True, text=True, check=False
        )
        self.assertEqual(r_401.returncode, 0, r_401.stderr)
        q_cache = Path(env_401["XDG_STATE_HOME"]) / "agent-board/logs/.quarantine_w-401.json"
        self.assertTrue(q_cache.is_file(), f"Expected local 401 quarantine cache at {q_cache}")
        q_data = json.loads(q_cache.read_text(encoding="utf-8"))
        self.assertEqual(q_data[t_first["id"]]["http_status"], 401)
        self.assertEqual(self.store.get_task_detail(t_second["id"])["task"]["status"], "ready")
        self.store.archive_task(t_second["id"], "owner", "cleanup", is_admin=True)
        self.store.archive_task(cli_card["id"], "owner", "cleanup", is_admin=True)

        # 4) Audit regressions:
        #    a) Inline `capabilities` on `/claim` works even for a workerless MCP/HTTP claim with no heartbeat row
        t_inline = self.store.create_task(
            "Inline capability card", role="general", priority=5, requires=["browser_session"]
        )
        st_in, in_cl = self._http(
            "POST",
            "/api/tasks/next",
            {"roles": ["general"], "worker_id": "ephemeral-mcp", "capabilities": ["browser_session"]},
            token=self.admin_tok,
        )
        self.assertEqual(st_in, 200, in_cl)
        self.assertIsNotNone(in_cl["task"])
        self.assertEqual(in_cl["task"]["id"], t_inline["id"])

        #    b) Upgrading a quarantined worker's existing token in-place to wildcard roles=['*'] auto-clears quarantine
        #       and scrubs stale `last_auth_mismatch` so Today no longer reports `worker_auth_mismatch`
        self.store.create_lane("ops-sec", display_name="Ops Sec")
        wq_rec = issue_token(
            ["general"], harness="custom", label="w-upg", bound_worker_id="w-upg", path=self.tokens_path
        )
        wq_tok, wq_pref = wq_rec["token"], wq_rec["record"]["prefix"]
        self.store.worker_heartbeat("w-upg", "h-upg", "custom", roles=["general"])
        t_ops = self.store.create_task("Ops sec task", role="ops-sec")
        self.store.quarantine_worker_card(
            t_ops["id"], "w-upg", http_status=403, reason="scope mismatch",
            token_roles=["general"], token_prefix=wq_pref, transition_if_holder=False,
        )
        self.assertIn("worker_auth_mismatch", [it["kind"] for it in self.store.today(visible=10)["top"]])
        update_token(wq_pref, roles="*", path=self.tokens_path)
        st_upg, upg_cl = self._http("POST", "/api/tasks/next", {"roles": ["*"], "worker_id": "w-upg"}, token=wq_tok)
        self.assertEqual(st_upg, 200, upg_cl)
        self.assertEqual(upg_cl["task"]["id"], t_ops["id"])
        self.assertEqual(self.store.get_worker("w-upg")["quarantined_count"], 0)
        self.assertNotIn("last_auth_mismatch", self.store.get_worker("w-upg")["meta"])
        self.assertNotIn("worker_auth_mismatch", [it["kind"] for it in self.store.today(visible=10)["top"]])

        #    c) Archiving a sticky `needs_input` card: headless worker cannot bypass via `unarchive(ready)` (403),
        #       while human `unarchive(ready)` clears `needs_input_locked=False` so it is claimable again!
        t_sticky = self.store.create_task("Sticky archive reopen test", role="general", priority=5)
        c_st = self.store.claim_next(["general"], harness="custom", worker_id="w-upg")
        assert c_st is not None
        self.store.block_task(t_sticky["id"], "w-upg", kind="needs_input", reason="Ask human", run_id=c_st["run_id"])
        self.store.archive_task(t_sticky["id"], "owner", "Temporarily shelved", is_admin=True)
        st_w_ua, _ = self._http("POST", f"/api/tasks/{t_sticky['id']}/unarchive", {"status": "ready"}, token=wq_tok)
        self.assertEqual(st_w_ua, 403)
        st_h_ua, _ = self._http("POST", f"/api/tasks/{t_sticky['id']}/unarchive", {"status": "ready"}, token=self.admin_tok)
        self.assertEqual(st_h_ua, 200)
        self.assertFalse(self.store.get_task_detail(t_sticky["id"])["task"]["needs_input_locked"])
        c_re = self.store.claim_next(["general"], harness="custom", worker_id="w-upg")
        self.assertIsNotNone(c_re)
        self.assertEqual(c_re["id"], t_sticky["id"])


if __name__ == "__main__":
    unittest.main()
