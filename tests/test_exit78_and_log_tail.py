"""Tests for Phase 1.8: exit code 78 auth check, needs_signin, defer_reason, log_tail & loud HTTP 403s.

Provenance: Assisted by Google Antigravity | Models: Gemini Neon (High) [design/plan],
Gemini Helium (High) [build/verify] | 2026-12-30T22:16:00Z | Ref: GBK-df56ba25
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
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
from board.tokens import issue_token  # noqa: E402


def _clean_auth_env(home: Path, fake_bin: Path, prompt_file: Path, run_log: Path) -> Dict[str, str]:
    drop_prefixes = (
        "ADAPTER_", "AGY_", "GROK_", "CLAUDE_", "CODEX_", "AIDER_", "OPENCODE_", "MUSE_",
        "CUSTOM_", "WORKER_", "AGENT_BOARD_", "CARD_", "EFFECTIVE_", "RUN_LOG",
        "GEMINI_", "GOOGLE_", "ANTHROPIC_", "OPENAI_", "XAI_", "OPENROUTER_", "DEEPSEEK_",
        "AZURE_", "GROQ_", "OLLAMA_", "HOME", "XDG_",
    )
    env = {k: v for k, v in os.environ.items() if not any(k.startswith(p) for p in drop_prefixes)}
    env.update(
        HOME=str(home),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_DATA_HOME=str(home / ".local/share"),
        XDG_STATE_HOME=str(home / ".local/state"),
        PATH=f"{fake_bin}:/usr/bin:/bin",
        PROMPT_FILE=str(prompt_file),
        CARD_ID="t_auth_test",
        RUN_LOG=str(run_log),
        CLAUDE_AUTH_STATUS_PROBE="0",
    )
    return env


def _write_stub(bin_dir: Path, name: str, body: str) -> Path:
    p = bin_dir / name
    p.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    p.chmod(0o755)
    return p


class TestExit78AndLogTail(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)
        self.admin_tok = issue_token(["*"], harness="web-ui", label="admin", admin=True, path=self.tokens_path)["token"]
        self.w1_tok = issue_token(["general"], harness="custom", label="w1", admin=False, bound_worker_id="w1", path=self.tokens_path)["token"]
        self.w2_tok = issue_token(["general"], harness="custom", label="w2", admin=False, bound_worker_id="w2", path=self.tokens_path)["token"]
        self.adv_tok = issue_token(["*"], harness="advisor", label="adv", admin=False, advisor=True, path=self.tokens_path)["token"]
        self.srv = AgentBoardServer(("127.0.0.1", 0), self.store, self.tokens_path, local_admin=False)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def _http(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, token: str = "") -> tuple[int, Dict[str, Any]]:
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

    def _cli(self, *args: str, use_http: bool = False, token: str = "") -> subprocess.CompletedProcess[str]:
        env = {
            k: v for k, v in os.environ.items()
            if not k.startswith(("AGENT_BOARD_", "WORKER_", "BOARD_CLI"))
        }
        cmd = [str(REPO_DIR / "scripts/agent-board")]
        if use_http:
            cmd += ["--url", self.base, "--token", token or self.admin_tok, "--json", *args]
        else:
            cmd += ["--db", str(self.db_path), "--json", *args]
        return subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)

    def _mcp(self, token: str, tool: str, arguments: Dict[str, Any]) -> tuple[bool, Dict[str, Any]]:
        ident = {"prefix": "abt_mcp", "label": "w-mcp-new", "harness": "custom", "roles": ["general"], "admin": False, "bound_worker_id": "w-mcp-new"}
        msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
        resp = handle_mcp_jsonrpc(msg, ident, self.store)
        res = (resp or {}).get("result") or {}
        txt = (res.get("content") or [{}])[0].get("text", "{}")
        try:
            payload = json.loads(txt)
        except ValueError:
            payload = {"raw": txt}
        return bool(res.get("isError")), payload

    def test_all_eight_adapters_auth_check_and_no_transcript_grepping(self) -> None:
        home = self.root / "ahome"
        fake_bin = self.root / "abin"
        home.mkdir()
        fake_bin.mkdir()
        prompt = self.root / "prompt.txt"
        prompt.write_text("Please sign in to verify 401 prompt text", encoding="utf-8")
        run_log = self.root / "run.log"

        unauth_cases = [
            ("agy", "agy-headless", {}),
            ("claude", "claude", {}),
            ("codex", "codex", {}),
            ("grok", "grok", {}),
            ("aider", "aider", {}),
            ("opencode", "opencode", {}),
            ("muse", "muse", {}),
        ]
        for adapter, bin_name, extra in unauth_cases:
            with self.subTest(unauth=adapter):
                _write_stub(fake_bin, bin_name, "echo SHOULD_NOT_RUN; exit 0")
                env = _clean_auth_env(home, fake_bin, prompt, run_log)
                env.update(extra)
                r_chk = subprocess.run(["bash", str(REPO_DIR / "adapters" / f"{adapter}.sh"), "--auth-check"], env=env, capture_output=True, text=True, check=False)
                self.assertEqual(r_chk.returncode, 78, f"{adapter} --auth-check stderr={r_chk.stderr}")
                r_run = subprocess.run(["bash", str(REPO_DIR / "adapters" / f"{adapter}.sh")], env=env, capture_output=True, text=True, check=False)
                self.assertEqual(r_run.returncode, 78, f"{adapter} preflight stderr={r_run.stderr}")
                self.assertNotIn("SHOULD_NOT_RUN", r_run.stdout)

        # custom adapter honors CUSTOM_AUTH_CHECK_CMD when set and defaults to 0 when unset
        env_c = _clean_auth_env(home, fake_bin, prompt, run_log)
        rc_ok = subprocess.run(["bash", str(REPO_DIR / "adapters/custom.sh"), "--auth-check"], env=env_c, capture_output=True, text=True, check=False)
        self.assertEqual(rc_ok.returncode, 0)
        rc_fail = subprocess.run(
            ["bash", str(REPO_DIR / "adapters/custom.sh"), "--auth-check"],
            env=dict(env_c, CUSTOM_AUTH_CHECK_CMD="exit 1"), capture_output=True, text=True, check=False,
        )
        self.assertEqual(rc_fail.returncode, 78)

        # Passing creds return 0 for all adapters
        cred_cases = [
            ("agy", {"GEMINI_API_KEY": "test-key"}),
            ("claude", {"ANTHROPIC_API_KEY": "test-key"}),
            ("codex", {"OPENAI_API_KEY": "test-key"}),
            ("grok", {"XAI_API_KEY": "test-key"}),
            ("aider", {"OPENAI_API_KEY": "test-key"}),
            ("opencode", {"ANTHROPIC_API_KEY": "test-key"}),
            ("muse", {"MUSE_CMD": "true"}),
        ]
        for adapter, extra in cred_cases:
            with self.subTest(authed=adapter):
                env = dict(_clean_auth_env(home, fake_bin, prompt, run_log), **extra)
                r = subprocess.run(["bash", str(REPO_DIR / "adapters" / f"{adapter}.sh"), "--auth-check"], env=env, capture_output=True, text=True, check=False)
                self.assertEqual(r.returncode, 0, f"{adapter}: {r.stderr}")

        # claude auth status --json probe distinguishes loggedIn=false vs true
        _write_stub(fake_bin, "claude", 'echo \'{"loggedIn": false}\'')
        env_cl = dict(_clean_auth_env(home, fake_bin, prompt, run_log), CLAUDE_AUTH_STATUS_PROBE="1")
        self.assertEqual(
            subprocess.run(["bash", str(REPO_DIR / "adapters/claude.sh"), "--auth-check"], env=env_cl, capture_output=True, text=True, check=False).returncode,
            78,
        )
        _write_stub(fake_bin, "claude", 'echo \'{"loggedIn": true}\'')
        self.assertEqual(
            subprocess.run(["bash", str(REPO_DIR / "adapters/claude.sh"), "--auth-check"], env=env_cl, capture_output=True, text=True, check=False).returncode,
            0,
        )

        # Proof of NO transcript grepping: stub exits 1 printing sign-in/401 text -> adapter returns 1, NOT 78
        calls_file = self.root / "agy_calls.txt"
        _write_stub(
            fake_bin, "agy-headless",
            f'echo call >> "{calls_file}"\nif [[ "${{EXIT_78:-0}}" == "1" ]]; then exit 78; fi\necho "Please sign in — HTTP 401 unauthorized" >&2\nexit 1',
        )
        env_agy = dict(_clean_auth_env(home, fake_bin, prompt, run_log), GEMINI_API_KEY="ok", AGY_SERVER_MODE="isolated")
        r_no_grep = subprocess.run(["bash", str(REPO_DIR / "adapters/agy.sh")], env=env_agy, capture_output=True, text=True, check=False)
        self.assertEqual(r_no_grep.returncode, 1)

        # Explicit exit 78 from agy-headless returns 78 immediately without retrying flags
        calls_file.write_text("", encoding="utf-8")
        r_78 = subprocess.run(["bash", str(REPO_DIR / "adapters/agy.sh")], env=dict(env_agy, EXIT_78="1"), capture_output=True, text=True, check=False)
        self.assertEqual(r_78.returncode, 78)
        self.assertEqual(len(calls_file.read_text(encoding="utf-8").splitlines()), 1)

    def test_exit78_sets_needs_signin_separate_from_bench_and_blocks_claims(self) -> None:
        now = int(time.time())
        future_bench = now + 3600
        self.store.worker_heartbeat("w1", "host1", "custom", roles=["general"])
        with self.store._connect() as conn:
            conn.execute("UPDATE workers SET bench_until=?, bench_count=2 WHERE id='w1'", (future_bench,))
            conn.commit()

        # Store block with exit_code=78 sets failure_class='auth_required' & auth_state='needs_signin'
        t1 = self.store.create_task("Card 1", role="general", priority=3)
        # Clear bench briefly to claim
        with self.store._connect() as conn:
            conn.execute("UPDATE workers SET bench_until=NULL WHERE id='w1'")
            conn.commit()
        c1 = self.store.claim_next(["general"], harness="custom", worker_id="w1")
        assert c1 is not None
        with self.store._connect() as conn:
            conn.execute("UPDATE workers SET bench_until=?, bench_count=2 WHERE id='w1'", (future_bench,))
            conn.commit()

        blk = self.store.block_task(t1["id"], "w1", kind="transient", reason="Sign-in required", run_id=c1["run_id"], worker_id="w1", exit_code=78)
        self.assertEqual(blk["failure_class"], "auth_required")
        self.assertEqual(blk["worker_auth_state"], "needs_signin")
        w1 = self.store.get_worker("w1")
        assert w1 is not None
        self.assertEqual(w1["auth_state"], "needs_signin")
        self.assertEqual(w1["bench_until"], future_bench)
        self.assertEqual(w1["bench_count"], 2)

        # Timed bench expiry NEVER clears needs_signin
        with self.store._connect() as conn:
            conn.execute("UPDATE workers SET bench_until=? WHERE id='w1'", (now - 10,))
            conn.commit()
        w1_hb = self.store.worker_heartbeat("w1", "host1", "custom", roles=["general"])
        self.assertEqual(w1_hb["auth_state"], "needs_signin")

        # claim_next refuses regular, direct-assigned, manual, and review claims
        t_dir = self.store.create_task("Direct pinned", role="general", assigned_worker="w1", priority=5)
        t_rev = self.store.create_task("Pair review", role="general", tier="pair", priority=4)
        c_b = self.store.claim_next(["general"], harness="custom", worker_id="builder-other")
        assert c_b is not None and c_b["id"] == t_rev["id"]
        self.store.handoff_task(t_rev["id"], "builder-other", "custom", "obs", "conc", run_id=c_b["run_id"], worker_id="builder-other")
        self.assertIsNone(self.store.claim_next(["general"], harness="custom", worker_id="w1", include_reviews=True, manual=True))
        self.assertEqual(self.store.get_task_detail(t_dir["id"])["task"]["status"], "ready")

        # Unblock/requeue clears failure_class
        self.store.unblock_or_requeue(t1["id"], "admin")
        self.assertIsNone(self.store.get_task_detail(t1["id"])["task"]["failure_class"])

        # Clearing auth_state via admin recheck NEVER clears bench_until/bench_count
        with self.store._connect() as conn:
            conn.execute("UPDATE workers SET bench_until=?, bench_count=3 WHERE id='w1'", (future_bench,))
            conn.commit()
        st, rc_body = self._http("POST", "/api/workers/w1/recheck", {"auth_ok": True}, token=self.admin_tok)
        self.assertEqual(st, 200, rc_body)
        self.assertEqual(rc_body["worker"]["auth_state"], "ok")
        self.assertEqual(rc_body["worker"]["bench_until"], future_bench)
        self.assertEqual(rc_body["worker"]["bench_count"], 3)

        # HTTP, CLI, and MCP block with failure_class/exit_code=78 work end-to-end
        with self.store._connect() as conn:
            conn.execute("UPDATE workers SET bench_until=NULL, auth_state='ok' WHERE id='w1'")
            conn.commit()
        c_http = self.store.claim_next(["general"], harness="custom", worker_id="w1")
        assert c_http is not None
        st_b, b_res = self._http("POST", f"/api/tasks/{c_http['id']}/block", {"kind": "transient", "reason": "Need login", "run_id": c_http["run_id"], "exit_code": 78}, token=self.w1_tok)
        self.assertEqual(st_b, 200, b_res)
        self.assertEqual(b_res["failure_class"], "auth_required")
        self.assertEqual(self.store.get_worker("w1")["auth_state"], "needs_signin")

        # MCP board_block with failure_class='auth_required' on an unregistered worker inserts minimal needs_signin row
        t_m = self.store.create_task("MCP auth card", role="general", assigned_worker="w-mcp-new")
        c_m = self.store.claim_next(["general"], harness="custom", worker_id="w-mcp-new")
        assert c_m is not None and c_m["id"] == t_m["id"]
        is_err, m_out = self._mcp(self.w1_tok, "board_block", {"task_id": t_m["id"], "kind": "transient", "reason": "Auth gone", "run_id": c_m["run_id"], "failure_class": "auth_required"})
        self.assertFalse(is_err, m_out)
        self.assertEqual(self.store.get_worker("w-mcp-new")["auth_state"], "needs_signin")
        self.assertIsNone(self.store.claim_next(["general"], harness="custom", worker_id="w-mcp-new"))

    def test_recheck_endpoint_auth_and_15m_throttle(self) -> None:
        self.store.worker_heartbeat("w1", "host1", "custom", roles=["general"], auth_state="needs_signin")
        # Spoofing internal _auth_* meta keys is stripped
        self.store.worker_heartbeat("w1", "host1", "custom", roles=["general"], meta={"_auth_last_recheck_at": 1, "_auth_recheck_requested_at": 9999999999})
        w1 = self.store.get_worker("w1")
        self.assertNotIn("_auth_last_recheck_at", w1["meta"])
        self.assertGreater(w1["auth_recheck_retry_after_sec"], 0)
        self.assertFalse(w1["auth_recheck_requested"])

        # Worker heartbeat with auth_state='ok' inside 15m window stays needs_signin
        hb = self.store.worker_heartbeat("w1", "host1", "custom", roles=["general"], auth_state="ok")
        self.assertEqual(hb["auth_state"], "needs_signin")

        # Worker POST /recheck inside 15m returns 429
        st_429, body_429 = self._http("POST", "/api/workers/w1/recheck", {"auth_ok": True}, token=self.w1_tok)
        self.assertEqual(st_429, 429, body_429)

        # Cross-worker, advisor, and request_only non-admin rejected with 403; unknown worker 404
        self.assertEqual(self._http("POST", "/api/workers/w1/recheck", {}, token=self.w2_tok)[0], 403)
        self.assertEqual(self._http("POST", "/api/workers/w1/recheck", {}, token=self.adv_tok)[0], 403)
        self.assertEqual(self._http("POST", "/api/workers/w1/recheck", {"request_only": True}, token=self.w1_tok)[0], 403)
        self.assertEqual(self._http("POST", "/api/workers/nonexistent/recheck", {}, token=self.admin_tok)[0], 404)

        # Admin request_only=True allows immediate worker recheck before 15m
        st_req, req_body = self._http("POST", "/api/workers/w1/recheck", {"request_only": True}, token=self.admin_tok)
        self.assertEqual(st_req, 200, req_body)
        self.assertTrue(req_body["recheck_requested"])
        self.assertTrue(req_body["worker"]["auth_recheck_requested"])
        st_ok, ok_body = self._http("POST", "/api/workers/w1/recheck", {"auth_ok": True}, token=self.w1_tok)
        self.assertEqual(st_ok, 200, ok_body)
        self.assertEqual(ok_body["worker"]["auth_state"], "ok")

        # After 15m elapses, worker can self-clear via recheck without admin request_only
        self.store.worker_heartbeat("w1", "host1", "custom", roles=["general"], auth_state="needs_signin")
        past = int(time.time()) - 905
        with self.store._connect() as conn:
            row = conn.execute("SELECT meta_json FROM workers WHERE id='w1'").fetchone()
            meta = json.loads(row["meta_json"] or "{}")
            meta["_auth_last_recheck_at"] = past
            conn.execute("UPDATE workers SET meta_json=? WHERE id='w1'", (json.dumps(meta),))
            conn.commit()
        res_cli = self._cli("worker-recheck", "w1", "--auth-ok", use_http=True, token=self.w1_tok)
        self.assertEqual(res_cli.returncode, 0, res_cli.stderr)
        self.assertEqual(self.store.get_worker("w1")["auth_state"], "ok")

    def test_worker_e2e_preclaim_throttle_recheck_midrun78_defer_and_403_logging(self) -> None:
        home = self.root / "whome"
        logs = self.root / "logs"
        cfg = self.root / "none.json"
        home.mkdir()
        logs.mkdir()
        t_card = self.store.create_task("Preclaim card", role="general", priority=3)
        t_card2 = self.store.create_task("Second card for drain stop", role="general", priority=2)

        def _base_env(**extra: str) -> Dict[str, str]:
            env = {k: v for k, v in os.environ.items() if not k.startswith(("AGENT_BOARD_", "WORKER_", "CUSTOM_", "AVMC_", "ADAPTER_"))}
            env.update(
                HOME=str(home),
                XDG_CONFIG_HOME=str(self.root / "cfg"),
                XDG_RUNTIME_DIR=str(self.root),
                AGENT_BOARD_CONFIG=str(cfg),
                AGENT_BOARD_LOG_DIR=str(logs),
                AGENT_BOARD_URL=self.base,
                AGENT_BOARD_TOKEN=self.w1_tok,
                WORKER_ID="w1",
                WORKER_HARNESS="custom",
                WORKER_ROLES="general",
                WORKER_MAX_CARDS_PER_RUN="2",
                MIN_MEM_MB="1",
                AVMC_STATUS_URL="off",
                CUSTOM_AGENT_CMD='"$BOARD_CLI" complete "$CARD_ID" --run-id "$RUN_ID" --evidence "ok"',
            )
            env.update(extra)
            return env

        # 1. Pre-claim auth check fails -> exit 78 -> needs_signin, card NOT claimed
        env_fail = _base_env(CUSTOM_AUTH_CHECK_CMD="exit 1")
        r1 = subprocess.run(["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env_fail, capture_output=True, text=True, check=False)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(self.store.get_task_detail(t_card["id"])["task"]["status"], "ready")
        self.assertEqual(self.store.get_worker("w1")["auth_state"], "needs_signin")

        # 2. Second tick with creds restored is throttled (15m) -> still needs_signin, card still ready
        r2 = subprocess.run(["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=_base_env(CUSTOM_AUTH_CHECK_CMD="exit 0"), capture_output=True, text=True, check=False)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn("throttled", r2.stdout.lower())
        self.assertEqual(self.store.get_task_detail(t_card["id"])["task"]["status"], "ready")

        # 3. Admin request_only=True unblocks immediate recheck -> clears needs_signin and completes card
        self._http("POST", "/api/workers/w1/recheck", {"request_only": True}, token=self.admin_tok)
        r3 = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/agent-worker.sh")],
            env=_base_env(CUSTOM_AUTH_CHECK_CMD="exit 0", WORKER_MAX_CARDS_PER_RUN="1"),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertEqual(self.store.get_worker("w1")["auth_state"], "ok")
        self.assertEqual(self.store.get_task_detail(t_card["id"])["task"]["status"], "done")

        # 4. Mid-run exit 78 with >20 lines & secret & query URL -> single-sentence block_reason, redacted log_tail in runs.notes, drain stops
        t_mid = self.store.create_task("Midrun 78 card", role="general", priority=4)
        noisy_cmd = (
            'for i in $(seq 1 25); do echo "line-$i https://example.com/item?secret=qs$i#frag"; done; '
            'echo "Authorization: Bearer tok_mid_999"; '
            'echo "abt_midsecret123456"; '
            'exit 78'
        )
        r4 = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/agent-worker.sh")],
            env=_base_env(CUSTOM_AGENT_CMD=noisy_cmd, WORKER_MAX_CARDS_PER_RUN="2"),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(r4.returncode, 0, r4.stderr)
        det_mid = self.store.get_task_detail(t_mid["id"])
        self.assertEqual(det_mid["task"]["status"], "blocked")
        self.assertEqual(det_mid["task"]["failure_class"], "auth_required")
        self.assertNotIn("\n", det_mid["task"]["block_reason"])
        self.assertNotIn("line-25", det_mid["task"]["block_reason"])
        notes = det_mid["runs"][0]["notes"]
        self.assertNotIn("secret=qs25", notes)
        self.assertIn("#frag", notes)
        self.assertNotIn("tok_mid_999", notes)
        self.assertNotIn("abt_midsecret123456", notes)
        self.assertIn("[REDACTED]", notes)
        self.assertLessEqual(len(notes.splitlines()), 25)
        self.assertEqual(self.store.get_worker("w1")["auth_state"], "needs_signin")
        self.assertEqual(self.store.get_task_detail(t_card2["id"])["task"]["status"], "ready")

        # 5. Low-mem defer reports defer_reason='low_mem'
        r_mem = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/agent-worker.sh")],
            env=_base_env(MIN_MEM_MB="9999999"),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_mem.returncode, 0, r_mem.stderr)
        self.assertEqual(self.store.get_worker("w1")["defer_reason"], "low_mem")

        # 6. Loud HTTP 403 logging when worker token tries unauthorized lane
        self._http("POST", "/api/workers/w1/recheck", {"auth_ok": True}, token=self.admin_tok)
        r_403 = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/agent-worker.sh")],
            env=_base_env(WORKER_ROLES="admin-only-lane", CUSTOM_AUTH_CHECK_CMD="exit 0"),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_403.returncode, 0, r_403.stderr)
        self.assertIn("HTTP 403", r_403.stderr)

    def test_lint_budget_ceilings_phase18(self) -> None:
        ceilings = {
            "board/migrations.py": 499,
            "board/server.py": 1500,
            "board/mcp.py": 960,
            "board/store.py": 1800,
            "board/cli.py": 1900,
            "board/workers_store.py": 600,
            "board/worker_auth.py": 400,
            "scripts/agent-worker.sh": 600,
            "scripts/worker-auth-telemetry.sh": 350,
            "scripts/adapter-auth.sh": 350,
        }
        for rel, cap in ceilings.items():
            cnt = len((REPO_DIR / rel).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(cnt, cap, f"{rel} has {cnt} lines (limit {cap})")
        for ad in sorted((REPO_DIR / "adapters").glob("*.sh")):
            cnt = len(ad.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(cnt, 120, f"{ad.name} has {cnt} lines (limit 120)")


if __name__ == "__main__":
    unittest.main()
