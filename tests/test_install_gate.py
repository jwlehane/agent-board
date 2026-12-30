"""Comprehensive S13 software install gate tests (Phase 1.3).

Provenance:
- Assistant Involvement: Assisted by Google Antigravity
- Models: Gemini Neon (High) [planning], Gemini Helium (High) [execution]
- Date: 2026-12-30
- Ref: GBK-274df6c0
"""

from __future__ import annotations

import hashlib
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

from board import installs as installs_mod  # noqa: E402
from board.importer import parse_sprint_plan  # noqa: E402
from board.oauth import _OAUTH_TOKENS  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardError, BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402

SAMPLE_SHA = "a" * 64


def _http(base: str, method: str, path: str, body=None, *, token: str = ""):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = Request(base + path, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw or "{}")
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw": raw}
        return exc.code, payload


def _req(worker: str = "w-inst", items=None):
    return {
        "schema_version": 1,
        "target_worker": worker,
        "items": items
        if items is not None
        else [{"source": "pypi", "package": "ruff", "version": "0.8.0", "sudo": False, "why": "Run linter checks"}],
    }


class TestInstallGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)
        for lane in ("backend", "ops", "review"):
            self.store.create_lane(lane, display_name=lane.title())

        self.owner_tok = issue_token(["*"], harness="web-ui", label="owner", admin=True, human=True, path=self.tokens_path)["token"]
        self.admin_agent_tok = issue_token(["*"], harness="cli", label="admin-agent", admin=True, human=False, path=self.tokens_path)["token"]
        self.scoped_human_tok = issue_token(["backend"], harness="web-ui", label="lane-human", admin=False, human=True, approver_roles=["backend"], path=self.tokens_path)["token"]
        self.advisor_tok = issue_token(["*"], harness="cli", label="advisor", admin=False, human=False, advisor=True, path=self.tokens_path)["token"]
        self.worker_tok = issue_token(["backend", "ops"], harness="agy", label="w-inst", bound_worker_id="w-inst", path=self.tokens_path)["token"]
        self.other_tok = issue_token(["backend", "ops"], harness="agy", label="w-other", bound_worker_id="w-other", path=self.tokens_path)["token"]
        self.unbound_tok = issue_token(["backend", "ops"], harness="agy", label="w-unbound", path=self.tokens_path)["token"]

        for wid in ("w-inst", "w-other", "w-sudo"):
            self.store.worker_heartbeat(wid, "host-a", "agy", roles=["backend", "ops"], status="idle")
        self.store.upsert_worker_profile("w-inst", allow_installs=True, allow_sudo_installs=False, is_human=True, actor="owner")
        self.store.upsert_worker_profile("w-sudo", allow_installs=True, allow_sudo_installs=True, is_human=True, actor="owner")

        self.srv = AgentBoardServer(
            ("127.0.0.1", 0), self.store, self.tokens_path,
            local_admin=True, local_human=True, scheduler_interval_sec=0,
        )
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def _create_install_task(self, *, token=None, role="backend", tier="notify", worker="w-inst", items=None, **extra):
        body = {
            "title": "Install tool task",
            "body": "Need helper tool for task.",
            "acceptance": "Tool runs cleanly.",
            "role": role,
            "tier": tier,
            "repo": "org/repo",
            "branch_name": "feat/demo",
            "install_request": _req(worker, items),
            **extra,
        }
        return _http(self.base, "POST", "/api/tasks", body, token=token or self.owner_tok)

    def test_orthogonal_gate_both_claim_paths_and_today(self) -> None:
        for tier in ("silent", "notify", "pair", "gate"):
            code, res = self._create_install_task(token=self.worker_tok if tier == "notify" else self.owner_tok, tier=tier)
            self.assertEqual(code, 201, res)
            tid = res["task"]["id"]
            self.assertTrue(res["task"]["install_needs_approval"])
            # Standard human approve_task must NOT satisfy S13 install gate.
            c_app, _ = _http(self.base, "POST", f"/api/tasks/{tid}/approve", {}, token=self.owner_tok)
            self.assertEqual(c_app, 200)
            # Neither lane scan nor direct-worker pin offers an unapproved install card.
            c_nxt, r_nxt = _http(self.base, "POST", "/api/tasks/next", {"roles": ["backend"], "supports_install_v1": True}, token=self.worker_tok)
            self.assertEqual(c_nxt, 200)
            self.assertIsNone(r_nxt["task"])
            # Direct-worker claim from another lane also refuses it.
            c_dir, r_dir = _http(self.base, "POST", "/api/tasks/next", {"roles": ["ops"], "supports_install_v1": True}, token=self.worker_tok)
            self.assertEqual(c_dir, 200)
            self.assertIsNone(r_dir["task"])

        # Today surfaces approve_install and tags agent-originated request.
        c_td, td = _http(self.base, "GET", "/api/today", token=self.owner_tok)
        self.assertEqual(c_td, 200)
        inst_items = [it for it in td["top"] + td["more"] if it["kind"] == "approve_install"]
        self.assertGreaterEqual(len(inst_items), 1)
        self.assertTrue(any("An agent asked" in it["why"] for it in inst_items))
        self.assertTrue(all(it["can_approve"] is True for it in inst_items))

        # Non-owner human sees can_approve=False on approve_install items.
        _, td2 = _http(self.base, "GET", "/api/today", token=self.scoped_human_tok)
        for it in td2["top"] + td2["more"]:
            if it["kind"] == "approve_install":
                self.assertFalse(it["can_approve"])

    def test_pair_review_never_satisfies_install_gate(self) -> None:
        code, res = self._create_install_task(tier="pair")
        self.assertEqual(code, 201, res)
        tid = res["task"]["id"]
        # Move directly to review and approve as a different worker.
        with self.store._connect() as conn:
            conn.execute("UPDATE tasks SET status='review', builder_worker='w-inst', builder_harness='agy' WHERE id=?", (tid,))
            conn.commit()
        rv = self.store.review_task(tid, reviewer="w-other", verdict="approve", notes="looks ok", worker_id="w-other", harness="agy")
        self.assertEqual(rv["status"], "done")
        # Install approval remains unapproved.
        detail = self.store.get_task_detail(tid)["task"]
        self.assertEqual(detail["install_approval_state"], "pending")
        self.assertTrue(detail["install_needs_approval"])

    def test_owner_only_token_for_approve_and_decline(self) -> None:
        _, res = self._create_install_task()
        tid = res["task"]["id"]
        owner_prefix = self.owner_tok[:12]
        oauth_tok = "abo_" + "f" * 32
        _OAUTH_TOKENS[oauth_tok] = {
            "identity": {"prefix": owner_prefix, "roles": ["*"], "harness": "mcp", "admin": True, "human": True, "label": "oauth-owner"},
            "expires_at": time.time() + 300,
        }
        try:
            for label, tok in (
                ("local-admin loopback", ""),
                ("admin non-human", self.admin_agent_tok),
                ("lane-scoped human", self.scoped_human_tok),
                ("advisor", self.advisor_tok),
                ("worker", self.worker_tok),
                ("oauth", oauth_tok),
            ):
                c1, _ = _http(self.base, "POST", f"/api/tasks/{tid}/approve-install", {}, token=tok)
                self.assertEqual(c1, 403, f"{label} should be rejected on approve-install")
                c2, _ = _http(self.base, "POST", f"/api/tasks/{tid}/decline-install", {"reason": "nope"}, token=tok)
                self.assertEqual(c2, 403, f"{label} should be rejected on decline-install")
        finally:
            _OAUTH_TOKENS.pop(oauth_tok, None)

        # Cryptographic owner abt_* token (human=True AND admin=True) succeeds.
        c_ok, r_ok = _http(self.base, "POST", f"/api/tasks/{tid}/approve-install", {"note": "LGTM"}, token=self.owner_tok)
        self.assertEqual(c_ok, 200, r_ok)
        self.assertEqual(r_ok["install_approval_state"], "approved")

        # Decline works and blocks the ready card.
        _, res2 = self._create_install_task()
        tid2 = res2["task"]["id"]
        c_dec, r_dec = _http(self.base, "POST", f"/api/tasks/{tid2}/decline-install", {"reason": "Not needed"}, token=self.owner_tok)
        self.assertEqual(c_dec, 200, r_dec)
        self.assertEqual(r_dec["install_approval_state"], "declined")
        self.assertEqual(r_dec["status"], "blocked")

    def test_validation_matrix_and_profile_locks(self) -> None:
        # Default-deny profile locks (w-other has allow_installs=0, w-inst has allow_sudo_installs=0).
        c_no_inst, _ = self._create_install_task(worker="w-other")
        self.assertEqual(c_no_inst, 409)
        c_no_sudo, _ = self._create_install_task(
            worker="w-inst",
            items=[{"source": "apt", "package": "jq", "version": "distro-signed-current", "sudo": True, "why": "Parse JSON"}],
        )
        self.assertEqual(c_no_sudo, 409)

        # Valid sudo apt on w-sudo succeeds.
        c_sudo_ok, _ = self._create_install_task(
            worker="w-sudo",
            items=[{"source": "apt", "package": "jq", "version": "distro-signed-current", "sudo": True, "why": "Parse JSON"}],
        )
        self.assertEqual(c_sudo_ok, 201)

        # Valid vendor_archive for human succeeds; URL stripped from why.
        c_va, r_va = self._create_install_task(
            items=[{
                "source": "vendor_archive",
                "package": "mytool",
                "version": "v1.2.3",
                "sudo": False,
                "url": "https://github.com/org/mytool/releases/download/v1.2.3/mytool.tar.gz",
                "artifact_sha256": SAMPLE_SHA,
                "extract_binaries": ["mytool"],
                "why": "Install CLI see https://example.com/info?a=1 please",
            }],
        )
        self.assertEqual(c_va, 201, r_va)
        self.assertNotIn("http", r_va["task"]["install_request"]["items"][0]["why"])

        bad_payloads = [
            {"schema_version": 2, "target_worker": "w-inst", "items": [{"source": "pypi", "package": "ruff", "version": "0.8.0", "why": "bad ver"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "pypi", "package": "ruff", "version": "0.8.0", "why": "ok"}] * 6},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "curl", "package": "x", "version": "1.0.0", "why": "bad src"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "pypi", "package": "--extra-index-url", "version": "1.0.0", "why": "dash"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "pypi", "package": "r\u0443ff", "version": "1.0.0", "why": "homoglyph"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "brew", "package": "evil/tap/tool", "version": "distro-signed-current", "why": "tap"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "pypi", "package": "ruff", "version": "distro-signed-current", "why": "unpinned"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "npm", "package": "eslint", "version": "^9.0.0", "why": "range"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "pypi", "package": "ruff", "version": "0.8.0", "sudo": True, "why": "sudo pypi"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "vendor_archive", "package": "x", "version": "1.0.0", "url": "https://github.com/o/r/install.sh", "artifact_sha256": SAMPLE_SHA, "extract_binaries": ["x"], "why": "sh banned"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "vendor_archive", "package": "x", "version": "1.0.0", "url": "https://github.com/o/r/a.tar.gz?sig=1", "artifact_sha256": SAMPLE_SHA, "extract_binaries": ["x"], "why": "query banned"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "vendor_archive", "package": "x", "version": "1.0.0", "url": "https://user:pw@github.com/o/r/a.tar.gz", "artifact_sha256": SAMPLE_SHA, "extract_binaries": ["x"], "why": "userinfo"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "vendor_archive", "package": "x", "version": "1.0.0", "url": "https://127.0.0.1/a.tar.gz", "artifact_sha256": SAMPLE_SHA, "extract_binaries": ["x"], "why": "ip"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "vendor_archive", "package": "x", "version": "1.0.0", "url": "https://node.tailnet.ts.net/a.tar.gz", "artifact_sha256": SAMPLE_SHA, "extract_binaries": ["x"], "why": "ts.net"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "vendor_archive", "package": "x", "version": "1.0.0", "url": "https://github.com/o/r/a.tar.gz", "artifact_sha256": "deadbeef", "extract_binaries": ["x"], "why": "short sha"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "vendor_archive", "package": "x", "version": "1.0.0", "url": "https://github.com/o/r/a.tar.gz", "artifact_sha256": SAMPLE_SHA, "extract_binaries": ["git"], "why": "protected bin"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "vendor_archive", "package": "x", "version": "1.0.0", "url": "https://github.com/o/r/a.tar.gz", "artifact_sha256": SAMPLE_SHA, "extract_binaries": ["../evil"], "why": "traversal"}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "pypi", "package": "ruff", "version": "0.8.0", "why": "x" * 141}]},
            {"schema_version": 1, "target_worker": "w-inst", "items": [{"source": "pypi", "package": "ruff", "version": "0.8.0", "why": "https://only-url.example/"}]},
        ]
        for payload in bad_payloads:
            with self.assertRaises(BoardError, msg=f"Should reject {payload}"):
                installs_mod.validate_install_request(payload, is_agent=False)

    def test_canonical_hash_invalidation_and_unblock_unarchive(self) -> None:
        _, res = self._create_install_task()
        tid = res["task"]["id"]

        for field, val in (
            ("title", "Changed title"),
            ("body", "Changed body"),
            ("acceptance", "Changed acceptance"),
            ("role", "ops"),
            ("repo", "org/other-repo"),
            ("branch_name", "feat/other"),
            ("install_request", _req("w-inst", [{"source": "pypi", "package": "pytest", "version": "8.3.0", "sudo": False, "why": "Test runner"}])),
        ):
            c_a, r_a = _http(self.base, "POST", f"/api/tasks/{tid}/approve-install", {}, token=self.owner_tok)
            self.assertEqual(c_a, 200, r_a)
            old_hash = r_a["install_approval_hash"]
            old_epoch = r_a["install_approval_epoch"]
            c_p, r_p = _http(self.base, "PATCH", f"/api/tasks/{tid}", {field: val}, token=self.owner_tok)
            self.assertEqual(c_p, 200, r_p)
            self.assertEqual(r_p["task"]["install_approval_state"], "invalidated", f"PATCH {field} must invalidate")
            self.assertTrue(r_p["task"]["install_needs_approval"])
            self.assertIsNone(r_p["task"]["install_approval_hash"])
            self.assertEqual(r_p["task"]["install_approval_epoch"], old_epoch + 1)
            self.assertNotEqual(old_hash, "")

        # Non-hashed field (priority) preserves approval.
        c_a, r_a = _http(self.base, "POST", f"/api/tasks/{tid}/approve-install", {}, token=self.owner_tok)
        self.assertEqual(c_a, 200)
        c_pr, r_pr = _http(self.base, "PATCH", f"/api/tasks/{tid}", {"priority": 4}, token=self.owner_tok)
        self.assertEqual(c_pr, 200)
        self.assertEqual(r_pr["task"]["install_approval_state"], "approved")

        # unblock invalidates approval and bumps epoch.
        _http(self.base, "POST", f"/api/tasks/{tid}/block", {"kind": "needs_input", "reason": "pause"}, token=self.owner_tok)
        _http(self.base, "POST", f"/api/tasks/{tid}/unblock", {}, token=self.owner_tok)
        t_after_unblock = self.store.get_task_detail(tid)["task"]
        self.assertEqual(t_after_unblock["install_approval_state"], "invalidated")
        self.assertIsNone(t_after_unblock["install_approval_hash"])

        # unarchive invalidates approval and bumps epoch.
        c_a2, r_a2 = _http(self.base, "POST", f"/api/tasks/{tid}/approve-install", {}, token=self.owner_tok)
        self.assertEqual(c_a2, 200)
        ep_before = r_a2["install_approval_epoch"]
        _http(self.base, "POST", f"/api/tasks/{tid}/archive", {"reason": "park"}, token=self.owner_tok)
        _http(self.base, "POST", f"/api/tasks/{tid}/unarchive", {"status": "ready"}, token=self.owner_tok)
        t_after_unarch = self.store.get_task_detail(tid)["task"]
        self.assertEqual(t_after_unarch["install_approval_state"], "invalidated")
        self.assertEqual(t_after_unarch["install_approval_epoch"], ep_before + 1)

    def test_target_worker_pin_immutability_and_claim_guards(self) -> None:
        # Conflicting assigned_worker on create -> 409.
        c_bad, _ = self._create_install_task(assigned_worker="w-other")
        self.assertEqual(c_bad, 409)
        _, res = self._create_install_task(tier="pair")
        tid = res["task"]["id"]
        self.assertEqual(res["task"]["assigned_worker"], "w-inst")

        # assign_task and PATCH cannot change pinned worker.
        c_asg, _ = _http(self.base, "POST", f"/api/tasks/{tid}/assign", {"assigned_worker": "w-other"}, token=self.owner_tok)
        self.assertEqual(c_asg, 409)
        c_pat, _ = _http(self.base, "PATCH", f"/api/tasks/{tid}", {"assigned_worker": "w-other"}, token=self.owner_tok)
        self.assertEqual(c_pat, 409)

        # review_task(changes) cannot reroute to another builder.
        with self.store._connect() as conn:
            conn.execute("UPDATE tasks SET status='review', builder_worker='w-other', builder_harness='agy' WHERE id=?", (tid,))
            conn.commit()
        with self.assertRaises(BoardError):
            self.store.review_task(tid, reviewer="w-inst", verdict="changes", notes="fix", worker_id="w-inst", harness="agy")

        # Restore to ready, approve, verify legacy/unbound/wrong-worker cannot claim.
        with self.store._connect() as conn:
            conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
            conn.commit()
        c_a, _ = _http(self.base, "POST", f"/api/tasks/{tid}/approve-install", {}, token=self.owner_tok)
        self.assertEqual(c_a, 200)
        # Missing supports_install_v1
        _, r1 = _http(self.base, "POST", "/api/tasks/next", {"roles": ["backend"]}, token=self.worker_tok)
        self.assertIsNone(r1["task"])
        # Unbound token
        _, r2 = _http(self.base, "POST", "/api/tasks/next", {"roles": ["backend"], "worker_id": "w-inst", "supports_install_v1": True}, token=self.unbound_tok)
        self.assertIsNone(r2["task"])
        # Mismatched bound worker (403 from assert_bound_worker_id)
        c3, _ = _http(self.base, "POST", "/api/tasks/next", {"roles": ["backend"], "worker_id": "w-inst", "supports_install_v1": True}, token=self.other_tok)
        self.assertEqual(c3, 403)
        # Valid bound worker with supports_install_v1=True claims successfully!
        c4, r4 = _http(self.base, "POST", "/api/tasks/next", {"roles": ["backend"], "supports_install_v1": True}, token=self.worker_tok)
        self.assertEqual(c4, 200)
        self.assertIsNotNone(r4["task"])
        self.assertEqual(r4["task"]["id"], tid)

    def test_agent_anti_laundering_caps_and_side_door_rejections(self) -> None:
        # Agent cannot propose vendor_archive or URLs.
        c_va, _ = self._create_install_task(
            token=self.worker_tok,
            items=[{"source": "vendor_archive", "package": "tool", "version": "1.0.0", "sudo": False, "url": "https://github.com/o/r/t.tar.gz", "artifact_sha256": SAMPLE_SHA, "extract_binaries": ["tool"], "why": "bad"}],
        )
        self.assertEqual(c_va, 400)

        # Anti-laundering: agent PATCHing install_request onto human card sets origin='agent'.
        _, h_card = _http(self.base, "POST", "/api/tasks", {"title": "Human card", "role": "backend"}, token=self.owner_tok)
        hid = h_card["task"]["id"]
        c_p, r_p = _http(self.base, "PATCH", f"/api/tasks/{hid}", {"install_request": _req("w-inst")}, token=self.worker_tok)
        self.assertEqual(c_p, 200, r_p)
        self.assertEqual(r_p["task"]["install_requested_origin"], "agent")
        self.assertEqual(r_p["task"]["install_requested_by"], "w-inst")

        # Max 2 open per worker/token -> 3rd returns 429.
        c2, r2 = self._create_install_task(token=self.worker_tok)
        self.assertEqual(c2, 201, r2)
        c3, _ = self._create_install_task(token=self.worker_tok)
        self.assertEqual(c3, 429)

        # Decline one so worker is below open cap, then hit board-wide 3/hr cap.
        _http(self.base, "POST", f"/api/tasks/{r2['task']['id']}/decline-install", {"reason": "no"}, token=self.owner_tok)
        c4, r4 = self._create_install_task(token=self.worker_tok)
        self.assertEqual(c4, 201, r4)
        # 4th agent proposal within 1hr from a different token hits board-wide 3/hr cap.
        tok2 = issue_token(["backend"], harness="agy", label="w-inst-2", bound_worker_id="w-inst-2", path=self.tokens_path)["token"]
        c5, _ = self._create_install_task(token=tok2)
        self.assertEqual(c5, 429)

        # Side-door spawners reject install_request with HTTP 400.
        c_sw, _ = _http(self.base, "POST", "/api/swarms", {"title": "sw", "role": "backend", "subtasks": [{"title": "s1", "install_request": _req()}]}, token=self.owner_tok)
        self.assertEqual(c_sw, 400)
        c_sc, _ = _http(self.base, "POST", "/api/schedules", {"name": "sc", "cadence": "every:1h", "title_template": "t", "install_request": _req()}, token=self.owner_tok)
        self.assertEqual(c_sc, 400)
        c_pb, _ = _http(self.base, "POST", "/api/playbooks", {"id": "pb1", "name": "PB", "steps": [{"key": "a", "title": "A", "install_request": _req()}]}, token=self.owner_tok)
        self.assertEqual(c_pb, 400)
        with self.assertRaises(BoardError):
            parse_sprint_plan("# Plan\n## backend\n- Task\n  install_request: {}\n")
        c_imp, _ = _http(self.base, "POST", "/api/import/sprint-plan", {"markdown": "# P\n## backend\n- T\n", "install_request": _req()}, token=self.owner_tok)
        self.assertEqual(c_imp, 400)
        fed_board = self.srv.federation.create_board(name="spoke", url="https://spoke.example.com", token="abt_dummy", allow_dispatch=True)
        c_fed, _ = _http(self.base, "POST", f"/api/federation/boards/{fed_board['id']}/dispatch", {"title": "t", "install_request": _req()}, token=self.owner_tok)
        self.assertEqual(c_fed, 400)

    def test_consume_ticket_receipt_failures_and_ttl(self) -> None:
        # 1. sudo=true apt mints board-signed 300s install_ticket.
        sudo_tok = issue_token(["backend"], harness="agy", label="w-sudo", bound_worker_id="w-sudo", path=self.tokens_path)["token"]
        _, rs = self._create_install_task(
            worker="w-sudo",
            items=[{"source": "apt", "package": "jq", "version": "distro-signed-current", "sudo": True, "why": "Parse JSON"}],
        )
        ts = rs["task"]["id"]
        _, ra = _http(self.base, "POST", f"/api/tasks/{ts}/approve-install", {}, token=self.owner_tok)
        _, cl = _http(self.base, "POST", "/api/tasks/next", {"roles": ["backend"], "supports_install_v1": True}, token=sudo_tok)
        run_id = cl["task"]["run_id"]
        c_con, r_con = _http(self.base, "POST", f"/api/tasks/{ts}/install-consume", {"run_id": run_id, "expected_hash": ra["install_approval_hash"]}, token=sudo_tok)
        self.assertEqual(c_con, 200, r_con)
        ticket = r_con["install_ticket"]
        self.assertIsNotNone(ticket)
        key = installs_mod.get_install_signing_key(self.db_path)
        self.assertEqual(installs_mod.verify_install_ticket(ticket, secret_key=key), (True, "ok"))
        self.assertEqual(installs_mod.verify_install_ticket(ticket, secret_key=key, now=ticket["payload"]["expires_at"] + 1), (False, "expired"))
        self.assertEqual(installs_mod.verify_install_ticket({**ticket, "signature": "0" * 64}, secret_key=key), (False, "bad_signature"))

        # Second consume refused (single-use).
        c_dup, _ = _http(self.base, "POST", f"/api/tasks/{ts}/install-consume", {"run_id": run_id, "expected_hash": ra["install_approval_hash"]}, token=sudo_tok)
        self.assertEqual(c_dup, 409)

        # Receipt ok appends row & strips query string URL (S9).
        c_rc, r_rc = _http(self.base, "POST", f"/api/tasks/{ts}/install-receipt", {"run_id": run_id, "outcome": "ok", "exit_code": 0, "resolved_versions": {"jq": "1.7"}, "output_tail": "fetched https://example.com/p?secret=123"}, token=sudo_tok)
        self.assertEqual(c_rc, 200, r_rc)
        # Duplicate receipt rejected (append-only).
        c_rc2, _ = _http(self.base, "POST", f"/api/tasks/{ts}/install-receipt", {"run_id": run_id, "outcome": "ok", "exit_code": 0}, token=sudo_tok)
        self.assertEqual(c_rc2, 409)
        _, runs_res = _http(self.base, "GET", f"/api/tasks/{ts}/install-runs", token=self.owner_tok)
        self.assertEqual(len(runs_res["install_runs"]), 2)
        self.assertEqual(runs_res["unreceipted_runs"], 0)
        self.assertNotIn("secret=123", runs_res["install_runs"][0]["output_tail"])

        # 2. Hash mismatch on consume -> blocks needs_input / install_security_failed.
        _, rm = self._create_install_task()
        tm = rm["task"]["id"]
        _http(self.base, "POST", f"/api/tasks/{tm}/approve-install", {}, token=self.owner_tok)
        _, clm = _http(self.base, "POST", "/api/tasks/next", {"roles": ["backend"], "supports_install_v1": True}, token=self.worker_tok)
        c_mm, _ = _http(self.base, "POST", f"/api/tasks/{tm}/install-consume", {"run_id": clm["task"]["run_id"], "expected_hash": "b" * 64}, token=self.worker_tok)
        self.assertEqual(c_mm, 409)
        t_mm = self.store.get_task_detail(tm)["task"]
        self.assertEqual(t_mm["status"], "blocked")
        self.assertEqual(t_mm["block_kind"], "needs_input")
        self.assertEqual(t_mm["failure_class"], "install_security_failed")

        # 3. Package failure receipt -> blocks capability / install_failed.
        _, rf = self._create_install_task()
        tf = rf["task"]["id"]
        _, raf = _http(self.base, "POST", f"/api/tasks/{tf}/approve-install", {}, token=self.owner_tok)
        _, clf = _http(self.base, "POST", "/api/tasks/next", {"roles": ["backend"], "supports_install_v1": True}, token=self.worker_tok)
        r_idf = clf["task"]["run_id"]
        c_cf, r_cf = _http(self.base, "POST", f"/api/tasks/{tf}/install-consume", {"run_id": r_idf, "expected_hash": raf["install_approval_hash"]}, token=self.worker_tok)
        self.assertEqual(c_cf, 200)
        self.assertIsNone(r_cf["install_ticket"])
        c_rf, _ = _http(self.base, "POST", f"/api/tasks/{tf}/install-receipt", {"run_id": r_idf, "outcome": "install_failed", "exit_code": 1}, token=self.worker_tok)
        self.assertEqual(c_rf, 200)
        t_f = self.store.get_task_detail(tf)["task"]
        self.assertEqual(t_f["status"], "blocked")
        self.assertEqual(t_f["block_kind"], "capability")
        self.assertEqual(t_f["failure_class"], "install_failed")

        # 4. 7-day approval TTL expiry on consume -> 409 & invalidates.
        _, rexp = self._create_install_task()
        texp = rexp["task"]["id"]
        _, rae = _http(self.base, "POST", f"/api/tasks/{texp}/approve-install", {}, token=self.owner_tok)
        _, cle = _http(self.base, "POST", "/api/tasks/next", {"roles": ["backend"], "supports_install_v1": True}, token=self.worker_tok)
        with self.assertRaises(BoardError):
            self.store.consume_install(
                texp, run_id=cle["task"]["run_id"], worker_id="w-inst", expected_hash=rae["install_approval_hash"],
                bound_worker_id="w-inst", board_id=self.srv.board_id, now=int(time.time()) + 8 * 86400,
            )
        self.assertEqual(self.store.get_task_detail(texp)["task"]["install_approval_state"], "invalidated")

    def test_line_budgets(self) -> None:
        ceilings = {
            "board/installs.py": 599,
            "board/install_routes.py": 449,
            "board/server.py": 1500,
            "board/store.py": 1800,
            "board/migrations.py": 499,
            "board/mcp.py": 960,
            "board/workflows.py": 600,
        }
        for rel, cap in ceilings.items():
            cnt = len((REPO_DIR / rel).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(cnt, cap, f"{rel} has {cnt} lines (ceiling {cap})")


if __name__ == "__main__":
    unittest.main()
