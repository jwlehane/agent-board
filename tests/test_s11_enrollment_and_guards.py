"""Tests for Phase 1.2: S11 enrollment hardening, bound_worker_id, OAuth hardening & mutation guards."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.auth_guards import harness_brand  # noqa: E402
from board.mcp import handle_mcp_jsonrpc  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardError, BoardStore  # noqa: E402
from board.tokens import (  # noqa: E402
    assert_bound_worker_id,
    get_bound_worker_id,
    get_token_by_prefix,
    issue_token,
    list_tokens,
    resolve_token,
    update_token,
)


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _http(
    base: str,
    method: str,
    path: str,
    body=None,
    *,
    token: str = "",
    ctype: str = "application/json",
    allow_redirect: bool = True,
):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        headers["Content-Type"] = ctype
        data = (
            urlencode(body).encode("utf-8")
            if ctype == "application/x-www-form-urlencoded"
            else json.dumps(body).encode("utf-8")
        )
    req = Request(base + path, data=data, headers=headers, method=method)
    opener = urlopen if allow_redirect else build_opener(_NoRedirect).open
    try:
        with opener(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            if "json" in (resp.headers.get("Content-Type") or ""):
                return resp.status, json.loads(raw or "{}")
            return resp.status, {"raw": raw, "location": resp.headers.get("Location", "")}
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw": raw, "location": exc.headers.get("Location", "")}
        return exc.code, payload


class TestS11EnrollmentAndGuards(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)
        for lane in ("backend", "ops", "review"):
            self.store.create_lane(lane, display_name=lane.title())
        self.admin_tok = issue_token(["*"], harness="cli", label="admin-agent", admin=True, path=self.tokens_path)["token"]
        self.human_tok = issue_token(
            ["*"], harness="web-ui", label="owner-human", admin=True, human=True, path=self.tokens_path
        )["token"]
        self.srv = AgentBoardServer(
            ("127.0.0.1", 0), self.store, self.tokens_path, local_admin=False, scheduler_interval_sec=0
        )
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def test_s11_enrollment_refuses_wildcard_disallowed_lanes_and_duplicates(self) -> None:
        # Wildcard '*' refused in knock and join-code creation (roles and fallbacks)
        for bad_roles, bad_fb in ((["*"], []), (["general"], ["*"]), (["unknown-lane"], []), (["general"], ["nope"])):
            st, _ = _http(
                self.base, "POST", "/api/workers/enroll",
                {"worker_id": "bad-w", "roles": bad_roles, "fallbacks": bad_fb, "harness": "agy"},
            )
            self.assertEqual(st, 400, (bad_roles, bad_fb))
            st_jc, _ = _http(
                self.base, "POST", "/api/workers/join-codes",
                {"roles": bad_roles, "fallbacks": bad_fb, "harness": "agy"}, token=self.admin_tok,
            )
            self.assertEqual(st_jc, 400, (bad_roles, bad_fb))

        # Pending request cannot be approved with '*' or disallowed lane
        st_k, knock = _http(self.base, "POST", "/api/workers/enroll", {"worker_id": "new-box", "roles": ["backend"], "harness": "agy"})
        self.assertEqual(st_k, 201)
        rid = knock["request_id"]
        for bad_payload in ({"roles": ["*"]}, {"fallbacks": ["*"]}, {"roles": ["secret-lane"]}):
            st_a, _ = _http(self.base, "POST", f"/api/workers/pending/{rid}/approve", bad_payload, token=self.admin_tok)
            self.assertEqual(st_a, 400, bad_payload)

        # Explicit AGENT_BOARD_ENROLL_ALLOWED_LANES narrows beyond defined board lanes
        with patch.dict(os.environ, {"AGENT_BOARD_ENROLL_ALLOWED_LANES": "general,backend"}):
            st_dis, _ = _http(self.base, "POST", "/api/workers/enroll", {"worker_id": "ops-try", "roles": ["ops"]})
            self.assertEqual(st_dis, 400)
            st_ok, _ = _http(self.base, "POST", "/api/workers/enroll", {"worker_id": "be-try", "roles": ["backend"]})
            self.assertEqual(st_ok, 201)

        # Existing worker_id refused (case-insensitive) on knock, approve, and generic join code
        self.store.worker_heartbeat("Existing-Box", "host-1", "claude", roles=["backend"])
        st_dup, _ = _http(self.base, "POST", "/api/workers/enroll", {"worker_id": "existing-box", "roles": ["backend"]})
        self.assertEqual(st_dup, 409)

        # Generic join code cannot hijack existing-box, and valid code stays reusable after 409 rejection
        st_jc, jc = _http(
            self.base, "POST", "/api/workers/join-codes",
            {"roles": ["backend"], "harness": "agy"}, token=self.admin_tok,
        )
        self.assertEqual(st_jc, 201)
        st_hj, _ = _http(
            self.base, "POST", "/api/workers/enroll",
            {"worker_id": "EXISTING-BOX", "join_code": jc["code"]},
        )
        self.assertEqual(st_hj, 409)

        # Valid generic join code redeems for a brand-new worker, binds worker_id, records brand, starts paused
        st_ok_jc, red = _http(
            self.base, "POST", "/api/workers/enroll",
            {"worker_id": "fresh-jc-box", "harness": "claude", "join_code": jc["code"]},
        )
        self.assertEqual(st_ok_jc, 200, red)
        self.assertEqual(red["bound_worker_id"], "fresh-jc-box")
        self.assertEqual(red["harness"], "agy")
        self.assertEqual(red["brand"], "google")
        self.assertTrue(red["paused"])
        self.assertTrue(red["paused_for_claims"])
        self.assertTrue(self.store.get_worker("fresh-jc-box")["paused_for_claims"])

        # Explicit existing-worker rejoin works for that worker only, rejects another existing worker
        st_rj, rj = _http(
            self.base, "POST", "/api/workers/Existing-Box/join-code",
            {"roles": ["backend"], "harness": "claude", "replace_tokens": True}, token=self.admin_tok,
        )
        self.assertEqual(st_rj, 201, rj)
        st_rj_bad, _ = _http(
            self.base, "POST", "/api/workers/enroll",
            {"worker_id": "fresh-jc-box", "join_code": rj["code"]},
        )
        self.assertEqual(st_rj_bad, 409)
        st_rj_ok, rj_res = _http(
            self.base, "POST", "/api/workers/enroll",
            {"worker_id": "Existing-Box", "join_code": rj["code"]},
        )
        self.assertEqual(st_rj_ok, 200, rj_res)
        self.assertEqual(rj_res["bound_worker_id"], "Existing-Box")
        self.assertEqual(rj_res["brand"], "anthropic")
        self.assertFalse(rj_res["paused"])

    def test_s11_brand_server_side_not_self_asserted_and_paused_blocks_claim(self) -> None:
        # Enroll worker with harness=agy -> server records brand='google' and starts paused
        st_k, k = _http(
            self.base, "POST", "/api/workers/enroll",
            {"worker_id": "agy-box", "roles": ["backend"], "harness": "agy"},
        )
        self.assertEqual(st_k, 201)
        st_a, app = _http(
            self.base, "POST", f"/api/workers/pending/{k['request_id']}/approve",
            {"roles": ["backend"], "harness": "agy"}, token=self.admin_tok,
        )
        self.assertEqual(st_a, 200, app)
        self.assertEqual(app["brand"], "google")
        self.assertTrue(app["paused"])
        self.assertTrue(app["paused_for_claims"])
        st_p, pol = _http(
            self.base, "POST", f"/api/workers/enroll/{k['request_id']}/poll", {"claim_secret": k["claim_secret"]}
        )
        self.assertEqual(st_p, 200)
        tok = pol["token"]
        self.assertEqual(pol["brand"], "google")
        self.assertEqual(pol["bound_worker_id"], "agy-box")
        self.assertTrue(pol["paused"])

        st_me, me = _http(self.base, "GET", "/api/me", token=tok)
        self.assertEqual(st_me, 200)
        self.assertEqual(me["identity"]["harness"], "agy")
        self.assertEqual(me["identity"]["brand"], "google")
        self.assertEqual(me["identity"]["bound_worker_id"], "agy-box")
        self.assertEqual(harness_brand("claude-duet"), "anthropic")
        self.assertEqual(harness_brand("codex"), "openai")

        # Claiming returns None while paused_for_claims=True
        t = self.store.create_task("Brand test", role="backend", tier="pair", reviewer_type="different-type")
        st_c0, c0 = _http(self.base, "POST", "/api/tasks/next", {"roles": ["backend"], "harness": "claude"}, token=tok)
        self.assertEqual(st_c0, 200)
        self.assertIsNone(c0["task"])

        # Unpause -> claim with spoofed harness='claude' STILL records server-side 'agy'
        _http(self.base, "POST", "/api/workers/agy-box/config", {"paused": False}, token=self.admin_tok)
        st_hb, hb = _http(
            self.base, "POST", "/api/workers/heartbeat",
            {"worker_id": "agy-box", "harness": "claude", "roles": ["backend"]}, token=tok,
        )
        self.assertEqual(st_hb, 200)
        self.assertEqual(hb["worker"]["harness"], "agy")

        st_c1, c1 = _http(
            self.base, "POST", "/api/tasks/next",
            {"roles": ["backend"], "harness": "claude", "worker_id": "agy-box"}, token=tok,
        )
        self.assertEqual(st_c1, 200)
        self.assertEqual(c1["task"]["id"], t["id"])
        self.assertEqual(c1["task"]["harness"], "agy")
        run_id = c1["task"]["run_id"]

        st_ho, _ = _http(
            self.base, "POST", f"/api/tasks/{t['id']}/handoff",
            {"run_id": run_id, "harness": "claude", "observation": "ok", "conclusion": "ready"}, token=tok,
        )
        self.assertEqual(st_ho, 200)
        self.assertEqual(self.store.get_task_detail(t["id"])["task"]["builder_harness"], "agy")

        # A second Google token cannot spoof harness='claude' to review a 'different-type' card built by agy
        agy2 = issue_token(["backend"], harness="agy", label="agy-box-2", bound_worker_id="agy-box-2", path=self.tokens_path)["token"]
        st_r2, r2 = _http(
            self.base, "POST", "/api/tasks/next",
            {"roles": ["backend"], "harness": "claude", "worker_id": "agy-box-2", "reviews": True}, token=agy2,
        )
        self.assertEqual(st_r2, 200)
        self.assertIsNone(r2["task"])

    def test_bound_worker_id_exposed_and_enforced_403(self) -> None:
        st_iss, iss = _http(
            self.base, "POST", "/api/tokens",
            {"roles": ["backend"], "harness": "claude", "label": "lbl-a", "bound_worker_id": "worker-a"},
            token=self.admin_tok,
        )
        self.assertEqual(st_iss, 201, iss)
        tok_a = iss["token"]
        pref_a = iss["record"]["prefix"]
        self.assertEqual(iss["record"]["bound_worker_id"], "worker-a")
        self.assertEqual(iss["record"]["brand"], "anthropic")

        ident_a = resolve_token(tok_a, self.tokens_path)
        self.assertEqual(get_bound_worker_id(ident_a), "worker-a")
        self.assertEqual(get_token_by_prefix(pref_a, self.tokens_path)["bound_worker_id"], "worker-a")
        self.assertEqual(assert_bound_worker_id(ident_a, None), "worker-a")
        self.assertEqual(assert_bound_worker_id(ident_a, "WORKER-A"), "worker-a")
        with self.assertRaises(BoardError) as ctx:
            assert_bound_worker_id(ident_a, "worker-b")
        self.assertEqual(ctx.exception.status_code, 403)

        # Admin PATCH updates bound_worker_id and list_tokens exposes it
        tok_b_iss = _http(
            self.base, "POST", "/api/tokens",
            {"roles": ["backend"], "harness": "agy", "label": "lbl-b"},
            token=self.admin_tok,
        )[1]
        pref_b = tok_b_iss["record"]["prefix"]
        tok_b = tok_b_iss["token"]
        st_pt, pt = _http(self.base, "PATCH", f"/api/tokens/{pref_b}", {"bound_worker_id": "worker-b"}, token=self.admin_tok)
        self.assertEqual(st_pt, 200)
        self.assertEqual(pt["token"]["bound_worker_id"], "worker-b")
        by_pref = {t["prefix"]: t for t in list_tokens(self.tokens_path)}
        self.assertEqual(by_pref[pref_a]["bound_worker_id"], "worker-a")
        self.assertEqual(by_pref[pref_b]["bound_worker_id"], "worker-b")

        # Mismatched worker_id returns 403 on claim, heartbeat, create, PATCH, and MCP
        self.assertEqual(_http(self.base, "POST", "/api/tasks/next", {"roles": ["backend"], "worker_id": "worker-b"}, token=tok_a)[0], 403)
        self.assertEqual(_http(self.base, "POST", "/api/workers/heartbeat", {"worker_id": "worker-b"}, token=tok_a)[0], 403)
        self.assertEqual(_http(self.base, "POST", "/api/tasks", {"title": "Spoof", "role": "backend", "worker_id": "worker-b"}, token=tok_a)[0], 403)

        t = self.store.create_task("Bound task", role="backend")
        self.assertEqual(_http(self.base, "PATCH", f"/api/tasks/{t['id']}", {"worker_id": "worker-b", "priority": 2}, token=tok_a)[0], 403)

        # Matching / omitted worker_id works
        st_cl, cl = _http(self.base, "POST", "/api/tasks/next", {"roles": ["backend"]}, token=tok_a)
        self.assertEqual(st_cl, 200)
        self.assertEqual(cl["task"]["worker_id"], "worker-a")
        run_id = cl["task"]["run_id"]

        # worker-b's bound token cannot mutate worker-a's claimed card
        for verb, payload in (
            ("heartbeat", {"run_id": run_id}),
            ("complete", {"run_id": run_id, "evidence": "steal"}),
            ("block", {"run_id": run_id, "reason": "steal"}),
            ("handoff", {"run_id": run_id, "observation": "x", "conclusion": "y"}),
            ("dead-end", {"approach": "x", "why_failed": "y"}),
        ):
            st_m, _ = _http(self.base, "POST", f"/api/tasks/{t['id']}/{verb}", payload, token=tok_b)
            self.assertEqual(st_m, 403, verb)

        # MCP binding enforcement
        ident_b = resolve_token(tok_b, self.tokens_path)
        rpc_spoof = handle_mcp_jsonrpc(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "board_claim_next", "arguments": {"role": "backend", "worker_id": "worker-a"}}},
            ident_b, self.store,
        )
        self.assertTrue(rpc_spoof["result"]["isError"])
        self.assertIn("403", rpc_spoof["result"]["content"][0]["text"])
        rpc_mut = handle_mcp_jsonrpc(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "board_complete", "arguments": {"task_id": t["id"], "evidence": "steal"}}},
            ident_b, self.store,
        )
        self.assertTrue(rpc_mut["result"]["isError"])
        self.assertIn("403", rpc_mut["result"]["content"][0]["text"])

        # Advisor tokens cannot carry bound_worker_id
        with self.assertRaises(ValueError):
            issue_token([], advisor=True, bound_worker_id="adv-w", path=self.tokens_path)
        adv = issue_token([], advisor=True, path=self.tokens_path)
        with self.assertRaises(ValueError):
            update_token(adv["record"]["prefix"], bound_worker_id="adv-w", path=self.tokens_path)

    def test_oauth_redirect_allowlist_and_admin_refusal(self) -> None:
        # Allowed hosts succeed
        for uri in ("https://claude.ai/api/mcp/auth_callback", "http://127.0.0.1:4123/cb", "http://localhost:8080/cb"):
            st, _ = _http(self.base, "POST", "/oauth/register", {"client_name": "ok", "redirect_uris": [uri]})
            self.assertEqual(st, 201, uri)

        # Unlisted hosts, spoofs, non-https remote, userinfo, and empty lists are rejected (400)
        for bad_uris in (
            [],
            ["https://evil.example/cb"],
            ["https://claude.ai.evil.example/cb"],
            ["http://claude.ai/api/mcp/auth_callback"],
            ["https://user:pass@claude.ai/cb"],
            ["https://claude.ai/cb#frag"],
        ):
            st, _ = _http(self.base, "POST", "/oauth/register", {"client_name": "bad", "redirect_uris": bad_uris})
            self.assertEqual(st, 400, bad_uris)

        # Custom env allowlist overrides default
        with patch.dict(os.environ, {"AGENT_BOARD_OAUTH_REDIRECT_HOSTS": "allowed.example,localhost"}):
            self.assertEqual(_http(self.base, "POST", "/oauth/register", {"redirect_uris": ["https://allowed.example/cb"]})[0], 201)
            self.assertEqual(_http(self.base, "POST", "/oauth/register", {"redirect_uris": ["https://claude.ai/cb"]})[0], 400)

        # Register client and test consent HTML + admin refusal (403) + scoped non-admin success (302)
        _, reg = _http(self.base, "POST", "/oauth/register", {"redirect_uris": ["https://claude.ai/api/mcp/auth_callback"]})
        cid = reg["client_id"]
        st_get, html_res = _http(
            self.base, "GET",
            f"/oauth/authorize?client_id={cid}&redirect_uri=https://claude.ai/api/mcp/auth_callback",
        )
        self.assertEqual(st_get, 200)
        self.assertIn("claude.ai", html_res["raw"])

        for adm_token in (self.admin_tok, self.human_tok):
            st_adm, adm_res = _http(
                self.base, "POST", "/oauth/authorize",
                {"client_id": cid, "redirect_uri": "https://claude.ai/api/mcp/auth_callback", "board_token": adm_token},
                ctype="application/x-www-form-urlencoded", allow_redirect=False,
            )
            self.assertEqual(st_adm, 403, adm_res)

        scoped = issue_token(["backend"], harness="claude-duet", label="duet", admin=False, path=self.tokens_path)["token"]
        st_ok, ok_res = _http(
            self.base, "POST", "/oauth/authorize",
            {"client_id": cid, "redirect_uri": "https://claude.ai/api/mcp/auth_callback", "board_token": scoped},
            ctype="application/x-www-form-urlencoded", allow_redirect=False,
        )
        self.assertEqual(st_ok, 302, ok_res)
        self.assertIn("code=abc_", ok_res.get("location", ""))

    def test_tier_downgrade_and_running_patch_guards(self) -> None:
        # Non-human downgrades refused with 403 (even for non-human admin and MCP)
        t_gate = self.store.create_task("Gate task", role="backend", tier="gate")
        for target_tier in ("pair", "notify", "silent"):
            st, _ = _http(self.base, "PATCH", f"/api/tasks/{t_gate['id']}", {"tier": target_tier}, token=self.admin_tok)
            self.assertEqual(st, 403, f"gate->{target_tier}")

        t_pair = self.store.create_task("Pair task", role="backend", tier="pair")
        for target_tier in ("notify", "silent"):
            st, _ = _http(self.base, "PATCH", f"/api/tasks/{t_pair['id']}", {"tier": target_tier}, token=self.admin_tok)
            self.assertEqual(st, 403, f"pair->{target_tier}")

        admin_ident = resolve_token(self.admin_tok, self.tokens_path)
        rpc_down = handle_mcp_jsonrpc(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "board_update", "arguments": {"task_id": t_gate["id"], "tier": "notify"}}},
            admin_ident, self.store,
        )
        self.assertTrue(rpc_down["result"]["isError"])
        self.assertIn("403", rpc_down["result"]["content"][0]["text"])

        # Upgrades by non-human succeed
        t_sil = self.store.create_task("Silent task", role="backend", tier="silent")
        for up_tier in ("notify", "pair", "gate"):
            st, res = _http(self.base, "PATCH", f"/api/tasks/{t_sil['id']}", {"tier": up_tier}, token=self.admin_tok)
            self.assertEqual(st, 200, up_tier)
            self.assertEqual(res["task"]["tier"], up_tier)

        # Human CAN downgrade gate -> pair -> notify -> silent
        for down_tier in ("pair", "notify", "silent"):
            st, res = _http(self.base, "PATCH", f"/api/tasks/{t_gate['id']}", {"tier": down_tier}, token=self.human_tok)
            self.assertEqual(st, 200, down_tier)
            self.assertEqual(res["task"]["tier"], down_tier)

        # PATCH while status='running' returns 409 for BOTH admin and human (and MCP)
        t_run = self.store.create_task("Run guard", role="backend", tier="notify", priority=5)
        claimed = self.store.claim_next(["backend"], "claude", "w-run")
        self.assertEqual(claimed["id"], t_run["id"])
        for tok in (self.admin_tok, self.human_tok):
            st, _ = _http(self.base, "PATCH", f"/api/tasks/{t_run['id']}", {"title": "Changed mid-run"}, token=tok)
            self.assertEqual(st, 409)
        rpc_run = handle_mcp_jsonrpc(
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "board_update", "arguments": {"task_id": t_run["id"], "priority": 4}}},
            admin_ident, self.store,
        )
        self.assertTrue(rpc_run["result"]["isError"])
        self.assertIn("409", rpc_run["result"]["content"][0]["text"])

        # Once blocked, PATCH succeeds again
        self.store.block_task(t_run["id"], author="w-run", kind="needs_input", reason="pause", run_id=claimed["run_id"])
        st_blk, _ = _http(self.base, "PATCH", f"/api/tasks/{t_run['id']}", {"title": "Changed while blocked"}, token=self.admin_tok)
        self.assertEqual(st_blk, 200)

    def test_phase12_lint_budget_ceilings(self) -> None:
        ceilings = {
            "board/tokens.py": 750,
            "board/server.py": 1500,
            "board/mcp.py": 960,
            "board/store.py": 1800,
            "board/migrations.py": 499,
            "board/auth_guards.py": 599,
        }
        for rel, cap in ceilings.items():
            cnt = len((REPO_DIR / rel).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(cnt, cap, f"{rel} has {cnt} lines (ceiling {cap})")


if __name__ == "__main__":
    unittest.main()
