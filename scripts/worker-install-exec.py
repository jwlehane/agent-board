#!/usr/bin/env python3
"""Deterministic pre-LLM S13 software install runner for agent-worker.sh (stdlib only).

Validates canonical full-card hash, checks free disk, atomically consumes the single-use
board approval, executes approved installs under a scrubbed env from /tmp with shell=False
and isolated tool PATH, and guarantees an append-only install-receipt is posted.

Provenance: Assisted by Google Antigravity | Models: Gemini Neon (High) [planning],
Gemini Helium (High) [execution] | 2026-12-30 | Ref: GBK-5d92124d
"""
from __future__ import annotations

import argparse, hashlib, hmac, json, os, shutil, stat, subprocess, sys, tarfile, tempfile, time, zipfile
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))

from board.installs import (  # noqa: E402
    DISTRO_SIGNED_CURRENT, PROTECTED_BINARIES, _PROTECTED_PREFIXES, _SHELL_EXTS,
    compute_install_approval_hash, strip_query_urls, validate_install_request,
)

EXIT_OK, EXIT_INSTALL_FAILED, EXIT_SECURITY_FAILED = 0, 20, 30
MAX_DOWNLOAD_BYTES, MAX_EXTRACT_BYTES = 104857600, 209715200
DEFAULT_SYS_BIN_DIRS = ("/usr/local/bin", "/usr/bin", "/bin")


class InstallExecError(Exception):
    def __init__(self, message: str, exit_code: int = 1, output_tail: str = ""):
        super().__init__(message)
        self.message, self.exit_code, self.output_tail = message, exit_code, output_tail


class InstallSecurityError(Exception):
    def __init__(self, message: str, output_tail: str = ""):
        super().__init__(message)
        self.message, self.output_tail = message, output_tail


class BoardAPI:
    def __init__(self, base_url: str, token: str):
        self.base_url, self._token = base_url.rstrip("/"), token

    def req(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Tuple[int, Dict[str, Any]]:
        if not self.base_url:
            return 0, {"error": "AGENT_BOARD_URL not set"}
        headers = {"Accept": "application/json"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        data = json.dumps(body).encode("utf-8") if body is not None else None
        if data is not None:
            headers["Content-Type"] = "application/json"
        r = Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urlopen(r, timeout=20) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                return resp.status, json.loads(raw) if raw else {}
        except HTTPError as exc:
            raw = exc.read().decode("utf-8", errors="replace")
            try:
                return exc.code, json.loads(raw)
            except ValueError:
                return exc.code, {"error": raw}
        except (URLError, OSError, ValueError) as exc:
            return 0, {"error": str(exc)}


def _sys_bin_dirs() -> Tuple[str, ...]:
    ov = os.environ.get("AGENT_BOARD_INSTALL_SYS_BIN_DIRS", "").strip()
    return tuple(p for p in ov.split(os.pathsep) if p) if ov else DEFAULT_SYS_BIN_DIRS


def _resolve_os_bin(name: str, *, home_dir: str) -> str:
    cands = list(_sys_bin_dirs())
    if name == "uv":
        cands.append(str(Path(home_dir) / ".local/bin"))
    elif name == "brew":
        cands.extend(["/opt/homebrew/bin", "/home/linuxbrew/.linuxbrew/bin"])
    for d in cands:
        p = Path(d) / name
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
    raise InstallExecError(f"Required OS binary '{name}' not found in trusted paths.")


def _check_bin_safe(name: str, sys_dirs: Tuple[str, ...]) -> None:
    if not name or name.startswith(".") or "/" in name or "\\" in name or ".." in name:
        raise InstallSecurityError(f"Unsafe binary entrypoint name: {name!r}")
    low = name.lower()
    if low.endswith(_SHELL_EXTS):
        raise InstallSecurityError(f"Shell script entrypoint rejected: '{name}'")
    if low in PROTECTED_BINARIES or any(low.startswith(p) for p in _PROTECTED_PREFIXES):
        raise InstallSecurityError(f"Binary '{name}' collides with protected system/worker name.")
    for d in (*sys_dirs, "/usr/sbin", "/sbin"):
        cand = Path(d) / name
        if cand.exists() and os.access(cand, os.X_OK):
            raise InstallSecurityError(f"Binary '{name}' shadows existing executable in {d}.")


def _check_disk_free(paths: List[Path], min_mib: int) -> None:
    need = max(1, min_mib) * 1024 * 1024
    for p in paths:
        probe = p
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        free = shutil.disk_usage(probe).free
        if free < need:
            raise InstallExecError(f"Insufficient free disk on {probe}: {free // (1024 * 1024)} MiB < {min_mib} MiB floor.")


def _clean_env(home_dir: str, tmp_dir: Path, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    env = {
        "PATH": os.pathsep.join(_sys_bin_dirs()), "HOME": home_dir, "TMPDIR": str(tmp_dir),
        "DEBIAN_FRONTEND": "noninteractive", "PIP_CONFIG_FILE": "/dev/null", "UV_NO_CONFIG": "1",
        "NPM_CONFIG_USERCONFIG": "/dev/null", "NPM_CONFIG_GLOBALCONFIG": "/dev/null", "LANG": "C.UTF-8",
    }
    if extra:
        env.update(extra)
    return env


def _run_cmd(cmd: List[str], *, env: Dict[str, str], deadline: float, stdin_text: Optional[str] = None) -> str:
    try:
        proc = subprocess.run(
            cmd, cwd="/tmp", env=env, shell=False, input=stdin_text,
            timeout=max(1.0, deadline - time.monotonic()), capture_output=True, text=True, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise InstallExecError(f"Install command timed out: {cmd[0]}", exit_code=124) from exc
    out = strip_query_urls(((proc.stdout or "") + "\n" + (proc.stderr or "")).strip())
    if proc.returncode != 0:
        raise InstallExecError(f"Command failed (exit {proc.returncode}): {cmd[0]}", exit_code=proc.returncode, output_tail=out[-1500:])
    return out[-1000:]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1048576), b""):
            h.update(chunk)
    return h.hexdigest()


def _copy_member(src: Any, dest: Path, size: int, total: int) -> int:
    total += int(size)
    if total > MAX_EXTRACT_BYTES:
        raise InstallExecError("Extracted vendor archive exceeds 200 MiB limit.")
    with src, dest.open("wb") as dst:
        shutil.copyfileobj(src, dst)
    dest.chmod(0o755)
    return total


def _extract_vendor_binaries(archive: Path, wanted: List[str], stage_dir: Path) -> List[Path]:
    want_set, found, total = set(wanted), {}, 0
    if tarfile.is_tarfile(archive):
        with tarfile.open(archive, "r:*") as tf:
            for m in tf.getmembers():
                pp = PurePosixPath(m.name)
                if pp.is_absolute() or ".." in pp.parts:
                    raise InstallSecurityError(f"Path traversal in archive member: {m.name!r}")
                if m.isreg() and pp.name in want_set and pp.name not in found and (src := tf.extractfile(m)) is not None:
                    dest = stage_dir / pp.name
                    total, found[pp.name] = _copy_member(src, dest, m.size, total), dest
    elif zipfile.is_zipfile(archive):
        with zipfile.ZipFile(archive, "r") as zf:
            for zi in zf.infolist():
                pp = PurePosixPath(zi.filename)
                if pp.is_absolute() or ".." in pp.parts:
                    raise InstallSecurityError(f"Path traversal in archive member: {zi.filename!r}")
                if not zi.is_dir() and not stat.S_ISLNK(zi.external_attr >> 16) and pp.name in want_set and pp.name not in found:
                    dest = stage_dir / pp.name
                    total, found[pp.name] = _copy_member(zf.open(zi, "r"), dest, zi.file_size, total), dest
    elif len(wanted) == 1:
        dest = stage_dir / wanted[0]
        shutil.copy2(archive, dest)
        dest.chmod(0o755)
        found[wanted[0]] = dest
    else:
        raise InstallExecError("Vendor archive format unrecognized for multiple extract_binaries.")
    missing = [b for b in wanted if b not in found]
    if missing:
        raise InstallSecurityError(f"Missing expected binaries in vendor_archive: {', '.join(missing)}")
    return [found[b] for b in wanted]


def _stage_and_link(entries: List[Path], tools_bin: Path, sys_dirs: Tuple[str, ...], cleanup_dir: Path, *, symlink: bool) -> None:
    for e in entries:
        try:
            _check_bin_safe(e.name, sys_dirs)
        except InstallSecurityError:
            shutil.rmtree(cleanup_dir, ignore_errors=True)
            raise
    for e in entries:
        dest = tools_bin / e.name
        if dest.exists() or dest.is_symlink():
            dest.unlink()
        if symlink:
            dest.symlink_to(e)
        else:
            shutil.move(str(e), str(dest))
            dest.chmod(0o755)


def _install_item(
    item: Dict[str, Any], *, tools_dir: Path, tools_bin: Path, tmp_dir: Path,
    home_dir: str, deadline: float, sys_dirs: Tuple[str, ...],
) -> str:
    src, pkg, ver = item["source"], item["package"], item["version"]
    if src == "pypi":
        stage_bin = tmp_dir / f"uv-bin-{pkg}"
        stage_bin.mkdir(parents=True, exist_ok=True)
        env = _clean_env(home_dir, tmp_dir, {"UV_TOOL_DIR": str(tools_dir / "uv-tools"), "UV_TOOL_BIN_DIR": str(stage_bin)})
        tail = _run_cmd([_resolve_os_bin("uv", home_dir=home_dir), "tool", "install", "--no-config", "--only-binary", ":all:", "--", f"{pkg}=={ver}"], env=env, deadline=deadline)
        _stage_and_link([e for e in stage_bin.iterdir() if e.is_file() or e.is_symlink()], tools_bin, sys_dirs, stage_bin, symlink=False)
        return tail
    if src == "npm":
        pkg_dir = tools_dir / "npm" / f"{pkg.replace('/', '__').replace('@', '_at_')}--{ver}"
        pkg_dir.mkdir(parents=True, exist_ok=True)
        tail = _run_cmd([_resolve_os_bin("npm", home_dir=home_dir), "install", "--prefix", str(pkg_dir), "--ignore-scripts", "--no-audit", "--no-fund", "--", f"{pkg}@{ver}"], env=_clean_env(home_dir, tmp_dir), deadline=deadline)
        nb = pkg_dir / "node_modules" / ".bin"
        if nb.is_dir():
            _stage_and_link(list(nb.iterdir()), tools_bin, sys_dirs, pkg_dir, symlink=True)
        return tail
    if src == "apt":
        spec = pkg if ver == DISTRO_SIGNED_CURRENT else f"{pkg}={ver}"
        return _run_cmd([_resolve_os_bin("apt-get", home_dir=home_dir), "install", "-y", "--no-install-recommends", "--", spec], env=_clean_env(home_dir, tmp_dir), deadline=deadline)
    if src == "brew":
        return _run_cmd([_resolve_os_bin("brew", home_dir=home_dir), "install", "--", pkg], env=_clean_env(home_dir, tmp_dir, {"HOMEBREW_NO_AUTO_UPDATE": "1", "HOMEBREW_NO_INSTALL_CLEANUP": "1"}), deadline=deadline)
    if src == "vendor_archive":
        wanted = list(item["extract_binaries"])
        for b in wanted:
            _check_bin_safe(b, sys_dirs)
        dl_path = tmp_dir / f"vendor-{pkg}.bin"
        _run_cmd([_resolve_os_bin("curl", home_dir=home_dir), "--fail", "--silent", "--show-error", "--location", "--proto", "=https", "--proto-redir", "=https", "--tlsv1.2", "--max-redirs", "3", "--max-filesize", str(MAX_DOWNLOAD_BYTES), "--output", str(dl_path), "--", item["url"]], env=_clean_env(home_dir, tmp_dir), deadline=deadline)
        if not dl_path.is_file() or dl_path.stat().st_size > MAX_DOWNLOAD_BYTES:
            raise InstallExecError("vendor_archive download missing or exceeded 100 MiB.")
        if not hmac.compare_digest(_sha256_file(dl_path), item["artifact_sha256"]):
            raise InstallSecurityError(f"vendor_archive SHA-256 mismatch for '{pkg}'.")
        stage_dir = tmp_dir / f"vendor-stage-{pkg}"
        stage_dir.mkdir(parents=True, exist_ok=True)
        _stage_and_link(_extract_vendor_binaries(dl_path, wanted, stage_dir), tools_bin, sys_dirs, stage_dir, symlink=False)
        return f"verified sha256 and installed {', '.join(wanted)}"
    raise InstallExecError(f"Unsupported install source: {src}")


def _post_block(api: BoardAPI, task_id: str, run_id: int, kind: str, reason: str) -> None:
    api.req("POST", f"/api/tasks/{quote(task_id, safe='')}/block", {"kind": kind, "reason": reason[:1000], "run_id": run_id})


def _execute(args: argparse.Namespace, token: str) -> int:
    home_dir = os.environ.get("HOME") or str(Path.home())
    tools_dir = Path(args.tools_dir or os.path.join(home_dir, ".local/share/agent-board/tools"))
    tools_bin, claim = tools_dir / "bin", json.loads(Path(args.claim_file).read_text(encoding="utf-8"))
    task_id, raw_req = str(claim.get("id") or "").strip(), claim.get("install_request") or claim.get("install_request_json")
    if not task_id or not raw_req:
        return EXIT_OK
    api = BoardAPI(args.board_url, token)
    try:
        req = validate_install_request(raw_req, is_agent=(str(claim.get("install_requested_origin") or "") != "human"))
        if req["target_worker"].lower() != args.worker_id.strip().lower():
            raise InstallSecurityError(f"Card target_worker '{req['target_worker']}' != '{args.worker_id}'.")
    except Exception as exc:
        _post_block(api, task_id, args.run_id, "needs_input", f"install_security_failed: {exc}")
        return EXIT_SECURITY_FAILED
    board_id = (args.board_id or "").strip()
    if not board_id:
        code, hdata = api.req("GET", "/health")
        board_id = str(hdata["board_id"]) if code == 200 and hdata.get("board_id") else str(claim.get("board_id") or "")
    local_hash = compute_install_approval_hash(claim, board_id=board_id, install_request=req)
    stored_hash = str(claim.get("install_approval_hash") or "").strip().lower()
    if claim.get("install_approval_state") != "approved" or not stored_hash or not hmac.compare_digest(local_hash, stored_hash):
        code, _ = api.req("POST", f"/api/tasks/{quote(task_id, safe='')}/install-consume", {"run_id": args.run_id, "worker_id": args.worker_id, "expected_hash": local_hash})
        if code != 409:
            _post_block(api, task_id, args.run_id, "needs_input", "install_security_failed: local canonical full-card hash mismatch.")
        return EXIT_SECURITY_FAILED
    try:
        _check_disk_free([Path("/tmp"), tools_dir], args.min_disk_mib)
    except InstallExecError as exc:
        _post_block(api, task_id, args.run_id, "capability", f"install_failed: {exc.message}")
        return EXIT_INSTALL_FAILED
    code, cdata = api.req("POST", f"/api/tasks/{quote(task_id, safe='')}/install-consume", {"run_id": args.run_id, "worker_id": args.worker_id, "expected_hash": local_hash})
    if code != 200 or not hmac.compare_digest(str(cdata.get("approval_hash") or ""), local_hash):
        _post_block(api, task_id, args.run_id, "needs_input", f"install_security_failed: install-consume rejected ({code}: {cdata.get('error', '')}).")
        return EXIT_SECURITY_FAILED
    ticket, deadline, sys_dirs = cdata.get("install_ticket"), time.monotonic() + max(10, int(args.timeout_sec)), _sys_bin_dirs()
    outcome, exit_code, sudo_used, reason, tails, resolved = "ok", 0, False, "", [], {}
    try:
        tools_bin.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="ab-inst-", dir="/tmp") as tmp_str:
            tmp_dir = Path(tmp_str); tmp_dir.chmod(0o700)
            sudo_items = [it for it in req["items"] if it["source"] == "apt" and it.get("sudo")]
            if sudo_items:
                if not isinstance(ticket, dict):
                    raise InstallSecurityError("Missing board-signed install_ticket for sudo apt install.")
                direct = os.geteuid() == 0 or os.environ.get("AGENT_BOARD_INSTALL_HELPER_DIRECT") == "1"
                cmd = [args.helper_bin, "--ticket-stdin"] if direct else [_resolve_os_bin("sudo", home_dir=home_dir), "-n", args.helper_bin, "--ticket-stdin"]
                tails.append(_run_cmd(cmd, env=_clean_env(home_dir, tmp_dir), deadline=deadline, stdin_text=json.dumps(ticket)))
                sudo_used = True
                for it in sudo_items:
                    resolved[f"apt:{it['package']}"] = it["version"]
            for it in req["items"]:
                if not (it["source"] == "apt" and it.get("sudo")):
                    tails.append(_install_item(it, tools_dir=tools_dir, tools_bin=tools_bin, tmp_dir=tmp_dir, home_dir=home_dir, deadline=deadline, sys_dirs=sys_dirs))
                    resolved[f"{it['source']}:{it['package']}"] = it["version"]
    except InstallSecurityError as exc:
        outcome, exit_code, reason = "install_security_failed", 1, exc.message
        if exc.output_tail: tails.append(exc.output_tail)
    except InstallExecError as exc:
        outcome, exit_code, reason = "install_failed", int(exc.exit_code or 1), exc.message
        if exc.output_tail: tails.append(exc.output_tail)
    except Exception as exc:
        outcome, exit_code, reason = "install_failed", 1, str(exc)
    finally:
        api.req("POST", f"/api/tasks/{quote(task_id, safe='')}/install-receipt", {
            "run_id": args.run_id, "worker_id": args.worker_id, "outcome": outcome, "exit_code": exit_code,
            "resolved_versions": resolved, "sudo_used": sudo_used, "output_tail": "\n".join(t for t in tails if t)[-1800:], "reason": reason[:500],
        })
    if outcome != "ok":
        print(f"{outcome}: {reason}", file=sys.stderr)
        return EXIT_SECURITY_FAILED if outcome == "install_security_failed" else EXIT_INSTALL_FAILED
    return EXIT_OK


def main(argv: List[str] | None = None) -> int:
    token = os.environ.pop("AGENT_BOARD_TOKEN", "").strip()
    ap = argparse.ArgumentParser(description="Deterministic pre-LLM S13 installer.")
    for flag, kw in (
        ("--claim-file", {"required": True}), ("--board-url", {"default": os.environ.get("AGENT_BOARD_URL", "")}),
        ("--worker-id", {"required": True}), ("--run-id", {"required": True, "type": int}), ("--board-id", {"default": ""}),
        ("--tools-dir", {"default": os.environ.get("AGENT_BOARD_TOOLS_DIR", "")}),
        ("--helper-bin", {"default": os.environ.get("AGENT_BOARD_INSTALL_HELPER", "/usr/local/libexec/agent-board-install")}),
        ("--min-disk-mib", {"type": int, "default": int(os.environ.get("AGENT_BOARD_MIN_INSTALL_DISK_MIB", "2048"))}),
        ("--timeout-sec", {"type": int, "default": int(os.environ.get("AGENT_BOARD_INSTALL_TIMEOUT_SEC", "300"))}),
    ):
        ap.add_argument(flag, **kw)
    return _execute(ap.parse_args(argv), token)


if __name__ == "__main__":
    raise SystemExit(main())
