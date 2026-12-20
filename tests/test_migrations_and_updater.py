"""Unit & integration tests for SQLite migrations, update checker, update.sh, and CLI onboarding."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError, URLError

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board import cli as board_cli  # noqa: E402
from board.migrations import MIGRATIONS, run_migrations  # noqa: E402
from board.store import SCHEMA_PATH, BoardStore  # noqa: E402
from board.updater import check_for_update, parse_semver  # noqa: E402


LEGACY_WORKERS_SQL = """
CREATE TABLE workers (
    id TEXT PRIMARY KEY,
    hostname TEXT NOT NULL,
    harness TEXT NOT NULL,
    roles_json TEXT NOT NULL DEFAULT '["general"]',
    fallbacks_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'idle',
    paused INTEGER NOT NULL DEFAULT 0,
    current_task_id TEXT,
    last_action TEXT NOT NULL DEFAULT '',
    last_action_at INTEGER,
    mem_avail_mb INTEGER,
    version TEXT NOT NULL DEFAULT '',
    started_at INTEGER NOT NULL,
    last_seen_at INTEGER NOT NULL,
    config_updated_at INTEGER NOT NULL DEFAULT 0
);
INSERT INTO workers(id, hostname, harness, started_at, last_seen_at)
VALUES ('legacy-worker', 'old-box', 'claude', 1700000000, 1700000000);
"""


class TestMigrationsAndUpdater(unittest.TestCase):
    def test_legacy_db_upgrade_creates_backup_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "board.db"

            # Create a legacy DB missing workers.agent_type and schema_migrations
            conn = sqlite3.connect(str(db_path))
            conn.executescript(LEGACY_WORKERS_SQL)
            conn.commit()
            conn.close()

            expected_versions = [m[0] for m in MIGRATIONS]
            # Dry-run must leave DB completely untouched
            before_bytes = db_path.read_bytes()
            dry = run_migrations(db_path, SCHEMA_PATH, dry_run=True)
            self.assertEqual(dry["current_version"], 0)
            self.assertEqual([m["version"] for m in dry["pending"]], expected_versions)
            self.assertEqual(dry["applied"], [])
            self.assertIsNone(dry["backup_path"])
            self.assertEqual(db_path.read_bytes(), before_bytes)
            self.assertEqual(list(root.glob("board.db.bak-*")), [])

            # Real migration creates pre-migration backup, adds agent_type, populates schema_migrations
            res = run_migrations(db_path, SCHEMA_PATH, dry_run=False)
            self.assertEqual(res["current_version"], MIGRATIONS[-1][0])
            self.assertEqual(res["pending"], [])
            self.assertEqual([m["version"] for m in res["applied"]], expected_versions)
            self.assertIsNotNone(res["backup_path"])
            backup = Path(res["backup_path"])
            self.assertTrue(backup.is_file())
            self.assertIn(".bak-v0-", backup.name)

            # Verify column & schema_migrations rows & preserved legacy worker row
            conn = sqlite3.connect(str(db_path))
            cols = {r[1] for r in conn.execute("PRAGMA table_info(workers)").fetchall()}
            self.assertIn("agent_type", cols)
            row = conn.execute("SELECT id, agent_type FROM workers WHERE id='legacy-worker'").fetchone()
            self.assertEqual(row, ("legacy-worker", "cli"))
            mig_rows = conn.execute("SELECT version, name FROM schema_migrations ORDER BY version").fetchall()
            self.assertEqual(mig_rows, [(m[0], m[1]) for m in MIGRATIONS])
            conn.close()

            # Second run is idempotent and creates NO extra backup
            res2 = run_migrations(db_path, SCHEMA_PATH, dry_run=False)
            self.assertEqual(res2["current_version"], MIGRATIONS[-1][0])
            self.assertEqual(res2["pending"], [])
            self.assertEqual(res2["applied"], [])
            self.assertIsNone(res2["backup_path"])
            self.assertEqual(len(list(root.glob("board.db.bak-*"))), 1)

            # BoardStore initialization against migrated DB works seamlessly
            store = BoardStore(db_path)
            workers = store.list_workers()
            self.assertEqual(len(workers), 1)
            self.assertEqual(workers[0]["agent_type"], "cli")

    def test_dry_run_on_nonexistent_db_does_not_create_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "new.db"
            res = run_migrations(db_path, SCHEMA_PATH, dry_run=True)
            self.assertFalse(db_path.exists())
            self.assertEqual(res["current_version"], 0)
            self.assertEqual(len(res["pending"]), len(MIGRATIONS))

    def test_parse_semver(self) -> None:
        self.assertEqual(parse_semver("0.1.0"), (0, 1, 0))
        self.assertEqual(parse_semver("v1.2.3"), (1, 2, 3))
        self.assertEqual(parse_semver("V2.10.4-rc1+build9"), (2, 10, 4))
        self.assertTrue(parse_semver("v0.2.0") > parse_semver("0.1.9"))
        self.assertFalse(parse_semver("0.1.0") > parse_semver("v0.1.0"))
        self.assertEqual(parse_semver(""), (0,))

    def test_updater_disabled_env_var(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"AGENT_BOARD_NO_UPDATE_CHECK": "1"}):
                with mock.patch("board.updater.urlopen") as mock_open:
                    res = check_for_update("0.1.0", cache_dir=Path(td))
                    self.assertFalse(res["checked"])
                    self.assertFalse(res["update_available"])
                    self.assertTrue(res["disabled"])
                    mock_open.assert_not_called()

    def test_updater_24h_cache_and_mocked_http(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td)
            fake_payload = json.dumps(
                {
                    "tag_name": "v0.3.0",
                    "html_url": "https://github.com/jwlehane/agent-board/releases/tag/v0.3.0",
                }
            ).encode("utf-8")

            fake_resp = mock.MagicMock()
            fake_resp.read.return_value = fake_payload
            fake_resp.__enter__.return_value = fake_resp
            fake_resp.__exit__.return_value = False

            env = {k: v for k, v in os.environ.items() if k != "AGENT_BOARD_NO_UPDATE_CHECK"}
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch("board.updater.urlopen", return_value=fake_resp) as mock_open:
                    # First call hits mocked GitHub API
                    res1 = check_for_update("0.1.0", cache_dir=cache_dir)
                    self.assertTrue(res1["checked"])
                    self.assertEqual(res1["current"], "0.1.0")
                    self.assertEqual(res1["latest"], "0.3.0")
                    self.assertTrue(res1["update_available"])
                    self.assertIn("v0.3.0", res1["url"])
                    self.assertEqual(mock_open.call_count, 1)

                    # Second call within 24h uses cache (no additional HTTP call)
                    res2 = check_for_update("0.1.0", cache_dir=cache_dir)
                    self.assertTrue(res2["update_available"])
                    self.assertEqual(mock_open.call_count, 1)

                    # If current version is already 0.3.0, cached result reflects up-to-date
                    res3 = check_for_update("0.3.0", cache_dir=cache_dir)
                    self.assertFalse(res3["update_available"])
                    self.assertEqual(mock_open.call_count, 1)

    def test_updater_tags_fallback_and_offline_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cache_dir = Path(td)
            tags_payload = json.dumps([{"name": "v0.2.5"}]).encode("utf-8")
            tags_resp = mock.MagicMock()
            tags_resp.read.return_value = tags_payload
            tags_resp.__enter__.return_value = tags_resp
            tags_resp.__exit__.return_value = False

            def side_effect(req, timeout=3):
                if "/releases/latest" in req.full_url:
                    raise HTTPError(req.full_url, 404, "Not Found", {}, None)
                return tags_resp

            env = {k: v for k, v in os.environ.items() if k != "AGENT_BOARD_NO_UPDATE_CHECK"}
            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch("board.updater.urlopen", side_effect=side_effect):
                    res = check_for_update("0.1.0", cache_dir=cache_dir, force=True)
                    self.assertTrue(res["checked"])
                    self.assertEqual(res["latest"], "0.2.5")
                    self.assertTrue(res["update_available"])

                # Offline fail-open
                with mock.patch("board.updater.urlopen", side_effect=URLError("offline")):
                    res_off = check_for_update("0.1.0", cache_dir=cache_dir, force=True)
                    self.assertFalse(res_off["checked"])
                    self.assertFalse(res_off["update_available"])

    def test_update_sh_bash_syntax(self) -> None:
        script = REPO_DIR / "update.sh"
        self.assertTrue(script.is_file())
        proc = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"bash -n failed on update.sh: {proc.stderr}")

    def test_cli_migrate_and_token_onboarding_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "board.db"
            tokens_path = root / "tokens.json"
            env = dict(os.environ)
            env["AGENT_BOARD_CONFIG"] = str(root / "nonexistent-worker.json")
            env["XDG_CONFIG_HOME"] = str(root / "cfg")
            env["AGENT_BOARD_TOKENS"] = str(tokens_path)
            env["AGENT_BOARD_NO_UPDATE_CHECK"] = "1"
            env.pop("AGENT_BOARD_URL", None)
            env.pop("AGENT_BOARD_TOKEN", None)

            # CLI migrate --dry-run
            r_dry = subprocess.run(
                [str(REPO_DIR / "scripts/agent-board"), "--db", str(db_path), "--json", "migrate", "--dry-run"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
            self.assertEqual(len(json.loads(r_dry.stdout)["pending"]), len(MIGRATIONS))

            # CLI migrate
            r_mig = subprocess.run(
                [str(REPO_DIR / "scripts/agent-board"), "--db", str(db_path), "--json", "migrate"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(r_mig.returncode, 0, r_mig.stderr)
            self.assertEqual(json.loads(r_mig.stdout)["current_version"], MIGRATIONS[-1][0])

            # CLI token issue (non-JSON) prints token + worker-install.sh onboarding command
            r_tok = subprocess.run(
                [
                    str(REPO_DIR / "scripts/agent-board"),
                    "--db",
                    str(db_path),
                    "token",
                    "issue",
                    "--roles",
                    "backend,general",
                    "--harness",
                    "claude",
                    "--label",
                    "macbook-claude",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )
            self.assertEqual(r_tok.returncode, 0, r_tok.stderr)
            lines = [ln for ln in r_tok.stdout.splitlines() if ln.strip()]
            self.assertTrue(lines[0].startswith("abt_"))
            self.assertIn("bash worker-install.sh", r_tok.stdout)
            self.assertIn("--worker-id macbook-claude", r_tok.stdout)
            self.assertIn("--role backend", r_tok.stdout)
            self.assertIn("--fallbacks general", r_tok.stdout)
            self.assertIn("--harness claude", r_tok.stdout)

    def test_cli_doctor_refresh_bypasses_update_cache(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db_path = root / "board.db"
            state_dir = root / "state"
            cache_dir = state_dir / "agent-board"
            cache_dir.mkdir(parents=True)
            (cache_dir / "update_check.json").write_text(
                json.dumps(
                    {
                        "repo": "jwlehane/agent-board",
                        "checked_at": int(time.time()),
                        "checked": True,
                        "latest": "0.10.0",
                        "url": "https://github.com/jwlehane/agent-board/releases/tag/v0.10.0",
                    }
                ),
                encoding="utf-8",
            )
            fake_resp = mock.MagicMock()
            fake_resp.read.return_value = json.dumps(
                {
                    "tag_name": "v9.9.9",
                    "html_url": "https://github.com/jwlehane/agent-board/releases/tag/v9.9.9",
                }
            ).encode("utf-8")
            fake_resp.__enter__.return_value = fake_resp
            fake_resp.__exit__.return_value = False

            env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("AGENT_BOARD_NO_UPDATE_CHECK", "AGENT_BOARD_URL", "AGENT_BOARD_TOKEN")
            }
            env["XDG_STATE_HOME"] = str(state_dir)
            env["AGENT_BOARD_CONFIG"] = str(root / "no-worker.json")
            env["AGENT_BOARD_TOKENS"] = str(root / "tokens.json")

            with mock.patch.dict(os.environ, env, clear=True):
                with mock.patch("board.updater.urlopen", return_value=fake_resp) as mock_open:
                    buf1 = io.StringIO()
                    with redirect_stdout(buf1):
                        rc1 = board_cli.main(["--db", str(db_path), "--json", "doctor"])
                    self.assertEqual(rc1, 0)
                    out1 = json.loads(buf1.getvalue())
                    self.assertEqual(out1["update"]["latest"], "0.10.0")
                    self.assertEqual(mock_open.call_count, 0)

                    buf2 = io.StringIO()
                    with redirect_stdout(buf2):
                        rc2 = board_cli.main(["--db", str(db_path), "--json", "doctor", "--refresh"])
                    self.assertEqual(rc2, 0)
                    out2 = json.loads(buf2.getvalue())
                    self.assertEqual(out2["update"]["latest"], "9.9.9")
                    self.assertTrue(out2["update"]["update_available"])
                    self.assertEqual(mock_open.call_count, 1)


if __name__ == "__main__":
    unittest.main()
