"""Integration tests for v0.10.0 swarms, model/thinking tiers, security persistence, audit log, worktrees, and Grok adapter."""

from __future__ import annotations

import json
import os
import re
import sqlite3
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

from board.discovery import EnrollmentManager  # noqa: E402
from board.mcp import handle_mcp_jsonrpc  # noqa: E402
from board.security import SlidingRateLimiter, list_audit_events, record_audit_event  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardError, BoardStore  # noqa: E402
from board.swarms import resolve_tier_and_thinking  # noqa: E402
from board.tokens import issue_token  # noqa: E402

_RAW_TOKEN_RE = re.compile(r"ab[tior]_[A-Za-z0-9_-]{9,}")
_RAW_JOIN_CODE_RE = re.compile(r"JOIN-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}", re.IGNORECASE)


def _http_json(
    url: str, *, method: str = "GET", token: str = "", body: Optional[Dict[str, Any]] = None
) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=10) as resp:
            raw = resp.read().decode("utf-8")
            return int(resp.status), (json.loads(raw) if raw else {}), {k.lower(): v for k, v in resp.headers.items()}
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        hdrs = {k.lower(): v for k, v in exc.headers.items()} if exc.headers else {}
        try:
            payload = json.loads(raw) if raw else {}
        except ValueError:
            payload = {"raw": raw}
        return int(exc.code), payload, hdrs


class TestV010SwarmsSecurityWorktree(unittest.TestCase):
    def _start_server(self, store: BoardStore, tokens_path: Path) -> Tuple[AgentBoardServer, threading.Thread, str]:
        srv = AgentBoardServer(("127.0.0.1", 0), store, tokens_path, local_admin=False, scheduler_interval_sec=0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, t, f"http://127.0.0.1:{srv.server_address[1]}"

    def _stop_server(self, srv: AgentBoardServer) -> None:
        srv.shutdown()
        srv.server_close()

    def _init_git_repo(self, repo_dir: Path) -> None:
        repo_dir.mkdir(parents=True, exist_ok=True)
        git_env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE")}
        git_env["GIT_CONFIG_NOSYSTEM"] = "1"
        for args in (["init"], ["config", "user.name", "CI Worker"], ["config", "user.email", "ci-worker@example.com"]):
            res = subprocess.run(["git", *args], cwd=repo_dir, env=git_env, capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, f"git {args} failed: {res.stderr}")
        (repo_dir / "README.md").write_text("# Test repo\n", encoding="utf-8")
        for args in (["add", "README.md"], ["commit", "-m", "Initial commit"]):
            res = subprocess.run(["git", *args], cwd=repo_dir, env=git_env, capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, f"git {args} failed: {res.stderr}")

    def test_model_tier_thinking_resolution_and_swarm_dag(self) -> None:
        # 1. Verify resolve_tier_and_thinking matrix for 'auto' and explicit overrides.
        for prio, trust, kind, expected in (
            (0, "notify", "build", ("fast", "low")),
            (1, "notify", "build", ("fast", "low")),
            (2, "notify", "build", ("standard", "medium")),
            (3, "notify", "build", ("standard", "medium")),
            (4, "notify", "build", ("deep", "high")),
            (1, "pair", "build", ("deep", "medium")),
            (1, "gate", "build", ("deep", "high")),
            (1, "notify", "review", ("deep", "high")),
        ):
            self.assertEqual(
                resolve_tier_and_thinking("auto", "auto", priority=prio, trust_tier=trust, claim_kind=kind),
                expected,
                f"prio={prio} trust={trust} kind={kind}",
            )
        self.assertEqual(resolve_tier_and_thinking("fast", "high", priority=4, trust_tier="gate", claim_kind="review"), ("fast", "high"))
        self.assertEqual(resolve_tier_and_thinking("standard", "low", priority=0, claim_kind="review"), ("standard", "low"))
        self.assertEqual(resolve_tier_and_thinking("deep", "auto", priority=1), ("deep", "low"))
        self.assertEqual(resolve_tier_and_thinking("auto", "high", priority=1), ("fast", "high"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = BoardStore(root / "board.db")
            store.create_lane("goals", display_name="Goals", description="Parent goal cards.")
            tokens_path = root / "tokens.json"
            admin_tok = issue_token(["*"], harness="cli", label="admin", admin=True, path=tokens_path)["token"]
            srv, _, base = self._start_server(store, tokens_path)
            try:
                # 2. HTTP POST /api/swarms: parent in 'goals', subtasks + synthesis in 'general'.
                st, payload, _ = _http_json(
                    f"{base}/api/swarms",
                    method="POST",
                    token=admin_tok,
                    body={
                        "title": "HTTP Swarm Goal",
                        "role": "goals",
                        "priority": 3,
                        "subtasks": [
                            {"title": "Step 0 scan", "role": "general", "model_tier": "fast", "thinking_level": "low", "priority": 3},
                            {"title": "Step 1 docs", "role": "general", "model_tier": "standard", "thinking_level": "medium", "priority": 3},
                            {"title": "Step 2 impl", "role": "general", "model_tier": "auto", "thinking_level": "auto", "priority": 2, "depends_on_indices": [0]},
                        ],
                        "synthesis": {"title": "Synthesize HTTP swarm", "role": "general", "model_tier": "deep", "thinking_level": "high"},
                    },
                )
                self.assertEqual(st, 201, payload)
                parent_id = payload["parent_id"]
                c0, c1, c2 = payload["children"]
                synth = payload["synthesis"]
                self.assertEqual((c0["effective_model_tier"], c0["effective_thinking_level"]), ("fast", "low"))
                self.assertEqual((c1["effective_model_tier"], c2["effective_model_tier"]), ("standard", "standard"))
                self.assertEqual((synth["effective_model_tier"], synth["effective_thinking_level"]), ("deep", "high"))
                self.assertEqual(c2["depends_on"], [c0["id"]])
                self.assertCountEqual(synth["depends_on"], [c0["id"], c1["id"], c2["id"]])

                # Only c0 and c1 are claimable; c2 and synthesis wait on dependencies.
                first_two = [store.claim_next(["general"], "custom", worker_id="w-a"), store.claim_next(["general"], "custom", worker_id="w-b")]
                self.assertEqual({c["id"] for c in first_two if c}, {c0["id"], c1["id"]})
                self.assertIsNone(store.claim_next(["general"], "custom", worker_id="w-c"))

                store.handoff_task(c0["id"], author="w-a", harness="custom", observation="Scanned A/B.", conclusion="Module A ready.", artifacts="report.md")
                store.complete_task(c0["id"], author="w-a", evidence="Step 0 done")
                mid = store.get_task_detail(parent_id)
                self.assertEqual((mid["task"]["subtasks_summary"]["total"], mid["task"]["subtasks_summary"]["done"], mid["task"]["subtasks_summary"]["running"]), (4, 1, 1))
                self.assertEqual(len(mid["subtasks"]), 4)

                # c2 unlocks with upstream_handoffs from c0; synthesis remains blocked.
                claimed_c2 = store.claim_next(["general"], "custom", worker_id="w-c")
                self.assertIsNotNone(claimed_c2)
                self.assertEqual(claimed_c2["id"], c2["id"])
                self.assertEqual(claimed_c2["upstream_handoffs"][0]["task_id"], c0["id"])
                self.assertIn("Module A ready", claimed_c2["upstream_handoffs"][0]["conclusion"])
                self.assertIsNone(store.claim_next(["general"], "custom", worker_id="w-d"))

                store.complete_task(c1["id"], author="w-b", evidence="Step 1 done")
                self.assertIsNone(store.claim_next(["general"], "custom", worker_id="w-d"))
                store.complete_task(c2["id"], author="w-c", evidence="Step 2 done")

                claimed_synth = store.claim_next(["general"], "custom", worker_id="w-synth")
                self.assertIsNotNone(claimed_synth)
                self.assertEqual(claimed_synth["id"], synth["id"])
                self.assertEqual((claimed_synth["effective_model_tier"], claimed_synth["effective_thinking_level"]), ("deep", "high"))
                self.assertTrue(any(h["task_id"] == c0["id"] for h in claimed_synth["upstream_handoffs"]))
                store.complete_task(synth["id"], author="w-synth", evidence="Synthesized")
                done = store.get_task_detail(parent_id)
                self.assertEqual(done["task"]["subtasks_summary"], {"total": 4, "done": 4, "running": 0, "blocked": 0})
                self.assertEqual(len(done["subtasks"]), 4)

                # 3. Same DAG shape via MCP board_swarm tool call.
                mcp_ident = {"prefix": "mcp01", "roles": ["*"], "role": "general", "harness": "mcp", "admin": True, "label": "mcp-coord"}
                mcp_resp = handle_mcp_jsonrpc(
                    {
                        "jsonrpc": "2.0",
                        "id": 42,
                        "method": "tools/call",
                        "params": {
                            "name": "board_swarm",
                            "arguments": {
                                "title": "MCP Swarm Goal",
                                "role": "goals",
                                "priority": 3,
                                "subtasks": [
                                    {"title": "MCP 0", "role": "general", "model_tier": "fast", "priority": 3},
                                    {"title": "MCP 1", "role": "general", "model_tier": "standard", "priority": 3},
                                    {"title": "MCP 2", "role": "general", "model_tier": "fast", "priority": 2, "depends_on_indices": [0]},
                                ],
                                "synthesis": {"title": "MCP Synthesis", "role": "general", "model_tier": "deep", "thinking_level": "high"},
                            },
                        },
                    },
                    mcp_ident,
                    store,
                )
                self.assertIsNotNone(mcp_resp)
                self.assertFalse(mcp_resp["result"]["isError"], mcp_resp)
                mcp_data = json.loads(mcp_resp["result"]["content"][0]["text"])
                m0, m1, m2 = mcp_data["children"]
                self.assertEqual(m2["depends_on"], [m0["id"]])
                self.assertEqual((mcp_data["synthesis"]["effective_model_tier"], mcp_data["synthesis"]["effective_thinking_level"]), ("deep", "high"))
                self.assertEqual(len(store.get_task_detail(mcp_data["parent_id"])["subtasks"]), 4)
                mcp_claimed = [store.claim_next(["general"], "custom", worker_id="mw-1"), store.claim_next(["general"], "custom", worker_id="mw-2")]
                self.assertEqual({c["id"] for c in mcp_claimed if c}, {m0["id"], m1["id"]})
                self.assertIsNone(store.claim_next(["general"], "custom", worker_id="mw-3"))

                # 4. Validation errors return HTTP 400.
                for body in (
                    {"title": "Bad tier", "subtasks": [{"title": "x", "model_tier": "ultra"}]},
                    {"title": "Bad thinking", "subtasks": [{"title": "x", "thinking_level": "extreme"}]},
                    {"title": "Forward dep", "subtasks": [{"title": "a", "depends_on_indices": [1]}, {"title": "b"}]},
                    {"title": "Too many", "subtasks": [{"title": f"s{i}"} for i in range(17)]},
                ):
                    bad_st, bad_res, _ = _http_json(f"{base}/api/swarms", method="POST", token=admin_tok, body=body)
                    self.assertEqual(bad_st, 400, f"Expected 400 for {body['title']}, got {bad_st}: {bad_res}")
            finally:
                self._stop_server(srv)

    def test_sqlite_join_codes_pending_enrollment_rate_limit_and_audit_log(self) -> None:
        limiter = SlidingRateLimiter()
        self.assertEqual(limiter.check("enroll", "127.0.0.1", limit=2, window_sec=60), (True, 0))
        self.assertEqual(limiter.check("enroll", "127.0.0.1", limit=2, window_sec=60), (True, 0))
        allowed, retry_after = limiter.check("enroll", "127.0.0.1", limit=2, window_sec=60)
        self.assertFalse(allowed)
        self.assertGreaterEqual(retry_after, 1)
        self.assertEqual(limiter.check("enroll", "127.0.0.2", limit=2, window_sec=60), (True, 0))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "board.db"
            store = BoardStore(db_path)
            tokens_path = root / "tokens.json"

            # Create join code & pending enrollment request, then simulate restart.
            mgr1 = EnrollmentManager(store=store)
            jc = mgr1.create_join_code(roles=["general"], harness="custom", label="restart-worker", created_by="admin")
            raw_join_code = jc["code"]
            req = mgr1.create_request(worker_id="pending-worker-1", hostname="host-alpha", harness="custom", requested_roles=["general"], client_ip="127.0.0.1")
            req_id, claim_secret = req["request_id"], req["claim_secret"]
            del mgr1

            mgr2 = EnrollmentManager(store=store)
            self.assertTrue(any(p["request_id"] == req_id for p in mgr2.list_pending()))
            self.assertEqual(mgr2.poll_request(req_id, claim_secret)["status"], "pending")

            redeemed = mgr2.redeem_join_code(raw_join_code, worker_id="restart-worker", hostname="host-beta", harness="custom", client_ip="127.0.0.1", tokens_path=tokens_path, store=store)
            self.assertEqual(redeemed["status"], "approved")
            minted_token = redeemed["token"]
            with self.assertRaises(BoardError) as ctx:
                mgr2.redeem_join_code(raw_join_code, worker_id="restart-worker-dup", harness="custom", tokens_path=tokens_path, store=store)
            self.assertEqual(ctx.exception.status_code, 403)

            synthetic_tok = "abt_" + ("z" * 24)
            record_audit_event(store, action="token.check", actor=synthetic_tok, target=raw_join_code, detail={"raw_tok": minted_token, "raw_code": raw_join_code})

            conn = sqlite3.connect(str(db_path))
            try:
                for table in ("worker_join_codes", "enrollment_requests", "credential_audit_log"):
                    for row in conn.execute(f"SELECT * FROM {table}").fetchall():
                        blob = " ".join("" if v is None else str(v) for v in row)
                        self.assertNotIn(raw_join_code, blob, f"Plaintext join code leaked in {table}")
                        self.assertNotIn(minted_token, blob, f"Raw minted token leaked in {table}")
                        self.assertNotIn(synthetic_tok, blob, f"Raw synthetic token leaked in {table}")
                        self.assertIsNone(_RAW_JOIN_CODE_RE.search(blob), f"Unredacted join code in {table}")
                        self.assertIsNone(_RAW_TOKEN_RE.search(blob), f"Unredacted token in {table}")
            finally:
                conn.close()

            admin_tok = issue_token(["*"], harness="cli", label="admin", admin=True, path=tokens_path)["token"]
            worker_tok = issue_token(["general"], harness="custom", label="worker", admin=False, path=tokens_path)["token"]
            srv, _, base = self._start_server(store, tokens_path)
            try:
                enroll_body = {"worker_id": "burst-worker", "hostname": "host-burst", "harness": "custom", "roles": ["general"]}
                for i in range(20):
                    st, _, _ = _http_json(f"{base}/api/workers/enroll", method="POST", body=enroll_body)
                    self.assertEqual(st, 201, f"Attempt {i + 1} should succeed")
                rl_st, rl_body, rl_hdrs = _http_json(f"{base}/api/workers/enroll", method="POST", body=enroll_body)
                self.assertEqual(rl_st, 429, rl_body)
                self.assertGreaterEqual(int(rl_hdrs["retry-after"]), 1)

                self.assertEqual(_http_json(f"{base}/api/audit", token=worker_tok)[0], 403)
                adm_st, adm_body, _ = _http_json(f"{base}/api/audit?limit=100", token=admin_tok)
                self.assertEqual(adm_st, 200)
                actions = {ev["action"] for ev in adm_body["events"]}
                for expected in ("join_code.created", "enroll.requested", "token.issued", "auth.rate_limited"):
                    self.assertIn(expected, actions)
                self.assertTrue(list_audit_events(store, limit=50, action="auth.rate_limited"))

                sw_st, sw_body, _ = _http_json(f"{base}/api/swarms", method="POST", token=admin_tok, body={"title": "Patch Parent", "subtasks": [{"title": "Child A"}]})
                self.assertEqual(sw_st, 201)
                pid, cid = sw_body["parent_id"], sw_body["children"][0]["id"]
                p_st, p_body, _ = _http_json(
                    f"{base}/api/tasks/{cid}",
                    method="PATCH",
                    token=admin_tok,
                    body={"model_tier": "deep", "thinking_level": "high", "branch_name": "ab/custom-branch", "parent_id": pid},
                )
                self.assertEqual(p_st, 200, p_body)
                self.assertEqual((p_body["task"]["model_tier"], p_body["task"]["thinking_level"], p_body["task"]["branch_name"], p_body["task"]["parent_id"]), ("deep", "high", "ab/custom-branch", pid))
                self.assertEqual(_http_json(f"{base}/api/tasks/{pid}", method="PATCH", token=admin_tok, body={"parent_id": pid})[0], 400)
                self.assertEqual(_http_json(f"{base}/api/tasks/{pid}", method="PATCH", token=admin_tok, body={"parent_id": cid})[0], 400)
            finally:
                self._stop_server(srv)

    def test_worker_git_worktree_isolation_and_grok_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo_dir = root / "sample-repo"
            self._init_git_repo(repo_dir)
            wt_root = repo_dir / ".worktrees"
            store = BoardStore(root / "board.db")
            tokens_path = root / "tokens.json"
            worker_tok = issue_token(["general"], harness="custom", label="wt-worker", admin=False, path=tokens_path)["token"]
            srv, _, base = self._start_server(store, tokens_path)
            try:
                base_env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE")}
                base_env.update({
                    "HOME": str(root / "home"),
                    "AGENT_BOARD_CONFIG": str(root / "missing-worker.json"),
                    "XDG_CONFIG_HOME": str(root / "cfg"),
                    "XDG_RUNTIME_DIR": str(root),
                    "AGENT_BOARD_URL": base,
                    "AGENT_BOARD_TOKEN": worker_tok,
                    "AGENT_BOARD_AUTO_ENROLL": "0",
                    "AVMC_STATUS_URL": "off",
                    "WORKER_ID": "wt-worker",
                    "WORKER_HARNESS": "custom",
                    "WORKER_ROLES": "general",
                    "WORKER_MAX_CARDS_PER_RUN": "1",
                    "MIN_MEM_MB": "1",
                    "TARGET_REPO_DIR": str(repo_dir),
                    "WORKER_WORKTREE_ROOT": str(wt_root),
                })

                # Card A: clean completion removes worktree and persists branch_name.
                card_a = store.create_task("Clean worktree card", role="general", priority=3)
                capture_file = root / "card_a_ctx.txt"
                env_a = dict(base_env, CUSTOM_AGENT_CMD=f'printf "%s\\n%s\\n" "$(pwd -P)" "$(git rev-parse --abbrev-ref HEAD)" > "{capture_file}"; "$BOARD_CLI" complete "$CARD_ID" --run-id "$RUN_ID" --evidence "clean ok"')
                r_a = subprocess.run(["bash", str(REPO_DIR / "scripts/agent-worker.sh"), "--worktree"], env=env_a, capture_output=True, text=True, check=False)
                self.assertEqual(r_a.returncode, 0, r_a.stderr)
                captured_pwd, captured_branch = capture_file.read_text(encoding="utf-8").splitlines()
                expected_wt_a = wt_root / f"wt-worker-{card_a['id']}"
                self.assertEqual(Path(captured_pwd).resolve(), expected_wt_a.resolve())
                self.assertEqual(captured_branch, f"ab/{card_a['id']}")
                self.assertFalse(expected_wt_a.exists(), "Clean worktree should be removed after exit")
                task_a = store.get_task_detail(card_a["id"])["task"]
                self.assertEqual((task_a["status"], task_a["branch_name"]), ("done", f"ab/{card_a['id']}"))

                # Card B: dirty file + exit 1 -> dead-man's switch blocks card & preserves worktree.
                card_b = store.create_task("Dirty worktree card", role="general", priority=3)
                env_b = dict(base_env, CUSTOM_AGENT_CMD='echo "wip data" > dirty.txt; exit 1')
                r_b = subprocess.run(["bash", str(REPO_DIR / "scripts/agent-worker.sh"), "--worktree"], env=env_b, capture_output=True, text=True, check=False)
                self.assertEqual(r_b.returncode, 0, r_b.stderr)
                expected_wt_b = wt_root / f"wt-worker-{card_b['id']}"
                self.assertTrue(expected_wt_b.is_dir(), "Dirty worktree must be preserved")
                self.assertEqual((expected_wt_b / "dirty.txt").read_text(encoding="utf-8").strip(), "wip data")
                task_b = store.get_task_detail(card_b["id"])["task"]
                self.assertEqual((task_b["status"], task_b["block_kind"], task_b["branch_name"]), ("blocked", "transient", f"ab/{card_b['id']}"))
            finally:
                self._stop_server(srv)

            # Stub grok and agy binaries to verify tiered --model, --effort, and --full-auto flags.
            fake_bin = root / "bin"
            fake_bin.mkdir()
            prompt_file, run_log = root / "prompt.txt", root / "adapter.log"
            prompt_file.write_text("Run checks", encoding="utf-8")
            grok_args, agy_args = root / "grok_args.txt", root / "agy_args.txt"
            for name, out_file in (("grok", grok_args), ("agy", agy_args)):
                stub = fake_bin / name
                stub.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "{out_file}"\n', encoding="utf-8")
                stub.chmod(0o755)

            strip_keys = (
                "GROK_MODEL", "GROK_MODEL_FAST", "GROK_MODEL_STANDARD", "GROK_MODEL_DEEP", "GROK_EFFORT",
                "GROK_SKIP_PERMISSIONS", "AGY_MODEL", "AGY_MODEL_FAST", "AGY_MODEL_STANDARD", "AGY_MODEL_DEEP",
                "AGY_EFFORT", "AGY_SKIP_PERMISSIONS", "EFFECTIVE_MODEL_TIER", "EFFECTIVE_THINKING_LEVEL", "CARD_THINKING_LEVEL",
            )
            ad_env = {k: v for k, v in os.environ.items() if k not in strip_keys}
            ad_env.update({
                "PATH": f"{fake_bin}:/usr/bin:/bin", "PROMPT_FILE": str(prompt_file), "CARD_ID": "t_ad1",
                "CARD_PRIORITY": "2", "CARD_TIER": "notify", "RUN_LOG": str(run_log),
                "EFFECTIVE_MODEL_TIER": "deep", "CARD_THINKING_LEVEL": "high",
                "ADAPTER_AUTH_CHECK": "0",
            })

            rg = subprocess.run(["bash", str(REPO_DIR / "adapters/grok.sh")], env=dict(ad_env, GROK_MODEL_DEEP="grok-deep-test", GROK_SKIP_PERMISSIONS="1"), capture_output=True, text=True, check=False)
            self.assertEqual(rg.returncode, 0, rg.stderr)
            g_argv = grok_args.read_text(encoding="utf-8").splitlines()
            for tok in ("--model", "grok-deep-test", "--effort", "high", "--full-auto"):
                self.assertIn(tok, g_argv)

            ra = subprocess.run(["bash", str(REPO_DIR / "adapters/agy.sh")], env=dict(ad_env, AGY_MODEL_DEEP="gemini-deep-test"), capture_output=True, text=True, check=False)
            self.assertEqual(ra.returncode, 0, ra.stderr)
            a_argv = agy_args.read_text(encoding="utf-8").splitlines()
            for tok in ("--model", "gemini-deep-test", "--effort", "high"):
                self.assertIn(tok, a_argv)

            # Local CLI test: agent-board swarm and agent-board edit using AGENT_BOARD_DB.
            cli_env = {k: v for k, v in os.environ.items() if k not in ("AGENT_BOARD_URL", "AGENT_BOARD_TOKEN")}
            cli_env["AGENT_BOARD_DB"] = str(root / "cli.db")
            cli_bin = str(REPO_DIR / "scripts/agent-board")

            r_sw = subprocess.run(
                [cli_bin, "swarm", "--title", "CLI Goal", "--subtask", "general:fast:Quick check", "--subtask", "general:deep:Deep review", "--synthesis-title", "Merge CLI notes", "--synthesis-role", "general"],
                env=cli_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_sw.returncode, 0, r_sw.stderr)
            sw_out = json.loads(r_sw.stdout)
            self.assertEqual((len(sw_out["children"]), sw_out["children"][0]["model_tier"], sw_out["children"][1]["model_tier"]), (2, "fast", "deep"))
            self.assertIsNotNone(sw_out["synthesis"])

            r_ed = subprocess.run(
                [cli_bin, "edit", sw_out["children"][0]["id"], "--model-tier", "standard", "--thinking", "medium", "--branch", "ab/cli-edited"],
                env=cli_env, capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_ed.returncode, 0, r_ed.stderr)
            ed_task = json.loads(r_ed.stdout)["task"]
            self.assertEqual((ed_task["model_tier"], ed_task["thinking_level"], ed_task["branch_name"]), ("standard", "medium", "ab/cli-edited"))


if __name__ == "__main__":
    unittest.main()
