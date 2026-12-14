"""The business demo (plan item C1): a made-up landscaping company, mid-week.

The demo is only useful if the walkthrough in docs/demo-walkthrough.md works on
it, so these tests seed it and then do each step of that walkthrough the way the
owner would from a phone: through the same HTTP calls the Web UI makes, with a
human approver token.
"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from board import demo as demo_mod  # noqa: E402
from board.store import BoardError, BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402
from test_human_gate_and_assignment import _ServerCase  # noqa: E402

PRICE_LIST = "Email the spring price list to last year's 40 customers"
MULCH = "Pick a mulch supplier for April"
JENSEN = "Chase the overdue Jensen invoice ($1,840)"
PAGE = "Rewrite the services page for the spring offer"
RECONCILE = "Reconcile the November and December bank statements"
CREW = "Build the crew schedule for weeks 14 to 17"
QUOTE = "Quote the Smith Street retaining wall"


def _by_title(store: BoardStore) -> Dict[str, Dict[str, Any]]:
    return {t["title"]: t for t in store.list_tasks(limit=100)}


class TestBusinessDemoSeed(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = BoardStore(Path(self._tmp.name) / "board.db")
        self.res = demo_mod.seed_business_demo(self.store)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_today_has_five_things_on_the_first_screen_and_one_more(self) -> None:
        today = self.store.today()
        self.assertEqual(
            [(i["kind"], i["title"]) for i in today["top"]],
            [
                ("approve_start", PRICE_LIST),
                ("approve_result", MULCH),
                ("approve_start", JENSEN),
                ("decision", PAGE),
                ("input", RECONCILE),
            ],
        )
        self.assertEqual([i["kind"] for i in today["more"]], ["uncovered_reviewer"])
        self.assertIn("operations", today["more"][0]["title"])
        self.assertEqual(today["counts"]["health"], 0, "the demo must not fake a backup result")

    def test_the_rest_of_the_board_shows_work_moving(self) -> None:
        cards = _by_title(self.store)
        self.assertEqual(len(cards), 11)
        self.assertEqual(cards[QUOTE]["status"], "running")
        self.assertEqual(cards[QUOTE]["worker_id"], "office-claude")
        self.assertEqual(cards["Categorize Q1 receipts"]["status"], "done")
        self.assertEqual(cards["Service the two mowers before April 1"]["status"], "done")
        self.assertEqual(cards[CREW]["status"], "review")
        self.assertEqual(cards[CREW]["tier"], "pair")
        self.assertEqual({t["status"] for t in cards.values()} - {"ready", "running", "review", "blocked", "done"}, set())
        workers = {w["id"] for w in self.store.list_workers()}
        self.assertEqual(workers, {"office-claude", "books-claude", "yard-codex"})
        self.assertEqual(self.res["lanes_created"], ["sales", "operations", "books", "marketing"])

    def test_waits_read_like_a_real_week(self) -> None:
        cards = _by_title(self.store)
        self.assertGreaterEqual(cards[JENSEN]["in_status_sec"], 48 * 3600)
        self.assertGreaterEqual(cards[CREW]["in_status_sec"], 24 * 3600)
        self.assertLess(cards[MULCH]["in_status_sec"], 24 * 3600)

    def test_loading_twice_is_refused_and_changes_nothing(self) -> None:
        before = len(self.store.list_tasks(limit=100))
        with self.assertRaises(BoardError) as ctx:
            demo_mod.seed_business_demo(self.store)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(len(self.store.list_tasks(limit=100)), before)

    def test_a_changed_plan_fails_loudly_and_imports_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmpd:
            store = BoardStore(Path(tmpd) / "board.db")
            plan = Path(tmpd) / "plan.md"
            plan.write_text("# Somewhere else\n\n## Sales\n- A different card\n", encoding="utf-8")
            with self.assertRaises(BoardError) as ctx:
                demo_mod.seed_business_demo(store, plan_path=plan)
            self.assertIn("no longer has", str(ctx.exception))
            self.assertEqual(store.list_tasks(limit=100), [])


class TestBusinessDemoWalkthrough(_ServerCase):
    def test_only_an_admin_can_load_it(self) -> None:
        st, _ = self.req("POST", "/api/demo/business", {}, token=self.claude_worker)
        self.assertEqual(st, 403)
        advisor = issue_token("ignored", path=self.tokens_path, label="adv", advisor=True)["token"]
        st, _ = self.req("POST", "/api/demo/business", {}, token=advisor)
        self.assertEqual(st, 403)
        self.assertEqual(self.store.list_tasks(limit=100), [])
        st, res = self.req("POST", "/api/demo/business", {}, token=self.owner)
        self.assertEqual(st, 201)
        self.assertEqual(res["seeded_tasks"], 11)
        st, res = self.req("POST", "/api/demo/business", {}, token=self.owner)
        self.assertEqual(st, 409)

    def test_the_walkthrough_steps_work_from_the_web_ui_calls(self) -> None:
        st, _ = self.req("POST", "/api/demo/business", {}, token=self.owner)
        self.assertEqual(st, 201)
        st, today = self.req("GET", "/api/today?visible=5", token=self.owner)
        self.assertEqual(st, 200)
        ids = {i["title"]: i["action"]["task_id"] for i in today["top"]}

        # Step 2: read the agent's recommendation, then approve it. An admin agent cannot.
        st, detail = self.req("GET", f"/api/tasks/{ids[MULCH]}", token=self.owner)
        self.assertEqual(st, 200)
        self.assertIn("Supplier B", detail["handoffs"][0]["conclusion"])
        st, _ = self.req("POST", f"/api/tasks/{ids[MULCH]}/approve", {"note": "Go with B"}, token=self.agent_admin)
        self.assertEqual(st, 403)
        st, res = self.req("POST", f"/api/tasks/{ids[MULCH]}/approve", {"note": "Go with B"}, token=self.owner)
        self.assertEqual(st, 200, res)

        # Step 3: let the price-list email start; now an agent can claim it.
        st, _ = self.req("POST", f"/api/tasks/{ids[PRICE_LIST]}/approve", {"note": "Send it"}, token=self.owner)
        self.assertEqual(st, 200)

        # Step 4: answer the bookkeeping question and send the card back to the agent.
        st, _ = self.req("POST", f"/api/tasks/{ids[RECONCILE]}/comment",
                         {"body": "Both were for the Oak Lane job."}, token=self.owner)
        self.assertEqual(st, 200)
        st, _ = self.req("POST", f"/api/tasks/{ids[RECONCILE]}/unblock", {"note": "Answered"}, token=self.owner)
        self.assertEqual(st, 200)

        cards = _by_title(self.store)
        self.assertEqual(cards[MULCH]["status"], "done")
        self.assertEqual(cards[PRICE_LIST]["status"], "ready")
        self.assertTrue(cards[PRICE_LIST]["approved_by"])
        self.assertEqual(cards[RECONCILE]["status"], "ready")

        st, today = self.req("GET", "/api/today?visible=5", token=self.owner)
        self.assertEqual(
            [i["title"] for i in today["top"]],
            [JENSEN, PAGE, "1 pair card in operations waits for a second agent"],
        )
        self.assertEqual(today["more"], [])

    def test_cli_loads_it_locally(self) -> None:
        env = dict(os.environ)
        env.pop("AGENT_BOARD_URL", None)
        env.pop("AGENT_BOARD_TOKEN", None)
        env.update({"AGENT_BOARD_DB": str(self.root / "cli.db"),
                    "AGENT_BOARD_TOKENS": str(self.root / "cli-tokens.json"),
                    "AGENT_BOARD_CONFIG": str(self.root / "missing-worker.json"),
                    "XDG_CONFIG_HOME": str(self.root / "cfg")})
        run = subprocess.run([sys.executable, "-m", "board.cli", "demo", "business"], cwd=REPO_DIR, env=env,
                             capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 0, run.stderr)
        self.assertIn("Hillside Landscaping", run.stdout)
        again = subprocess.run([sys.executable, "-m", "board.cli", "demo", "business"], cwd=REPO_DIR, env=env,
                               capture_output=True, text=True, timeout=60)
        self.assertNotEqual(again.returncode, 0)
        self.assertIn("already on this board", again.stderr)


if __name__ == "__main__":
    unittest.main()
