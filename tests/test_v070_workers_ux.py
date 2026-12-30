"""Tests for existing-worker join codes, lane coverage attribution, and mobile/chip-picker UI."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token, list_tokens, touch_token_usage  # noqa: E402


def _http_raw(url: str):
    try:
        with urlopen(Request(url), timeout=5) as resp:
            return resp.status, resp.read().decode("utf-8")
    except HTTPError as exc:
        return exc.code, exc.read().decode("utf-8")


def _http(url: str, method: str = "GET", body=None, token: str = ""):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestWorkersJoinCodeAndUx(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)
        self.admin_tok = issue_token(["*"], harness="cli", label="ops-admin", admin=True, path=self.tokens_path)["token"]
        self.worker_tok = issue_token(["backend"], harness="claude", label="non-admin-w", admin=False, path=self.tokens_path)["token"]

        self.srv = AgentBoardServer(
            ("127.0.0.1", 0),
            self.store,
            self.tokens_path,
            local_admin=False,
        )
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def test_existing_worker_join_code_endpoint_and_replace_tokens(self) -> None:
        for lname in ("backend", "qa", "review"):
            if self.store.get_lane(lname) is None:
                self.store.create_lane(lname, display_name=lname.title())
        self.store.worker_heartbeat(
            "worker-rejoin",
            "host-a",
            "claude",
            roles=["backend"],
            fallbacks=["general"],
        )
        # Admin override sets config_updated_at > 0 so re-enrolling must still update lanes cleanly
        self.store.update_worker_config("worker-rejoin", roles=["backend", "qa"], fallbacks=["general"])

        old_worker_tok = issue_token(["backend"], harness="claude", label="worker-rejoin", admin=False, path=self.tokens_path)
        admin_same_lbl = issue_token(["*"], harness="cli", label="worker-rejoin", admin=True, path=self.tokens_path)
        human_same_lbl = issue_token(["*"], harness="web-ui", label="worker-rejoin", human=True, path=self.tokens_path)

        st_403, _ = _http(f"{self.base}/api/workers/worker-rejoin/join-code", "POST", {}, token=self.worker_tok)
        self.assertEqual(st_403, 403)

        st_404, _ = _http(f"{self.base}/api/workers/does-not-exist/join-code", "POST", {}, token=self.admin_tok)
        self.assertEqual(st_404, 404)

        st, jc = _http(
            f"{self.base}/api/workers/worker-rejoin/join-code",
            "POST",
            {"replace_tokens": True},
            token=self.admin_tok,
        )
        self.assertEqual(st, 201, jc)
        self.assertEqual(jc["worker_id"], "worker-rejoin")
        self.assertEqual(jc["harness"], "claude")
        self.assertEqual(jc["roles"], ["backend", "qa"])
        self.assertEqual(jc["fallbacks"], ["general"])
        self.assertTrue(jc["replace_tokens"])
        self.assertIn("--join-code", jc["command"])
        self.assertIn("--worker-id \"worker-rejoin\"", jc["command"])

        # Mint a second join code with updated roles + replace_tokens=True and redeem it
        st2, jc2 = _http(
            f"{self.base}/api/workers/worker-rejoin/join-code",
            "POST",
            {"roles": ["backend", "review"], "fallbacks": [], "replace_tokens": True},
            token=self.admin_tok,
        )
        self.assertEqual(st2, 201, jc2)

        st_red, red = _http(
            f"{self.base}/api/workers/enroll",
            "POST",
            {
                "worker_id": "worker-rejoin",
                "hostname": "host-b",
                "harness": "claude",
                "join_code": jc2["code"],
            },
        )
        self.assertEqual(st_red, 200, red)
        self.assertEqual(red["status"], "approved")
        self.assertEqual(red["roles"], ["backend", "review"])
        self.assertEqual(red["fallbacks"], [])
        self.assertIn(old_worker_tok["record"]["prefix"], red["revoked_tokens"])

        prefixes = {t["prefix"] for t in list_tokens(self.tokens_path)}
        self.assertNotIn(old_worker_tok["record"]["prefix"], prefixes)
        self.assertIn(red["token_prefix"], prefixes)
        self.assertIn(admin_same_lbl["record"]["prefix"], prefixes)
        self.assertIn(human_same_lbl["record"]["prefix"], prefixes)

        updated_w = self.store.get_worker("worker-rejoin")
        self.assertIsNotNone(updated_w)
        self.assertEqual(updated_w["roles"], ["backend", "review"])
        self.assertEqual(updated_w["fallbacks"], [])

    def test_lanes_include_covering_workers_and_wildcard_flags(self) -> None:
        self.store.create_lane("ops-lane", display_name="Ops Lane")
        self.store.worker_heartbeat("dedicated-w", "h1", "agy", roles=["ops-lane"], fallbacks=[])
        self.store.worker_heartbeat("wild-w", "h2", "claude", roles=["*"], fallbacks=[])
        duet_tok = issue_token(["*"], harness="claude-duet", label="cloud-duet", admin=False, path=self.tokens_path)
        touch_token_usage(duet_tok["record"]["prefix"], self.tokens_path, min_interval_sec=0)
        scoped_tok = issue_token(["ops-lane"], harness="claude-duet", label="scoped-duet", admin=False, path=self.tokens_path)
        touch_token_usage(scoped_tok["record"]["prefix"], self.tokens_path, min_interval_sec=0)

        st, res = _http(f"{self.base}/api/lanes", token=self.admin_tok)
        self.assertEqual(st, 200)
        lanes = {l["name"]: l for l in res["lanes"]}
        ops = lanes["ops-lane"]
        cov = {c["id"]: c for c in ops["covering_workers"]}
        # Wildcard tokens (roles=["*"]) are excluded from coverage (§6.3, §13 Risk 15).
        self.assertNotIn("cloud-duet", cov)
        self.assertEqual(ops["online_workers"], 3)
        self.assertEqual(cov["dedicated-w"]["wildcard"], False)
        self.assertEqual(cov["dedicated-w"]["kind"], "worker")
        self.assertEqual(cov["wild-w"]["wildcard"], True)
        self.assertEqual(cov["wild-w"]["kind"], "worker")
        self.assertEqual(cov["scoped-duet"]["wildcard"], False)
        self.assertEqual(cov["scoped-duet"]["kind"], "token")

    def test_frontend_uses_chip_pickers_mobile_tables_and_join_code_action(self) -> None:
        html_txt = (REPO_DIR / "board" / "web" / "index.html").read_text(encoding="utf-8")
        app_js_txt = (REPO_DIR / "board" / "web" / "app.js").read_text(encoding="utf-8")
        all_js_txt = "\n".join(p.read_text(encoding="utf-8") for p in sorted((REPO_DIR / "board" / "web").glob("*.js")))
        css_txt = (REPO_DIR / "board" / "web" / "app.css").read_text(encoding="utf-8")
        combined_ui = html_txt + "\n" + all_js_txt
        self.assertIn('<link rel="stylesheet" href="/app.css">', html_txt)
        self.assertIn('<datalist id="lanes-datalist"></datalist>', html_txt)
        for field_id in ("ew-roles", "ew-fallbacks", "et-roles", "aw-roles", "jc-roles", "jc-fallbacks", "ae-roles", "ae-fallbacks"):
            self.assertIn(f'data-lane-picker="{field_id}"', html_txt)
            self.assertNotIn(f'id="{field_id}" list="lanes-datalist"', html_txt)

        self.assertIn("@container (width < 720px)", css_txt)
        for css_needle in (
            "grid-template-columns: minmax(0, 1fr)",
            ".comment-body",
            ".comment-compose",
            ".swm-row",
            "flex-wrap: wrap",
            "@media (max-width: 600px)",
            "dialog.modal",
        ):
            self.assertIn(css_needle, css_txt)
        self.assertIn("function parseTaskHash(hash)", app_js_txt)
        self.assertIn("/^#task[=/]([A-Za-z0-9_-]+)$/", app_js_txt)
        self.assertIn("hashchange", app_js_txt)
        self.assertIn('class="comment-body"', app_js_txt)
        self.assertIn('class="comment-compose"', app_js_txt)
        for needle in (
            'class="responsive-table"',
            "data-join-worker=",
            "btn-toggle-all-harnesses",
            "jc-replace-tokens",
            "setup-status-card",
            "schedules-card",
        ):
            self.assertIn(needle, combined_ui)
        for asset in ("/app.css", "/app.js", "/swarms.js", "/ui-utils.js", "/workers-ui.js", "/tokens-ui.js"):
            st_asset, _ = _http_raw(f"{self.base}{asset}")
            self.assertEqual(st_asset, 200, asset)

        # Behavior check for parseTaskHash across t_* / b_* and #task= / #task/ deep links
        if shutil.which("node"):
            m = re.search(r"function parseTaskHash\(hash\)\s*\{[^}]*\}", app_js_txt)
            self.assertIsNotNone(m, "parseTaskHash not found in board/web/app.js")
            node_script = (
                m.group(0)
                + "\nconsole.log(JSON.stringify(["
                + "parseTaskHash('#task=t_abc123'),"
                + "parseTaskHash('#task=b_migrated1'),"
                + "parseTaskHash('#task/t_legacy1'),"
                + "parseTaskHash('#task/b_legacy2'),"
                + "parseTaskHash('#other=1')"
                + "]));"
            )
            proc = subprocess.run(["node", "-e", node_script], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                json.loads(proc.stdout),
                ["t_abc123", "b_migrated1", "t_legacy1", "b_legacy2", ""],
            )

    def test_task_detail_eng_details_card_bounds_children(self) -> None:
        cards_css = (REPO_DIR / "board" / "web" / "cards.css").read_text(encoding="utf-8")
        app_css = (REPO_DIR / "board" / "web" / "app.css").read_text(encoding="utf-8")
        swarms_js = (REPO_DIR / "board" / "web" / "swarms.js").read_text(encoding="utf-8")
        app_js = (REPO_DIR / "board" / "web" / "app.js").read_text(encoding="utf-8")

        # .eng-details-body must constrain its single grid track to minmax(0, 1fr)
        # so wide <select> controls cannot expand the card past its right border
        # and push the Spawn Swarm button / timing strip / tiers out of bounds.
        eng_body = re.search(r"\.eng-details-body\s*\{[^}]*\}", cards_css)
        self.assertIsNotNone(eng_body, ".eng-details-body rule missing from cards.css")
        self.assertIn("grid-template-columns: minmax(0, 1fr)", eng_body.group(0))
        self.assertIn("min-inline-size: 0", eng_body.group(0))
        self.assertIn("max-inline-size: 100%", eng_body.group(0))

        for needle in (
            ".eng-details-body.grid-2",
            ".eng-details-body > *",
            ".td-control-row",
            ".td-subtasks-box",
            ".td-subtasks-head",
        ):
            self.assertIn(needle, cards_css)

        subtasks_box = re.search(r"\.td-subtasks-box\s*\{[^}]*\}", cards_css)
        self.assertIsNotNone(subtasks_box, ".td-subtasks-box rule missing from cards.css")
        self.assertIn("grid-template-columns: minmax(0, 1fr)", subtasks_box.group(0))
        self.assertIn("min-inline-size: 0", subtasks_box.group(0))
        self.assertIn("max-inline-size: 100%", subtasks_box.group(0))

        # Initiative strip and secret guard banner grids in task details stay bounded too
        for sel in (".init-strip", ".init-step", ".init-step-tasks", ".init-rollup", ".secret-guard-banner"):
            m = re.search(re.escape(sel) + r"\s*\{[^}]*\}", app_css)
            self.assertIsNotNone(m, f"{sel} rule missing from app.css")
            self.assertIn("grid-template-columns: minmax(0, 1fr)", m.group(0))

        self.assertIn('class="td-subtasks-box"', swarms_js)
        self.assertIn('class="td-subtasks-head"', swarms_js)
        self.assertIn('class="td-control-row"', swarms_js)
        self.assertIn('class="td-control-row"', app_js)


if __name__ == "__main__":
    unittest.main()
