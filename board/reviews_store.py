#!/usr/bin/env python3
"""board/reviews_store.py — Pair-tier review workflow mixin (stdlib only)."""

from __future__ import annotations

import re
import sqlite3
import time
from typing import Any, Dict, List, Optional

from board import collaboration as collab_mod
from board.hygiene_and_reroute import redact_secrets_s9, strip_url_query_strings
from board.webhooks import emit_event
from board.workflows import find_newly_unblocked_conn

MIN_APPROVAL_NOTES_LEN = 16
_RUBBER_STAMP_NOTES = frozenset({
    "lgtm", "looks good", "looks good to me", "approved", "approve",
    "ok", "okay", "ship it", "good", "all good", "yes", "1",
})


def _is_substantive_approval_notes(notes: str) -> bool:
    clean = (notes or "").strip()
    if len(clean) < MIN_APPROVAL_NOTES_LEN:
        return False
    norm = re.sub(r"\s+", " ", re.sub(r"[^a-z0-9\s]+", " ", clean.lower())).strip()
    if not norm or norm in _RUBBER_STAMP_NOTES:
        return False
    return len(set(norm.split())) >= 2


class ReviewsStoreMixin:
    """Mixin providing builder/reviewer separation and pair-review verdicts for BoardStore."""

    def _resolve_reviewer_type_conn(
        self, conn: sqlite3.Connection, lane: str, tier: str, reviewer_type: Optional[str]
    ) -> tuple[str, List[str]]:
        """Validate who may review a card. Returns (canonical reviewer_type, warnings)."""
        from board.store import BoardError, REVIEWER_OTHER_TYPE

        rt = (reviewer_type or "").strip().lower()
        if rt and tier != "pair":
            raise BoardError("reviewer_type only applies to pair-tier cards.", 400)
        if tier != "pair":
            return "", []
        now = int(time.time())
        online = [
            r
            for r in conn.execute("SELECT * FROM workers WHERE paused=0").fetchall()
            if self._worker_online(r, now) and ("*" in self._worker_lanes(r) or lane.lower() in self._worker_lanes(r))
        ]
        warnings: List[str] = []
        if rt in ("", "any"):
            if len(online) < 2:
                warnings.append(
                    f"Pair cards need two different agents, and {len(online)} worker(s) covering lane '{lane}' "
                    "are online. The card waits in review until a second agent can check it."
                )
            return "", warnings
        if rt in (REVIEWER_OTHER_TYPE, "other", "different", "different-type"):
            types = {str(r["harness"] or "").lower() for r in online}
            if len(types) < 2:
                warnings.append(
                    f"This card needs a reviewer of a different agent type, and only {len(types)} agent type(s) "
                    f"covering lane '{lane}' are online."
                )
            return REVIEWER_OTHER_TYPE, warnings
        row = conn.execute("SELECT id FROM harnesses WHERE lower(id)=?", (rt,)).fetchone()
        if not row:
            known = [str(r["id"]) for r in conn.execute("SELECT id FROM harnesses ORDER BY id").fetchall()]
            raise BoardError(
                f"Unknown reviewer agent type '{rt}'. Use '{REVIEWER_OTHER_TYPE}', leave it empty for any other "
                f"agent, or one of: {', '.join(known) or '(none)'}.",
                400,
            )
        canon = str(row["id"])
        if not any(str(r["harness"] or "").lower() == canon.lower() for r in online):
            warnings.append(f"No '{canon}' worker covering lane '{lane}' is online to review it; it waits in review.")
        return canon, warnings

    @staticmethod
    def _review_block_reason(row: sqlite3.Row, worker_id: str, harness: str, principal: str) -> Optional[str]:
        """Why this agent may not review this pair card, or None if it may."""
        from board.store import REVIEWER_OTHER_TYPE, token_principal

        worker = (worker_id or "").strip().lower()
        if not worker:
            return "A reviewer needs a worker id."
        builders = {str(row[k]).strip().lower() for k in ("builder_worker", "worker_id") if row[k]}
        if worker in builders:
            return "You built this card. A different agent has to review it."
        p = token_principal(principal)
        if p and p in {row["builder_principal"], row["claim_principal"]}:
            return (
                "This token claimed or handed off the card, so it counts as the builder. "
                "Review it with a different agent and its own token."
            )
        rtype = (row["reviewer_type"] or "").strip().lower()
        h = (harness or "").strip().lower()
        if rtype == REVIEWER_OTHER_TYPE:
            built_by = (row["builder_harness"] or row["harness"] or "").strip().lower()
            if built_by and h == built_by:
                return f"This card needs a reviewer of a different agent type than its builder ('{built_by}')."
        elif rtype and h != rtype:
            return f"This card needs a '{rtype}' reviewer."
        return None

    def _next_review_conn(
        self,
        conn: sqlite3.Connection,
        lane: str,
        worker_id: str,
        harness: str,
        principal: str,
        now: int,
        *,
        token_allowed_roles: Optional[List[str]] = None,
        worker_capabilities: Any = None,
    ) -> Optional[sqlite3.Row]:
        """The highest-priority pair card in ``lane`` waiting for a reviewer this agent may be."""
        from board import profiles as profiles_mod, reliability as rel_mod

        base = (
            "SELECT * FROM tasks WHERE status='review' AND tier='pair' "
            "AND (COALESCE(reviewer_worker, '') = '' OR review_lease_expires_at IS NULL OR review_lease_expires_at < ?) "
        )
        order = "ORDER BY priority DESC, status_changed_at ASC, created_at ASC"
        if lane == "*":
            rows = conn.execute(base + order, (now,)).fetchall()
        else:
            rows = conn.execute(base + "AND role=? " + order, (now, lane)).fetchall()
        eff_wid = worker_id or harness
        for r in rows:
            if not rel_mod.is_card_authorized_for_token_conn(conn, r, token_allowed_roles=token_allowed_roles, is_direct_pin=False):
                continue
            if rel_mod.is_worker_quarantined_conn(conn, r, eff_wid, token_allowed_roles=token_allowed_roles, principal=principal):
                continue
            if self._review_block_reason(r, worker_id, harness, principal) is None:
                if profiles_mod.check_worker_task_eligibility_conn(
                    conn, eff_wid, r, is_direct_pin=False, claim_lane=lane, worker_capabilities=worker_capabilities
                ) is None:
                    return r
        return None

    def _claim_review_conn(
        self,
        conn: sqlite3.Connection,
        row: sqlite3.Row,
        worker_id: str,
        harness: str,
        principal: str,
        lease_exp: int,
        now: int,
        *,
        session_name: str = "",
    ) -> Dict[str, Any]:
        """Take the reviewer slot on a pair card inside claim_next's transaction, then commit."""
        from board import sessions as sessions_mod
        from board.store import token_principal

        tid = row["id"]
        eff_session = sessions_mod.resolve_claim_session_name(row, worker_id=worker_id, session_name=session_name)
        conn.execute(
            "UPDATE runs SET ended_at=?, outcome='superseded' "
            "WHERE task_id=? AND ended_at IS NULL AND lower(COALESCE(notes, ''))='review'",
            (now, tid),
        )
        cur = conn.execute(
            "INSERT INTO runs(task_id, worker_id, harness, started_at, heartbeat_at, notes, session_name) VALUES (?, ?, ?, ?, ?, 'review', ?)",
            (tid, worker_id, harness, now, now, eff_session),
        )
        run_id = int(cur.lastrowid)
        conn.execute(
            "UPDATE tasks SET reviewer_worker=?, reviewer_harness=?, reviewer_principal=?, review_lease_expires_at=?, "
            "updated_at=? WHERE id=?",
            (worker_id, harness, token_principal(principal) or None, lease_exp, now, tid),
        )
        self._log_event(
            conn,
            tid,
            "review_claimed",
            {"reviewer": worker_id, "harness": harness, "builder": row["builder_worker"], "round": row["review_round"]},
            run_id,
        )
        conn.execute("COMMIT")
        claimed = self._enrich_tasks(conn, [dict(conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone())], now=now)[0]
        claimed["run_id"] = run_id
        claimed["claim_kind"] = "review"
        claimed["session_name"] = eff_session
        collab_mod.attach_claim_context_conn(conn, claimed, claim_kind="review")
        claimed["claim_kind"] = "review"
        return claimed

    def review_task(
        self,
        task_id: str,
        reviewer: str,
        verdict: str,
        notes: str = "",
        worker_id: str = "",
        harness: str = "",
        principal: str = "",
        run_id: Optional[int] = None,
        reviewed_sha: str = "",
    ) -> Dict[str, Any]:
        """Record a reviewer's verdict on a pair card in ``review``.

        ``approve``: the reviewer agrees with the builder, so the card is done and
        ``approved_by`` names both. ``changes``: the card goes back to ``ready``
        (pinned to its builder when that worker is online) with the reviewer's notes;
        after ``AGENT_BOARD_PAIR_MAX_ROUNDS`` such rounds it is blocked for a person to
        decide. ``release``: give the review back without a verdict.

        The reviewer must not be the builder: not the same worker id, and not the
        token that claimed or handed off the card.
        """
        from board.store import BoardError, REVIEW_VERDICTS, pair_max_rounds, token_principal

        v = REVIEW_VERDICTS.get((verdict or "").strip().lower())
        if not v:
            raise BoardError("Verdict must be one of: approve, changes, release.", 400)
        notes = redact_secrets_s9(strip_url_query_strings(notes or "")).strip()
        rev_sha = (reviewed_sha or "").strip().lower()
        worker = (worker_id or reviewer or "").strip()
        now = int(time.time())
        max_rounds = pair_max_rounds()
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                self._sweep_expired_leases(conn)
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                if not row:
                    raise BoardError(f"Task '{task_id}' not found.", 404)
                if row["tier"] != "pair":
                    raise BoardError(
                        "Only pair-tier cards take a reviewer's verdict. Gate cards need a human approval.", 409
                    )
                if row["status"] != "review":
                    raise BoardError(f"Task '{task_id}' is '{row['status']}', not waiting for review.", 409)
                holder = (row["reviewer_worker"] or "").strip()

                def _end_run(outcome: str) -> None:
                    if run_id is not None:
                        conn.execute(
                            "UPDATE runs SET ended_at=?, outcome=?, notes=? WHERE id=? AND task_id=?",
                            (now, outcome, notes[:4000], int(run_id), task_id),
                        )
                    elif holder:
                        conn.execute(
                            "UPDATE runs SET ended_at=?, outcome=?, notes=? "
                            "WHERE task_id=? AND worker_id=? AND ended_at IS NULL AND lower(COALESCE(notes, ''))='review'",
                            (now, outcome, notes[:4000], task_id, holder),
                        )

                if v == "release":
                    if holder and holder.lower() != worker.lower():
                        raise BoardError(f"Task '{task_id}' is being reviewed by '{holder}'.", 409)
                    if not holder:
                        raise BoardError("You do not hold the review on this card.", 409)
                    if run_id is not None:
                        self._verify_run_ownership_conn(
                            conn, row, run_id=run_id, worker_id=worker, is_review_slot=True
                        )
                    conn.execute(
                        "UPDATE tasks SET reviewer_worker=NULL, reviewer_harness=NULL, reviewer_principal=NULL, "
                        "review_lease_expires_at=NULL, updated_at=? WHERE id=?",
                        (now, task_id),
                    )
                    if notes:
                        conn.execute(
                            "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                            (task_id, reviewer or worker, f"[Review released] {notes}", now),
                        )
                    _end_run("released")
                    self._log_event(conn, task_id, "review_released", {"reviewer": worker}, run_id)
                    conn.execute("COMMIT")
                    return {"ok": True, "task_id": task_id, "status": "review", "verdict": "release"}

                reason = self._review_block_reason(row, worker, harness, principal)
                if reason:
                    raise BoardError(reason, 403)
                if holder and holder.lower() != worker.lower():
                    raise BoardError(f"Task '{task_id}' is being reviewed by '{holder}'.", 409)
                if run_id is not None:
                    self._verify_run_ownership_conn(
                        conn, row, run_id=run_id, worker_id=worker, is_review_slot=True
                    )
                if v == "changes" and not notes:
                    raise BoardError("Say what needs to change in 'notes', so the builder can act on it.", 400)
                hrow = conn.execute(
                    "SELECT * FROM handoffs WHERE task_id=? ORDER BY id DESC LIMIT 1", (task_id,)
                ).fetchone()
                ev = (
                    collab_mod.normalize_evidence_json(hrow["evidence_json"])
                    if (hrow is not None and "evidence_json" in hrow.keys())
                    else {}
                )
                has_git_proof = bool(ev.get("head_sha") or ev.get("patch_snapshot"))
                if v == "approve":
                    if not notes or (has_git_proof and not _is_substantive_approval_notes(notes)):
                        raise BoardError(
                            "Pair approval requires substantive verification notes describing what you checked.",
                            400,
                        )
                if rev_sha:
                    head_sha = str(ev.get("head_sha") or "").strip().lower()
                    if head_sha:
                        matches = (
                            head_sha == rev_sha
                            if len(rev_sha) < 4
                            else (head_sha == rev_sha or head_sha.startswith(rev_sha) or rev_sha.startswith(head_sha))
                        )
                        if not matches:
                            raise BoardError(
                                f"Reviewed commit '{reviewed_sha.strip()}' does not match latest handoff head_sha '{head_sha}'.",
                                409,
                            )

                builder = (row["builder_worker"] or row["worker_id"] or "builder").strip()
                reviewer_label = f"{worker} ({harness})" if harness else worker
                result: Dict[str, Any] = {"ok": True, "task_id": task_id, "verdict": v}

                if v == "approve":
                    approved_by = f"pair: {builder} + {worker}"
                    conn.execute(
                        "UPDATE tasks SET status='done', approved_by=?, approved_at=?, completed_at=?, lease_expires_at=NULL, "
                        "reviewer_worker=?, reviewer_harness=?, reviewer_principal=?, review_lease_expires_at=NULL, "
                        "updated_at=?, status_changed_at=? WHERE id=?",
                        (approved_by, now, now, worker, harness or None, token_principal(principal) or None, now, now, task_id),
                    )
                    conn.execute(
                        "UPDATE handoffs SET verified_by=?, verified_at=?, verify_outcome='approved', verify_notes=? "
                        "WHERE task_id=? AND verified_at IS NULL",
                        (worker, now, notes or "Reviewer agrees it is done.", task_id),
                    )
                    conn.execute(
                        "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                        (
                            task_id,
                            reviewer or worker,
                            f"[Pair approved] Reviewer {reviewer_label} agrees with builder {builder}."
                            + (f" {notes}" if notes else ""),
                            now,
                        ),
                    )
                    _end_run("approved")
                    self._log_event(
                        conn, task_id, "pair_approved", {"builder": builder, "reviewer": worker, "round": row["review_round"]}, run_id
                    )
                    newly_unblocked = find_newly_unblocked_conn(conn, task_id)
                    conn.execute("COMMIT")
                    emit_event(
                        "task.approved",
                        {
                            "task_id": task_id,
                            "title": row["title"],
                            "role": row["role"],
                            "approver": approved_by,
                            "status": "done",
                            "pair": {"builder": builder, "reviewer": worker},
                        },
                    )
                    for u in newly_unblocked:
                        emit_event("task.unblocked", {"task_id": u["id"], "unblocked_by": task_id, "role": u["role"], "title": u["title"]})
                    result.update({"status": "done", "approved_by": approved_by})
                    return result

                # v == "changes"
                review_round = int(row["review_round"] or 0) + 1
                conn.execute(
                    "UPDATE handoffs SET verified_by=?, verified_at=?, verify_outcome='changes_requested', verify_notes=? "
                    "WHERE task_id=? AND verified_at IS NULL",
                    (worker, now, notes, task_id),
                )
                conn.execute(
                    "INSERT INTO comments(task_id, author, body, created_at) VALUES (?, ?, ?, ?)",
                    (
                        task_id,
                        reviewer or worker,
                        f"[Changes requested, round {review_round} of {max_rounds}] {reviewer_label}: {notes}",
                        now,
                    ),
                )
                _end_run("changes_requested")
                clear_reviewer = (
                    "reviewer_worker=NULL, reviewer_harness=NULL, reviewer_principal=NULL, review_lease_expires_at=NULL"
                )
                if review_round >= max_rounds:
                    block_reason = (
                        f"Builder {builder} and reviewer {worker} did not agree after {review_round} review round(s). "
                        "A person needs to decide: approve it, or requeue it with guidance."
                    )
                    lock_sql = ", needs_input_locked=1" if "needs_input_locked" in row.keys() else ""
                    conn.execute(
                        f"UPDATE tasks SET status='blocked', block_kind='needs_input', block_reason=?, review_round=?, "
                        f"{clear_reviewer}{lock_sql}, updated_at=?, status_changed_at=? WHERE id=?",
                        (block_reason, review_round, now, now, task_id),
                    )
                    self._log_event(
                        conn, task_id, "pair_deadlock", {"builder": builder, "reviewer": worker, "round": review_round}, run_id
                    )
                    conn.execute("COMMIT")
                    emit_event(
                        "task.blocked",
                        {
                            "task_id": task_id,
                            "title": row["title"],
                            "role": row["role"],
                            "author": worker,
                            "kind": "needs_input",
                            "reason": block_reason,
                        },
                    )
                    result.update({"status": "blocked", "review_round": review_round, "max_rounds": max_rounds})
                    return result

                from board import installs as installs_mod
                inst_req = installs_mod.parse_install_request_json(
                    row["install_request_json"] if "install_request_json" in row.keys() else None
                )
                pin_to = row["assigned_worker"]
                if inst_req:
                    target_w = str(inst_req.get("target_worker") or "").strip()
                    if builder.lower() != target_w.lower():
                        raise BoardError(
                            f"Install card is permanently pinned to target_worker '{target_w}'; "
                            f"cannot route changes back to '{builder}' (S13).",
                            409,
                        )
                    pin_to = target_w
                else:
                    brow = conn.execute("SELECT * FROM workers WHERE lower(id)=?", (builder.lower(),)).fetchone()
                    if brow is not None and self._worker_online(brow, now) and not int(brow["paused"] or 0):
                        pin_to = str(brow["id"])
                conn.execute(
                    f"UPDATE tasks SET status='ready', assigned_worker=?, review_round=?, {clear_reviewer}, "
                    "lease_expires_at=NULL, updated_at=?, status_changed_at=? WHERE id=?",
                    (pin_to, review_round, now, now, task_id),
                )
                self._log_event(
                    conn,
                    task_id,
                    "review_changes",
                    {"builder": builder, "reviewer": worker, "round": review_round, "assigned_worker": pin_to},
                    run_id,
                )
                conn.execute("COMMIT")
                result.update(
                    {
                        "status": "ready",
                        "review_round": review_round,
                        "max_rounds": max_rounds,
                        "assigned_worker": pin_to,
                    }
                )
                return result
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
