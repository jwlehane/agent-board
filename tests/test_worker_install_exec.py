"""Tests for Phase 1.4: S13 pre-LLM installer, signed apt helper, S12 sandbox & token scrub.

Provenance: Assisted by Google Antigravity | Models: Gemini Neon (High) [planning],
Gemini Helium (High) [execution] | 2026-12-30 | Ref: GBK-5d92124d
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board import installs as installs_mod  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402

WORKER_SH = REPO_DIR / "scripts/agent-worker.sh"
SANDBOX_SH = REPO_DIR / "scripts/worker-sandbox.sh"
EXEC_PY = REPO_DIR / "scripts/worker-install-exec.py"
HELPER_PY = REPO_DIR / "scripts/agent-board-install-helper.py"


def _write_exe(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(0o755)
    return path


def _make_tar_gz(path: Path, entries: dict[str, bytes]) -> str:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in entries.items():
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            ti.mode = 0o755
            tf.addfile(ti, io.BytesIO(data))
    return hashlib.sha256(path.read_bytes()).hexdigest()


class TestPhase14WorkerSandboxAndInstaller(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)
        self.store.create_lane("backend", display_name="Backend")

        self.owner_tok = issue_token(["*"], harness="web-ui", label="owner", admin=True, human=True, path=self.tokens_path)["token"]
        self.worker_id = "w-inst-1"
        self.worker_tok = issue_token(["backend"], harness="custom", label=self.worker_id, bound_worker_id=self.worker_id, path=self.tokens_path)["token"]

        self.store.worker_heartbeat(self.worker_id, "worker-host", "custom", roles=["backend"], status="idle")
        self.store.upsert_worker_profile(self.worker_id, allow_installs=True, allow_sudo_installs=True, is_human=True, actor="owner")

        self.srv = AgentBoardServer(
            ("127.0.0.1", 0), self.store, self.tokens_path,
            local_admin=False, local_human=False, scheduler_interval_sec=0,
        )
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.board_id = self.srv.board_id
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def _clean_env(self, **extra: str) -> dict[str, str]:
        env = os.environ.copy()
        for k in ("AGENT_BOARD_URL", "AGENT_BOARD_TOKEN", "BOARD_CLI", "GH_TOKEN"):
            env.pop(k, None)
        for k in list(env.keys()):
            if k.startswith("WORKER_"):
                env.pop(k, None)
        env.update(extra)
        return env

    def _make_approved_claim(self, items: list[dict], *, body: str = "Install approved tool.") -> tuple[str, int, dict]:
        req = {"schema_version": 1, "target_worker": self.worker_id, "items": items}
        task = self.store.create_task(
            "Install card", body=body, acceptance="Tool works", role="backend", tier="notify",
            repo="org/repo", branch_name="feat/x", created_by="owner",
            install_request=req, install_requested_by="owner", install_requested_origin="human",
        )
        self.store.approve_install(task["id"], approver="owner", board_id=self.board_id)
        claim = self.store.claim_next(
            roles=["backend"], harness="custom", worker_id=self.worker_id,
            bound_worker_id=self.worker_id, supports_install_v1=True,
        )
        self.assertIsNotNone(claim)
        return task["id"], int(claim["run_id"]), claim

    def test_line_count_budgets_and_bash_syntax(self) -> None:
        self.assertLessEqual(len(WORKER_SH.read_text(encoding="utf-8").splitlines()), 600)
        self.assertLess(len(SANDBOX_SH.read_text(encoding="utf-8").splitlines()), 350)
        self.assertLess(len(EXEC_PY.read_text(encoding="utf-8").splitlines()), 350)
        self.assertLess(len(HELPER_PY.read_text(encoding="utf-8").splitlines()), 350)
        for sc in sorted((REPO_DIR / "scripts").glob("*.sh")) + sorted((REPO_DIR / "adapters").glob("*.sh")):
            r = subprocess.run(["bash", "-n", str(sc)], capture_output=True, text=True, check=False)
            self.assertEqual(r.returncode, 0, f"bash -n failed on {sc}: {r.stderr}")

    def test_worker_token_scrub_nnp_prompt_and_heartbeat_cap(self) -> None:
        task = self.store.create_task("Check scrub and prompt", body="Untrusted body", role="backend", tier="notify")
        capture = self.root / "capture.json"
        prompt_copy = self.root / "prompt.txt"
        probe = _write_exe(
            self.root / "probe.py",
            f"import json, os, pathlib\n"
            f"nnp = [l for l in pathlib.Path('/proc/self/status').read_text().splitlines() if l.startswith('NoNewPrivs:')]\n"
            f"pathlib.Path({str(capture)!r}).write_text(json.dumps({{'has_tok': 'AGENT_BOARD_TOKEN' in os.environ, "
            f"'has_wtok': 'WORKER_BOARD_TOKEN' in os.environ, 'nnp': nnp[0] if nnp else ''}}))\n",
        )
        cmd = f'{sys.executable} "{probe}"; cp "$PROMPT_FILE" "{prompt_copy}"; "$BOARD_CLI" complete "$CARD_ID" --run-id "$RUN_ID" --evidence "done"'
        env = self._clean_env(
            HOME=str(self.root / "home"),
            AGENT_BOARD_CONFIG=str(self.root / "no-cfg.json"),
            XDG_CONFIG_HOME=str(self.root / "cfg"),
            XDG_STATE_HOME=str(self.root / "state"),
            XDG_RUNTIME_DIR=str(self.root),
            AGENT_BOARD_URL=self.base,
            AGENT_BOARD_TOKEN=self.worker_tok,
            WORKER_ID=self.worker_id,
            WORKER_HARNESS="custom",
            WORKER_ROLES="backend",
            MIN_MEM_MB="1",
            CUSTOM_AGENT_CMD=cmd,
        )
        r = subprocess.run(["bash", str(WORKER_SH)], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.store.get_task_detail(task["id"])["task"]["status"], "done")

        cap = json.loads(capture.read_text(encoding="utf-8"))
        self.assertFalse(cap["has_tok"], "AGENT_BOARD_TOKEN leaked into adapter environ")
        self.assertFalse(cap["has_wtok"], "WORKER_BOARD_TOKEN leaked into adapter environ")
        if shutil.which("setpriv"):
            self.assertIn("1", cap["nnp"], f"Expected NoNewPrivs: 1, got {cap['nnp']!r}")

        ptxt = prompt_copy.read_text(encoding="utf-8")
        self.assertIn(f"BEGIN UNTRUSTED CARD DATA ({task['id']})", ptxt)
        self.assertIn(f"END UNTRUSTED CARD DATA ({task['id']})", ptxt)
        self.assertIn("uv sync --frozen --only-binary :all:", ptxt)
        self.assertIn("npm ci --ignore-scripts", ptxt)
        self.assertIn("email addresses", ptxt)
        self.assertIn("query strings", ptxt)

        worker = next(w for w in self.store.list_workers() if w["id"] == self.worker_id)
        meta = worker.get("meta") or {}
        if isinstance(meta, str):
            meta = json.loads(meta)
        self.assertTrue(meta.get("supports_install_v1"), f"Worker meta missing supports_install_v1: {worker}")

    def test_sandbox_systemd_argv_and_s14_admin_hook(self) -> None:
        fake_bin = self.root / "fakebin"
        fake_bin.mkdir()
        sd_log = self.root / "sd_args.json"
        _write_exe(
            fake_bin / "systemd-run",
            f"#!/usr/bin/env python3\nimport json, sys\n"
            f"if sys.argv[-1] == 'true': raise SystemExit(0)\n"
            f"open({str(sd_log)!r}, 'w').write(json.dumps(sys.argv[1:]))\n",
        )
        home_dir = self.root / "realhome"
        work_dir = self.root / "work"
        scratch_dir = self.root / "scratch"
        for d in (home_dir, work_dir, scratch_dir):
            d.mkdir(parents=True, exist_ok=True)
        run_cli = scratch_dir / "agent-board"
        _write_exe(run_cli, "#!/usr/bin/env bash\nexit 0\n")
        adapter = self.root / "noop.sh"
        _write_exe(adapter, "#!/usr/bin/env bash\nexit 0\n")

        # Note: use non-/tmp HOME check via mocked values in PATH test
        env = self._clean_env(
            PATH=f"{fake_bin}:/usr/bin:/bin",
            HOME=str(home_dir),
            REPO_DIR=str(REPO_DIR),
            LOG_DIR=str(self.root / "logs"),
            RUN_SCRATCH_DIR=str(scratch_dir),
            RUN_BOARD_CLI=str(run_cli),
            AGENT_BOARD_TOKEN="abt_must_not_leak",
            WORKER_BOARD_TOKEN="abt_must_not_leak",
            WORKER_SANDBOX_MODE="systemd",
            PYTHON_BIN=sys.executable,
            CARD_ID="t_test",
            CARD_ADMIN_GRANTED="0",
        )
        r = subprocess.run(
            ["bash", "-c", f'source "{SANDBOX_SH}"; run_adapter_sandboxed "{adapter}" "{work_dir}"'],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        args = json.loads(sd_log.read_text(encoding="utf-8"))
        self.assertIn("NoNewPrivileges=yes", args)
        self.assertIn("ProtectSystem=full", args)
        self.assertIn(f"ReadOnlyPaths=-{home_dir}/.local/bin", args)
        self.assertIn(f"ReadOnlyPaths=-{home_dir}/.config/systemd", args)
        self.assertIn(f"InaccessiblePaths=-{home_dir}/.config/agent-board", args)
        self.assertIn(f"InaccessiblePaths=-{home_dir}/.ssh", args)
        self.assertTrue(any(a.startswith("InaccessiblePaths=-/run/user/") and a.endswith("/bus") for a in args))
        self.assertFalse(any("AGENT_BOARD_TOKEN=" in a for a in args), args)
        self.assertFalse(any("WORKER_BOARD_TOKEN=" in a for a in args), args)

        # Verify PrivateTmp=yes is enabled when paths are not under /tmp
        env_nt = dict(env, HOME="/home/example", LOG_DIR="/var/log/ab", RUN_SCRATCH_DIR="/var/lib/ab/s")
        r_nt = subprocess.run(
            ["bash", "-c", f'source "{SANDBOX_SH}"; run_adapter_sandboxed "{adapter}" "/srv/work"'],
            env=env_nt, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_nt.returncode, 0, r_nt.stderr)
        self.assertIn("PrivateTmp=yes", json.loads(sd_log.read_text(encoding="utf-8")))

        # Verify S14 CARD_ADMIN_GRANTED=1 bypasses systemd-run while still scrubbing token
        tok_out = self.root / "s14_env.txt"
        s14_adapter = _write_exe(self.root / "s14.sh", f'#!/usr/bin/env bash\necho "${{AGENT_BOARD_TOKEN:-UNSET}}:${{WORKER_BOARD_TOKEN:-UNSET}}" > "{tok_out}"\n')
        sd_log.unlink()
        env_s14 = dict(env, CARD_ADMIN_GRANTED="1")
        r_s14 = subprocess.run(
            ["bash", "-c", f'source "{SANDBOX_SH}"; run_adapter_sandboxed "{s14_adapter}" "{work_dir}"'],
            env=env_s14, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_s14.returncode, 0, r_s14.stderr)
        self.assertFalse(sd_log.exists(), "S14 admin card should bypass NoNewPrivileges sandbox")
        self.assertEqual(tok_out.read_text(encoding="utf-8").strip(), "UNSET:UNSET")

    def test_disk_check_and_hash_mismatch(self) -> None:
        tid1, rid1, claim1 = self._make_approved_claim(
            [{"source": "pypi", "package": "ruff", "version": "0.8.0", "sudo": False, "why": "Lint"}]
        )
        cf1 = self.root / "c1.json"
        cf1.write_text(json.dumps(claim1), encoding="utf-8")
        r1 = subprocess.run(
            [sys.executable, str(EXEC_PY), "--claim-file", str(cf1), "--board-url", self.base, "--worker-id", self.worker_id, "--run-id", str(rid1), "--min-disk-mib", "999999999"],
            env=self._clean_env(AGENT_BOARD_TOKEN=self.worker_tok), capture_output=True, text=True, check=False,
        )
        self.assertEqual(r1.returncode, 20, r1.stderr)
        t1 = self.store.get_task_detail(tid1)["task"]
        self.assertEqual(t1["status"], "blocked")
        self.assertEqual(t1["block_kind"], "capability")
        self.assertEqual(self.store.list_install_runs(task_id=tid1)["install_runs"], [])

        tid2, rid2, claim2 = self._make_approved_claim(
            [{"source": "pypi", "package": "ruff", "version": "0.8.0", "sudo": False, "why": "Lint"}]
        )
        claim2["body"] = "TAMPERED BODY!"
        cf2 = self.root / "c2.json"
        cf2.write_text(json.dumps(claim2), encoding="utf-8")
        r2 = subprocess.run(
            [sys.executable, str(EXEC_PY), "--claim-file", str(cf2), "--board-url", self.base, "--worker-id", self.worker_id, "--run-id", str(rid2), "--min-disk-mib", "1"],
            env=self._clean_env(AGENT_BOARD_TOKEN=self.worker_tok), capture_output=True, text=True, check=False,
        )
        self.assertEqual(r2.returncode, 30, r2.stderr)
        t2 = self.store.get_task_detail(tid2)["task"]
        self.assertEqual(t2["status"], "blocked")
        self.assertEqual(t2["block_kind"], "needs_input")
        runs2 = self.store.list_install_runs(task_id=tid2)["install_runs"]
        self.assertEqual(runs2[0]["outcome"], "install_security_failed")

    def test_pypi_npm_collision_and_failure(self) -> None:
        sysbin = self.root / "sysbin"
        sysbin.mkdir()
        uv_log = self.root / "uv.json"
        npm_log = self.root / "npm.json"
        _write_exe(
            sysbin / "uv",
            f"#!{sys.executable}\nimport json, os, pathlib, sys\n"
            f"open({str(uv_log)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'cwd': os.getcwd(), 'tok': 'AGENT_BOARD_TOKEN' in os.environ, 'gh': 'GH_TOKEN' in os.environ}}))\n"
            f"b = pathlib.Path(os.environ['UV_TOOL_BIN_DIR']) / ('git' if 'shadow' in sys.argv[-1] else 'mytool')\n"
            f"b.write_text('#!/bin/sh\\necho mytool-ok\\n'); b.chmod(0o755)\n"
            f"if 'failpkg' in sys.argv[-1]: raise SystemExit(42)\n",
        )
        _write_exe(
            sysbin / "npm",
            f"#!{sys.executable}\nimport json, os, pathlib, sys\n"
            f"open({str(npm_log)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'cwd': os.getcwd(), 'usercfg': os.environ.get('NPM_CONFIG_USERCONFIG'), 'tok': 'AGENT_BOARD_TOKEN' in os.environ}}))\n"
            f"pref = pathlib.Path(sys.argv[sys.argv.index('--prefix') + 1])\n"
            f"nb = pref / 'node_modules' / '.bin'; nb.mkdir(parents=True, exist_ok=True)\n"
            f"b = nb / 'mycli'; b.write_text('#!/bin/sh\\necho npm-ok\\n'); b.chmod(0o755)\n",
        )
        tools_dir = self.root / "tools"
        base_env = self._clean_env(AGENT_BOARD_TOKEN=self.worker_tok, GH_TOKEN="ghp_secret", AGENT_BOARD_INSTALL_SYS_BIN_DIRS=str(sysbin))

        # PyPI + npm happy path
        tid, rid, claim = self._make_approved_claim([
            {"source": "pypi", "package": "mytool", "version": "1.2.3", "sudo": False, "why": "CLI"},
            {"source": "npm", "package": "mycli", "version": "2.0.0", "sudo": False, "why": "JS CLI"},
        ])
        cf = self.root / "c_ok.json"
        cf.write_text(json.dumps(claim), encoding="utf-8")
        r = subprocess.run(
            [sys.executable, str(EXEC_PY), "--claim-file", str(cf), "--board-url", self.base, "--worker-id", self.worker_id, "--run-id", str(rid), "--tools-dir", str(tools_dir), "--min-disk-mib", "1"],
            env=base_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        uv_d = json.loads(uv_log.read_text())
        self.assertEqual(uv_d["cwd"], "/tmp")
        self.assertFalse(uv_d["tok"])
        self.assertFalse(uv_d["gh"])
        self.assertIn("--only-binary", uv_d["argv"])
        self.assertIn("--no-config", uv_d["argv"])
        npm_d = json.loads(npm_log.read_text())
        self.assertIn("--ignore-scripts", npm_d["argv"])
        self.assertEqual(npm_d["usercfg"], "/dev/null")
        self.assertFalse(npm_d["tok"])
        self.assertTrue((tools_dir / "bin/mytool").exists())
        self.assertTrue((tools_dir / "bin/mycli").is_symlink())
        self.assertEqual(self.store.list_install_runs(task_id=tid)["install_runs"][0]["status"], "completed")

        # Binary collision rejected
        tid_col, rid_col, claim_col = self._make_approved_claim([{"source": "pypi", "package": "shadowpkg", "version": "0.1.0", "sudo": False, "why": "Test"}])
        cf_col = self.root / "c_col.json"
        cf_col.write_text(json.dumps(claim_col), encoding="utf-8")
        rc = subprocess.run(
            [sys.executable, str(EXEC_PY), "--claim-file", str(cf_col), "--board-url", self.base, "--worker-id", self.worker_id, "--run-id", str(rid_col), "--tools-dir", str(tools_dir), "--min-disk-mib", "1"],
            env=base_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(rc.returncode, 30, rc.stderr)
        self.assertFalse((tools_dir / "bin/git").exists())
        self.assertEqual(self.store.get_task_detail(tid_col)["task"]["block_kind"], "needs_input")

        # Non-zero package exit -> blocked/capability
        tid_f, rid_f, claim_f = self._make_approved_claim([{"source": "pypi", "package": "failpkg", "version": "0.1.0", "sudo": False, "why": "Test"}])
        cf_f = self.root / "c_fail.json"
        cf_f.write_text(json.dumps(claim_f), encoding="utf-8")
        rf = subprocess.run(
            [sys.executable, str(EXEC_PY), "--claim-file", str(cf_f), "--board-url", self.base, "--worker-id", self.worker_id, "--run-id", str(rid_f), "--tools-dir", str(tools_dir), "--min-disk-mib", "1"],
            env=base_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(rf.returncode, 20, rf.stderr)
        self.assertEqual(self.store.get_task_detail(tid_f)["task"]["block_kind"], "capability")

    def test_vendor_archive_verify_oversize_and_traversal(self) -> None:
        sysbin = self.root / "sysbin_v"
        sysbin.mkdir()
        good_tar = self.root / "good.tar.gz"
        good_sha = _make_tar_gz(good_tar, {"pkg/vtool": b"#!/bin/sh\necho ok\n", "pkg/setup.sh": b"echo bad\n"})
        bad_src = self.root / "source.bin"
        _write_exe(
            sysbin / "curl",
            f"#!{sys.executable}\nimport shutil, sys\nout = sys.argv[sys.argv.index('--output') + 1]\nshutil.copy2({str(bad_src)!r}, out)\n",
        )
        tools_dir = self.root / "tools_v"
        env = self._clean_env(AGENT_BOARD_TOKEN=self.worker_tok, AGENT_BOARD_INSTALL_SYS_BIN_DIRS=str(sysbin))

        # Happy path
        shutil.copy2(good_tar, bad_src)
        tid, rid, claim = self._make_approved_claim([{
            "source": "vendor_archive", "package": "vtool", "version": "1.0.0", "sudo": False, "why": "Vendor bin",
            "url": "https://github.com/org/repo/releases/download/v1.0.0/vtool.tar.gz",
            "artifact_sha256": good_sha, "extract_binaries": ["vtool"],
        }])
        cf = self.root / "v_ok.json"
        cf.write_text(json.dumps(claim), encoding="utf-8")
        r = subprocess.run(
            [sys.executable, str(EXEC_PY), "--claim-file", str(cf), "--board-url", self.base, "--worker-id", self.worker_id, "--run-id", str(rid), "--tools-dir", str(tools_dir), "--min-disk-mib", "1"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((tools_dir / "bin/vtool").is_file())
        self.assertFalse((tools_dir / "bin/setup.sh").exists())

        # SHA-256 mismatch
        bad_src.write_bytes(b"corrupted bytes")
        tid_b, rid_b, claim_b = self._make_approved_claim([{
            "source": "vendor_archive", "package": "vtool2", "version": "1.0.0", "sudo": False, "why": "Bad sha",
            "url": "https://github.com/org/repo/releases/download/v1.0.0/vtool2.tar.gz",
            "artifact_sha256": good_sha, "extract_binaries": ["vtool2"],
        }])
        cf_b = self.root / "v_bad.json"
        cf_b.write_text(json.dumps(claim_b), encoding="utf-8")
        rb = subprocess.run(
            [sys.executable, str(EXEC_PY), "--claim-file", str(cf_b), "--board-url", self.base, "--worker-id", self.worker_id, "--run-id", str(rid_b), "--tools-dir", str(tools_dir), "--min-disk-mib", "1"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(rb.returncode, 30, rb.stderr)
        self.assertEqual(self.store.get_task_detail(tid_b)["task"]["block_kind"], "needs_input")

        # Oversize (>100 MiB)
        with bad_src.open("wb") as fh:
            fh.truncate(104857601)
        tid_o, rid_o, claim_o = self._make_approved_claim([{
            "source": "vendor_archive", "package": "vbig", "version": "1.0.0", "sudo": False, "why": "Too big",
            "url": "https://github.com/org/repo/releases/download/v1.0.0/vbig.tar.gz",
            "artifact_sha256": "b" * 64, "extract_binaries": ["vbig"],
        }])
        cf_o = self.root / "v_big.json"
        cf_o.write_text(json.dumps(claim_o), encoding="utf-8")
        ro = subprocess.run(
            [sys.executable, str(EXEC_PY), "--claim-file", str(cf_o), "--board-url", self.base, "--worker-id", self.worker_id, "--run-id", str(rid_o), "--tools-dir", str(tools_dir), "--min-disk-mib", "1"],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(ro.returncode, 20, ro.stderr)
        self.assertEqual(self.store.get_task_detail(tid_o)["task"]["block_kind"], "capability")

    def test_signed_apt_helper_and_sudo_install_flow(self) -> None:
        key_file = self.root / "signing.key"
        key_val = b"0123456789abcdef0123456789abcdef"
        key_file.write_bytes(key_val)
        key_file.chmod(0o600)
        consumed_db = self.root / "consumed.db"
        apt_log = self.root / "apt_calls.jsonl"
        fake_apt = _write_exe(
            self.root / "fake-apt-get",
            f"#!/usr/bin/env python3\nimport json, sys\nopen({str(apt_log)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')\n",
        )
        now = int(time.time())
        ticket = installs_mod.mint_install_ticket(
            db_path=self.db_path, board_id=self.board_id, task_id="t_1", run_id=1, worker_id=self.worker_id,
            approval_hash="a" * 64, items=[{"source": "apt", "package": "jq", "version": "distro-signed-current", "sudo": True}], now=now,
        )
        # Re-sign with our explicit test key
        import hmac as _hmac
        msg = b"agent-board:s13-ticket:v1\0" + json.dumps(ticket["payload"], sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        ticket["signature"] = _hmac.new(key_val, msg, hashlib.sha256).hexdigest()

        base_cmd = [sys.executable, str(HELPER_PY), "--ticket-stdin", "--key-file", str(key_file), "--consumed-db", str(consumed_db), "--apt-get", str(fake_apt), "--now", str(now)]
        ok = subprocess.run(base_cmd, input=json.dumps(ticket), capture_output=True, text=True, check=False)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        calls = [json.loads(ln) for ln in apt_log.read_text().splitlines()]
        self.assertEqual(calls, [["install", "-y", "--no-install-recommends", "--", "jq"]])

        # Replay rejected
        rep = subprocess.run(base_cmd, input=json.dumps(ticket), capture_output=True, text=True, check=False)
        self.assertNotEqual(rep.returncode, 0)
        self.assertIn("nonce_replayed", rep.stderr)
        self.assertEqual(len(apt_log.read_text().splitlines()), 1)

        # Expired rejected
        exp = subprocess.run([*base_cmd[:-1], str(now + 400)], input=json.dumps(ticket), capture_output=True, text=True, check=False)
        self.assertNotEqual(exp.returncode, 0)
        self.assertIn("expired", exp.stderr)

        # Bad signature / tampered package rejected
        tampered = json.loads(json.dumps(ticket))
        tampered["payload"]["nonce"] = "Z" * 32
        tampered["payload"]["apt_packages"] = [{"package": "curl", "version": "distro-signed-current"}]
        bad = subprocess.run(base_cmd, input=json.dumps(tampered), capture_output=True, text=True, check=False)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("bad_signature", bad.stderr)

        # Signed malformed package regex rejected
        evil = json.loads(json.dumps(ticket))
        evil["payload"]["nonce"] = "Y" * 32
        evil["payload"]["apt_packages"] = [{"package": "-oAPT::Update::Pre-Invoke=id", "version": "distro-signed-current"}]
        evil_msg = b"agent-board:s13-ticket:v1\0" + json.dumps(evil["payload"], sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
        evil["signature"] = _hmac.new(key_val, evil_msg, hashlib.sha256).hexdigest()
        evr = subprocess.run(base_cmd, input=json.dumps(evil), capture_output=True, text=True, check=False)
        self.assertNotEqual(evr.returncode, 0)
        self.assertIn("invalid_package", evr.stderr)

        # End-to-end worker-install-exec sudo apt with board's real signing key
        helper_wrap = _write_exe(
            self.root / "helper-wrap",
            f"#!/usr/bin/env bash\nexec {sys.executable} {HELPER_PY} --ticket-stdin --key-file {self.db_path.parent / 'install_signing.key'} --consumed-db {self.root / 'e2e_consumed.db'} --apt-get {fake_apt}\n",
        )
        tid_s, rid_s, claim_s = self._make_approved_claim([{"source": "apt", "package": "ripgrep", "version": "distro-signed-current", "sudo": True, "why": "Search"}])
        cf_s = self.root / "c_sudo.json"
        cf_s.write_text(json.dumps(claim_s), encoding="utf-8")
        rs = subprocess.run(
            [sys.executable, str(EXEC_PY), "--claim-file", str(cf_s), "--board-url", self.base, "--worker-id", self.worker_id, "--run-id", str(rid_s), "--helper-bin", str(helper_wrap), "--min-disk-mib", "1"],
            env=self._clean_env(AGENT_BOARD_TOKEN=self.worker_tok, AGENT_BOARD_INSTALL_HELPER_DIRECT="1"),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(rs.returncode, 0, rs.stderr)
        ir = self.store.list_install_runs(task_id=tid_s)["install_runs"][0]
        self.assertEqual(ir["status"], "completed")
        self.assertEqual(ir["sudo_used"], 1)

    def test_agent_worker_e2e_install_success_and_skip_llm_on_failure(self) -> None:
        sysbin = self.root / "sysbin_e2e"
        sysbin.mkdir()
        _write_exe(
            sysbin / "uv",
            f"#!{sys.executable}\nimport os, pathlib, sys\n"
            "if 'failnow' in sys.argv[-1]: raise SystemExit(1)\n"
            "b = pathlib.Path(os.environ['UV_TOOL_BIN_DIR']) / 'e2etool'\n"
            "b.write_text('#!/bin/sh\\necho e2e-ok\\n'); b.chmod(0o755)\n",
        )
        tools_dir = self.root / "e2e_tools"
        marker = self.root / "llm_ran.txt"
        probe_e2e = _write_exe(
            self.root / "probe_e2e.py",
            f"import json, os, pathlib\n"
            f"pathlib.Path({str(marker)!r}).write_text(json.dumps({{'path': os.environ['PATH'], 'tok': 'AGENT_BOARD_TOKEN' in os.environ}}))\n",
        )
        cmd = f'{sys.executable} "{probe_e2e}"; "$BOARD_CLI" complete "$CARD_ID" --run-id "$RUN_ID" --evidence "ok"'
        req_ok = {"schema_version": 1, "target_worker": self.worker_id, "items": [{"source": "pypi", "package": "e2etool", "version": "1.0.0", "sudo": False, "why": "Test"}]}
        t_ok = self.store.create_task("E2E install ok", role="backend", tier="notify", created_by="owner", install_request=req_ok, install_requested_by="owner", install_requested_origin="human")
        self.store.approve_install(t_ok["id"], approver="owner", board_id=self.board_id)

        env = self._clean_env(
            HOME=str(self.root / "home"),
            AGENT_BOARD_CONFIG=str(self.root / "no-cfg.json"),
            XDG_CONFIG_HOME=str(self.root / "cfg"),
            XDG_STATE_HOME=str(self.root / "state"),
            XDG_RUNTIME_DIR=str(self.root),
            AGENT_BOARD_URL=self.base,
            AGENT_BOARD_TOKEN=self.worker_tok,
            AGENT_BOARD_TOOLS_DIR=str(tools_dir),
            AGENT_BOARD_INSTALL_SYS_BIN_DIRS=str(sysbin),
            AGENT_BOARD_MIN_INSTALL_DISK_MIB="1",
            WORKER_ID=self.worker_id,
            WORKER_HARNESS="custom",
            WORKER_ROLES="backend",
            MIN_MEM_MB="1",
            CUSTOM_AGENT_CMD=cmd,
        )
        r_ok = subprocess.run(["bash", str(WORKER_SH)], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertEqual(self.store.get_task_detail(t_ok["id"])["task"]["status"], "done")
        llm_info = json.loads(marker.read_text())
        self.assertFalse(llm_info["tok"])
        self.assertTrue(llm_info["path"].endswith(f":{tools_dir / 'bin'}"), f"tools/bin must be appended at END of PATH: {llm_info['path']}")

        # Failure path: LLM adapter must NEVER run
        marker.unlink()
        req_f = {"schema_version": 1, "target_worker": self.worker_id, "items": [{"source": "pypi", "package": "failnow", "version": "1.0.0", "sudo": False, "why": "Test"}]}
        t_f = self.store.create_task("E2E install fail", role="backend", tier="notify", created_by="owner", install_request=req_f, install_requested_by="owner", install_requested_origin="human")
        self.store.approve_install(t_f["id"], approver="owner", board_id=self.board_id)
        r_f = subprocess.run(["bash", str(WORKER_SH)], env=env, capture_output=True, text=True, check=False)
        self.assertEqual(r_f.returncode, 0, r_f.stderr)
        self.assertFalse(marker.exists(), "LLM adapter must NOT run when pre-LLM install fails")
        t_f_after = self.store.get_task_detail(t_f["id"])["task"]
        self.assertEqual(t_f_after["status"], "blocked")
        self.assertEqual(t_f_after["block_kind"], "capability")


if __name__ == "__main__":
    unittest.main()
