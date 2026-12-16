"""Tests for P0 product-review fixes: harness normalization, role sync, and MCP coverage."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.discovery import EnrollmentManager  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token, list_tokens, touch_token_usage  # noqa: E402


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


class TestProductReviewP0(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)
        self.admin_tok = issue_token(["*"], harness="cli", label="ops-admin", admin=True, path=self.tokens_path)["token"]

        self.srv = AgentBoardServer(("127.0.0.1", 0), self.store, self.tokens_path, local_admin=False)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def test_harness_normalization_across_enrollment_and_heartbeat(self) -> None:
        self.store.create_harness(
            "my-cloud-bot",
            "My Cloud Bot",
            agent_type="cloud",
            adapter="custom",
            default_cmd="my-bot --headless",
        )
        reg = EnrollmentManager()
        jc = reg.create_join_code(roles="general", harness="Muse", label="muse-box")
        enrolled = reg.redeem_join_code(
            jc["code"],
            worker_id="muse-box",
            hostname="muse-host",
            harness="Muse",
            tokens_path=self.tokens_path,
            store=self.store,
            board_url=self.base,
        )
        self.assertEqual(enrolled["harness"], "muse")

        jc2 = reg.create_join_code(roles="general", harness="MY-CLOUD-BOT", label="cloud-bot-1")
        enrolled2 = reg.redeem_join_code(
            jc2["code"],
            worker_id="cloud-bot-1",
            tokens_path=self.tokens_path,
            store=self.store,
            board_url=self.base,
        )
        self.assertEqual(enrolled2["harness"], "my-cloud-bot")

        workers = {w["id"]: w for w in self.store.list_workers()}
        self.assertEqual(workers["muse-box"]["harness"], "muse")
        self.assertEqual(workers["muse-box"]["agent_type"], "cli")
        self.assertEqual(workers["cloud-bot-1"]["harness"], "my-cloud-bot")
        self.assertEqual(workers["cloud-bot-1"]["agent_type"], "cloud")

        hb = self.store.worker_heartbeat("cloud-bot-1", "h1", "MY-CLOUD-BOT")
        self.assertEqual(hb["harness"], "my-cloud-bot")
        self.assertEqual(hb["agent_type"], "cloud")
        self.assertEqual(hb["harness_adapter"], "custom")
        self.assertEqual(hb["harness_default_cmd"], "my-bot --headless")

    def test_worker_config_syncs_matching_worker_token_only(self) -> None:
        self.store.worker_heartbeat("worker-alpha", "h-alpha", "claude", roles=["general"], fallbacks=[])
        worker_tok = issue_token(["general"], harness="claude", label="worker-alpha", admin=False, path=self.tokens_path)
        admin_same = issue_token(["general"], harness="cli", label="worker-alpha", admin=True, path=self.tokens_path)
        adv_same = issue_token([], harness="claude", label="worker-alpha", advisor=True, path=self.tokens_path)

        st, res = _http(
            f"{self.base}/api/workers/worker-alpha/config",
            "POST",
            {"roles": ["backend", "qa"], "fallbacks": ["general"]},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, res)
        self.assertEqual(res["worker"]["roles"], ["backend", "qa"])
        self.assertEqual(res["synced_tokens"], [worker_tok["record"]["prefix"]])

        by_pref = {t["prefix"]: t for t in list_tokens(self.tokens_path)}
        self.assertEqual(by_pref[worker_tok["record"]["prefix"]]["roles"], ["backend", "qa", "general"])
        self.assertEqual(by_pref[admin_same["record"]["prefix"]]["roles"], ["general"])
        self.assertEqual(by_pref[adv_same["record"]["prefix"]]["roles"], [])

    def test_active_mcp_tokens_count_toward_coverage_while_webui_and_advisor_do_not(self) -> None:
        self.store.create_lane("claude-lane", display_name="Claude Lane")
        self.store.create_lane("webui-lane", display_name="WebUI Lane")
        self.store.create_lane("adv-lane", display_name="Advisor Lane")

        old_ts = int(time.time()) - 3 * 86400
        # Backdate created_at directly in DB via raw store helper so cards exceed Today's 24h uncovered threshold
        t_mcp = self.store.create_task("Waiting claude task", role="claude-lane", priority=2)
        t_web = self.store.create_task("Waiting web task", role="webui-lane", priority=2)
        t_adv = self.store.create_task("Waiting adv task", role="adv-lane", priority=2)
        conn = self.store._connect()
        try:
            with conn:
                conn.execute("UPDATE tasks SET created_at=?, status_changed_at=? WHERE id IN (?, ?, ?)", (old_ts, old_ts, t_mcp["id"], t_web["id"], t_adv["id"]))
        finally:
            conn.close()

        mcp_tok = issue_token(["claude-lane"], harness="claude-duet", label="cloud-duet", admin=False, path=self.tokens_path)
        web_tok = issue_token(["webui-lane"], harness="web-ui", label="owner-web", admin=True, path=self.tokens_path)
        adv_tok = issue_token([], harness="claude", label="outside-adv", advisor=True, path=self.tokens_path)

        touch_token_usage(mcp_tok["record"]["prefix"], self.tokens_path, min_interval_sec=0)
        touch_token_usage(web_tok["record"]["prefix"], self.tokens_path, min_interval_sec=0)
        touch_token_usage(adv_tok["record"]["prefix"], self.tokens_path, min_interval_sec=0)

        st_today, today = _http(f"{self.base}/api/today?visible=20", token=self.admin_tok)
        self.assertEqual(st_today, 200)
        uncovered_lanes = {i.get("lane") for i in today["top"] + today["more"] if i.get("tier") == "uncovered"}
        self.assertNotIn("claude-lane", uncovered_lanes)
        self.assertIn("webui-lane", uncovered_lanes)
        self.assertIn("adv-lane", uncovered_lanes)

        st_lanes, lanes_res = _http(f"{self.base}/api/lanes", token=self.admin_tok)
        self.assertEqual(st_lanes, 200)
        lanes = {l["name"]: l for l in lanes_res["lanes"]}
        self.assertEqual(lanes["claude-lane"]["online_workers"], 1)
        self.assertFalse(lanes["claude-lane"]["uncovered"])
        self.assertEqual(lanes["webui-lane"]["online_workers"], 0)
        self.assertEqual(lanes["adv-lane"]["online_workers"], 0)

        st_har, har_res = _http(f"{self.base}/api/harnesses", token=self.admin_tok)
        self.assertEqual(st_har, 200)
        harnesses = {h["id"]: h for h in har_res["harnesses"]}
        self.assertEqual(harnesses["claude-duet"]["online_workers"], 1)


if __name__ == "__main__":
    unittest.main()
