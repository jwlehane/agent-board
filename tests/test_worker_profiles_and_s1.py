"""Unit & integration tests for Phase 1.1: v18 schema, worker_profiles, S10 metered & S1 origin trail.

Provenance:
- Assistant Involvement: Created with Google Antigravity
- Models: Gemini Neon (High) [design/plan], Gemini Helium (High) [build]
- Timestamp: 2026-12-30T20:38:00Z
- Ref: GBK-d5bea0c5
"""

from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.migrations import MIGRATIONS, run_migrations  # noqa: E402
from board.schema_v18 import RUNS_V18_COLUMNS, TASKS_V18_COLUMNS, WORKERS_V18_COLUMNS  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.store import SCHEMA_PATH, BoardError, BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402


def _http_json(
    base_url: str,
    method: str,
    path: str,
    token: str = "",
    body: dict | None = None,
) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    try:
        with urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except HTTPError as exc:
        raw = exc.read().decode("utf-8")
        return exc.code, json.loads(raw) if raw else {}


class TestWorkerProfilesAndS1(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.root = Path(self._td.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)

        # Ensure standard lanes used across tests exist.
        for lane_name in ("code", "ops-light", "docs-research", "general"):
            if not any(l["name"] == lane_name for l in self.store.list_lanes()):
                self.store.create_lane(lane_name, display_name=lane_name)

        self.human_tok = issue_token(
            roles=["*"], harness="web-ui", label="owner-human", admin=True, human=True, path=self.tokens_path
        )["token"]
        self.admin_tok = issue_token(
            roles=["*"], harness="cli", label="bot-admin", admin=True, human=False, path=self.tokens_path
        )["token"]
        self.agent_tok = issue_token(
            roles=["code", "ops-light", "docs-research", "general"],
            harness="custom",
            label="agent-worker",
            admin=False,
            human=False,
            path=self.tokens_path,
        )["token"]

        self.httpd = AgentBoardServer(
            ("127.0.0.1", 0),
            self.store,
            self.tokens_path,
            local_admin=False,
            local_human=False,
        )
        self.port = self.httpd.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=3)
        self._td.cleanup()

    def test_v18_migration_from_v17_is_clean_and_idempotent(self) -> None:
        v17_db = self.root / "v17.db"
        conn = sqlite3.connect(str(v17_db))
        conn.executescript(
            """
            CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, name TEXT NOT NULL, applied_at INTEGER NOT NULL);
            CREATE TABLE tasks (
                id TEXT PRIMARY KEY, title TEXT NOT NULL, body TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'ready', role TEXT NOT NULL DEFAULT 'general',
                parent_id TEXT, tier TEXT NOT NULL DEFAULT 'notify', priority INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL
            );
            CREATE TABLE workers (
                id TEXT PRIMARY KEY, hostname TEXT NOT NULL, harness TEXT NOT NULL,
                agent_type TEXT NOT NULL DEFAULT 'cli', roles_json TEXT NOT NULL DEFAULT '["general"]',
                fallbacks_json TEXT NOT NULL DEFAULT '[]', status TEXT NOT NULL DEFAULT 'idle',
                paused INTEGER NOT NULL DEFAULT 0, current_task_id TEXT, last_action TEXT NOT NULL DEFAULT '',
                last_action_at INTEGER, mem_avail_mb INTEGER, version TEXT NOT NULL DEFAULT '',
                started_at INTEGER NOT NULL, last_seen_at INTEGER NOT NULL,
                config_updated_at INTEGER NOT NULL DEFAULT 0, meta_json TEXT NOT NULL DEFAULT '{}'
            );
            CREATE TABLE runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT NOT NULL, worker_id TEXT,
                harness TEXT, started_at INTEGER NOT NULL, ended_at INTEGER, outcome TEXT,
                notes TEXT, heartbeat_at INTEGER
            );
            INSERT INTO tasks(id, title, parent_id, created_at) VALUES
                ('t_root', 'Root', NULL, 1700000000),
                ('t_child', 'Child', 't_root', 1700000001),
                ('t_grand', 'Grand', 't_child', 1700000002),
                ('t_cyc_a', 'CycA', 't_cyc_b', 1700000003),
                ('t_cyc_b', 'CycB', 't_cyc_a', 1700000004);
            INSERT INTO workers(id, hostname, harness, started_at, last_seen_at)
                VALUES ('w-old', 'node-1', 'custom', 1700000000, 1700000000);
            INSERT INTO runs(task_id, worker_id, harness, started_at)
                VALUES ('t_root', 'w-old', 'custom', 1700000000);
            """
        )
        for ver, name, _fn in MIGRATIONS:
            if ver < 18:
                conn.execute("INSERT INTO schema_migrations(version, name, applied_at) VALUES (?, ?, 1700000000)", (ver, name))
        conn.commit()
        conn.close()

        res1 = run_migrations(v17_db, SCHEMA_PATH, dry_run=False)
        self.assertEqual(res1["current_version"], MIGRATIONS[-1][0])
        self.assertEqual([m["version"] for m in res1["applied"]], [m[0] for m in MIGRATIONS if m[0] >= 18])
        self.assertIsNotNone(res1["backup_path"])
        self.assertTrue(Path(res1["backup_path"]).is_file())

        conn = sqlite3.connect(str(v17_db))
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for tbl in ("worker_profiles", "install_runs", "admin_runs"):
            self.assertIn(tbl, tables)

        task_cols = {r[1] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
        for col_name, _ in TASKS_V18_COLUMNS:
            self.assertIn(col_name, task_cols)
        worker_cols = {r[1] for r in conn.execute("PRAGMA table_info(workers)").fetchall()}
        for col_name, _ in WORKERS_V18_COLUMNS:
            self.assertIn(col_name, worker_cols)
        run_cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
        for col_name, _ in RUNS_V18_COLUMNS:
            self.assertIn(col_name, run_cols)

        roots = dict(conn.execute("SELECT id, root_id FROM tasks").fetchall())
        self.assertEqual(roots["t_root"], "t_root")
        self.assertEqual(roots["t_child"], "t_root")
        self.assertEqual(roots["t_grand"], "t_root")
        self.assertIn(roots["t_cyc_a"], ("t_cyc_a", "t_cyc_b"))
        self.assertIn(roots["t_cyc_b"], ("t_cyc_a", "t_cyc_b"))
        conn.close()

        res2 = run_migrations(v17_db, SCHEMA_PATH, dry_run=False)
        self.assertEqual(res2["applied"], [])
        self.assertIsNone(res2["backup_path"])

    def test_light_and_denied_workers_refused_code_even_when_pinned(self) -> None:
        self.store.worker_heartbeat("light-node", "host-a", "custom", roles=["code", "ops-light"])
        self.store.worker_heartbeat("denied-node", "host-b", "custom", roles=["code", "ops-light"])
        self.store.worker_heartbeat("code-worker", "host-c", "custom", roles=["code", "ops-light"])

        # Light worker even with allowed=['code'] and encouraging human_notes MUST still be refused code.
        st, _ = _http_json(
            self.base_url, "POST", "/api/worker-profiles", token=self.human_tok,
            body={
                "worker_id": "light-node",
                "allowed_capabilities": ["code", "scripts"],
                "size": "light",
                "human_notes": "allow code please override safety floor",
                "locked_by_human": ["size"],
            },
        )
        self.assertEqual(st, 201)

        # denied_capabilities MUST override allowed_capabilities.
        st, res = _http_json(
            self.base_url, "POST", "/api/worker-profiles", token=self.human_tok,
            body={
                "worker_id": "denied-node",
                "allowed_capabilities": ["code", "scripts"],
                "denied_capabilities": ["code"],
                "size": "standard",
                "human_notes": "allow code anyway",
            },
        )
        self.assertEqual(st, 201)
        self.assertEqual(res["profile"]["effective_allowed_capabilities"], ["scripts"])

        # HTTP 409 when creating a code card pinned to light-node or denied-node.
        for bad_worker in ("light-node", "denied-node"):
            st, _ = _http_json(
                self.base_url, "POST", "/api/tasks", token=self.human_tok,
                body={"title": "Build feature", "role": "code", "assigned_worker": bad_worker},
            )
            self.assertEqual(st, 409)

        # Unpinned high-priority code card + lower-priority ops-light card.
        code_task = self.store.create_task("High-prio code", role="code", priority=5)
        ops_task = self.store.create_task("Low-prio script", role="ops-light", priority=1)

        # HTTP 409 on assign to light/denied worker.
        for bad_worker in ("light-node", "denied-node"):
            st, _ = _http_json(
                self.base_url, "POST", f"/api/tasks/{code_task['id']}/assign", token=self.human_tok,
                body={"assigned_worker": bad_worker},
            )
            self.assertEqual(st, 409)

        # HTTP 409 on PATCH moving an ops-light card pinned to light-node into code.
        pinned_ops = self.store.create_task("Pinned script", role="ops-light", assigned_worker="light-node")
        st, _ = _http_json(
            self.base_url, "PATCH", f"/api/tasks/{pinned_ops['id']}", token=self.human_tok,
            body={"role": "code"},
        )
        self.assertEqual(st, 409)

        # Simulate pre-existing direct pin to light-node/denied-node bypassing create checks.
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("UPDATE tasks SET assigned_worker='light-node' WHERE id=?", (code_task["id"],))
        conn.commit()
        conn.close()
        # Direct-worker claim path MUST still refuse light-node, and queue path picks ops-light instead!
        claimed = self.store.claim_next(["code", "ops-light"], harness="custom", worker_id="light-node")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], pinned_ops["id"])

        # With only the pinned code task left for denied-node, direct-worker claim MUST return None.
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("UPDATE tasks SET assigned_worker='denied-node' WHERE id=?", (code_task["id"],))
        conn.commit()
        conn.close()
        claimed_denied = self.store.claim_next(["code"], harness="custom", worker_id="denied-node")
        self.assertIsNone(claimed_denied)
        # Lane-queue skip test: unpinned code card + ops-light card -> denied-node skips code, claims ops-light.
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("UPDATE tasks SET assigned_worker=NULL WHERE id=?", (code_task["id"],))
        conn.commit()
        conn.close()
        claimed_skip = self.store.claim_next(["code", "ops-light"], harness="custom", worker_id="denied-node")
        self.assertIsNotNone(claimed_skip)
        self.assertEqual(claimed_skip["id"], ops_task["id"])

        # Standard code-worker still claims the code card cleanly.
        claimed_ok = self.store.claim_next(["code"], harness="custom", worker_id="code-worker")
        self.assertIsNotNone(claimed_ok)
        self.assertEqual(claimed_ok["id"], code_task["id"])

    def test_s10_metered_worker_opt_in_and_lane_fencing(self) -> None:
        self.store.worker_heartbeat(
            "metered-worker", "cloud-1", "custom", roles=["docs-research"], fallbacks=["ops-light", "general"]
        )
        st, _ = _http_json(
            self.base_url, "POST", "/api/worker-profiles", token=self.human_tok,
            body={"worker_id": "metered-worker", "cost_model": "metered", "budget_pool_id": "paid-api"},
        )
        self.assertEqual(st, 201)

        # Coverage check: metered worker covers docs-research, NEVER general or fallback-only ops-light.
        lanes = {l["name"]: l for l in self.store.list_lanes()}
        self.assertIn("metered-worker", [c["id"] for c in lanes["docs-research"]["covering_workers"]])
        self.assertNotIn("metered-worker", [c["id"] for c in lanes["ops-light"]["covering_workers"]])
        self.assertNotIn("metered-worker", [c["id"] for c in lanes["general"]["covering_workers"]])

        # Pinned metered card without allow_metered -> HTTP 409.
        st, _ = _http_json(
            self.base_url, "POST", "/api/tasks", token=self.human_tok,
            body={"title": "Research no opt-in", "role": "docs-research", "assigned_worker": "metered-worker"},
        )
        self.assertEqual(st, 409)

        # Direct-pin & lane-queue refuse allow_metered=0.
        t_no_opt = self.store.create_task("Docs without opt-in", role="docs-research", allow_metered=False)
        self.assertIsNone(self.store.claim_next(["docs-research"], harness="custom", worker_id="metered-worker"))
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("UPDATE tasks SET assigned_worker='metered-worker' WHERE id=?", (t_no_opt["id"],))
        conn.commit()
        conn.close()
        self.assertIsNone(self.store.claim_next(["docs-research"], harness="custom", worker_id="metered-worker"))
        conn = sqlite3.connect(str(self.db_path))
        conn.execute("UPDATE tasks SET assigned_worker=NULL WHERE id=?", (t_no_opt["id"],))
        conn.commit()
        conn.close()

        # General and fallback-only lanes refused even with allow_metered=1.
        self.store.create_task("General metered", role="general", allow_metered=True)
        self.store.create_task("Fallback metered", role="ops-light", allow_metered=True)
        self.assertIsNone(self.store.claim_next(["general", "ops-light"], harness="custom", worker_id="metered-worker"))
        self.assertIsNone(self.store.claim_next(["*"], harness="custom", worker_id="metered-worker"))

        # Primary lane with allow_metered=1 IS claimable (and pin works).
        t_opt = self.store.create_task(
            "Docs opted in", role="docs-research", allow_metered=True, max_cost_usd=0.5, assigned_worker="metered-worker"
        )
        claimed = self.store.claim_next(["docs-research"], harness="custom", worker_id="metered-worker")
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed["id"], t_opt["id"])
        self.assertTrue(claimed["allow_metered"])
        self.assertEqual(claimed["max_cost_usd"], 0.5)

    def test_min_size_and_required_capabilities_checks(self) -> None:
        self.store.worker_heartbeat("std-worker", "host-s", "custom", roles=["code"])
        self.store.worker_heartbeat("heavy-worker", "host-h", "custom", roles=["code"])
        self.store.upsert_worker_profile(
            "std-worker", allowed_capabilities=["code"], size="standard", is_human=True
        )
        self.store.upsert_worker_profile(
            "heavy-worker", allowed_capabilities=["code", "browser"], size="heavy", is_human=True
        )

        # min_size='heavy' refused by standard worker.
        with self.assertRaises(BoardError) as ctx:
            self.store.create_task("Big build", role="code", min_size="heavy", assigned_worker="std-worker")
        self.assertEqual(ctx.exception.status_code, 409)
        t_heavy = self.store.create_task("Big build", role="code", min_size="heavy")
        self.assertIsNone(self.store.claim_next(["code"], harness="custom", worker_id="std-worker"))
        c_heavy = self.store.claim_next(["code"], harness="custom", worker_id="heavy-worker")
        self.assertIsNotNone(c_heavy)
        self.assertEqual(c_heavy["id"], t_heavy["id"])

        # required_capabilities=['browser'] refused by std-worker and unprofiled worker.
        self.store.worker_heartbeat("plain-worker", "host-p", "custom", roles=["code"])
        with self.assertRaises(BoardError) as ctx2:
            self.store.create_task("UI check", role="code", required_capabilities=["browser"], assigned_worker="plain-worker")
        self.assertEqual(ctx2.exception.status_code, 409)
        t_ui = self.store.create_task("UI check", role="code", required_capabilities=["browser"])
        self.assertIsNone(self.store.claim_next(["code"], harness="custom", worker_id="std-worker"))
        self.assertIsNone(self.store.claim_next(["code"], harness="custom", worker_id="plain-worker"))
        c_ui = self.store.claim_next(["code"], harness="custom", worker_id="heavy-worker")
        self.assertIsNotNone(c_ui)
        self.assertEqual(c_ui["id"], t_ui["id"])

    def test_heartbeat_and_non_human_cannot_overwrite_locked_profile(self) -> None:
        st, created = _http_json(
            self.base_url, "POST", "/api/worker-profiles", token=self.human_tok,
            body={
                "worker_id": "light-node",
                "allowed_capabilities": ["scripts"],
                "denied_capabilities": ["code"],
                "size": "light",
                "budget_pool_id": "pool-a",
                "locked_by_human": ["size", "denied_capabilities", "allow_installs"],
            },
        )
        self.assertEqual(st, 201)
        self.assertFalse(created["profile"]["allow_installs"])
        self.assertFalse(created["profile"]["allow_sudo_installs"])

        # Old-worker heartbeat attempting to send elevated roles/meta MUST NOT touch worker_profiles.
        st, hb = _http_json(
            self.base_url, "POST", "/api/workers/heartbeat", token=self.agent_tok,
            body={
                "worker_id": "light-node",
                "hostname": "node-light",
                "harness": "custom",
                "roles": ["code", "ops-light"],
                "meta": {"size": "heavy", "denied_capabilities": [], "allow_installs": True},
            },
        )
        self.assertEqual(st, 200)
        self.assertEqual(hb["worker"]["profile"]["size"], "light")
        self.assertEqual(hb["worker"]["profile"]["denied_capabilities"], ["code"])
        self.assertFalse(hb["worker"]["profile"]["allow_installs"])

        # Non-human admin PATCH touching locked field or privilege field -> HTTP 403.
        for bad_patch in (
            {"size": "heavy"},
            {"denied_capabilities": []},
            {"allow_installs": True},
            {"allow_sudo_installs": True},
            {"admin_policy": {"allowed_lanes": ["code"]}},
            {"locked_by_human": []},
        ):
            st, _ = _http_json(
                self.base_url, "PATCH", "/api/worker-profiles/light-node", token=self.admin_tok, body=bad_patch
            )
            self.assertEqual(st, 403, f"Expected 403 for {bad_patch}")

        # Non-human admin PATCH changing an unlocked field succeeds; locked fields stay intact.
        st, patched = _http_json(
            self.base_url, "PATCH", "/api/workers/light-node/profile", token=self.admin_tok,
            body={"budget_pool_id": "pool-b"},
        )
        self.assertEqual(st, 200)
        self.assertEqual(patched["profile"]["budget_pool_id"], "pool-b")
        self.assertEqual(patched["profile"]["size"], "light")
        self.assertEqual(patched["profile"]["denied_capabilities"], ["code"])

        # Non-human DELETE of locked profile -> HTTP 403; human DELETE -> HTTP 200.
        st, _ = _http_json(self.base_url, "DELETE", "/api/worker-profiles/light-node", token=self.admin_tok)
        self.assertEqual(st, 403)
        st, _ = _http_json(self.base_url, "DELETE", "/api/worker-profiles/light-node", token=self.human_tok)
        self.assertEqual(st, 200)

    def test_s1_origin_trail_and_widened_run_notes(self) -> None:
        # Human root card -> origin='human', root_id=self, generation=0.
        st, r1 = _http_json(
            self.base_url, "POST", "/api/tasks", token=self.human_tok,
            body={"title": "Human root", "role": "code"},
        )
        self.assertEqual(st, 201)
        root_id = r1["task"]["id"]
        self.assertEqual(r1["task"]["origin"], "human")
        self.assertEqual(r1["task"]["root_id"], root_id)
        self.assertEqual(r1["task"]["generation"], 0)

        # Agent child spoofing origin='human' MUST still record origin='agent', root_id=root_id, generation=1.
        st, r2 = _http_json(
            self.base_url, "POST", "/api/tasks", token=self.agent_tok,
            body={"title": "Agent child", "role": "code", "parent_id": root_id, "origin": "human"},
        )
        self.assertEqual(st, 201)
        child_id = r2["task"]["id"]
        self.assertEqual(r2["task"]["origin"], "agent")
        self.assertEqual(r2["task"]["root_id"], root_id)
        self.assertEqual(r2["task"]["generation"], 1)

        # Agent grandchild -> generation=2, same root_id.
        st, r3 = _http_json(
            self.base_url, "POST", "/api/tasks", token=self.agent_tok,
            body={"title": "Agent grandchild", "role": "code", "parent_id": child_id},
        )
        self.assertEqual(st, 201)
        self.assertEqual(r3["task"]["origin"], "agent")
        self.assertEqual(r3["task"]["root_id"], root_id)
        self.assertEqual(r3["task"]["generation"], 2)

        # Human child of agent card resets generation to 0, preserving root_id.
        st, r4 = _http_json(
            self.base_url, "POST", "/api/tasks", token=self.human_tok,
            body={"title": "Human override child", "role": "code", "parent_id": child_id},
        )
        self.assertEqual(st, 201)
        self.assertEqual(r4["task"]["origin"], "human")
        self.assertEqual(r4["task"]["root_id"], root_id)
        self.assertEqual(r4["task"]["generation"], 0)

        # Standalone agent card -> origin='agent', root_id=self, generation=1.
        st, r5 = _http_json(
            self.base_url, "POST", "/api/tasks", token=self.agent_tok,
            body={"title": "Standalone agent card", "role": "ops-light"},
        )
        self.assertEqual(st, 201)
        self.assertEqual(r5["task"]["origin"], "agent")
        self.assertEqual(r5["task"]["root_id"], r5["task"]["id"])
        self.assertEqual(r5["task"]["generation"], 1)

        # Orchestrator card -> origin='orchestrator', root_id=self, generation=0.
        orch = self.store.create_task("Scheduled check", role="ops-light", origin="orchestrator")
        self.assertEqual(orch["origin"], "orchestrator")
        self.assertEqual(orch["root_id"], orch["id"])
        self.assertEqual(orch["generation"], 0)

        # Swarm subtasks spawned by agent inherit parent's root_id and generation=parent+1.
        st, sw = _http_json(
            self.base_url, "POST", "/api/swarms", token=self.agent_tok,
            body={"parent_id": child_id, "subtasks": [{"title": "Swarm piece", "role": "code"}]},
        )
        self.assertEqual(st, 201)
        sub = sw["children"][0]
        self.assertEqual(sub["origin"], "agent")
        self.assertEqual(sub["root_id"], root_id)
        self.assertEqual(sub["generation"], 2)

        # Widened runs.notes: 2,500 chars kept in full; 5,000 chars capped at 4,000.
        t_long = self.store.create_task("Long note task", role="ops-light", assigned_worker="note-w")
        c1 = self.store.claim_next(["ops-light"], harness="custom", worker_id="note-w")
        self.assertEqual(c1["id"], t_long["id"])
        self.store.complete_task(t_long["id"], author="note-w", evidence="x" * 2500, run_id=c1["run_id"])
        detail = self.store.get_task_detail(t_long["id"])
        self.assertEqual(len(detail["runs"][0]["notes"]), 2500)

        t_cap = self.store.create_task("Cap note task", role="ops-light", assigned_worker="note-w")
        c2 = self.store.claim_next(["ops-light"], harness="custom", worker_id="note-w")
        self.assertEqual(c2["id"], t_cap["id"])
        self.store.block_task(t_cap["id"], author="note-w", kind="transient", reason="y" * 5000, run_id=c2["run_id"])
        detail2 = self.store.get_task_detail(t_cap["id"])
        self.assertEqual(len(detail2["runs"][0]["notes"]), 4000)


if __name__ == "__main__":
    unittest.main()
