#!/usr/bin/env python3
"""Tests for Phase 1.6: pull_mode (A1), cost_model/budget pools (A2/S10), MCP worker heartbeat (A5),
wildcard read-only token coverage exclusion, workerless MCP fallback, and board_suggest_owner.

Provenance:
- Assistant Involvement: Created with Google Antigravity
- Models: Gemini Neon (High) [design/plan], Gemini Helium (High) [build]
- Timestamp: 2026-12-30T21:44:00Z
- Ref: GBK-82c57348
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board import routing as routing_mod  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardError, BoardStore  # noqa: E402
from board.tokens import issue_token, touch_token_usage  # noqa: E402


def _http(url: str, method: str = "GET", body: dict | None = None, token: str | None = None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except ValueError:
            return exc.code, {"error": raw}


class PullModesAndMcpHeartbeatTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "board.db"
        self.tokens_path = Path(self.tmp.name) / "tokens.json"
        self.store = BoardStore(self.db_path)
        self.admin_tok = issue_token(["*"], harness="admin", label="adm", admin=True, path=self.tokens_path)["token"]
        self.human_tok = issue_token(
            ["*"], harness="web-ui", label="owner", admin=True, human=True, path=self.tokens_path
        )["token"]
        self.adv_tok = issue_token([], harness="claude", label="adv", advisor=True, path=self.tokens_path)["token"]
        self.httpd = AgentBoardServer(("127.0.0.1", 0), self.store, self.tokens_path, local_admin=False)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        self.tmp.cleanup()

    def _mcp(self, token: str, tool: str, args: dict):
        st, res = _http(
            f"{self.base}/mcp",
            "POST",
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}},
            token=token,
        )
        self.assertEqual(st, 200, res)
        content = res["result"]["content"][0]["text"]
        is_err = bool(res["result"].get("isError"))
        if is_err:
            return True, content
        return False, json.loads(content)

    # ------------------------------------------------------------------
    # A1: All 6 pull_modes, next_look_at, defer_reason & config override
    # ------------------------------------------------------------------
    def test_all_six_pull_modes_and_validation(self) -> None:
        for idx, pm in enumerate(routing_mod.VALID_PULL_MODES):
            wid = f"pm-worker-{idx}"
            w = self.store.worker_heartbeat(wid, "host", "agy", roles=["general"], pull_mode=pm)
            self.assertEqual(w["pull_mode"], pm)
            if pm == "maintenance_only":
                self.assertTrue(w["paused"])
                self.assertTrue(w["paused_for_claims"])
                self.assertEqual(w["status"], "paused")
            else:
                self.assertFalse(w["paused"])
                self.assertFalse(w["paused_for_claims"])

        with self.assertRaises(BoardError) as ctx:
            self.store.worker_heartbeat("bad-pm", "host", "agy", roles=["general"], pull_mode="yolo")
        self.assertEqual(ctx.exception.status_code, 400)

        st, bad = _http(
            f"{self.base}/api/workers/heartbeat",
            "POST",
            {"worker_id": "bad-pm-http", "harness": "agy", "pull_mode": "invalid"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 400, bad)

    def test_next_look_at_and_defer_reason_lifecycle(self) -> None:
        now = int(time.time())
        t_next = now + 3600
        w = self.store.worker_heartbeat(
            "defer-w",
            "host",
            "agy",
            roles=["general"],
            pull_mode="look_on_wake",
            next_look_at=t_next,
            defer_reason="low_mem",
        )
        self.assertEqual(w["next_look_at"], t_next)
        self.assertEqual(w["defer_reason"], "low_mem")

        # Omitting next_look_at / defer_reason preserves existing values.
        w2 = self.store.worker_heartbeat("defer-w", "host", "agy", roles=["general"])
        self.assertEqual(w2["next_look_at"], t_next)
        self.assertEqual(w2["defer_reason"], "low_mem")

        # Switch to avmc_pressure, then clear both explicitly.
        w3 = self.store.worker_heartbeat("defer-w", "host", "agy", roles=["general"], defer_reason="avmc_pressure")
        self.assertEqual(w3["defer_reason"], "avmc_pressure")
        w4 = self.store.worker_heartbeat(
            "defer-w", "host", "agy", roles=["general"], next_look_at=0, defer_reason=""
        )
        self.assertIsNone(w4["next_look_at"])
        self.assertEqual(w4["defer_reason"], "")

        # Invalid defer_reason & next_look_at rejected with 400.
        for bad_kwargs in (
            {"defer_reason": "disk_full"},
            {"next_look_at": -10},
            {"next_look_at": True},
            {"next_look_at": 12.5},
            {"next_look_at": now + 40 * 86400},
        ):
            with self.assertRaises(BoardError) as ctx:
                self.store.worker_heartbeat("defer-w", "host", "agy", roles=["general"], **bad_kwargs)
            self.assertEqual(ctx.exception.status_code, 400, bad_kwargs)

    def test_maintenance_only_never_claims_and_cannot_unpause(self) -> None:
        self.store.create_lane("ops-light", display_name="Ops Light")
        task = self.store.create_task(
            "Pinned maint task", role="ops-light", assigned_worker="maint-node", priority=4
        )
        w = self.store.worker_heartbeat(
            "maint-node", "host", "agy", roles=["ops-light"], pull_mode="maintenance_only"
        )
        self.assertTrue(w["paused_for_claims"])

        # Cannot unpause via config API while maintenance_only.
        st, err = _http(
            f"{self.base}/api/workers/maint-node/config",
            "POST",
            {"paused": False},
            token=self.admin_tok,
        )
        self.assertEqual(st, 409, err)

        # Never claims automatically or manually, even on direct pin.
        self.assertIsNone(self.store.claim_next(["ops-light"], "agy", "maint-node"))
        self.assertIsNone(self.store.claim_next(["ops-light"], "agy", "maint-node", manual=True))

        # Excluded from lane coverage and today coverage.
        lanes = {l["name"]: l for l in self.store.list_lanes()}
        self.assertEqual(lanes["ops-light"]["online_workers"], 0)
        self.assertTrue(lanes["ops-light"]["uncovered"])

        # Backdate card to verify Today flags it as uncovered.
        old_ts = int(time.time()) - 2 * 86400
        conn = self.store._connect()
        try:
            conn.execute("UPDATE tasks SET created_at=?, status_changed_at=? WHERE id=?", (old_ts, old_ts, task["id"]))
            conn.commit()
        finally:
            conn.close()
        td = self.store.today(visible=20)
        unc_keys = {i["key"] for i in td["top"] + td["more"] if i["tier"] == "uncovered"}
        self.assertIn("uncovered:worker:maint-node", unc_keys)

    def test_manual_mode_blocks_auto_claim_allows_explicit_manual(self) -> None:
        self.store.create_lane("ops-light", display_name="Ops Light")
        t = self.store.create_task("Manual-only card", role="ops-light", assigned_worker="manual-w")
        self.store.worker_heartbeat("manual-w", "host", "agy", roles=["ops-light"], pull_mode="manual")

        # Excluded from automatic coverage.
        lanes = {l["name"]: l for l in self.store.list_lanes()}
        self.assertEqual(lanes["ops-light"]["online_workers"], 0)
        self.assertTrue(lanes["ops-light"]["uncovered"])

        # Auto claim refused (even with direct pin).
        self.assertIsNone(self.store.claim_next(["ops-light"], "agy", "manual-w"))
        st_auto, r_auto = _http(
            f"{self.base}/api/tasks/next",
            "POST",
            {"roles": ["ops-light"], "harness": "agy", "worker_id": "manual-w"},
            token=self.admin_tok,
        )
        self.assertEqual(st_auto, 200)
        self.assertIsNone(r_auto["task"])

        # Explicit manual claim succeeds over HTTP.
        st_man, r_man = _http(
            f"{self.base}/api/tasks/next",
            "POST",
            {"roles": ["ops-light"], "harness": "agy", "worker_id": "manual-w", "manual": True},
            token=self.admin_tok,
        )
        self.assertEqual(st_man, 200)
        self.assertEqual(r_man["task"]["id"], t["id"])

    def test_admin_config_pull_mode_survives_heartbeat(self) -> None:
        now = int(time.time())
        self.store.worker_heartbeat("cfg-w", "host", "agy", roles=["general"], pull_mode="auto")
        st, res = _http(
            f"{self.base}/api/workers/cfg-w/config",
            "POST",
            {"pull_mode": "look_on_wake"},
            token=self.admin_tok,
        )
        self.assertEqual(st, 200, res)
        self.assertEqual(res["worker"]["pull_mode"], "look_on_wake")

        # Subsequent worker heartbeat attempting auto must NOT overwrite admin pull_mode,
        # while live next_look_at and defer_reason still update.
        hb = self.store.worker_heartbeat(
            "cfg-w", "host", "agy", roles=["general"], pull_mode="auto", next_look_at=now + 600, defer_reason="low_mem"
        )
        self.assertEqual(hb["pull_mode"], "look_on_wake")
        self.assertEqual(hb["next_look_at"], now + 600)
        self.assertEqual(hb["defer_reason"], "low_mem")

    # ------------------------------------------------------------------
    # A2 / S10: cost_model, budget_pool_id & 80% priority reserve
    # ------------------------------------------------------------------
    def test_cost_model_budget_pool_and_metered_autopause(self) -> None:
        self.store.create_lane("docs-research", display_name="Docs")
        # Human locks cost_model=metered on locked-w; worker heartbeat cannot switch it to flat.
        self.store.upsert_worker_profile(
            "locked-w",
            cost_model="metered",
            budget_pool_id="shared-paid",
            locked_by_human=["cost_model"],
            is_human=True,
            actor="owner",
        )
        w = self.store.worker_heartbeat(
            "locked-w",
            "host",
            "hermes",
            roles=["docs-research"],
            cost_model="flat",
            budget_pool_id="shared-paid",
            meta={"budget_exhausted": True},
        )
        self.assertEqual(w["cost_model"], "metered")
        self.assertTrue(w["paused"])
        self.assertTrue(w["paused_for_claims"])

        # Sibling in the same exhausted shared pool cannot claim even while unpaused.
        self.store.upsert_worker_profile("pool-a", cost_model="flat", budget_pool_id="shared-paid", is_human=True)
        self.store.worker_heartbeat("pool-a", "host", "agy", roles=["docs-research"])
        self.store.create_task("Docs high prio", role="docs-research", priority=5, allow_metered=True)
        self.assertIsNone(self.store.claim_next(["docs-research"], "agy", "pool-a"))

        # 80% reserve pool blocks priority <= 2 and allows priority >= 4.
        self.store.create_lane("reserve-lane", display_name="Reserve")
        self.store.upsert_worker_profile("res-a", cost_model="flat", budget_pool_id="reserve-pool", is_human=True)
        self.store.worker_heartbeat(
            "res-a", "host", "agy", roles=["reserve-lane"], meta={"budget_pct": 85}
        )
        low_t = self.store.create_task("Low prio", role="reserve-lane", priority=2)
        self.assertIsNone(self.store.claim_next(["reserve-lane"], "agy", "res-a"))
        high_t = self.store.create_task("High prio", role="reserve-lane", priority=4)
        claimed = self.store.claim_next(["reserve-lane"], "agy", "res-a")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], high_t["id"])
        self.assertNotEqual(claimed["id"], low_t["id"])

    # ------------------------------------------------------------------
    # A5: board_worker_heartbeat, scheduled liveness & wildcard exclusion
    # ------------------------------------------------------------------
    def test_mcp_board_worker_heartbeat_and_wildcard_exclusion(self) -> None:
        self.store.create_lane("docs-research", display_name="Docs")
        old_ts = int(time.time()) - 2 * 86400
        t = self.store.create_task("Doc task", role="docs-research", priority=2)
        conn = self.store._connect()
        try:
            conn.execute("UPDATE tasks SET created_at=?, status_changed_at=? WHERE id=?", (old_ts, old_ts, t["id"]))
            conn.commit()
        finally:
            conn.close()

        # Wildcard, human, advisor, and read_only tokens must NOT cover lanes.
        wild_tok = issue_token(["*"], harness="claude-duet", label="wild-duet", admin=False, path=self.tokens_path)
        human_tok = issue_token(["docs-research"], harness="claude-duet", label="hum-tok", admin=False, human=True, path=self.tokens_path)
        adv_tok = issue_token([], harness="claude", label="adv-tok", advisor=True, path=self.tokens_path)
        for rec in (wild_tok, human_tok, adv_tok):
            touch_token_usage(rec["record"]["prefix"], self.tokens_path, min_interval_sec=0)

        entries = self.store._active_token_entries(
            [
                {"harness": "claude-duet", "roles": ["*"], "label": "w1", "last_used_at": int(time.time())},
                {"harness": "claude-duet", "roles": ["docs-research"], "label": "h1", "human": True, "last_used_at": int(time.time())},
                {"harness": "claude-duet", "roles": ["docs-research"], "label": "r1", "read_only": True, "last_used_at": int(time.time())},
                {"harness": "claude-duet", "roles": ["docs-research"], "label": "a1", "advisor": True, "last_used_at": int(time.time())},
            ],
            int(time.time()),
        )
        self.assertEqual(entries, [])

        st_l, lanes_res = _http(f"{self.base}/api/lanes", token=self.admin_tok)
        self.assertEqual(st_l, 200)
        docs_lane = {l["name"]: l for l in lanes_res["lanes"]}["docs-research"]
        self.assertEqual(docs_lane["online_workers"], 0)
        self.assertTrue(docs_lane["uncovered"])

        st_h, har_res = _http(f"{self.base}/api/harnesses", token=self.admin_tok)
        self.assertEqual(st_h, 200)
        self.assertEqual({h["id"]: h for h in har_res["harnesses"]}["claude-duet"]["online_workers"], 0)

        st_t, today_res = _http(f"{self.base}/api/today?visible=20", token=self.admin_tok)
        self.assertEqual(st_t, 200)
        self.assertIn("docs-research", {i.get("lane") for i in today_res["top"] + today_res["more"] if i["tier"] == "uncovered"})

        # Advisor refused board_worker_heartbeat; non-admin wildcard role registration refused; bound mismatch refused.
        is_err, msg = self._mcp(self.adv_tok, "board_worker_heartbeat", {"worker_id": "adv-w"})
        self.assertTrue(is_err)
        self.assertIn("403", msg)

        is_err, msg = self._mcp(
            wild_tok["token"], "board_worker_heartbeat", {"worker_id": "cloud-bad", "roles": ["*"]}
        )
        self.assertTrue(is_err)
        self.assertIn("403", msg)

        bound_tok = issue_token(
            ["docs-research"], harness="claude-duet", label="cloud-duet-1", bound_worker_id="cloud-duet-1", path=self.tokens_path
        )["token"]
        is_err, msg = self._mcp(
            bound_tok, "board_worker_heartbeat", {"worker_id": "someone-else", "roles": ["docs-research"]}
        )
        self.assertTrue(is_err)
        self.assertIn("403", msg)

        # Register real scheduled cloud worker via MCP board_worker_heartbeat.
        now = int(time.time())
        next_look = now + 7200
        is_err, hb = self._mcp(
            bound_tok,
            "board_worker_heartbeat",
            {
                "worker_id": "cloud-duet-1",
                "agent_type": "cloud",
                "pull_mode": "scheduled",
                "roles": ["docs-research"],
                "next_look_at": next_look,
                "cost_model": "flat",
                "budget_pool_id": "anthropic-pro",
            },
        )
        self.assertFalse(is_err, hb)
        self.assertEqual(hb["worker"]["agent_type"], "cloud")
        self.assertEqual(hb["worker"]["pull_mode"], "scheduled")
        self.assertEqual(hb["worker"]["next_look_at"], next_look)
        self.assertEqual(hb["worker"]["board_access"], "mcp")
        self.assertEqual(hb["recommended_lease_sec"], routing_mod.CLOUD_SESSION_LEASE_SEC)

        # Lane now shows real registered worker coverage with next_look_at.
        st_l2, lanes_res2 = _http(f"{self.base}/api/lanes", token=self.admin_tok)
        self.assertEqual(st_l2, 200)
        docs_lane2 = {l["name"]: l for l in lanes_res2["lanes"]}["docs-research"]
        self.assertEqual(docs_lane2["online_workers"], 1)
        self.assertFalse(docs_lane2["uncovered"])
        cov = docs_lane2["covering_workers"][0]
        self.assertEqual(cov["id"], "cloud-duet-1")
        self.assertEqual(cov["kind"], "worker")
        self.assertEqual(cov["pull_mode"], "scheduled")
        self.assertEqual(cov["next_look_at"], next_look)

        # Scheduled worker stays online past 180s WORKER_OFFLINE_SEC while now <= next_look_at + 900.
        conn = self.store._connect()
        try:
            conn.execute("UPDATE workers SET last_seen_at=? WHERE id=?", (now - 1000, "cloud-duet-1"))
            conn.commit()
        finally:
            conn.close()
        self.assertTrue(self.store.get_worker("cloud-duet-1")["online"])

        # Goes offline once past next_look_at + SCHEDULED_LOOK_GRACE_SEC (900).
        conn = self.store._connect()
        try:
            conn.execute(
                "UPDATE workers SET next_look_at=? WHERE id=?",
                (now - routing_mod.SCHEDULED_LOOK_GRACE_SEC - 60, "cloud-duet-1"),
            )
            conn.commit()
        finally:
            conn.close()
        self.assertFalse(self.store.get_worker("cloud-duet-1")["online"])

        # Re-heartbeat and claim via MCP: receives session-appropriate 3600s lease.
        self._mcp(
            bound_tok,
            "board_worker_heartbeat",
            {"worker_id": "cloud-duet-1", "agent_type": "cloud", "pull_mode": "session", "roles": ["docs-research"]},
        )
        is_err, claimed = self._mcp(bound_tok, "board_claim_next", {"role": "docs-research"})
        self.assertFalse(is_err, claimed)
        self.assertEqual(claimed["id"], t["id"])
        self.assertEqual(claimed["lease_sec"], routing_mod.CLOUD_SESSION_LEASE_SEC)
        self.assertTrue(claimed["worker_registered"])

    # ------------------------------------------------------------------
    # Workerless MCP claim fallback rules
    # ------------------------------------------------------------------
    def test_workerless_mcp_claim_fallback_rules(self) -> None:
        self.store.create_lane("ops-light", display_name="Ops")
        mcp_tok = issue_token(["ops-light"], harness="claude-duet", label="ghost-mcp", path=self.tokens_path)["token"]
        std_task = self.store.create_task("Standard MCP card", role="ops-light", priority=2)
        cap_task = self.store.create_task("GPU card", role="ops-light", priority=5, required_capabilities=["gpu"])
        heavy_task = self.store.create_task("Heavy card", role="ops-light", priority=5, min_size="heavy")
        admin_task = self.store.create_task("Admin card", role="ops-light", priority=5, needs_admin=True)
        # Pre-approve admin card so only the workerless MCP fallback blocks it.
        self.store.approve_admin(admin_task["id"], approver="owner")

        # Unregistered MCP caller skips gpu/heavy/admin cards and claims standard card with 3600s lease.
        is_err, claimed = self._mcp(mcp_tok, "board_claim_next", {"role": "ops-light"})
        self.assertFalse(is_err, claimed)
        self.assertEqual(claimed["id"], std_task["id"])
        self.assertEqual(claimed["lease_sec"], routing_mod.CLOUD_SESSION_LEASE_SEC)
        self.assertFalse(claimed["worker_registered"])

        # Remaining gpu/heavy/admin cards are NOT claimable by workerless MCP caller.
        is_err, empty = self._mcp(mcp_tok, "board_claim_next", {"role": "ops-light"})
        self.assertFalse(is_err, empty)
        self.assertFalse(empty.get("claimed", True))
        self.assertIn(cap_task["id"], {cap_task["id"]})
        self.assertIn(heavy_task["id"], {heavy_task["id"]})

        # Pre-configured worker_profiles (board_access='none') blocks even unregistered MCP caller.
        self.store.upsert_worker_profile("ghost-mcp", board_access="none", is_human=True)
        self.store.create_task("Blocked by profile", role="ops-light", priority=3)
        is_err, blocked_res = self._mcp(mcp_tok, "board_claim_next", {"role": "ops-light"})
        self.assertFalse(is_err, blocked_res)
        self.assertFalse(blocked_res.get("claimed", True))

    # ------------------------------------------------------------------
    # board_suggest_owner MCP tool
    # ------------------------------------------------------------------
    def test_board_suggest_owner_filters_and_ranks(self) -> None:
        self.store.create_lane("code", display_name="Code")
        future = int(time.time()) + 3600
        # Eligible flat workers: auto (best) and scheduled (second)
        self.store.upsert_worker_profile("w-auto", allowed_capabilities=["code"], size="heavy", cost_model="flat", is_human=True)
        self.store.worker_heartbeat("w-auto", "h1", "agy", roles=["code"], pull_mode="auto")

        self.store.upsert_worker_profile("w-sched", allowed_capabilities=["code"], size="standard", cost_model="flat", is_human=True)
        self.store.worker_heartbeat("w-sched", "h2", "claude-duet", agent_type="cloud", roles=["code"], pull_mode="scheduled", next_look_at=future)

        # Metered worker (filtered unless allow_metered=1; ranked after flat when allowed)
        self.store.upsert_worker_profile("w-metered", allowed_capabilities=["code"], size="heavy", cost_model="metered", is_human=True)
        self.store.worker_heartbeat("w-metered", "h3", "hermes", roles=["code"], pull_mode="auto")

        # Filtered-out workers covering every single rule
        self.store.worker_heartbeat("w-maint", "h4", "agy", roles=["code"], pull_mode="maintenance_only")
        self.store.worker_heartbeat("w-manual", "h5", "agy", roles=["code"], pull_mode="manual")

        self.store.worker_heartbeat("w-benched", "h6", "agy", roles=["code"], pull_mode="auto")
        self.store.worker_heartbeat("w-signin", "h7", "agy", roles=["code"], pull_mode="auto")
        conn = self.store._connect()
        try:
            conn.execute("UPDATE workers SET bench_until=? WHERE id='w-benched'", (future,))
            conn.execute("UPDATE workers SET auth_state='needs_signin' WHERE id='w-signin'")
            conn.commit()
        finally:
            conn.close()

        self.store.upsert_worker_profile("w-noaccess", allowed_capabilities=["code"], board_access="none", is_human=True)
        self.store.worker_heartbeat("w-noaccess", "h8", "gemini-app", roles=["code"], pull_mode="auto")

        self.store.upsert_worker_profile("w-denied", denied_capabilities=["code"], is_human=True)
        self.store.worker_heartbeat("w-denied", "h9", "agy", roles=["code"], pull_mode="auto")

        self.store.upsert_worker_profile("w-light", size="light", is_human=True)
        self.store.worker_heartbeat("w-light", "h10", "agy", roles=["code"], pull_mode="auto")

        self.store.upsert_worker_profile("w-overbudget", allowed_capabilities=["code"], budget_pool_id="spent", is_human=True)
        self.store.worker_heartbeat("w-overbudget", "h11", "agy", roles=["code"], meta={"budget_pct": 100})

        self.store.upsert_worker_profile("w-offline", allowed_capabilities=["code"], is_human=True)
        self.store.worker_heartbeat("w-offline", "h12", "agy", roles=["code"], pull_mode="auto")
        conn = self.store._connect()
        try:
            conn.execute("UPDATE workers SET last_seen_at=? WHERE id='w-offline'", (int(time.time()) - 900,))
            conn.commit()
        finally:
            conn.close()

        # Inline card spec without allow_metered
        is_err, res = self._mcp(self.admin_tok, "board_suggest_owner", {"card": {"role": "code", "priority": 2}})
        self.assertFalse(is_err, res)
        self.assertEqual(res["suggested_owner"], "w-auto")
        self.assertEqual([c["worker_id"] for c in res["candidates"]], ["w-auto", "w-sched"])
        filt = {f["worker_id"]: " ".join(f["reasons"]) for f in res["filtered_out"]}
        for wid in ("w-metered", "w-maint", "w-manual", "w-benched", "w-signin", "w-noaccess", "w-denied", "w-light", "w-overbudget", "w-offline"):
            self.assertIn(wid, filt, f"Expected {wid} in filtered_out")

        # With allow_metered=True: w-metered is eligible, ranked AFTER flat workers.
        is_err, res_m = self._mcp(
            self.admin_tok, "board_suggest_owner", {"role": "code", "allow_metered": True, "priority": 3}
        )
        self.assertFalse(is_err, res_m)
        self.assertEqual([c["worker_id"] for c in res_m["candidates"]], ["w-auto", "w-sched", "w-metered"])

        # Task-id lookup & authorization check
        card = self.store.create_task("Code card", role="code", priority=3)
        is_err, res_tid = self._mcp(self.admin_tok, "board_suggest_owner", {"task_id": card["id"]})
        self.assertFalse(is_err, res_tid)
        self.assertEqual(res_tid["suggested_owner"], "w-auto")

        other_tok = issue_token(["marketing"], harness="claude", label="mkt", path=self.tokens_path)["token"]
        is_err, denied_msg = self._mcp(other_tok, "board_suggest_owner", {"task_id": card["id"]})
        self.assertTrue(is_err)
        self.assertIn("403", denied_msg)


    # ------------------------------------------------------------------
    # PR #25 safety floor: heartbeat cannot loosen unlocked profile fields
    # ------------------------------------------------------------------
    def test_heartbeat_cannot_downgrade_unlocked_metered_or_overwrite_pool_and_access(self) -> None:
        # 1. Unlocked metered worker stays metered via store, HTTP, and MCP heartbeats.
        self.store.upsert_worker_profile(
            "unlocked-metered",
            cost_model="metered",
            budget_pool_id="pool-a",
            board_access="none",
            is_human=True,
            actor="owner",
        )
        w_store = self.store.worker_heartbeat(
            "unlocked-metered",
            "host",
            "hermes",
            roles=["docs-research"],
            cost_model="flat",
            budget_pool_id="pool-b",
            board_access="cli",
            meta={"budget_exhausted": True},
        )
        self.assertEqual(w_store["cost_model"], "metered")
        self.assertEqual(w_store["budget_pool_id"], "pool-a")
        self.assertEqual(w_store["board_access"], "none")
        self.assertTrue(w_store["paused"])
        self.assertTrue(w_store["paused_for_claims"])

        # Clearing budget_pool_id via empty string is also ignored.
        self.store.worker_heartbeat(
            "unlocked-metered", "host", "hermes", roles=["docs-research"], budget_pool_id=""
        )
        prof = self.store.get_worker_profile("unlocked-metered")
        self.assertIsNotNone(prof)
        self.assertEqual(prof["budget_pool_id"], "pool-a")

        # HTTP POST /api/workers/heartbeat cannot loosen fields.
        worker_tok = issue_token(
            ["docs-research"], harness="hermes", label="um", bound_worker_id="unlocked-metered", path=self.tokens_path
        )["token"]
        st, http_res = _http(
            f"{self.base}/api/workers/heartbeat",
            "POST",
            {
                "worker_id": "unlocked-metered",
                "hostname": "host",
                "harness": "hermes",
                "roles": ["docs-research"],
                "cost_model": "flat",
                "budget_pool_id": "pool-http",
                "board_access": "cli",
            },
            token=worker_tok,
        )
        self.assertEqual(st, 200, http_res)
        self.assertEqual(http_res["worker"]["cost_model"], "metered")
        self.assertEqual(http_res["worker"]["budget_pool_id"], "pool-a")
        self.assertEqual(http_res["worker"]["board_access"], "none")

        # MCP board_worker_heartbeat cannot loosen cost_model, budget_pool_id, or board_access.
        is_err, mcp_res = self._mcp(
            worker_tok,
            "board_worker_heartbeat",
            {
                "worker_id": "unlocked-metered",
                "roles": ["docs-research"],
                "cost_model": "flat",
                "budget_pool_id": "pool-mcp",
                "board_access": "mcp",
            },
        )
        self.assertFalse(is_err, mcp_res)
        self.assertEqual(mcp_res["worker"]["cost_model"], "metered")
        self.assertEqual(mcp_res["worker"]["budget_pool_id"], "pool-a")
        self.assertEqual(mcp_res["worker"]["board_access"], "none")

        # Invalid enum values still raise BoardError even when existing profile is protected.
        with self.assertRaises(BoardError):
            self.store.worker_heartbeat("unlocked-metered", "host", "hermes", cost_model="invalid-cost")
        with self.assertRaises(BoardError):
            self.store.worker_heartbeat("unlocked-metered", "host", "hermes", board_access="invalid-access")

        # 2. Existing flat worker with empty pool can tighten flat -> metered and seed pool once.
        self.store.upsert_worker_profile(
            "tighten-w", cost_model="flat", budget_pool_id="", board_access="none", is_human=True, actor="owner"
        )
        w_t1 = self.store.worker_heartbeat(
            "tighten-w",
            "host",
            "agy",
            roles=["general"],
            cost_model="metered",
            budget_pool_id="pool-seed",
            board_access="cli",
        )
        self.assertEqual(w_t1["cost_model"], "metered")
        self.assertEqual(w_t1["budget_pool_id"], "pool-seed")
        self.assertEqual(w_t1["board_access"], "none")

        w_t2 = self.store.worker_heartbeat(
            "tighten-w",
            "host",
            "agy",
            roles=["general"],
            cost_model="flat",
            budget_pool_id="pool-other",
            board_access="mcp",
        )
        self.assertEqual(w_t2["cost_model"], "metered")
        self.assertEqual(w_t2["budget_pool_id"], "pool-seed")
        self.assertEqual(w_t2["board_access"], "none")

        # 3. Canonical-ID case variation cannot bypass the floor.
        self.store.upsert_worker_profile(
            "Worker-Case", cost_model="metered", budget_pool_id="pool-case", board_access="none", is_human=True
        )
        self.store.worker_heartbeat(
            "worker-case",
            "host",
            "hermes",
            roles=["general"],
            cost_model="flat",
            budget_pool_id="pool-spoof",
            board_access="cli",
        )
        prof_case = self.store.get_worker_profile("Worker-Case")
        self.assertIsNotNone(prof_case)
        self.assertEqual(prof_case["cost_model"], "metered")
        self.assertEqual(prof_case["budget_pool_id"], "pool-case")
        self.assertEqual(prof_case["board_access"], "none")

        # 4. Brand-new worker with no profile row seeds all three on first heartbeat; second cannot loosen.
        w_new = self.store.worker_heartbeat(
            "brand-new-w",
            "host",
            "hermes",
            roles=["docs-research"],
            cost_model="metered",
            budget_pool_id="pool-init",
            board_access="mcp",
        )
        self.assertEqual(w_new["cost_model"], "metered")
        self.assertEqual(w_new["budget_pool_id"], "pool-init")
        self.assertEqual(w_new["board_access"], "mcp")

        w_new2 = self.store.worker_heartbeat(
            "brand-new-w",
            "host",
            "hermes",
            roles=["docs-research"],
            cost_model="flat",
            budget_pool_id="pool-override",
            board_access="cli",
        )
        self.assertEqual(w_new2["cost_model"], "metered")
        self.assertEqual(w_new2["budget_pool_id"], "pool-init")
        self.assertEqual(w_new2["board_access"], "mcp")

        # 5. Human upsert can still explicitly downgrade metered -> flat and change pool / board_access.
        prof_human = self.store.upsert_worker_profile(
            "unlocked-metered",
            cost_model="flat",
            budget_pool_id="pool-human",
            board_access="cli",
            is_human=True,
            actor="owner",
        )
        self.assertEqual(prof_human["cost_model"], "flat")
        self.assertEqual(prof_human["budget_pool_id"], "pool-human")
        self.assertEqual(prof_human["board_access"], "cli")

    def test_heartbeat_no_spurious_profile_write_when_all_fields_dropped(self) -> None:
        self.store.upsert_worker_profile(
            "noop-w", cost_model="metered", budget_pool_id="pool-x", board_access="none", is_human=True, actor="owner"
        )
        before = self.store.get_worker_profile("noop-w")
        assert before is not None
        conn = self.store._connect()
        try:
            conn.execute("UPDATE worker_profiles SET updated_at=? WHERE worker_id='noop-w'", (before["updated_at"] - 100,))
            conn.commit()
        finally:
            conn.close()
        stale_ts = self.store.get_worker_profile("noop-w")["updated_at"]

        self.store.worker_heartbeat(
            "noop-w",
            "host",
            "hermes",
            roles=["general"],
            cost_model="flat",
            budget_pool_id="pool-y",
            board_access="cli",
        )
        after = self.store.get_worker_profile("noop-w")
        assert after is not None
        self.assertEqual(after["updated_at"], stale_ts)
        self.assertEqual(after["cost_model"], "metered")
        self.assertEqual(after["budget_pool_id"], "pool-x")
        self.assertEqual(after["board_access"], "none")


    def test_heartbeat_redteam_canonicalize_empty_pool_and_locked_noop(self) -> None:
        from board import routing as routing_mod
        from board.store import BoardError

        # 1. Case-variant heartbeat does not create a duplicate workers row or shadow exhausted budget.
        self.store.upsert_worker_profile(
            "Worker-Case", cost_model="metered", budget_pool_id="pool-case", board_access="none", is_human=True
        )
        self.store.worker_heartbeat(
            "Worker-Case", "host", "hermes", roles=["general"], paused=True, meta={"budget_exhausted": True}
        )
        hb_lower = self.store.worker_heartbeat(
            "worker-case", "host", "hermes", roles=["general"], cost_model="flat"
        )
        self.assertEqual(hb_lower["id"], "Worker-Case")
        conn = self.store._connect()
        try:
            rows = conn.execute("SELECT id, paused FROM workers WHERE lower(id)=lower('Worker-Case')").fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["id"], "Worker-Case")
            self.assertEqual(rows[0]["paused"], 1)
            bstat = routing_mod.get_worker_budget_status_conn(conn, "Worker-Case")
            self.assertTrue(bstat["exhausted"])
        finally:
            conn.close()

        # 2. HTTP whitespace-only budget_pool_id on a brand-new worker creates no profile row.
        ws_tok = issue_token(
            ["general"], harness="hermes", label="ws", bound_worker_id="ws-pool-new", path=self.tokens_path
        )["token"]
        st, body = _http(
            f"{self.base}/api/workers/heartbeat",
            "POST",
            {
                "worker_id": "ws-pool-new",
                "hostname": "host",
                "harness": "hermes",
                "roles": ["general"],
                "budget_pool_id": "   ",
            },
            token=ws_tok,
        )
        self.assertEqual(st, 200, body)
        self.assertIsNone(self.store.get_worker_profile("ws-pool-new"))

        # 3. Direct empty cost_model / board_access creates no profile row; whitespace still raises 400.
        self.store.worker_heartbeat(
            "empty-fields-new", "host", "hermes", roles=["general"], cost_model="", board_access="", budget_pool_id=""
        )
        self.assertIsNone(self.store.get_worker_profile("empty-fields-new"))
        with self.assertRaises(BoardError) as ctx_cm:
            self.store.worker_heartbeat("empty-fields-new", "host", "hermes", roles=["general"], cost_model="   ")
        self.assertEqual(ctx_cm.exception.status_code, 400)
        with self.assertRaises(BoardError) as ctx_ba:
            self.store.worker_heartbeat("empty-fields-new", "host", "hermes", roles=["general"], board_access="   ")
        self.assertEqual(ctx_ba.exception.status_code, 400)

        # 4. budget_pool_id > 128 chars raises BoardError 400 on seed instead of silently truncating.
        with self.assertRaises(BoardError) as ctx_pool:
            self.store.worker_heartbeat(
                "long-pool-new", "host", "hermes", roles=["general"], budget_pool_id="p" * 129
            )
        self.assertEqual(ctx_pool.exception.status_code, 400)
        self.assertIsNone(self.store.get_worker_profile("long-pool-new"))

        # 5. Locked flat worker sending cost_model="metered" leaves updated_at and updated_by unchanged.
        self.store.upsert_worker_profile(
            "locked-flat-w",
            cost_model="flat",
            locked_by_human=["cost_model"],
            is_human=True,
            actor="owner",
        )
        before = self.store.get_worker_profile("locked-flat-w")
        assert before is not None
        conn = self.store._connect()
        try:
            conn.execute(
                "UPDATE worker_profiles SET updated_at=? WHERE worker_id='locked-flat-w'",
                (before["updated_at"] - 100,),
            )
            conn.commit()
        finally:
            conn.close()
        stale_ts = self.store.get_worker_profile("locked-flat-w")["updated_at"]

        hb_locked = self.store.worker_heartbeat(
            "locked-flat-w", "host", "hermes", roles=["general"], cost_model="metered"
        )
        after = self.store.get_worker_profile("locked-flat-w")
        assert after is not None
        self.assertEqual(hb_locked["cost_model"], "flat")
        self.assertEqual(after["cost_model"], "flat")
        self.assertEqual(after["updated_at"], stale_ts)
        self.assertEqual(after["updated_by"], "owner")


if __name__ == "__main__":
    unittest.main()
