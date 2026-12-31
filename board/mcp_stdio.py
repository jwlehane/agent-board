#!/usr/bin/env python3
"""board/mcp_stdio.py — Local stdio MCP bridge for GUI/IDE agents on private networks.

Speaks newline-delimited JSON-RPC 2.0 over stdin/stdout (MCP stdio transport) so
desktop apps like Claude Desktop / Claude Code (GUI), Cursor, Windsurf, Cline,
and Antigravity IDE can connect to a private localhost or Tailscale agent-board
server with zero public HTTPS exposure.

Configuration (env or ~/.config/agent-board/worker.json):
  - AGENT_BOARD_URL         Remote/private board URL (e.g. http://127.0.0.1:8731)
  - AGENT_BOARD_TOKEN       Scoped bearer token (abt_...); verified locally when URL is unset
  - AGENT_BOARD_STDIO_ADMIN Set "0" to drop local synthesized stdio admin (default "1")
  - If AGENT_BOARD_URL is omitted, runs directly against local SQLite (AGENT_BOARD_DB).

Provenance:
- Assistant Involvement: Assisted by Google Antigravity
- Models: Gemini 4 Neon (High)
- Timestamp: 2026-12-31T00:55:00Z
- Ref: GBK-e2d6504a
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from board.cli import load_worker_config
from board.mcp import handle_mcp_jsonrpc
from board.store import BoardStore
from board.tokens import default_tokens_path, resolve_token


def _forward_http(url: str, token: str, req_obj: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return {
            "jsonrpc": "2.0",
            "id": req_obj.get("id"),
            "error": {"code": -32001, "message": "Invalid AGENT_BOARD_URL: must start with http:// or https://"},
        }
    endpoint = url.rstrip("/") + "/mcp"
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = Request(endpoint, data=json.dumps(req_obj).encode("utf-8"), headers=headers, method="POST")
    try:
        with urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8").strip()
            return json.loads(raw) if raw else None
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return {
            "jsonrpc": "2.0",
            "id": req_obj.get("id"),
            "error": {"code": -32000, "message": f"HTTP {exc.code} from {endpoint}: {body[:240]}"},
        }
    except URLError as exc:
        return {
            "jsonrpc": "2.0",
            "id": req_obj.get("id"),
            "error": {"code": -32001, "message": f"Connection error ({endpoint}): {exc.reason}"},
        }


def _resolve_local_identity(
    token: str = "",
    tokens_path: Path | str | None = None,
    stderr: Any = None,
) -> Optional[Dict[str, Any]]:
    raw_token = (token or os.environ.get("AGENT_BOARD_TOKEN") or "").strip()
    if raw_token:
        ident = resolve_token(raw_token, tokens_path or default_tokens_path())
        if ident is None:
            err_out = stderr or sys.stderr
            err_out.write("Error: HTTP 401 Unauthorized — invalid AGENT_BOARD_TOKEN for local stdio MCP.\n")
            err_out.flush()
            return None
        return ident
    return {
        "prefix": "local-stdio",
        "roles": ["*"],
        "role": "admin",
        "harness": "stdio-mcp",
        "orchestrator": True,
        "admin": os.environ.get("AGENT_BOARD_STDIO_ADMIN", "1") == "1",
        "human": False,  # an IDE agent over stdio is never a human approver
        "label": "local-stdio",
    }


def run_stdio_loop(
    board_url: str = "",
    token: str = "",
    db_path: Optional[str] = None,
    stdin: Any = None,
    stdout: Any = None,
    stderr: Any = None,
    tokens_path: Path | str | None = None,
) -> int:
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    local_identity: Optional[Dict[str, Any]] = None
    if not board_url:
        local_identity = _resolve_local_identity(token=token, tokens_path=tokens_path, stderr=stderr)
        if local_identity is None:
            return 1
    store = None if board_url else BoardStore(db_path)

    for line in in_stream:
        line = line.strip()
        if not line:
            continue
        try:
            req_obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(req_obj, dict):
            continue

        if board_url:
            resp = _forward_http(board_url, token, req_obj)
        else:
            assert store is not None and local_identity is not None
            resp = handle_mcp_jsonrpc(req_obj, local_identity, store)

        if resp is not None:
            out_stream.write(json.dumps(resp) + "\n")
            out_stream.flush()
    return 0


def main() -> int:
    cfg = load_worker_config()
    board_url = os.environ.get("AGENT_BOARD_URL") or cfg.get("board_url", "")
    env_token = os.environ.get("AGENT_BOARD_TOKEN", "")
    token = (env_token or cfg.get("token", "")) if board_url else env_token
    db_path = os.environ.get("AGENT_BOARD_DB")
    return run_stdio_loop(board_url=board_url, token=token, db_path=db_path)


if __name__ == "__main__":
    raise SystemExit(main())
