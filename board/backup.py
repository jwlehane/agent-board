"""board/backup.py: nightly backups and a restore drill that can fail (stdlib only).

A backup nobody has restored is a hope, not a backup. ``backup`` writes a
consistent SQLite copy plus a manifest; ``drill`` restores the newest copy into
a scratch directory and checks it against the live board. Both record their
result as a health check, and Today turns a failed or overdue check into an
item for the owner.

A backup is up to three files: ``board-<UTC>.db``, the token registry as
``board-<UTC>.tokens.json`` (SHA-256 hashes and short prefixes only, never a
usable token), and the ``board-<UTC>.json`` manifest with both checksums.
``restore`` puts one back as the live board.

``backup`` can also hand each finished file to a copy command, so it lands in
storage the client owns. The command is split like a shell line but never run
through a shell; ``{file}`` is replaced by the file's path. It runs once per
file, the manifest last. Examples:

    rclone copy {file} client-drive:agent-board-backups
    aws s3 cp {file} s3://client-bucket/agent-board/
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

BACKUP_CHECK = "backup"
DRILL_CHECK = "restore_drill"
BACKUP_MAX_AGE_SEC = 2 * 86400  # nightly, with a day's grace
DRILL_MAX_AGE_SEC = 8 * 86400  # weekly, with a day's grace
DEFAULT_KEEP = 14
_NAME_RE = re.compile(r"^board-(\d{8}T\d{6}Z)\.db$")
TOKENS_SUFFIX = ".tokens.json"
TOKEN_MODES = ("auto", "keep", "backup")


def default_backup_dir() -> Path:
    env = os.environ.get("AGENT_BOARD_BACKUP_DIR")
    if env:
        return Path(env)
    xdg = Path(os.environ.get("XDG_DATA_HOME") or (Path.home() / ".local/share"))
    return xdg / "agent-board/backups"


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _card_ids(conn: sqlite3.Connection, created_before: Optional[int] = None) -> List[str]:
    if created_before is None:
        rows = conn.execute("SELECT id FROM tasks ORDER BY id").fetchall()
    else:
        rows = conn.execute("SELECT id FROM tasks WHERE created_at < ? ORDER BY id", (created_before,)).fetchall()
    return [str(r[0]) for r in rows]


def _integrity(conn: sqlite3.Connection) -> str:
    row = conn.execute("PRAGMA integrity_check").fetchone()
    return str(row[0]) if row else "no result"


def tokens_file_for(db_backup: Path) -> Path:
    """``board-<UTC>.db`` -> ``board-<UTC>.tokens.json``."""
    return db_backup.with_name(db_backup.name[: -len(".db")] + TOKENS_SUFFIX)


def _parse_registry(raw: bytes, where: str) -> Dict[str, Any]:
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError(f"{where} is not a readable token registry: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("tokens"), list):
        raise RuntimeError(f"{where} is not a token registry (no \"tokens\" list).")
    return data


def _write_private(path: Path, raw: bytes) -> None:
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_bytes(raw)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def _run_copy(copy_cmd: str, path: Path) -> str:
    argv = [part.replace("{file}", str(path)) for part in shlex.split(copy_cmd)]
    if not any(str(path) in part for part in argv):
        argv.append(str(path))
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"The local backup worked, but the copy command could not run: {exc}") from exc
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or [""]
        raise RuntimeError(
            f"The local backup worked, but the copy command failed on {path.name} (exit {proc.returncode}): {tail[0][:200]}"
        )
    return argv[0]


def verified_manifest(db_backup: Path) -> Dict[str, Any]:
    """Read ``db_backup``'s manifest and check the file against it."""
    man_path = db_backup.with_suffix(".json")
    try:
        manifest = json.loads(man_path.read_text(encoding="utf-8"))
        if not isinstance(manifest, dict):
            raise ValueError("not a JSON object")
    except (OSError, ValueError) as exc:
        raise RuntimeError(
            f"{db_backup.name} has no readable manifest ({exc}). It is {man_path.name}, next to the backup."
        ) from exc
    if _sha256(db_backup) != manifest.get("sha256"):
        raise RuntimeError(f"{db_backup.name} changed after it was written: its checksum no longer matches the manifest.")
    return manifest


def _verified_tokens(db_backup: Path, manifest: Dict[str, Any]) -> Optional[bytes]:
    """The backup's token registry, checked against the manifest; ``None`` if it has none."""
    info = manifest.get("tokens")
    if not info:
        return None
    tok_path = tokens_file_for(db_backup)
    try:
        raw = tok_path.read_bytes()
    except OSError as exc:
        raise RuntimeError(f"{db_backup.name}'s token file {tok_path.name} is missing or unreadable ({exc}).") from exc
    if hashlib.sha256(raw).hexdigest() != info.get("sha256"):
        raise RuntimeError(f"{tok_path.name} changed after it was written: its checksum no longer matches the manifest.")
    return raw


def list_backups(dest: Path) -> List[Path]:
    if not dest.is_dir():
        return []
    return sorted((p for p in dest.iterdir() if _NAME_RE.match(p.name)), key=lambda p: p.name)


def backup(
    db_path: Path,
    dest: Optional[Path] = None,
    keep: int = DEFAULT_KEEP,
    copy_cmd: str = "",
    now: Optional[int] = None,
    tokens_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Write ``board-<UTC>.db``, the token registry and the ``.json`` manifest to ``dest``; prune to ``keep``.

    ``tokens_path`` is the live ``tokens.json``; a missing file means no tokens yet.
    Raises ``RuntimeError`` with a plain reason when any step fails, including the
    copy command. The caller records the result.
    """
    dest = Path(dest) if dest else default_backup_dir()
    db_path = Path(db_path)
    if not db_path.is_file():
        raise RuntimeError(f"No board database at {db_path}.")
    # Read the registry once, before anything is written: it is replaced atomically,
    # so one read is a consistent copy, and a broken registry fails the whole backup.
    tok_raw: Optional[bytes] = None
    tok_count = 0
    if tokens_path is not None and Path(tokens_path).is_file():
        tok_raw = Path(tokens_path).read_bytes()
        tok_count = len(_parse_registry(tok_raw, str(tokens_path))["tokens"])
    dest.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(dest, 0o700)
    except OSError:
        pass
    ts = int(time.time()) if now is None else int(now)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(ts))
    out = dest / f"board-{stamp}.db"
    tmp = dest / f".board-{stamp}.db.tmp"

    src = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=15.0)
    try:
        dst = sqlite3.connect(str(tmp))
        try:
            src.backup(dst)
            # The live board runs in WAL mode and the copy inherits it. A backup must be
            # one self-contained file, so switch the copy to a rollback journal.
            dst.execute("PRAGMA journal_mode=DELETE")
            check = _integrity(dst)
            if check != "ok":
                raise RuntimeError(f"The new copy failed SQLite's integrity check: {check}")
            ids = _card_ids(dst)
            max_created = dst.execute("SELECT MAX(created_at) FROM tasks").fetchone()[0]
        finally:
            dst.close()
    except sqlite3.Error as exc:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"SQLite could not copy the board: {exc}") from exc
    except RuntimeError:
        tmp.unlink(missing_ok=True)
        raise
    finally:
        src.close()

    os.chmod(tmp, 0o600)
    os.replace(tmp, out)
    tok_out: Optional[Path] = None
    if tok_raw is not None:
        tok_out = tokens_file_for(out)
        _write_private(tok_out, tok_raw)
    manifest = {
        "file": out.name,
        "taken_at": ts,
        "max_created_at": int(max_created or 0),
        "cards": len(ids),
        "card_ids_sha256": hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest(),
        "sha256": _sha256(out),
        "bytes": out.stat().st_size,
        "tokens": (
            {"file": tok_out.name, "sha256": hashlib.sha256(tok_raw).hexdigest(), "count": tok_count}
            if tok_out is not None and tok_raw is not None
            else None
        ),
    }
    man_path = out.with_suffix(".json")
    _write_private(man_path, (json.dumps(manifest, indent=2) + "\n").encode("utf-8"))

    copied = ""
    if copy_cmd.strip():
        # The manifest goes last: once it is offsite, the files it names are too.
        for path in [out] + ([tok_out] if tok_out is not None else []) + [man_path]:
            copied = _run_copy(copy_cmd, path)

    pruned: List[str] = []
    if keep > 0:
        for old in list_backups(dest)[:-keep]:
            old.unlink(missing_ok=True)
            old.with_suffix(".json").unlink(missing_ok=True)
            tokens_file_for(old).unlink(missing_ok=True)
            pruned.append(old.name)
    return {"path": str(out), "manifest": manifest, "copied_with": copied, "pruned": pruned}


def drill(
    db_path: Path,
    dest: Optional[Path] = None,
    scratch_root: Optional[Path] = None,
    tokens_path: Optional[Path] = None,
) -> Dict[str, Any]:
    """Restore the newest backup into a scratch directory and compare it with the live board.

    Fails (``RuntimeError``) when there is no backup, the file no longer matches its
    manifest, the restored copy fails SQLite's integrity check, a card that was on
    the live board when the backup was taken is missing from the restored copy, or
    (when ``tokens_path`` is provided) pre-backup live tokens are missing from the backup.
    """
    dest = Path(dest) if dest else default_backup_dir()
    backups = list_backups(dest)
    if not backups:
        raise RuntimeError(f"No backups found in {dest}. Run: agent-board backup")
    newest = backups[-1]
    manifest = verified_manifest(newest)
    tok_raw = _verified_tokens(newest, manifest)
    backup_toks = _parse_registry(tok_raw, tokens_file_for(newest).name)["tokens"] if tok_raw is not None else None
    tok_count = len(backup_toks) if backup_toks is not None else None
    if tok_count is not None and isinstance(manifest.get("tokens"), dict):
        if manifest["tokens"].get("count") != tok_count:
            raise RuntimeError(
                f"Backup {newest.name} manifest token count ({manifest['tokens'].get('count')}) "
                f"does not match token file count ({tok_count})."
            )
    warnings: List[str] = []
    live_tok_count: Optional[int] = None
    taken_at = int(manifest.get("taken_at") or 0)
    if tokens_path is not None and Path(tokens_path).is_file():
        live_raw = Path(tokens_path).read_bytes()
        live_toks = _parse_registry(live_raw, str(tokens_path))["tokens"]
        live_tok_count = len(live_toks)
        if tok_raw is None and live_tok_count > 0 and any(
            int(t.get("created_at") or 0) <= taken_at for t in live_toks if isinstance(t, dict)
        ):
            raise RuntimeError(
                f"Live token registry has {live_tok_count} token(s), but backup {newest.name} "
                "has no token file (check AGENT_BOARD_TOKENS)."
            )
        expected_prefixes = {
            str(t["prefix"]) for t in live_toks
            if isinstance(t, dict) and t.get("prefix") and int(t.get("created_at") or 0) < taken_at
        }
        backed_prefixes = {str(t["prefix"]) for t in (backup_toks or []) if isinstance(t, dict) and t.get("prefix")}
        missing_toks = sorted(expected_prefixes - backed_prefixes)
        if missing_toks:
            raise RuntimeError(
                f"Backup {newest.name} is missing {len(missing_toks)} live token(s) created before "
                f"the backup: {', '.join(missing_toks[:5])}"
            )
        if live_tok_count != (tok_count or 0):
            warnings.append(
                f"Live tokens.json has {live_tok_count} token(s) vs {tok_count or 0} in backup "
                f"{newest.name} (tokens changed since backup)."
            )

    with tempfile.TemporaryDirectory(dir=str(scratch_root) if scratch_root else None, prefix="agent-board-drill-") as tmpd:
        restored = Path(tmpd) / "restored.db"
        shutil.copy2(newest, restored)
        conn = sqlite3.connect(f"file:{restored}?mode=ro", uri=True)
        try:
            check = _integrity(conn)
            if check != "ok":
                raise RuntimeError(f"The restored copy failed SQLite's integrity check: {check}")
            restored_ids = set(_card_ids(conn))
            by_status = {str(r[0]): int(r[1]) for r in conn.execute("SELECT status, COUNT(*) FROM tasks GROUP BY status")}
        except sqlite3.Error as exc:
            raise RuntimeError(f"The restored copy could not be read: {exc}") from exc
        finally:
            conn.close()

    live = sqlite3.connect(f"file:{Path(db_path)}?mode=ro", uri=True, timeout=15.0)
    try:
        # Cards created in the same second as the backup may or may not be in it; leave them out.
        expected = set(_card_ids(live, created_before=taken_at))
    finally:
        live.close()
    missing = sorted(expected - restored_ids)
    if missing:
        sample = ", ".join(missing[:5]) + (" ..." if len(missing) > 5 else "")
        raise RuntimeError(
            f"The restored copy of {newest.name} has {len(restored_ids)} cards, but {len(missing)} card(s) that were on "
            f"the live board when it was taken are missing: {sample}"
        )
    return {
        "backup": newest.name,
        "taken_at": manifest.get("taken_at"),
        "restored_cards": len(restored_ids),
        "expected_cards": len(expected),
        "by_status": by_status,
        "tokens": tok_count,
        "live_tokens": live_tok_count,
        "warnings": warnings,
    }


def describe_backups(dest: Optional[Path] = None) -> List[Dict[str, Any]]:
    """Every backup in ``dest``, oldest first, with whether it still matches its manifest."""
    dest = Path(dest) if dest else default_backup_dir()
    out: List[Dict[str, Any]] = []
    for path in list_backups(dest):
        item: Dict[str, Any] = {"file": path.name, "taken_at": None, "cards": None, "tokens": None, "ok": False}
        try:
            manifest = verified_manifest(path)
            tok_raw = _verified_tokens(path, manifest)
            item.update(taken_at=manifest.get("taken_at"), cards=manifest.get("cards"), ok=True)
            if tok_raw is not None:
                item["tokens"] = len(_parse_registry(tok_raw, tokens_file_for(path).name)["tokens"])
        except RuntimeError as exc:
            item["problem"] = str(exc)
        out.append(item)
    return out


def find_backup(dest: Optional[Path] = None, name: Optional[str] = None) -> Path:
    """The backup to restore: ``name`` (a file in ``dest``, or a path), else the newest in ``dest``."""
    dest = Path(dest) if dest else default_backup_dir()
    if name:
        given = Path(name)
        path = given if (given.is_absolute() or len(given.parts) > 1) else dest / given
        if not path.is_file():
            raise RuntimeError(f"No backup at {path}. See them with: agent-board restore --list")
        if not path.name.endswith(".db"):
            raise RuntimeError(f"{path.name} is not a board backup (board-<time>.db).")
        return path
    backups = list_backups(dest)
    if not backups:
        raise RuntimeError(f"No backups found in {dest}.")
    return backups[-1]


def _chown_like(path: Path, ref: Path) -> None:
    """As root, give ``path`` the owner of ``ref`` so the board's own user can open it."""
    if not hasattr(os, "geteuid") or os.geteuid() != 0:
        return
    st = ref.stat()
    os.chown(path, st.st_uid, st.st_gid)


def restore(
    db_path: Path,
    backup_path: Path,
    tokens_path: Optional[Path] = None,
    tokens_mode: str = "auto",
    now: Optional[int] = None,
) -> Dict[str, Any]:
    """Make ``backup_path`` the live board. The board must not be running.

    The backup is checked first (manifest checksum, SQLite integrity), so a bad
    backup changes nothing. The current database (with its ``-wal`` and ``-shm``
    files) is moved into ``before-restore-<UTC>/`` next to it, never deleted.

    Tokens (``tokens_mode``):
      - ``auto``: keep the live ``tokens.json`` if it holds any token; otherwise
        (a new server) put the backup's back.
      - ``keep``: never touch the live tokens.
      - ``backup``: replace the live tokens with the backup's.
    Putting old tokens back revives any token revoked since the backup was taken;
    the result lists those it can see and says to revoke them again.
    """
    if tokens_mode not in TOKEN_MODES:
        raise RuntimeError(f"Unknown tokens mode {tokens_mode!r}; use one of {', '.join(TOKEN_MODES)}.")
    db_path = Path(db_path)
    backup_path = Path(backup_path)
    manifest = verified_manifest(backup_path)
    tok_raw = _verified_tokens(backup_path, manifest)
    backup_tokens = _parse_registry(tok_raw, tokens_file_for(backup_path).name)["tokens"] if tok_raw is not None else None

    live_tok = Path(tokens_path) if tokens_path is not None else None
    live_tokens: Optional[List[Any]] = None
    if live_tok is not None and live_tok.is_file():
        try:
            live_tokens = _parse_registry(live_tok.read_bytes(), str(live_tok))["tokens"]
        except RuntimeError:
            live_tokens = None  # unreadable: treat like no tokens, and keep the file aside
    if tokens_mode == "keep":
        tokens_action = "kept" if live_tokens is not None else "none"
    elif tokens_mode == "backup":
        if backup_tokens is None:
            raise RuntimeError(f"{backup_path.name} has no token file to restore. Use --tokens keep.")
        tokens_action = "restored"
    elif live_tokens:
        tokens_action = "kept"
    else:
        tokens_action = "restored" if backup_tokens is not None else "none"
    if tokens_action == "restored" and live_tok is None:
        raise RuntimeError("No token file path is set (AGENT_BOARD_TOKENS), so the tokens cannot be restored.")

    data_dir = db_path.parent
    data_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time()) if now is None else int(now)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(ts))
    tmp = data_dir / f".restore-{stamp}.db.tmp"
    shutil.copyfile(backup_path, tmp)
    os.chmod(tmp, 0o600)
    try:
        conn = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
        try:
            check = _integrity(conn)
            cards = len(_card_ids(conn))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"{backup_path.name} could not be read as a board: {exc}") from exc
    if check != "ok":
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"{backup_path.name} failed SQLite's integrity check: {check}")

    aside = data_dir / f"before-restore-{stamp}"
    to_move = [Path(str(db_path) + sfx) for sfx in ("", "-wal", "-shm")]
    if tokens_action == "restored" and live_tok is not None:
        to_move.append(live_tok)
    to_move = [p for p in to_move if p.exists()]
    moved: List[tuple] = []
    try:
        if to_move:
            aside.mkdir(mode=0o700)
            _chown_like(aside, data_dir)
            for src in to_move:
                dst = aside / src.name
                os.replace(src, dst)
                moved.append((src, dst))
        os.replace(tmp, db_path)
        _chown_like(db_path, data_dir)
        if tokens_action == "restored" and live_tok is not None and tok_raw is not None:
            live_tok.parent.mkdir(parents=True, exist_ok=True)
            _write_private(live_tok, tok_raw)
            _chown_like(live_tok, live_tok.parent)
    except OSError:
        # Put back what was moved, so a failed restore leaves the board as it was.
        if db_path.exists() and not tmp.exists() and moved:
            db_path.unlink(missing_ok=True)
        for src, dst in reversed(moved):
            try:
                os.replace(dst, src)
            except OSError:
                pass
        tmp.unlink(missing_ok=True)
        try:
            aside.rmdir()
        except OSError:
            pass
        raise

    revived: List[Dict[str, Any]] = []
    warnings: List[str] = []
    if tokens_action == "restored" and backup_tokens is not None:
        if live_tokens:  # replacing real tokens: name each one the backup brings back
            live_prefixes = {str(t.get("prefix")) for t in live_tokens if isinstance(t, dict)}
            revived = [
                {"prefix": str(t.get("prefix")), "label": str(t.get("label") or "")}
                for t in backup_tokens
                if isinstance(t, dict) and str(t.get("prefix")) not in live_prefixes
            ]
            if revived:
                warnings.append(
                    f"{len(revived)} token(s) were revoked after this backup and work again: "
                    + ", ".join(f"{r['prefix']} ({r['label']})" if r["label"] else r["prefix"] for r in revived)
                    + ". Revoke them again: agent-board token revoke PREFIX"
                )
        else:
            taken = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(int(manifest.get("taken_at") or 0)))
            warnings.append(
                f"Any token revoked after {taken} works again. Check them with 'agent-board token list' "
                "and revoke any that should not."
            )
    if backup_tokens is None and tokens_action == "none":
        warnings.append("This backup has no token file and there are no tokens here: issue new ones (agent-board token invite).")
    return {
        "backup": backup_path.name,
        "taken_at": manifest.get("taken_at"),
        "cards": cards,
        "moved_aside": str(aside) if moved else None,
        "tokens": tokens_action,
        "tokens_count": len(backup_tokens) if tokens_action == "restored" and backup_tokens is not None
        else (len(live_tokens) if live_tokens is not None else 0),
        "revived_tokens": revived,
        "warnings": warnings,
    }
