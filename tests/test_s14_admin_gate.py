"""Comprehensive S14 admin-on-approved-cards tests (Phase 1.5).

Covers owner-only ``needs_admin`` approval, canonical full-card hash & invalidation,
human-locked ``worker_profiles.admin_policy_json``, default-deny, worker S12 vs S14
bypass & receipt submission, sudo I/O / ``auditd`` parsers, append-only ``admin_runs``,
and deterministic NOC check **N15** (plus ``/api/today`` red flags & lint budgets).

Provenance:
- Assistant Involvement: Assisted by Google Antigravity
- Models: Gemini Neon (High) [planning], Gemini Helium (High) [execution]
- Date: 2026-12-30
- Ref: GBK-aba45f39
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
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

from board import admin_cards as ac_mod  # noqa: E402
from board.oauth import _OAUTH_TOKENS  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402

WORKER_SH = REPO_DIR / "scripts" / "agent-worker.sh"
SANDBOX_SH = REPO_DIR / "scripts" / "worker-sandbox.sh"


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


def _write_exe(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestS14AdminGate(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)
        self.store.create_lane("backend", display_name="Backend")
        self.store.create_lane("ops", display_name="Ops", aliases=["sysops"])
        self.store.create_lane("docs", display_name="Docs")

        self.owner_tok = issue_token(["*"], harness="web-ui", label="owner", admin=True, human=True, path=self.tokens_path)["token"]
        self.admin_agent_tok = issue_token(["*"], harness="cli", label="admin-agent", admin=True, human=False, path=self.tokens_path)["token"]
        self.scoped_human_tok = issue_token(["ops"], harness="web-ui", label="lane-human", admin=False, human=True, approver_roles=["ops"], path=self.tokens_path)["token"]
        self.narrow_admin_human_tok = issue_token(["ops"], harness="web-ui", label="narrow-human", admin=True, human=True, approver_roles=["ops"], path=self.tokens_path)["token"]
        self.advisor_tok = issue_token(["*"], harness="cli", label="advisor", admin=False, human=False, advisor=True, path=self.tokens_path)["token"]
        self.worker_tok = issue_token(["backend", "ops", "docs"], harness="custom", label="worker-a", bound_worker_id="worker-a", path=self.tokens_path)["token"]
        self.other_tok = issue_token(["backend", "ops", "docs"], harness="custom", label="worker-b", bound_worker_id="worker-b", path=self.tokens_path)["token"]
        self.server_node_tok = issue_token(["backend", "ops"], harness="custom", label="server-node", bound_worker_id="server-node", path=self.tokens_path)["token"]
        self.oauth_tok = "abo_" + "f" * 32
        _OAUTH_TOKENS[self.oauth_tok] = {
            "identity": {"prefix": self.owner_tok[:12], "roles": ["*"], "harness": "mcp", "label": "oauth", "admin": True, "human": True},
            "expires_at": time.time() + 3600,
        }

        for wid in ("worker-a", "worker-b", "server-node"):
            self.store.worker_heartbeat(wid, "dev-box", "custom", roles=["backend", "ops", "docs"], status="idle")

        self.srv = AgentBoardServer(("127.0.0.1", 0), self.store, self.tokens_path, local_admin=True, local_human=True, scheduler_interval_sec=0)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        _OAUTH_TOKENS.pop(self.oauth_tok, None)
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def _clean_env(self, **extra: str) -> dict:
        env = {k: v for k, v in os.environ.items() if k not in ("AGENT_BOARD_URL", "AGENT_BOARD_TOKEN", "BOARD_CLI") and not k.startswith("WORKER_")}
        env.update(extra)
        return env

    def test_owner_only_needs_admin_gate_and_today(self) -> None:
        st, created = _http(self.base, "POST", "/api/tasks", {"title": "Restart daemon", "body": "Run systemctl restart", "role": "ops", "tier": "silent", "needs_admin": True}, token=self.worker_tok)
        self.assertEqual(st, 201, created)
        tid = created["task"]["id"]
        self.assertTrue(created["task"]["needs_admin"])
        self.assertTrue(created["task"]["admin_needs_approval"])
        self.assertEqual(created["task"]["admin_requested_origin"], "agent")

        # Unclaimable even though tier='silent' and even after regular /approve.
        _, claim0 = _http(self.base, "POST", "/api/tasks/next", {"roles": ["ops"], "worker_id": "worker-a"}, token=self.worker_tok)
        self.assertIsNone(claim0["task"])
        st, _ = _http(self.base, "POST", f"/api/tasks/{tid}/approve", {}, token=self.owner_tok)
        self.assertEqual(st, 200)
        _, claim1 = _http(self.base, "POST", "/api/tasks/next", {"roles": ["ops"], "worker_id": "worker-a"}, token=self.worker_tok)
        self.assertIsNone(claim1["task"])

        # Today shows approve_admin with "An agent asked." and owner-only can_approve.
        _, today_owner = _http(self.base, "GET", "/api/today", token=self.owner_tok)
        adm_items = [it for it in today_owner["top"] + today_owner["more"] if it["kind"] == "approve_admin"]
        self.assertEqual(len(adm_items), 1)
        self.assertIn("An agent asked.", adm_items[0]["why"])
        self.assertTrue(adm_items[0]["can_approve"])
        _, today_scoped = _http(self.base, "GET", "/api/today", token=self.scoped_human_tok)
        scoped_items = [it for it in today_scoped["top"] + today_scoped["more"] if it["kind"] == "approve_admin"]
        self.assertFalse(scoped_items[0]["can_approve"])

        # Reject every non-owner token on approve-admin and decline-admin.
        for bad_tok in (self.worker_tok, self.admin_agent_tok, "", self.scoped_human_tok, self.narrow_admin_human_tok, self.advisor_tok, self.oauth_tok):
            for verb in ("approve-admin", "decline-admin"):
                st, _ = _http(self.base, "POST", f"/api/tasks/{tid}/{verb}", {}, token=bad_tok)
                self.assertEqual(st, 403, f"Expected 403 for {verb} with token={bad_tok[:8]!r}")

        # Even if worker has standing admin policy, agent-created needs_admin still waits for owner.
        st, _ = _http(self.base, "POST", "/api/worker-profiles", {"worker_id": "worker-a", "admin_policy": {"allow_all_lanes": True, "allow_agent_origin": True}}, token=self.owner_tok)
        self.assertEqual(st, 201)
        _, claim2 = _http(self.base, "POST", "/api/tasks/next", {"roles": ["ops"], "worker_id": "worker-a"}, token=self.worker_tok)
        self.assertIsNone(claim2["task"])

        # Owner approves with domain-separated canonical full-card hash.
        st, app_res = _http(self.base, "POST", f"/api/tasks/{tid}/approve-admin", {"note": "looks safe"}, token=self.owner_tok)
        self.assertEqual(st, 200, app_res)
        self.assertEqual(app_res["admin_approval_state"], "approved")
        detail = self.store.get_task_detail(tid)["task"]
        expected_hash = ac_mod.compute_admin_approval_hash(detail, board_id=self.srv.board_id)
        self.assertEqual(app_res["admin_approval_hash"], expected_hash)
        # Verify domain separation (different from bare JSON hash).
        self.assertNotEqual(expected_hash, hashlib.sha256(b"agent-board:s13:v1\0{}").hexdigest())

        st, claim3 = _http(self.base, "POST", "/api/tasks/next", {"roles": ["ops"], "worker_id": "worker-a"}, token=self.worker_tok)
        self.assertEqual(st, 200)
        card = claim3["task"]
        self.assertEqual(card["id"], tid)
        self.assertTrue(card["admin_granted"])
        self.assertEqual(card["admin_policy_source"], "card_approval")
        self.assertGreaterEqual(card["admin_run_id"], 1)

        # Running card PATCH returns 409.
        st, _ = _http(self.base, "PATCH", f"/api/tasks/{tid}", {"title": "hijack"}, token=self.owner_tok)
        self.assertEqual(st, 409)

        # Decline blocks ready card and prevents claiming.
        _, decl_card = _http(self.base, "POST", "/api/tasks", {"title": "Risky root task", "role": "ops", "needs_admin": True}, token=self.worker_tok)
        st, dres = _http(self.base, "POST", f"/api/tasks/{decl_card['task']['id']}/decline-admin", {"reason": "Not needed"}, token=self.owner_tok)
        self.assertEqual(st, 200)
        self.assertEqual(dres["status"], "blocked")
        _, claim4 = _http(self.base, "POST", "/api/tasks/next", {"roles": ["ops"], "worker_id": "worker-a"}, token=self.worker_tok)
        self.assertIsNone(claim4["task"])

    def test_hash_invalidation_ttl_and_clear_guard(self) -> None:
        _, created = _http(self.base, "POST", "/api/tasks", {"title": "Root task", "body": "initial", "acceptance": "ok", "role": "ops", "repo": "org/repo", "branch_name": "fix/a", "needs_admin": True}, token=self.owner_tok)
        tid = created["task"]["id"]

        for field, val in (
            ("title", "Root task v2"), ("body", "modified"), ("acceptance", "done v2"),
            ("role", "backend"), ("repo", "org/other"), ("branch_name", "fix/b"), ("assigned_worker", "worker-a"),
        ):
            st, ar = _http(self.base, "POST", f"/api/tasks/{tid}/approve-admin", {}, token=self.owner_tok)
            self.assertEqual(st, 200)
            prev_epoch = ar["admin_approval_epoch"]
            st, _ = _http(self.base, "PATCH", f"/api/tasks/{tid}", {field: val}, token=self.worker_tok)
            self.assertEqual(st, 200, f"PATCH {field} failed")
            t = self.store.get_task_detail(tid)["task"]
            self.assertEqual(t["admin_approval_state"], "invalidated", f"{field} edit did not invalidate")
            self.assertEqual(t["admin_approval_epoch"], prev_epoch + 1)
            self.assertTrue(t["admin_needs_approval"])

        # Reassign via /assign invalidates too.
        _http(self.base, "POST", f"/api/tasks/{tid}/approve-admin", {}, token=self.owner_tok)
        st, _ = _http(self.base, "POST", f"/api/tasks/{tid}/assign", {"assigned_worker": "worker-b"}, token=self.owner_tok)
        self.assertEqual(st, 200)
        self.assertEqual(self.store.get_task_detail(tid)["task"]["admin_approval_state"], "invalidated")

        # Non-human cannot clear needs_admin.
        st, _ = _http(self.base, "PATCH", f"/api/tasks/{tid}", {"needs_admin": False}, token=self.worker_tok)
        self.assertEqual(st, 403)

        # Unblock invalidates approval.
        _http(self.base, "POST", f"/api/tasks/{tid}/approve-admin", {}, token=self.owner_tok)
        _http(self.base, "POST", f"/api/tasks/{tid}/block", {"kind": "needs_input", "reason": "pause"}, token=self.owner_tok)
        _http(self.base, "POST", f"/api/tasks/{tid}/unblock", {}, token=self.owner_tok)
        self.assertEqual(self.store.get_task_detail(tid)["task"]["admin_approval_state"], "invalidated")

        # Unarchive invalidates approval.
        _http(self.base, "POST", f"/api/tasks/{tid}/approve-admin", {}, token=self.owner_tok)
        _http(self.base, "POST", f"/api/tasks/{tid}/archive", {"reason": "park"}, token=self.owner_tok)
        _http(self.base, "POST", f"/api/tasks/{tid}/unarchive", {"status": "ready"}, token=self.owner_tok)
        self.assertEqual(self.store.get_task_detail(tid)["task"]["admin_approval_state"], "invalidated")

        # Expired approval (> 7 days) is unclaimable.
        _http(self.base, "POST", f"/api/tasks/{tid}/approve-admin", {}, token=self.owner_tok)
        conn = self.store._connect()
        try:
            conn.execute("UPDATE tasks SET admin_approved_at=? WHERE id=?", (int(time.time()) - ac_mod.ADMIN_APPROVAL_TTL_SEC - 60, tid))
            conn.commit()
        finally:
            conn.close()
        self.assertIsNone(self.store.claim_next(["*"], harness="custom", worker_id="worker-b"))

    def test_standing_admin_policy_locks_and_default_deny(self) -> None:
        # Default-deny: server-node has no admin policy.
        t_def = self.store.create_task("Default deny check", role="ops", origin="human")
        c_def = self.store.claim_next(["ops"], harness="custom", worker_id="server-node")
        self.assertEqual(c_def["id"], t_def["id"])
        self.assertFalse(c_def["admin_granted"])
        self.assertEqual(c_def["admin_policy_source"], "none")
        self.store.complete_task(t_def["id"], author="server-node", run_id=c_def["run_id"])

        # Non-owner tokens cannot set admin_policy.
        for bad_tok in (self.admin_agent_tok, self.worker_tok, "", self.scoped_human_tok, self.narrow_admin_human_tok, self.oauth_tok):
            st, _ = _http(self.base, "POST", "/api/worker-profiles", {"worker_id": "worker-a", "admin_policy": {"lanes": ["ops"]}}, token=bad_tok)
            self.assertEqual(st, 403, f"Expected 403 setting admin_policy with {bad_tok[:8]!r}")

        # Owner sets per-lane policy (alias 'sysops' resolves to 'ops'); auto-locks admin_policy.
        st, pres = _http(self.base, "POST", "/api/worker-profiles", {"worker_id": "worker-a", "admin_policy": {"lanes": ["sysops"]}}, token=self.owner_tok)
        self.assertEqual(st, 201, pres)
        self.assertIn("admin_policy", pres["profile"]["locked_by_human"])
        self.assertTrue(pres["profile"]["admin_policy"]["enabled"])
        self.assertFalse(pres["profile"]["admin_policy"]["allow_agent_origin"])

        # Non-owner cannot edit, clear, or delete profile with admin_policy.
        for bad_tok in (self.admin_agent_tok, "", self.narrow_admin_human_tok):
            st, _ = _http(self.base, "PATCH", "/api/worker-profiles/worker-a", {"admin_policy": {}}, token=bad_tok)
            self.assertEqual(st, 403)
            st, _ = _http(self.base, "DELETE", "/api/worker-profiles/worker-a", token=bad_tok)
            self.assertEqual(st, 403)

        # Matching lane + human origin -> standing_policy grant.
        t_ops = self.store.create_task("Ops human card", role="ops", origin="human")
        c_ops = self.store.claim_next(["ops"], harness="custom", worker_id="worker-a")
        self.assertEqual(c_ops["id"], t_ops["id"])
        self.assertTrue(c_ops["admin_granted"])
        self.assertEqual(c_ops["admin_policy_source"], "standing_policy")

        # Non-matching lane -> denied.
        t_doc = self.store.create_task("Docs human card", role="docs", origin="human")
        c_doc = self.store.claim_next(["docs"], harness="custom", worker_id="worker-a")
        self.assertEqual(c_doc["id"], t_doc["id"])
        self.assertFalse(c_doc["admin_granted"])

        # Agent-originated card does not inherit standing policy when allow_agent_origin=False.
        t_agent = self.store.create_task("Ops agent card", role="ops", origin="agent")
        c_agent = self.store.claim_next(["ops"], harness="custom", worker_id="worker-a")
        self.assertEqual(c_agent["id"], t_agent["id"])
        self.assertFalse(c_agent["admin_granted"])

        # Owner updates with allow_agent_origin=True and allow_all_lanes=True.
        st, _ = _http(self.base, "PATCH", "/api/workers/worker-a/profile", {"admin_policy": {"allow_all_lanes": True, "allow_agent_origin": True}}, token=self.owner_tok)
        self.assertEqual(st, 200)
        t_agent2 = self.store.create_task("Docs agent card", role="docs", origin="agent")
        c_agent2 = self.store.claim_next(["docs"], harness="custom", worker_id="worker-a")
        self.assertEqual(c_agent2["id"], t_agent2["id"])
        self.assertTrue(c_agent2["admin_granted"])
        self.assertEqual(c_agent2["admin_policy_source"], "standing_policy")

    def test_parsers_audit_runs_and_noc_n15(self) -> None:
        now_ts = int(time.time())
        sudo_dir = self.root / "sudo_io" / "00" / "00" / "01"
        sudo_dir.mkdir(parents=True)
        (sudo_dir / "log").write_text(f"{now_ts}:worker:root:root:/dev/pts/0:24:80\n/srv/app\n/usr/bin/systemctl restart demo?token=secret\n", encoding="utf-8")
        json_dir = self.root / "sudo_io" / "00" / "00" / "02"
        json_dir.mkdir(parents=True)
        (json_dir / "log.json").write_text(json.dumps({"timestamp": {"seconds": now_ts}, "submituser": "worker", "runuser": "root", "submitcwd": "/tmp", "runargv": ["/usr/bin/id"]}), encoding="utf-8")
        audit_log = self.root / "audit.log"
        hex_arg = "/etc/hosts".encode("utf-8").hex()
        audit_log.write_text(
            f'type=SYSCALL msg=audit({now_ts}.123:42): arch=c000003e uid=1000 euid=0 auid=1000\n'
            f'type=EXECVE msg=audit({now_ts}.123:42): argc=2 a0="cat" a1={hex_arg}\n',
            encoding="utf-8",
        )
        summary = ac_mod.collect_admin_audit_summary(sudo_io_dir=self.root / "sudo_io", auditd_log=audit_log, since_ts=now_ts - 5)
        self.assertTrue(summary["verified"])
        self.assertEqual(len(summary["entries"]), 3)
        self.assertNotIn("?token=secret", summary["command_summary"])
        self.assertIn("cat /etc/hosts", summary["command_summary"])
        self.assertTrue(ac_mod.is_verified_audit_ref(summary["audit_ref"]))

        # Unreadable/missing paths fail open safely with verified=False.
        empty_sum = ac_mod.collect_admin_audit_summary(sudo_io_dir=self.root / "missing-dir", auditd_log=self.root / "missing.log", since_ts=now_ts)
        self.assertFalse(empty_sum["verified"])
        self.assertEqual(empty_sum["audit_ref"], "")

        # Verified receipt -> N15 OK.
        t1 = self.store.create_task("Admin ok", role="ops", needs_admin=True, admin_requested_by="owner", admin_requested_origin="human")
        self.store.approve_admin(t1["id"], approver="owner", board_id=self.srv.board_id)
        c1 = self.store.claim_next(["ops"], harness="custom", worker_id="worker-a")
        st, r1 = _http(self.base, "POST", f"/api/tasks/{t1['id']}/admin-receipt", {"run_id": c1["run_id"], "worker_id": "worker-a", "outcome": "ok", "exit_code": 0, "command_summary": "systemctl status", "audit_ref": summary["audit_ref"]}, token=self.worker_tok)
        self.assertEqual(st, 200, r1)
        self.assertTrue(r1["verified"])
        # Duplicate receipt rejected (append-only).
        st, _ = _http(self.base, "POST", f"/api/tasks/{t1['id']}/admin-receipt", {"run_id": c1["run_id"], "worker_id": "worker-a", "outcome": "ok", "audit_ref": summary["audit_ref"]}, token=self.worker_tok)
        self.assertEqual(st, 409)
        self.store.complete_task(t1["id"], author="worker-a", run_id=c1["run_id"])
        st, n15_ok = _http(self.base, "GET", "/api/noc/n15", token=self.admin_agent_tok)
        self.assertEqual(st, 200)
        self.assertTrue(n15_ok["ok"])
        self.assertEqual(n15_ok["severity"], "ok")
        self.assertEqual(n15_ok["verified_runs"], 1)

        # Auth check on /api/admin-runs and /api/noc/n15.
        st, _ = _http(self.base, "GET", "/api/noc/n15", token=self.worker_tok)
        self.assertEqual(st, 403)
        st, _ = _http(self.base, "GET", f"/api/tasks/{t1['id']}/admin-runs", token=self.worker_tok)
        self.assertEqual(st, 200)
        st, _ = _http(self.base, "GET", "/api/admin-runs", token=self.advisor_tok)
        self.assertEqual(st, 200)

        # Missing receipt after completion -> N15 RED + Today health alert.
        t2 = self.store.create_task("Admin missing receipt", role="ops", needs_admin=True, admin_requested_by="owner", admin_requested_origin="human")
        self.store.approve_admin(t2["id"], approver="owner", board_id=self.srv.board_id)
        c2 = self.store.claim_next(["ops"], harness="custom", worker_id="worker-a")
        self.store.complete_task(t2["id"], author="worker-a", run_id=c2["run_id"])
        _, n15_red = _http(self.base, "GET", "/api/noc/n15", token=self.owner_tok)
        self.assertFalse(n15_red["ok"])
        self.assertEqual(n15_red["severity"], "red")
        self.assertEqual(n15_red["missing_receipt_count"], 1)
        _, today_res = _http(self.base, "GET", "/api/today", token=self.owner_tok)
        self.assertTrue(any(it["kind"] == "admin_audit_alert" for it in today_res["top"]))

        # Unverified receipt -> flagged in N15.
        t3 = self.store.create_task("Admin unverified receipt", role="ops", needs_admin=True, admin_requested_by="owner", admin_requested_origin="human")
        self.store.approve_admin(t3["id"], approver="owner", board_id=self.srv.board_id)
        c3 = self.store.claim_next(["ops"], harness="custom", worker_id="worker-a")
        st, r3 = _http(self.base, "POST", f"/api/tasks/{t3['id']}/admin-receipt", {"run_id": c3["run_id"], "worker_id": "worker-a", "outcome": "ok", "audit_ref": "missing"}, token=self.worker_tok)
        self.assertEqual(st, 200)
        self.assertEqual(r3["status"], "unverified")
        self.assertFalse(r3["verified"])
        _, n15_unv = _http(self.base, "GET", "/api/noc/n15", token=self.owner_tok)
        self.assertEqual(n15_unv["unverified_receipt_count"], 1)

    def test_worker_sandbox_bypass_and_receipt_submission(self) -> None:
        now_ts = int(time.time())
        sudo_dir = self.root / "w_sudo_io" / "01"
        sudo_dir.mkdir(parents=True)
        (sudo_dir / "log").write_text(f"{now_ts + 1}:worker:root:root:/dev/pts/0:24:80\n/tmp\n/usr/bin/true\n", encoding="utf-8")

        def run_worker(task_id: str, cap_file: Path, *, write_sudo_log: bool = False):
            sudo_line = (
                f'printf "%s:worker:root:root:/dev/pts/0:24:80\\n/tmp\\n/usr/bin/true\\n" "$(date +%s)" > "{sudo_dir / "log"}"; '
                if write_sudo_log
                else ""
            )
            probe = _write_exe(
                self.root / f"probe_{task_id}.py",
                f"import json, os, pathlib\n"
                f"nnp = [l for l in pathlib.Path('/proc/self/status').read_text().splitlines() if l.startswith('NoNewPrivs:')]\n"
                f"pathlib.Path({str(cap_file)!r}).write_text(json.dumps({{'has_tok': 'AGENT_BOARD_TOKEN' in os.environ, 'nnp': nnp[0] if nnp else ''}}))\n",
            )
            env = self._clean_env(
                HOME=str(self.root / "home"),
                AGENT_BOARD_CONFIG=str(self.root / "no-cfg.json"),
                XDG_CONFIG_HOME=str(self.root / "cfg"),
                XDG_STATE_HOME=str(self.root / "state"),
                XDG_RUNTIME_DIR=str(self.root),
                AGENT_BOARD_URL=self.base,
                AGENT_BOARD_TOKEN=self.worker_tok,
                WORKER_ID="worker-a",
                WORKER_HARNESS="custom",
                WORKER_ROLES="ops",
                WORKER_SANDBOX_MODE="setpriv",
                WORKER_SUDO_IO_DIR=str(self.root / "w_sudo_io"),
                MIN_MEM_MB="1",
                CUSTOM_AGENT_CMD=f'{sudo_line}{sys.executable} "{probe}"; "$BOARD_CLI" complete "$CARD_ID" --run-id "$RUN_ID" --evidence "ok"',
            )
            return subprocess.run(["bash", str(WORKER_SH)], env=env, capture_output=True, text=True, check=False)

        # 1) Non-admin card -> NoNewPrivs: 1 & token scrubbed.
        t_norm = self.store.create_task("Normal sandboxed card", role="ops", origin="human")
        cap_norm = self.root / "cap_norm.json"
        r_norm = run_worker(t_norm["id"], cap_norm)
        self.assertEqual(r_norm.returncode, 0, r_norm.stderr)
        cn = json.loads(cap_norm.read_text(encoding="utf-8"))
        self.assertFalse(cn["has_tok"])
        if shutil.which("setpriv"):
            self.assertIn("1", cn["nnp"], f"Expected NoNewPrivs: 1 on normal card, got {cn['nnp']!r}")

        # 2) S14-approved card -> bypasses NoNewPrivileges (still scrubs token) and submits receipt.
        t_adm = self.store.create_task("Approved admin card", role="ops", needs_admin=True, admin_requested_by="owner", admin_requested_origin="human")
        self.store.approve_admin(t_adm["id"], approver="owner", board_id=self.srv.board_id)
        cap_adm = self.root / "cap_adm.json"
        r_adm = run_worker(t_adm["id"], cap_adm, write_sudo_log=True)
        self.assertEqual(r_adm.returncode, 0, r_adm.stderr)
        ca = json.loads(cap_adm.read_text(encoding="utf-8"))
        self.assertFalse(ca["has_tok"])
        if shutil.which("setpriv"):
            self.assertIn("0", ca["nnp"], f"Expected NoNewPrivs: 0 on S14-approved card, got {ca['nnp']!r}")
        _, aruns = _http(self.base, "GET", f"/api/tasks/{t_adm['id']}/admin-runs", token=self.owner_tok)
        self.assertTrue(any(r["status"] == "completed" and r["audit_ref"].startswith("sudo-io:") for r in aruns["admin_runs"]), aruns)

        # 3) Review claim never bypasses S12 even if CARD_ADMIN_GRANTED=1 in environment.
        fake_cli = _write_exe(self.root / "fake_cli.sh", "#!/usr/bin/env bash\nexit 0\n")
        cap_rev = self.root / "cap_rev.json"
        rev_adapter = _write_exe(
            self.root / "rev_adapter.sh",
            f"#!/usr/bin/env bash\n{sys.executable} -c \"import pathlib; n=[l for l in pathlib.Path('/proc/self/status').read_text().splitlines() if l.startswith('NoNewPrivs:')]; pathlib.Path({str(cap_rev)!r}).write_text(n[0])\"\n",
        )
        r_rev = subprocess.run(
            ["bash", "-c", f'source "{SANDBOX_SH}"; run_adapter_sandboxed "{rev_adapter}" "{self.root}"'],
            env=self._clean_env(HOME=str(self.root / "home"), REPO_DIR=str(REPO_DIR), RUN_BOARD_CLI=str(fake_cli), WORKER_SANDBOX_MODE="setpriv", PYTHON_BIN=sys.executable, CARD_ID="t_rev", CLAIM_KIND="review", CARD_ADMIN_GRANTED="1"),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(r_rev.returncode, 0, r_rev.stderr)
        if shutil.which("setpriv"):
            self.assertIn("1", cap_rev.read_text(encoding="utf-8"))

    def test_line_budgets_and_shell_syntax(self) -> None:
        caps = {
            "board/admin_cards.py": 599,
            "board/store.py": 1800,
            "board/server.py": 1500,
            "board/profiles.py": 600,
            "board/install_routes.py": 449,
            "board/admin_routes.py": 600,
            "board/workflows.py": 600,
            "board/today.py": 600,
            "board/migrations.py": 499,
            "scripts/agent-worker.sh": 600,
            "scripts/worker-sandbox.sh": 349,
        }
        for rel, cap in caps.items():
            cnt = len((REPO_DIR / rel).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(cnt, cap, f"{rel} has {cnt} lines (ceiling {cap})")
        for sc in (WORKER_SH, SANDBOX_SH):
            r = subprocess.run(["bash", "-n", str(sc)], capture_output=True, text=True, check=False)
            self.assertEqual(r.returncode, 0, r.stderr)


if __name__ == "__main__":
    unittest.main()
