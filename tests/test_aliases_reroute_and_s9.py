"""Tests for Phase 1.7: lane alias transforms, symmetric ?role= resolution, reroute_task & S9 hygiene."""

from __future__ import annotations

import json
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

from board import hygiene_and_reroute as hr_mod  # noqa: E402
from board.mcp import handle_mcp_jsonrpc  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardError, BoardStore  # noqa: E402
from board.tokens import issue_token, resolve_token  # noqa: E402

BOARD_CLI = str(REPO_DIR / "scripts" / "agent-board")


class TestS9HelpersUnit(unittest.TestCase):
    def test_strip_url_query_strings_preserves_fragments_and_punctuation(self) -> None:
        self.assertEqual(
            hr_mod.strip_url_query_strings("See https://example.com/path?token=abc&x=1."),
            "See https://example.com/path.",
        )
        self.assertEqual(
            hr_mod.strip_url_query_strings("Check [doc](https://example.com/a?sig=xyz#top), ok!"),
            "Check [doc](https://example.com/a#top), ok!",
        )
        self.assertEqual(
            hr_mod.strip_url_query_strings('Link "https://example.com/r?a=1&b=2" and https://example.com/clean'),
            'Link "https://example.com/r" and https://example.com/clean',
        )
        self.assertEqual(
            hr_mod.strip_url_query_strings("Bare query https://example.com/empty? done"),
            "Bare query https://example.com/empty done",
        )
        self.assertEqual(
            hr_mod.strip_url_query_strings("Trailing punct before frag https://example.com/x?a=1.#sec"),
            "Trailing punct before frag https://example.com/x#sec",
        )

    def test_sanitize_log_tail_caps_lines_chars_and_redacts_secrets(self) -> None:
        raw_lines = [f"line-{i:02d} " + ("x" * 90) for i in range(30)]
        raw_lines[-2] = "API_KEY=supersecret999 Bearer tok123 abt_secret12345678 sk-abc1234567890"
        raw_lines[-1] = "fetched https://example.com/cb?code=secretcode"
        tail = hr_mod.sanitize_log_tail("\n".join(raw_lines))
        self.assertLessEqual(len(tail.splitlines()), 20)
        self.assertLessEqual(len(tail), 1500)
        self.assertNotIn("line-00", tail)
        self.assertNotIn("supersecret999", tail)
        self.assertNotIn("tok123", tail)
        self.assertNotIn("abt_secret12345678", tail)
        self.assertNotIn("sk-abc1234567890", tail)
        self.assertNotIn("secretcode", tail)
        self.assertIn("https://example.com/cb", tail)
        self.assertIn("[REDACTED]", tail)

    def test_prepare_block_texts_keeps_block_reason_single_plain_sentence(self) -> None:
        reason, cmt, notes = hr_mod.prepare_block_texts(
            "transient",
            "Build failed at step 3.\nExtra detail https://example.com/x?tok=99",
            "trace-1 abt_secret12345678\ntrace-2 https://example.com/y?k=v",
        )
        self.assertNotIn("\n", reason)
        self.assertEqual(reason, "Build failed at step 3.")
        self.assertNotIn("trace-1", reason)
        self.assertNotIn("trace-1", cmt)
        self.assertIn("trace-1 [REDACTED]", notes)
        self.assertIn("https://example.com/y", notes)
        self.assertNotIn("k=v", notes)


class TestAliasesRerouteAndS9Integration(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)

        self.store.create_lane(
            "code",
            display_name="Code",
            aliases=["legacy-a", "legacy-b"],
            alias_transforms={"legacy-a": {"assigned_harness": "claude"}},
        )
        self.store.create_lane("docs-research", display_name="Docs", aliases=["docs-old"])
        self.store.create_lane("accounting", display_name="Accounting", aliases=["finance"])

        self.srv = AgentBoardServer(("127.0.0.1", 0), self.store, self.tokens_path, scheduler_interval_sec=0)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.srv.public_url = self.base
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

        self.admin_tok = issue_token(["*"], harness="admin", label="admin", admin=True, path=self.tokens_path)["token"]
        self.owner_tok = issue_token(["*"], harness="web-ui", label="owner", admin=True, human=True, path=self.tokens_path)["token"]
        self.advisor_tok = issue_token(["*"], harness="advisor", label="adv", advisor=True, path=self.tokens_path)["token"]
        self.legacy_tok = issue_token(["legacy-a"], harness="agy", label="w1", path=self.tokens_path)["token"]
        self.bound_w1_tok = issue_token(["code"], harness="agy", label="w1", bound_worker_id="w1", path=self.tokens_path)["token"]
        self.bound_w2_tok = issue_token(["code"], harness="claude", label="w2", bound_worker_id="w2", path=self.tokens_path)["token"]
        self.docs_tok = issue_token(["docs-research"], harness="muse", label="w3", path=self.tokens_path)["token"]

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self.thread.join(timeout=3)
        self._tmp.cleanup()

    def _req(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, token: str = "") -> Tuple[int, Any]:
        headers: Dict[str, str] = {"Authorization": f"Bearer {token}"} if token else {}
        data = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            data = json.dumps(body).encode("utf-8")
        try:
            with urlopen(Request(self.base + path, data=data, headers=headers, method=method), timeout=5) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {})
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"error": raw}

    def _mcp(self, token: str, tool: str, args: Optional[Dict[str, Any]] = None) -> Tuple[bool, Any]:
        ident = resolve_token(token, self.tokens_path, record_usage=False)
        assert ident is not None
        req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args or {}}}
        resp = handle_mcp_jsonrpc(req, ident, self.store)
        assert resp is not None
        res = resp["result"]
        txt = res["content"][0]["text"]
        return (True, txt) if res["isError"] else (False, json.loads(txt))

    def _cli(self, *args: str, use_http: bool = True, token: str = "") -> subprocess.CompletedProcess[str]:
        cmd = ["bash", BOARD_CLI, "--json"]
        if use_http:
            cmd.extend(["--url", self.base, "--token", token or self.admin_tok])
        else:
            cmd.extend(["--db", str(self.db_path)])
        cmd.extend(args)
        return subprocess.run(cmd, capture_output=True, text=True, check=False)

    def test_alias_transforms_crud_create_update_and_validation(self) -> None:
        # Create task via transformed alias -> canonical role + assigned_harness applied.
        st, created = self._req("POST", "/api/tasks", {"title": "Transform test", "role": "legacy-a"}, self.admin_tok)
        self.assertEqual(st, 201, created)
        self.assertEqual(created["task"]["role"], "code")
        self.assertEqual(created["task"]["assigned_harness"], "claude")

        # Explicit assigned_harness overrides alias transform.
        st2, explicit = self._req(
            "POST", "/api/tasks", {"title": "Override", "role": "legacy-a", "assigned_harness": "agy"}, self.admin_tok
        )
        self.assertEqual(st2, 201, explicit)
        self.assertEqual(explicit["task"]["assigned_harness"], "agy")

        # Un-transformed alias does not force assigned_harness.
        t_plain = self.store.create_task("Plain alias", role="legacy-b")
        self.assertEqual(t_plain["role"], "code")
        self.assertFalse(t_plain.get("assigned_harness"))

        # Update task role to transformed alias applies transform when unpinned.
        upd = self.store.update_task(t_plain["id"], role="legacy-a")
        self.assertEqual(upd["task"]["role"], "code")
        self.assertEqual(upd["task"]["assigned_harness"], "claude")

        # HTTP lane create/patch with shorthand, rich object, prune, conflict (409), invalid (400).
        st_l, lane_res = self._req(
            "POST",
            "/api/lanes",
            {
                "name": "ops-team",
                "aliases": [{"alias": "ops-legacy", "assigned_harness": "aider"}, "ops-old"],
                "alias_transforms": {"ops-shorthand": "codex"},
            },
            self.admin_tok,
        )
        self.assertEqual(st_l, 201, lane_res)
        self.assertEqual(
            lane_res["lane"]["alias_transforms"],
            {"ops-shorthand": {"assigned_harness": "codex"}, "ops-legacy": {"assigned_harness": "aider"}},
        )
        self.assertIn("ops-shorthand", lane_res["lane"]["aliases"])

        # Removing alias without passing alias_transforms prunes stale transform.
        st_p, patched = self._req("PATCH", "/api/lanes/ops-team", {"aliases": ["ops-legacy"]}, self.admin_tok)
        self.assertEqual(st_p, 200, patched)
        self.assertEqual(patched["lane"]["alias_transforms"], {"ops-legacy": {"assigned_harness": "aider"}})

        # Conflicting transform alias returns 409.
        st_c, _ = self._req("POST", "/api/lanes", {"name": "other", "alias_transforms": {"ops-legacy": "agy"}}, self.admin_tok)
        self.assertEqual(st_c, 409)

        # Self-transform and invalid key return 400.
        st_s, _ = self._req("PATCH", "/api/lanes/ops-team", {"alias_transforms": {"ops-team": "agy"}}, self.admin_tok)
        self.assertEqual(st_s, 400)
        st_k, _ = self._req("PATCH", "/api/lanes/ops-team", {"alias_transforms": {"bad": {"role": "x"}}}, self.admin_tok)
        self.assertEqual(st_k, 400)

        # MCP board_define_lane accepts alias_transforms.
        err, mcp_lane = self._mcp(
            self.admin_tok,
            "board_define_lane",
            {"name": "qa", "aliases": ["qa-old"], "alias_transforms": {"qa-old": {"assigned_harness": "grok"}}},
        )
        self.assertFalse(err, mcp_lane)
        self.assertEqual(mcp_lane["alias_transforms"], {"qa-old": {"assigned_harness": "grok"}})

        # CLI --alias-transform works.
        r_cli = self._cli("lane", "add", "data", "--aliases", "etl", "--alias-transform", "etl=opencode")
        self.assertEqual(r_cli.returncode, 0, r_cli.stderr)
        data_lane = json.loads(r_cli.stdout)
        self.assertEqual(data_lane["alias_transforms"], {"etl": {"assigned_harness": "opencode"}})

    def test_symmetric_role_query_resolution_and_alias_403(self) -> None:
        # Insert a raw legacy-role row to simulate a pre-existing card created before alias registration.
        conn = self.store._connect()
        try:
            conn.execute(
                "INSERT INTO tasks(id, title, body, status, role, tier, priority, created_by, created_at, updated_at, status_changed_at) "
                "VALUES ('t_legacyraw1', 'Pre-existing legacy card', '', 'ready', 'legacy-a', 'notify', 2, 'human', 1, 1, 1)"
            )
            conn.commit()
        finally:
            conn.close()
        canon = self.store.create_task("Canonical code card", role="code", priority=1)
        acct = self.store.create_task("Accounting card", role="accounting", priority=1)

        for qrole in ("code", "legacy-a", "legacy-b", "LEGACY-B"):
            st, body = self._req("GET", f"/api/tasks?role={qrole}", token=self.legacy_tok)
            self.assertEqual(st, 200, (qrole, body))
            ids = {t["id"] for t in body["tasks"]}
            self.assertIn("t_legacyraw1", ids, qrole)
            self.assertIn(canon["id"], ids, qrole)
            self.assertNotIn(acct["id"], ids, qrole)

        st_deny, _ = self._req("GET", "/api/tasks?role=accounting", token=self.legacy_tok)
        self.assertEqual(st_deny, 403)

        # Worker polling canonical 'code' claims the higher-priority pre-existing raw 'legacy-a' card.
        claimed = self.store.claim_next(["code"], harness="agy", worker_id="w-canon")
        self.assertIsNotNone(claimed)
        assert claimed is not None
        self.assertEqual(claimed["id"], "t_legacyraw1")

    def test_reroute_task_store_http_cli_mcp_cap_and_guards(self) -> None:
        w1_pref = resolve_token(self.bound_w1_tok, self.tokens_path, record_usage=False)["prefix"]
        w2_pref = resolve_token(self.bound_w2_tok, self.tokens_path, record_usage=False)["prefix"]
        t = self.store.create_task("Needs docs", role="code", priority=2, assigned_worker="w1")
        c1 = self.store.claim_next(["code"], harness="agy", worker_id="w1", principal=w1_pref)
        assert c1 is not None
        run1 = c1["run_id"]

        # Stale/missing/wrong-worker run_id errors.
        with self.assertRaises(BoardError) as ctx_m:
            self.store.reroute_task(t["id"], run_id=None, target_role="docs-research", reason="missing", worker_id="w1")
        self.assertEqual(ctx_m.exception.status_code, 400)
        with self.assertRaises(BoardError) as ctx_w:
            self.store.reroute_task(t["id"], run_id=run1, target_role="docs-research", reason="wrong", worker_id="w2")
        self.assertEqual(ctx_w.exception.status_code, 409)

        # Bound token for w2 cannot reroute w1's running task; advisor cannot reroute.
        st_b, _ = self._req("POST", f"/api/tasks/{t['id']}/reroute", {"run_id": run1, "target_role": "docs-research", "reason": "hijack"}, self.bound_w2_tok)
        self.assertEqual(st_b, 403)
        st_a, _ = self._req("POST", f"/api/tasks/{t['id']}/reroute", {"run_id": run1, "target_role": "docs-research", "reason": "adv"}, self.advisor_tok)
        self.assertEqual(st_a, 403)

        # 1st reroute via HTTP using active claimer's legacy-a token (cross-lane target docs-old).
        st1, r1 = self._req(
            "POST",
            f"/api/tasks/{t['id']}/reroute",
            {
                "run_id": run1,
                "target_role": "docs-old",
                "reason": "This is documentation work see https://example.com/r?tok=1",
                "observation": "Found spec draft at https://example.com/spec?sig=abc",
            },
            self.bound_w1_tok,
        )
        self.assertEqual(st1, 200, r1)
        self.assertEqual(r1["status"], "ready")
        self.assertEqual(r1["role"], "docs-research")
        self.assertEqual(r1["reroute_count"], 1)
        self.assertEqual(r1["excluded_workers"], ["w1"])
        self.assertFalse(r1["capped"])
        self.assertNotIn("sig=abc", r1["observation"])
        self.assertIn("https://example.com/spec", r1["observation"])

        # Excluded worker w1 cannot reclaim; stale run1 rejected.
        self.assertIsNone(self.store.claim_next(["docs-research"], harness="agy", worker_id="w1"))
        with self.assertRaises(BoardError) as ctx_s:
            self.store.reroute_task(t["id"], run_id=run1, target_role="code", reason="stale", worker_id="w1")
        self.assertEqual(ctx_s.exception.status_code, 409)

        det1 = self.store.get_task_detail(t["id"])
        self.assertEqual(det1["runs"][0]["outcome"], "rerouted")
        self.assertIn("https://example.com/spec", det1["runs"][0]["notes"])
        self.assertNotIn("sig=abc", det1["runs"][0]["notes"])
        self.assertIsNone(det1["task"]["assigned_worker"])

        # 2nd reroute via MCP board_reroute by w2.
        c2 = self.store.claim_next(["docs-research"], harness="claude", worker_id="w2", principal=w2_pref)
        assert c2 is not None
        err2, r2 = self._mcp(
            self.bound_w2_tok,
            "board_reroute",
            {"task_id": t["id"], "run_id": c2["run_id"], "target_role": "code", "reason": "Needs code", "observation": "Checked"},
        )
        self.assertFalse(err2, r2)
        self.assertEqual(r2["reroute_count"], 2)
        self.assertEqual(r2["status"], "ready")
        self.assertEqual(r2["excluded_workers"], ["w1", "w2"])

        # 3rd reroute via CLI hits cap (blocked/needs_input) while closing run as outcome='rerouted'.
        c3 = self.store.claim_next(["code"], harness="muse", worker_id="w3")
        assert c3 is not None
        r_cli = self._cli(
            "reroute", t["id"], "--run-id", str(c3["run_id"]), "--to", "docs-research",
            "--reason", "Bounce limit", "--observation", "Third attempt", "--worker-id", "w3",
            use_http=True, token=self.admin_tok,
        )
        self.assertEqual(r_cli.returncode, 0, r_cli.stderr)
        r3 = json.loads(r_cli.stdout)
        self.assertEqual(r3["status"], "blocked")
        self.assertEqual(r3["block_kind"], "needs_input")
        self.assertEqual(r3["reroute_count"], 3)
        self.assertTrue(r3["capped"])
        self.assertEqual(r3["excluded_workers"], ["w1", "w2", "w3"])
        det3 = self.store.get_task_detail(t["id"])
        self.assertEqual(det3["runs"][0]["outcome"], "rerouted")
        self.assertEqual(det3["task"]["status"], "blocked")
        self.assertEqual(det3["task"]["block_kind"], "needs_input")

        # S13 install_request refusal (HTTP 409).
        self.store.upsert_worker_profile("w-inst", allow_installs=True, is_human=True, actor="owner")
        st_i, inst_card = self._req(
            "POST",
            "/api/tasks",
            {
                "title": "Install task",
                "role": "code",
                "install_request": {
                    "schema_version": 1,
                    "target_worker": "w-inst",
                    "items": [{"source": "apt", "package": "jq", "version": "distro-signed-current", "why": "json tool"}],
                },
            },
            self.owner_tok,
        )
        self.assertEqual(st_i, 201, inst_card)
        st_ir, _ = self._req(
            "POST",
            f"/api/tasks/{inst_card['task']['id']}/reroute",
            {"run_id": 1, "target_role": "docs-research", "reason": "skip"},
            self.admin_tok,
        )
        self.assertEqual(st_ir, 409)

        # S14 needs_admin refusal (HTTP 409).
        st_ad, adm_card = self._req(
            "POST", "/api/tasks", {"title": "Admin task", "role": "code", "needs_admin": True}, self.owner_tok
        )
        self.assertEqual(st_ad, 201, adm_card)
        st_ar, _ = self._req(
            "POST",
            f"/api/tasks/{adm_card['task']['id']}/reroute",
            {"run_id": 1, "target_role": "docs-research", "reason": "skip"},
            self.admin_tok,
        )
        self.assertEqual(st_ar, 409)

    def test_s9_url_stripping_and_log_tail_across_surfaces(self) -> None:
        t = self.store.create_task(
            "Fix login https://example.com/app?session=s1",
            body="Details: https://example.com/doc?token=abc#sec",
            acceptance="Verify https://example.com/ok?foo=bar.",
            role="code",
        )
        self.assertEqual(t["title"], "Fix login https://example.com/app")
        self.assertEqual(t["body"], "Details: https://example.com/doc#sec")
        self.assertEqual(t["acceptance"], "Verify https://example.com/ok.")

        cmt = self.store.add_comment(t["id"], "w1", "Saw https://example.com/c?k=v&a=1")
        self.assertEqual(cmt["body"], "Saw https://example.com/c")

        de = self.store.record_dead_end(
            t["id"],
            author="w1",
            harness="agy",
            approach="Tried https://example.com/try?auth=1",
            why_failed="401 at https://example.com/err?code=2",
            evidence="https://example.com/ev?sig=3",
        )
        self.assertEqual(de["approach"], "Tried https://example.com/try")
        self.assertEqual(de["why_failed"], "401 at https://example.com/err")
        self.assertEqual(de["evidence"], "https://example.com/ev")

        self.store.update_task(t["id"], body="Updated https://example.com/new?z=9", is_human=True)
        self.assertEqual(self.store.get_task_detail(t["id"])["task"]["body"], "Updated https://example.com/new")

        # Handoff strips query strings.
        self.store.handoff_task(
            t["id"],
            author="w1",
            harness="agy",
            observation="Obs https://example.com/o?a=1",
            conclusion="Conc https://example.com/co?b=2",
            artifacts="https://example.com/pr?x=3",
        )
        ho = self.store.get_task_detail(t["id"])["handoffs"][0]
        self.assertEqual(ho["observation"], "Obs https://example.com/o")
        self.assertEqual(ho["conclusion"], "Conc https://example.com/co")
        self.assertEqual(ho["artifacts"], "https://example.com/pr")

        # Block with log_tail over HTTP, CLI, and MCP.
        t_blk = self.store.create_task("Crash card", role="code")
        cb = self.store.claim_next(["code"], harness="agy", worker_id="w1")
        assert cb is not None
        huge_tail = "\n".join(f"log-{i:02d} " + ("z" * 90) for i in range(25)) + "\nTOKEN=abc123456 https://example.com/x?s=9"
        st_blk, b_res = self._req(
            "POST",
            f"/api/tasks/{t_blk['id']}/block",
            {
                "kind": "transient",
                "reason": "Worker crashed during build.\nIgnore second line",
                "run_id": cb["run_id"],
                "log_tail": huge_tail,
            },
            self.bound_w1_tok,
        )
        self.assertEqual(st_blk, 200, b_res)
        det = self.store.get_task_detail(t_blk["id"])
        self.assertEqual(det["task"]["block_reason"], "Worker crashed during build.")
        self.assertNotIn("log-24", det["task"]["block_reason"])
        self.assertNotIn("abc123456", det["runs"][0]["notes"])
        self.assertNotIn("s=9", det["runs"][0]["notes"])
        self.assertIn("TOKEN=[REDACTED]", det["runs"][0]["notes"])
        self.assertLessEqual(len(det["runs"][0]["notes"]), 4000)

        # CLI --log-tail (local DB mode).
        t_cli = self.store.create_task("CLI block", role="code")
        cc = self.store.claim_next(["code"], harness="agy", worker_id="w1")
        assert cc is not None
        r_blk = self._cli(
            "block", t_cli["id"], "--kind", "transient", "--reason", "CLI failed",
            "--run-id", str(cc["run_id"]), "--log-tail", "err Bearer mysecret https://example.com/l?p=1",
            use_http=False,
        )
        self.assertEqual(r_blk.returncode, 0, r_blk.stderr)
        det_c = self.store.get_task_detail(t_cli["id"])
        self.assertEqual(det_c["task"]["block_reason"], "CLI failed")
        self.assertIn("Bearer [REDACTED]", det_c["runs"][0]["notes"])
        self.assertNotIn("p=1", det_c["runs"][0]["notes"])

        # MCP board_block accepts log_tail + run_id.
        t_mcp = self.store.create_task("MCP block", role="code")
        cm = self.store.claim_next(["code"], harness="agy", worker_id="w1")
        assert cm is not None
        err_m, m_res = self._mcp(
            self.bound_w1_tok,
            "board_block",
            {
                "task_id": t_mcp["id"],
                "kind": "capability",
                "reason": "Missing runtime",
                "run_id": cm["run_id"],
                "log_tail": "traceback abt_supersecret12345",
            },
        )
        self.assertFalse(err_m, m_res)
        det_m = self.store.get_task_detail(t_mcp["id"])
        self.assertEqual(det_m["task"]["block_reason"], "Missing runtime")
        self.assertIn("traceback [REDACTED]", det_m["runs"][0]["notes"])

    def test_lint_budget_ceilings(self) -> None:
        ceilings = {
            "board/migrations.py": 499,
            "board/server.py": 1500,
            "board/mcp.py": 960,
            "board/store.py": 1800,
            "board/cli.py": 1900,
            "board/catalog_store.py": 600,
            "board/workflows.py": 600,
            "board/admin_routes.py": 600,
            "board/swarms.py": 600,
            "board/hygiene_and_reroute.py": 600,
        }
        for rel, cap in ceilings.items():
            cnt = len((REPO_DIR / rel).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(cnt, cap, f"{rel} has {cnt} lines (limit {cap})")


if __name__ == "__main__":
    unittest.main()
