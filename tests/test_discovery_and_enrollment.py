"""Tests for board/discovery.py, server enrollment APIs, CLI discover/enroll, and auto-enroll worker flow."""

from __future__ import annotations

import json
import os
import stat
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

from board.discovery import (  # noqa: E402
    DiscoveryBeacon,
    discover_boards,
    is_private_client,
    probe_lan_beacons,
)
from board.server import AgentBoardServer  # noqa: E402
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402


def _http_req(
    base: str,
    method: str,
    path: str,
    body=None,
    token: str = "",
    extra_headers=None,
):
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode("utf-8")
    req = Request(base + path, data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except ValueError:
            payload = {"raw": raw}
        return exc.code, payload


class TestDiscoveryAndEnrollment(unittest.TestCase):
    def test_is_private_client_guardrails(self) -> None:
        self.assertTrue(is_private_client("127.0.0.1"))
        self.assertTrue(is_private_client("::1"))
        self.assertTrue(is_private_client("::ffff:127.0.0.1"))
        self.assertTrue(is_private_client("192.168.1.42"))
        self.assertTrue(is_private_client("10.10.0.5"))
        self.assertTrue(is_private_client("100.104.161.54"))  # Tailscale CGNAT
        self.assertTrue(is_private_client("fe80::1%eth0"))

        self.assertFalse(is_private_client("8.8.8.8"))
        self.assertFalse(is_private_client("203.0.113.9"))
        self.assertFalse(is_private_client("127.0.0.1", {"X-Forwarded-For": "203.0.113.9"}))
        self.assertFalse(is_private_client("127.0.0.1", {"CF-Connecting-IP": "1.2.3.4"}))
        self.assertTrue(is_private_client("203.0.113.9", {"X-Forwarded-For": "203.0.113.9"}, allow_remote=True))

    def test_udp_beacon_and_discover_boards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = BoardStore(root / "board.db")
            tokens_path = root / "tokens.json"
            srv = AgentBoardServer(
                ("127.0.0.1", 0),
                store,
                tokens_path,
                local_admin=False,
                board_name="lab-board",
                board_id="brd_testbeacon",
            )
            http_port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            beacon = DiscoveryBeacon(
                discovery_port=0,
                http_port=http_port,
                board_id="brd_testbeacon",
                board_name="lab-board",
                enrollment_enabled=True,
                bind_host="127.0.0.1",
            )
            self.assertTrue(beacon.start())
            try:
                hits = probe_lan_beacons(
                    discovery_port=beacon.bound_port,
                    timeout=0.5,
                    broadcast_addr="127.0.0.1",
                )
                self.assertEqual(len(hits), 1)
                self.assertEqual(hits[0]["board_name"], "lab-board")
                self.assertEqual(hits[0]["board_id"], "brd_testbeacon")
                self.assertEqual(hits[0]["url"], f"http://127.0.0.1:{http_port}")

                boards = discover_boards(
                    http_port=http_port,
                    discovery_port=beacon.bound_port,
                    include_localhost=True,
                    include_lan=True,
                    include_tailscale=True,
                    tailscale_peers=["127.0.0.1"],
                    lan_broadcast_addr="127.0.0.1",
                    timeout=0.5,
                )
                # Deduplicated by board_id, preferring localhost
                self.assertEqual(len(boards), 1)
                self.assertEqual(boards[0]["source"], "localhost")
                self.assertEqual(boards[0]["board_name"], "lab-board")
                self.assertTrue(boards[0]["enrollment_enabled"])
            finally:
                beacon.stop()
                srv.shutdown()
                srv.server_close()

    def test_enrollment_approve_deny_and_one_time_handoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = BoardStore(root / "board.db")
            store.create_lane("backend", display_name="Backend")
            store.create_lane("finance", display_name="Finance")
            tokens_path = root / "tokens.json"
            admin_tok = issue_token(["admin"], harness="cli", label="admin", admin=True, path=tokens_path)["token"]
            lane_tok = issue_token(["frontend"], harness="agy", label="fe", admin=False, path=tokens_path)["token"]

            srv = AgentBoardServer(("127.0.0.1", 0), store, tokens_path, local_admin=False, board_name="primary-board")
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                # 1. Proxied enrollment is rejected
                st_proxy, _ = _http_req(
                    base,
                    "POST",
                    "/api/workers/enroll",
                    {"worker_id": "rogue", "hostname": "internet"},
                    extra_headers={"X-Forwarded-For": "203.0.113.10"},
                )
                self.assertEqual(st_proxy, 403)

                # 2. Worker knocks without any token
                st_knock, knock = _http_req(
                    base,
                    "POST",
                    "/api/workers/enroll",
                    {
                        "worker_id": "dev-agy",
                        "hostname": "worker-host-1",
                        "harness": "agy",
                        "roles": ["general"],
                        "mem_avail_mb": 1024,
                    },
                )
                self.assertEqual(st_knock, 201)
                self.assertEqual(knock["status"], "pending")
                req_id = knock["request_id"]
                secret = knock["claim_secret"]
                self.assertTrue(req_id.startswith("enr_"))
                self.assertTrue(secret.startswith("ecs_"))
                self.assertIn("-", knock["code"])

                # 3. Non-admin token cannot view or approve pending requests
                st_forb, _ = _http_req(base, "GET", "/api/workers/pending", token=lane_tok)
                self.assertEqual(st_forb, 403)
                st_forb2, _ = _http_req(base, "POST", f"/api/workers/pending/{req_id}/approve", {}, token=lane_tok)
                self.assertEqual(st_forb2, 403)

                # 4. Admin sees pending request without claim_secret
                st_pend, pend = _http_req(base, "GET", "/api/workers/pending", token=admin_tok)
                self.assertEqual(st_pend, 200)
                self.assertEqual(len(pend["pending"]), 1)
                self.assertEqual(pend["pending"][0]["worker_id"], "dev-agy")
                self.assertNotIn("claim_secret", pend["pending"][0])
                self.assertNotIn("claim_secret_hash", pend["pending"][0])

                # 5. Wrong claim_secret is rejected on poll
                st_bad, _ = _http_req(base, "POST", f"/api/workers/enroll/{req_id}/poll", {"claim_secret": "ecs_wrong"})
                self.assertEqual(st_bad, 403)

                # 6. Pending poll before approval returns pending
                st_wait, wait_res = _http_req(base, "POST", f"/api/workers/enroll/{req_id}/poll", {"claim_secret": secret})
                self.assertEqual(st_wait, 200)
                self.assertEqual(wait_res["status"], "pending")

                # 7. Admin approves and assigns backend + general fallback
                st_app, app_res = _http_req(
                    base,
                    "POST",
                    f"/api/workers/pending/{req_id}/approve",
                    {"roles": ["backend"], "fallbacks": ["general"], "harness": "agy"},
                    token=admin_tok,
                )
                self.assertEqual(st_app, 200)
                self.assertTrue(app_res["ok"])
                self.assertNotIn("token", app_res)
                self.assertTrue(app_res["token_prefix"].startswith("abt_"))

                # 8. Worker polls and receives token ONCE
                st_got, got = _http_req(base, "POST", f"/api/workers/enroll/{req_id}/poll", {"claim_secret": secret})
                self.assertEqual(st_got, 200)
                self.assertEqual(got["status"], "approved")
                minted_tok = got["token"]
                self.assertTrue(minted_tok.startswith("abt_"))
                self.assertEqual(got["roles"], ["backend"])
                self.assertEqual(got["fallbacks"], ["general"])

                # 9. Replay poll fails (404 — purged from server memory after one-time delivery)
                st_replay, _ = _http_req(base, "POST", f"/api/workers/enroll/{req_id}/poll", {"claim_secret": secret})
                self.assertEqual(st_replay, 404)

                # 10. Newly enrolled worker starts paused (S11); unpause to claim.
                t_back = store.create_task("Backend job", role="backend")
                store.create_task("Finance job", role="finance")
                st_paused_claim, paused_res = _http_req(base, "POST", "/api/tasks/next", {"roles": ["backend"], "worker_id": "dev-agy"}, token=minted_tok)
                self.assertEqual(st_paused_claim, 200)
                self.assertIsNone(paused_res["task"])
                st_unpause, unpaused_w = _http_req(base, "POST", "/api/workers/dev-agy/config", {"paused": False}, token=admin_tok)
                self.assertEqual(st_unpause, 200)
                self.assertFalse(unpaused_w["worker"]["paused"])
                st_claim, claim_res = _http_req(base, "POST", "/api/tasks/next", {"roles": ["backend"], "worker_id": "dev-agy"}, token=minted_tok)
                self.assertEqual(st_claim, 200)
                self.assertEqual(claim_res["task"]["id"], t_back["id"])
                st_fin, _ = _http_req(base, "POST", "/api/tasks/next", {"roles": ["finance"], "worker_id": "dev-agy"}, token=minted_tok)
                self.assertEqual(st_fin, 403)

                # 11. Verify enrolled worker token is strictly non-admin and non-human (v0.5.0 security invariant)
                st_me, me_res = _http_req(base, "GET", "/api/me", token=minted_tok)
                self.assertEqual(st_me, 200)
                self.assertFalse(me_res["identity"].get("admin"))
                self.assertFalse(me_res["identity"].get("human"))

                # 12. Deny lifecycle
                st_k2, k2 = _http_req(base, "POST", "/api/workers/enroll", {"worker_id": "unwanted-box"})
                self.assertEqual(st_k2, 201)
                st_deny, _ = _http_req(
                    base,
                    "POST",
                    f"/api/workers/pending/{k2['request_id']}/deny",
                    {"reason": "Not authorized"},
                    token=admin_tok,
                )
                self.assertEqual(st_deny, 200)
                st_dpoll, dpoll = _http_req(
                    base,
                    "POST",
                    f"/api/workers/enroll/{k2['request_id']}/poll",
                    {"claim_secret": k2["claim_secret"]},
                )
                self.assertEqual(st_dpoll, 200)
                self.assertEqual(dpoll["status"], "denied")
                self.assertIn("Not authorized", dpoll["reason"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_auto_approve_and_disabled_enrollment_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = BoardStore(root / "board.db")
            store.create_lane("ops", display_name="Ops")
            tokens_path = root / "tokens.json"

            # Auto-approve mode
            srv_auto = AgentBoardServer(
                ("127.0.0.1", 0),
                store,
                tokens_path,
                local_admin=False,
                auto_approve_enrollment=True,
            )
            base_auto = f"http://127.0.0.1:{srv_auto.server_address[1]}"
            t1 = threading.Thread(target=srv_auto.serve_forever, daemon=True)
            t1.start()
            try:
                st, res = _http_req(
                    base_auto,
                    "POST",
                    "/api/workers/enroll",
                    {"worker_id": "auto-box", "hostname": "auto-host", "roles": ["ops"]},
                )
                self.assertEqual(st, 200)
                self.assertEqual(res["status"], "approved")
                self.assertTrue(res["paused"])
                self.assertTrue(res["paused_for_claims"])
                self.assertTrue(res["token"].startswith("abt_"))
                # Verify token works immediately
                st_me, me = _http_req(base_auto, "GET", "/api/me", token=res["token"])
                self.assertEqual(st_me, 200)
                self.assertEqual(me["identity"]["roles"], ["ops"])
            finally:
                srv_auto.shutdown()
                srv_auto.server_close()

            # Disabled enrollment mode
            srv_off = AgentBoardServer(
                ("127.0.0.1", 0),
                store,
                tokens_path,
                local_admin=False,
                enrollment_enabled=False,
            )
            base_off = f"http://127.0.0.1:{srv_off.server_address[1]}"
            t2 = threading.Thread(target=srv_off.serve_forever, daemon=True)
            t2.start()
            try:
                st_h, h = _http_req(base_off, "GET", "/health")
                self.assertEqual(st_h, 200)
                self.assertFalse(h["enrollment_enabled"])
                st_no, _ = _http_req(base_off, "POST", "/api/workers/enroll", {"worker_id": "blocked-box"})
                self.assertEqual(st_no, 403)
            finally:
                srv_off.shutdown()
                srv_off.server_close()

    def test_worker_zero_token_auto_enroll_and_claim_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = BoardStore(root / "board.db")
            store.create_lane("backend", display_name="Backend")
            tokens_path = root / "tokens.json"
            admin_tok = issue_token(["admin"], harness="cli", label="admin", admin=True, path=tokens_path)["token"]
            srv = AgentBoardServer(("127.0.0.1", 0), store, tokens_path, local_admin=False, board_name="central")
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                task = store.create_task("Auto-enrolled worker task", role="backend", priority=3)
                cfg_file = root / "cfg/agent-board/worker.json"

                env = os.environ.copy()
                env["HOME"] = str(root / "home")
                env["XDG_CONFIG_HOME"] = str(root / "cfg")
                env["XDG_STATE_HOME"] = str(root / "state")
                env["XDG_RUNTIME_DIR"] = str(root)
                env["AGENT_BOARD_CONFIG"] = str(cfg_file)
                env["AGENT_BOARD_URL"] = base
                env.pop("AGENT_BOARD_TOKEN", None)
                env.pop("AGENT_BOARD_DB", None)
                env["WORKER_ID"] = "fresh-box"
                env["WORKER_HARNESS"] = "custom"
                env["WORKER_ROLES"] = "general"
                env["MIN_MEM_MB"] = "1"
                env["CUSTOM_AGENT_CMD"] = '"$BOARD_CLI" complete "$CARD_ID" --run-id "$RUN_ID" --evidence "auto-enrolled ok"'

                # Tick 1: worker has no token -> knocks and exits 0 waiting for approval
                r1 = subprocess.run(
                    ["bash", str(REPO_DIR / "scripts/agent-worker.sh")],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(r1.returncode, 0, r1.stderr + r1.stdout)
                self.assertIn("waiting for board approval", r1.stdout.lower())
                self.assertFalse(cfg_file.exists())

                pending_file = cfg_file.parent / "enroll-pending.json"
                self.assertTrue(pending_file.is_file())
                self.assertEqual(stat.S_IMODE(pending_file.stat().st_mode), 0o600)

                # Admin approves in UI / API and assigns backend role
                st_p, pend = _http_req(base, "GET", "/api/workers/pending", token=admin_tok)
                self.assertEqual(st_p, 200)
                self.assertEqual(len(pend["pending"]), 1)
                req_id = pend["pending"][0]["request_id"]
                st_a, _ = _http_req(
                    base,
                    "POST",
                    f"/api/workers/pending/{req_id}/approve",
                    {"roles": ["backend"], "harness": "custom"},
                    token=admin_tok,
                )
                self.assertEqual(st_a, 200)

                # Tick 2: worker picks up token, writes 0600 worker.json, and stays paused (S11)
                r2 = subprocess.run(
                    ["bash", str(REPO_DIR / "scripts/agent-worker.sh")],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(r2.returncode, 0, r2.stderr + r2.stdout)
                self.assertTrue(cfg_file.is_file())
                self.assertEqual(stat.S_IMODE(cfg_file.stat().st_mode), 0o600)
                self.assertFalse(pending_file.exists())
                saved_cfg = json.loads(cfg_file.read_text(encoding="utf-8"))
                self.assertTrue(saved_cfg["token"].startswith("abt_"))
                self.assertEqual(saved_cfg["roles"], ["backend"])
                self.assertEqual(store.get_task_detail(task["id"])["task"]["status"], "ready")

                # Admin unpauses newly enrolled worker -> Tick 3 claims and completes the task
                st_unp, _ = _http_req(base, "POST", "/api/workers/fresh-box/config", {"paused": False}, token=admin_tok)
                self.assertEqual(st_unp, 200)
                r3 = subprocess.run(
                    ["bash", str(REPO_DIR / "scripts/agent-worker.sh")],
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(r3.returncode, 0, r3.stderr + r3.stdout)
                self.assertEqual(store.get_task_detail(task["id"])["task"]["status"], "done")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_worker_install_auto_enroll_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_home = root / "home"
            fake_bin = root / "bin"
            fake_home.mkdir()
            fake_bin.mkdir()
            for cmd in ("systemctl", "loginctl"):
                shim = fake_bin / cmd
                shim.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
                shim.chmod(0o755)

            env = os.environ.copy()
            env["HOME"] = str(fake_home)
            env["XDG_CONFIG_HOME"] = str(fake_home / ".config")
            env["XDG_DATA_HOME"] = str(fake_home / ".local/share")
            env["XDG_STATE_HOME"] = str(fake_home / ".local/state")
            env["PATH"] = f"{fake_bin}:/usr/bin:/bin"
            env.pop("XDG_RUNTIME_DIR", None)
            env.pop("DBUS_SESSION_BUS_ADDRESS", None)

            res = subprocess.run(
                [
                    "bash",
                    str(REPO_DIR / "worker-install.sh"),
                    "--auto-enroll",
                    "--worker-id",
                    "lan-worker",
                    "--role",
                    "backend",
                    "--harness",
                    "agy",
                ],
                env=env,
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            cfg = json.loads((fake_home / ".config/agent-board/worker.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["worker_id"], "lan-worker")
            self.assertEqual(cfg["board_url"], "")
            self.assertEqual(cfg["token"], "")
            self.assertIn("auto-enroll mode", res.stdout.lower())

    def test_https_join_code_single_use_and_non_human_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = BoardStore(root / "board.db")
            store.create_lane("backend", display_name="Backend")
            store.create_lane("ops", display_name="Ops")
            tokens_path = root / "tokens.json"
            admin_tok = issue_token(["admin"], harness="cli", label="admin", admin=True, path=tokens_path)["token"]
            lane_tok = issue_token(["backend"], harness="agy", label="w1", admin=False, path=tokens_path)["token"]
            srv = AgentBoardServer(("127.0.0.1", 0), store, tokens_path, local_admin=False, board_name="tunnel-board")
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                # Non-admin cannot create join codes
                st_forb, _ = _http_req(base, "POST", "/api/workers/join-codes", {"roles": "backend"}, token=lane_tok)
                self.assertEqual(st_forb, 403)

                # Admin creates a one-time worker join code
                st_jc, jc = _http_req(
                    base,
                    "POST",
                    "/api/workers/join-codes",
                    {"roles": "backend", "fallbacks": "general", "harness": "agy", "label": "gateway"},
                    token=admin_tok,
                )
                self.assertEqual(st_jc, 201)
                code = jc["code"]
                self.assertTrue(code.startswith("JOIN-"))

                # List join codes hides secret code
                st_list, listed = _http_req(base, "GET", "/api/workers/join-codes", token=admin_tok)
                self.assertEqual(st_list, 200)
                self.assertEqual(len(listed["join_codes"]), 1)
                self.assertNotIn("code", listed["join_codes"][0])

                # Redeem join code THROUGH a simulated reverse proxy (X-Forwarded-For / CF-Connecting-IP)
                st_red, red = _http_req(
                    base,
                    "POST",
                    "/api/workers/enroll",
                    {"worker_id": "gateway", "hostname": "edge-node", "join_code": code},
                    extra_headers={"X-Forwarded-For": "198.51.100.12", "CF-Connecting-IP": "198.51.100.12"},
                )
                self.assertEqual(st_red, 200)
                self.assertEqual(red["status"], "approved")
                self.assertTrue(red["token"].startswith("abt_"))
                self.assertEqual(red["roles"], ["backend"])
                self.assertEqual(red["fallbacks"], ["general"])

                # Replay of same join code is rejected (single-use)
                st_rep, _ = _http_req(
                    base,
                    "POST",
                    "/api/workers/enroll",
                    {"worker_id": "gateway-2", "join_code": code},
                    extra_headers={"X-Forwarded-For": "198.51.100.12"},
                )
                self.assertEqual(st_rep, 403)

                # Verify minted token is strictly non-admin and non-human
                st_me, me = _http_req(base, "GET", "/api/me", token=red["token"])
                self.assertEqual(st_me, 200)
                self.assertFalse(me["identity"].get("admin"))
                self.assertFalse(me["identity"].get("human"))

                # Admin can also create & revoke an unused join code
                st_jc2, jc2 = _http_req(base, "POST", "/api/workers/join-codes", {"roles": "ops"}, token=admin_tok)
                self.assertEqual(st_jc2, 201)
                st_rev, _ = _http_req(base, "DELETE", f"/api/workers/join-codes/{jc2['id']}", token=admin_tok)
                self.assertEqual(st_rev, 200)
                st_use_rev, _ = _http_req(base, "POST", "/api/workers/enroll", {"worker_id": "x", "join_code": jc2["code"]})
                self.assertEqual(st_use_rev, 403)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
