#!/usr/bin/env python3
"""board/hygiene_and_reroute.py — Alias transforms, symmetric role expansion, reroute_task & S9 hygiene (stdlib only).

Centralizes Phase 1.7 helpers so ``board/store.py``, ``board/catalog_store.py``,
``board/server.py``, ``board/mcp.py``, and ``board/cli.py`` stay within ``LINT_BUDGET.md``:
  - S9 URL query-string stripping and secret-redacted ``log_tail`` capping (20 lines / 1,500 chars)
  - Generic configurable lane alias legacy-transform rules (optional ``assigned_harness``)
  - Symmetric role-family expansion for ``GET /api/tasks?role=...``, ``list_tasks``, and ``claim_next``
  - Atomic ``reroute_task_conn()`` (cap 2, 3rd -> ``blocked/needs_input``, S13/S14 HTTP 409 refusal)

Provenance:
- Assistant Involvement: Created with Google Antigravity
- Models: Gemini Neon (High) [design/plan], Gemini Helium (High) [build]
- Timestamp: 2026-12-30T22:00:00Z
- Ref: GBK-6544652b
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional, Tuple

REROUTE_MAX_COUNT = 2
LOG_TAIL_MAX_LINES = 20
LOG_TAIL_MAX_CHARS = 1500
RUN_NOTES_MAX_CHARS = 4000
BLOCK_REASON_MAX_CHARS = 600
BLOCK_REASON_WITH_TAIL_MAX_CHARS = 280
REROUTE_REASON_MAX_CHARS = 280
REROUTE_OBS_MAX_CHARS = 2000

_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
_URL_QUERY_RE = re.compile(
    r"(?P<base>https?://[^\s<>\"'()\[\]?#]+)\?(?P<query>[^\s<>\"'()\[\]#]*)",
    re.IGNORECASE,
)
_SECRET_TOKEN_RE = re.compile(
    r"\b(?:ab[tior]_[A-Za-z0-9_-]{6,}|gh[pousr]_[A-Za-z0-9_]{10,}|"
    r"sk-[A-Za-z0-9_-]{10,}|AIza[0-9A-Za-z_-]{10,})\b"
)
_JOIN_CODE_RE = re.compile(
    r"(?<![A-Za-z0-9])JOIN-[A-Za-z0-9]{4}-[A-Za-z0-9]{4}(?![A-Za-z0-9])",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(r"(\bBearer\s+)[^\s'\"]+", re.IGNORECASE)
_KV_SECRET_RE = re.compile(
    r"((?:[A-Za-z0-9_]*_)?(?:TOKEN|API_KEY|SECRET_KEY|ACCESS_KEY|SECRET|PASSWORD|PASSWD)=)[^\s'\"]+",
    re.IGNORECASE,
)
_CLI_SECRET_RE = re.compile(
    r"(--[A-Za-z0-9_-]*(?:token|api-key|secret|password)(?:=|\s+))[^\s'\"]+",
    re.IGNORECASE,
)
_ALLOWED_TRANSFORM_KEYS = frozenset({"assigned_harness"})


def _err(msg: str, status_code: int = 400) -> Exception:
    from board.store import BoardError

    return BoardError(msg, status_code)


def _strip_query_match(match: re.Match[str]) -> str:
    base = match.group("base")
    query = match.group("query")
    next_ch = match.string[match.end() : match.end() + 1]
    punct = ""
    if next_ch != "#":
        while query and query[-1] in ".,;:!":
            punct = query[-1] + punct
            query = query[:-1]
    return base + punct


def strip_url_query_strings(text: Any) -> str:
    """Strip ``?query`` strings from HTTP(S) URLs while preserving fragments and punctuation (S9)."""
    if text is None:
        return ""
    s = str(text)
    if "?" not in s or "http" not in s.lower():
        return s
    return _URL_QUERY_RE.sub(_strip_query_match, s)


def redact_secrets_s9(text: Any) -> str:
    """Redact tokens, join codes, bearer credentials, and key/flag secrets (S9)."""
    if text is None:
        return ""
    s = str(text)
    if not s:
        return s
    s = _SECRET_TOKEN_RE.sub("[REDACTED]", s)
    s = _JOIN_CODE_RE.sub("JOIN-***", s)
    s = _BEARER_RE.sub(r"\1[REDACTED]", s)
    s = _KV_SECRET_RE.sub(r"\1[REDACTED]", s)
    s = _CLI_SECRET_RE.sub(r"\1[REDACTED]", s)
    return s


def sanitize_log_tail(
    raw_tail: Any,
    *,
    max_lines: int = LOG_TAIL_MAX_LINES,
    max_chars: int = LOG_TAIL_MAX_CHARS,
) -> str:
    """Cap ``log_tail`` to the last ``max_lines`` / ``max_chars`` with S9 redaction & URL stripping."""
    if raw_tail is None:
        return ""
    s = str(raw_tail)
    if not s.strip():
        return ""
    lines = s.splitlines()[-max(1, int(max_lines)) :]
    text = "\n".join(lines)
    text = strip_url_query_strings(text)
    text = redact_secrets_s9(text).strip()
    if len(text) > max_chars:
        text = text[-max_chars:]
    return text


def prepare_block_texts(kind: str, reason: Any, log_tail: Any = "") -> Tuple[str, str, str]:
    """Return ``(block_reason, comment_body, run_notes)`` under S9 hygiene rules."""
    raw = strip_url_query_strings(redact_secrets_s9("" if reason is None else str(reason))).strip()
    if not raw:
        raw = "Blocked"
    clean_tail = sanitize_log_tail(log_tail)
    if clean_tail:
        first_line = next((ln.strip() for ln in raw.splitlines() if ln.strip()), "Blocked")
        block_reason = re.sub(r"\s+", " ", first_line).strip()[:BLOCK_REASON_WITH_TAIL_MAX_CHARS] or "Blocked"
        run_notes = f"{kind}: {block_reason}\n\n{clean_tail}"[:RUN_NOTES_MAX_CHARS]
    else:
        block_reason = re.sub(r"\s+", " ", raw).strip()[:BLOCK_REASON_MAX_CHARS] or "Blocked"
        run_notes = f"{kind}: {raw}"[:RUN_NOTES_MAX_CHARS]
    comment_body = f"[Blocked: {kind}] {block_reason}"
    return block_reason, comment_body, run_notes


def ensure_alias_transforms_col_conn(conn: sqlite3.Connection) -> None:
    """Idempotently ensure ``lanes.alias_transforms_json`` exists on already-v18 DBs."""
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(lanes)").fetchall()}
    if cols and "alias_transforms_json" not in cols:
        conn.execute("ALTER TABLE lanes ADD COLUMN alias_transforms_json TEXT NOT NULL DEFAULT '{}'")


def _clean_slug(raw: Any, label: str) -> str:
    val = str(raw or "").strip().lower()
    if not val or not _SLUG_RE.match(val):
        raise _err(
            f"Invalid {label} '{raw}'. Use lowercase letters, digits, '.', '_' or '-' (1-64 chars).",
            400,
        )
    return val


def _normalize_transform_entry(alias: str, raw_entry: Any) -> Dict[str, str]:
    if isinstance(raw_entry, str):
        return {"assigned_harness": _clean_slug(raw_entry, f"alias_transform harness for '{alias}'")}
    if isinstance(raw_entry, dict):
        unknown = set(raw_entry.keys()) - _ALLOWED_TRANSFORM_KEYS
        if unknown:
            raise _err(
                f"Unsupported alias_transform key(s) for '{alias}': {', '.join(sorted(unknown))}.",
                400,
            )
        h_val = raw_entry.get("assigned_harness")
        if h_val is None or str(h_val).strip() == "":
            return {}
        return {"assigned_harness": _clean_slug(h_val, f"alias_transform assigned_harness for '{alias}'")}
    raise _err(
        f"alias_transforms['{alias}'] must be a harness string or an object with 'assigned_harness'.",
        400,
    )


def _decode_transforms_input(raw_transforms: Any) -> Dict[str, Any]:
    if raw_transforms is None or raw_transforms == "":
        return {}
    if isinstance(raw_transforms, str):
        try:
            parsed = json.loads(raw_transforms)
        except ValueError as exc:
            raise _err("Invalid JSON in 'alias_transforms'.", 400) from exc
        if not isinstance(parsed, dict):
            raise _err("'alias_transforms' must be a JSON object mapping alias -> transform rule.", 400)
        return parsed
    if isinstance(raw_transforms, dict):
        return raw_transforms
    raise _err("'alias_transforms' must be an object mapping alias -> transform rule.", 400)


def parse_cli_alias_transforms(items: Optional[List[str]]) -> Optional[Dict[str, Dict[str, str]]]:
    """Parse repeatable CLI ``--alias-transform alias=harness`` (or JSON) entries."""
    if items is None:
        return None
    out: Dict[str, Dict[str, str]] = {}
    for raw in items:
        s = str(raw or "").strip()
        if not s:
            continue
        if s.startswith("{"):
            for k, v in _decode_transforms_input(s).items():
                ak = _clean_slug(k, "alias")
                norm = _normalize_transform_entry(ak, v)
                if norm:
                    out[ak] = norm
            continue
        if "=" not in s:
            raise _err(f"Invalid --alias-transform '{s}'. Use alias=harness or a JSON object.", 400)
        alias_part, harness_part = s.split("=", 1)
        ak = _clean_slug(alias_part, "alias")
        hk = _clean_slug(harness_part, f"alias_transform harness for '{ak}'")
        out[ak] = {"assigned_harness": hk}
    return out


def parse_aliases_and_transforms(
    raw_aliases: Any,
    raw_transforms: Any,
    own_name: str,
    existing_aliases: Optional[List[str]] = None,
    existing_transforms: Optional[Dict[str, Dict[str, str]]] = None,
    *,
    aliases_provided: bool = False,
    transforms_provided: bool = False,
) -> Tuple[List[str], Dict[str, Dict[str, str]]]:
    """Validate and merge lane ``aliases`` and optional ``alias_transforms`` rules."""
    own_low = own_name.strip().lower()
    inline_transforms: Dict[str, Dict[str, str]] = {}

    if aliases_provided:
        if raw_aliases is None:
            aliases_in: List[Any] = []
        elif isinstance(raw_aliases, str):
            aliases_in = [a.strip() for a in raw_aliases.split(",") if a.strip()]
        elif isinstance(raw_aliases, list):
            aliases_in = raw_aliases
        else:
            raise _err("aliases must be a list or comma-separated string.", 400)
        deduped: List[str] = []
        for item in aliases_in:
            if isinstance(item, dict):
                alias_slug = _clean_slug(item.get("alias") or item.get("name"), "alias")
                if alias_slug == own_low:
                    raise _err(f"Lane '{own_low}' cannot define a transform for its own canonical name.", 400)
                if alias_slug not in deduped:
                    deduped.append(alias_slug)
                if "assigned_harness" in item and str(item.get("assigned_harness") or "").strip():
                    inline_transforms[alias_slug] = _normalize_transform_entry(
                        alias_slug, {"assigned_harness": item["assigned_harness"]}
                    )
            else:
                alias_slug = _clean_slug(item, "alias")
                if alias_slug != own_low and alias_slug not in deduped:
                    deduped.append(alias_slug)
    else:
        deduped = [a for a in (existing_aliases or []) if a.lower() != own_low]

    if transforms_provided:
        parsed_tf = _decode_transforms_input(raw_transforms)
        transforms: Dict[str, Dict[str, str]] = {}
        for k, v in parsed_tf.items():
            alias_slug = _clean_slug(k, "alias")
            if alias_slug == own_low:
                raise _err(f"Lane '{own_low}' cannot define an alias_transform for its own canonical name.", 400)
            entry = _normalize_transform_entry(alias_slug, v)
            if alias_slug not in deduped:
                deduped.append(alias_slug)
            if entry:
                transforms[alias_slug] = entry
        for k, v in inline_transforms.items():
            transforms.setdefault(k, v)
    elif aliases_provided:
        kept = {
            k: v
            for k, v in (existing_transforms or {}).items()
            if k in deduped and isinstance(v, dict) and v
        }
        kept.update(inline_transforms)
        transforms = kept
    else:
        transforms = dict(existing_transforms or {})

    return deduped, transforms


def format_alias_transforms(row: sqlite3.Row) -> Dict[str, Dict[str, str]]:
    """Decode ``lanes.alias_transforms_json`` safely (handles rows without the column)."""
    if "alias_transforms_json" not in row.keys():
        return {}
    raw = row["alias_transforms_json"]
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    out: Dict[str, Dict[str, str]] = {}
    for k, v in parsed.items():
        if not isinstance(k, str):
            continue
        if isinstance(v, dict) and v.get("assigned_harness"):
            out[k.lower()] = {"assigned_harness": str(v["assigned_harness"]).strip().lower()}
        elif isinstance(v, str) and v.strip():
            out[k.lower()] = {"assigned_harness": v.strip().lower()}
    return out


def _fetch_lane_rows(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(lanes)").fetchall()}
    if not cols:
        return []
    if "alias_transforms_json" in cols:
        return conn.execute("SELECT name, aliases_json, alias_transforms_json FROM lanes").fetchall()
    return conn.execute("SELECT name, aliases_json FROM lanes").fetchall()


def resolve_lane_transform_conn(conn: sqlite3.Connection, role: str) -> Tuple[str, Dict[str, str]]:
    """Resolve ``role`` or alias to ``(canonical_lane, transform_dict)``."""
    raw = (role or "general").strip()
    if not raw:
        return "general", {}
    if raw == "*":
        return "*", {}
    low = raw.lower()
    rows = _fetch_lane_rows(conn)
    for r in rows:
        if (r["name"] or "").lower() == low:
            return str(r["name"]), {}
    for r in rows:
        try:
            aliases = json.loads(r["aliases_json"] or "[]")
        except ValueError:
            aliases = []
        if any(str(a).strip().lower() == low for a in aliases):
            tfs = format_alias_transforms(r)
            return str(r["name"]), dict(tfs.get(low) or {})
    return raw, {}


def expand_role_family_conn(conn: sqlite3.Connection, roles: List[str]) -> List[str]:
    """Symmetrically expand each role to its lane canonical name and all registered aliases."""
    cleaned = [str(r).strip() for r in roles if str(r).strip()]
    if not cleaned or "*" in cleaned:
        return cleaned
    rows = _fetch_lane_rows(conn)
    out: List[str] = list(dict.fromkeys(cleaned))
    seen = {r.lower() for r in out}
    for r in cleaned:
        low = r.lower()
        for row in rows:
            name = str(row["name"] or "").strip()
            try:
                aliases = [str(a).strip() for a in json.loads(row["aliases_json"] or "[]") if str(a).strip()]
            except ValueError:
                aliases = []
            family = [name] + aliases
            if any(f.lower() == low for f in family if f):
                for member in family:
                    if member and member.lower() not in seen:
                        seen.add(member.lower())
                        out.append(member)
    return out


def _parse_excluded_workers(raw: Any) -> List[str]:
    if not raw:
        return []
    if isinstance(raw, list):
        return [str(w).strip() for w in raw if str(w).strip()]
    try:
        parsed = json.loads(str(raw))
    except ValueError:
        return []
    return [str(w).strip() for w in parsed if str(w).strip()] if isinstance(parsed, list) else []


def reroute_task_conn(
    store: Any,
    conn: sqlite3.Connection,
    task_id: str,
    run_id: Optional[int],
    target_role: str,
    reason: str,
    observation: str = "",
    *,
    author: str = "agent",
    worker_id: str = "",
    harness: str = "",
) -> Tuple[Dict[str, Any], Optional[Tuple[str, Dict[str, Any]]]]:
    """Atomically reroute a running task inside an open ``BEGIN IMMEDIATE`` connection.

    Enforces active ``run_id`` ownership, refuses S13 (``install_request``) and S14
    (``needs_admin``) cards with HTTP 409, appends the caller to ``excluded_workers_json``,
    closes the active run with ``outcome='rerouted'``, preserves ``observation``, and caps
    reroutes at ``REROUTE_MAX_COUNT`` (3rd reroute transitions to ``blocked/needs_input``).
    """
    if run_id is None or isinstance(run_id, (bool, float)):
        raise _err("run_id is required to reroute a running task.", 400)
    try:
        run_id_int = int(run_id)
    except (TypeError, ValueError) as exc:
        raise _err("run_id must be a positive integer.", 400) from exc
    if run_id_int < 1:
        raise _err("run_id must be a positive integer.", 400)

    raw_target = str(target_role or "").strip()
    if not raw_target:
        raise _err("target_role is required.", 400)
    if not str(reason or "").strip():
        raise _err("reason is required.", 400)

    store._sweep_expired_leases(conn)
    row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    if not row:
        raise _err(f"Task '{task_id}' not found.", 404)

    row_keys = set(row.keys())
    if "install_request_json" in row_keys and str(row["install_request_json"] or "").strip():
        raise _err("Cannot reroute a task with an install_request (S13).", 409)
    if "needs_admin" in row_keys and int(row["needs_admin"] or 0):
        raise _err("Cannot reroute a task with needs_admin=true (S14).", 409)

    store._verify_run_ownership_conn(conn, row, run_id=run_id_int, worker_id=worker_id)

    resolved_target, transform = resolve_lane_transform_conn(conn, raw_target)
    clean_reason = re.sub(
        r"\s+", " ", strip_url_query_strings(redact_secrets_s9(reason))
    ).strip()[:REROUTE_REASON_MAX_CHARS] or "Rerouted"
    clean_obs = strip_url_query_strings(redact_secrets_s9(observation or "")).strip()[:REROUTE_OBS_MAX_CHARS]

    caller_w = (worker_id or str(row["worker_id"] or "") or author or "").strip()
    excluded = _parse_excluded_workers(row["excluded_workers_json"] if "excluded_workers_json" in row_keys else "[]")
    if caller_w and caller_w.lower() not in {w.lower() for w in excluded}:
        excluded.append(caller_w)

    old_role = str(row["role"])
    if resolved_target.lower() != old_role.lower():
        from board import reliability as rel_mod
        rel_mod.clear_quarantine_for_task_conn(conn, task_id)
    new_count = int(row["reroute_count"] or 0) + 1 if "reroute_count" in row_keys else 1
    now = int(time.time())
    run_notes = (
        f"rerouted {old_role} -> {resolved_target}: {clean_reason}"
        + (f"\n\nObservation: {clean_obs}" if clean_obs else "")
    )[:RUN_NOTES_MAX_CHARS]
    conn.execute(
        "UPDATE runs SET ended_at=?, outcome='rerouted', notes=? WHERE id=? AND task_id=?",
        (now, run_notes, run_id_int, task_id),
    )

    if new_count <= REROUTE_MAX_COUNT:
        cur_aw = str(row["assigned_worker"] or "")
        new_aw: Optional[str] = None if (caller_w and cur_aw.lower() == caller_w.lower()) else (cur_aw or None)
        cur_ah = str(row["assigned_harness"] or "")
        new_ah: Optional[str] = cur_ah or transform.get("assigned_harness") or None
        conn.execute(
            "UPDATE tasks SET status='ready', role=?, reroute_count=?, excluded_workers_json=?, "
            "worker_id=NULL, harness=NULL, claim_principal=NULL, lease_expires_at=NULL, "
            "block_kind=NULL, block_reason=NULL, assigned_worker=?, assigned_harness=?, "
            "updated_at=?, status_changed_at=? WHERE id=?",
            (resolved_target, new_count, json.dumps(excluded), new_aw, new_ah, now, now, task_id),
        )
        comment_body = (
            f"[Rerouted: {old_role} -> {resolved_target} ({new_count}/{REROUTE_MAX_COUNT})] {clean_reason}"
            + (f"\nObservation: {clean_obs}" if clean_obs else "")
        )
        conn.execute(
            "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
            (task_id, author or caller_w or "agent", comment_body, now),
        )
        store._log_event(
            conn,
            task_id,
            "rerouted",
            {
                "from_role": old_role,
                "to_role": resolved_target,
                "reason": clean_reason[:200],
                "observation": clean_obs[:500],
                "reroute_count": new_count,
                "excluded_workers": excluded,
                "worker_id": caller_w,
                "author": author,
                "harness": harness,
            },
            run_id_int,
        )
        return (
            {
                "ok": True,
                "task_id": task_id,
                "status": "ready",
                "role": resolved_target,
                "from_role": old_role,
                "assigned_harness": new_ah,
                "reroute_count": new_count,
                "excluded_workers": excluded,
                "capped": False,
                "observation": clean_obs,
            },
            None,
        )

    block_reason = (
        f"Reroute limit reached ({new_count} attempts; max {REROUTE_MAX_COUNT}): {clean_reason}"
    )[:BLOCK_REASON_WITH_TAIL_MAX_CHARS]
    lock_sql = ", needs_input_locked=1" if "needs_input_locked" in row_keys else ""
    conn.execute(
        f"UPDATE tasks SET status='blocked', block_kind='needs_input', block_reason=?, "
        f"reroute_count=?, excluded_workers_json=?, worker_id=NULL, harness=NULL, "
        f"claim_principal=NULL, lease_expires_at=NULL{lock_sql}, updated_at=?, status_changed_at=? WHERE id=?",
        (block_reason, new_count, json.dumps(excluded), now, now, task_id),
    )
    comment_body = f"[Blocked: needs_input] {block_reason}" + (
        f"\nObservation: {clean_obs}" if clean_obs else ""
    )
    conn.execute(
        "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
        (task_id, author or caller_w or "agent", comment_body, now),
    )
    store._log_event(
        conn,
        task_id,
        "reroute_capped",
        {
            "from_role": old_role,
            "requested_target_role": resolved_target,
            "reason": clean_reason[:200],
            "observation": clean_obs[:500],
            "reroute_count": new_count,
            "excluded_workers": excluded,
            "worker_id": caller_w,
            "author": author,
            "harness": harness,
        },
        run_id_int,
    )
    webhook_ev = (
        "task.blocked",
        {
            "task_id": task_id,
            "title": row["title"],
            "role": old_role,
            "author": author,
            "kind": "needs_input",
            "reason": block_reason,
        },
    )
    return (
        {
            "ok": True,
            "task_id": task_id,
            "status": "blocked",
            "block_kind": "needs_input",
            "block_reason": block_reason,
            "role": old_role,
            "requested_target_role": resolved_target,
            "reroute_count": new_count,
            "excluded_workers": excluded,
            "capped": True,
            "observation": clean_obs,
        },
        webhook_ev,
    )
