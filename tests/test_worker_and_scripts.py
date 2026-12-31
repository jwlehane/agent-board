"""End-to-end tests for shell scripts, JS syntax, agent-worker.sh, worker-install.sh, and uninstall.sh."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board import __version__  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402


class TestWorkerAndScripts(unittest.TestCase):
    def test_bash_syntax_all_scripts_and_adapters(self) -> None:
        scripts = [
            REPO_DIR / "install.sh",
            REPO_DIR / "worker-install.sh",
            REPO_DIR / "update.sh",
            REPO_DIR / "uninstall.sh",
            REPO_DIR / "scripts/agent-board",
            REPO_DIR / "scripts/agent-board-mcp",
            REPO_DIR / "scripts/agent-worker.sh",
            *sorted((REPO_DIR / "adapters").glob("*.sh")),
        ]
        self.assertFalse((REPO_DIR / "adapters/gemini.sh").exists(), "Deprecated gemini.sh should be removed")
        for sc in scripts:
            res = subprocess.run(["bash", "-n", str(sc)], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, f"bash -n failed on {sc}: {res.stderr}")

    def test_frontend_js_syntax(self) -> None:
        if not shutil.which("node"):
            self.skipTest("node not installed")
        js_files = sorted((REPO_DIR / "board/web").glob("*.js"))
        self.assertGreaterEqual(len(js_files), 3)
        for js_file in js_files:
            res = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, f"node --check failed on {js_file.name}: {res.stderr}")
        html = (REPO_DIR / "board/web/index.html").read_text(encoding="utf-8")
        modules = list(re.finditer(r'<script type="module">(.*?)</script>', html, re.S))
        self.assertGreaterEqual(len(modules), 1)
        for m in modules:
            with tempfile.NamedTemporaryFile(suffix=".mjs", mode="w", delete=False) as fh:
                fh.write(m.group(1))
                tmp_path = Path(fh.name)
            try:
                res = subprocess.run(["node", "--check", str(tmp_path)], capture_output=True, text=True, check=False)
                self.assertEqual(res.returncode, 0, f"node --check failed: {res.stderr}")
            finally:
                tmp_path.unlink(missing_ok=True)

    def test_worker_end_to_end_complete_and_deadman_switch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = BoardStore(root / "board.db")
            tokens_path = root / "tokens.json"
            tok = issue_token(["general"], harness="custom", label="test-worker", admin=False, path=tokens_path)["token"]
            srv = AgentBoardServer(("127.0.0.1", 0), store, tokens_path, local_admin=False)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                t1 = store.create_task("Completable task", role="general", priority=3)
                t2 = store.create_task("Crash task for deadman", role="general", priority=1)

                env = os.environ.copy()
                env["HOME"] = str(root / "home")
                env["AGENT_BOARD_CONFIG"] = str(root / "nonexistent-worker.json")
                env["XDG_CONFIG_HOME"] = str(root / "cfg")
                env["XDG_RUNTIME_DIR"] = str(root)
                env["AGENT_BOARD_URL"] = base
                env["AGENT_BOARD_TOKEN"] = tok
                env["WORKER_ID"] = "ci-worker-1"
                env["WORKER_HARNESS"] = "custom"
                env["WORKER_ROLES"] = "general"
                env["MIN_MEM_MB"] = "1"
                env["CUSTOM_AGENT_CMD"] = '"$BOARD_CLI" complete "$CARD_ID" --run-id "$RUN_ID" --evidence "ok from mock"'

                r1 = subprocess.run(["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env, capture_output=True, text=True, check=False)
                self.assertEqual(r1.returncode, 0, r1.stderr)
                self.assertEqual(store.get_task_detail(t1["id"])["task"]["status"], "done")

                # Second run: custom adapter exits 1 without closing card -> dead-man's switch marks blocked(transient)
                env["CUSTOM_AGENT_CMD"] = "exit 1"
                r2 = subprocess.run(["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env, capture_output=True, text=True, check=False)
                self.assertEqual(r2.returncode, 0, r2.stderr)
                t2_after = store.get_task_detail(t2["id"])["task"]
                self.assertEqual(t2_after["status"], "blocked")
                self.assertEqual(t2_after["block_kind"], "transient")

                # Worker registered in fleet monitor
                workers = store.list_workers()
                self.assertEqual(len(workers), 1)
                self.assertEqual(workers[0]["id"], "ci-worker-1")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_worker_install_and_uninstall_isolated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_bin = root / "bin"
            fake_home.mkdir()
            fake_bin.mkdir()
            for cmd in ("systemctl", "loginctl"):
                shim = fake_bin / cmd
                shim.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
                shim.chmod(0o755)

            env = os.environ.copy()
            env["HOME"] = str(fake_home)
            env["XDG_CONFIG_HOME"] = str(fake_home / ".config")
            env["XDG_DATA_HOME"] = str(fake_home / ".local/share")
            env["XDG_STATE_HOME"] = str(fake_home / ".local/state")
            env["PATH"] = f"{fake_bin}:/usr/bin:/bin"
            env.pop("XDG_RUNTIME_DIR", None)
            env.pop("DBUS_SESSION_BUS_ADDRESS", None)

            res = subprocess.run(
                [
                    "bash",
                    str(REPO_DIR / "worker-install.sh"),
                    "--url",
                    "https://board.example.com",
                    "--token",
                    "abt_test123456",
                    "--worker-id",
                    "dev-box",
                    "--role",
                    "backend",
                    "--harness",
                    "claude",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            cfg = json.loads((fake_home / ".config/agent-board/worker.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["worker_id"], "dev-box")
            self.assertEqual(cfg["harness"], "claude")
            self.assertTrue((fake_home / ".config/systemd/user/agent-board-worker.timer").is_file())

            # Uninstall preserves config by default, removes timer/shims
            res_u = subprocess.run(["bash", str(REPO_DIR / "uninstall.sh")], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(res_u.returncode, 0, res_u.stderr)
            self.assertFalse((fake_home / ".config/systemd/user/agent-board-worker.timer").exists())
            self.assertTrue((fake_home / ".config/agent-board/worker.json").exists())

    def test_local_stdio_mcp_bridge_local_and_http(self) -> None:
        import io
        from board.mcp_stdio import run_stdio_loop

        with tempfile.TemporaryDirectory() as tmp:
            db_path = str(Path(tmp) / "stdio.db")
            in_lines = "\n".join(
                [
                    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
                    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": 3,
                            "method": "tools/call",
                            "params": {"name": "board_create", "arguments": {"title": "From stdio MCP", "role": "general"}},
                        }
                    ),
                ]
            ) + "\n"
            out_buf = io.StringIO()
            rc = run_stdio_loop(db_path=db_path, stdin=io.StringIO(in_lines), stdout=out_buf)
            self.assertEqual(rc, 0)
            resps = [json.loads(line) for line in out_buf.getvalue().strip().splitlines()]
            self.assertEqual(len(resps), 3)
            self.assertEqual(resps[0]["result"]["serverInfo"]["name"], "agent-board")
            self.assertFalse(resps[2]["result"]["isError"])
            self.assertIn("From stdio MCP", resps[2]["result"]["content"][0]["text"])

    def test_worker_flock_released_when_child_lingers(self) -> None:
        import signal
        import time

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = BoardStore(root / "board.db")
            tokens_path = root / "tokens.json"
            tok = issue_token(["general"], harness="custom", label="flock-worker", admin=False, path=tokens_path)["token"]
            srv = AgentBoardServer(("127.0.0.1", 0), store, tokens_path, local_admin=False)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            pid_file = root / "lingering.pid"
            child_pid = None
            try:
                store.create_task("Flock test", role="general", priority=2)
                env = os.environ.copy()
                env["HOME"] = str(root / "home")
                env["AGENT_BOARD_CONFIG"] = str(root / "nonexistent-worker.json")
                env["XDG_CONFIG_HOME"] = str(root / "cfg")
                env["XDG_RUNTIME_DIR"] = str(root)
                env["AGENT_BOARD_URL"] = f"http://127.0.0.1:{port}"
                env["AGENT_BOARD_TOKEN"] = tok
                env["WORKER_ID"] = "flock-worker"
                env["WORKER_HARNESS"] = "custom"
                env["WORKER_ROLES"] = "general"
                env["MIN_MEM_MB"] = "1"
                env["CUSTOM_AGENT_CMD"] = (
                    f'sleep 10 </dev/null >/dev/null 2>&1 & echo $! > "{pid_file}"; '
                    '"$BOARD_CLI" complete "$CARD_ID" --run-id "$RUN_ID" --evidence "ok"'
                )

                r = subprocess.run(["bash", str(REPO_DIR / "scripts/agent-worker.sh")], env=env, capture_output=True, text=True, check=False)
                self.assertEqual(r.returncode, 0, r.stderr)
                child_pid = int(pid_file.read_text(encoding="utf-8").strip())

                lock_file = root / "agent-board-worker-flock-worker.lock"
                lock_probe = subprocess.run(
                    ["bash", "-c", f'exec 200>"{lock_file}" && flock -n 200'],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(lock_probe.returncode, 0, "Lingering child inherited flock fd 200")
            finally:
                if child_pid is not None:
                    try:
                        os.kill(child_pid, signal.SIGTERM)
                        time.sleep(0.05)
                    except ProcessLookupError:
                        pass
                srv.shutdown()
                srv.server_close()

    def test_agy_adapter_effort_and_model_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            args_log = root / "agy_args.txt"
            stub = fake_bin / "agy-headless"
            stub.write_text(
                f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "{args_log}"\n',
                encoding="utf-8",
            )
            stub.chmod(0o755)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            run_log = root / "run.log"

            base_env = {
                k: v
                for k, v in os.environ.items()
                if k
                not in (
                    "AGY_EFFORT",
                    "AGY_MODEL",
                    "AGY_MODEL_FAST",
                    "AGY_MODEL_STANDARD",
                    "AGY_MODEL_DEEP",
                    "AGY_ALLOW_EFFORT",
                    "AGY_SKIP_PERMISSIONS",
                    "CARD_THINKING_LEVEL",
                    "EFFECTIVE_MODEL_TIER",
                    "EFFECTIVE_THINKING_LEVEL",
                )
            }
            base_env["PATH"] = f"{fake_bin}:/usr/bin:/bin"
            base_env["PROMPT_FILE"] = str(prompt_file)
            base_env["CARD_ID"] = "t_1"
            base_env["CARD_PRIORITY"] = "4"
            base_env["CARD_TIER"] = "notify"
            base_env["RUN_LOG"] = str(run_log)

            r1 = subprocess.run(["bash", str(REPO_DIR / "adapters/agy.sh")], env=base_env, capture_output=True, text=True, check=False)
            self.assertEqual(r1.returncode, 0, r1.stderr)
            argv1 = args_log.read_text(encoding="utf-8").splitlines()
            self.assertNotIn("--effort", argv1)
            self.assertNotIn("--model", argv1)

            # CARD_THINKING_LEVEL=high with empty MODEL must NOT pass --effort by default
            env_no_model = dict(base_env, CARD_THINKING_LEVEL="high")
            r_nm = subprocess.run(["bash", str(REPO_DIR / "adapters/agy.sh")], env=env_no_model, capture_output=True, text=True, check=False)
            self.assertEqual(r_nm.returncode, 0, r_nm.stderr)
            argv_nm = args_log.read_text(encoding="utf-8").splitlines()
            self.assertNotIn("--effort", argv_nm)
            self.assertNotIn("--model", argv_nm)

            # AGY_ALLOW_EFFORT=1 opts in to --effort even when MODEL is empty
            env_allow = dict(base_env, CARD_THINKING_LEVEL="high", AGY_ALLOW_EFFORT="1")
            r_allow = subprocess.run(["bash", str(REPO_DIR / "adapters/agy.sh")], env=env_allow, capture_output=True, text=True, check=False)
            self.assertEqual(r_allow.returncode, 0, r_allow.stderr)
            argv_allow = args_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("--effort", argv_allow)
            self.assertIn("high", argv_allow)
            self.assertNotIn("--model", argv_allow)

            # Explicit AGY_EFFORT passes --effort even when MODEL is empty
            env_explicit = dict(base_env, AGY_EFFORT="medium")
            r_exp = subprocess.run(["bash", str(REPO_DIR / "adapters/agy.sh")], env=env_explicit, capture_output=True, text=True, check=False)
            self.assertEqual(r_exp.returncode, 0, r_exp.stderr)
            argv_exp = args_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("--effort", argv_exp)
            self.assertIn("medium", argv_exp)

            env2 = dict(base_env)
            env2["AGY_EFFORT"] = "auto"
            env2["AGY_MODEL"] = "gemini-test"
            r2 = subprocess.run(["bash", str(REPO_DIR / "adapters/agy.sh")], env=env2, capture_output=True, text=True, check=False)
            self.assertEqual(r2.returncode, 0, r2.stderr)
            argv2 = args_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("--model", argv2)
            self.assertIn("gemini-test", argv2)
            self.assertIn("--effort", argv2)
            self.assertIn("high", argv2)

            # Fallback retry: if CLI rejects --effort as unsupported, retry once without --effort
            retry_stub = fake_bin / "agy-headless"
            retry_stub.write_text(
                f"""#!/usr/bin/env bash
for a in "$@"; do
  if [[ "$a" == "--effort" ]]; then
    echo "Error: --effort is not supported for the current model" >&2
    exit 1
  fi
done
printf "%s\\n" "$@" > "{args_log}"
""",
                encoding="utf-8",
            )
            retry_stub.chmod(0o755)
            retry_log = root / "retry.log"
            env_retry = dict(base_env, AGY_MODEL="gemini-test", CARD_THINKING_LEVEL="high", RUN_LOG=str(retry_log))
            r_retry = subprocess.run(["bash", str(REPO_DIR / "adapters/agy.sh")], env=env_retry, capture_output=True, text=True, check=False)
            self.assertEqual(r_retry.returncode, 0, r_retry.stderr)
            argv_retry = args_log.read_text(encoding="utf-8").splitlines()
            self.assertIn("--model", argv_retry)
            self.assertIn("gemini-test", argv_retry)
            self.assertNotIn("--effort", argv_retry)
            self.assertIn("retrying without --effort", retry_log.read_text(encoding="utf-8"))

    def test_agy_adapter_server_mode_and_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_bin = root / "bin"
            fake_bin.mkdir()
            args_log = root / "agy_args.txt"
            calls_log = root / "calls.txt"
            stub = fake_bin / "agy-headless"
            stub.write_text(
                f'#!/usr/bin/env bash\n'
                f'echo "$*" >> "{calls_log}"\n'
                f'printf "%s\\n" "$@" > "{args_log}"\n'
                f'if [[ "${{STUB_REJECT_SERVER:-0}}" == "1" ]]; then\n'
                f'  for a in "$@"; do\n'
                f'    if [[ "$a" == "--no-server" || "$a" == "--server" ]]; then\n'
                f'      echo "error: unknown flag: $a" >&2\n'
                f'      exit 2\n'
                f'    fi\n'
                f'  done\n'
                f'fi\n',
                encoding="utf-8",
            )
            stub.chmod(0o755)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            run_log = root / "run.log"
            base_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("AGY_EFFORT", "AGY_MODEL", "AGY_ALLOW_EFFORT", "AGY_SERVER_MODE", "STUB_REJECT_SERVER")
            }
            base_env.update(
                PATH=f"{fake_bin}:/usr/bin:/bin",
                PROMPT_FILE=str(prompt_file),
                CARD_ID="t_srv",
                RUN_LOG=str(run_log),
            )

            # isolated -> --no-server
            r_iso = subprocess.run(
                ["bash", str(REPO_DIR / "adapters/agy.sh")],
                env=dict(base_env, AGY_SERVER_MODE="isolated"),
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_iso.returncode, 0, r_iso.stderr)
            self.assertIn("--no-server", args_log.read_text(encoding="utf-8").splitlines())

            # shared -> --server
            r_shr = subprocess.run(
                ["bash", str(REPO_DIR / "adapters/agy.sh")],
                env=dict(base_env, AGY_SERVER_MODE="shared"),
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_shr.returncode, 0, r_shr.stderr)
            self.assertIn("--server", args_log.read_text(encoding="utf-8").splitlines())

            # rejected --no-server retries cleanly without flag
            calls_log.write_text("", encoding="utf-8")
            r_fb = subprocess.run(
                ["bash", str(REPO_DIR / "adapters/agy.sh")],
                env=dict(base_env, AGY_SERVER_MODE="isolated", STUB_REJECT_SERVER="1"),
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_fb.returncode, 0, r_fb.stderr)
            self.assertNotIn("--no-server", args_log.read_text(encoding="utf-8").splitlines())
            self.assertEqual(len(calls_log.read_text(encoding="utf-8").splitlines()), 2)
            self.assertIn("retrying without --no-server", run_log.read_text(encoding="utf-8"))

    def test_repo_hygiene_and_release_metadata(self) -> None:
        self.assertEqual(__version__, "1.3.0")
        changelog = (REPO_DIR / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn("v1.3.0", changelog)
        self.assertIn("v1.2.0", changelog)
        self.assertIn("v1.1.0", changelog)
        self.assertIn("v1.0.0", changelog)
        self.assertIn("v0.11.0", changelog)
        self.assertIn("v0.10.1", changelog)
        self.assertIn("v0.10.0", changelog)
        self.assertIn("v0.9.0", changelog)
        self.assertIn("v0.8.0", changelog)
        self.assertIn("v0.7.0", changelog)
        self.assertIn("v0.6.2", changelog)
        self.assertIn("v0.6.1", changelog)
        self.assertIn("v0.6.0", changelog)
        readme = (REPO_DIR / "README.md").read_text(encoding="utf-8")
        self.assertIn("Created by **JLC**", readme)
        self.assertIn("v0.3.3", changelog)
        self.assertIn("v0.3.2", changelog)
        self.assertIn("v0.3.1", changelog)
        self.assertIn("v0.3.0", changelog)
        self.assertIn("v0.2.1", changelog)
        self.assertIn("v0.2.0", changelog)
        self.assertIn("v0.1.0", changelog)

        # Build forbidden leakage markers dynamically so this test file contains zero literal matches
        forbidden_tokens = [
            "".join(["jlc", "-", "board"]),
            "".join(["jlc", "_", "role"]),
            "".join(["gb", "-", "agy"]),
            "".join(["al", "den"]),
            "".join(["len", "ny"]),
            "".join(["blt", "_"]),
            "".join(["X-", "GB", "-Token"]),
            "".join(["jlc", "-", "google", "book"]),
            "".join(["google", "book"]),
            "".join(["jlc", "/", "secrets"]),
            "".join(["chrome", "box"]),
            "".join(["gb", "-", "box"]),
            "".join(["fail", "den"]),
            "".join(["com", "center"]),
            "".join(["jlc", "-", "machinery"]),
            "".join(["jlc", "-", "live"]),
            "".join(["jlc", "_", "harness"]),
        ]
        import re as _re
        forbidden_patterns = [
            ("hardcoded /home/<user>/ path", _re.compile(r"/home/(?!user\b|ubuntu\b|runner\b|agent\b)[a-z0-9_.-]+/", _re.I)),
            ("non-doc Tailscale CGNAT IP", _re.compile(r"\b100\.(?:6[5-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3}\b")),
            ("full live abt_ token", _re.compile(r"\babt_[0-9a-f]{48}\b")),
        ]
        files_to_scan = [
            p
            for p in REPO_DIR.rglob("*")
            if p.is_file()
            and ".git" not in p.parts
            and "__pycache__" not in p.parts
            and ".pytest_cache" not in p.parts
            and p.suffix in {
                ".py", ".sh", ".sql", ".html", ".md", ".yml", ".yaml",
                ".js", ".css", ".json", ".webmanifest", ".toml", ".svg", "",
            }
        ]
        self.assertGreater(len(files_to_scan), 15)
        for path in files_to_scan:
            raw_text = path.read_text(encoding="utf-8", errors="replace")
            text = raw_text.lower()
            for needle in forbidden_tokens:
                self.assertNotIn(
                    needle.lower(),
                    text,
                    f"Personal/host leakage marker '{needle}' found in {path.relative_to(REPO_DIR)}",
                )
            for label, pat in forbidden_patterns:
                m = pat.search(raw_text)
                self.assertIsNone(
                    m,
                    f"Forbidden {label} matched in {path.relative_to(REPO_DIR)}: {m.group(0) if m else ''}",
                )


if __name__ == "__main__":
    unittest.main()
