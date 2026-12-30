"""Tests for bounded execution timeouts (exit 124) across all 8 adapters and agent-worker.sh."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402


def _clean_adapter_env(fake_bin: Path, prompt_file: Path, run_log: Path | None = None) -> dict[str, str]:
    drop_prefixes = (
        "ADAPTER_TIMEOUT",
        "ADAPTER_KILL_AFTER",
        "AGY_",
        "GROK_",
        "CLAUDE_",
        "CODEX_",
        "AIDER_",
        "OPENCODE_",
        "MUSE_",
        "CUSTOM_",
        "CARD_",
        "EFFECTIVE_",
        "RUN_LOG",
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if not any(k.startswith(p) for p in drop_prefixes)
    }
    env["PATH"] = f"{fake_bin}:/usr/bin:/bin"
    env["PROMPT_FILE"] = str(prompt_file)
    env["CARD_ID"] = "t_timeout_test"
    env["ADAPTER_AUTH_CHECK"] = "0"
    if run_log is not None:
        env["RUN_LOG"] = str(run_log)
    return env


def _write_stub(bin_dir: Path, name: str, body: str) -> Path:
    path = bin_dir / name
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


class TestAdapterTimeouts(unittest.TestCase):
    def setUp(self) -> None:
        if not shutil.which("timeout") and not shutil.which("gtimeout"):
            self.skipTest("timeout/gtimeout not installed")

    def test_all_eight_adapters_timeout_from_foreign_cwd(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            foreign_cwd = root / "foreign"
            fake_bin.mkdir()
            foreign_cwd.mkdir()
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("do work", encoding="utf-8")

            cases = [
                ("agy", "agy-headless", {}),
                ("grok", "grok", {}),
                ("claude", "claude", {}),
                ("codex", "codex", {}),
                ("aider", "aider", {}),
                ("opencode", "opencode", {}),
                ("muse", "muse", {}),
                ("muse", None, {"MUSE_CMD": "sleep 30"}),
                ("custom", None, {"CUSTOM_AGENT_CMD": "sleep 30"}),
            ]
            for adapter_name, bin_name, extra in cases:
                label = f"{adapter_name}:{'cmd' if bin_name is None else bin_name}"
                with self.subTest(adapter=label):
                    if bin_name is not None:
                        _write_stub(fake_bin, bin_name, "sleep 30")
                    run_log = root / f"{adapter_name}_{'cmd' if bin_name is None else 'bin'}.log"
                    env = _clean_adapter_env(fake_bin, prompt_file, run_log)
                    env["ADAPTER_TIMEOUT_SEC"] = "1"
                    env["ADAPTER_KILL_AFTER_SEC"] = "1"
                    env.update(extra)

                    res = subprocess.run(
                        ["bash", str(REPO_DIR / "adapters" / f"{adapter_name}.sh")],
                        cwd=foreign_cwd,
                        env=env,
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                    )
                    self.assertEqual(res.returncode, 124, f"{label}: stderr={res.stderr}\nstdout={res.stdout}")
                    log_text = run_log.read_text(encoding="utf-8")
                    self.assertIn("TIMEOUT after 1s", log_text)
                    self.assertIn("exit=124", log_text)

    def test_precedence_disable_empty_invalid_and_octal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            _write_stub(fake_bin, "claude", "sleep 1.5\necho done")

            # Per-adapter override (1s) beats global (60s)
            log1 = root / "override.log"
            env1 = _clean_adapter_env(fake_bin, prompt_file, log1)
            env1.update(ADAPTER_TIMEOUT_SEC="60", CLAUDE_TIMEOUT_SEC="1", ADAPTER_KILL_AFTER_SEC="1")
            r1 = subprocess.run(
                ["bash", str(REPO_DIR / "adapters/claude.sh")],
                env=env1, capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(r1.returncode, 124)
            self.assertIn("timeout=1s", log1.read_text(encoding="utf-8"))

            # Explicit 0 disables timeout even when ADAPTER_TIMEOUT_SEC=1
            log2 = root / "disable.log"
            env2 = _clean_adapter_env(fake_bin, prompt_file, log2)
            env2.update(ADAPTER_TIMEOUT_SEC="1", CLAUDE_TIMEOUT_SEC="0")
            r2 = subprocess.run(
                ["bash", str(REPO_DIR / "adapters/claude.sh")],
                env=env2, capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("timeout=off", log2.read_text(encoding="utf-8"))
            self.assertIn("done", log2.read_text(encoding="utf-8"))

            # Empty per-adapter var falls through to ADAPTER_TIMEOUT_SEC without warning
            log3 = root / "empty.log"
            env3 = _clean_adapter_env(fake_bin, prompt_file, log3)
            env3.update(ADAPTER_TIMEOUT_SEC="1", CLAUDE_TIMEOUT_SEC="", ADAPTER_KILL_AFTER_SEC="1")
            r3 = subprocess.run(
                ["bash", str(REPO_DIR / "adapters/claude.sh")],
                env=env3, capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(r3.returncode, 124)
            t3 = log3.read_text(encoding="utf-8")
            self.assertNotIn("WARN:", t3)
            self.assertIn("timeout=1s", t3)

            # Leading-zero base-10 ("01") works without octal errors
            log4 = root / "octal01.log"
            env4 = _clean_adapter_env(fake_bin, prompt_file, log4)
            env4.update(CLAUDE_TIMEOUT_SEC="01", ADAPTER_KILL_AFTER_SEC="01")
            r4 = subprocess.run(
                ["bash", str(REPO_DIR / "adapters/claude.sh")],
                env=env4, capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(r4.returncode, 124)
            self.assertIn("timeout=1s", log4.read_text(encoding="utf-8"))

            # Invalid strings (abc, -5, kill_after=0) warn and fall back without crashing;
            # leading-zero "08" parses cleanly as 8 seconds.
            _write_stub(fake_bin, "claude", "echo fast-ok")
            for label, extra, expect_warn, expect_label in (
                ("abc", {"CLAUDE_TIMEOUT_SEC": "abc", "ADAPTER_KILL_AFTER_SEC": "0"}, True, "timeout=1500s"),
                ("neg", {"ADAPTER_TIMEOUT_SEC": "-5"}, True, "timeout=1500s"),
                ("octal08", {"CLAUDE_TIMEOUT_SEC": "08"}, False, "timeout=8s"),
            ):
                with self.subTest(case=label):
                    log_i = root / f"{label}.log"
                    env_i = _clean_adapter_env(fake_bin, prompt_file, log_i)
                    env_i.update(extra)
                    ri = subprocess.run(
                        ["bash", str(REPO_DIR / "adapters/claude.sh")],
                        env=env_i, capture_output=True, text=True, timeout=10, check=False,
                    )
                    self.assertEqual(ri.returncode, 0, ri.stderr)
                    txt = log_i.read_text(encoding="utf-8")
                    self.assertIn(expect_label, txt)
                    if expect_warn:
                        self.assertIn("WARN:", txt)
                    else:
                        self.assertNotIn("WARN:", txt)

    def test_sigterm_ignoring_child_normalizes_137_to_124_and_early_kill_stays_137(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hi", encoding="utf-8")

            # Child ignores SIGTERM -> SIGKILL after timeout(1) + kill_after(1) -> normalized to 124
            log_sigkill = root / "sigkill_timeout.log"
            env1 = _clean_adapter_env(fake_bin, prompt_file, log_sigkill)
            env1.update(
                CUSTOM_AGENT_CMD="trap '' TERM; sleep 30",
                ADAPTER_TIMEOUT_SEC="1",
                ADAPTER_KILL_AFTER_SEC="1",
            )
            r1 = subprocess.run(
                ["bash", str(REPO_DIR / "adapters/custom.sh")],
                env=env1, capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(r1.returncode, 124, r1.stderr)
            txt1 = log_sigkill.read_text(encoding="utf-8")
            self.assertIn("TIMEOUT after 1s", txt1)
            self.assertIn("SIGKILL", txt1)
            self.assertIn("exit=124", txt1)

            # Early SIGKILL / OOM (< timeout + kill_after) must remain 137
            log_oom = root / "early_kill.log"
            env2 = _clean_adapter_env(fake_bin, prompt_file, log_oom)
            env2.update(
                CUSTOM_AGENT_CMD="kill -9 $$",
                ADAPTER_TIMEOUT_SEC="2",
                ADAPTER_KILL_AFTER_SEC="1",
            )
            r2 = subprocess.run(
                ["bash", str(REPO_DIR / "adapters/custom.sh")],
                env=env2, capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(r2.returncode, 137, r2.stderr)
            txt2 = log_oom.read_text(encoding="utf-8")
            self.assertNotIn("TIMEOUT", txt2)
            self.assertIn("exit=137", txt2)

    def test_agy_never_retries_on_timeout_even_with_flag_rejection_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hi", encoding="utf-8")

            for mode, stub_sleep in (("term", "sleep 30"), ("sigkill", "trap '' TERM; sleep 30")):
                with self.subTest(mode=mode):
                    calls_log = root / f"calls_{mode}.txt"
                    run_log = root / f"agy_{mode}.log"
                    _write_stub(
                        fake_bin,
                        "agy-headless",
                        f'echo call >> "{calls_log}"\n'
                        'echo "Error: --no-server is not supported"\n'
                        'echo "Error: --effort is not supported"\n'
                        f"{stub_sleep}",
                    )
                    env = _clean_adapter_env(fake_bin, prompt_file, run_log)
                    env.update(
                        AGY_SERVER_MODE="isolated",
                        AGY_MODEL="model-test",
                        CARD_THINKING_LEVEL="high",
                        AGY_TIMEOUT_SEC="1",
                        ADAPTER_KILL_AFTER_SEC="1",
                    )
                    res = subprocess.run(
                        ["bash", str(REPO_DIR / "adapters/agy.sh")],
                        env=env, capture_output=True, text=True, timeout=10, check=False,
                    )
                    self.assertEqual(res.returncode, 124, res.stderr)
                    self.assertEqual(len(calls_log.read_text(encoding="utf-8").splitlines()), 1)
                    log_text = run_log.read_text(encoding="utf-8")
                    self.assertNotIn("retrying without", log_text)
                    self.assertEqual(log_text.count("TIMEOUT after 1s"), 1)

    def test_process_group_cleanup_on_bash_c_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hi", encoding="utf-8")

            for adapter_name, env_var in (("custom", "CUSTOM_AGENT_CMD"), ("muse", "MUSE_CMD")):
                with self.subTest(adapter=adapter_name):
                    pid_file = root / f"{adapter_name}.pid"
                    run_log = root / f"{adapter_name}.log"
                    env = _clean_adapter_env(fake_bin, prompt_file, run_log)
                    env[env_var] = f'sleep 30 & echo $! > "{pid_file}"; wait'
                    env["ADAPTER_TIMEOUT_SEC"] = "1"
                    env["ADAPTER_KILL_AFTER_SEC"] = "1"
                    res = subprocess.run(
                        ["bash", str(REPO_DIR / "adapters" / f"{adapter_name}.sh")],
                        env=env, capture_output=True, text=True, timeout=10, check=False,
                    )
                    self.assertEqual(res.returncode, 124, res.stderr)
                    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
                    time.sleep(0.15)
                    self.assertFalse(_pid_alive(child_pid), f"{adapter_name} left child PID {child_pid} alive")

    def test_sigterm_ignoring_grandchild_killed_and_pipe_unblocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hi", encoding="utf-8")

            for adapter_name, env_var in (("custom", "CUSTOM_AGENT_CMD"), ("muse", "MUSE_CMD")):
                with self.subTest(adapter=adapter_name):
                    pid_file = root / f"{adapter_name}_grandchild.pid"
                    run_log = root / f"{adapter_name}_grandchild.log"
                    env = _clean_adapter_env(fake_bin, prompt_file, run_log)
                    env[env_var] = f'(trap "" TERM; sleep 30) & echo $! > "{pid_file}"; wait'
                    env["ADAPTER_TIMEOUT_SEC"] = "1"
                    env["ADAPTER_KILL_AFTER_SEC"] = "1"
                    res = subprocess.run(
                        ["bash", str(REPO_DIR / "adapters" / f"{adapter_name}.sh")],
                        env=env, capture_output=True, text=True, timeout=10, check=False,
                    )
                    self.assertEqual(res.returncode, 124, res.stderr)
                    log_text = run_log.read_text(encoding="utf-8")
                    self.assertIn("SIGKILL", log_text)
                    child_pid = int(pid_file.read_text(encoding="utf-8").strip())
                    time.sleep(0.15)
                    self.assertFalse(_pid_alive(child_pid), f"{adapter_name} left grandchild PID {child_pid} alive")

    def test_unset_run_log_passthrough_and_no_command_secret_echo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hi", encoding="utf-8")
            _write_stub(fake_bin, "codex", "exit 42")

            # RUN_LOG unset -> preserves exit code 42 without set -u error
            env1 = _clean_adapter_env(fake_bin, prompt_file, run_log=None)
            r1 = subprocess.run(
                ["bash", str(REPO_DIR / "adapters/codex.sh")],
                env=env1, capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(r1.returncode, 42, r1.stderr)

            # custom.sh without CUSTOM_AGENT_CMD -> exit 2
            env2 = _clean_adapter_env(fake_bin, prompt_file, run_log=None)
            r2 = subprocess.run(
                ["bash", str(REPO_DIR / "adapters/custom.sh")],
                env=env2, capture_output=True, text=True, timeout=10, check=False,
            )
            self.assertEqual(r2.returncode, 2)

            # Raw CUSTOM_AGENT_CMD / MUSE_CMD must never appear in adapter start log line
            marker = "SECRET_MARKER_VALUE_9876"
            for adapter_name, env_var in (("custom", "CUSTOM_AGENT_CMD"), ("muse", "MUSE_CMD")):
                with self.subTest(adapter=adapter_name):
                    run_log = root / f"{adapter_name}_secret.log"
                    env3 = _clean_adapter_env(fake_bin, prompt_file, run_log)
                    env3[env_var] = f"echo ok # {marker}"
                    r3 = subprocess.run(
                        ["bash", str(REPO_DIR / "adapters" / f"{adapter_name}.sh")],
                        env=env3, capture_output=True, text=True, timeout=10, check=False,
                    )
                    self.assertEqual(r3.returncode, 0, r3.stderr)
                    self.assertNotIn(marker, run_log.read_text(encoding="utf-8"))

    def test_agent_worker_timeout_build_and_pair_review_e2e(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = BoardStore(root / "board.db")
            tokens_path = root / "tokens.json"
            tok = issue_token(["general"], harness="custom", label="timeout-worker", admin=False, path=tokens_path)["token"]
            srv = AgentBoardServer(("127.0.0.1", 0), store, tokens_path, local_admin=False)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                build_card = store.create_task("Hanging build card", role="general", priority=2)
                cfg_path = root / "worker.json"
                cfg_path.write_text(
                    json.dumps({
                        "board_url": base,
                        "token": tok,
                        "worker_id": "timeout-worker-1",
                        "harness": "custom",
                        "roles": ["general"],
                        "min_mem_mb": 1,
                        "adapter_timeout_sec": 1,
                        "custom_cmd": "echo starting-long-job; sleep 30",
                    }),
                    encoding="utf-8",
                )
                env = {
                    k: v for k, v in os.environ.items()
                    if not k.startswith(("ADAPTER_", "CUSTOM_", "WORKER_", "AGENT_BOARD_"))
                }
                env.update(
                    HOME=str(root / "home"),
                    AGENT_BOARD_CONFIG=str(cfg_path),
                    XDG_CONFIG_HOME=str(root / "cfg"),
                    XDG_STATE_HOME=str(root / "state"),
                    XDG_RUNTIME_DIR=str(root),
                    ADAPTER_KILL_AFTER_SEC="1",
                )

                r_build = subprocess.run(
                    ["bash", str(REPO_DIR / "scripts/agent-worker.sh")],
                    env=env, capture_output=True, text=True, timeout=15, check=False,
                )
                self.assertEqual(r_build.returncode, 0, r_build.stderr)
                b_detail = store.get_task_detail(build_card["id"])
                b_after = b_detail["task"]
                self.assertEqual(b_after["status"], "blocked")
                self.assertEqual(b_after["block_kind"], "transient")
                self.assertEqual(b_after["failure_class"], "timeout")
                reason = b_after["block_reason"]
                self.assertIn("timed out", reason.lower())
                self.assertIn("124", reason)
                self.assertNotIn("starting-long-job", reason)
                self.assertIn("starting-long-job", b_detail["runs"][0]["notes"])

                # Pair-review timeout releases the review slot with explicit timeout note
                pair_card = store.create_task("Pair card for review timeout", role="general", tier="pair", priority=2)
                claimed = store.claim_next(roles=["general"], harness="custom", worker_id="builder-1")
                self.assertEqual(claimed["id"], pair_card["id"])
                store.handoff_task(
                    pair_card["id"],
                    author="builder-1",
                    harness="custom",
                    run_id=claimed["run_id"],
                    observation="Built change",
                    conclusion="Ready for review",
                    verification_method="unit tests",
                )

                cfg_rev = root / "reviewer.json"
                cfg_rev.write_text(
                    json.dumps({
                        "board_url": base,
                        "token": tok,
                        "worker_id": "timeout-reviewer-2",
                        "harness": "custom",
                        "roles": ["general"],
                        "min_mem_mb": 1,
                        "adapter_timeout_sec": 1,
                        "custom_cmd": "sleep 30",
                    }),
                    encoding="utf-8",
                )
                env_rev = dict(env, AGENT_BOARD_CONFIG=str(cfg_rev))
                r_rev = subprocess.run(
                    ["bash", str(REPO_DIR / "scripts/agent-worker.sh")],
                    env=env_rev, capture_output=True, text=True, timeout=15, check=False,
                )
                self.assertEqual(r_rev.returncode, 0, r_rev.stderr)
                detail = store.get_task_detail(pair_card["id"])
                self.assertEqual(detail["task"]["status"], "review")
                self.assertIsNone(detail["task"]["reviewer_worker"])
                comments_text = "\n".join(c["body"] for c in detail["comments"])
                self.assertIn("timed out", comments_text.lower())
                self.assertIn("124", comments_text)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_line_count_budgets(self) -> None:
        self.assertLessEqual(len((REPO_DIR / "scripts/agent-worker.sh").read_text(encoding="utf-8").splitlines()), 600)
        self.assertLessEqual(len((REPO_DIR / "scripts/adapter-timeout.sh").read_text(encoding="utf-8").splitlines()), 350)
        for adapter in sorted((REPO_DIR / "adapters").glob("*.sh")):
            lines = len(adapter.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(lines, 120, f"{adapter.name} has {lines} lines (ceiling 120)")


if __name__ == "__main__":
    unittest.main()
