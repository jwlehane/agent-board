"""v1.3.0 tests: WAL-safe update.sh rollback, updater notes/mode, worker autoupdate, timer, bootstrap, packaging & drift."""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from board import updater  # noqa: E402


class TestUpdatesAndDistributionV130(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _init_git_pair(self) -> tuple[Path, Path]:
        remote = self.root / "remote.git"
        work = self.root / "work"
        subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
        subprocess.run(["git", "init", "-b", "main", str(work)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(work), "config", "user.name", "Test User"], check=True)
        subprocess.run(["git", "-C", str(work), "remote", "add", "origin", str(remote)], check=True)
        (work / "scripts").mkdir(parents=True)
        shutil.copy2(REPO_DIR / "update.sh", work / "update.sh")
        shutil.copy2(REPO_DIR / "scripts/worker-autoupdate.sh", work / "scripts/worker-autoupdate.sh")
        (work / "scripts/agent-board").write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        (work / "scripts/agent-board").chmod(0o755)
        (work / "version.txt").write_text("1.0.0\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(work), "add", "-A"], check=True)
        subprocess.run(["git", "-C", str(work), "commit", "-m", "v1.0.0"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(work), "tag", "v1.0.0"], check=True)
        subprocess.run(["git", "-C", str(work), "push", "-u", "origin", "main", "--tags"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(remote), "symbolic-ref", "HEAD", "refs/heads/main"], check=True, capture_output=True)

        # Clone updater source to publish v1.1.0 to remote
        pub = self.root / "pub"
        subprocess.run(["git", "clone", "-b", "main", str(remote), str(pub)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(pub), "config", "user.email", "test@example.com"], check=True)
        subprocess.run(["git", "-C", str(pub), "config", "user.name", "Test User"], check=True)
        (pub / "version.txt").write_text("1.1.0\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(pub), "add", "version.txt"], check=True)
        subprocess.run(["git", "-C", str(pub), "commit", "-m", "v1.1.0"], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(pub), "tag", "v1.1.0"], check=True)
        subprocess.run(["git", "-C", str(pub), "push", "origin", "main", "--tags"], check=True, capture_output=True)
        return remote, work

    def test_updater_caches_release_notes_and_detects_install_mode(self) -> None:
        cache_dir = self.root / "cache"
        fake_release = {
            "latest": "1.4.0",
            "url": "https://github.com/jwlehane/agent-board/releases/tag/v1.4.0",
            "release_name": "v1.4.0 — Faster Updates",
            "notes": "### Highlights\n- One-click update notes",
        }
        with patch.dict(os.environ, {"AGENT_BOARD_INSTALL_MODE": "docker"}, clear=False):
            mode = updater.detect_install_mode()
            self.assertEqual(mode["mode"], "docker")
            self.assertIn("docker compose pull", mode["command"])

        with patch.dict(os.environ, {"AGENT_BOARD_INSTALL_MODE": "desk"}, clear=False):
            mode = updater.detect_install_mode()
            self.assertEqual(mode["mode"], "desk")
            self.assertIn("install.sh --profile desk", mode["command"])

        with patch.dict(os.environ, {"AGENT_BOARD_INSTALL_MODE": "git"}, clear=False):
            with patch.object(updater, "_fetch_latest_from_github", return_value=fake_release) as m_fetch:
                res1 = updater.check_for_update("1.3.0", cache_dir=cache_dir)
                self.assertTrue(res1["update_available"])
                self.assertEqual(res1["release_name"], "v1.4.0 — Faster Updates")
                self.assertIn("One-click update notes", res1["notes"])
                self.assertEqual(res1["install_mode"], "git")
                self.assertEqual(m_fetch.call_count, 1)

                # Second call serves release notes from 24h cache without hitting GitHub
                res2 = updater.check_for_update("1.3.0", cache_dir=cache_dir)
                self.assertEqual(m_fetch.call_count, 1)
                self.assertEqual(res2["notes"], res1["notes"])
                self.assertTrue(res2["update_available"])

    def test_update_sh_dry_run_tagged_backup_and_auto_rollback(self) -> None:
        _, work = self._init_git_pair()
        db_path = self.root / "board.db"
        conn = sqlite3.connect(db_path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE t (v TEXT)")
        conn.execute("INSERT INTO t VALUES ('before')")
        conn.commit()
        conn.close()

        env = {
            **os.environ,
            "AGENT_BOARD_SKIP_SYSTEMCTL": "1",
            "AGENT_BOARD_SKIP_DOCTOR": "1",
            "AGENT_BOARD_HEALTH_RETRIES": "1",
        }
        dry = subprocess.run(
            ["bash", str(work / "update.sh"), "--tagged", "--dry-run", "--db", str(db_path)],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("agent-board update --dry-run", dry.stdout)
        self.assertEqual((work / "version.txt").read_text().strip(), "1.0.0")

        # Failed health check triggers rollback of both git HEAD and SQLite backup
        fail_upd = subprocess.run(
            [
                "bash", str(work / "update.sh"), "--tagged",
                "--db", str(db_path),
                "--health-url", "http://127.0.0.1:9/health",
            ],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(fail_upd.returncode, 0)
        self.assertIn("rolled back", fail_upd.stderr.lower())
        self.assertEqual((work / "version.txt").read_text().strip(), "1.0.0")
        backups = list(self.root.glob("board.db.bak-pre-update-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].stat().st_mode & 0o777, 0o600)

        # Clean tagged update succeeds without health URL failure
        ok_upd = subprocess.run(
            ["bash", str(work / "update.sh"), "--tagged", "--db", str(db_path)],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(ok_upd.returncode, 0, ok_upd.stdout + ok_upd.stderr)
        self.assertEqual((work / "version.txt").read_text().strip(), "1.1.0")

    def test_worker_autoupdate_clean_dirty_and_throttle(self) -> None:
        _, work = self._init_git_pair()
        stamp = self.root / "stamp"
        base_env = {**os.environ, "AGENT_BOARD_AUTOUPDATE_STAMP": str(stamp), "WORKER_AUTO_UPDATE_CHANNEL": "tagged"}

        # Dirty working tree must skip cleanly
        (work / "dirty.tmp").write_text("local edit", encoding="utf-8")
        r_dirty = subprocess.run(["bash", str(work / "scripts/worker-autoupdate.sh")], env=base_env, capture_output=True, text=True)
        self.assertEqual(r_dirty.returncode, 0)
        self.assertIn("local changes", r_dirty.stdout)
        self.assertEqual((work / "version.txt").read_text().strip(), "1.0.0")
        (work / "dirty.tmp").unlink()

        # Recent stamp throttles update
        stamp.write_text(str(int(time.time())), encoding="utf-8")
        r_thr = subprocess.run(["bash", str(work / "scripts/worker-autoupdate.sh")], env=base_env, capture_output=True, text=True)
        self.assertEqual(r_thr.returncode, 0)
        self.assertEqual((work / "version.txt").read_text().strip(), "1.0.0")

        # Expired stamp updates cleanly to v1.1.0
        stamp.write_text("0", encoding="utf-8")
        r_ok = subprocess.run(["bash", str(work / "scripts/worker-autoupdate.sh")], env=base_env, capture_output=True, text=True)
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertEqual((work / "version.txt").read_text().strip(), "1.1.0")

    def test_autoupdate_timer_and_bootstrap_dry_run(self) -> None:
        unit_dir = self.root / "units"
        r_en = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/autoupdate.sh"), "enable", "--schedule", "weekly", "--unit-dir", str(unit_dir), "--no-systemctl"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_en.returncode, 0, r_en.stderr)
        self.assertTrue((unit_dir / "agent-board-autoupdate.service").is_file())
        tmr = (unit_dir / "agent-board-autoupdate.timer").read_text(encoding="utf-8")
        self.assertIn("OnCalendar=Sun 03:30:00", tmr)

        r_st = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/autoupdate.sh"), "status", "--unit-dir", str(unit_dir), "--no-systemctl"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_st.returncode, 0)
        self.assertIn("installed", r_st.stdout)

        r_dis = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/autoupdate.sh"), "disable", "--unit-dir", str(unit_dir), "--no-systemctl"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_dis.returncode, 0)
        self.assertFalse((unit_dir / "agent-board-autoupdate.timer").exists())

        r_boot = subprocess.run(
            ["bash", str(REPO_DIR / "scripts/bootstrap.sh"), "--dry-run", "--version", "v1.3.0"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_boot.returncode, 0, r_boot.stderr)
        self.assertIn("version: v1.3.0", r_boot.stdout)

    def test_packaging_container_and_release_workflow_metadata(self) -> None:
        pyproject = tomllib.loads((REPO_DIR / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["name"], "agent-board")
        self.assertEqual(pyproject["project"]["version"], "1.3.0")
        self.assertEqual(pyproject["project"]["dependencies"], [])
        self.assertIn("agent-board", pyproject["project"]["scripts"])
        self.assertIn("agent-board-mcp", pyproject["project"]["scripts"])

        dockerfile = (REPO_DIR / "Dockerfile").read_text(encoding="utf-8")
        self.assertIn("HEALTHCHECK", dockerfile)
        self.assertIn("USER agentboard", dockerfile)
        self.assertIn("AGENT_BOARD_INSTALL_MODE=docker", dockerfile)

        compose = (REPO_DIR / "docker-compose.yml").read_text(encoding="utf-8")
        self.assertIn("ghcr.io/jwlehane/agent-board:latest", compose)
        self.assertIn("agent_board_data:/data", compose)

        rel_wf = (REPO_DIR / ".github/workflows/release.yml").read_text(encoding="utf-8")
        self.assertIn("checksums.txt", rel_wf)
        self.assertIn("ghcr.io", rel_wf)

    def test_frontend_version_drift_badges_in_node(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node not installed")
        ui_url = (REPO_DIR / "board/web/ui-utils.js").as_uri()
        script = f"""
import assert from 'node:assert/strict';
import {{ compareSemver, renderWorkerMetaPills }} from {json.dumps(ui_url)};

assert.equal(compareSemver('1.2.0', '1.3.0'), -1);
assert.equal(compareSemver('v1.3.0', '1.3.0'), 0);
assert.equal(compareSemver('1.3.1', '1.3.0'), 1);

const behind = renderWorkerMetaPills({{ worker_version: '1.1.0' }}, '1.3.0');
assert.match(behind, /data-tone="warn"/);
assert.match(behind, /v1\\.1\\.0 · update/);

const current = renderWorkerMetaPills({{ worker_version: '1.3.0' }}, '1.3.0');
assert.match(current, /data-tone="ok"/);
assert.match(current, /v1\\.3\\.0/);
"""
        proc = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"Node drift badge check failed:\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
