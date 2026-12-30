"""Tests for Phase 1.9 (§18): readable session names in worker, adapters & run records.

Provenance: Assisted by Google Antigravity | Models: Gemini Neon (High) [design/planning],
Gemini Helium (High) [implementation/verification] | 2026-12-30T22:22:00Z | Ref: GBK-24d7b0ee
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.error import HTTPError
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.mcp import handle_mcp_jsonrpc  # noqa: E402
from board.server import AgentBoardServer  # noqa: E402
from board.sessions import (  # noqa: E402
    build_session_name,
    build_standing_session_name,
    sanitize_session_dirname,
    sanitize_session_name,
    sanitize_session_text,
)
from board.store import BoardStore  # noqa: E402
from board.tokens import issue_token  # noqa: E402

WORKER_SH = REPO_DIR / "scripts/agent-worker.sh"


def _clean_env(**overrides: str) -> Dict[str, str]:
    drop_prefixes = (
        "ADAPTER_", "AGY_", "GROK_", "CLAUDE_", "CODEX_", "AIDER_", "OPENCODE_", "MUSE_",
        "CUSTOM_", "WORKER_", "AGENT_BOARD_", "BOARD_CLI", "CARD_", "EFFECTIVE_",
        "SESSION_", "RUN_LOG", "HOME", "XDG_",
    )
    env = {k: v for k, v in os.environ.items() if not any(k.startswith(p) for p in drop_prefixes)}
    env.update(overrides)
    return env


def _write_exe(path: Path, body: str) -> Path:
    path.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


class TestSessionNames(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.db_path = self.root / "board.db"
        self.tokens_path = self.root / "tokens.json"
        self.store = BoardStore(self.db_path)
        self.admin_tok = issue_token(["*"], harness="web-ui", label="admin", admin=True, path=self.tokens_path)["token"]
        self.w1_tok = issue_token(["general"], harness="custom", label="w1", admin=False, bound_worker_id="w1", path=self.tokens_path)["token"]
        self.w2_tok = issue_token(["general"], harness="custom", label="w2", admin=False, bound_worker_id="w2", path=self.tokens_path)["token"]
        self.adv_tok = issue_token(["*"], harness="advisor", label="adv", admin=False, advisor=True, path=self.tokens_path)["token"]
        self.srv = AgentBoardServer(("127.0.0.1", 0), self.store, self.tokens_path, local_admin=False)
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self._thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()
        self._tmp.cleanup()

    def _http(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, token: str = "") -> tuple[int, Dict[str, Any]]:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {"Accept": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8") or "{}")
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8", errors="replace") or "{}")

    def _cli(self, *args: str, use_http: bool = False, token: str = "") -> subprocess.CompletedProcess[str]:
        env = _clean_env(HOME=str(self.root / "clihome"), XDG_CONFIG_HOME=str(self.root / "clicfg"))
        cmd = [str(REPO_DIR / "scripts/agent-board")]
        if use_http:
            cmd += ["--url", self.base, "--token", token or self.admin_tok, "--json", *args]
        else:
            cmd += ["--db", str(self.db_path), "--json", *args]
        return subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)

    def test_formatters_and_cli_module(self) -> None:
        long_title = "Implement readable session names for headless workers across every lane"
        std = build_session_name(task_id="t_abc1234567", title=long_title, worker_id="worker-a", lane="code")
        self.assertEqual(std, f"t_abc1234567 \u00b7 {long_title[:40].rstrip()} \u00b7 worker-a \u00b7 code")

        child = build_session_name(task_id="t_child1", title="Child slice title", worker_id="worker-a", lane="code", parent_id="t_parent1")
        self.assertEqual(child, "t_parent1 \u203a t_child1 \u00b7 Child slice title \u00b7 worker-a")

        same_parent = build_session_name(task_id="t_same", title="Self", worker_id="worker-a", lane="ops", parent_id="t_same")
        self.assertEqual(same_parent, "t_same \u00b7 Self \u00b7 worker-a \u00b7 ops")

        st_idle = build_standing_session_name("node-1", "research")
        self.assertEqual(st_idle, "node-1 \u00b7 research \u00b7 standing")
        st_active = build_session_name(task_id="t_live1", worker_id="node-1", lane="research", standing=True)
        self.assertEqual(st_active, "node-1 \u00b7 research \u00b7 standing \u00b7 t_live1")

        # Verify standalone python module CLI used by scripts/adapter-session.sh
        env = os.environ.copy()
        env["PYTHONPATH"] = str(REPO_DIR)
        out = subprocess.run(
            [sys.executable, str(REPO_DIR / "board/sessions.py"), "build", "--task-id", "t_c1", "--title", "Fix bug", "--worker-id", "w1", "--lane", "dev", "--parent-id", "t_p1"],
            env=env, capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(out, "t_p1 \u203a t_c1 \u00b7 Fix bug \u00b7 w1")

        out_st = subprocess.run(
            [sys.executable, str(REPO_DIR / "board/sessions.py"), "standing", "--worker-id", "w1", "--lane", "docs", "--task-id", "t_9"],
            env=env, capture_output=True, text=True, check=True,
        ).stdout.strip()
        self.assertEqual(out_st, "w1 \u00b7 docs \u00b7 standing \u00b7 t_9")

    def test_s9_sanitization_and_dirname_edge_cases(self) -> None:
        raw = (
            "\x1b[31mCheck\x1b[0m [docs](https://example.com/a?tok=1) "
            "https://other.example/path?k=v mailto:user@example.com alice@example.com "
            "abt_12345678 ghp_abcdefghij123 sk-abcdefghij123 AIzaSyAbCdEfGhIjKl "
            "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.sig "
            "Bearer secret-tok API_KEY=xyz JOIN-ABCD-EFGH --token=foo\r\n\t\x07ok"
        )
        clean = sanitize_session_text(raw)
        self.assertEqual(clean, "Check docs ok")
        for forbidden in ("http", "example.com", "@", "abt_", "ghp_", "sk-", "AIza", "eyJ", "Bearer", "API_KEY", "JOIN-", "--token", "\x1b", "\x07", "\n", "\r", "\t"):
            self.assertNotIn(forbidden, clean)

        self.assertEqual(sanitize_session_name("https://example.com/?a=1 alice@example.com abt_12345678"), "")
        self.assertEqual(sanitize_session_dirname("t_p1 \u203a t_c1 \u00b7 ../bad/dir name!!"), "t_p1-t_c1-bad-dir-name")
        self.assertEqual(sanitize_session_dirname("///...:::"), "session")
        self.assertEqual(sanitize_session_dirname(""), "session")
        long_dir = sanitize_session_dirname("a" * 200)
        self.assertLessEqual(len(long_dir), 80)

    def test_store_http_cli_mcp_persistence_and_auth_guards(self) -> None:
        parent = self.store.create_task("Parent plan card", role="general", priority=1)
        child = self.store.create_task("Child task with https://example.com?a=1 and alice@example.com", role="general", priority=3, parent_id=parent["id"])
        pair_card = self.store.create_task("Pair review card", role="general", tier="pair", priority=2)

        # Build claim via HTTP auto-derives S9-safe child session name
        code, claim_res = self._http("POST", "/api/tasks/next", {"roles": ["general"], "harness": "custom", "worker_id": "w1"}, token=self.w1_tok)
        self.assertEqual(code, 200)
        claimed = claim_res["task"]
        run_id = int(claimed["run_id"])
        self.assertEqual(claimed["id"], child["id"])
        self.assertTrue(claimed["session_name"].startswith(f"{parent['id']} \u203a {child['id']} \u00b7 Child task with"))
        self.assertNotIn("https://", claimed["session_name"])
        self.assertNotIn("@", claimed["session_name"])

        # Task detail and run GET endpoints expose session_name
        code, detail = self._http("GET", f"/api/tasks/{child['id']}", token=self.w1_tok)
        self.assertEqual(code, 200)
        self.assertEqual(detail["task"]["session_name"], claimed["session_name"])
        self.assertEqual(detail["runs"][0]["session_name"], claimed["session_name"])

        code, runs_res = self._http("GET", f"/api/tasks/{child['id']}/runs", token=self.w1_tok)
        self.assertEqual(code, 200)
        self.assertEqual(runs_res["runs"][0]["session_name"], claimed["session_name"])

        code, run_res = self._http("GET", f"/api/runs/{run_id}", token=self.w1_tok)
        self.assertEqual(code, 200)
        self.assertEqual(run_res["run"]["session_name"], claimed["session_name"])

        # Heartbeat updates runs.session_name (with S9 sanitization)
        code, hb_res = self._http(
            "POST", f"/api/tasks/{child['id']}/heartbeat",
            {"run_id": run_id, "worker_id": "w1", "session_name": "w1 \u00b7 general \u00b7 standing https://example.com?k=v"},
            token=self.w1_tok,
        )
        self.assertEqual(code, 200)
        self.assertEqual(hb_res["session_name"], f"w1 \u00b7 general \u00b7 standing")

        # PATCH run endpoints update session_name; empty-after-S9 -> 400
        code, bad_patch = self._http("PATCH", f"/api/runs/{run_id}", {"session_name": "https://example.com alice@example.com"}, token=self.w1_tok)
        self.assertEqual(code, 400)
        self.assertIn("session_name", bad_patch["error"])

        code, p1 = self._http("PATCH", f"/api/tasks/{child['id']}/runs/{run_id}", {"session_name": "Custom active label", "worker_id": "w1"}, token=self.w1_tok)
        self.assertEqual(code, 200)
        self.assertEqual(p1["run"]["session_name"], "Custom active label")

        # Auth guards: advisor 403, wrong bound worker 403
        code, _ = self._http("PATCH", f"/api/runs/{run_id}", {"session_name": "Nope"}, token=self.adv_tok)
        self.assertEqual(code, 403)
        code, _ = self._http("PATCH", f"/api/tasks/{child['id']}/runs/{run_id}", {"session_name": "Hijack"}, token=self.w2_tok)
        self.assertEqual(code, 403)

        # CLI run-show, run-session, and heartbeat --session-name
        r_show = self._cli("run-show", str(run_id), use_http=True, token=self.w1_tok)
        self.assertEqual(r_show.returncode, 0, r_show.stderr)
        self.assertEqual(json.loads(r_show.stdout)["run"]["session_name"], "Custom active label")

        r_upd = self._cli("run-session", child["id"], str(run_id), "--session-name", "Updated via CLI", "--worker-id", "w1", use_http=True, token=self.w1_tok)
        self.assertEqual(r_upd.returncode, 0, r_upd.stderr)
        self.assertEqual(json.loads(r_upd.stdout)["run"]["session_name"], "Updated via CLI")

        r_hb = self._cli("heartbeat", child["id"], "--run-id", str(run_id), "--session-name", "HB CLI Name", use_http=True, token=self.w1_tok)
        self.assertEqual(r_hb.returncode, 0, r_hb.stderr)
        self.assertEqual(json.loads(r_hb.stdout)["session_name"], "HB CLI Name")

        # Complete child -> ended run PATCH must return 409
        code, _ = self._http("POST", f"/api/tasks/{child['id']}/complete", {"run_id": run_id, "evidence": "done"}, token=self.w1_tok)
        self.assertEqual(code, 200)
        code, _ = self._http("PATCH", f"/api/runs/{run_id}", {"session_name": "Too late"}, token=self.admin_tok)
        self.assertEqual(code, 409)

        # MCP claim passes session_name; review claim records session_name too
        ident_mcp = {"prefix": "abt_mcp", "label": "w1", "harness": "custom", "roles": ["general"], "admin": False, "bound_worker_id": "w1"}
        mcp_resp = handle_mcp_jsonrpc(
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "board_claim_next", "arguments": {"role": "general", "worker_id": "w1", "session_name": "MCP custom session"}}},
            ident_mcp, self.store,
        )
        mcp_data = json.loads(mcp_resp["result"]["content"][0]["text"])
        self.assertEqual(mcp_data["id"], pair_card["id"])
        self.assertEqual(mcp_data["session_name"], "MCP custom session")
        self.store.handoff_task(pair_card["id"], author="w1", harness="custom", observation="built", conclusion="ready", run_id=mcp_data["run_id"])
        rev_claim = self.store.claim_next(["general"], harness="claude", worker_id="w2", include_reviews=True, session_name="Reviewer session w2")
        self.assertEqual(rev_claim["claim_kind"], "review")
        self.assertEqual(rev_claim["session_name"], "Reviewer session w2")
        self.assertEqual(self.store.get_run(rev_claim["run_id"])["session_name"], "Reviewer session w2")

    def test_all_eight_adapters_native_flag_and_fallback(self) -> None:
        fake_bin = self.root / "fakebin"
        fake_bin.mkdir()
        repo_dir = self.root / "realrepo"
        repo_dir.mkdir()
        sentinel = repo_dir / "keep.txt"
        sentinel.write_text("do-not-delete", encoding="utf-8")
        scratch = self.root / "sessroot"
        scratch.mkdir()

        capture_py = (
            "import json, os, pathlib, sys\n"
            "pf = os.environ.get('PROMPT_FILE', '')\n"
            "pt = pathlib.Path(pf).read_text(encoding='utf-8') if pf and pathlib.Path(pf).is_file() else ''\n"
            "pathlib.Path(os.environ['CAP_FILE']).write_text(json.dumps({"
            "'argv': sys.argv[1:], 'pwd': os.environ.get('PWD', ''), 'cwd_name': os.path.basename(os.environ.get('PWD', '')), "
            "'has_keep': pathlib.Path('keep.txt').is_file(), 'prompt_text': pt, "
            "'session_work_dir': os.environ.get('SESSION_WORK_DIR', '')}), encoding='utf-8')\n"
        )
        for name in ("agy", "claude", "codex", "aider", "opencode", "grok", "muse"):
            _write_exe(fake_bin / name, f'{sys.executable} -c "{capture_py}" "$@"')

        base_prompt = self.root / "prompt.txt"
        base_prompt.write_text("Original task instructions.\nLine 2.", encoding="utf-8")
        sess_name = "t_abc1234567 \u00b7 Test session name \u00b7 w1 \u00b7 code"
        slug = sanitize_session_dirname(sess_name)

        # 1. claude passes native --name by default; no line-1 prepend required
        cap_claude = self.root / "cap_claude.json"
        env = _clean_env(
            HOME=str(self.root / "h"), PATH=f"{fake_bin}:/usr/bin:/bin",
            PROMPT_FILE=str(base_prompt), CARD_ID="t_abc1234567",
            SESSION_NAME=sess_name, ADAPTER_SESSION_WORKDIR_ROOT=str(scratch),
            ADAPTER_AUTH_CHECK="0", CAP_FILE=str(cap_claude),
        )
        r = subprocess.run(["bash", str(REPO_DIR / "adapters/claude.sh")], cwd=repo_dir, env=env, capture_output=True, text=True, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        dc = json.loads(cap_claude.read_text(encoding="utf-8"))
        idx = dc["argv"].index("--name")
        self.assertEqual(dc["argv"][idx + 1], sess_name)

        # 2. claude with empty SESSION_NAME omits --name
        cap_empty = self.root / "cap_claude_empty.json"
        env_empty = {**env, "SESSION_NAME": "", "CAP_FILE": str(cap_empty)}
        r = subprocess.run(["bash", str(REPO_DIR / "adapters/claude.sh")], cwd=repo_dir, env=env_empty, capture_output=True, text=True, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("--name", json.loads(cap_empty.read_text(encoding="utf-8"))["argv"])

        # 3. claude with CLAUDE_SESSION_NAME_FLAG=none falls back to line 1 + sanitized workdir
        cap_fb = self.root / "cap_claude_fb.json"
        env_fb = {**env, "CLAUDE_SESSION_NAME_FLAG": "none", "CAP_FILE": str(cap_fb)}
        r = subprocess.run(["bash", str(REPO_DIR / "adapters/claude.sh")], cwd=repo_dir, env=env_fb, capture_output=True, text=True, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        dfb = json.loads(cap_fb.read_text(encoding="utf-8"))
        self.assertNotIn("--name", dfb["argv"])
        self.assertEqual(dfb["cwd_name"], slug)
        self.assertEqual(Path(dfb["session_work_dir"]).name, slug)
        self.assertTrue(dfb["has_keep"])
        self.assertTrue(dfb["prompt_text"].startswith(sess_name + "\n\n"))
        self.assertFalse((scratch / slug).exists(), "Session symlink should be cleaned up")
        self.assertTrue(sentinel.is_file(), "Target repo files must never be removed")

        # 4. Fallback adapters (agy, codex, aider, opencode, grok, muse, custom) + opt-in flag override
        for adapter_name in ("agy", "codex", "aider", "opencode", "grok", "muse", "custom"):
            cap = self.root / f"cap_{adapter_name}.json"
            aenv = _clean_env(
                HOME=str(self.root / "h"), PATH=f"{fake_bin}:/usr/bin:/bin",
                PROMPT_FILE=str(base_prompt), CARD_ID="t_abc1234567",
                SESSION_NAME=sess_name, ADAPTER_SESSION_WORKDIR_ROOT=str(scratch),
                ADAPTER_AUTH_CHECK="0", CAP_FILE=str(cap),
            )
            if adapter_name == "custom":
                aenv["CUSTOM_AGENT_CMD"] = f'{sys.executable} -c "{capture_py}"'
            r = subprocess.run(["bash", str(REPO_DIR / f"adapters/{adapter_name}.sh")], cwd=repo_dir, env=aenv, capture_output=True, text=True, check=False)
            self.assertEqual(r.returncode, 0, f"{adapter_name} failed: {r.stderr}")
            data = json.loads(cap.read_text(encoding="utf-8"))
            self.assertEqual(data["cwd_name"], slug, f"{adapter_name} cwd mismatch")
            self.assertTrue(data["has_keep"], f"{adapter_name} lost access to repo files")
            self.assertTrue(data["prompt_text"].startswith(sess_name + "\n\n"), f"{adapter_name} missing line 1 session name")
            self.assertFalse((scratch / slug).exists(), f"{adapter_name} leaked symlink")
            self.assertTrue(sentinel.is_file(), f"{adapter_name} deleted repo file")

            if adapter_name != "custom":
                cap_opt = self.root / f"cap_{adapter_name}_flag.json"
                flag_env = f"{adapter_name.upper()}_SESSION_NAME_FLAG"
                r2 = subprocess.run(
                    ["bash", str(REPO_DIR / f"adapters/{adapter_name}.sh")],
                    cwd=repo_dir, env={**aenv, flag_env: "--title", "CAP_FILE": str(cap_opt)},
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(r2.returncode, 0, f"{adapter_name} opt-in flag failed: {r2.stderr}")
                d2 = json.loads(cap_opt.read_text(encoding="utf-8"))
                tidx = d2["argv"].index("--title")
                self.assertEqual(d2["argv"][tidx + 1], sess_name)

    def test_worker_end_to_end_standard_child_and_standing(self) -> None:
        tok = issue_token(["general"], harness="custom", label="sess-w", admin=False, bound_worker_id="sess-w", path=self.tokens_path)["token"]
        t_std = self.store.create_task("Standard worker card https://example.com?x=1", role="general", priority=3)
        t_parent = self.store.create_task("Parent epic card", role="general", priority=1)
        t_child = self.store.create_task("Child slice card", role="general", priority=2, parent_id=t_parent["id"])
        t_stand = self.store.create_task("Standing mode card", role="general", priority=1)

        cap_file = self.root / "worker_cap.json"
        cmd = (
            f'{sys.executable} -c "import json,os,pathlib; '
            f'p=pathlib.Path(os.environ[\'PROMPT_FILE\']).read_text(); '
            f'pathlib.Path({str(cap_file)!r}).write_text(json.dumps({{'
            f'\'session_name\':os.environ.get(\'SESSION_NAME\',\'\'),'
            f'\'cwd_name\':os.path.basename(os.environ.get(\'PWD\',\'\')),'
            f'\'session_work_dir\':os.environ.get(\'SESSION_WORK_DIR\',\'\'),'
            f'\'slug\':os.environ.get(\'SESSION_DIR_SLUG\',\'\'),'
            f'\'first_line\':p.splitlines()[0] if p else \'\'}}))" && '
            f'"$BOARD_CLI" complete "$CARD_ID" --run-id "$RUN_ID" --evidence "ok"'
        )
        base_env = _clean_env(
            HOME=str(self.root / "whome"), AGENT_BOARD_CONFIG=str(self.root / "no-cfg.json"),
            XDG_CONFIG_HOME=str(self.root / "wcfg"), XDG_STATE_HOME=str(self.root / "wstate"),
            XDG_RUNTIME_DIR=str(self.root), AGENT_BOARD_URL=self.base, AGENT_BOARD_TOKEN=tok,
            WORKER_ID="sess-w", WORKER_HARNESS="custom", WORKER_ROLES="general",
            MIN_MEM_MB="1", ADAPTER_AUTH_CHECK="0", CUSTOM_AGENT_CMD=cmd,
        )

        # 1. Standard card
        r1 = subprocess.run(["bash", str(WORKER_SH)], env=base_env, capture_output=True, text=True, check=False)
        self.assertEqual(r1.returncode, 0, r1.stderr)
        c1 = json.loads(cap_file.read_text(encoding="utf-8"))
        exp1 = f"{t_std['id']} \u00b7 Standard worker card \u00b7 sess-w \u00b7 general"
        self.assertEqual(c1["session_name"], exp1)
        self.assertEqual(c1["first_line"], exp1)
        self.assertEqual(c1["cwd_name"], c1["slug"])
        self.assertEqual(self.store.get_task_detail(t_std["id"])["runs"][0]["session_name"], exp1)

        # 2. Child card
        r2 = subprocess.run(["bash", str(WORKER_SH)], env=base_env, capture_output=True, text=True, check=False)
        self.assertEqual(r2.returncode, 0, r2.stderr)
        c2 = json.loads(cap_file.read_text(encoding="utf-8"))
        exp2 = f"{t_parent['id']} \u203a {t_child['id']} \u00b7 Child slice card \u00b7 sess-w"
        self.assertEqual(c2["session_name"], exp2)
        self.assertEqual(c2["first_line"], exp2)
        self.assertEqual(self.store.get_task_detail(t_child["id"])["runs"][0]["session_name"], exp2)

        # 3. Standing session mode (claim parent first or mark parent done, then standing card)
        self.store.complete_task(t_parent["id"], author="admin", evidence="skip")
        r3 = subprocess.run(["bash", str(WORKER_SH)], env={**base_env, "WORKER_SESSION_MODE": "standing"}, capture_output=True, text=True, check=False)
        self.assertEqual(r3.returncode, 0, r3.stderr)
        c3 = json.loads(cap_file.read_text(encoding="utf-8"))
        exp3 = f"sess-w \u00b7 general \u00b7 standing \u00b7 {t_stand['id']}"
        self.assertEqual(c3["session_name"], exp3)
        self.assertEqual(c3["first_line"], exp3)
        code, show3 = self._http("GET", f"/api/tasks/{t_stand['id']}", token=self.admin_tok)
        self.assertEqual(code, 200)
        self.assertEqual(show3["task"]["session_name"], exp3)
        self.assertEqual(show3["runs"][0]["session_name"], exp3)

    def test_lint_budgets_and_bash_syntax(self) -> None:
        ceilings = {
            "board/migrations.py": 499,
            "board/server.py": 1550,
            "board/mcp.py": 960,
            "board/store.py": 1800,
            "board/cli.py": 1900,
            "board/sessions.py": 600,
            "board/reviews_store.py": 600,
            "scripts/agent-worker.sh": 600,
            "scripts/adapter-session.sh": 350,
        }
        for rel, max_lines in ceilings.items():
            cnt = len((REPO_DIR / rel).read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(cnt, max_lines, f"{rel} has {cnt} lines (limit {max_lines})")
        for ad in sorted((REPO_DIR / "adapters").glob("*.sh")):
            cnt = len(ad.read_text(encoding="utf-8").splitlines())
            self.assertLessEqual(cnt, 120, f"{ad.name} has {cnt} lines (limit 120)")
        for sh in [*sorted((REPO_DIR / "scripts").glob("*.sh")), *sorted((REPO_DIR / "adapters").glob("*.sh"))]:
            res = subprocess.run(["bash", "-n", str(sh)], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, f"bash -n failed on {sh}: {res.stderr}")


if __name__ == "__main__":
    unittest.main()
