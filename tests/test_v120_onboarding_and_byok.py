"""v1.2.0 tests: account-first onboarding wizard, BYOK presets, demo clear & v17 harnesses."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from board import __version__  # noqa: E402
from board.catalog_store import BUILTIN_HARNESSES  # noqa: E402
from board.demo import seed_business_demo  # noqa: E402
from board.migrations import MIGRATIONS, run_migrations  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402


class TestOnboardingAndByokV120(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "board.db"
        self.tokens_path = Path(self.tmp.name) / "tokens.json"
        self.store = BoardStore(self.db_path)
        self.admin_tok = issue_token(roles=["*"], harness="cli", label="admin-ui", admin=True, path=self.tokens_path)["token"]
        self.worker_tok = issue_token(roles=["general"], harness="claude", label="worker-1", admin=False, path=self.tokens_path)["token"]
        self.server = AgentBoardServer(
            ("127.0.0.1", 0),
            self.store,
            self.tokens_path,
            public_url="http://127.0.0.1:8731",
            local_admin=False,
            scheduler_interval_sec=0,
        )
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None, token: str | None = None) -> tuple[int, dict]:
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = Request(f"{self.base_url}{path}", data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_builtin_harnesses_and_migration_17(self) -> None:
        ids = {h[0] for h in BUILTIN_HARNESSES}
        self.assertIn("dot", ids)
        self.assertIn("gemini-cli", ids)
        self.assertIn("instinct", ids)
        self.assertIn(17, [v for v, _, _ in MIGRATIONS])
        self.assertGreaterEqual(MIGRATIONS[-1][0], 17)
        mig_path = REPO_ROOT / "board" / "migrations.py"
        self.assertLess(len(mig_path.read_text(encoding="utf-8").splitlines()), 500)

        # Verify v17 seeds dot and gemini-cli idempotently on an existing DB
        res = run_migrations(self.db_path)
        self.assertGreaterEqual(res["current_version"], 17)
        conn = self.store._connect()
        try:
            rows = {r["id"] for r in conn.execute("SELECT id FROM harnesses").fetchall()}
        finally:
            conn.close()
        self.assertIn("dot", rows)
        self.assertIn("gemini-cli", rows)
        self.assertIn("instinct", rows)

    def test_onboarding_catalog_shape(self) -> None:
        code, data = self._req("GET", "/api/onboarding/catalog", token=self.worker_tok)
        self.assertEqual(code, 200)
        provider_ids = {p["provider"] for p in data["account_catalog"]}
        self.assertTrue({"google", "anthropic", "openai", "xai", "deepseek", "personal", "byok_local"}.issubset(provider_ids))
        byok_ids = {b["id"] for b in data["byok_providers"]}
        self.assertTrue({"openrouter", "deepseek", "ollama", "gemini_api", "anthropic_api", "openai_api", "xai_api", "custom_openai"}.issubset(byok_ids))
        self.assertEqual([s["id"] for s in data["style_presets"]], ["business", "builder"])
        self.assertFalse(data["is_https"])
        self.assertFalse(data["demo_present"])

    def test_guided_onboarding_creates_chained_cards_and_https(self) -> None:
        code, res = self._req(
            "POST",
            "/api/onboarding/apply",
            {
                "mode": "guided",
                "style": "business",
                "lanes": ["operations", "sales", "marketing", "books", "tech"],
                "accounts": ["google_pro", "claude_pro", "chatgpt_plus", "dot_app", "muse_free", "instinct_app", "deepseek_api"],
                "include_approver": True,
                "include_notifications": True,
            },
            token=self.admin_tok,
        )
        self.assertEqual(code, 201)
        self.assertTrue(res["needs_https"])
        tasks = res["tasks"]
        titles = [t["title"] for t in tasks]
        self.assertTrue(any("Owner Approve key" in t for t in titles))
        self.assertTrue(any("HTTPS" in t for t in titles))
        self.assertTrue(any("claude-duet" in t and "Lead Assistant" in t for t in titles))
        self.assertTrue(any("agy-headless" in t for t in titles))
        self.assertTrue(any("dot" in t for t in titles))
        self.assertTrue(any("muse" in t for t in titles))
        self.assertTrue(any("instinct" in t for t in titles))
        self.assertTrue(any("BYOK" in t for t in titles))

        agy_card = next(t for t in tasks if "agy-headless" in t["title"])
        self.assertIn("Antigravity", agy_card["body"])
        self.assertIn("agy --hub", agy_card["body"])
        self.assertIn("setup:connect:agy-headless", agy_card["body"])
        instinct_card = next(t for t in tasks if "instinct" in t["title"])
        self.assertIn("Connected Apps", instinct_card["body"])
        self.assertIn("direct", instinct_card["body"].lower())

        final_card = next(t for t in tasks if "first real task" in t["title"].lower())
        expected_deps = {t["id"] for t in tasks if t["id"] != final_card["id"]}
        detail = self.store.get_task_detail(final_card["id"])["task"]
        self.assertEqual(set(detail["depends_on"]), expected_deps)

    def test_technical_onboarding_omits_https_when_already_https(self) -> None:
        self.server.public_url = "https://board.example.com"
        code, res = self._req(
            "POST",
            "/api/onboarding/apply",
            {
                "mode": "technical",
                "style": "builder",
                "lanes": ["backend", "docs"],
                "tools": [
                    {"harness": "claude-duet", "label": "lead-duet", "is_lead": True, "roles": ["*"]},
                    {"harness": "opencode", "label": "oc-be", "is_lead": False, "roles": ["backend"]},
                ],
                "include_approver": False,
                "include_notifications": False,
                "include_byok": False,
            },
            token=self.admin_tok,
        )
        self.assertEqual(code, 201)
        self.assertFalse(res["needs_https"])
        self.assertFalse(any("HTTPS" in t["title"] for t in res["tasks"]))
        lead_card = next(t for t in res["tasks"] if "lead-duet" in t["title"])
        self.assertIn("Lead Assistant", lead_card["title"])

    def test_clear_demo_preserves_real_tasks_and_archive_setup(self) -> None:
        real_task = self.store.create_task(title="Real customer quote", role="general", created_by="owner")
        self.store.worker_heartbeat("real-worker", "host-1", "claude", roles=["general"])
        seed_business_demo(self.store)

        code, res = self._req("POST", "/api/demo/clear", {"scope": "demo"}, token=self.admin_tok)
        self.assertEqual(code, 200)
        self.assertGreater(res["removed_tasks"], 0)
        self.assertGreater(res["removed_workers"], 0)

        remaining_ids = {t["id"] for t in self.store.list_tasks()}
        self.assertEqual(remaining_ids, {real_task["id"]})
        remaining_workers = {w["id"] for w in self.store.list_workers()}
        self.assertIn("real-worker", remaining_workers)
        self.assertNotIn("office-claude", remaining_workers)
        self.assertIn("removed_lanes", res)
        remaining_lanes = {ln["name"] for ln in self.store.list_lanes()}
        self.assertIn("general", remaining_lanes)
        self.assertNotIn("sales", remaining_lanes)
        self.assertNotIn("books", remaining_lanes)

        # Create setup cards, mark one done, confirm scope=setup archives only the done one
        _, ob = self._req(
            "POST",
            "/api/onboarding/apply",
            {"mode": "technical", "lanes": ["general"], "tools": [], "include_approver": False, "include_notifications": True},
            token=self.admin_tok,
        )
        done_id = ob["tasks"][0]["id"]
        open_id = ob["tasks"][1]["id"]
        self.store.complete_task(done_id, author="owner", evidence="Configured")

        code, arch = self._req("POST", "/api/demo/clear", {"scope": "setup"}, token=self.admin_tok)
        self.assertEqual(code, 200)
        self.assertEqual(arch["archived_tasks"], 1)
        self.assertEqual(self.store.get_task_detail(done_id)["task"]["status"], "archived")
        self.assertNotEqual(self.store.get_task_detail(open_id)["task"]["status"], "archived")

    def test_auth_and_static_assets(self) -> None:
        code, _ = self._req("POST", "/api/onboarding/apply", {"mode": "guided"}, token=self.worker_tok)
        self.assertEqual(code, 403)
        code, _ = self._req("POST", "/api/demo/clear", {"scope": "demo"}, token=self.worker_tok)
        self.assertEqual(code, 403)
        self.assertEqual(__version__, "1.3.0")

        for asset in ("/onboarding.js", "/byok.js", "/onboarding.css", "/card-ui.js", "/cards.css", "/recap-docs.js", "/sw.js"):
            with urlopen(f"{self.base_url}{asset}", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                text = resp.read().decode("utf-8")
                if asset == "/sw.js":
                    self.assertIn("/onboarding.js", text)
                    self.assertIn("/byok.js", text)
                    self.assertIn("/onboarding.css", text)
                    self.assertIn("/card-ui.js", text)
                    self.assertIn("/cards.css", text)
                    self.assertIn("/recap-docs.js", text)
                    self.assertIn("CACHE_VERSION = 16", text)


if __name__ == "__main__":
    unittest.main()
