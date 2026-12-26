"""v1.2.0 tests: Antigravity --hub/agentview helpers, doctor version probe, demo clear & MCP parity."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
if str(REPO_DIR) not in sys.path:
    sys.path.insert(0, str(REPO_DIR))

from board import demo as demo_mod  # noqa: E402
from board.doctor import parse_agy_version, probe_agy_cli  # noqa: E402
from board.mcp import handle_mcp_jsonrpc  # noqa: E402
from board.onboarding import SETUP_CREATED_BY, build_onboarding_plan  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402


class TestAntigravityDoctorAndParity(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)
        self.admin_tok = issue_token(roles=["*"], harness="cli", label="admin", admin=True, path=self.tokens_path)["token"]
        self.ops_tok = issue_token(roles=["ops"], harness="cli", label="ops-agent", admin=False, path=self.tokens_path)["token"]
        self.advisor_tok = issue_token(roles=["*"], harness="cli", label="advisor", admin=False, advisor=True, path=self.tokens_path)["token"]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _start_server(self):
        srv = AgentBoardServer(
            ("127.0.0.1", 0),
            self.store,
            self.tokens_path,
            public_url="http://127.0.0.1:8731",
            local_admin=False,
            scheduler_interval_sec=0,
        )
        port = srv.server_port
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, f"http://127.0.0.1:{port}"

    def _mcp(self, name: str, arguments: dict, *, roles, admin=False, advisor=False, label="agent"):
        ident = {
            "label": label,
            "harness": "mcp",
            "roles": roles,
            "admin": admin,
            "advisor": advisor,
            "human": False,
        }
        resp = handle_mcp_jsonrpc(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}},
            ident,
            self.store,
        )
        assert resp is not None
        result = resp["result"]
        return bool(result["isError"]), result["content"][0]["text"]

    def test_mcp_board_standup_and_unblock_parity(self) -> None:
        t_ops = self.store.create_task("Ops task", "detail", role="ops", tier="notify", priority=2, created_by="owner")
        t_dev = self.store.create_task("Dev task", "detail", role="dev", tier="notify", priority=2, created_by="owner")
        self.store.block_task(t_ops["id"], author="worker", kind="needs_input", reason="Need clarification")
        self.store.block_task(t_dev["id"], author="worker", kind="needs_input", reason="Need access")

        # tools/list exposes both parity tools for normal tokens and only board_standup for advisors
        list_normal = handle_mcp_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, {"roles": ["*"]}, self.store)
        names_normal = {t["name"] for t in list_normal["result"]["tools"]}
        self.assertIn("board_standup", names_normal)
        self.assertIn("board_unblock", names_normal)

        list_adv = handle_mcp_jsonrpc(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"roles": ["*"], "advisor": True},
            self.store,
        )
        names_adv = {t["name"] for t in list_adv["result"]["tools"]}
        self.assertIn("board_standup", names_adv)
        self.assertNotIn("board_unblock", names_adv)

        # Admin standup sees both blocked tasks; ops-scoped sees only ops
        err, raw = self._mcp("board_standup", {"hours": 24}, roles=["*"], admin=True)
        self.assertFalse(err, raw)
        admin_data = json.loads(raw)
        self.assertEqual(len(admin_data["blocked"]), 2)

        err, raw = self._mcp("board_standup", {"hours": 24}, roles=["ops"], admin=False)
        self.assertFalse(err, raw)
        ops_data = json.loads(raw)
        self.assertEqual({x["id"] for x in ops_data["blocked"]}, {t_ops["id"]})

        # Advisor can call board_standup, cannot call board_unblock
        err, raw = self._mcp("board_standup", {"hours": 24}, roles=["*"], advisor=True)
        self.assertFalse(err, raw)
        err, raw = self._mcp("board_unblock", {"task_id": t_ops["id"]}, roles=["*"], advisor=True)
        self.assertTrue(err)
        self.assertIn("403", raw)

        # Ops token can unblock ops card, denied (403) on dev card
        err, raw = self._mcp("board_unblock", {"task_id": t_ops["id"], "note": "Unblocked via MCP"}, roles=["ops"])
        self.assertFalse(err, raw)
        self.assertEqual(self.store.get_task_detail(t_ops["id"])["task"]["status"], "ready")

        err, raw = self._mcp("board_unblock", {"task_id": t_dev["id"]}, roles=["ops"])
        self.assertTrue(err)
        self.assertIn("403", raw)
        self.assertEqual(self.store.get_task_detail(t_dev["id"])["task"]["status"], "blocked")

    def test_parse_and_probe_agy_version(self) -> None:
        self.assertEqual(parse_agy_version("agy 1.6.2 (linux/amd64)"), (1, 6, 2))
        self.assertEqual(parse_agy_version("Antigravity CLI v1.6.1"), (1, 6, 1))
        self.assertIsNone(parse_agy_version("no version here"))

        fake_bin = self.root / "bin"
        fake_bin.mkdir()
        for name, out in (
            ("agy", "agy 1.5.9"),
            ("grok", "grok 0.1.0"),
            ("gemini", "gemini 0.2.0"),
        ):
            p = fake_bin / name
            p.write_text(f'#!/usr/bin/env bash\necho "{out}"\n', encoding="utf-8")
            p.chmod(0o755)

        agy_bin = fake_bin / "agy"
        env = dict(os.environ, PATH=f"{fake_bin}:/usr/bin:/bin", AGENT_BOARD_NO_UPDATE_CHECK="1")
        with patch.dict(os.environ, env, clear=True):
            p159 = probe_agy_cli()
            self.assertTrue(p159["found"])
            self.assertEqual(p159["version"], "1.5.9")
            self.assertFalse(p159["supports_agentview"])
            self.assertFalse(p159["supports_hub"])
            self.assertEqual(p159["update_hint"], "agy update")

            agy_bin.write_text('#!/usr/bin/env bash\necho "agy 1.6.1"\n', encoding="utf-8")
            agy_bin.chmod(0o755)
            p161 = probe_agy_cli()
            self.assertTrue(p161["supports_agentview"])
            self.assertFalse(p161["supports_hub"])
            self.assertEqual(p161["update_hint"], "agy update")

            agy_bin.write_text('#!/usr/bin/env bash\necho "agy 1.6.2"\n', encoding="utf-8")
            agy_bin.chmod(0o755)
            p162 = probe_agy_cli()
            self.assertTrue(p162["supports_agentview"])
            self.assertTrue(p162["supports_hub"])
            self.assertEqual(p162["update_hint"], "")

        # End-to-end CLI `doctor --json` detects agy, grok, gemini and includes agy_cli
        doc_env = dict(
            os.environ,
            PATH=f"{fake_bin}:/usr/bin:/bin",
            AGENT_BOARD_DB=str(self.db_path),
            AGENT_BOARD_TOKENS=str(self.tokens_path),
            AGENT_BOARD_NO_UPDATE_CHECK="1",
            HOME=str(self.root),
        )
        run = subprocess.run(
            [sys.executable, "-m", "board.cli", "--json", "doctor"],
            cwd=REPO_DIR, env=doc_env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(run.returncode, 0, run.stderr)
        doc = json.loads(run.stdout)
        self.assertIn("agy", doc["detected_binaries"])
        self.assertIn("grok", doc["detected_binaries"])
        self.assertIn("gemini", doc["detected_binaries"])
        self.assertTrue(doc["agy_cli"]["supports_hub"])
        self.assertTrue(doc["agy_cli"]["supports_agentview"])

    def test_cli_demo_clear_local_and_http(self) -> None:
        # Local SQLite mode: clear demo keeps real task
        self.store.create_task("Real task", "keep me", role="general", tier="notify", priority=2, created_by="owner")
        demo_mod.seed_business_demo(self.store)
        env_local = dict(
            os.environ,
            AGENT_BOARD_DB=str(self.db_path),
            AGENT_BOARD_TOKENS=str(self.tokens_path),
            AGENT_BOARD_URL="",
            AGENT_BOARD_TOKEN="",
            HOME=str(self.root),
        )
        r_loc = subprocess.run(
            [sys.executable, "-m", "board.cli", "--json", "demo", "clear"],
            cwd=REPO_DIR, env=env_local, capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_loc.returncode, 0, r_loc.stderr)
        out_loc = json.loads(r_loc.stdout)
        self.assertTrue(out_loc["ok"])
        self.assertGreater(out_loc["removed_tasks"], 0)
        remaining = [t["title"] for t in self.store.list_tasks()]
        self.assertEqual(remaining, ["Real task"])

        # HTTP mode: clear setup archives completed setup-wizard tasks
        plan = build_onboarding_plan(
            self.store,
            {"mode": "guided", "style": "business", "accounts": ["google_pro"], "include_approver": False, "include_notifications": False},
        )
        first_id = next(t["id"] for t in plan["tasks"] if t["tier"] != "gate")
        self.store.complete_task(first_id, author="owner", evidence="done")

        srv, base_url = self._start_server()
        try:
            env_http = dict(
                env_local,
                AGENT_BOARD_URL=base_url,
                AGENT_BOARD_TOKEN=self.admin_tok,
            )
            r_http = subprocess.run(
                [sys.executable, "-m", "board.cli", "--json", "demo", "clear", "--scope", "setup"],
                cwd=REPO_DIR, env=env_http, capture_output=True, text=True, check=False,
            )
            self.assertEqual(r_http.returncode, 0, r_http.stderr)
            out_http = json.loads(r_http.stdout)
            self.assertEqual(out_http["scope"], "setup")
            self.assertEqual(out_http["archived_tasks"], 1)
            self.assertEqual(self.store.get_task_detail(first_id)["task"]["status"], "archived")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_frontend_antigravity_helpers_in_node(self) -> None:
        node = shutil.which("node")
        if node is None:
            self.skipTest("node not installed")

        ui_utils_url = (REPO_DIR / "board/web/ui-utils.js").as_uri()
        card_ui_src = (REPO_DIR / "board/web/card-ui.js").read_text(encoding="utf-8")
        card_ui_node = card_ui_src.replace("from '/ui-utils.js'", f"from '{ui_utils_url}'")
        tmp_card = self.root / "card-ui.mjs"
        tmp_card.write_text(card_ui_node, encoding="utf-8")

        script = f"""
import assert from 'node:assert/strict';
import {{ buildConnectionSnippets }} from {json.dumps(ui_utils_url)};
import {{ renderAntigravityInspectHelper }} from {json.dumps(tmp_card.as_uri())};

const snips = buildConnectionSnippets(
  {{ id: 'agy-ide', name: 'Antigravity IDE / App / --hub / agentview', type: 'gui', adapter: 'mcp' }},
  'https://board.example.test',
  'abt_demo_placeholder',
  'ag-desk',
  'tech',
);
const parsed = JSON.parse(snips.stdioSnippet);
assert.equal(parsed.mcpServers['agent-board'].command, 'agent-board-mcp');
assert.match(snips.primaryOut, /agy --hub/);
assert.match(snips.primaryOut, /agy agentview --needs-you/);
assert.match(snips.primaryOut, /ssh -L 4400:localhost:4400/);

assert.equal(renderAntigravityInspectHelper({{}}), '');
const html = renderAntigravityInspectHelper({{ repo: "/tmp/it's-repo", branch_name: 'ab/t_123<x>' }});
assert.match(html, /Copy agy --hub/);
assert.match(html, /Copy agy agentview/);
assert.match(html, /Copy SSH tunnel/);
assert.match(html, /ab\\/t_123&lt;x&gt;/);
assert.ok(!html.includes('<x>'));
"""
        proc = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"Node helper check failed:\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
