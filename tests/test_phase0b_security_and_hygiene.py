#!/usr/bin/env python3
"""Tests for Phase 0b guardrails: stale sweep, run_id ownership, auth, adapters, git identity, backup drill."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from urllib import error as urlerror
from urllib import request as urlrequest

from board import backup as backup_mod
from board import cli
from board.mcp import _execute_mcp_tool
from board.server import AgentBoardServer
from board.store import BoardError, BoardStore
from board.tokens import (
    authorized_for_role,
    authorized_to_read,
    can_approve_role,
    issue_token,
    touch_token_usage,
)

REPO_DIR = Path(__file__).resolve().parent.parent


def _http_json(method: str, url: str, token: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urlrequest.Request(
        url,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {token}",
            **({"Content-Type": "application/json"} if data is not None else {}),
        },
    )
    try:
        with urlrequest.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urlerror.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestPhase0bGuardrails(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)
        self.srv = AgentBoardServer(
            ("127.0.0.1", 0),
            self.store,
            self.tokens_path,
            local_admin=False,
            scheduler_interval_sec=0,
        )
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self._thr = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thr.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def test_tick_stale_sweep_fires_throttles_disables_and_skips_pinned(self) -> None:
        old_ts = int(time.time()) - 12 * 86400
        t_old = self.store.create_task("Old untouched", role="general")
        t_pin = self.store.create_task("[PINNED] Keep open", role="general")
        conn = self.store._connect()
        try:
            conn.execute("UPDATE tasks SET created_at=?, updated_at=?, status_changed_at=? WHERE id IN (?, ?)",
                         (old_ts, old_ts, old_ts, t_old["id"], t_pin["id"]))
            conn.execute("UPDATE events SET created_at=? WHERE task_id IN (?, ?)",
                         (old_ts, t_old["id"], t_pin["id"]))
            conn.commit()
        finally:
            conn.close()

        with mock.patch.dict(os.environ, {"AGENT_BOARD_STALE_SWEEP_DAYS": "0"}):
            self.assertTrue(self.store.tick_stale_sweep(now_mono=10.0)["disabled"])

        r1 = self.store.tick_stale_sweep(stale_days=10, interval_sec=3600, now_mono=100.0)
        self.assertEqual(r1["expired_count"], 1)
        self.assertEqual(self.store.get_task_detail(t_old["id"])["task"]["block_kind"], "stale")
        self.assertEqual(self.store.get_task_detail(t_pin["id"])["task"]["status"], "ready")

        r2 = self.store.tick_stale_sweep(stale_days=10, interval_sec=3600, now_mono=200.0)
        self.assertTrue(r2["skipped"])

    def test_run_id_ownership_rejects_stale_and_mismatched_worker(self) -> None:
        t = self.store.create_task("Ownership card", role="backend")
        c1 = self.store.claim_next(["backend"], "agy", worker_id="w1")
        assert c1 is not None
        r1 = c1["run_id"]
        self.store.block_task(t["id"], "w1", kind="transient", reason="retry", run_id=r1)
        self.store.unblock_or_requeue(t["id"], "admin")
        c2 = self.store.claim_next(["backend"], "agy", worker_id="w2")
        assert c2 is not None
        r2 = c2["run_id"]

        for fn in (
            lambda: self.store.heartbeat_task(t["id"], run_id=r1, worker_id="w1"),
            lambda: self.store.block_task(t["id"], "w1", kind="transient", reason="late", run_id=r1, worker_id="w1"),
            lambda: self.store.complete_task(t["id"], "w1", evidence="late", run_id=r1, worker_id="w1"),
            lambda: self.store.handoff_task(t["id"], "w1", "agy", "obs", "conc", run_id=r1, worker_id="w1"),
            lambda: self.store.heartbeat_task(t["id"], run_id=r2, worker_id="w1"),
        ):
            with self.assertRaises(BoardError) as ctx:
                fn()
            self.assertEqual(ctx.exception.status_code, 409)

        # Valid owner can heartbeat with branch_name
        hb = self.store.heartbeat_task(t["id"], run_id=r2, worker_id="w2", branch_name="ab/test-branch")
        self.assertTrue(hb["ok"])
        self.assertEqual(self.store.get_task_detail(t["id"])["task"]["branch_name"], "ab/test-branch")

    def test_alias_auth_and_active_claimer_access(self) -> None:
        self.store.create_lane("accounting", display_name="Accounting", aliases=["books"])
        t = self.store.create_task("Reconcile ledger", role="accounting")
        tok_books = issue_token(["books"], harness="agy", label="books-worker", path=self.tokens_path)
        ident_books = {"prefix": tok_books["record"]["prefix"], "roles": ["books"], "admin": False, "advisor": False, "human": False}
        self.assertTrue(authorized_for_role(ident_books, "accounting", resolve_role=self.store.resolve_lane))
        self.assertTrue(authorized_to_read(ident_books, "accounting", resolve_role=self.store.resolve_lane))

        human_ident = {"prefix": "abt_hum", "roles": ["general"], "approver_roles": ["books"], "admin": False, "advisor": False, "human": True}
        self.assertTrue(can_approve_role(human_ident, "accounting", resolve_role=self.store.resolve_lane))

        code, body = _http_json("GET", f"{self.base}/api/tasks/{t['id']}", tok_books["token"])
        self.assertEqual(code, 200)
        self.assertEqual(body["task"]["id"], t["id"])

        # Active claimer access even after lane mismatch
        c = self.store.claim_next(["accounting"], "agy", worker_id="claimer-1", principal=tok_books["record"]["prefix"])
        assert c is not None
        conn = self.store._connect()
        try:
            conn.execute("UPDATE tasks SET role='ops' WHERE id=?", (t["id"],))
            conn.commit()
        finally:
            conn.close()
        code2, _ = _http_json("GET", f"{self.base}/api/tasks/{t['id']}", tok_books["token"])
        self.assertEqual(code2, 200)
        code3, _ = _http_json("POST", f"{self.base}/api/tasks/{t['id']}/complete", tok_books["token"], {"run_id": c["run_id"], "evidence": "ok"})
        self.assertEqual(code3, 200)

    def test_bound_worker_id_enforced_403_and_principal_token_sync(self) -> None:
        adm = issue_token(["*"], harness="cli", label="adm", admin=True, path=self.tokens_path)["token"]
        bound = issue_token(
            ["backend"], harness="agy", label="Custom Display Name",
            admin=False, path=self.tokens_path, bound_worker_id="worker-1",
        )
        other_unbound = issue_token(["ops"], harness="agy", label="worker-1", admin=False, path=self.tokens_path)
        t = self.store.create_task("Bound check", role="backend")

        code_next, _ = _http_json("POST", f"{self.base}/api/tasks/next", bound["token"], {"worker_id": "worker-2", "roles": ["backend"]})
        self.assertEqual(code_next, 403)
        code_hb, _ = _http_json("POST", f"{self.base}/api/workers/heartbeat", bound["token"], {"worker_id": "worker-2"})
        self.assertEqual(code_hb, 403)
        code_done, _ = _http_json("POST", f"{self.base}/api/tasks/{t['id']}/complete", bound["token"], {"worker_id": "worker-2"})
        self.assertEqual(code_done, 403)

        ident = {"prefix": bound["record"]["prefix"], "roles": ["backend"], "harness": "agy", "label": "Custom", "bound_worker_id": "worker-1", "admin": False, "human": False, "advisor": False}
        with self.assertRaises(BoardError) as ctx:
            _execute_mcp_tool("board_claim_next", {"role": "backend", "worker_id": "worker-2"}, ident, self.store)
        self.assertEqual(ctx.exception.status_code, 403)

        # Register worker-1 and sync roles via config -> syncs bound token, NOT other_unbound
        _http_json("POST", f"{self.base}/api/workers/heartbeat", bound["token"], {"worker_id": "worker-1", "roles": ["backend"]})
        code_cfg, res_cfg = _http_json("POST", f"{self.base}/api/workers/worker-1/config", adm, {"roles": ["backend", "docs"]})
        self.assertEqual(code_cfg, 200)
        self.assertEqual(res_cfg["synced_tokens"], [bound["record"]["prefix"]])
        self.assertNotIn(other_unbound["record"]["prefix"], res_cfg["synced_tokens"])

    def test_claim_next_direct_worker_enforces_allowed_roles_over_http_and_mcp(self) -> None:
        self.store.create_task("Cross-lane assigned", role="finance", assigned_worker="fe-worker")
        fe_tok = issue_token(["frontend"], harness="agy", label="fe", path=self.tokens_path)
        code, res = _http_json("POST", f"{self.base}/api/tasks/next", fe_tok["token"], {"worker_id": "fe-worker", "roles": ["frontend"]})
        self.assertEqual(code, 200)
        self.assertIsNone(res["task"])

        ident = {"prefix": fe_tok["record"]["prefix"], "roles": ["frontend"], "harness": "agy", "label": "fe", "admin": False, "human": False, "advisor": False}
        mcp_res = _execute_mcp_tool("board_claim_next", {"role": "frontend", "worker_id": "fe-worker"}, ident, self.store)
        self.assertFalse(mcp_res.get("claimed", True))

    def test_wildcard_token_does_not_suppress_today_uncovered_lanes(self) -> None:
        old_ts = int(time.time()) - 48 * 3600
        t = self.store.create_task("Needs ops worker", role="ops")
        conn = self.store._connect()
        try:
            conn.execute("UPDATE tasks SET created_at=?, status_changed_at=?, updated_at=? WHERE id=?",
                         (old_ts, old_ts, old_ts, t["id"]))
            conn.commit()
        finally:
            conn.close()
        duet = issue_token(["*"], harness="claude-duet", label="cloud-duet", path=self.tokens_path)
        touch_token_usage(duet["record"]["prefix"], self.tokens_path, now=int(time.time()), min_interval_sec=0)
        code, today = _http_json("GET", f"{self.base}/api/today?visible=20", duet["token"])
        self.assertEqual(code, 200)
        uncovered_lanes = {it.get("lane") for it in today["top"] + today["more"] if it.get("tier") == "uncovered"}
        self.assertIn("ops", uncovered_lanes)

    def test_non_human_tier_downgrade_403_and_patch_running_409(self) -> None:
        adm_agent = issue_token(["*"], harness="cli", label="agent-adm", admin=True, path=self.tokens_path)["token"]
        hum_tok = issue_token(["*"], harness="web-ui", label="owner", admin=True, human=True, path=self.tokens_path)["token"]
        t = self.store.create_task("Gate card", role="backend", tier="gate")

        code_down, _ = _http_json("PATCH", f"{self.base}/api/tasks/{t['id']}", adm_agent, {"tier": "notify"})
        self.assertEqual(code_down, 403)
        code_hum, _ = _http_json("PATCH", f"{self.base}/api/tasks/{t['id']}", hum_tok, {"tier": "pair"})
        self.assertEqual(code_hum, 200)
        code_up, _ = _http_json("PATCH", f"{self.base}/api/tasks/{t['id']}", adm_agent, {"tier": "gate"})
        self.assertEqual(code_up, 200)

        t_run = self.store.create_task("Running card", role="backend", tier="notify")
        self.store.claim_next(["backend"], "agy", worker_id="w1")
        code_run, _ = _http_json("PATCH", f"{self.base}/api/tasks/{t_run['id']}", hum_tok, {"title": "Changed"})
        self.assertEqual(code_run, 409)

    def test_agent_worker_exits_nonzero_on_http_403(self) -> None:
        bound = issue_token(["backend"], harness="custom", label="b1", path=self.tokens_path, bound_worker_id="worker-1")["token"]
        env = {
            k: v for k, v in os.environ.items()
            if k not in ("AGENT_BOARD_DB", "AGENT_BOARD_TOKENS", "BOARD_CLI", "CARD_ID", "RUN_ID")
        }
        env.update({
            "HOME": str(self.root / "home"),
            "AGENT_BOARD_CONFIG": str(self.root / "none.json"),
            "XDG_CONFIG_HOME": str(self.root / "cfg"),
            "XDG_RUNTIME_DIR": str(self.root),
            "AGENT_BOARD_URL": self.base,
            "AGENT_BOARD_TOKEN": bound,
            "WORKER_ID": "wrong-worker",
            "WORKER_HARNESS": "custom",
            "WORKER_ROLES": "backend",
            "MIN_MEM_MB": "1",
        })
        r = subprocess.run(["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env, capture_output=True, text=True, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("HTTP 403", r.stderr)

    def test_all_eight_adapters_enforce_timeout_124_and_close_fd_200(self) -> None:
        adapters = sorted((REPO_DIR / "adapters").glob("*.sh"))
        self.assertEqual(len(adapters), 8)
        stub_dir = self.root / "stubs"
        stub_dir.mkdir()
        lock_file = self.root / "fd200.lock"
        prompt_file = self.root / "prompt.txt"
        prompt_file.write_text("hello", encoding="utf-8")
        for bin_name in ("agy-headless", "agy", "grok", "claude", "codex", "aider", "opencode", "muse"):
            stub = stub_dir / bin_name
            stub.write_text("#!/usr/bin/env bash\nsleep 5\n", encoding="utf-8")
            stub.chmod(0o755)
        for ad in adapters:
            run_log = self.root / f"{ad.stem}.log"
            env = dict(
                os.environ,
                PATH=f"{stub_dir}:{os.environ.get('PATH', '')}",
                PROMPT_FILE=str(prompt_file),
                RUN_LOG=str(run_log),
                CARD_ID="t_timeout",
                ADAPTER_TIMEOUT_SEC="1",
                CUSTOM_AGENT_CMD="sleep 5",
                MUSE_CMD="sleep 5",
            )
            t0 = time.monotonic()
            with open(lock_file, "w", encoding="utf-8") as lf:
                r = subprocess.run(
                    ["bash", "-c", f'exec 200>&{lf.fileno()}; exec bash "{ad}"'],
                    env=env, pass_fds=(lf.fileno(),), capture_output=True, text=True, timeout=10, check=False,
                )
            elapsed = time.monotonic() - t0
            self.assertEqual(r.returncode, 124, f"{ad.name}: rc={r.returncode} out={r.stdout} err={r.stderr}")
            self.assertLess(elapsed, 4.5, f"{ad.name} did not time out promptly")
            self.assertIn("TIMEOUT", run_log.read_text(encoding="utf-8"))

    def test_worker_git_author_identity_scoped_to_adapter(self) -> None:
        tok = issue_token(["general"], harness="custom", label="git-w", path=self.tokens_path)["token"]
        repo = self.root / "sample-repo"
        repo.mkdir()
        subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
        home_dir = self.root / "isolated-home"
        home_dir.mkdir()
        cfg_file = self.root / "worker.json"
        cfg_file.write_text(json.dumps({
            "board_url": self.base,
            "token": tok,
            "worker_id": "git-w",
            "harness": "custom",
            "roles": ["general"],
            "repo_dir": str(repo),
            "min_mem_mb": 1,
            "git_author_name": "Bot Worker",
            "git_author_email": "bot-worker@example.test",
        }), encoding="utf-8")
        self.store.create_task("Commit identity card", role="general")
        out_file = self.root / "commit-author.txt"
        env = {
            k: v for k, v in os.environ.items()
            if k not in ("AGENT_BOARD_DB", "AGENT_BOARD_TOKENS", "BOARD_CLI", "CARD_ID", "RUN_ID", "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL", "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL")
        }
        env.update({
            "HOME": str(home_dir),
            "AGENT_BOARD_CONFIG": str(cfg_file),
            "XDG_CONFIG_HOME": str(self.root / "cfg"),
            "XDG_RUNTIME_DIR": str(self.root),
            "CUSTOM_AGENT_CMD": (
                f'touch a.txt && git add a.txt && git commit -m test && '
                f'git log -1 --format="%an <%ae> / %cn <%ce>" > "{out_file}" && '
                f'"$BOARD_CLI" complete "$CARD_ID" --run-id "$RUN_ID" --evidence "ok"'
            ),
        })
        r = subprocess.run(["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(out_file.read_text(encoding="utf-8").strip(), "Bot Worker <bot-worker@example.test> / Bot Worker <bot-worker@example.test>")
        self.assertFalse((home_dir / ".gitconfig").exists())

    def test_drill_fails_when_live_tokens_missing_and_warns_on_drift(self) -> None:
        dest = self.root / "backups"
        issue_token(["general"], harness="cli", label="pre-backup", path=self.tokens_path)
        # Simulate backup taken WITHOUT AGENT_BOARD_TOKENS
        backup_mod.backup(self.db_path, dest=dest, tokens_path=None)
        with mock.patch.dict(os.environ, {"AGENT_BOARD_TOKENS": str(self.tokens_path)}):
            rc = cli.main(["--db", str(self.db_path), "drill", "--dest", str(dest)])
        self.assertEqual(rc, 1)

        # Valid backup with 1 token, then mint a 2nd token after backup -> warning, exit 0
        time.sleep(1.1)
        backup_mod.backup(self.db_path, dest=dest, tokens_path=self.tokens_path)
        time.sleep(1.1)
        issue_token(["ops"], harness="cli", label="post-backup", path=self.tokens_path)
        res = backup_mod.drill(self.db_path, dest=dest, tokens_path=self.tokens_path)
        self.assertEqual(res["tokens"], 1)
        self.assertEqual(res["live_tokens"], 2)
        self.assertTrue(res["warnings"])


if __name__ == "__main__":
    unittest.main()
