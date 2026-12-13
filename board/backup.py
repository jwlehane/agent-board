"""board/backup.py: nightly backups and a restore drill that can fail (stdlib only).

A backup nobody has restored is a hope, not a backup. ``backup`` writes a
consistent SQLite copy plus a manifest; ``drill`` restores the newest copy into
a scratch directory and checks it against the live board. Both record their
result as a health check, and Today turns a failed or overdue check into an
item for the owner.

``backup`` can also hand the finished file to a copy command, so it lands in
storage the client owns. The command is split like a shell line but never run
through a shell; ``{file}`` is replaced by the backup's path. Examples:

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
) -> Dict[str, Any]:
    """Write ``board-<UTC>.db`` and its ``.json`` manifest to ``dest``; prune to ``keep``.

    Raises ``RuntimeError`` with a plain reason when any step fails, including the
    copy command. The caller records the result.
    """
    dest = Path(dest) if dest else default_backup_dir()
    db_path = Path(db_path)
    if not db_path.is_file():
        raise RuntimeError(f"No board database at {db_path}.")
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
    manifest = {
        "file": out.name,
        "taken_at": ts,
        "max_created_at": int(max_created or 0),
        "cards": len(ids),
        "card_ids_sha256": hashlib.sha256("\n".join(ids).encode("utf-8")).hexdigest(),
        "sha256": _sha256(out),
        "bytes": out.stat().st_size,
    }
    man_path = out.with_suffix(".json")
    man_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    os.chmod(man_path, 0o600)

    copied = ""
    if copy_cmd.strip():
        argv = [part.replace("{file}", str(out)) for part in shlex.split(copy_cmd)]
        if not any(str(out) in part for part in argv):
            argv.append(str(out))
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=600)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise RuntimeError(f"The local backup worked, but the copy command could not run: {exc}") from exc
        if proc.returncode != 0:
            tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-1:] or [""]
            raise RuntimeError(
                f"The local backup worked, but the copy command failed (exit {proc.returncode}): {tail[0][:200]}"
            )
        copied = argv[0]

    pruned: List[str] = []
    if keep > 0:
        for old in list_backups(dest)[:-keep]:
            old.unlink(missing_ok=True)
            old.with_suffix(".json").unlink(missing_ok=True)
            pruned.append(old.name)
    return {"path": str(out), "manifest": manifest, "copied_with": copied, "pruned": pruned}


def drill(db_path: Path, dest: Optional[Path] = None, scratch_root: Optional[Path] = None) -> Dict[str, Any]:
    """Restore the newest backup into a scratch directory and compare it with the live board.

    Fails (``RuntimeError``) when there is no backup, the file no longer matches its
    manifest, the restored copy fails SQLite's integrity check, or a card that was on
    the live board when the backup was taken is missing from the restored copy.
    """
    dest = Path(dest) if dest else default_backup_dir()
    backups = list_backups(dest)
    if not backups:
        raise RuntimeError(f"No backups found in {dest}. Run: agent-board backup")
    newest = backups[-1]
    man_path = newest.with_suffix(".json")
    try:
        manifest = json.loads(man_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise RuntimeError(f"{newest.name} has no readable manifest ({exc}).") from exc
    actual = _sha256(newest)
    if actual != manifest.get("sha256"):
        raise RuntimeError(f"{newest.name} changed after it was written: its checksum no longer matches the manifest.")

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
        expected = set(_card_ids(live, created_before=int(manifest.get("taken_at") or 0)))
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
    }
