#!/usr/bin/env python3
"""board/collaboration.py — Cross-agent handoff normalization, upstream dossiers, claim context & git proof (stdlib only).

Provenance: Assisted by Google Antigravity | Models: Gemini 4 Neon (High) | 2026-12-31T00:55:00Z | Ref: GBK-d0dd6d55
"""

from __future__ import annotations

import hashlib, json, re, sqlite3, subprocess
from pathlib import Path
from typing import Any, Dict, List, Optional

from board import deliverables as deliverables_mod
from board.hygiene_and_reroute import redact_secrets_s9, strip_url_query_strings

MAX_CONCLUSION_CHARS, MAX_HEADLINE_CHARS, MAX_OBSERVATION_CHARS = 1200, 240, 3000
MAX_CAVEATS_CHARS, MAX_VERIFICATION_CHARS, MAX_NEXT_ACTION_CHARS = 600, 400, 300
MAX_LOGIC_CHAIN_CHARS, MAX_EVIDENCE_CHARS, MAX_ARTIFACTS_CHARS = 4000, 4000, 4000
MAX_CHANGED_FILES, MAX_DIFF_STAT_CHARS, MAX_PATCH_CHARS = 80, 2000, 32768
MAX_UPSTREAM_ENTRY_CHARS, MAX_UPSTREAM_TOTAL_CHARS = 2500, 12000

_BOILERPLATE_CAVEATS = frozenset({"none", "n/a", "na", "no caveats", "no caveat", "nil", "nothing", "no risks", "-"})
_SHA_CLEAN_RE = re.compile(r"[^0-9A-Za-z._/~^-]")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


def _scrub(val: Any) -> str:
    return "" if val is None else redact_secrets_s9(strip_url_query_strings(str(val))).strip()


def _cap(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: max(0, limit)] if limit <= 1 else text[: limit - 1].rstrip() + "…"


def clean_caveats(raw: Any, *, max_chars: int = MAX_CAVEATS_CHARS) -> str:
    """Strip useless boilerplate caveats ('none', 'n/a', 'no caveats', 'nil') and cap length."""
    s = _scrub(raw)
    norm = re.sub(r"[\s.!;,:-]+$", "", s.lower()).strip() if s else ""
    return "" if (not norm or norm in _BOILERPLATE_CAVEATS) else _cap(s, max_chars)


def compute_decision_headline(text: Any) -> str:
    """Derive a concise <= 240-char single-line headline from conclusion or evidence."""
    s = _scrub(text)
    first = next((ln.strip() for ln in s.splitlines() if ln.strip()), "") if s else ""
    return _cap(re.sub(r"\s+", " ", first).strip(), MAX_HEADLINE_CHARS) if first else ""


def normalize_evidence_json(raw: Any) -> Dict[str, Any]:
    """Validate and S9-scrub portable git proof metadata for ``handoffs.evidence_json``."""
    if raw is None or raw in ("", "{}"):
        return {}
    if isinstance(raw, str):
        try:
            d = json.loads(raw)
        except ValueError:
            return {}
    elif isinstance(raw, dict):
        d = raw
    else:
        return {}
    if not isinstance(d, dict) or not d:
        return {}

    base_sha = _SHA_CLEAN_RE.sub("", str(d.get("base_sha") or "").strip())[:64]
    head_sha = _SHA_CLEAN_RE.sub("", str(d.get("head_sha") or "").strip())[:64]
    raw_branch = str(d.get("branch_name") or "").strip()
    branch_name = "" if raw_branch == "HEAD" else _scrub(raw_branch)[:200]
    dirty = bool(d.get("dirty", False))

    rf = d.get("changed_files")
    items = rf if isinstance(rf, list) else (rf.splitlines() if isinstance(rf, str) and rf.strip() else [])
    changed_files: List[str] = []
    for item in items:
        if isinstance(item, dict):
            st, pt = str(item.get("status") or "").strip(), str(item.get("path") or "").strip()
            entry = f"{st}\t{pt}".strip() if st and pt else (pt or st)
        else:
            entry = str(item or "").strip()
        clean_entry = _cap(_scrub(entry), 300)
        if clean_entry:
            changed_files.append(clean_entry)
        if len(changed_files) >= MAX_CHANGED_FILES:
            break

    diff_stat = _cap(_scrub(d.get("diff_stat") or ""), MAX_DIFF_STAT_CHARS)
    raw_patch = d.get("patch_snapshot")
    sp = redact_secrets_s9(strip_url_query_strings(str(raw_patch))) if raw_patch not in (None, "") else ""
    calc_sha = hashlib.sha256(sp.encode("utf-8", errors="replace")).hexdigest() if sp else ""
    prov_trunc, prov_sha = bool(d.get("patch_truncated", False)), str(d.get("patch_sha256") or "").strip().lower()
    patch_snapshot, patch_truncated = (sp[:MAX_PATCH_CHARS], True) if len(sp) > MAX_PATCH_CHARS else (sp, prov_trunc)
    patch_sha256 = prov_sha if (prov_trunc and _HEX64_RE.match(prov_sha)) else calc_sha

    if not any((base_sha, head_sha, branch_name, dirty, changed_files, diff_stat, patch_snapshot, patch_sha256)):
        return {}
    return {
        "base_sha": base_sha, "head_sha": head_sha, "branch_name": branch_name, "dirty": dirty,
        "changed_files": changed_files, "diff_stat": diff_stat, "patch_snapshot": patch_snapshot,
        "patch_truncated": patch_truncated, "patch_sha256": patch_sha256,
    }


def normalize_handoff_fields(
    observation: Any = "", conclusion: Any = "", logic_chain: Any = "", caveats: Any = "",
    verification_method: Any = "", artifacts: Any = "", next_human_action: Any = "", evidence: Any = None,
) -> Dict[str, Any]:
    """Sanitize, deduplicate boilerplate caveats, and safely cap handoff fields (never 400 on length)."""
    obs_c, concl_c = _cap(_scrub(observation), MAX_OBSERVATION_CHARS), _cap(_scrub(conclusion), MAX_CONCLUSION_CHARS)
    cav_c = clean_caveats(caveats, max_chars=MAX_CAVEATS_CHARS)
    ver_c = clean_caveats(verification_method, max_chars=MAX_VERIFICATION_CHARS)
    ev_dict = normalize_evidence_json(evidence)
    return {
        "observation": obs_c, "conclusion": concl_c, "decision_headline": compute_decision_headline(concl_c),
        "logic_chain": _cap(_scrub(logic_chain), MAX_LOGIC_CHAIN_CHARS), "caveats": cav_c,
        "verification_method": ver_c, "artifacts": _cap(_scrub(artifacts), MAX_ARTIFACTS_CHARS),
        "next_human_action": _cap(_scrub(next_human_action), MAX_NEXT_ACTION_CHARS),
        "evidence": ev_dict, "evidence_json": json.dumps(ev_dict),
        "branch_name": str(ev_dict.get("branch_name") or ""),
        "result_summary": concl_c, "verification_summary": ver_c,
    }


def normalize_complete_fields(
    evidence: Any = "", next_human_action: Any = "", verification_method: Any = "", branch_name: Any = "",
) -> Dict[str, str]:
    """Sanitize and safely cap completion fields (never 400 on length)."""
    ev_c = _cap(_scrub(evidence), MAX_EVIDENCE_CHARS)
    ver_c = clean_caveats(verification_method, max_chars=MAX_VERIFICATION_CHARS)
    raw_br = str(branch_name or "").strip()
    return {
        "evidence": ev_c, "next_human_action": _cap(_scrub(next_human_action), MAX_NEXT_ACTION_CHARS),
        "verification_summary": ver_c, "result_summary": _cap(ev_c, MAX_CONCLUSION_CHARS),
        "decision_headline": compute_decision_headline(ev_c),
        "branch_name": "" if raw_br == "HEAD" else _scrub(raw_br)[:200],
    }


def record_task_output_conn(
    conn: sqlite3.Connection, task_id: str, *,
    result_summary: str = "", verification_summary: str = "", branch_name: Optional[str] = None,
) -> None:
    """Persist S9-scrubbed ``result_summary``, ``verification_summary``, and non-empty ``branch_name``."""
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
    res_c = _cap(_scrub(result_summary), MAX_CONCLUSION_CHARS)
    ver_c = clean_caveats(verification_summary, max_chars=MAX_VERIFICATION_CHARS)
    raw_br = "" if branch_name is None else str(branch_name).strip()
    br_c = "" if raw_br == "HEAD" else _scrub(raw_br)[:200]
    pairs = [(c, v) for c, v in (("result_summary", res_c), ("verification_summary", ver_c), ("branch_name", br_c)) if c in cols and v]
    if pairs:
        conn.execute(f"UPDATE tasks SET {', '.join(f'{c}=?' for c, _ in pairs)} WHERE id=?", [*(v for _, v in pairs), task_id])


def _fit_upstream_entry(entry: Dict[str, Any], limit: int) -> Dict[str, Any]:
    out = dict(entry)
    if len(json.dumps(out)) <= limit:
        return out
    for field, cap_len in (("observation", 320), ("changed_files", 8), ("artifacts", 180), ("caveats", 160), ("reviewer_notes", 160)):
        if field == "changed_files" and isinstance(out.get(field), list):
            out[field] = out[field][:cap_len]
        elif isinstance(out.get(field), str) and out[field]:
            out[field] = _cap(out[field], cap_len)
        if len(json.dumps(out)) <= limit:
            return out
    out.update({"observation": "", "changed_files": [], "conclusion": _cap(str(out.get("conclusion") or ""), max(120, limit // 3))})
    return out


def _comp_ts(tr: sqlite3.Row) -> int:
    keys = set(tr.keys())
    return next((int(tr[c]) for c in ("completed_at", "updated_at", "created_at") if c in keys and tr[c]), 0)


def build_upstream_outputs_conn(
    conn: sqlite3.Connection, deps_by_task: Dict[str, List[str]],
) -> Dict[str, List[Dict[str, Any]]]:
    """Build universal S9-scrubbed upstream dossiers for all completed dependencies."""
    all_ups = list({uid for deps in deps_by_task.values() for uid in deps if uid})
    if not all_ups:
        return {}
    t_rows = conn.execute(f"SELECT * FROM tasks WHERE id IN ({','.join('?' for _ in all_ups)})", all_ups).fetchall()
    completed_tasks = {
        str(tr["id"]): tr for tr in t_rows
        if str(tr["status"] or "") == "done" or (str(tr["status"] or "") == "archived" and ("completed_at" in tr.keys() and tr["completed_at"] is not None))
    }
    if not completed_tasks:
        return {}

    c_ids = list(completed_tasks.keys())
    latest_ho: Dict[str, sqlite3.Row] = {}
    for hr in conn.execute(f"SELECT * FROM handoffs WHERE task_id IN ({','.join('?' for _ in c_ids)}) ORDER BY id DESC", c_ids).fetchall():
        latest_ho.setdefault(str(hr["task_id"]), hr)

    need_cmt = [u for u, tr in completed_tasks.items() if u not in latest_ho and not str(tr["result_summary"] if "result_summary" in tr.keys() else "").strip()]
    comp_comments: Dict[str, str] = {}
    if need_cmt:
        for cr in conn.execute(
            f"SELECT task_id, body FROM comments WHERE task_id IN ({','.join('?' for _ in need_cmt)}) AND body LIKE '[Completed]%' ORDER BY id DESC",
            need_cmt,
        ).fetchall():
            uid, rb = str(cr["task_id"]), str(cr["body"] or "")
            comp_comments.setdefault(uid, rb[len("[Completed]"):].strip() if rb.startswith("[Completed]") else rb.strip())

    dossier_by_uid: Dict[str, Dict[str, Any]] = {}
    for uid, tr in completed_tasks.items():
        tk = set(tr.keys())
        hr = latest_ho.get(uid)
        hk = set(hr.keys()) if hr is not None else set()
        ev = normalize_evidence_json(hr["evidence_json"]) if (hr is not None and "evidence_json" in hk) else {}
        res_sum = str(tr["result_summary"] or "").strip() if "result_summary" in tk else ""
        ver_sum = str(tr["verification_summary"] or "").strip() if "verification_summary" in tk else ""
        concl_raw = str(hr["conclusion"] or "").strip() if (hr is not None and str(hr["conclusion"] or "").strip()) else (res_sum or comp_comments.get(uid, ""))
        author_raw = str(hr["author"] or "") if hr is not None else str(tr["worker_id"] or (tr["builder_worker"] if "builder_worker" in tk else "") or tr["created_by"] or "")
        harness_raw = str(hr["harness"] or "") if (hr is not None and hr["harness"]) else str(tr["harness"] or (tr["builder_harness"] if "builder_harness" in tk else "") or "")
        entry = {
            "task_id": uid, "title": _cap(_scrub(tr["title"] or ""), 240),
            "step_key": str(tr["step_key"] or "") if "step_key" in tk else "",
            "role": str(tr["role"] or "general"), "author": _cap(_scrub(author_raw), 120), "harness": harness_raw[:64],
            "observation": _cap(_scrub(hr["observation"] if hr is not None else ""), 900),
            "conclusion": _cap(_scrub(concl_raw), 900),
            "verification_method": _cap(_scrub((hr["verification_method"] if hr is not None else "") or ver_sum), 300),
            "caveats": clean_caveats(hr["caveats"] if hr is not None else "", max_chars=300),
            "artifacts": _cap(_scrub(hr["artifacts"] if hr is not None else ""), 400),
            "deliverables": deliverables_mod.parse_deliverables(tr["deliverables_json"] if "deliverables_json" in tk else "[]"),
            "branch_name": str(ev.get("branch_name") or tr["branch_name"] or "")[:200],
            "head_sha": str(ev.get("head_sha") or "")[:64],
            "changed_files": list(ev.get("changed_files") or [])[:25],
            "reviewer_notes": _cap(_scrub(hr["verify_notes"] if (hr is not None and "verify_notes" in hk) else ""), 300),
            "created_at": int((hr["created_at"] if hr is not None else 0) or _comp_ts(tr)),
        }
        dossier_by_uid[uid] = _fit_upstream_entry(entry, MAX_UPSTREAM_ENTRY_CHARS)

    out: Dict[str, List[Dict[str, Any]]] = {}
    for tid, deps in deps_by_task.items():
        items = [dossier_by_uid[u] for u in deps if u in dossier_by_uid]
        if items and len(json.dumps(items)) > MAX_UPSTREAM_TOTAL_CHARS:
            per_budget = max(350, MAX_UPSTREAM_TOTAL_CHARS // max(1, len(items)))
            items = [_fit_upstream_entry(it, per_budget) for it in items]
            while items and len(json.dumps(items)) > MAX_UPSTREAM_TOTAL_CHARS:
                items.pop()
        out[tid] = items
    return out


def attach_claim_context_conn(
    conn: sqlite3.Connection, task_dict: Dict[str, Any], *, claim_kind: str = "build",
) -> Dict[str, Any]:
    """Attach canonical ``claim_context`` for CLI workers and Cloud MCP builders/reviewers."""
    tid, norm_kind = str(task_dict.get("id") or ""), ("review" if claim_kind == "review" else "build")
    de_rows = conn.execute(
        "SELECT id, task_id, harness, author, approach, why_failed, evidence, created_at FROM dead_ends WHERE task_id=? ORDER BY id DESC LIMIT 10",
        (tid,),
    ).fetchall()
    dead_ends = [{
        "id": int(r["id"]), "task_id": str(r["task_id"]), "harness": str(r["harness"] or ""),
        "author": _scrub(r["author"] or ""), "approach": _cap(_scrub(r["approach"] or ""), 400),
        "why_failed": _cap(_scrub(r["why_failed"] or ""), 600),
        "evidence": _cap(_scrub(r["evidence"] or ""), 600), "created_at": int(r["created_at"] or 0),
    } for r in de_rows]
    prior_notes = ""
    if int(task_dict.get("review_round") or 0) > 0:
        hr_chg = conn.execute(
            "SELECT verified_by, verify_notes FROM handoffs WHERE task_id=? AND verify_outcome='changes_requested' "
            "AND COALESCE(verify_notes, '') != '' ORDER BY verified_at DESC, id DESC LIMIT 1", (tid,),
        ).fetchone()
        if hr_chg and str(hr_chg["verify_notes"] or "").strip():
            prior_notes = _cap(f"{_scrub(hr_chg['verified_by'] or 'reviewer')}: {_scrub(hr_chg['verify_notes'])}", 1500)
        else:
            cr = conn.execute("SELECT body FROM comments WHERE task_id=? AND body LIKE '[Changes requested%' ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
            if cr:
                prior_notes = _cap(_scrub(cr["body"] or ""), 1500)

    ctx: Dict[str, Any] = {
        "claim_kind": norm_kind, "body": redact_secrets_s9(str(task_dict.get("body") or "")),
        "acceptance": redact_secrets_s9(str(task_dict.get("acceptance") or "")),
        "upstream_outputs": list(task_dict.get("upstream_outputs") or task_dict.get("upstream_handoffs") or []),
        "dead_ends": dead_ends, "prior_review_notes": prior_notes,
    }
    if norm_kind == "build":
        from board import reliability as rel_mod

        prior_ie = rel_mod.get_prior_incomplete_exit_conn(conn, tid)
        if prior_ie:
            ctx["prior_incomplete_exit"] = prior_ie
    if norm_kind == "review":
        hr = conn.execute("SELECT * FROM handoffs WHERE task_id=? ORDER BY id DESC LIMIT 1", (tid,)).fetchone()
        latest_ho, ev = None, {}
        if hr is not None:
            ev = normalize_evidence_json(hr["evidence_json"] if "evidence_json" in hr.keys() else "{}")
            latest_ho = {
                "id": int(hr["id"]), "run_id": hr["run_id"], "author": _scrub(hr["author"] or ""),
                "harness": str(hr["harness"] or ""),
                "observation": _cap(_scrub(hr["observation"] or ""), MAX_OBSERVATION_CHARS),
                "conclusion": _cap(_scrub(hr["conclusion"] or ""), MAX_CONCLUSION_CHARS),
                "logic_chain": _cap(_scrub(hr["logic_chain"] or ""), MAX_LOGIC_CHAIN_CHARS),
                "verification_method": _cap(_scrub(hr["verification_method"] or ""), MAX_VERIFICATION_CHARS),
                "caveats": clean_caveats(hr["caveats"] or ""),
                "artifacts": _cap(_scrub(hr["artifacts"] or ""), MAX_ARTIFACTS_CHARS),
                "evidence": ev, "created_at": int(hr["created_at"] or 0),
            }
        delivs = list(task_dict.get("deliverables") or deliverables_mod.parse_deliverables(task_dict.get("deliverables_json")))
        if not delivs and latest_ho:
            delivs = deliverables_mod.extract_deliverables(text=f"{latest_ho['artifacts']}\n{latest_ho['conclusion']}")
        has_repo = bool(str(task_dict.get("repo") or "").strip())
        has_proof = bool(ev.get("head_sha") or ev.get("patch_snapshot") or any(d.get("url") for d in delivs))
        ctx["latest_handoff"], ctx["unverifiable_code_handoff"] = latest_ho, bool(has_repo and not has_proof)

    task_dict.setdefault("dead_ends", dead_ends)
    task_dict["claim_kind"], task_dict["claim_context"] = norm_kind, ctx
    return task_dict


def _git_out(work_dir: Path, args: List[str]) -> Optional[str]:
    try:
        proc = subprocess.run(
            ["git", *args], cwd=str(work_dir), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def capture_local_git_evidence(
    cwd: Optional[Path | str] = None, base_sha_hint: str = "", require_clean: bool = False,
) -> Dict[str, Any]:
    """Capture portable S9-scrubbed git commit & diff proof from a local worktree."""
    work_dir = Path(cwd) if cwd is not None else Path.cwd()
    if not work_dir.is_dir() or (_git_out(work_dir, ["rev-parse", "--is-inside-work-tree"]) or "").strip().lower() != "true":
        return {}
    dirty = bool((_git_out(work_dir, ["status", "--porcelain"]) or "").strip())
    if dirty and require_clean:
        raise ValueError(
            "Uncommitted changes in worktree. Commit your changes to the card branch before handing off "
            "so the reviewer can verify your exact commit."
        )
    br_out = (_git_out(work_dir, ["rev-parse", "--abbrev-ref", "HEAD"]) or "").strip()
    branch_name = "" if br_out == "HEAD" else br_out
    head_sha = (_git_out(work_dir, ["rev-parse", "HEAD"]) or "").strip()
    if not head_sha:
        return normalize_evidence_json({"branch_name": branch_name, "dirty": dirty})

    hint = (base_sha_hint or "").strip()
    base_sha = (_git_out(work_dir, ["rev-parse", "--verify", "--quiet", f"{hint}^{{commit}}"]) or "").strip() if hint else ""
    if not base_sha:
        base_sha = (_git_out(work_dir, ["merge-base", "HEAD", "origin/main"]) or "").strip()
    if not base_sha:
        mb_main = (_git_out(work_dir, ["merge-base", "HEAD", "main"]) or "").strip()
        if mb_main and (branch_name not in ("", "main", "master") or mb_main != head_sha):
            base_sha = mb_main
    if not base_sha:
        base_sha = (_git_out(work_dir, ["rev-parse", "--verify", "--quiet", "HEAD~1^{commit}"]) or "").strip() or head_sha

    changed_files, diff_stat, patch_snapshot = [], "", ""
    if base_sha and base_sha != head_sha:
        ns_out = _git_out(work_dir, ["diff", "--name-status", f"{base_sha}..{head_sha}"]) or ""
        changed_files = [ln.strip() for ln in ns_out.splitlines() if ln.strip()]
        diff_stat = (_git_out(work_dir, ["diff", "--stat", f"{base_sha}..{head_sha}"]) or "").strip()
        patch_snapshot = _git_out(work_dir, ["diff", "--unified=3", f"{base_sha}..{head_sha}"]) or ""
    return normalize_evidence_json({
        "base_sha": base_sha, "head_sha": head_sha, "branch_name": branch_name, "dirty": dirty,
        "changed_files": changed_files, "diff_stat": diff_stat, "patch_snapshot": patch_snapshot,
    })
