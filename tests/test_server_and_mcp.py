"""Integration tests for board/server.py HTTP API, Streamable HTTP MCP, and OAuth 2.1 + PKCE."""

from __future__ import annotations

import base64
import hashlib
import json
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

from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class TestServerAndMCP(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        cls.store = BoardStore(root / "board.db")
        cls.tokens_path = root / "tokens.json"
        cls.admin_tok = issue_token(["admin"], harness="cli", label="admin", admin=True, path=cls.tokens_path)["token"]
        cls.lane_tok = issue_token(["backend"], harness="claude", label="dev-mac", admin=False, path=cls.tokens_path)["token"]

        cls.srv = AgentBoardServer(("127.0.0.1", 0), cls.store, cls.tokens_path, local_admin=False)
        cls.port = cls.srv.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.srv.shutdown()
        cls.srv.server_close()
        cls._tmp.cleanup()

    def _req(self, method: str, path: str, body=None, token: str = "", ctype: str = "application/json"):
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if body is not None:
            headers["Content-Type"] = ctype
            data = json.dumps(body).encode("utf-8") if ctype == "application/json" else urlencode(body).encode("utf-8")
        req = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8")
        except HTTPError as exc:
            return exc.code, exc.read().decode("utf-8")

    def test_health_ui_and_auth_enforcement(self) -> None:
        st, raw = self._req("GET", "/health")
        self.assertEqual(st, 200)
        self.assertTrue(json.loads(raw)["ok"])

        st_ui, html = self._req("GET", "/")
        self.assertEqual(st_ui, 200)
        self.assertIn("Agent Board", html)

        # Unauthenticated API call rejected when local_admin=False
        st_unauth, _ = self._req("GET", "/api/tasks")
        self.assertEqual(st_unauth, 401)

    def test_role_scoping_and_worker_api(self) -> None:
        # Admin creates one backend card and one finance card
        st1, r1 = self._req("POST", "/api/tasks", {"title": "API task", "role": "backend"}, token=self.admin_tok)
        self.assertEqual(st1, 201)
        t_back = json.loads(r1)["task"]["id"]

        st2, r2 = self._req("POST", "/api/tasks", {"title": "Secret payroll", "role": "finance"}, token=self.admin_tok)
        self.assertEqual(st2, 201)
        t_fin = json.loads(r2)["task"]["id"]

        # Backend lane token sees only backend card and cannot view finance card
        st_list, r_list = self._req("GET", "/api/tasks", token=self.lane_tok)
        self.assertEqual(st_list, 200)
        ids = [t["id"] for t in json.loads(r_list)["tasks"]]
        self.assertIn(t_back, ids)
        self.assertNotIn(t_fin, ids)

        st_forb, _ = self._req("GET", f"/api/tasks/{t_fin}", token=self.lane_tok)
        self.assertEqual(st_forb, 403)

        # Worker heartbeat + admin pause
        st_hb, r_hb = self._req(
            "POST",
            "/api/workers/heartbeat",
            {"worker_id": "mac-1", "hostname": "macbook", "harness": "claude", "roles": ["backend"], "mem_avail_mb": 4096},
            token=self.lane_tok,
        )
        self.assertEqual(st_hb, 200)
        self.assertEqual(json.loads(r_hb)["worker"]["status"], "idle")

        st_pause, r_pause = self._req("POST", "/api/workers/mac-1/config", {"paused": True}, token=self.admin_tok)
        self.assertEqual(st_pause, 200)
        self.assertTrue(json.loads(r_pause)["worker"]["paused"])

    def test_mcp_streamable_http_and_oauth_pkce_flow(self) -> None:
        # 1. Discovery metadata
        st_m, raw_m = self._req("GET", "/.well-known/oauth-protected-resource")
        self.assertEqual(st_m, 200)
        self.assertTrue(json.loads(raw_m)["resource"].endswith("/mcp"))

        # 2. Dynamic client registration
        st_reg, raw_reg = self._req(
            "POST",
            "/oauth/register",
            {"client_name": "Test MCP", "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]},
        )
        self.assertEqual(st_reg, 201)
        client_id = json.loads(raw_reg)["client_id"]

        # 3. PKCE authorize POST -> 302 redirect with code
        verifier = "test-pkce-verifier-0123456789abcdef"
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        opener = build_opener(_NoRedirect)
        form = urlencode(
            {
                "client_id": client_id,
                "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
                "state": "xyz123",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "board_token": self.lane_tok,
            }
        ).encode("utf-8")
        req = Request(self.base + "/oauth/authorize", data=form, headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
        try:
            opener.open(req, timeout=5)
            self.fail("Expected 302 redirect")
        except HTTPError as exc:
            self.assertEqual(exc.code, 302)
            loc = exc.headers.get("Location", "")
            qs = parse_qs(urlparse(loc).query)
            code = qs["code"][0]
            self.assertEqual(qs["state"][0], "xyz123")

        # 4. Exchange code + PKCE verifier for OAuth access token
        st_tok, raw_tok = self._req(
            "POST",
            "/oauth/token",
            {"grant_type": "authorization_code", "code": code, "code_verifier": verifier},
            ctype="application/x-www-form-urlencoded",
        )
        self.assertEqual(st_tok, 200)
        oauth_access = json.loads(raw_tok)["access_token"]
        self.assertTrue(oauth_access.startswith("abo_"))

        # 5. Call MCP initialize + tools/list + tools/call using OAuth token
        st_init, r_init = self._req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, token=oauth_access)
        self.assertEqual(st_init, 200)
        self.assertEqual(json.loads(r_init)["result"]["serverInfo"]["name"], "agent-board")

        st_tools, r_tools = self._req("POST", "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, token=oauth_access)
        self.assertEqual(st_tools, 200)
        names = [t["name"] for t in json.loads(r_tools)["result"]["tools"]]
        self.assertIn("board_claim_next", names)
        self.assertIn("board_workers", names)

        st_call, r_call = self._req(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "board_create", "arguments": {"title": "MCP task", "role": "backend"}}},
            token=oauth_access,
        )
        self.assertEqual(st_call, 200)
        self.assertFalse(json.loads(r_call)["result"]["isError"])

    def test_demo_seed_worker_delete_and_cli_roundtrip(self) -> None:
        # Non-admin cannot seed demo
        st_forb, _ = self._req("POST", "/api/demo/seed", {}, token=self.lane_tok)
        self.assertEqual(st_forb, 403)

        # Admin seeds sample board + workers
        st_seed, raw_seed = self._req("POST", "/api/demo/seed", {}, token=self.admin_tok)
        self.assertEqual(st_seed, 201)
        self.assertEqual(json.loads(raw_seed)["seeded_tasks"], 4)

        # Admin deletes one seeded worker
        st_del, raw_del = self._req("DELETE", "/api/workers/devbox-agy", token=self.admin_tok)
        self.assertEqual(st_del, 200)
        self.assertEqual(json.loads(raw_del)["deleted"], 1)

        # CLI HTTP roundtrip: add + list + show
        import subprocess
        res_add = subprocess.run(
            [str(REPO_DIR / "scripts/agent-board"), "--url", self.base, "--token", self.admin_tok, "--json", "add", "CLI task", "--role", "general"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_add.returncode, 0, res_add.stderr)
        tid = json.loads(res_add.stdout)["id"]
        res_show = subprocess.run(
            [str(REPO_DIR / "scripts/agent-board"), "--url", self.base, "--token", self.admin_tok, "--json", "show", tid],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_show.returncode, 0, res_show.stderr)
        self.assertEqual(json.loads(res_show.stdout)["task"]["title"], "CLI task")

        # Doctor diagnostics redact secret tokens and verify live /health
        res_doc = subprocess.run(
            [str(REPO_DIR / "scripts/agent-board"), "--url", self.base, "--token", self.admin_tok, "--json", "doctor"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(res_doc.returncode, 0, res_doc.stderr)
        self.assertNotIn(self.admin_tok, res_doc.stdout)
        doc = json.loads(res_doc.stdout)
        self.assertTrue(doc["health_ok"])
        self.assertTrue(doc["token_configured"])

    def test_oauth_redirect_validation_and_proxy_header_isolation(self) -> None:
        # Reject localhost subdomain spoofing in OAuth authorize
        st_reg, raw_reg = self._req(
            "POST",
            "/oauth/register",
            {"client_name": "Strict Client", "redirect_uris": ["http://127.0.0.1:9999/cb"]},
        )
        self.assertEqual(st_reg, 201)
        cid = json.loads(raw_reg)["client_id"]

        st_spoof, _ = self._req(
            "POST",
            "/oauth/authorize",
            {
                "client_id": cid,
                "redirect_uri": "http://localhost.evil.example/cb",
                "board_token": self.lane_tok,
            },
            ctype="application/x-www-form-urlencoded",
        )
        self.assertEqual(st_spoof, 400)

        # Reject unregistered redirect_uri for registered client
        st_unreg, _ = self._req(
            "POST",
            "/oauth/authorize",
            {
                "client_id": cid,
                "redirect_uri": "https://other.example/cb",
                "board_token": self.lane_tok,
            },
            ctype="application/x-www-form-urlencoded",
        )
        self.assertEqual(st_unreg, 400)

        # Verify local_admin server disables local_admin when X-Forwarded-For is present
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            local_srv = AgentBoardServer(("127.0.0.1", 0), BoardStore(root / "b.db"), root / "t.json", local_admin=True)
            lport = local_srv.server_address[1]
            lthread = threading.Thread(target=local_srv.serve_forever, daemon=True)
            lthread.start()
            try:
                req = Request(f"http://127.0.0.1:{lport}/health", headers={"X-Forwarded-For": "203.0.113.5"})
                with urlopen(req, timeout=5) as resp:
                    self.assertFalse(json.loads(resp.read().decode("utf-8"))["local_admin"])
                try:
                    urlopen(Request(f"http://127.0.0.1:{lport}/api/tasks", headers={"X-Forwarded-For": "203.0.113.5"}), timeout=5)
                    self.fail("Expected 401 when X-Forwarded-For is set")
                except HTTPError as exc:
                    self.assertEqual(exc.code, 401)
            finally:
                local_srv.shutdown()
                local_srv.server_close()


if __name__ == "__main__":
    unittest.main()
