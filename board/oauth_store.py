#!/usr/bin/env python3
"""board/oauth_store.py — Persistent OAuth 2.1 client & session store mixin (stdlib only)."""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional


class OAuthStoreMixin:
    """Mixin providing persistent OAuth 2.1 DCR clients and hashed token sessions."""

    def save_oauth_client(
        self,
        client_id: str,
        client_name: str,
        redirect_uris: List[str],
    ) -> Dict[str, Any]:
        now = int(time.time())
        clean_uris = [str(u) for u in (redirect_uris or []) if str(u).strip()]
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    "INSERT INTO oauth_clients(client_id, client_name, redirect_uris_json, created_at) "
                    "VALUES (?, ?, ?, ?) "
                    "ON CONFLICT(client_id) DO UPDATE SET client_name=excluded.client_name, "
                    "redirect_uris_json=excluded.redirect_uris_json",
                    (client_id, client_name, json.dumps(clean_uris), now),
                )
                conn.execute("COMMIT")
                return {"client_id": client_id, "client_name": client_name, "redirect_uris": clean_uris}
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def get_oauth_client(self, client_id: str) -> Optional[Dict[str, Any]]:
        if not client_id:
            return None
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM oauth_clients WHERE client_id=?", (client_id,)).fetchone()
                if not row:
                    return None
                return {
                    "client_id": row["client_id"],
                    "client_name": row["client_name"],
                    "redirect_uris": json.loads(row["redirect_uris_json"] or "[]"),
                    "created_at": row["created_at"],
                }
            finally:
                conn.close()

    def save_oauth_session(
        self,
        access_hash: str,
        refresh_hash: str,
        client_id: str,
        parent_prefix: str,
        identity: Dict[str, Any],
        access_expires_at: int,
        refresh_expires_at: int,
    ) -> None:
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM oauth_tokens WHERE refresh_expires_at < ?", (now,))
                conn.execute(
                    "INSERT INTO oauth_tokens("
                    "access_hash, refresh_hash, client_id, parent_prefix, identity_json, "
                    "access_expires_at, refresh_expires_at, created_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        access_hash,
                        refresh_hash,
                        client_id or "",
                        parent_prefix or "",
                        json.dumps(identity),
                        int(access_expires_at),
                        int(refresh_expires_at),
                        now,
                    ),
                )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def lookup_oauth_access(self, access_hash: str) -> Optional[Dict[str, Any]]:
        if not access_hash:
            return None
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT identity_json, parent_prefix, client_id, access_expires_at "
                    "FROM oauth_tokens WHERE access_hash=?",
                    (access_hash,),
                ).fetchone()
                if not row or int(row["access_expires_at"]) < now:
                    return None
                return {
                    "identity": json.loads(row["identity_json"]),
                    "parent_prefix": row["parent_prefix"] or "",
                    "client_id": row["client_id"] or "",
                }
            finally:
                conn.close()

    def lookup_oauth_refresh(self, refresh_hash: str) -> Optional[Dict[str, Any]]:
        if not refresh_hash:
            return None
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT id, identity_json, parent_prefix, client_id, refresh_expires_at "
                    "FROM oauth_tokens WHERE refresh_hash=?",
                    (refresh_hash,),
                ).fetchone()
                if not row or int(row["refresh_expires_at"]) < now:
                    return None
                return {
                    "id": int(row["id"]),
                    "identity": json.loads(row["identity_json"]),
                    "parent_prefix": row["parent_prefix"] or "",
                    "client_id": row["client_id"] or "",
                }
            finally:
                conn.close()

    def rotate_oauth_refresh(
        self,
        old_refresh_hash: str,
        new_access_hash: str,
        new_refresh_hash: str,
        new_access_exp: int,
        new_refresh_exp: int,
        client_id: str = "",
    ) -> Optional[Dict[str, Any]]:
        now = int(time.time())
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM oauth_tokens WHERE refresh_hash=?",
                    (old_refresh_hash,),
                ).fetchone()
                if not row or int(row["refresh_expires_at"]) < now:
                    conn.execute("ROLLBACK")
                    return None
                stored_cid = row["client_id"] or ""
                if client_id and stored_cid and client_id != stored_cid:
                    conn.execute("ROLLBACK")
                    return None
                conn.execute(
                    "UPDATE oauth_tokens SET access_hash=?, refresh_hash=?, "
                    "access_expires_at=?, refresh_expires_at=? WHERE id=?",
                    (new_access_hash, new_refresh_hash, int(new_access_exp), int(new_refresh_exp), int(row["id"])),
                )
                conn.execute("COMMIT")
                return {
                    "identity": json.loads(row["identity_json"]),
                    "parent_prefix": row["parent_prefix"] or "",
                    "client_id": stored_cid,
                }
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def revoke_oauth_by_parent_prefix(self, prefix: str) -> int:
        pref = (prefix or "").strip()
        if not pref:
            return 0
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute("DELETE FROM oauth_tokens WHERE parent_prefix LIKE ?", (pref + "%",))
                conn.execute("COMMIT")
                return int(cur.rowcount or 0)
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()
