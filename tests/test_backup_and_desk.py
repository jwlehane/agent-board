"""Backups, the restore drill, and the desk install profile.

The drill exists to fail when a backup is not good, so most tests here break a
backup on purpose and check that the drill notices and that Today says so.
"""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board import backup as backup_mod  # noqa: E402
from board.store import BoardStore  # noqa: E402


def _resign(backup_path: Path) -> None:
    """Rewrite a backup's manifest checksum, as if the backup had been written short."""
    man = backup_path.with_suffix(".json")
    data = json.loads(man.read_text())
    data["sha256"] = backup_mod._sha256(backup_path)
    man.write_text(json.dumps(data))


class _BoardCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db = self.root / "board.db"
        self.dest = self.root / "backups"
        self.store = BoardStore(self.db)
        self.ids = [self.store.create_task(title=f"Card {i}", role="general")["id"] for i in range(4)]
        self.later = int(time.time()) + 5  # a backup "taken" after every card above

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def cli(self, *args: str, env_extra=None) -> subprocess.CompletedProcess:
        env = dict(os.environ)
        env.pop("AGENT_BOARD_URL", None)
        env.update({"AGENT_BOARD_DB": str(self.db), "AGENT_BOARD_BACKUP_DIR": str(self.dest),
                    "AGENT_BOARD_TOKENS": str(self.root / "tokens.json")})
        env.update(env_extra or {})
        return subprocess.run([sys.executable, "-m", "board.cli", *args], cwd=REPO_DIR, env=env,
                              capture_output=True, text=True, timeout=60)


class TestBackup(_BoardCase):
    def test_backup_writes_a_private_verified_copy_and_manifest(self) -> None:
        res = backup_mod.backup(self.db, self.dest, now=self.later)
        out = Path(res["path"])
        self.assertTrue(out.is_file())
        self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(self.dest.stat().st_mode), 0o700)
        man = json.loads(out.with_suffix(".json").read_text())
        self.assertEqual(man["cards"], 4)
        self.assertEqual(man["sha256"], backup_mod._sha256(out))
        with closing(sqlite3.connect(out)) as conn, conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0], 4)
        self.assertEqual(list(self.dest.glob(".board-*.tmp")), [])

    def test_backup_is_one_self_contained_file_not_in_wal_mode(self) -> None:
        # A WAL-mode copy would send later writes to a -wal file beside it, where the
        # checksum in the manifest never looks. Header bytes 18-19 are 1 for a rollback
        # journal and 2 for WAL.
        out = Path(backup_mod.backup(self.db, self.dest, now=self.later)["path"])
        header = out.read_bytes()[:100]
        self.assertEqual((header[18], header[19]), (1, 1))

    def test_backup_prunes_to_keep(self) -> None:
        for i in range(5):
            backup_mod.backup(self.db, self.dest, keep=3, now=self.later + i)
        names = [p.name for p in backup_mod.list_backups(self.dest)]
        self.assertEqual(len(names), 3)
        self.assertEqual(len(list(self.dest.glob("board-*.json"))), 3)
        self.assertTrue(names[-1].startswith("board-"))

    def test_copy_command_gets_the_file_and_its_failure_is_reported(self) -> None:
        offsite = self.root / "offsite"
        offsite.mkdir()
        res = backup_mod.backup(self.db, self.dest, copy_cmd=f"cp {{file}} {offsite}/", now=self.later)
        self.assertEqual(res["copied_with"], "cp")
        self.assertTrue((offsite / Path(res["path"]).name).is_file())
        with self.assertRaises(RuntimeError) as ctx:
            backup_mod.backup(self.db, self.dest, copy_cmd=f"cp {{file}} {self.root}/missing-dir/", now=self.later + 1)
        self.assertIn("copy command failed", str(ctx.exception))
        with self.assertRaises(RuntimeError) as ctx:
            backup_mod.backup(self.db, self.dest, copy_cmd="no-such-binary-xyz {file}", now=self.later + 2)
        self.assertIn("could not run", str(ctx.exception))

    def test_copy_command_is_not_run_through_a_shell(self) -> None:
        marker = self.root / "pwned"
        backup_mod.backup(self.db, self.dest, copy_cmd=f"true {{file}}; touch {marker}", now=self.later)
        self.assertFalse(marker.exists())

    def test_missing_database_is_an_error(self) -> None:
        with self.assertRaises(RuntimeError):
            backup_mod.backup(self.root / "nope.db", self.dest)


class TestRestoreDrill(_BoardCase):
    def test_drill_passes_on_a_good_backup(self) -> None:
        backup_mod.backup(self.db, self.dest, now=self.later)
        res = backup_mod.drill(self.db, self.dest)
        self.assertEqual(res["restored_cards"], 4)
        self.assertEqual(res["expected_cards"], 4)

    def test_drill_fails_when_a_card_is_missing_from_the_restored_copy(self) -> None:
        path = Path(backup_mod.backup(self.db, self.dest, now=self.later)["path"])
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("DELETE FROM tasks WHERE id=?", (self.ids[2],))
        _resign(path)
        with self.assertRaises(RuntimeError) as ctx:
            backup_mod.drill(self.db, self.dest)
        self.assertIn(self.ids[2], str(ctx.exception))
        self.assertIn("missing", str(ctx.exception))

    def test_drill_fails_when_the_file_changed_after_it_was_written(self) -> None:
        path = Path(backup_mod.backup(self.db, self.dest, now=self.later)["path"])
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute("UPDATE tasks SET title='tampered'")
        with self.assertRaises(RuntimeError) as ctx:
            backup_mod.drill(self.db, self.dest)
        self.assertIn("checksum", str(ctx.exception))

    def test_drill_fails_on_a_corrupt_file(self) -> None:
        path = Path(backup_mod.backup(self.db, self.dest, now=self.later)["path"])
        data = bytearray(path.read_bytes())
        data[4096:8192] = b"\x00\xff" * 2048
        path.write_bytes(bytes(data))
        _resign(path)
        with self.assertRaises(RuntimeError):
            backup_mod.drill(self.db, self.dest)

    def test_drill_runs_sqlites_integrity_check(self) -> None:
        # Flip one byte of a card id inside the primary-key index only: the table still
        # reads, but the index no longer matches it, which only an integrity check sees.
        path = Path(backup_mod.backup(self.db, self.dest, now=self.later)["path"])
        with closing(sqlite3.connect(path)) as conn:
            root = conn.execute(
                "SELECT rootpage FROM sqlite_master WHERE name LIKE 'sqlite_autoindex_tasks_%'"
            ).fetchone()[0]
            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        data = bytearray(path.read_bytes())
        start = (root - 1) * page_size
        at = data.find(self.ids[1].encode(), start, start + page_size)
        self.assertGreater(at, 0)
        data[at + len(self.ids[1]) - 1] ^= 0x01
        path.write_bytes(bytes(data))
        _resign(path)
        with self.assertRaises(RuntimeError) as ctx:
            backup_mod.drill(self.db, self.dest)
        self.assertIn("integrity check", str(ctx.exception))

    def test_drill_without_any_backup_fails(self) -> None:
        with self.assertRaises(RuntimeError) as ctx:
            backup_mod.drill(self.db, self.dest)
        self.assertIn("No backups", str(ctx.exception))

    def test_cards_created_after_the_backup_are_not_expected(self) -> None:
        backup_mod.backup(self.db, self.dest, now=int(time.time()) - 60)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE tasks SET created_at=created_at-3600")
        self.store.create_task(title="Newer than the backup", role="general")
        res = backup_mod.drill(self.db, self.dest)
        self.assertEqual(res["expected_cards"], 4)


class TestChecksReachToday(_BoardCase):
    def test_plan_done_when_a_missing_card_fails_the_drill_and_raises_a_today_item(self) -> None:
        ok = self.cli("backup")
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn("OK: Nightly backup", ok.stdout)
        self.assertEqual(self.cli("drill").returncode, 0)
        self.assertEqual([i["kind"] for i in self.store.today()["top"]], [])

        newest = backup_mod.list_backups(self.dest)[-1]
        with closing(sqlite3.connect(newest)) as conn, conn:
            conn.execute("DELETE FROM tasks WHERE id=?", (self.ids[0],))
        _resign(newest)
        # The backup was taken in the same second as the cards; age the cards so they count.
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE tasks SET created_at=created_at-60")
        bad = self.cli("drill")
        self.assertEqual(bad.returncode, 1)
        self.assertIn("Restore drill failed", bad.stderr)

        top = self.store.today()["top"]
        self.assertEqual(top[0]["kind"], "check_failed")
        self.assertEqual(top[0]["tier"], "health")
        self.assertIn(self.ids[0], top[0]["why"])

        # A good run clears it.
        self.assertEqual(self.cli("backup").returncode, 0)
        self.assertEqual(self.cli("drill").returncode, 0)
        self.assertNotIn("check_failed", [i["kind"] for i in self.store.today()["top"]])

    def test_failed_backup_raises_a_today_item(self) -> None:
        res = self.cli("backup", "--copy-cmd", "false {file}")
        self.assertEqual(res.returncode, 1)
        top = self.store.today()["top"]
        self.assertEqual(top[0]["kind"], "check_failed")
        self.assertIn("copy command failed", top[0]["why"])

    def test_overdue_backup_raises_a_today_item(self) -> None:
        self.assertEqual(self.cli("backup").returncode, 0)
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.execute("UPDATE health_checks SET checked_at=checked_at-3*86400 WHERE name='backup'")
        top = self.store.today()["top"]
        self.assertEqual(top[0]["kind"], "check_overdue")
        self.assertIn("has not run for 3d", top[0]["title"])


class TestDeskInstaller(unittest.TestCase):
    """Runs the desk installer in its test mode: everything under a prefix, as the current user."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.prefix = Path(self._tmp.name) / "root"
        self.prefix.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def install(self, *extra: str) -> subprocess.CompletedProcess:
        cmd = ["bash", str(REPO_DIR / "install.sh"), "--profile", "desk", "--prefix", str(self.prefix),
               "--no-user", "--no-start", "--no-human-token", "--port", "8799", *extra]
        return subprocess.run(cmd, cwd=REPO_DIR, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)

    def test_desk_profile_lays_down_a_locked_down_board(self) -> None:
        offsite = self.prefix / "offsite"
        offsite.mkdir()
        res = self.install("--backup-copy-cmd", f"cp {{file}} {offsite}/")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("Owner's Desk installed", res.stdout)

        env_file = self.prefix / "etc/agent-board/desk.env"
        env_text = env_file.read_text()
        self.assertIn("AGENT_BOARD_LOCAL_ADMIN=0", env_text)
        self.assertIn("AGENT_BOARD_LOCAL_HUMAN=0", env_text)
        self.assertIn(f"AGENT_BOARD_BACKUP_COPY_CMD='cp {{file}} {offsite}/'", env_text)
        self.assertEqual(stat.S_IMODE(env_file.stat().st_mode), 0o640)

        data = self.prefix / "var/lib/agent-board"
        self.assertEqual(stat.S_IMODE(data.stat().st_mode), 0o750)
        self.assertEqual(stat.S_IMODE((data / "backups").stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE((data / "board.db").stat().st_mode), 0o600)
        self.assertFalse((data / "tokens.json").exists(), "no token may be written without a person at a terminal")
        self.assertFalse((self.prefix / "opt/agent-board/tests").exists())
        self.assertFalse((self.prefix / "opt/agent-board/.git").exists())

        units = self.prefix / "etc/systemd/system"
        svc = (units / "agent-board.service").read_text()
        user = subprocess.run(["id", "-un"], capture_output=True, text=True).stdout.strip()
        for line in (f"User={user}", "EnvironmentFile=/etc/agent-board/desk.env", "ProtectSystem=strict",
                     "ReadWritePaths=/var/lib/agent-board", "NoNewPrivileges=yes", "ProtectHome=yes"):
            self.assertIn(line, svc)
        self.assertIn("OnCalendar=*-*-* 02:30:00", (units / "agent-board-backup.timer").read_text())
        self.assertIn("OnCalendar=Sun", (units / "agent-board-drill.timer").read_text())
        self.assertIn("board.cli drill", (units / "agent-board-drill.service").read_text())

        # The installer proved the pipeline once: both checks are recorded and green.
        checks = {c["name"]: c for c in BoardStore(data / "board.db").list_health_checks()}
        self.assertTrue(checks["backup"]["ok"])
        self.assertTrue(checks["restore_drill"]["ok"])
        self.assertEqual(len(list(offsite.glob("board-*.db"))), 1)

        # Re-running keeps the board and the copy command.
        card = BoardStore(data / "board.db").create_task(title="Keep me", role="general")
        again = self.install()
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn("AGENT_BOARD_BACKUP_COPY_CMD='cp {file}", env_file.read_text())
        self.assertEqual(BoardStore(data / "board.db").get_task_detail(card["id"])["task"]["title"], "Keep me")

    def test_an_upgrade_keeps_the_address_the_tunnel_points_at(self) -> None:
        # The runbook's update is "pull, then run the installer again". A run without
        # --host/--port must not move the board off the port its tunnel points at.
        def run(*flags: str) -> subprocess.CompletedProcess:
            cmd = ["bash", str(REPO_DIR / "install.sh"), "--profile", "desk", "--prefix", str(self.prefix),
                   "--no-user", "--no-start", "--no-human-token", *flags]
            return subprocess.run(cmd, cwd=REPO_DIR, capture_output=True, text=True, timeout=120,
                                  stdin=subprocess.DEVNULL)

        env_file = self.prefix / "etc/agent-board/desk.env"
        unit = self.prefix / "etc/systemd/system/agent-board.service"
        first = run("--host", "127.0.0.2", "--port", "8799", "--public-url", "https://board.example.com")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        upgrade = run()
        self.assertEqual(upgrade.returncode, 0, upgrade.stdout + upgrade.stderr)
        env_text = env_file.read_text()
        for line in ("AGENT_BOARD_HOST=127.0.0.2", "AGENT_BOARD_PORT=8799",
                     "AGENT_BOARD_PUBLIC_URL=https://board.example.com"):
            self.assertIn(line + "\n", env_text)
        self.assertIn("on 127.0.0.2:8799", unit.read_text())
        self.assertIn("http://127.0.0.2:8799", upgrade.stdout)

        moved = run("--port", "8800")
        self.assertEqual(moved.returncode, 0, moved.stdout + moved.stderr)
        self.assertIn("AGENT_BOARD_PORT=8800\n", env_file.read_text())
        self.assertIn("AGENT_BOARD_HOST=127.0.0.2\n", env_file.read_text())

    def test_agent_board_update_on_a_desk_says_how_to_update_it(self) -> None:
        res = self.install()
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("AGENT_BOARD_PROFILE=desk\n", (self.prefix / "etc/agent-board/desk.env").read_text())
        env = {**os.environ, "AGENT_BOARD_PROFILE": "desk", "PYTHONPATH": str(self.prefix / "opt/agent-board")}
        upd = subprocess.run([sys.executable, "-m", "board.cli", "update"], cwd=self.prefix, env=env,
                             capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertNotEqual(upd.returncode, 0)
        out = upd.stdout + upd.stderr
        self.assertIn("This is a desk install", out)
        self.assertIn("sudo bash install.sh --profile desk", out)
        self.assertNotIn("Backed up database", out, "update.sh must not run on a desk")

    def test_a_fresh_install_without_flags_uses_the_defaults(self) -> None:
        cmd = ["bash", str(REPO_DIR / "install.sh"), "--profile", "desk", "--prefix", str(self.prefix),
               "--no-user", "--no-start", "--no-human-token"]
        res = subprocess.run(cmd, cwd=REPO_DIR, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        env_text = (self.prefix / "etc/agent-board/desk.env").read_text()
        self.assertIn("AGENT_BOARD_HOST=127.0.0.1\n", env_text)
        self.assertIn("AGENT_BOARD_PORT=8731\n", env_text)
        self.assertIn("tunnel.sh setup --hostname board.example.com --port 8731", res.stdout)

    def test_bad_flags_are_refused(self) -> None:
        self.assertEqual(self.install("--port", "http").returncode, 2)
        self.assertEqual(self.install("--backup-copy-cmd", "it's").returncode, 2)
        self.assertEqual(self.install("--public-url", "https://a b").returncode, 2)
        bad = subprocess.run(["bash", str(REPO_DIR / "install.sh"), "--profile", "nope"], capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)

    @unittest.skipIf(os.geteuid() == 0, "as root the installer would really create a system user")
    def test_without_root_the_real_install_refuses(self) -> None:
        res = subprocess.run(["bash", str(REPO_DIR / "install.sh"), "--profile", "desk"], capture_output=True, text=True,
                             stdin=subprocess.DEVNULL)
        self.assertEqual(res.returncode, 1)
        self.assertIn("sudo", res.stderr)


if __name__ == "__main__":
    unittest.main()
