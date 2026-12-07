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
        html = (REPO_DIR / "board/web/index.html").read_text(encoding="utf-8")
        m = re.search(r'<script type="module">(.*?)</script>', html, re.S)
        self.assertIsNotNone(m)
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

    def test_repo_hygiene_and_release_metadata(self) -> None:
        self.assertEqual(__version__, "0.2.0")
        readme = (REPO_DIR / "README.md").read_text(encoding="utf-8")
        changelog = (REPO_DIR / "CHANGELOG.md").read_text(encoding="utf-8")
        self.assertIn("Created by **JLC**", readme)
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
        ]
        files_to_scan = [
            p
            for p in REPO_DIR.rglob("*")
            if p.is_file()
            and ".git" not in p.parts
            and "__pycache__" not in p.parts
            and p.suffix in {".py", ".sh", ".sql", ".html", ".md", ".yml", ".yaml", ""}
        ]
        self.assertGreater(len(files_to_scan), 15)
        for path in files_to_scan:
            text = path.read_text(encoding="utf-8", errors="replace").lower()
            for needle in forbidden_tokens:
                self.assertNotIn(
                    needle.lower(),
                    text,
                    f"Personal/host leakage marker '{needle}' found in {path.relative_to(REPO_DIR)}",
                )


if __name__ == "__main__":
    unittest.main()
