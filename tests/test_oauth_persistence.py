"""Tests for SQLite-persisted OAuth 2.1 DCR clients, refresh rotation, and cascading revocation."""

from __future__ import annotations

import base64
import hashlib
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board import mcp  # noqa: E402
from board.migrations import MIGRATIONS, run_migrations  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http(url: str, method: str = "GET", body: dict | None = None, ctype: str = "application/json", token: str = "") -> tuple[int, dict]:
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = ctype
        data = urlencode(body).encode("utf-8") if ctype == "application/x-www-form-urlencoded" else json.dumps(body).encode("utf-8")
    req = Request(url, data=data, method=method, headers=headers)
    try:
        with urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(raw)
            except ValueError:
                return resp.status, {"raw": raw}
    except HTTPError as err:
        raw = err.read().decode("utf-8")
        try:
            return err.code, json.loads(raw)
        except ValueError:
            return err.code, {"raw": raw}


class TestOAuthPersistence(unittest.TestCase):
    def test_v3_to_v4_migration_creates_oauth_tables(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "v3.db"
            conn = sqlite3.connect(str(db_path))
            conn.executescript(
                """
                CREATE TABLE tasks (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ready', role TEXT NOT NULL DEFAULT 'general',
                    harness TEXT, worker_id TEXT, tier TEXT NOT NULL DEFAULT 'notify',
                    priority INTEGER NOT NULL DEFAULT 1, repo TEXT, branch_name TEXT,
                    acceptance TEXT, block_kind TEXT, block_reason TEXT,
                    approved_by TEXT, approved_at INTEGER, created_by TEXT NOT NULL DEFAULT 'human',
                    created_at INTEGER NOT NULL, started_at INTEGER, completed_at INTEGER,
                    archived_at INTEGER, heartbeat_at INTEGER, lease_expires_at INTEGER
                );
                CREATE TABLE comments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, author TEXT NOT NULL, body TEXT NOT NULL, created_at INTEGER NOT NULL);
                CREATE TABLE runs (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, worker_id TEXT, harness TEXT, started_at INTEGER NOT NULL, ended_at INTEGER, outcome TEXT, notes TEXT, heartbeat_at INTEGER);
                CREATE TABLE handoffs (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER, harness TEXT, author TEXT, observation TEXT NOT NULL, logic_chain TEXT NOT NULL DEFAULT '', caveats TEXT NOT NULL DEFAULT '', conclusion TEXT NOT NULL, verification_method TEXT NOT NULL DEFAULT '', artifacts TEXT NOT NULL DEFAULT '', verified_by TEXT, verified_at INTEGER, verify_outcome TEXT, verify_notes TEXT, created_at INTEGER NOT NULL);
                CREATE TABLE dead_ends (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, harness TEXT, author TEXT, approach TEXT NOT NULL, why_failed TEXT NOT NULL, evidence TEXT, created_at INTEGER NOT NULL);
                CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, run_id INTEGER, kind TEXT NOT NULL, payload TEXT, created_at INTEGER NOT NULL);
                CREATE TABLE workers (id TEXT PRIMARY KEY, hostname TEXT NOT NULL, harness TEXT NOT NULL, agent_type TEXT NOT NULL DEFAULT 'cli', roles_json TEXT NOT NULL DEFAULT '["general"]', fallbacks_json TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'idle', paused INTEGER NOT NULL DEFAULT 0, current_task_id TEXT, last_action TEXT NOT NULL DEFAULT '', last_action_at INTEGER, mem_avail_mb INTEGER, version TEXT NOT NULL DEFAULT '', started_at INTEGER NOT NULL, last_seen_at INTEGER NOT NULL, config_updated_at INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at INTEGER NOT NULL);
                INSERT INTO schema_migrations VALUES (1, 'baseline_schema', 1000), (2, 'workers_agent_type_column', 1000), (3, 'tasks_archived_at_column', 1000);
                """
            )
            conn.commit()
            conn.close()

            res = run_migrations(db_path)
            self.assertEqual(res["current_version"], MIGRATIONS[-1][0])
            self.assertEqual([a["version"] for a in res["applied"]], [m[0] for m in MIGRATIONS if m[0] > 3])
            self.assertTrue(Path(res["backup_path"]).is_file())

            c2 = sqlite3.connect(str(db_path))
            tables = {r[0] for r in c2.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            c2.close()
            self.assertIn("oauth_clients", tables)
            self.assertIn("oauth_tokens", tables)

    def test_oauth_persistence_across_restart_refresh_and_parent_revocation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "board.db"
            tokens_path = root / "tokens.json"
            admin_tok = issue_token(["*"], harness="cli", label="admin", admin=True, path=tokens_path)["token"]
            lane_issued = issue_token(["backend"], harness="claude-duet", label="duet", admin=False, path=tokens_path)
            lane_tok = lane_issued["token"]
            lane_prefix = lane_issued["record"]["prefix"]
            unused_prefix = issue_token(["general"], harness="cli", label="unused", admin=False, path=tokens_path)["record"]["prefix"]

            store1 = BoardStore(db_path)
            srv1 = AgentBoardServer(("127.0.0.1", 0), store1, tokens_path, local_admin=False)
            base1 = f"http://127.0.0.1:{srv1.server_address[1]}"
            threading.Thread(target=srv1.serve_forever, daemon=True).start()

            try:
                st_meta, meta = _http(f"{base1}/.well-known/oauth-authorization-server")
                self.assertEqual(st_meta, 200)
                self.assertIn("refresh_token", meta["grant_types_supported"])

                st_reg, reg = _http(
                    f"{base1}/oauth/register",
                    "POST",
                    {"client_name": "Claude Web", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]},
                )
                self.assertEqual(st_reg, 201)
                client_id = reg["client_id"]

                verifier = "persist-pkce-verifier-987654321"
                challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
                opener = build_opener(_NoRedirect)
                form = urlencode(
                    {
                        "client_id": client_id,
                        "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                        "state": "st1",
                        "code_challenge": challenge,
                        "code_challenge_method": "S256",
                        "board_token": lane_tok,
                    }
                ).encode("utf-8")
                req = Request(f"{base1}/oauth/authorize", data=form, headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
                try:
                    opener.open(req, timeout=5)
                    self.fail("Expected 302 redirect")
                except HTTPError as exc:
                    self.assertEqual(exc.code, 302)
                    code = parse_qs(urlparse(exc.headers["Location"]).query)["code"][0]

                st_tok, tok_data = _http(
                    f"{base1}/oauth/token",
                    "POST",
                    {"grant_type": "authorization_code", "client_id": client_id, "code": code, "code_verifier": verifier},
                    ctype="application/x-www-form-urlencoded",
                )
                self.assertEqual(st_tok, 200)
                access1 = tok_data["access_token"]
                refresh1 = tok_data["refresh_token"]
                self.assertTrue(access1.startswith("abo_"))
                self.assertTrue(refresh1.startswith("abr_"))

                # Raw tokens must NOT appear in SQLite
                con = sqlite3.connect(str(db_path))
                row = con.execute("SELECT access_hash, refresh_hash, parent_prefix FROM oauth_tokens").fetchone()
                con.close()
                self.assertNotEqual(row[0], access1)
                self.assertNotEqual(row[1], refresh1)
                self.assertEqual(row[0], hashlib.sha256(access1.encode("utf-8")).hexdigest())
                self.assertEqual(row[2], lane_prefix)
            finally:
                srv1.shutdown()
                srv1.server_close()

            # Simulate full server restart: wipe in-memory OAuth dicts and start srv2 on same DB
            mcp._OAUTH_TOKENS.clear()
            mcp._OAUTH_CLIENTS.clear()
            mcp._PENDING_CODES.clear()

            store2 = BoardStore(db_path)
            srv2 = AgentBoardServer(("127.0.0.1", 0), store2, tokens_path, local_admin=False)
            base2 = f"http://127.0.0.1:{srv2.server_address[1]}"
            threading.Thread(target=srv2.serve_forever, daemon=True).start()
            try:
                # 1. Existing access_token still works after restart
                st_mcp, mcp_res = _http(
                    f"{base2}/mcp",
                    "POST",
                    {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "board_create", "arguments": {"title": "Post-restart MCP", "role": "backend"}}},
                    token=access1,
                )
                self.assertEqual(st_mcp, 200)
                self.assertFalse(mcp_res["result"]["isError"])

                # 2. Registered DCR redirect_uri enforcement survives restart
                st_bad_redir, _ = _http(
                    f"{base2}/oauth/authorize",
                    "POST",
                    {"client_id": client_id, "redirect_uri": "https://evil.example/cb", "board_token": lane_tok},
                    ctype="application/x-www-form-urlencoded",
                )
                self.assertEqual(st_bad_redir, 400)

                # 3. Refresh token rotates access_token & refresh_token; old refresh_token is invalidated
                st_ref, ref_data = _http(
                    f"{base2}/oauth/token",
                    "POST",
                    {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh1},
                    ctype="application/x-www-form-urlencoded",
                )
                self.assertEqual(st_ref, 200)
                access2 = ref_data["access_token"]
                refresh2 = ref_data["refresh_token"]
                self.assertNotEqual(access2, access1)
                self.assertNotEqual(refresh2, refresh1)

                st_replay, _ = _http(
                    f"{base2}/oauth/token",
                    "POST",
                    {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh1},
                    ctype="application/x-www-form-urlencoded",
                )
                self.assertEqual(st_replay, 400)

                st_mcp2, _ = _http(f"{base2}/mcp", "POST", {"jsonrpc": "2.0", "id": 2, "method": "initialize", "params": {}}, token=access2)
                self.assertEqual(st_mcp2, 200)

                # Parent abt_* token reflects OAuth abo_* usage and sorts ahead of unused tokens
                st_toks, toks_res = _http(f"{base2}/api/tokens", token=admin_tok)
                self.assertEqual(st_toks, 200)
                tok_list = toks_res["tokens"]
                by_pref = {t["prefix"]: t for t in tok_list}
                self.assertIsNotNone(by_pref[lane_prefix]["last_used_at"])
                self.assertIsNotNone(by_pref[lane_prefix]["last_used_age_sec"])
                self.assertIsNone(by_pref[unused_prefix]["last_used_at"])
                prefixes = [t["prefix"] for t in tok_list]
                self.assertLess(prefixes.index(lane_prefix), prefixes.index(unused_prefix))

                # Non-admin token cannot PATCH /api/tokens/<prefix>
                st_forbid, _ = _http(
                    f"{base2}/api/tokens/{lane_prefix}",
                    "PATCH",
                    {"roles": ["*"]},
                    token=lane_tok,
                )
                self.assertEqual(st_forbid, 403)

                # Admin updates parent token to all lanes non-admin; active OAuth session sees it immediately without reconnect
                st_patch, patch_res = _http(
                    f"{base2}/api/tokens/{lane_prefix}",
                    "PATCH",
                    {"roles": ["*"], "admin": False},
                    token=admin_tok,
                )
                self.assertEqual(st_patch, 200)
                self.assertEqual(patch_res["token"]["roles"], ["*"])
                self.assertFalse(patch_res["token"]["admin"])

                st_mcp_fe, mcp_fe = _http(
                    f"{base2}/mcp",
                    "POST",
                    {"jsonrpc": "2.0", "id": 20, "method": "tools/call", "params": {"name": "board_create", "arguments": {"title": "Cross-lane after PATCH", "role": "frontend"}}},
                    token=access2,
                )
                self.assertEqual(st_mcp_fe, 200)
                self.assertFalse(mcp_fe["result"]["isError"])

                # Still non-admin even with wildcard roles: PATCH /api/tokens must stay 403
                st_forbid_wild, _ = _http(
                    f"{base2}/api/tokens/{unused_prefix}",
                    "PATCH",
                    {"admin": True},
                    token=lane_tok,
                )
                self.assertEqual(st_forbid_wild, 403)

                # 4. Revoking parent abt_* token immediately invalidates both access2 and refresh2
                st_rev, _ = _http(f"{base2}/api/tokens/{lane_prefix}", "DELETE", token=admin_tok)
                self.assertEqual(st_rev, 200)

                st_after_rev, _ = _http(f"{base2}/mcp", "POST", {"jsonrpc": "2.0", "id": 3, "method": "initialize", "params": {}}, token=access2)
                self.assertEqual(st_after_rev, 401)

                st_ref_after_rev, _ = _http(
                    f"{base2}/oauth/token",
                    "POST",
                    {"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh2},
                    ctype="application/x-www-form-urlencoded",
                )
                self.assertEqual(st_ref_after_rev, 400)
            finally:
                srv2.shutdown()
                srv2.server_close()


if __name__ == "__main__":
    unittest.main()
