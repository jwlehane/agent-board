"""Tests for Swarm Playbooks (DAG templates) and installable mobile PWA support."""

from __future__ import annotations

import json
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.mcp import handle_mcp_jsonrpc  # noqa: E402
from board.migrations import MIGRATIONS, run_migrations  # noqa: E402
from board.playbooks import (  # noqa: E402
    PlaybookManager,
    render_template,
    validate_playbook_steps,
)
from board.server import AgentBoardServer  # noqa: E402
from board.store import SCHEMA_PATH, BoardError, BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402


def _http_req(
    url: str, *, method: str = "GET", token: str = "", body: Optional[Dict[str, Any]] = None
) -> Tuple[int, bytes, Dict[str, str]]:
    headers = {"Accept": "*/*"}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=10) as resp:
            return int(resp.status), resp.read(), {k.lower(): v for k, v in resp.headers.items()}
    except HTTPError as exc:
        return int(exc.code), exc.read() or b"", {k.lower(): v for k, v in (exc.headers or {}).items()}


def _http_json(
    url: str, *, method: str = "GET", token: str = "", body: Optional[Dict[str, Any]] = None
) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
    st, raw, hdrs = _http_req(url, method=method, token=token, body=body)
    try:
        payload = json.loads(raw.decode("utf-8")) if raw else {}
    except ValueError:
        payload = {"raw": raw.decode("utf-8", errors="replace")}
    return st, payload, hdrs


class TestPlaybooksAndPwa(unittest.TestCase):
    def _start_server(self, store: BoardStore, tokens_path: Path) -> Tuple[AgentBoardServer, str]:
        srv = AgentBoardServer(("127.0.0.1", 0), store, tokens_path, local_admin=False, scheduler_interval_sec=0)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        return srv, f"http://127.0.0.1:{srv.server_address[1]}"

    def _stop_server(self, srv: AgentBoardServer) -> None:
        srv.shutdown()
        srv.server_close()

    def test_migration_v15_seeds_builtins_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "legacy.db"
            # Apply only migrations 1..14, then run full migrations to verify v15 upgrade path.
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            conn.execute(
                "CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at INTEGER NOT NULL)"
            )
            for ver, name, fn in MIGRATIONS:
                if ver <= 14:
                    fn(conn, SCHEMA_PATH)
                    conn.execute("INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, 1700000000)", (ver, name))
            conn.commit()
            conn.close()

            res = run_migrations(db_path, SCHEMA_PATH)
            self.assertGreaterEqual(res["current_version"], 15)
            self.assertIn(15, [a["version"] for a in res["applied"]])
            self.assertIsNotNone(res["backup_path"])

            store = BoardStore(db_path)
            mgr = PlaybookManager(store)
            ids = {p["id"] for p in mgr.list_playbooks()}
            self.assertTrue({"code-feature", "outreach-batch", "bug-triage", "parallel-research"}.issubset(ids))
            self.assertTrue(all(p["builtin"] for p in mgr.list_playbooks()))

            # Second run is idempotent.
            res2 = run_migrations(db_path, SCHEMA_PATH)
            self.assertEqual(res2["applied"], [])

    def test_dag_validation_and_safe_template_rendering(self) -> None:
        # Reject empty, >16, duplicate keys, self-dep, unknown dep, and cycles.
        for bad_steps, msg_part in (
            ([], "1 to 16"),
            ([{"key": f"s{i}", "title": f"Step {i}"} for i in range(17)], "1 to 16"),
            ([{"key": "dup", "title": "A"}, {"key": "dup", "title": "B"}], "Duplicate"),
            ([{"key": "a", "title": "A", "depends_on_steps": ["a"]}], "itself"),
            ([{"key": "a", "title": "A", "depends_on_steps": ["missing"]}], "unknown dependency"),
            (
                [
                    {"key": "a", "title": "A", "depends_on_steps": ["b"]},
                    {"key": "b", "title": "B", "depends_on_steps": ["a"]},
                ],
                "cycle",
            ),
        ):
            with self.assertRaises(BoardError) as ctx:
                validate_playbook_steps(bad_steps)
            self.assertIn(msg_part, str(ctx.exception))

        # Out-of-order declaration is topologically sorted cleanly.
        ordered = validate_playbook_steps([
            {"key": "review", "title": "Review", "depends_on_steps": ["build"]},
            {"key": "build", "title": "Build", "depends_on_indices": [2]},
            {"key": "plan", "title": "Plan"},
        ])
        self.assertEqual([s["key"] for s in ordered], ["plan", "build", "review"])

        # Safe rendering never interprets single braces or str.format syntax.
        rendered = render_template("Payload {raw} for {{feature}}\n\n\n{{empty}}!", {"feature": "Auth", "empty": ""})
        self.assertEqual(rendered, "Payload {raw} for Auth\n\n!")

    def test_launch_code_feature_outreach_and_parallel_research(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BoardStore(Path(tmp) / "board.db")
            mgr = PlaybookManager(store)

            # Missing required param rejected.
            with self.assertRaises(BoardError):
                mgr.launch("code-feature", params={})

            # Code Feature: Plan -> Build -> Pair Review
            cf = mgr.launch(
                "code-feature",
                params={"feature": "OAuth refresh", "role": "backend", "repo": "org/app"},
                created_by="owner",
            )
            self.assertEqual(cf["playbook_id"], "code-feature")
            self.assertEqual(len(cf["children"]), 3)
            plan_c, build_c, rev_c = cf["children"]
            self.assertEqual(plan_c["depends_on"], [])
            self.assertEqual(build_c["depends_on"], [plan_c["id"]])
            self.assertEqual(rev_c["depends_on"], [build_c["id"]])
            self.assertEqual(rev_c["tier"], "pair")
            self.assertEqual(plan_c["role"], "backend")

            # Initiative strip computes 3 ordered phases automatically.
            init = store.get_task_detail(build_c["id"])["initiative"]
            self.assertIsNotNone(init)
            self.assertEqual(len(init["phases"]), 3)

            # Outreach Batch: Draft -> Human Gate -> Log
            ob = mgr.launch(
                "outreach-batch",
                params={"campaign": "Spring Launch", "audience": "15 pilots"},
                created_by="owner",
            )
            draft_c, gate_c, log_c = ob["children"]
            self.assertEqual(gate_c["tier"], "gate")
            self.assertEqual(gate_c["depends_on"], [draft_c["id"]])
            self.assertEqual(log_c["depends_on"], [gate_c["id"]])
            self.assertEqual(log_c["tier"], "silent")

            # Parallel Research: 2 parallel tracks + review-result synthesis card depending on both.
            pr = mgr.launch("parallel-research", params={"topic": "SQLite WAL tuning"})
            self.assertEqual(len(pr["children"]), 2)
            self.assertIsNotNone(pr["synthesis"])
            self.assertEqual(pr["synthesis"]["tier"], "review")
            self.assertEqual(
                set(pr["synthesis"]["depends_on"]),
                {pr["children"][0]["id"], pr["children"][1]["id"]},
            )

    def test_rest_crud_rbac_mcp_and_cli(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "board.db"
            tokens_path = root / "tokens.json"
            store = BoardStore(db_path)
            admin_tok = issue_token(["*"], harness="cli", label="admin", admin=True, path=tokens_path)["token"]
            backend_tok = issue_token(["backend"], harness="claude", label="be", admin=False, path=tokens_path)["token"]
            advisor_tok = issue_token(["*"], harness="cli", label="adv", advisor=True, path=tokens_path)["token"]
            srv, base = self._start_server(store, tokens_path)
            try:
                # Advisor can list playbooks (200) but cannot launch (403).
                st, data, _ = _http_json(f"{base}/api/playbooks", token=advisor_tok)
                self.assertEqual(st, 200)
                self.assertGreaterEqual(len(data["playbooks"]), 4)
                st, _, _ = _http_json(
                    f"{base}/api/playbooks/code-feature/launch",
                    method="POST",
                    token=advisor_tok,
                    body={"params": {"feature": "X"}},
                )
                self.assertEqual(st, 403)

                # Lane-scoped token cannot launch into unauthorized lane (403), can launch into its own (201).
                st, _, _ = _http_json(
                    f"{base}/api/playbooks/code-feature/launch",
                    method="POST",
                    token=backend_tok,
                    body={"params": {"feature": "X", "role": "ops"}},
                )
                self.assertEqual(st, 403)
                st, launched, _ = _http_json(
                    f"{base}/api/playbooks/code-feature/launch",
                    method="POST",
                    token=backend_tok,
                    body={"params": {"feature": "Rate limit", "role": "backend"}},
                )
                self.assertEqual(st, 201, launched)

                # Non-admin cannot create or delete playbooks.
                st, _, _ = _http_json(
                    f"{base}/api/playbooks",
                    method="POST",
                    token=backend_tok,
                    body={"id": "custom-1", "name": "C1", "steps": [{"key": "a", "title": "A"}]},
                )
                self.assertEqual(st, 403)

                # Built-in cannot be deleted.
                st, _, _ = _http_json(f"{base}/api/playbooks/code-feature", method="DELETE", token=admin_tok)
                self.assertEqual(st, 400)

                # Admin CRUD + preview (no mutation).
                st, created, _ = _http_json(
                    f"{base}/api/playbooks",
                    method="POST",
                    token=admin_tok,
                    body={
                        "id": "release-flow",
                        "name": "Release Flow",
                        "category": "engineering",
                        "title_template": "Release {{ver}}",
                        "params": [{"name": "ver", "required": True}],
                        "steps": [
                            {"key": "verify", "title": "Verify {{ver}}", "depends_on_steps": ["prep"]},
                            {"key": "prep", "title": "Prep {{ver}}"},
                        ],
                    },
                )
                self.assertEqual(st, 201, created)
                self.assertEqual([s["key"] for s in created["playbook"]["steps"]], ["prep", "verify"])

                st, prev, _ = _http_json(
                    f"{base}/api/playbooks/release-flow/preview",
                    method="POST",
                    token=admin_tok,
                    body={"params": {"ver": "v1.2.3"}},
                )
                self.assertEqual(st, 200)
                self.assertEqual(prev["plan"]["title"], "Release v1.2.3")
                self.assertEqual(prev["plan"]["subtasks"][1]["depends_on_indices"], [0])

                st, patched, _ = _http_json(
                    f"{base}/api/playbooks/release-flow",
                    method="PATCH",
                    token=admin_tok,
                    body={"description": "Updated release checklist"},
                )
                self.assertEqual(st, 200)
                self.assertEqual(patched["playbook"]["description"], "Updated release checklist")

                st, _, _ = _http_json(f"{base}/api/playbooks/release-flow", method="DELETE", token=admin_tok)
                self.assertEqual(st, 200)

                # MCP tools: board_playbooks & board_playbook_launch (dry_run + live).
                admin_ident = {"prefix": "abt_adm", "roles": ["*"], "role": "general", "harness": "claude", "admin": True, "human": False, "advisor": False, "label": "mcp-adm"}
                adv_ident = {"prefix": "abt_adv", "roles": ["*"], "role": "general", "harness": "claude", "admin": False, "human": False, "advisor": True, "label": "mcp-adv"}
                tools_resp = handle_mcp_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, adv_ident, store)
                adv_names = {t["name"] for t in tools_resp["result"]["tools"]}
                self.assertNotIn("board_playbook_launch", adv_names)
                adm_tools = handle_mcp_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, admin_ident, store)
                adm_names = {t["name"] for t in adm_tools["result"]["tools"]}
                self.assertIn("board_playbooks", adm_names)
                self.assertIn("board_playbook_launch", adm_names)

                dry_resp = handle_mcp_jsonrpc(
                    {
                        "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                        "params": {"name": "board_playbook_launch", "arguments": {"playbook_id": "bug-triage", "params": {"issue": "Null ptr"}, "dry_run": True}},
                    },
                    admin_ident,
                    store,
                )
                self.assertFalse(dry_resp["result"]["isError"])
                dry_payload = json.loads(dry_resp["result"]["content"][0]["text"])
                self.assertEqual(dry_payload["plan"]["title"], "Bug: Null ptr")

                # CLI local SQLite roundtrip.
                cli_base = [str(REPO_DIR / "scripts/agent-board"), "--db", str(db_path)]
                r_list = subprocess.run([*cli_base, "playbook", "list"], capture_output=True, text=True, check=False)
                self.assertEqual(r_list.returncode, 0, r_list.stderr)
                self.assertIn("code-feature", r_list.stdout)

                r_create = subprocess.run(
                    [
                        *cli_base, "playbook", "create", "--id", "cli-pb", "--name", "CLI PB",
                        "--params-json", '[{"name":"item","required":true}]',
                        "--steps-json", '[{"key":"one","title":"Do {{item}}"}]',
                    ],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(r_create.returncode, 0, r_create.stderr)

                r_dry = subprocess.run(
                    [*cli_base, "playbook", "launch", "cli-pb", "--param", "item=smoke", "--dry-run"],
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(r_dry.returncode, 0, r_dry.stderr)
                self.assertEqual(json.loads(r_dry.stdout)["plan"]["subtasks"][0]["title"], "Do smoke")

                r_del = subprocess.run([*cli_base, "playbook", "delete", "cli-pb"], capture_output=True, text=True, check=False)
                self.assertEqual(r_del.returncode, 0, r_del.stderr)
            finally:
                self._stop_server(srv)

    def test_pwa_endpoints_sw_allowlist_and_lint_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = BoardStore(root / "board.db")
            tokens_path = root / "tokens.json"
            srv, base = self._start_server(store, tokens_path)
            try:
                # Manifest
                st, raw, hdrs = _http_req(f"{base}/manifest.webmanifest")
                self.assertEqual(st, 200)
                self.assertIn("manifest+json", hdrs.get("content-type", ""))
                mf = json.loads(raw.decode("utf-8"))
                self.assertEqual(mf["name"], "Agent Board")
                self.assertEqual(mf["display"], "standalone")
                self.assertEqual(mf["start_url"], "/#today")
                self.assertGreaterEqual(len(mf["icons"]), 3)
                self.assertEqual({sc["url"] for sc in mf["shortcuts"]}, {"/#today", "/#playbooks"})

                # Service Worker with root scope header
                st, sw_raw, hdrs = _http_req(f"{base}/sw.js")
                self.assertEqual(st, 200)
                self.assertEqual(hdrs.get("service-worker-allowed"), "/")
                sw_txt = sw_raw.decode("utf-8")
                self.assertIn("agent-board-shell-v1", sw_txt)
                self.assertIn("agent-board-data-v1", sw_txt)

                # Static assets
                for asset, ctype_sub in (
                    ("/playbooks.css", "text/css"),
                    ("/playbooks.js", "javascript"),
                    ("/pwa.js", "javascript"),
                    ("/icon.svg", "image/svg+xml"),
                ):
                    st, _, hdrs = _http_req(f"{base}{asset}")
                    self.assertEqual(st, 200, asset)
                    self.assertIn(ctype_sub, hdrs.get("content-type", ""), asset)

                # Valid PNG icons with expected dimensions
                for name, dim in (("/icon-192.png", 192), ("/icon-512.png", 512)):
                    st, png, hdrs = _http_req(f"{base}{name}")
                    self.assertEqual(st, 200, name)
                    self.assertEqual(hdrs.get("content-type"), "image/png")
                    self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
                    w, h = struct.unpack(">II", png[16:24])
                    self.assertEqual((w, h), (dim, dim))

                # index.html wires PWA & Playbooks
                html = (REPO_DIR / "board/web/index.html").read_text(encoding="utf-8")
                for marker in (
                    'rel="manifest" href="/manifest.webmanifest"',
                    'name="theme-color"',
                    'rel="apple-touch-icon" href="/icon-192.png"',
                    'href="/playbooks.css"',
                    'id="btn-install-pwa"',
                    'id="offline-banner"',
                    'id="btn-playbooks"',
                    'id="playbook-dialog"',
                    "import '/playbooks.js';",
                    "import '/pwa.js';",
                ):
                    self.assertIn(marker, html)
            finally:
                self._stop_server(srv)

        # LINT_BUDGET.md ceilings
        ceilings = {
            "board/store.py": 2600,
            "board/server.py": 1500,
            "board/cli.py": 1900,
            "board/mcp.py": 960,
            "board/playbooks.py": 600,
            "board/playbook_builtins.py": 600,
            "board/playbook_routes.py": 600,
            "board/web/app.js": 2800,
            "board/web/app.css": 600,
            "board/web/index.html": 1500,
            "board/web/playbooks.js": 600,
            "board/web/playbooks.css": 600,
            "board/web/pwa.js": 600,
            "board/web/sw.js": 600,
        }
        for rel, cap in ceilings.items():
            cnt = len((REPO_DIR / rel).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(cnt, cap, f"{rel} has {cnt} lines (ceiling {cap})")

        node = shutil.which("node")
        if node is None:
            self.skipTest("node not installed")

        # Validate sw.js allowlist/denylist behavior in Node.
        sw_code = (REPO_DIR / "board/web/sw.js").read_text(encoding="utf-8")
        sw_test = f"""
import assert from 'node:assert/strict';
import vm from 'node:vm';
const ctx = {{
  self: {{ addEventListener() {{}}, location: {{ origin: 'https://example.test' }}, skipWaiting() {{}}, clients: {{ claim() {{}} }} }},
  URL, Headers, Response, caches: {{}}, fetch: async () => ({{}}),
}};
vm.runInNewContext({json.dumps(sw_code)}, ctx);
for (const ok of ['/api/today', '/api/tasks', '/api/tasks/t_abc123', '/api/me', '/api/playbooks', '/api/playbooks/code-feature', '/api/lanes', '/api/workers']) {{
  assert.equal(ctx.isCacheableReadApi(ok), true, `Expected cacheable: ${{ok}}`);
}}
for (const bad of ['/api/tokens', '/api/tokens/abt_123', '/api/invites', '/api/audit', '/api/notifications', '/api/notifications/c1/deliveries', '/api/workers/pending', '/api/workers/join-codes', '/oauth/token', '/mcp', '/api/tasks/t_1/comment', '/api/playbooks/code-feature/launch']) {{
  assert.equal(ctx.isCacheableReadApi(bad), false, `Expected NOT cacheable: ${{bad}}`);
}}
"""
        proc = subprocess.run([node, "--input-type=module", "-e", sw_test], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"sw.js allowlist test failed:\n{proc.stderr}")

        # Validate renderTemplatePreview in playbooks.js.
        pb_uri = (REPO_DIR / "board/web/playbooks.js").as_uri()
        pb_test = f"""
import assert from 'node:assert/strict';
import {{ renderTemplatePreview }} from {json.dumps(pb_uri)};
assert.equal(renderTemplatePreview('Feature: {{{{feature}}}}', {{ feature: 'Dark mode' }}), 'Feature: Dark mode');
assert.equal(renderTemplatePreview('Plan: {{{{feature}}}}', {{}}), 'Plan: {{{{feature}}}}');
"""
        proc2 = subprocess.run([node, "--input-type=module", "-e", pb_test], capture_output=True, text=True, check=False)
        self.assertEqual(proc2.returncode, 0, f"playbooks.js preview test failed:\n{proc2.stderr}")


if __name__ == "__main__":
    unittest.main()
