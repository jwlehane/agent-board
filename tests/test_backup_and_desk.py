"""Backups, the restore drill, and the desk install profile.

The drill exists to fail when a backup is not good, so most tests here break a
backup on purpose and check that the drill notices and that Today says so.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import sqlite3
from contextlib import closing
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board import backup as backup_mod  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board import tokens as tokens_mod  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402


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


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _Health(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.send_response(200 if self.path == "/health" else 404)
        self.end_headers()
        self.wfile.write(b'{"ok": true}')

    def log_message(self, *args) -> None:
        pass


class TestTokensInBackups(_BoardCase):
    def setUp(self) -> None:
        super().setUp()
        self.tok_path = self.root / "tokens.json"
        self.owner = tokens_mod.issue_token("*", label="owner", human=True, admin=True, path=self.tok_path)
        self.worker = tokens_mod.issue_token("general", label="worker", path=self.tok_path)

    def test_backup_keeps_a_private_copy_of_the_token_registry_with_its_checksum(self) -> None:
        res = backup_mod.backup(self.db, self.dest, now=self.later, tokens_path=self.tok_path)
        tok_file = backup_mod.tokens_file_for(Path(res["path"]))
        self.assertEqual(tok_file.read_bytes(), self.tok_path.read_bytes())
        self.assertEqual(stat.S_IMODE(tok_file.stat().st_mode), 0o600)
        info = res["manifest"]["tokens"]
        self.assertEqual(info["count"], 2)
        self.assertEqual(info["file"], tok_file.name)
        self.assertEqual(info["sha256"], backup_mod._sha256(tok_file))
        # Hashes only: no usable token is in the backup.
        self.assertNotIn(self.owner["token"], tok_file.read_text())
        self.assertEqual(backup_mod.drill(self.db, self.dest)["tokens"], 2)

    def test_no_token_file_yet_is_recorded_not_an_error(self) -> None:
        res = backup_mod.backup(self.db, self.dest, now=self.later, tokens_path=self.root / "none.json")
        self.assertIsNone(res["manifest"]["tokens"])
        self.assertIsNone(backup_mod.drill(self.db, self.dest)["tokens"])

    def test_a_broken_registry_fails_the_backup_before_anything_is_written(self) -> None:
        self.tok_path.write_text("{not json")
        with self.assertRaises(RuntimeError) as ctx:
            backup_mod.backup(self.db, self.dest, now=self.later, tokens_path=self.tok_path)
        self.assertIn("token registry", str(ctx.exception))
        self.assertEqual(backup_mod.list_backups(self.dest), [])

    def test_copy_command_sends_the_database_the_tokens_and_the_manifest_last(self) -> None:
        offsite = self.root / "offsite"
        offsite.mkdir()
        log = self.root / "copied.txt"
        script = self.root / "copy.sh"
        script.write_text(f'#!/bin/sh\nbasename "$1" >> {log}\ncp "$1" {offsite}/\n')
        script.chmod(0o755)
        res = backup_mod.backup(self.db, self.dest, now=self.later, tokens_path=self.tok_path,
                                copy_cmd=f"{script} {{file}}")
        stem = Path(res["path"]).stem
        self.assertEqual(log.read_text().split(), [f"{stem}.db", f"{stem}.tokens.json", f"{stem}.json"])
        # The offsite copy alone is enough to check and restore.
        self.assertTrue(backup_mod.verified_manifest(offsite / f"{stem}.db"))

    def test_drill_fails_when_the_token_copy_changed_or_is_gone(self) -> None:
        res = backup_mod.backup(self.db, self.dest, now=self.later, tokens_path=self.tok_path)
        tok_file = backup_mod.tokens_file_for(Path(res["path"]))
        tok_file.write_text(tok_file.read_text().replace("worker", "w0rker"))
        with self.assertRaises(RuntimeError) as ctx:
            backup_mod.drill(self.db, self.dest)
        self.assertIn("checksum", str(ctx.exception))
        tok_file.unlink()
        with self.assertRaises(RuntimeError) as ctx:
            backup_mod.drill(self.db, self.dest)
        self.assertIn("missing", str(ctx.exception))

    def test_pruning_removes_the_token_copies_too(self) -> None:
        for i in range(3):
            backup_mod.backup(self.db, self.dest, keep=2, now=self.later + i, tokens_path=self.tok_path)
        self.assertEqual(len(list(self.dest.glob("board-*.tokens.json"))), 2)
        self.assertEqual(len(backup_mod.list_backups(self.dest)), 2)


class TestRestore(_BoardCase):
    def setUp(self) -> None:
        super().setUp()
        self.tok_path = self.root / "tokens.json"
        self.owner = tokens_mod.issue_token("*", label="owner", human=True, admin=True, path=self.tok_path)
        self.lost = tokens_mod.issue_token("*", label="lost-phone", human=True, path=self.tok_path)
        self.bk = Path(backup_mod.backup(self.db, self.dest, now=self.later, tokens_path=self.tok_path)["path"])
        # After the backup: two more cards, the lost phone's token revoked, a new one issued.
        self.store.create_task(title="After the backup 1", role="general")
        self.store.create_task(title="After the backup 2", role="general")
        tokens_mod.revoke_token(self.lost["record"]["prefix"], path=self.tok_path)
        self.new = tokens_mod.issue_token("*", label="new-phone", human=True, path=self.tok_path)

    def titles(self) -> list:
        return sorted(t["title"] for t in BoardStore(self.db).list_tasks())

    def test_same_server_restore_brings_back_the_board_and_keeps_todays_tokens(self) -> None:
        res = backup_mod.restore(self.db, self.bk, tokens_path=self.tok_path, now=self.later + 100)
        self.assertEqual(res["cards"], 4)
        self.assertEqual(self.titles(), [f"Card {i}" for i in range(4)])
        self.assertEqual(stat.S_IMODE(self.db.stat().st_mode), 0o600)
        self.assertEqual(res["tokens"], "kept")
        self.assertIsNone(tokens_mod.resolve_token(self.lost["token"], path=self.tok_path))
        self.assertIsNotNone(tokens_mod.resolve_token(self.new["token"], path=self.tok_path))
        self.assertEqual(res["warnings"], [])
        # The board it replaced is kept, all six cards of it.
        aside = Path(res["moved_aside"])
        self.assertEqual(stat.S_IMODE(aside.stat().st_mode), 0o700)
        self.assertEqual(len(BoardStore(aside / "board.db").list_tasks()), 6)

    def test_a_new_server_gets_the_backups_tokens_with_a_warning(self) -> None:
        self.tok_path.unlink()
        res = backup_mod.restore(self.db, self.bk, tokens_path=self.tok_path, now=self.later + 100)
        self.assertEqual(res["tokens"], "restored")
        self.assertEqual(res["tokens_count"], 2)
        self.assertIsNotNone(tokens_mod.resolve_token(self.owner["token"], path=self.tok_path))
        self.assertIn("works again", res["warnings"][0])

    def test_a_fresh_install_with_no_tokens_yet_counts_as_a_new_server(self) -> None:
        tokens_mod.save_registry({"tokens": [], "invites": []}, self.tok_path)
        res = backup_mod.restore(self.db, self.bk, tokens_path=self.tok_path, now=self.later + 100)
        self.assertEqual(res["tokens"], "restored")
        self.assertEqual(res["revived_tokens"], [])
        self.assertIsNotNone(tokens_mod.resolve_token(self.owner["token"], path=self.tok_path))

    def test_replacing_tokens_names_each_revoked_token_it_brings_back(self) -> None:
        res = backup_mod.restore(self.db, self.bk, tokens_path=self.tok_path, tokens_mode="backup",
                                 now=self.later + 100)
        self.assertEqual(res["tokens"], "restored")
        self.assertEqual([r["prefix"] for r in res["revived_tokens"]], [self.lost["record"]["prefix"]])
        self.assertIn(self.lost["record"]["prefix"], res["warnings"][0])
        self.assertTrue((Path(res["moved_aside"]) / "tokens.json").is_file())

    def test_keep_never_touches_tokens(self) -> None:
        self.tok_path.unlink()
        res = backup_mod.restore(self.db, self.bk, tokens_path=self.tok_path, tokens_mode="keep",
                                 now=self.later + 100)
        self.assertEqual(res["tokens"], "none")
        self.assertFalse(self.tok_path.exists())

    def test_a_backup_that_fails_its_checks_changes_nothing(self) -> None:
        before = self.db.read_bytes()
        with closing(sqlite3.connect(self.bk)) as conn, conn:
            conn.execute("DELETE FROM tasks")
        with self.assertRaises(RuntimeError) as ctx:
            backup_mod.restore(self.db, self.bk, tokens_path=self.tok_path, now=self.later + 100)
        self.assertIn("checksum", str(ctx.exception))
        # A file that opens, but whose index no longer matches its table: only an integrity check sees it.
        self.bk = Path(backup_mod.backup(self.db, self.dest, now=self.later + 50, tokens_path=self.tok_path)["path"])
        with closing(sqlite3.connect(self.bk)) as conn:
            root = conn.execute(
                "SELECT rootpage FROM sqlite_master WHERE name LIKE 'sqlite_autoindex_tasks_%'"
            ).fetchone()[0]
            page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        data = bytearray(self.bk.read_bytes())
        at = data.find(self.ids[1].encode(), (root - 1) * page_size, root * page_size)
        self.assertGreater(at, 0)
        data[at + len(self.ids[1]) - 1] ^= 0x01
        self.bk.write_bytes(bytes(data))
        _resign(self.bk)
        with self.assertRaises(RuntimeError) as ctx:
            backup_mod.restore(self.db, self.bk, tokens_path=self.tok_path, now=self.later + 101)
        self.assertIn("integrity check", str(ctx.exception))
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(len(self.titles()), 6)
        self.assertEqual(list(self.root.glob("before-restore-*")), [])
        self.assertEqual(list(self.root.glob(".restore-*")), [])

    def test_a_restore_that_fails_partway_puts_the_board_back(self) -> None:
        before = self.db.read_bytes()
        blocker = self.root / "not-a-dir"
        blocker.write_text("x")
        with self.assertRaises(OSError):
            # The database swap succeeds; writing the tokens then fails, so all of it is undone.
            backup_mod.restore(self.db, self.bk, tokens_path=blocker / "tokens.json", tokens_mode="backup",
                               now=self.later + 100)
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(len(self.titles()), 6)
        self.assertEqual(list(self.root.glob("before-restore-*")), [])

    def test_cli_restore_refuses_while_the_board_answers(self) -> None:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Health)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            res = self.cli("restore", "--yes", env_extra={"AGENT_BOARD_PORT": str(srv.server_address[1])})
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(res.returncode, 1)
        self.assertIn("The board is running", res.stderr)
        self.assertIn("systemctl stop agent-board", res.stderr)
        self.assertEqual(len(self.titles()), 6)

    def test_cli_restore_asks_unless_told_yes(self) -> None:
        env = {"AGENT_BOARD_PORT": str(_free_port())}
        res = subprocess.run([sys.executable, "-m", "board.cli", "restore"], cwd=REPO_DIR,
                             env={**os.environ, "AGENT_BOARD_DB": str(self.db), "AGENT_BOARD_BACKUP_DIR": str(self.dest),
                                  "AGENT_BOARD_TOKENS": str(self.tok_path), **env},
                             capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(res.returncode, 1)
        self.assertIn("--yes", res.stderr)
        self.assertEqual(len(self.titles()), 6)

        ok = self.cli("restore", self.bk.name, "--yes", env_extra=env)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertIn(f"Restored {self.bk.name}", ok.stdout)
        self.assertIn("4 cards", ok.stdout)
        self.assertIn("Tokens: kept this machine's 2.", ok.stdout)
        self.assertIn("systemctl start agent-board", ok.stdout)
        self.assertEqual(len(self.titles()), 4)

    def test_cli_list_shows_each_backup_and_flags_a_tampered_one(self) -> None:
        later = Path(backup_mod.backup(self.db, self.dest, now=self.later + 60, tokens_path=self.tok_path)["path"])
        later.write_bytes(later.read_bytes() + b"x")
        res = self.cli("restore", "--list")
        self.assertEqual(res.returncode, 0, res.stderr)
        lines = res.stdout.strip().splitlines()
        self.assertIn(self.bk.name, lines[0])
        self.assertIn("4 cards, 2 tokens", lines[0])
        self.assertIn("NOT USABLE", lines[1])
        self.assertIn("checksum", lines[1])

    def test_doctor_checks_the_port_the_board_is_configured_for(self) -> None:
        srv = ThreadingHTTPServer(("127.0.0.1", 0), _Health)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            res = self.cli("--json", "doctor", env_extra={"AGENT_BOARD_PORT": str(srv.server_address[1]),
                                                           "AGENT_BOARD_NO_UPDATE_CHECK": "1"})
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertEqual(res.returncode, 0, res.stderr)
        report = json.loads(res.stdout)
        self.assertTrue(report["health_ok"], report["health_detail"])
        self.assertTrue(report["health_url"].endswith(f":{srv.server_address[1]}/health"))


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

    def test_moving_to_a_new_server_brings_the_board_and_its_tokens(self) -> None:
        # The runbook's move, end to end: back up desk A, install desk B, copy the backup's
        # three files into B's backups, restore it by name, and sign in to B with A's token.
        def desk_env(prefix: Path) -> dict:
            env = {k: v for k, v in os.environ.items() if not k.startswith("AGENT_BOARD_")}
            for line in (prefix / "etc/agent-board/desk.env").read_text().splitlines():
                if line and not line.startswith("#") and "=" in line:
                    key, val = line.split("=", 1)
                    env[key] = val.strip("'")
            return env

        def cli(prefix: Path, *args: str) -> subprocess.CompletedProcess:
            return subprocess.run([sys.executable, "-m", "board.cli", *args], cwd=prefix, env=desk_env(prefix),
                                  capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)

        a = self.prefix
        self.assertEqual(self.install().returncode, 0)
        data_a = a / "var/lib/agent-board"
        store_a = BoardStore(data_a / "board.db")
        for i in range(3):
            store_a.create_task(title=f"Desk A card {i}", role="general")
        owner = tokens_mod.issue_token("*", label="owner", human=True, admin=True, path=data_a / "tokens.json")
        bk = cli(a, "backup")
        self.assertEqual(bk.returncode, 0, bk.stderr)
        self.assertIn("1 tokens", bk.stdout)
        name = backup_mod.list_backups(data_a / "backups")[-1].name

        time.sleep(1.1)  # backups are named by the second; B's own first backup must not share A's name
        b = Path(self._tmp.name) / "server-b"
        b.mkdir()
        port_b = _free_port()
        inst_b = subprocess.run(
            ["bash", str(REPO_DIR / "install.sh"), "--profile", "desk", "--prefix", str(b), "--no-user",
             "--no-start", "--no-human-token", "--port", str(port_b)],
            cwd=REPO_DIR, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        self.assertEqual(inst_b.returncode, 0, inst_b.stdout + inst_b.stderr)
        data_b = b / "var/lib/agent-board"
        stem = name[: -len(".db")]
        for suffix in (".db", ".tokens.json", ".json"):
            shutil.copy2(data_a / "backups" / f"{stem}{suffix}", data_b / "backups" / f"{stem}{suffix}")
        # B's installer took its own, newer backup of an empty board: the newest is not the one to restore.
        self.assertNotEqual(backup_mod.list_backups(data_b / "backups")[-1].name, name)

        res = cli(b, "restore", name, "--yes")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("Tokens: restored 1 from the backup.", res.stdout)
        self.assertIn("works again", res.stdout)

        srv = AgentBoardServer(("127.0.0.1", 0), BoardStore(data_b / "board.db"), data_b / "tokens.json")
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            req = Request(base + "/api/me", headers={"Authorization": f"Bearer {owner['token']}"})
            with urlopen(req, timeout=5) as resp:
                me = json.loads(resp.read().decode("utf-8"))
            req = Request(base + "/api/tasks", headers={"Authorization": f"Bearer {owner['token']}"})
            with urlopen(req, timeout=5) as resp:
                listed = json.loads(resp.read().decode("utf-8"))
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertTrue(me["identity"]["human"])
        tasks = listed["tasks"] if isinstance(listed, dict) else listed
        self.assertEqual(sorted(t["title"] for t in tasks), [f"Desk A card {i}" for i in range(3)])
        self.assertEqual(cli(b, "drill").returncode, 1, "B's newest backup is its empty pre-restore board")
        self.assertEqual(cli(b, "backup").returncode, 0)
        self.assertEqual(cli(b, "drill").returncode, 0)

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
