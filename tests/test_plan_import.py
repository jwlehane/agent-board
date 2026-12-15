"""Sprint plan import: Markdown headings become lanes, bullets become cards.

The plan's "done when": a fixture plan imports to the expected cards, and a
second run imports nothing. Every other test pins down a parsing rule or a way
an import could go wrong (half-written, duplicated, or done by the wrong token).
"""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from board.importer import card_key, parse_sprint_plan, slugify  # noqa: E402
from board.migrations import MIGRATIONS, run_migrations  # noqa: E402
from board.store import SCHEMA_PATH, BoardError, BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402
from test_human_gate_and_assignment import _ServerCase  # noqa: E402

FIXTURE = REPO_DIR / "docs" / "examples" / "sprint-plan.md"

EXPECTED = [
    # (lane, title, tier, priority, assigned_harness)
    ("sales", "Email the spring price list to last year's 40 customers", "gate", 3, None),
    ("sales", "Quote the Smith Street retaining wall", "notify", 2, "claude"),
    ("sales", "Draft a referral offer for existing customers", "notify", 1, None),
    ("operations", "Pick a mulch supplier for April", "gate", 2, None),
    ("operations", "Build the crew schedule for weeks 14 to 17", "pair", 1, None),
    ("operations", "Service the two mowers before April 1", "notify", 1, None),
    ("books", "Reconcile the November and December bank statements", "notify", 2, None),
    ("books", "Chase the overdue Jensen invoice ($1,840)", "gate", 1, None),
    ("books", "Categorize Q1 receipts", "notify", 1, None),
    ("marketing", "Post three before-and-after photos a week", "notify", 1, None),
    ("marketing", "Rewrite the services page for the spring offer", "notify", 2, None),
]


def parse(md: str, **kw):
    return parse_sprint_plan(md, **kw)


class TestParser(unittest.TestCase):
    def test_fixture_parses_to_expected_lanes_and_cards(self) -> None:
        r = parse(FIXTURE.read_text(encoding="utf-8"), source_name="sprint-plan.md")
        self.assertEqual(r["plan"], "Hillside Landscaping: Spring Sprint plan")
        self.assertEqual([ln["name"] for ln in r["lanes"]], ["sales", "operations", "books", "marketing"])
        sales = r["lanes"][0]
        self.assertEqual(sales["description"], "Win back last year's customers before the spring rush.")
        email = sales["cards"][0]
        self.assertEqual(email["tier"], "gate")
        self.assertEqual(email["priority"], 3)
        self.assertEqual(email["body"], "Use the 2026 price sheet in the shared drive. Personalize the first line.")
        self.assertEqual(email["acceptance"], "the email went to all 40, with replies tracked on this card")
        self.assertIn("1 checked-off item(s)", " ".join(r["warnings"]))
        titles = [c["title"] for ln in r["lanes"] for c in ln["cards"]]
        self.assertNotIn("Update the website hours", titles)

    def test_tags_are_stripped_and_unknown_brackets_stay(self) -> None:
        r = parse("## Ops\n- Fix the [draft] fence [P4] [Gate]\n- Call Bob [priority: 5] [pair] [for:Agy]\n")
        a, b = r["lanes"][0]["cards"]
        self.assertEqual((a["title"], a["tier"], a["priority"]), ("Fix the [draft] fence", "gate", 4))
        self.assertEqual((b["title"], b["tier"], b["priority"], b["agent_type"]), ("Call Bob", "pair", 5, "agy"))

    def test_untagged_card_leaves_tier_and_priority_to_the_board(self) -> None:
        c = parse("## Ops\n- Plain card\n")["lanes"][0]["cards"][0]
        self.assertIsNone(c["tier"])
        self.assertIsNone(c["priority"])

    def test_numbered_lists_checkboxes_and_bold_titles(self) -> None:
        r = parse("## Ops\n1. **First thing**\n2) [ ] Second thing\n3. [X] Done thing\n")
        self.assertEqual([c["title"] for c in r["lanes"][0]["cards"]], ["First thing", "Second thing"])

    def test_code_fences_are_not_cards(self) -> None:
        r = parse("## Ops\n- Real card\n```\n- not a card\n## not a lane\n```\n- Another real card\n")
        self.assertEqual([ln["name"] for ln in r["lanes"]], ["ops"])
        self.assertEqual([c["title"] for c in r["lanes"][0]["cards"]], ["Real card", "Another real card"])

    def test_deeper_headings_stay_in_their_lane(self) -> None:
        r = parse("## Marketing\n### Social\n- A\n### Web\n- B\n")
        self.assertEqual([(ln["name"], [c["title"] for c in ln["cards"]]) for ln in r["lanes"]], [("marketing", ["A", "B"])])

    def test_h1_only_document_uses_h1_as_lanes_and_file_name_as_plan(self) -> None:
        r = parse("# Sales\n- A\n# Ops\n- B\n", source_name="/plans/q2-plan.md")
        self.assertEqual(r["lane_level"], 1)
        self.assertEqual([ln["name"] for ln in r["lanes"]], ["sales", "ops"])
        self.assertEqual(r["plan_slug"], "q2-plan")

    def test_bullets_before_any_lane_go_to_general_with_a_warning(self) -> None:
        r = parse("- Loose card\n## Ops\n- B\n")
        self.assertEqual(r["lanes"][0]["name"], "general")
        self.assertTrue(any("go to lane 'general'" in w for w in r["warnings"]))

    def test_repeated_title_in_a_lane_is_skipped_with_a_warning(self) -> None:
        r = parse("## Ops\n- Same  thing\n- same thing\n## Sales\n- Same thing\n")
        self.assertEqual(len(r["lanes"][0]["cards"]), 1)
        self.assertEqual(len(r["lanes"][1]["cards"]), 1)
        self.assertTrue(any("repeats line 2" in w for w in r["warnings"]))

    def test_sub_bullets_and_blank_lines_become_the_body(self) -> None:
        md = "## Ops\n- Card\n  First line.\n\n  - sub point\n    - deeper\n  Done when: it works\n- Next\n"
        c = parse(md)["lanes"][0]["cards"][0]
        self.assertEqual(c["body"], "First line.\n\n- sub point\n  - deeper")
        self.assertEqual(c["acceptance"], "it works")

    def test_text_back_at_bullet_indent_ends_the_card(self) -> None:
        c = parse("## Ops\n- Card\nA stray paragraph.\n  - not part of the card either? It starts a new card.\n")["lanes"][0]["cards"]
        self.assertEqual(c[0]["body"], "")

    def test_key_ignores_case_and_spacing_but_not_lane_or_plan(self) -> None:
        self.assertEqual(card_key("p", "ops", "Fix  the Fence"), card_key("p", "ops", "fix the fence"))
        self.assertNotEqual(card_key("p", "ops", "x"), card_key("p", "sales", "x"))
        self.assertNotEqual(card_key("p", "ops", "x"), card_key("q", "ops", "x"))

    def test_slugify(self) -> None:
        self.assertEqual(slugify("Sales & Marketing!"), "sales-marketing")
        self.assertEqual(slugify("  ##  "), "")
        self.assertEqual(slugify("Ops v2.0"), "ops-v2.0")

    def test_unusable_heading_skips_its_bullets(self) -> None:
        r = parse("## !!!\n- Lost card\n## Ops\n- Kept\n")
        self.assertEqual([ln["name"] for ln in r["lanes"]], ["ops"])
        self.assertTrue(any("no usable lane name" in w for w in r["warnings"]))

    def test_bad_lane_level(self) -> None:
        with self.assertRaises(ValueError):
            parse("## Ops\n- A\n", lane_level=9)


class TestImportToStore(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db = Path(self._tmp.name) / "board.db"
        self.store = BoardStore(self.db)
        self.parsed = parse(FIXTURE.read_text(encoding="utf-8"), source_name="sprint-plan.md")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _cards(self):
        return sorted(
            (t["role"], t["title"], t["tier"], t["priority"], t["assigned_harness"])
            for t in self.store.list_tasks(include_archived=True, limit=1000)
        )

    def test_plan_done_when_fixture_imports_then_second_run_imports_nothing(self) -> None:
        first = self.store.import_plan(self.parsed)
        self.assertEqual(sorted(first["lanes_created"]), ["books", "marketing", "operations", "sales"])
        self.assertEqual(self._cards(), sorted(EXPECTED))
        email = next(t for t in self.store.list_tasks() if t["title"].startswith("Email the spring"))
        detail = self.store.get_task_detail(email["id"])["task"]
        self.assertIn("2026 price sheet", detail["body"])
        self.assertIn("went to all 40", detail["acceptance"])

        second = self.store.import_plan(self.parsed)
        self.assertEqual(second["created"], [])
        self.assertEqual(len(second["skipped"]), len(EXPECTED))
        self.assertEqual(second["lanes_created"], [])
        self.assertEqual(self._cards(), sorted(EXPECTED))

    def test_done_and_archived_cards_are_not_recreated(self) -> None:
        self.store.import_plan(self.parsed)
        target = next(t for t in self.store.list_tasks() if t["title"] == "Categorize Q1 receipts")
        self.store.complete_task(target["id"], "owner", "done")
        self.store.archive_task(target["id"], "owner", is_admin=True)
        again = self.store.import_plan(self.parsed)
        self.assertEqual(again["created"], [])
        self.assertIn("already imported (archived)", [s["reason"] for s in again["skipped"] if s["task_id"] == target["id"]])

    def test_an_added_line_imports_just_that_card(self) -> None:
        self.store.import_plan(self.parsed)
        md = FIXTURE.read_text(encoding="utf-8") + "\n## Books\n- File the Q1 sales tax return [gate]\n"
        res = self.store.import_plan(parse(md, source_name="sprint-plan.md"))
        self.assertEqual([c["title"] for c in res["created"]], ["File the Q1 sales tax return"])

    def test_dry_run_writes_nothing(self) -> None:
        res = self.store.import_plan(self.parsed, dry_run=True)
        self.assertEqual(len(res["created"]), len(EXPECTED))
        self.assertTrue(res["dry_run"])
        self.assertEqual(self.store.list_tasks(), [])
        self.assertIsNone(self.store.get_lane("sales"))

    def test_missing_lanes_fail_the_whole_import_when_creating_lanes_is_off(self) -> None:
        self.store.create_lane("sales")
        with self.assertRaises(BoardError) as ctx:
            self.store.import_plan(self.parsed, create_lanes=False)
        self.assertIn("operations", str(ctx.exception))
        self.assertEqual(self.store.list_tasks(), [])

    def test_lane_aliases_and_lane_default_tier_apply(self) -> None:
        self.store.create_lane("books", aliases=["bookkeeping"], default_tier="gate")
        res = self.store.import_plan(parse("## Bookkeeping\n- Pay rent\n- Log receipts [silent]\n"))
        self.assertEqual(res["lanes_created"], [])
        self.assertEqual([(c["lane"], c["tier"]) for c in res["created"]], [("books", "gate"), ("books", "silent")])

    def test_unknown_agent_type_imports_the_card_open_to_the_lane(self) -> None:
        res = self.store.import_plan(parse("## Ops\n- Do it [for:nonesuch]\n"))
        self.assertIsNone(res["created"][0]["assigned_harness"])
        self.assertTrue(any("nonesuch" in w for w in res["warnings"]))

    def test_import_key_is_unique_in_the_database(self) -> None:
        self.store.import_plan(self.parsed)
        conn = sqlite3.connect(self.db)
        try:
            with conn:
                key = conn.execute("SELECT import_key FROM tasks WHERE import_key IS NOT NULL LIMIT 1").fetchone()[0]
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(
                        "INSERT INTO tasks(id, title, created_at, import_key) VALUES ('t_dupe', 'x', 0, ?)", (key,)
                    )
        finally:
            conn.close()

    def test_migration_v10_adds_import_key_to_an_older_board(self) -> None:
        conn = sqlite3.connect(self.db)
        try:
            with conn:
                conn.execute("DROP INDEX idx_tasks_import_key")
                conn.execute("ALTER TABLE tasks DROP COLUMN import_key")
                conn.execute("DELETE FROM schema_migrations WHERE version=10")
        finally:
            conn.close()
        res = run_migrations(self.db, SCHEMA_PATH)
        self.assertEqual(res["current_version"], MIGRATIONS[-1][0])
        self.assertIn({"version": 10, "name": "tasks_import_key"}, res["applied"])
        self.assertEqual(len(self.store.import_plan(self.parsed)["created"]), len(EXPECTED))


class TestImportOverHttpAndCli(_ServerCase):
    def test_only_an_admin_can_import(self) -> None:
        md = FIXTURE.read_text(encoding="utf-8")
        advisor = issue_token("", path=self.tokens_path, label="adv", advisor=True)["token"]
        for tok in (self.claude_worker, self.backend_human, advisor):
            st, _ = self.req("POST", "/api/import/sprint-plan", {"markdown": md}, token=tok)
            self.assertEqual(st, 403)
        self.assertEqual(self.store.list_tasks(), [])

        st, res = self.req("POST", "/api/import/sprint-plan", {"markdown": md, "dry_run": True}, token=self.agent_admin)
        self.assertEqual(st, 200, res)
        self.assertEqual(self.store.list_tasks(), [])
        st, res = self.req("POST", "/api/import/sprint-plan", {"markdown": md, "source": "sprint-plan.md"}, token=self.agent_admin)
        self.assertEqual(st, 200, res)
        self.assertEqual(len(res["created"]), len(EXPECTED))
        st, res = self.req("POST", "/api/import/sprint-plan", {"markdown": md, "source": "sprint-plan.md"}, token=self.agent_admin)
        self.assertEqual((st, len(res["created"])), (200, 0))

        st, _ = self.req("POST", "/api/import/sprint-plan", {"markdown": "  "}, token=self.agent_admin)
        self.assertEqual(st, 400)
        st, _ = self.req("POST", "/api/import/sprint-plan", {"markdown": md, "lane_level": 9}, token=self.agent_admin)
        self.assertEqual(st, 400)

    def test_imported_gate_cards_still_need_a_human(self) -> None:
        self.req("POST", "/api/import/sprint-plan", {"markdown": "## Backend\n- Deploy [gate]\n"}, token=self.agent_admin)
        st, res = self.req("POST", "/api/tasks/next", {"roles": ["backend"]}, token=self.claude_worker)
        self.assertEqual(st, 200)
        self.assertIsNone(res["task"])

    def test_cli_import_local_twice(self) -> None:
        env = dict(os.environ)
        env.update({"AGENT_BOARD_DB": str(self.root / "cli.db"),
                    "AGENT_BOARD_TOKENS": str(self.root / "cli-tokens.json"),
                    "AGENT_BOARD_CONFIG": str(self.root / "missing-worker.json"),
                    "XDG_CONFIG_HOME": str(self.root / "cfg")})
        env.pop("AGENT_BOARD_URL", None)
        env.pop("AGENT_BOARD_TOKEN", None)
        cmd = [sys.executable, "-m", "board.cli", "import", "sprint-plan", str(FIXTURE)]
        first = subprocess.run(cmd, cwd=REPO_DIR, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn(f"{len(EXPECTED)} new card(s), 0 already on the board", first.stdout)
        second = subprocess.run(cmd, cwd=REPO_DIR, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertIn(f"0 new card(s), {len(EXPECTED)} already on the board", second.stdout)
        missing = subprocess.run(cmd[:-1] + [str(self.root / "nope.md")], cwd=REPO_DIR, env=env,
                                 capture_output=True, text=True, timeout=30)
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("Cannot read plan file", missing.stderr)

    def test_cli_import_over_http(self) -> None:
        env = dict(os.environ)
        env.update({"AGENT_BOARD_URL": self.base, "AGENT_BOARD_TOKEN": self.agent_admin})
        cmd = [sys.executable, "-m", "board.cli", "import", "sprint-plan", str(FIXTURE), "--dry-run"]
        out = subprocess.run(cmd, cwd=REPO_DIR, env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("DRY RUN", out.stdout)
        self.assertEqual(self.store.list_tasks(), [])


if __name__ == "__main__":
    unittest.main()
