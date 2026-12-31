"""Tests for multi-phase initiative progress strip, secret-input guardrails, and admin comment redaction."""

from __future__ import annotations

import json
import shutil
import sqlite3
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

from board.initiatives import detect_secret_input_risk  # noqa: E402
from board.security import list_audit_events  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402


def _http_req(
    url: str, *, method: str = "GET", token: str = "", body: Optional[Dict[str, Any]] = None
) -> Tuple[int, str, Dict[str, str]]:
    headers = {"Accept": "application/json"}
    data = None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=10) as resp:
            return int(resp.status), resp.read().decode("utf-8"), {k.lower(): v for k, v in resp.headers.items()}
    except HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", errors="replace"), {k.lower(): v for k, v in (exc.headers or {}).items()}


def _http_json(
    url: str, *, method: str = "GET", token: str = "", body: Optional[Dict[str, Any]] = None
) -> Tuple[int, Dict[str, Any], Dict[str, str]]:
    st, raw, hdrs = _http_req(url, method=method, token=token, body=body)
    try:
        payload = json.loads(raw) if raw else {}
    except ValueError:
        payload = {"raw": raw}
    return st, payload, hdrs


class TestInitiativesAndSecretGuardrails(unittest.TestCase):
    def _start_server(self, store: BoardStore, tokens_path: Path) -> Tuple[AgentBoardServer, str]:
        srv = AgentBoardServer(("127.0.0.1", 0), store, tokens_path, local_admin=False, scheduler_interval_sec=0)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        return srv, f"http://127.0.0.1:{srv.server_address[1]}"

    def _stop_server(self, srv: AgentBoardServer) -> None:
        srv.shutdown()
        srv.server_close()

    def test_parent_and_dependency_multi_phase_initiative_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = BoardStore(Path(tmp) / "board.db")
            parent = store.create_task("Advent 2026 Rollout", role="general", priority=3)
            p1 = store.create_task("Pass 1 (#101): Core scaffold", role="general", parent_id=parent["id"])
            p2a = store.create_task("Pass 2a (#103): API layer", role="general", parent_id=parent["id"], depends_on=[p1["id"]])
            p2b = store.create_task("Pass 2b (#105): UI strip", role="general", parent_id=parent["id"], depends_on=[p1["id"]])
            p3 = store.create_task("Gate (#110): Security sign-off", role="general", tier="gate", parent_id=parent["id"], depends_on=[p2a["id"], p2b["id"]])
            p4 = store.create_task("Deploy to Prod", role="general", parent_id=parent["id"], depends_on=[p3["id"]])

            # Initial state: 4 phases, p1 ready, p3 waiting_on_you (unapproved gate).
            detail = store.get_task_detail(p2a["id"])
            self.assertTrue(detail["task"]["in_initiative"])
            init = detail["initiative"]
            self.assertIsNotNone(init)
            self.assertEqual(init["kind"], "parent")
            self.assertEqual(init["root_id"], parent["id"])
            self.assertEqual(init["total_tasks"], 5)
            self.assertEqual(init["done_tasks"], 0)
            self.assertEqual(init["percent"], 0)
            self.assertEqual([len(p["tasks"]) for p in init["phases"]], [1, 2, 1, 1])
            self.assertEqual(init["phases"][0]["status"], "ready")
            self.assertTrue(init["phases"][0]["is_current"])
            self.assertEqual(init["phases"][1]["status"], "pending")
            self.assertEqual(init["phases"][2]["status"], "waiting_on_you")
            self.assertTrue(init["phases"][2]["is_gate"])
            self.assertEqual(init["rollup"]["waiting_on_you"]["count"], 1)
            self.assertEqual(init["rollup"]["waiting_on_you"]["items"][0]["id"], p3["id"])
            self.assertEqual(init["rollup"]["shipped"]["count"], 0)

            # Complete p1 and p2a, block p2b with needs_input.
            store.complete_task(p1["id"], author="w1", evidence="done")
            store.complete_task(p2a["id"], author="w1", evidence="done")
            store.block_task(p2b["id"], author="w2", kind="needs_input", reason="Need design token confirmation")

            detail2 = store.get_task_detail(parent["id"])
            init2 = detail2["initiative"]
            self.assertEqual(init2["done_tasks"], 2)
            self.assertEqual(init2["percent"], 40)
            self.assertEqual(init2["phases"][0]["status"], "done")
            self.assertEqual(init2["phases"][1]["status"], "waiting_on_you")
            self.assertTrue(init2["phases"][1]["is_current"])
            self.assertEqual(init2["rollup"]["current_phase"]["index"], 2)
            self.assertEqual(init2["rollup"]["waiting_on_you"]["count"], 2)
            wait_ids = {it["id"] for it in init2["rollup"]["waiting_on_you"]["items"]}
            self.assertEqual(wait_ids, {p2b["id"], p3["id"]})

            # Unblock, complete p2b, approve & complete gate p3, complete p4.
            store.unblock_or_requeue(p2b["id"], author="owner", note="confirmed")
            store.complete_task(p2b["id"], author="w2", evidence="done")
            store.approve_task(p3["id"], approver="owner", complete_if_review=False, note="ok")
            store.complete_task(p3["id"], author="owner", evidence="approved")
            store.complete_task(p4["id"], author="ops", evidence="deployed")

            init3 = store.get_task_detail(p4["id"])["initiative"]
            self.assertEqual(init3["done_tasks"], 5)
            self.assertEqual(init3["percent"], 100)
            self.assertEqual(init3["rollup"]["waiting_on_you"]["count"], 0)
            self.assertEqual(init3["rollup"]["waiting_on_you"]["summary"], "Nothing waiting on you")
            self.assertEqual(init3["rollup"]["current_phase"]["summary"], "All 4 phases shipped")

    def test_dependency_chain_and_standalone_task_and_lane_masking(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = BoardStore(root / "board.db")
            store.create_lane("public_lane", display_name="Public")
            store.create_lane("secret_lane", display_name="Secret")
            tokens_path = root / "tokens.json"
            lane_tok = issue_token(["public_lane"], harness="cli", label="pub-worker", admin=False, path=tokens_path)["token"]

            solo = store.create_task("Standalone card", role="public_lane")
            solo_detail = store.get_task_detail(solo["id"])
            self.assertFalse(solo_detail["task"]["in_initiative"])
            self.assertIsNone(solo_detail["initiative"])

            a = store.create_task("Chain Step A", role="public_lane")
            b = store.create_task("Chain Step B Internal Details", role="secret_lane", depends_on=[a["id"]])
            c = store.create_task("Chain Step C", role="public_lane", depends_on=[b["id"]])
            store.block_task(b["id"], author="worker", kind="needs_input", reason="Private credential name")

            srv, base = self._start_server(store, tokens_path)
            try:
                st, payload, _ = _http_json(f"{base}/api/tasks/{a['id']}", token=lane_tok)
                self.assertEqual(st, 200)
                init = payload["initiative"]
                self.assertEqual(init["kind"], "chain")
                self.assertEqual(len(init["phases"]), 3)
                masked_b = init["phases"][1]["tasks"][0]
                self.assertEqual(masked_b["id"], b["id"])
                self.assertTrue(masked_b["restricted"])
                self.assertEqual(masked_b["title"], "(restricted lane)")
                self.assertNotIn("Private credential name", masked_b["human_reason"])
                self.assertEqual(init["phases"][2]["tasks"][0]["id"], c["id"])
                self.assertFalse(init["phases"][2]["tasks"][0]["restricted"])
            finally:
                self._stop_server(srv)

    def test_detect_secret_input_risk_keywords(self) -> None:
        for kw in ("passphrase", "secret", "token", "api key", "api_key", "API-KEY", "password"):
            res = detect_secret_input_risk({
                "status": "blocked",
                "block_kind": "needs_input",
                "block_reason": f"Please provide the {kw} to continue.",
            })
            self.assertTrue(res["warn"], f"Expected warn=True for keyword {kw!r}")
            self.assertEqual(res["recommended_path"], "~/.config/agent-board/secrets.env")

        self.assertFalse(detect_secret_input_risk({
            "status": "blocked",
            "block_kind": "needs_input",
            "block_reason": "Should we use blue or green header styling?",
        })["warn"])
        self.assertFalse(detect_secret_input_risk({
            "status": "blocked",
            "block_kind": "dependency",
            "block_reason": "Waiting on upstream token rotation card",
        })["warn"])
        self.assertFalse(detect_secret_input_risk({
            "status": "ready",
            "block_kind": "needs_input",
            "block_reason": "Need passphrase",
        })["warn"])

    def test_admin_comment_redaction_endpoint_and_event_scrubbing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "board.db"
            store = BoardStore(db_path)
            tokens_path = root / "tokens.json"
            admin_tok = issue_token(["*"], harness="cli", label="admin-ops", admin=True, path=tokens_path)["token"]
            lane_tok = issue_token(["general"], harness="cli", label="worker", admin=False, path=tokens_path)["token"]
            advisor_tok = issue_token(["*"], harness="cli", label="adv", admin=False, advisor=True, path=tokens_path)["token"]

            task = store.create_task("Deploy vault", role="general")
            tid = task["id"]
            sensitive = "my-super-sensitive-passphrase-9942"
            c_plain = store.add_comment(tid, author="owner", body=f"Here is the comment secret: {sensitive}")
            c_keep = store.add_comment(tid, author="owner", body="Unrelated status note: pipeline green")

            # Add synthetic event payloads mimicking direct comment_id reference, truncated note/reason, and unrelated event.
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "INSERT INTO events(task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
                (tid, "commented", json.dumps({"comment_id": c_plain["id"], "body": f"Here is the comment secret: {sensitive}", "author": "owner"}), 1700000001),
            )
            conn.execute(
                "INSERT INTO events(task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
                (tid, "note_logged", json.dumps({"note": f"Here is the comment secret: {sensitive}", "author": "owner"}), 1700000002),
            )
            conn.execute(
                "INSERT INTO events(task_id, kind, payload, created_at) VALUES (?, ?, ?, ?)",
                (tid, "commented", json.dumps({"comment_id": c_keep["id"], "author": "owner"}), 1700000003),
            )
            conn.commit()
            conn.close()
            # Test [Blocked: needs_input] comment + truncated reason[:200] event scrubbing.
            long_secret = "blk-" + ("X" * 210)
            store.block_task(tid, author="owner", kind="needs_input", reason=long_secret)
            blocked_comments = [c for c in store.get_task_detail(tid)["comments"] if long_secret in c["body"]]
            self.assertEqual(len(blocked_comments), 1)
            c_blocked_id = blocked_comments[0]["id"]

            srv, base = self._start_server(store, tokens_path)
            try:
                # Non-admin & advisor tokens refused.
                st_lane, _, _ = _http_json(f"{base}/api/tasks/{tid}/comments/{c_plain['id']}/redact", method="POST", token=lane_tok, body={})
                self.assertEqual(st_lane, 403)
                st_adv, _, _ = _http_json(f"{base}/api/tasks/{tid}/comments/{c_plain['id']}/redact", method="POST", token=advisor_tok, body={})
                self.assertEqual(st_adv, 403)

                # Missing task / comment -> 404.
                st_404a, _, _ = _http_json(f"{base}/api/tasks/t_missing/comments/1/redact", method="POST", token=admin_tok, body={})
                self.assertEqual(st_404a, 404)
                st_404b, _, _ = _http_json(f"{base}/api/tasks/{tid}/comments/999999/redact", method="POST", token=admin_tok, body={})
                self.assertEqual(st_404b, 404)

                # Admin redacts plain comment.
                st_ok, res, _ = _http_json(
                    f"{base}/api/tasks/{tid}/comments/{c_plain['id']}/redact",
                    method="POST",
                    token=admin_tok,
                    body={"reason": "accidental paste"},
                )
                self.assertEqual(st_ok, 200)
                self.assertTrue(res["ok"])
                self.assertFalse(res["already_redacted"])
                self.assertGreaterEqual(res["scrubbed_events"], 2)
                self.assertTrue(res["comment"]["body"].startswith("[Redacted by admin-ops at "))
                self.assertIn("accidental paste", res["comment"]["body"])

                # Admin redacts blocked comment (scrubs truncated reason[:200] event).
                st_blk, res_blk, _ = _http_json(
                    f"{base}/api/tasks/{tid}/comments/{c_blocked_id}/redact",
                    method="POST",
                    token=admin_tok,
                    body={},
                )
                self.assertEqual(st_blk, 200)
                self.assertGreaterEqual(res_blk["scrubbed_events"], 1)

                # Verify zero trace of secrets in comments or events, and unrelated comment/event preserved.
                conn = sqlite3.connect(str(db_path))
                all_comments = [r[0] for r in conn.execute("SELECT body FROM comments WHERE task_id=?", (tid,)).fetchall()]
                all_events = [(r[0], r[1] or "") for r in conn.execute("SELECT kind, payload FROM events WHERE task_id=?", (tid,)).fetchall()]
                conn.close()

                for body_txt in all_comments:
                    self.assertNotIn(sensitive, body_txt)
                    self.assertNotIn(long_secret[:100], body_txt)
                self.assertIn("Unrelated status note: pipeline green", all_comments)

                for kind, payload in all_events:
                    self.assertNotIn(sensitive, payload)
                    self.assertNotIn(long_secret[:100], payload)
                    if kind == "commented" and str(c_plain["id"]) in payload:
                        self.assertIn('"redacted": true', payload.lower())
                        self.assertIn("[REDACTED]", payload)
                    if kind == "commented" and str(c_keep["id"]) in payload:
                        self.assertNotIn("redacted", payload.lower())

                # Audit log records redaction without leaking raw secret.
                audit = list_audit_events(store, action="comment.redacted")
                self.assertEqual(len(audit), 2)
                self.assertNotIn(sensitive, json.dumps(audit))

                # Idempotent second call.
                st_idem, res_idem, _ = _http_json(
                    f"{base}/api/tasks/{tid}/comments/{c_plain['id']}/redact",
                    method="POST",
                    token=admin_tok,
                    body={},
                )
                self.assertEqual(st_idem, 200)
                self.assertTrue(res_idem["already_redacted"])
                self.assertEqual(res_idem["scrubbed_events"], 0)

                # Static /initiatives.js served.
                st_js, js_body, hdrs_js = _http_req(f"{base}/initiatives.js")
                self.assertEqual(st_js, 200)
                self.assertIn("javascript", hdrs_js.get("content-type", ""))
                self.assertIn("initInitiatives", js_body)
            finally:
                self._stop_server(srv)

    def test_frontend_helpers_wiring_and_lint_budgets(self) -> None:
        html = (REPO_DIR / "board/web/index.html").read_text(encoding="utf-8")
        app_js = (REPO_DIR / "board/web/app.js").read_text(encoding="utf-8")
        modal_js = (REPO_DIR / "board/web/decision-modal.js").read_text(encoding="utf-8")
        ui_js = app_js + "\n" + modal_js
        init_js = (REPO_DIR / "board/web/initiatives.js").read_text(encoding="utf-8")

        self.assertIn('id="btn-toggle-initiatives"', html)
        self.assertIn('id="initiatives-overview"', html)
        self.assertIn("import '/initiatives.js';", html)
        self.assertIn("renderInitiativeStrip", ui_js)
        self.assertIn("renderSecretGuardBanner", ui_js)
        self.assertIn("renderCommentRedactButton", ui_js)
        self.assertIn("~/.config/agent-board/secrets.env", init_js)
        self.assertIn("data-redact-comment", init_js)
        self.assertIn("/redact", init_js)

        # LINT_BUDGET.md ceilings.
        ceilings = {
            "board/store.py": 2600,
            "board/server.py": 1500,
            "board/initiatives.py": 600,
            "board/web/app.js": 2800,
            "board/web/decision-modal.js": 600,
            "board/web/app.css": 600,
            "board/web/index.html": 1500,
            "board/web/initiatives.js": 600,
        }
        for rel, ceiling in ceilings.items():
            line_count = len((REPO_DIR / rel).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(line_count, ceiling, f"{rel} has {line_count} lines (ceiling {ceiling})")

        node = shutil.which("node")
        if node is None:
            self.skipTest("node not installed")
        js_path = (REPO_DIR / "board/web/initiatives.js").as_uri()
        script = f"""
import assert from 'node:assert/strict';
import {{ detectSecretInputWarning, looksLikeSecretDraft, isTaskInInitiative }} from {json.dumps(js_path)};

assert.equal(detectSecretInputWarning({{ status: 'blocked', block_kind: 'needs_input', block_reason: 'Need passphrase' }}).warn, true);
assert.equal(detectSecretInputWarning({{ status: 'blocked', block_kind: 'needs_input', block_reason: 'Provide API key' }}).warn, true);
assert.equal(detectSecretInputWarning({{ status: 'blocked', block_kind: 'needs_input', block_reason: 'Pick a color' }}).warn, false);
assert.equal(detectSecretInputWarning({{ status: 'blocked', block_kind: 'dependency', block_reason: 'token rotation' }}).warn, false);
assert.equal(detectSecretInputWarning({{ status: 'ready' }}, {{ warn: true, keywords: ['secret'] }}).warn, true);

assert.equal(looksLikeSecretDraft('passphrase=supersecret'), true);
assert.equal(looksLikeSecretDraft('sk-1234567890abcdef1234'), true);
assert.equal(looksLikeSecretDraft('Added credentials to ~/.config/agent-board/secrets.env'), false);

assert.equal(isTaskInInitiative({{ id: 't_1', parent_id: 't_0' }}), true);
assert.equal(isTaskInInitiative({{ id: 't_1', subtasks_summary: {{ total: 2 }} }}), true);
assert.equal(isTaskInInitiative({{ id: 't_1', depends_on: ['t_0'] }}), true);
assert.equal(isTaskInInitiative({{ id: 't_1', blocks: ['t_2'] }}), true);
assert.equal(isTaskInInitiative({{ id: 't_1', in_initiative: false, depends_on: [], blocks: [] }}), false);
"""
        proc = subprocess.run([node, "--input-type=module", "-e", script], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"node assertions failed:\n{proc.stderr}")


if __name__ == "__main__":
    unittest.main()
