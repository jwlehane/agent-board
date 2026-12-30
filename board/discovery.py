#!/usr/bin/env python3
"""board/discovery.py — Zero-dependency LAN/Tailscale board discovery & server-managed worker enrollment.

Allows workers on the same private network (localhost, LAN, or Tailscale tailnet) to:
  1. Probe for running agent-board instances without pre-configured URLs or tokens.
  2. Knock (`POST /api/workers/enroll`) with host telemetry and an ephemeral server-issued
     claim secret, appearing in the Board UI under Pending Workers.
  3. Receive a newly minted, scoped `abt_*` token exactly once upon admin approval
     (or optional trusted-net auto-approval), saving `~/.config/agent-board/worker.json` (0600).

Security guarantees:
  - Plaintext `abt_*` tokens are never written to server disk; they live in RAM only for the
    brief one-time handoff window (default 120s) and are immediately purged after delivery.
  - Enrollment endpoints reject proxied / public-internet requests by default (private/loopback/
    Tailscale CGNAT peers only unless `allow_remote=True`).
  - Claim secrets are hashed with SHA-256 and verified via `hmac.compare_digest`.
"""

from __future__ import annotations

import concurrent.futures
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from board import __version__
from board.auth_guards import (
    token_matches_worker,
    validate_enrollment_roles,
    worker_exists_case_insensitive,
)
from board.security import (
    delete_enroll_request_db, delete_join_code_db, load_enroll_requests_db,
    load_join_codes_db, record_audit_event, save_enroll_request_db, save_join_code_db,
)
from board.store import BoardError, BoardStore
from board.tokens import issue_token, list_tokens, revoke_token

DISCOVERY_MAGIC_REQ = "agent-board-discover-v1"
DISCOVERY_MAGIC_RESP = "agent-board-beacon-v1"
DEFAULT_HTTP_PORT = 8731
DEFAULT_DISCOVERY_PORT = 8732

_PRIVATE_V4_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),  # Tailscale / RFC 6598 CGNAT
)
_PRIVATE_V6_NETS = (
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _sha256(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def _make_verify_code() -> str:
    a = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(3))
    b = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(3))
    return f"{a}-{b}"


def _make_join_code() -> str:
    a = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
    b = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(4))
    return f"JOIN-{a}-{b}"


def _normalize_join_code(raw: str) -> str:
    return "".join(ch for ch in (raw or "").upper() if ch.isalnum())


def default_worker_config_path() -> Path:
    cfg_env = os.environ.get("AGENT_BOARD_CONFIG")
    if cfg_env:
        return Path(cfg_env)
    xdg = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return xdg / "agent-board" / "worker.json"


def default_pending_enroll_path(config_path: Optional[Path] = None) -> Path:
    base = (config_path or default_worker_config_path()).parent
    return base / "enroll-pending.json"


def write_secure_json(path: Path, data: Dict[str, Any]) -> Path:
    """Atomically write a JSON object to disk with 0600 permissions."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    return path


def is_private_client(
    client_ip: str,
    headers: Optional[Mapping[str, Any]] = None,
    allow_remote: bool = False,
) -> bool:
    """Return True if request originates directly from loopback, LAN, or Tailscale CGNAT."""
    if allow_remote:
        return True
    if headers:
        for hdr in ("X-Forwarded-For", "CF-Connecting-IP", "Forwarded"):
            if headers.get(hdr):
                return False
    raw = (client_ip or "").strip()
    if not raw:
        return False
    # Strip IPv6 zone ID if present (e.g. fe80::1%eth0)
    if "%" in raw:
        raw = raw.split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _PRIVATE_V4_NETS)
    return any(ip in net for net in _PRIVATE_V6_NETS)


class EnrollmentManager:
    """Thread-safe registry for worker enrollment requests and one-time token handoffs.

    Metadata mirrors to SQLite when `store` is supplied; plaintext `handoff_token` stays RAM-only.
    """

    def __init__(
        self,
        pending_ttl_sec: int = 600,
        handoff_ttl_sec: int = 120,
        denied_ttl_sec: int = 60,
        max_pending: int = 32,
        auto_approve: bool = False,
        store: Optional[BoardStore] = None,
        allowed_lanes: Optional[Iterable[str] | str] = None,
    ) -> None:
        self.pending_ttl_sec = max(30, int(pending_ttl_sec))
        self.handoff_ttl_sec = max(15, int(handoff_ttl_sec))
        self.denied_ttl_sec = max(10, int(denied_ttl_sec))
        self.max_pending = max(1, int(max_pending))
        self.auto_approve = bool(auto_approve)
        self.allowed_lanes = allowed_lanes
        self._store = store
        self._lock = threading.Lock()
        self._requests: Dict[str, Dict[str, Any]] = {}
        self._join_codes: Dict[str, Dict[str, Any]] = {}
        if store is not None:
            now = time.time()
            self._join_codes = load_join_codes_db(store, now)
            self._requests = load_enroll_requests_db(store, now)

    def _purge_locked(self, now: Optional[float] = None) -> Tuple[List[str], List[str]]:
        ts = time.time() if now is None else now
        expired = [rid for rid, rec in self._requests.items() if ts >= float(rec.get("expires_at", 0))]
        for rid in expired:
            rec = self._requests.pop(rid, None)
            if rec is not None:
                rec.pop("handoff_token", None)
        expired_jc = [cid for cid, jc in self._join_codes.items() if ts >= float(jc.get("expires_at", 0))]
        for cid in expired_jc:
            self._join_codes.pop(cid, None)
        return expired, expired_jc

    @staticmethod
    def _purge_db(store: Optional[BoardStore], exp_rids: List[str], exp_cids: List[str]) -> None:
        for rid in exp_rids:
            delete_enroll_request_db(store, rid)
        for cid in exp_cids:
            delete_join_code_db(store, cid)

    def create_join_code(
        self,
        *,
        roles: List[str] | str = "general",
        fallbacks: Optional[List[str] | str] = None,
        harness: str = "",
        label: str = "",
        ttl_sec: int = 900,
        require_approval: bool = False,
        replace_tokens: bool = False,
        created_by: str = "",
        target_worker_id: str = "",
    ) -> Dict[str, Any]:
        """Mint a single-use worker join code (safe over HTTPS/tunnels; strictly non-human, non-admin)."""
        role_list, fb_list = validate_enrollment_roles(
            roles, fallbacks, store=self._store, allowed_lanes=self.allowed_lanes
        )

        ttl = max(60, min(86400, int(ttl_sec)))
        now = time.time()
        raw_code = _make_join_code()
        code_id = "wjc_" + secrets.token_hex(6)
        rec = {
            "id": code_id,
            "code_hash": _sha256(_normalize_join_code(raw_code)),
            "roles": role_list,
            "fallbacks": fb_list,
            "harness": (harness or "").strip()[:64],
            "label": (label or "").strip()[:128],
            "require_approval": bool(require_approval),
            "replace_tokens": bool(replace_tokens),
            "target_worker_id": (target_worker_id or "").strip()[:128],
            "created_by": (created_by or "").strip()[:128],
            "created_at": now,
            "expires_at": now + ttl,
        }
        with self._lock:
            exp_r, exp_c = self._purge_locked(now)
            if len(self._join_codes) >= self.max_pending:
                raise BoardError("Too many active worker join codes. Revoke unused ones first.", 429)
            self._join_codes[code_id] = rec
            rec_snap = dict(rec)
        self._purge_db(self._store, exp_r, exp_c)
        save_join_code_db(self._store, rec_snap)
        record_audit_event(
            self._store, action="join_code.created", actor=rec_snap["created_by"], target=code_id,
            detail={
                "roles": role_list, "fallbacks": fb_list, "harness": rec_snap["harness"],
                "label": rec_snap["label"], "require_approval": rec_snap["require_approval"],
                "replace_tokens": rec_snap["replace_tokens"], "expires_in_sec": ttl,
            },
        )
        return {
            "id": code_id, "code": raw_code, "roles": role_list, "fallbacks": fb_list,
            "harness": rec_snap["harness"], "label": rec_snap["label"],
            "require_approval": rec_snap["require_approval"],
            "replace_tokens": rec_snap["replace_tokens"],
            "expires_in_sec": ttl, "created_by": rec_snap["created_by"],
        }

    def list_join_codes(self) -> List[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            exp_r, exp_c = self._purge_locked(now)
            out = [
                {
                    "id": jc["id"], "roles": list(jc["roles"]), "fallbacks": list(jc["fallbacks"]),
                    "harness": jc["harness"], "label": jc["label"],
                    "require_approval": bool(jc["require_approval"]),
                    "replace_tokens": bool(jc.get("replace_tokens", False)),
                    "created_by": jc["created_by"], "created_at": int(jc["created_at"]),
                    "expires_in_sec": max(0, int(jc["expires_at"] - now)),
                }
                for jc in self._join_codes.values()
            ]
        self._purge_db(self._store, exp_r, exp_c)
        out.sort(key=lambda r: r["created_at"], reverse=True)
        return out

    def revoke_join_code(self, code_id: str) -> bool:
        with self._lock:
            exp_r, exp_c = self._purge_locked()
            removed = self._join_codes.pop(code_id, None) is not None
        self._purge_db(self._store, exp_r, exp_c)
        if removed:
            delete_join_code_db(self._store, code_id)
            record_audit_event(self._store, action="join_code.revoked", target=code_id)
        return removed

    def redeem_join_code(
        self,
        raw_code: str,
        *,
        worker_id: str,
        hostname: str = "unknown",
        harness: str = "custom",
        agent_type: str = "cli",
        mem_avail_mb: Optional[int] = None,
        meta: Optional[Dict[str, Any]] = None,
        client_ip: str = "",
        repo_dir: str = "",
        tokens_path: Path,
        store: Optional[BoardStore] = None,
        board_url: str = "",
    ) -> Dict[str, Any]:
        """Redeem a single-use worker join code (safe over HTTPS). Never mints admin or human tokens."""
        eff_store = store if store is not None else self._store
        norm = _normalize_join_code(raw_code)
        if len(norm) < 8:
            raise BoardError("Invalid or expired worker join code.", 403)
        digest = _sha256(norm)
        now = time.time()
        matched: Optional[Dict[str, Any]] = None
        matched_id = ""
        with self._lock:
            exp_r, exp_c = self._purge_locked(now)
            for cid, jc in list(self._join_codes.items()):
                if hmac.compare_digest(str(jc.get("code_hash", "")), digest):
                    matched = dict(jc)
                    matched_id = cid
                    break
        self._purge_db(eff_store, exp_r, exp_c)
        if matched is None:
            raise BoardError("Invalid or expired worker join code.", 403)

        eff_wid = (worker_id or matched.get("label") or "").strip()
        if not eff_wid:
            raise BoardError("worker_id is required for enrollment.", 400)
        eff_roles, eff_fb = validate_enrollment_roles(
            matched["roles"], matched["fallbacks"], store=eff_store, allowed_lanes=self.allowed_lanes
        )
        is_existing = worker_exists_case_insensitive(eff_store, eff_wid)
        target_wid = str(matched.get("target_worker_id") or "").strip()
        is_allowed_rejoin = bool(
            (target_wid and target_wid.lower() == eff_wid.lower())
            or (matched.get("replace_tokens") and str(matched.get("label") or "").strip().lower() == eff_wid.lower())
        )
        if is_existing and not is_allowed_rejoin:
            raise BoardError(f"Worker ID '{eff_wid}' is already registered (S11).", 409)

        with self._lock:
            if matched_id not in self._join_codes:
                raise BoardError("Invalid or expired worker join code.", 403)
            self._join_codes.pop(matched_id, None)
        delete_join_code_db(eff_store, matched_id)

        eff_harness = (matched.get("harness") or harness or "custom").strip()
        if eff_store is not None:
            h_def = eff_store.resolve_harness(eff_harness)
            if h_def is not None:
                eff_harness = str(h_def["id"])
                agent_type = str(h_def["agent_type"])
        eff_label = (matched.get("label") or eff_wid).strip()

        record_audit_event(
            eff_store, action="join_code.redeemed", actor=eff_wid, target=matched_id, client_ip=client_ip,
            detail={
                "worker_id": eff_wid, "harness": eff_harness, "roles": eff_roles,
                "require_approval": bool(matched.get("require_approval")),
            },
        )
        if matched.get("require_approval"):
            return self.create_request(
                worker_id=eff_wid, hostname=hostname, harness=eff_harness, requested_roles=eff_roles,
                requested_fallbacks=eff_fb, agent_type=agent_type, mem_avail_mb=mem_avail_mb,
                meta=meta, client_ip=client_ip, repo_dir=repo_dir, tokens_path=tokens_path,
                store=eff_store, board_url=board_url,
            )

        token_roles = list(dict.fromkeys(eff_roles + eff_fb))
        minted = issue_token(
            roles=token_roles, harness=eff_harness, label=eff_label,
            admin=False, human=False, path=tokens_path, bound_worker_id=eff_wid,
        )
        new_pref = minted["record"]["prefix"]
        brand = minted["record"]["brand"]
        revoked_prefixes: List[str] = []
        if matched.get("replace_tokens"):
            for tok in list_tokens(tokens_path):
                if tok.get("admin") or tok.get("human") or tok.get("advisor"):
                    continue
                pref = str(tok.get("prefix") or "")
                if not pref or pref == new_pref:
                    continue
                if token_matches_worker(tok, eff_wid, extra_names=(eff_label,)):
                    if revoke_token(pref, path=tokens_path):
                        revoked_prefixes.append(pref)
                    if eff_store is not None:
                        try:
                            eff_store.revoke_oauth_by_parent_prefix(pref)
                        except Exception:
                            pass
        record_audit_event(
            eff_store, action="token.issued", actor=eff_wid, target=new_pref, client_ip=client_ip,
            detail={
                "source": "join_code", "prefix": new_pref, "roles": token_roles,
                "label": eff_label, "harness": eff_harness, "brand": brand,
                "bound_worker_id": eff_wid, "revoked_tokens": revoked_prefixes,
            },
        )
        worker_paused = not is_existing
        if eff_store is not None:
            try:
                if is_existing:
                    prev_w = eff_store.get_worker(eff_wid)
                    worker_paused = bool(prev_w.get("paused")) if prev_w else False
                eff_store.worker_heartbeat(
                    worker_id=eff_wid, hostname=(hostname or "unknown").strip()[:128],
                    harness=eff_harness, roles=eff_roles, fallbacks=eff_fb,
                    status="paused" if worker_paused else "idle",
                    last_action="Enrolled via one-time join code", mem_avail_mb=mem_avail_mb,
                    agent_type=agent_type, meta=dict(meta) if isinstance(meta, dict) else {},
                    paused=True if not is_existing else None,
                )
                eff_store.update_worker_config(
                    worker_id=eff_wid,
                    paused=True if not is_existing else None,
                    roles=eff_roles,
                    fallbacks=eff_fb,
                )
            except Exception:
                pass
        return {
            "status": "approved", "worker_id": eff_wid, "bound_worker_id": eff_wid,
            "token": minted["token"], "token_prefix": new_pref, "roles": eff_roles,
            "fallbacks": eff_fb, "harness": eff_harness, "brand": brand,
            "paused": worker_paused, "paused_for_claims": worker_paused,
            "board_url": board_url.rstrip("/") if board_url else "",
            "revoked_tokens": revoked_prefixes,
        }

    @staticmethod
    def _public_view(rec: Dict[str, Any], now: float) -> Dict[str, Any]:
        return {
            "request_id": rec["request_id"], "code": rec["code"], "status": rec["status"],
            "worker_id": rec["worker_id"], "hostname": rec["hostname"], "client_ip": rec["client_ip"],
            "harness": rec["harness"], "agent_type": rec["agent_type"],
            "requested_roles": list(rec["requested_roles"]),
            "requested_fallbacks": list(rec["requested_fallbacks"]),
            "mem_avail_mb": rec.get("mem_avail_mb"), "meta": dict(rec.get("meta") or {}),
            "repo_dir": rec.get("repo_dir", ""), "created_at": int(rec["created_at"]),
            "last_seen_at": int(rec["last_seen_at"]), "age_sec": max(0, int(now - rec["created_at"])),
            "expires_in_sec": max(0, int(rec["expires_at"] - now)),
            "assigned_roles": list(rec.get("assigned_roles") or []),
            "assigned_fallbacks": list(rec.get("assigned_fallbacks") or []),
            "token_prefix": rec.get("token_prefix", ""), "reason": rec.get("reason", ""),
        }

    def create_request(
        self,
        worker_id: str,
        hostname: str = "unknown",
        harness: str = "custom",
        requested_roles: Optional[List[str]] = None,
        requested_fallbacks: Optional[List[str]] = None,
        agent_type: str = "cli",
        mem_avail_mb: Optional[int] = None,
        meta: Optional[Dict[str, Any]] = None,
        client_ip: str = "",
        repo_dir: str = "",
        *,
        tokens_path: Optional[Path] = None,
        store: Optional[BoardStore] = None,
        board_url: str = "",
    ) -> Dict[str, Any]:
        eff_store = store if store is not None else self._store
        wid = (worker_id or "").strip()
        if not wid:
            raise BoardError("worker_id is required for enrollment.", 400)
        if len(wid) > 128:
            raise BoardError("worker_id must be <= 128 characters.", 400)
        if worker_exists_case_insensitive(eff_store, wid):
            raise BoardError(f"Worker ID '{wid}' is already registered (S11).", 409)
        roles, fallbacks = validate_enrollment_roles(
            requested_roles, requested_fallbacks, store=eff_store, allowed_lanes=self.allowed_lanes
        )
        eff_harness = (harness or "custom").strip()[:64]
        eff_agent_type = (agent_type or "cli").strip()[:32]
        if eff_store is not None:
            h_def = eff_store.resolve_harness(eff_harness)
            if h_def is not None:
                eff_harness = str(h_def["id"])
                eff_agent_type = str(h_def["agent_type"])
        now = time.time()

        with self._lock:
            exp_r, exp_c = self._purge_locked(now)
            # Deduplicate any existing pending request for the same worker_id + client_ip
            stale_same = [
                rid for rid, r in self._requests.items()
                if r.get("status") == "pending" and r.get("worker_id") == wid and r.get("client_ip") == client_ip
            ]
            for rid in stale_same:
                self._requests.pop(rid, None)

            pending_count = sum(1 for r in self._requests.values() if r.get("status") == "pending")
            if pending_count >= self.max_pending:
                raise BoardError("Too many pending worker enrollment requests. Approve or deny existing ones first.", 429)

            request_id = "enr_" + secrets.token_hex(8)
            claim_secret = "ecs_" + secrets.token_hex(24)
            code = _make_verify_code()
            rec: Dict[str, Any] = {
                "request_id": request_id, "code": code, "claim_secret_hash": _sha256(claim_secret),
                "status": "pending", "worker_id": wid, "hostname": (hostname or "unknown").strip()[:128],
                "client_ip": (client_ip or "").strip()[:64], "harness": eff_harness,
                "agent_type": eff_agent_type, "requested_roles": roles, "requested_fallbacks": fallbacks,
                "mem_avail_mb": mem_avail_mb, "meta": dict(meta) if isinstance(meta, dict) else {},
                "repo_dir": (repo_dir or "").strip()[:512], "created_at": now, "last_seen_at": now,
                "expires_at": now + self.pending_ttl_sec,
            }
            self._requests[request_id] = rec
            rec_snap = dict(rec)

        self._purge_db(eff_store, exp_r + stale_same, exp_c)
        save_enroll_request_db(eff_store, rec_snap)
        record_audit_event(
            eff_store, action="enroll.requested", actor=wid, target=request_id, client_ip=rec_snap["client_ip"],
            detail={"worker_id": wid, "hostname": rec_snap["hostname"], "harness": eff_harness, "roles": roles, "fallbacks": fallbacks},
        )
        if self.auto_approve and tokens_path is not None:
            approved = self.approve_request(
                request_id, roles=roles, fallbacks=fallbacks, harness=eff_harness,
                label=wid, tokens_path=tokens_path, store=eff_store, board_url=board_url,
            )
            polled = self.poll_request(request_id, claim_secret)
            polled.update({"request_id": request_id, "code": code, "auto_approved": True})
            polled["token_prefix"] = approved.get("token_prefix", polled.get("token_prefix", ""))
            return polled

        return {
            "request_id": request_id, "code": code, "claim_secret": claim_secret, "status": "pending",
            "worker_id": wid, "expires_in_sec": self.pending_ttl_sec, "poll_interval_sec": 3,
        }

    def list_pending(self) -> List[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            exp_r, exp_c = self._purge_locked(now)
            items = [self._public_view(r, now) for r in self._requests.values() if r.get("status") == "pending"]
        self._purge_db(self._store, exp_r, exp_c)
        items.sort(key=lambda r: r["created_at"], reverse=True)
        return items

    def pending_count(self) -> int:
        now = time.time()
        with self._lock:
            exp_r, exp_c = self._purge_locked(now)
            cnt = sum(1 for r in self._requests.values() if r.get("status") == "pending")
        self._purge_db(self._store, exp_r, exp_c)
        return cnt

    def approve_request(
        self,
        request_id: str,
        *,
        roles: Optional[List[str] | str] = None,
        fallbacks: Optional[List[str] | str] = None,
        harness: Optional[str] = None,
        label: Optional[str] = None,
        admin: bool = False,
        tokens_path: Path,
        store: Optional[BoardStore] = None,
        board_url: str = "",
    ) -> Dict[str, Any]:
        eff_store = store if store is not None else self._store
        now = time.time()
        with self._lock:
            exp_r, exp_c = self._purge_locked(now)
            rec = self._requests.get(request_id)
            if not rec:
                raise BoardError(f"Enrollment request '{request_id}' not found or expired.", 404)
            if rec.get("status") != "pending":
                raise BoardError(f"Enrollment request '{request_id}' is already {rec.get('status')}.", 409)

            if worker_exists_case_insensitive(eff_store, rec["worker_id"]):
                raise BoardError(f"Worker ID '{rec['worker_id']}' is already registered (S11).", 409)

            assigned_roles, assigned_fallbacks = validate_enrollment_roles(
                rec["requested_roles"] if roles is None else roles,
                rec["requested_fallbacks"] if fallbacks is None else fallbacks,
                store=eff_store,
                allowed_lanes=self.allowed_lanes,
            )

            eff_harness = (harness or rec["harness"] or "custom").strip()
            eff_agent_type = rec["agent_type"]
            if eff_store is not None:
                h_def = eff_store.resolve_harness(eff_harness)
                if h_def is not None:
                    eff_harness = str(h_def["id"])
                    eff_agent_type = str(h_def["agent_type"])
            eff_label = (label if label is not None else rec["worker_id"]).strip() or rec["worker_id"]

            # Worker enrollment strictly mints non-admin, non-human, worker-bound tokens.
            token_roles = list(dict.fromkeys(assigned_roles + assigned_fallbacks))
            minted = issue_token(
                roles=token_roles, harness=eff_harness, label=eff_label,
                admin=False, human=False, path=tokens_path, bound_worker_id=rec["worker_id"],
            )
            prefix = minted["record"]["prefix"]
            brand = minted["record"]["brand"]
            rec["status"] = "approved"
            rec["assigned_roles"] = assigned_roles
            rec["assigned_fallbacks"] = assigned_fallbacks
            rec["harness"] = eff_harness
            rec["brand"] = brand
            rec["bound_worker_id"] = rec["worker_id"]
            rec["paused"] = True
            rec["agent_type"] = eff_agent_type
            rec["label"] = eff_label
            rec["token_prefix"] = prefix
            rec["handoff_token"] = minted["token"]
            rec["board_url"] = board_url.rstrip("/") if board_url else ""
            rec["expires_at"] = now + self.handoff_ttl_sec
            rec["last_seen_at"] = now

            rec_snap = {k: v for k, v in rec.items() if k != "handoff_token"}
            worker_id = rec["worker_id"]
            hostname = rec["hostname"]
            client_ip = rec.get("client_ip", "")
            mem_avail_mb = rec.get("mem_avail_mb")
            meta = dict(rec.get("meta") or {})

        self._purge_db(eff_store, exp_r, exp_c)
        save_enroll_request_db(eff_store, rec_snap)
        record_audit_event(
            eff_store, action="enroll.approved", target=request_id, client_ip=client_ip,
            detail={
                "worker_id": worker_id, "bound_worker_id": worker_id, "token_prefix": prefix,
                "roles": assigned_roles, "fallbacks": assigned_fallbacks,
                "harness": eff_harness, "brand": brand, "label": eff_label, "paused": True,
            },
        )
        record_audit_event(
            eff_store, action="token.issued", target=prefix, client_ip=client_ip,
            detail={
                "source": "enrollment", "request_id": request_id, "worker_id": worker_id,
                "bound_worker_id": worker_id, "prefix": prefix, "roles": token_roles,
                "label": eff_label, "harness": eff_harness, "brand": brand,
            },
        )
        if eff_store is not None:
            try:
                eff_store.worker_heartbeat(
                    worker_id=worker_id, hostname=hostname, harness=eff_harness,
                    roles=assigned_roles, fallbacks=assigned_fallbacks, status="paused",
                    last_action="Enrolled via board approval", mem_avail_mb=mem_avail_mb,
                    agent_type=eff_agent_type, meta=meta, paused=True,
                )
                eff_store.update_worker_config(
                    worker_id=worker_id, paused=True, roles=assigned_roles, fallbacks=assigned_fallbacks,
                )
            except Exception:
                pass
        return {
            "ok": True, "request_id": request_id, "worker_id": worker_id, "bound_worker_id": worker_id,
            "token_prefix": prefix, "roles": assigned_roles, "fallbacks": assigned_fallbacks,
            "harness": eff_harness, "brand": brand, "paused": True, "paused_for_claims": True,
            "label": eff_label, "handoff_ttl_sec": self.handoff_ttl_sec,
        }

    def deny_request(self, request_id: str, reason: str = "Denied by board administrator") -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            exp_r, exp_c = self._purge_locked(now)
            rec = self._requests.get(request_id)
            if not rec:
                raise BoardError(f"Enrollment request '{request_id}' not found or expired.", 404)
            if rec.get("status") != "pending":
                raise BoardError(f"Enrollment request '{request_id}' is already {rec.get('status')}.", 409)
            rec["status"] = "denied"
            rec["reason"] = (reason or "Denied by board administrator").strip()[:240]
            rec.pop("handoff_token", None)
            rec["expires_at"] = now + self.denied_ttl_sec
            rec_snap = {k: v for k, v in rec.items() if k != "handoff_token"}
            worker_id = rec["worker_id"]
        self._purge_db(self._store, exp_r, exp_c)
        save_enroll_request_db(self._store, rec_snap)
        record_audit_event(
            self._store, action="enroll.denied", target=request_id, client_ip=rec_snap.get("client_ip", ""),
            detail={"worker_id": worker_id, "reason": rec_snap["reason"]},
        )
        return {"ok": True, "request_id": request_id, "worker_id": worker_id, "status": "denied"}

    def poll_request(self, request_id: str, claim_secret: str) -> Dict[str, Any]:
        secret = (claim_secret or "").strip()
        if not secret:
            raise BoardError("claim_secret is required.", 400)
        digest = _sha256(secret)
        now = time.time()
        delete_id = ""
        err: Optional[BoardError] = None
        resp: Optional[Dict[str, Any]] = None

        with self._lock:
            exp_r, exp_c = self._purge_locked(now)
            rec = self._requests.get(request_id)
            if not rec:
                err = BoardError("Enrollment request not found or expired.", 404)
            elif not hmac.compare_digest(str(rec.get("claim_secret_hash", "")), digest):
                err = BoardError("Invalid claim_secret.", 403)
            else:
                status = rec.get("status")
                if status == "pending":
                    rec["last_seen_at"] = now
                    resp = {
                        "status": "pending", "request_id": request_id, "code": rec["code"],
                        "expires_in_sec": max(0, int(rec["expires_at"] - now)), "poll_interval_sec": 3,
                    }
                elif status == "denied":
                    reason = rec.get("reason", "Denied by board administrator")
                    self._requests.pop(request_id, None)
                    delete_id = request_id
                    resp = {"status": "denied", "request_id": request_id, "reason": reason}
                elif status == "approved":
                    raw_token = rec.pop("handoff_token", None)
                    self._requests.pop(request_id, None)
                    delete_id = request_id
                    if not raw_token:
                        err = BoardError("Enrollment token was already claimed.", 410)
                    else:
                        resp = {
                            "status": "approved", "request_id": request_id, "worker_id": rec["worker_id"],
                            "bound_worker_id": rec.get("bound_worker_id") or rec["worker_id"],
                            "token": raw_token, "token_prefix": rec.get("token_prefix", ""),
                            "roles": list(rec.get("assigned_roles") or ["general"]),
                            "fallbacks": list(rec.get("assigned_fallbacks") or []),
                            "harness": rec.get("harness", "custom"), "brand": rec.get("brand", ""),
                            "paused": bool(rec.get("paused", True)),
                            "paused_for_claims": bool(rec.get("paused", True)),
                            "board_url": rec.get("board_url", ""),
                        }
                else:
                    err = BoardError("Unknown enrollment state.", 500)

        self._purge_db(self._store, exp_r + ([delete_id] if delete_id else []), exp_c)
        if err is not None:
            raise err
        assert resp is not None
        return resp


class DiscoveryBeacon:
    """Zero-dependency UDP broadcast responder so LAN workers can discover this board."""

    def __init__(
        self,
        *,
        discovery_port: int = DEFAULT_DISCOVERY_PORT,
        http_port: int = DEFAULT_HTTP_PORT,
        board_id: str,
        board_name: str,
        public_url: str = "",
        enrollment_enabled: bool = True,
        bind_host: str = "",
    ) -> None:
        self.discovery_port = int(discovery_port)
        self.http_port = int(http_port)
        self.board_id = board_id
        self.board_name = board_name
        self.public_url = public_url.rstrip("/") if public_url else ""
        self.enrollment_enabled = bool(enrollment_enabled)
        self.bind_host = bind_host
        self._stop = threading.Event()
        self._sock: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self.bound_port: int = 0

    def start(self) -> bool:
        if self.discovery_port < 0:
            return False
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            sock.bind((self.bind_host, self.discovery_port))
            sock.settimeout(0.35)
        except OSError:
            sock.close()
            return False
        self._sock = sock
        self.bound_port = int(sock.getsockname()[1])
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve_loop, name="agent-board-beacon", daemon=True)
        self._thread.start()
        return True

    def _serve_loop(self) -> None:
        sock = self._sock
        if sock is None:
            return
        while not self._stop.is_set():
            try:
                data, addr = sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                req = json.loads(data.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(req, dict) or req.get("magic") != DISCOVERY_MAGIC_REQ:
                continue
            reply = {
                "magic": DISCOVERY_MAGIC_RESP,
                "nonce": str(req.get("nonce") or "")[:64],
                "service": "agent-board",
                "version": __version__,
                "board_id": self.board_id,
                "board_name": self.board_name,
                "http_port": self.http_port,
                "scheme": "http",
                "public_url": self.public_url,
                "enrollment_enabled": self.enrollment_enabled,
            }
            try:
                sock.sendto(json.dumps(reply).encode("utf-8"), addr)
            except OSError:
                continue

    def stop(self) -> None:
        self._stop.set()
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=1.5)
        self._thread = None


def probe_board_health(base_url: str, timeout: float = 1.0) -> Optional[Dict[str, Any]]:
    """Probe `<base_url>/health` and return normalized board metadata if it's an agent-board."""
    url = base_url.rstrip("/")
    req = Request(url + "/health", headers={"Accept": "application/json"}, method="GET")
    try:
        with urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return None
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (HTTPError, URLError, OSError, ValueError):
        return None
    if not isinstance(data, dict) or not data.get("ok") or data.get("service") != "agent-board":
        return None
    return {
        "url": url,
        "board_id": str(data.get("board_id") or url),
        "board_name": str(data.get("board_name") or url),
        "version": str(data.get("version") or ""),
        "enrollment_enabled": bool(data.get("enrollment_enabled", False)),
        "auto_approve": bool(data.get("auto_approve", False)),
    }


def probe_lan_beacons(
    discovery_port: int = DEFAULT_DISCOVERY_PORT,
    timeout: float = 0.6,
    broadcast_addr: str = "255.255.255.255",
) -> List[Dict[str, Any]]:
    """Send a UDP discovery packet on the local subnet and collect agent-board replies."""
    if discovery_port <= 0:
        return []
    nonce = secrets.token_hex(8)
    payload = json.dumps({"magic": DISCOVERY_MAGIC_REQ, "nonce": nonce}).encode("utf-8")
    found: List[Dict[str, Any]] = []
    seen_addrs: set[Tuple[str, int]] = set()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(min(0.25, max(0.05, timeout)))
        try:
            sock.sendto(payload, (broadcast_addr, discovery_port))
        except OSError:
            return []
        deadline = time.monotonic() + max(0.1, timeout)
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sock.settimeout(min(0.2, remaining))
            try:
                raw, addr = sock.recvfrom(2048)
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                msg = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if (
                not isinstance(msg, dict)
                or msg.get("magic") != DISCOVERY_MAGIC_RESP
                or msg.get("service") != "agent-board"
            ):
                continue
            if msg.get("nonce") and msg.get("nonce") != nonce:
                continue
            sender_ip = addr[0]
            http_port = int(msg.get("http_port") or DEFAULT_HTTP_PORT)
            if (sender_ip, http_port) in seen_addrs:
                continue
            seen_addrs.add((sender_ip, http_port))
            scheme = str(msg.get("scheme") or "http")
            candidate_url = f"{scheme}://{sender_ip}:{http_port}"
            found.append(
                {
                    "url": candidate_url,
                    "public_url": str(msg.get("public_url") or ""),
                    "board_id": str(msg.get("board_id") or candidate_url),
                    "board_name": str(msg.get("board_name") or sender_ip),
                    "version": str(msg.get("version") or ""),
                    "enrollment_enabled": bool(msg.get("enrollment_enabled", True)),
                    "source": "lan",
                }
            )
    finally:
        sock.close()
    return found


def get_tailscale_peer_ips(include_self: bool = False) -> List[str]:
    """Query `tailscale status --json` and return online peer IPv4 addresses."""
    ts_bin = shutil.which("tailscale")
    if not ts_bin:
        return []
    try:
        proc = subprocess.run(
            [ts_bin, "status", "--json"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        data = json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return []

    ips: List[str] = []
    if include_self:
        for ip in (data.get("Self") or {}).get("TailscaleIPs") or []:
            if ":" not in str(ip):
                ips.append(str(ip))
    peers = data.get("Peer") or {}
    if isinstance(peers, dict):
        for peer in peers.values():
            if not isinstance(peer, dict) or not peer.get("Online"):
                continue
            for ip in peer.get("TailscaleIPs") or []:
                if ":" not in str(ip):
                    ips.append(str(ip))
                    break
    return list(dict.fromkeys(ips))


def parse_discovery_ports(
    raw: Optional[str] = None,
    *,
    fallback_port: int = DEFAULT_HTTP_PORT,
) -> List[int]:
    """Parse comma-separated HTTP ports (e.g. ``AGENT_BOARD_DISCOVERY_PORTS=8731,8732``)."""
    source = os.environ.get("AGENT_BOARD_DISCOVERY_PORTS", "") if raw is None else raw
    ports: List[int] = []
    for part in str(source or "").split(","):
        tok = part.strip()
        if not tok:
            continue
        try:
            p = int(tok)
        except ValueError:
            continue
        if 1 <= p <= 65535 and p not in ports:
            ports.append(p)
    if not ports and 1 <= int(fallback_port) <= 65535:
        ports.append(int(fallback_port))
    return ports


def discover_boards(
    *,
    http_port: int = DEFAULT_HTTP_PORT,
    http_ports: Optional[Iterable[int]] = None,
    discovery_port: int = DEFAULT_DISCOVERY_PORT,
    include_localhost: bool = True,
    include_lan: bool = True,
    include_tailscale: bool = True,
    extra_urls: Optional[Iterable[str]] = None,
    timeout: float = 0.9,
    lan_broadcast_addr: str = "255.255.255.255",
    tailscale_peers: Optional[List[str]] = None,
    health_probe: Optional[Callable[[str, float], Optional[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    """Discover running agent-board instances across localhost, LAN UDP, and Tailscale peers."""
    probe_fn = health_probe or probe_board_health
    candidates: List[Tuple[str, str]] = []  # (url, source)

    if http_ports is not None:
        ports: List[int] = []
        for p in http_ports:
            ip = int(p)
            if 1 <= ip <= 65535 and ip not in ports:
                ports.append(ip)
        if not ports:
            ports = parse_discovery_ports(fallback_port=http_port)
    elif os.environ.get("AGENT_BOARD_DISCOVERY_PORTS", "").strip():
        ports = parse_discovery_ports(fallback_port=http_port)
        if int(http_port) not in ports and 1 <= int(http_port) <= 65535:
            ports.insert(0, int(http_port))
    else:
        ports = [int(http_port)]

    if extra_urls:
        for u in extra_urls:
            clean = str(u).strip().rstrip("/")
            if clean:
                candidates.append((clean, "manual"))

    if include_localhost:
        for p in ports:
            candidates.append((f"http://127.0.0.1:{p}", "localhost"))

    if include_lan and discovery_port > 0:
        lan_hits = probe_lan_beacons(
            discovery_port=discovery_port,
            timeout=min(0.7, max(0.2, timeout)),
            broadcast_addr=lan_broadcast_addr,
        )
        for hit in lan_hits:
            candidates.append((hit["url"], "lan"))

    if include_tailscale:
        peers = tailscale_peers if tailscale_peers is not None else get_tailscale_peer_ips(include_self=False)
        for ip in peers:
            for p in ports:
                candidates.append((f"http://{ip}:{p}", "tailscale"))

    # Deduplicate candidate URLs while keeping highest-priority source label
    source_rank = {"manual": 0, "localhost": 1, "lan": 2, "tailscale": 3}
    dedup_urls: Dict[str, str] = {}
    for url, src in candidates:
        prev = dedup_urls.get(url)
        if prev is None or source_rank.get(src, 9) < source_rank.get(prev, 9):
            dedup_urls[url] = src

    if not dedup_urls:
        return []

    results: List[Dict[str, Any]] = []
    max_workers = min(16, max(1, len(dedup_urls)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {pool.submit(probe_fn, url, timeout): (url, src) for url, src in dedup_urls.items()}
        for fut in concurrent.futures.as_completed(future_map):
            url, src = future_map[fut]
            try:
                info = fut.result()
            except Exception:
                info = None
            if info:
                item = dict(info)
                item["source"] = src
                results.append(item)

    # Deduplicate by board_id (preferring manual -> localhost -> lan -> tailscale)
    by_board_id: Dict[str, Dict[str, Any]] = {}
    for item in results:
        bid = str(item.get("board_id") or item["url"])
        prev = by_board_id.get(bid)
        if prev is None or source_rank.get(item["source"], 9) < source_rank.get(prev["source"], 9):
            by_board_id[bid] = item

    out = list(by_board_id.values())
    out.sort(key=lambda b: (source_rank.get(b["source"], 9), b["url"]))
    return out
