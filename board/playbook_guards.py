#!/usr/bin/env python3
"""board/playbook_guards.py — Lead playbook authoring RBAC, origin-meet invariant & S9/S12 sanitization (stdlib only).

Enforces who may create/update/delete custom Swarm Playbooks (`admin` or unbound
`orchestrator`, never `advisor` or `bound_worker_id`), protects built-in and
human-authored/approved playbooks from non-human overwrite, enforces the
Origin-Meet launch provenance invariant, rejects privileged S10/S13/S14 keys,
validates lane scope, applies S9/S12 sanitization, and enforces playbook quotas.

Provenance:
- Assistant Involvement: Assisted by Google Antigravity
- Models: Gemini 4 Neon (High)
- Timestamp: 2026-12-31T00:55:00Z
- Ref: GBK-e2d6504a
"""

from __future__ import annotations

import os
import re
import time
from typing import Any, Dict, List, Optional

from board import hygiene_and_reroute as hr_mod
from board.tokens import authorized_for_role, is_advisor, is_human

FORBIDDEN_PLAYBOOK_KEYS: frozenset[str] = frozenset({
    "install_request", "install_request_json", "needs_admin",
    "admin_policy", "admin_policy_json", "allow_metered",
})
MAX_CUSTOM_PLAYBOOKS = 50
MAX_UNAPPROVED_AGENT_PLAYBOOKS = 20
DEFAULT_AGENT_PLAYBOOK_HOURLY_CAP = 10
MAX_PLAYBOOK_PARAMS = 16
MAX_PARAM_TEXT_LEN = 500
MAX_STEP_TITLE_LEN = 200
MAX_STEP_BODY_LEN = 4000

_TEMPLATE_VAR_RE = re.compile(r"\{\{\s*[a-zA-Z0-9_-]+\s*\}\}")
_SETUP_ACTION_RE = re.compile(
    r"(?im)^[ \t]*>?[ \t]*setup\s+action\s*:\s*`?setup:[^`\r\n]*`?[ \t]*$|(?:>[ \t]*)?setup\s+action\s*:\s*`setup:[^`]*`"
)


def _err(msg: str, status_code: int = 400) -> Exception:
    from board.store import BoardError

    return BoardError(msg, status_code)


def can_author_playbooks(identity: Optional[Dict[str, Any]]) -> bool:
    """True for non-advisor, unbound identities holding `admin` or `orchestrator`."""
    if not isinstance(identity, dict) or is_advisor(identity) or str(identity.get("bound_worker_id") or "").strip():
        return False
    return bool(identity.get("admin")) or bool(identity.get("orchestrator"))


def compute_playbook_launch_origin(launcher_origin: str, playbook: Dict[str, Any]) -> str:
    """Compute S1 origin-meet of launcher identity and playbook provenance."""
    l_orig = str(launcher_origin or "agent").strip().lower()
    pb = playbook or {}
    pb_trusted = bool(pb.get("builtin")) or str(pb.get("origin") or "").strip().lower() == "human" or bool(str(pb.get("approved_by") or "").strip())
    if l_orig == "human" and pb_trusted:
        return "human"
    return "orchestrator" if l_orig in ("human", "orchestrator") else "agent"


def sanitize_playbook_text(value: Any) -> str:
    """Apply S9 secret redaction, URL query-string stripping, and S12 setup-directive removal."""
    if value is None:
        return ""
    s = _SETUP_ACTION_RE.sub("", hr_mod.redact_secrets_s9(hr_mod.strip_url_query_strings(str(value))))
    return re.sub(r"\n{3,}", "\n\n", s)


def _reject_privileged_keys(obj: Any) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if str(k) in FORBIDDEN_PLAYBOOK_KEYS:
                raise _err(f"Privileged field '{k}' is not allowed in playbooks.", 400)
            _reject_privileged_keys(v)
    elif isinstance(obj, list):
        for item in obj:
            _reject_privileged_keys(item)


def _check_concrete_role(role_val: str, label: str, identity: Dict[str, Any], store: Any) -> None:
    clean = str(role_val or "").strip()
    if not clean or _TEMPLATE_VAR_RE.search(clean):
        return
    if clean == "*":
        raise _err(f"Wildcard '*' is not a valid lane in {label}.", 400)
    resolve_fn = getattr(store, "resolve_lane", None)
    if not authorized_for_role(identity, clean, resolve_lane=resolve_fn):
        raise _err(f"Token is not authorized for lane '{clean}' in {label}.", 403)


def _check_playbook_quotas(store: Any, identity: Dict[str, Any], *, is_create: bool, now: Optional[int] = None) -> None:
    if store is None:
        return
    now_ts = int(time.time()) if now is None else int(now)
    raw_cap = os.environ.get("AGENT_BOARD_PLAYBOOK_HOURLY_CAP", str(DEFAULT_AGENT_PLAYBOOK_HOURLY_CAP))
    hourly_cap = max(1, int(raw_cap or DEFAULT_AGENT_PLAYBOOK_HOURLY_CAP))
    conn = store._connect()
    try:
        if is_create:
            total_custom = int(conn.execute("SELECT COUNT(*) FROM playbooks WHERE COALESCE(builtin, 0) = 0").fetchone()[0])
            if total_custom >= MAX_CUSTOM_PLAYBOOKS:
                raise _err(f"Custom playbook cap ({MAX_CUSTOM_PLAYBOOKS} total) exceeded.", 429)
            if not is_human(identity):
                q_unapp = "SELECT COUNT(*) FROM playbooks WHERE COALESCE(builtin, 0) = 0 AND COALESCE(origin, 'human') != 'human' AND COALESCE(approved_by, '') = ''"
                if int(conn.execute(q_unapp).fetchone()[0]) >= MAX_UNAPPROVED_AGENT_PLAYBOOKS:
                    raise _err(f"Unapproved agent-authored playbook cap ({MAX_UNAPPROVED_AGENT_PLAYBOOKS}) exceeded.", 429)
        if not is_human(identity):
            q_hr = "SELECT COUNT(*) FROM playbooks WHERE COALESCE(builtin, 0) = 0 AND COALESCE(origin, 'human') != 'human' AND updated_at >= ?"
            if int(conn.execute(q_hr, (now_ts - 3600,)).fetchone()[0]) >= hourly_cap:
                raise _err(f"Non-human playbook write rate cap ({hourly_cap}/hr) exceeded.", 429)
    finally:
        conn.close()


def validate_and_sanitize_playbook_write(
    payload: Dict[str, Any], *, identity: Dict[str, Any], store: Any,
    existing: Optional[Dict[str, Any]] = None, now: Optional[int] = None,
) -> Dict[str, Any]:
    """Validate RBAC, privileged-key ban, lane scope, S9/S12 sanitization, bounds & quotas."""
    if not isinstance(payload, dict):
        raise _err("Playbook payload must be a JSON object.", 400)
    if not can_author_playbooks(identity):
        raise _err("Playbook authoring requires a human admin or unbound orchestrator token.", 403)
    if existing:
        if existing.get("builtin"):
            raise _err("Built-in playbooks cannot be modified; clone into a custom playbook instead.", 403)
        if not is_human(identity) and (str(existing.get("origin") or "").strip().lower() == "human" or bool(str(existing.get("approved_by") or "").strip())):
            raise _err("Lead agents cannot overwrite human-authored or human-approved playbooks; clone to a new playbook_id instead.", 403)

    _reject_privileged_keys(payload)
    out: Dict[str, Any] = dict(payload)

    for key, max_len, strip_ws in (
        ("name", MAX_STEP_TITLE_LEN, True), ("description", MAX_STEP_BODY_LEN, True),
        ("title_template", MAX_STEP_TITLE_LEN, True), ("body_template", MAX_STEP_BODY_LEN, False),
        ("default_repo", MAX_PARAM_TEXT_LEN, True),
    ):
        if key in out and out[key] is not None:
            clean = sanitize_playbook_text(out[key])
            clean = clean.strip() if strip_ws else clean
            if len(clean) > max_len:
                raise _err(f"Playbook '{key}' exceeds {max_len} characters.", 400)
            out[key] = clean

    if "default_role" in out and out["default_role"] is not None:
        out["default_role"] = sanitize_playbook_text(out["default_role"]).strip() or "general"
    eff_default_role = str(out.get("default_role") or (existing.get("default_role") if existing else None) or "general").strip() or "general"
    if "default_role" in out or existing is None:
        _check_concrete_role(eff_default_role, "default_role", identity, store)

    if "params" in out and out["params"] is not None:
        if not isinstance(out["params"], list):
            raise _err("params must be a list of parameter objects.", 400)
        if len(out["params"]) > MAX_PLAYBOOK_PARAMS:
            raise _err(f"Playbook cannot declare more than {MAX_PLAYBOOK_PARAMS} parameters.", 400)
        clean_params: List[Dict[str, Any]] = []
        for idx, raw_p in enumerate(out["params"]):
            p_obj = {"name": raw_p} if isinstance(raw_p, str) else (dict(raw_p) if isinstance(raw_p, dict) else None)
            if p_obj is None:
                raise _err(f"params[{idx}] must be an object.", 400)
            for p_field, cap in (("label", MAX_STEP_TITLE_LEN), ("default", MAX_PARAM_TEXT_LEN), ("placeholder", MAX_PARAM_TEXT_LEN)):
                if p_field in p_obj and p_obj[p_field] is not None:
                    val = sanitize_playbook_text(p_obj[p_field]).strip() if p_field == "label" else sanitize_playbook_text(p_obj[p_field])
                    if len(val) > cap:
                        raise _err(f"params[{idx}].{p_field} exceeds {cap} characters.", 400)
                    p_obj[p_field] = val
            clean_params.append(p_obj)
        out["params"] = clean_params

    if "steps" in out and out["steps"] is not None:
        if not isinstance(out["steps"], list):
            raise _err("steps must be a list of step objects.", 400)
        clean_steps: List[Dict[str, Any]] = []
        for idx, raw_st in enumerate(out["steps"]):
            if not isinstance(raw_st, dict):
                raise _err(f"steps[{idx}] must be an object.", 400)
            st = dict(raw_st)
            st["title"] = sanitize_playbook_text(st.get("title") or "").strip()
            if len(st["title"]) > MAX_STEP_TITLE_LEN:
                raise _err(f"steps[{idx}].title exceeds {MAX_STEP_TITLE_LEN} characters.", 400)
            if "body" in st and st["body"] is not None:
                st["body"] = sanitize_playbook_text(st["body"])
                if len(st["body"]) > MAX_STEP_BODY_LEN:
                    raise _err(f"steps[{idx}].body exceeds {MAX_STEP_BODY_LEN} characters.", 400)
            for opt_k in ("acceptance", "repo", "role"):
                if opt_k in st and st[opt_k] is not None:
                    st[opt_k] = sanitize_playbook_text(st[opt_k]).strip() if opt_k != "acceptance" else sanitize_playbook_text(st[opt_k])
            _check_concrete_role(str(st.get("role") or "").strip() or eff_default_role, f"steps[{idx}].role", identity, store)
            clean_steps.append(st)
        out["steps"] = clean_steps
    elif existing:
        for idx, ex_st in enumerate(existing.get("steps") or []):
            if isinstance(ex_st, dict):
                _check_concrete_role(str(ex_st.get("role") or "").strip() or eff_default_role, f"steps[{idx}].role", identity, store)

    if "synthesis" in out and out["synthesis"] is not None:
        if not isinstance(out["synthesis"], dict):
            raise _err("synthesis must be an object or null.", 400)
        syn = dict(out["synthesis"])
        if "title" in syn and syn["title"] is not None:
            syn["title"] = sanitize_playbook_text(syn["title"]).strip()
            if len(syn["title"]) > MAX_STEP_TITLE_LEN:
                raise _err(f"synthesis.title exceeds {MAX_STEP_TITLE_LEN} characters.", 400)
        if "body" in syn and syn["body"] is not None:
            syn["body"] = sanitize_playbook_text(syn["body"])
            if len(syn["body"]) > MAX_STEP_BODY_LEN:
                raise _err(f"synthesis.body exceeds {MAX_STEP_BODY_LEN} characters.", 400)
        if "role" in syn and syn["role"] is not None:
            syn["role"] = sanitize_playbook_text(syn["role"]).strip()
        _check_concrete_role(str(syn.get("role") or "").strip() or eff_default_role, "synthesis.role", identity, store)
        out["synthesis"] = syn
    elif existing and "synthesis" not in out and isinstance(existing.get("synthesis"), dict):
        _check_concrete_role(str(existing["synthesis"].get("role") or "").strip() or eff_default_role, "synthesis.role", identity, store)

    _check_playbook_quotas(store, identity, is_create=(existing is None), now=now)
    return out


def validate_playbook_delete(existing: Dict[str, Any], identity: Dict[str, Any]) -> None:
    """Validate RBAC and provenance protections before deleting a playbook."""
    if not can_author_playbooks(identity):
        raise _err("Deleting playbooks requires a human admin or unbound orchestrator token.", 403)
    if existing.get("builtin"):
        raise _err("Built-in playbooks cannot be deleted.", 400)
    if not is_human(identity) and (
        str(existing.get("origin") or "").strip().lower() == "human"
        or bool(str(existing.get("approved_by") or "").strip())
    ):
        raise _err("Lead agents cannot delete human-authored or human-approved playbooks.", 403)
