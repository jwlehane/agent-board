#!/usr/bin/env python3
"""board/mcp_stdio.py — Local stdio MCP bridge for GUI/IDE agents on private networks.

Speaks newline-delimited JSON-RPC 2.0 over stdin/stdout (MCP stdio transport) so
desktop apps like Claude Desktop / Claude Code (GUI), Cursor, Windsurf, Cline,
and Antigravity IDE can connect to a private localhost or Tailscale agent-board
server with zero public HTTPS exposure.

Configuration (env or ~/.config/agent-board/worker.json):
  - AGENT_BOARD_URL   Remote/private board URL (e.g. http://127.0.0.1:8731 or Tailscale URL)
  - AGENT_BOARD_TOKEN Scoped bearer token (abt_...)
  - If AGENT_BOARD_URL is omitted, runs directly against local SQLite (AGENT_BOARD_DB).

Provenance:
- Assistant Involvement: Created with Google Antigravity Assistant
- Timestamp: 2026-12-06T04:08:00Z
- Origin Host: workstation
- Conversation ID: 8e542eca-25e2-4fe4-90ca-84ae01523612
"""

from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from board.cli import load_worker_config
from board.mcp import handle_mcp_jsonrpc
from board.store import BoardStore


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


def run_stdio_loop(
    board_url: str = "",
    token: str = "",
    db_path: Optional[str] = None,
    stdin=None,
    stdout=None,
) -> int:
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    store = None if board_url else BoardStore(db_path)
    local_identity = {
        "prefix": "local-stdio",
        "roles": ["*"],
        "role": "admin",
        "harness": "stdio-mcp",
        "admin": True,
        "human": False,  # an IDE agent over stdio is never a human approver
        "label": "local-stdio",
    }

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
            assert store is not None
            resp = handle_mcp_jsonrpc(req_obj, local_identity, store)

        if resp is not None:
            out_stream.write(json.dumps(resp) + "\n")
            out_stream.flush()
    return 0


def main() -> int:
    cfg = load_worker_config()
    board_url = os.environ.get("AGENT_BOARD_URL") or cfg.get("board_url", "")
    token = os.environ.get("AGENT_BOARD_TOKEN") or cfg.get("token", "")
    db_path = os.environ.get("AGENT_BOARD_DB")
    return run_stdio_loop(board_url=board_url, token=token, db_path=db_path)


if __name__ == "__main__":
    raise SystemExit(main())
