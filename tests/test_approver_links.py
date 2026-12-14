"""Approver links: a human approver token without a command line.

A link is a one-time ``abi_`` code. Whoever opens it gets a new human token in
their own browser. The risk is an agent getting one, so most tests here come at
it from the refusing side: who may create a link (only a human approver with
admin, or a person at the server's terminal), and that a link works once,
expires, can be cancelled, and is never stored in a form that could be reused.
"""

from __future__ import annotations

import json
import os
import pty
import subprocess
import sys
import time
import unittest
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from board import tokens as tok  # noqa: E402
from test_human_gate_and_assignment import _ServerCase  # noqa: E402


class TestInviteRegistry(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "tokens.json"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_link_mints_one_human_token_with_the_invites_scope(self) -> None:
        inv = tok.create_invite("backend,ops", label="jordan", admin=False, created_by="owner", path=self.path)
        self.assertTrue(inv["code"].startswith("abi_"))
        self.assertEqual(inv["record"]["state"], "pending")
        res = tok.redeem_invite(inv["code"], label="jordan-phone", path=self.path)
        ident = tok.resolve_token(res["token"], self.path)
        self.assertTrue(ident["human"])
        self.assertFalse(ident["admin"])
        self.assertEqual(ident["roles"], ["backend", "ops"])
        self.assertEqual(res["record"]["label"], "jordan-phone")
        self.assertEqual(res["record"]["created_via"], inv["record"]["id"])
        listed = tok.list_invites(self.path)
        self.assertEqual(listed[0]["state"], "used")
        self.assertEqual(listed[0]["used_by"], res["record"]["prefix"])

    def test_a_link_works_once(self) -> None:
        code = tok.create_invite(path=self.path)["code"]
        tok.redeem_invite(code, path=self.path)
        with self.assertRaises(ValueError) as ctx:
            tok.redeem_invite(code, path=self.path)
        self.assertIn("already used", str(ctx.exception))
        self.assertEqual(len(tok.load_registry(self.path)["tokens"]), 1)

    def test_expired_revoked_and_unknown_links_mint_nothing(self) -> None:
        now = int(time.time())
        old = tok.create_invite(ttl_sec=600, path=self.path, now=now - 3600)["code"]
        with self.assertRaises(ValueError) as ctx:
            tok.redeem_invite(old, path=self.path, now=now)
        self.assertIn("expired", str(ctx.exception))

        inv = tok.create_invite(path=self.path)
        self.assertTrue(tok.revoke_invite(inv["record"]["id"], path=self.path))
        self.assertFalse(tok.revoke_invite(inv["record"]["id"], path=self.path))
        with self.assertRaises(ValueError) as ctx:
            tok.redeem_invite(inv["code"], path=self.path)
        self.assertIn("revoked", str(ctx.exception))

        for bad in ("abi_not-a-real-code", "abt_" + "0" * 48, ""):
            with self.assertRaises(ValueError):
                tok.redeem_invite(bad, path=self.path)
        self.assertEqual(tok.load_registry(self.path)["tokens"], [])

    def test_only_a_hash_is_stored_and_the_code_is_not_a_token(self) -> None:
        code = tok.create_invite(path=self.path)["code"]
        raw = self.path.read_text()
        self.assertNotIn(code, raw)
        self.assertIn(tok._hash_token(code), raw)
        self.assertIsNone(tok.resolve_token(code, self.path))
        self.assertNotIn("sha256", json.dumps(tok.list_invites(self.path)))

    def test_expiry_is_clamped_and_finished_links_are_pruned(self) -> None:
        now = int(time.time())
        short = tok.create_invite(ttl_sec=1, path=self.path, now=now)["record"]
        self.assertEqual(short["expires_at"] - now, tok.MIN_INVITE_TTL_SEC)
        long = tok.create_invite(ttl_sec=10**9, path=self.path, now=now)["record"]
        self.assertEqual(long["expires_at"] - now, tok.MAX_INVITE_TTL_SEC)
        later = now + tok.MAX_INVITE_TTL_SEC + 31 * 86400
        tok.create_invite(path=self.path, now=later)
        self.assertEqual(len(tok.list_invites(self.path, now=later)), 1)

    def test_links_survive_other_token_writes(self) -> None:
        inv = tok.create_invite(path=self.path)
        other = tok.issue_token(["general"], path=self.path, label="worker")
        tok.update_token(other["record"]["prefix"], label="renamed", path=self.path)
        tok.revoke_token(other["record"]["prefix"], path=self.path)
        self.assertEqual(tok.list_invites(self.path)[0]["id"], inv["record"]["id"])
        tok.redeem_invite(inv["code"], path=self.path)


class TestApproverLinksOverHttp(_ServerCase):
    def test_only_a_human_admin_can_create_a_link(self) -> None:
        advisor = tok.issue_token("x", path=self.tokens_path, label="adv", advisor=True)["token"]
        for who, token in (("admin agent", self.agent_admin), ("lane human", self.backend_human),
                           ("worker", self.claude_worker), ("advisor", advisor)):
            with self.subTest(who=who):
                st, _ = self.req("POST", "/api/invites", {"label": "x"}, token=token)
                self.assertEqual(st, 403)
        st, res = self.req("POST", "/api/invites", {"label": "x"})
        self.assertEqual(st, 401)
        self.assertEqual(tok.list_invites(self.tokens_path), [])

        st, res = self.req("POST", "/api/invites", {"label": "co-owner", "hours": 2}, token=self.owner)
        self.assertEqual(st, 201, res)
        self.assertTrue(res["url"].startswith(self.base + "/#invite=abi_"))
        self.assertEqual(res["record"]["created_by"], "owner")
        self.assertEqual(res["record"]["expires_at"] - res["record"]["created_at"], 2 * 3600)

    def test_there_is_no_mcp_tool_for_links(self) -> None:
        st, res = self.req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, token=self.owner)
        self.assertEqual(st, 200)
        self.assertFalse([t["name"] for t in res["result"]["tools"] if "invite" in t["name"]])

    def test_opening_a_link_gives_a_working_approver_and_works_once(self) -> None:
        st, inv = self.req("POST", "/api/invites", {"label": "phone", "roles": "*", "admin": True}, token=self.owner)
        self.assertEqual(st, 201)
        code = inv["url"].split("#invite=", 1)[1]

        st, res = self.req("POST", "/api/invites/redeem", {"code": code, "label": "jordan-phone"})
        self.assertEqual(st, 201, res)
        new_token = res["token"]
        st, me = self.req("GET", "/api/me", token=new_token)
        self.assertEqual(st, 200)
        self.assertTrue(me["identity"]["human"])
        self.assertTrue(me["identity"]["admin"])

        st, created = self.req("POST", "/api/tasks", {"title": "Send the quote", "role": "general", "tier": "gate"},
                               token=self.owner)
        st, _ = self.req("POST", f"/api/tasks/{created['task']['id']}/approve", {}, token=new_token)
        self.assertEqual(st, 200)

        st, res = self.req("POST", "/api/invites/redeem", {"code": code})
        self.assertEqual(st, 400)
        self.assertIn("already used", res["error"])

        st, listed = self.req("GET", "/api/invites", token=self.owner)
        self.assertEqual(listed["invites"][0]["state"], "used")
        self.assertNotIn(code, json.dumps(listed))

    def test_a_cancelled_link_stops_working(self) -> None:
        st, inv = self.req("POST", "/api/invites", {"label": "spare"}, token=self.owner)
        inv_id, code = inv["record"]["id"], inv["code"]
        st, _ = self.req("POST", f"/api/invites/{inv_id}/revoke", {}, token=self.agent_admin)
        self.assertEqual(st, 403)
        st, _ = self.req("POST", f"/api/invites/{inv_id}/revoke", {}, token=self.owner)
        self.assertEqual(st, 200)
        st, _ = self.req("POST", f"/api/invites/{inv_id}/revoke", {}, token=self.owner)
        self.assertEqual(st, 404)
        st, res = self.req("POST", "/api/invites/redeem", {"code": code})
        self.assertEqual(st, 400)
        self.assertIn("revoked", res["error"])

    def test_cli_creates_a_link_over_http(self) -> None:
        env = dict(os.environ)
        env.update({"AGENT_BOARD_URL": self.base, "AGENT_BOARD_TOKEN": self.owner})
        run = subprocess.run([sys.executable, "-m", "board.cli", "token", "invite", "--label", "spouse-phone"],
                             cwd=REPO_DIR, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn(f"{self.base}/#invite=abi_", run.stdout)
        self.assertIn("works once", run.stdout)
        listing = subprocess.run([sys.executable, "-m", "board.cli", "token", "invites"],
                                 cwd=REPO_DIR, env=env, capture_output=True, text=True, timeout=30)
        self.assertIn("spouse-phone", listing.stdout)
        self.assertIn("pending", listing.stdout)


class TestLoopbackIsNotEnough(_ServerCase):
    local_admin = True

    def test_local_admin_cannot_create_a_link(self) -> None:
        st, res = self.req("POST", "/api/invites", {"label": "x"})
        self.assertEqual(st, 403)
        self.assertTrue(res.get("needs_human"))


class TestTerminalLinks(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile

        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.env = dict(os.environ)
        self.env.pop("AGENT_BOARD_URL", None)
        self.env.pop("AGENT_BOARD_TOKEN", None)
        self.env.update({"AGENT_BOARD_TOKENS": str(self.root / "tokens.json"),
                         "AGENT_BOARD_DB": str(self.root / "board.db"),
                         "AGENT_BOARD_CONFIG": str(self.root / "missing-worker.json"),
                         "XDG_CONFIG_HOME": str(self.root / "cfg"),
                         "AGENT_BOARD_PUBLIC_URL": "https://board.example.com"})

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_without_a_terminal_no_link_is_created(self) -> None:
        for argv in (["-m", "board.cli", "token", "invite"], ["-m", "board.tokens", "invite"]):
            with self.subTest(argv=argv):
                run = subprocess.run([sys.executable, *argv], cwd=REPO_DIR, env=self.env, stdin=subprocess.DEVNULL,
                                     capture_output=True, text=True, timeout=30)
                self.assertNotEqual(run.returncode, 0)
                self.assertNotIn("abi_", run.stdout)
        self.assertFalse((self.root / "tokens.json").exists())

    def _on_a_terminal(self, argv, answer: str) -> subprocess.CompletedProcess:
        master, slave = pty.openpty()
        try:
            os.write(master, answer.encode())
            return subprocess.run([sys.executable, *argv], cwd=REPO_DIR, env=self.env, stdin=slave,
                                  capture_output=True, text=True, timeout=30)
        finally:
            os.close(master)
            os.close(slave)

    def test_a_person_at_a_terminal_gets_a_link(self) -> None:
        run = self._on_a_terminal(["-m", "board.cli", "token", "invite", "--label", "owner"], "human\n")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("https://board.example.com/#invite=abi_", run.stdout)
        code = run.stdout.split("#invite=", 1)[1].split()[0]
        res = tok.redeem_invite(code, path=self.root / "tokens.json")
        self.assertTrue(tok.resolve_token(res["token"], self.root / "tokens.json")["human"])

        run = self._on_a_terminal(["-m", "board.tokens", "invite", "--path", str(self.root / "t2.json")], "human\n")
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertTrue(run.stdout.strip().startswith("abi_"))

        run = self._on_a_terminal(["-m", "board.cli", "token", "invite"], "yes\n")
        self.assertNotEqual(run.returncode, 0)


class TestInstallersPrintLinksNotTokens(unittest.TestCase):
    def test_no_installer_prints_a_raw_human_token(self) -> None:
        for script in ("install.sh", "scripts/install-desk.sh"):
            with self.subTest(script=script):
                text = (REPO_DIR / script).read_text(encoding="utf-8")
                self.assertNotIn("issue --human", text)
                self.assertIn("board.tokens invite", text)
                self.assertIn("#invite=", text)


if __name__ == "__main__":
    unittest.main()
