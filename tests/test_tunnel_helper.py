"""The tunnel helper: set up Cloudflare Tunnel, then check the public address from outside.

The outside check is the part that matters: it must fail while the tunnel is down
and pass once it is up. Here a small forwarding proxy stands in for the tunnel. It
adds the headers cloudflared adds (``X-Forwarded-For``, ``Cf-Connecting-Ip``,
``X-Forwarded-Proto``) and passes ``Host`` through, so the board sees what it sees
behind a real tunnel. A fake ``cloudflared`` on PATH stands in for Cloudflare's
API in the setup tests, so nothing here touches the network.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import textwrap
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from unittest import mock
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from board import public_check  # noqa: E402
from test_human_gate_and_assignment import _ServerCase  # noqa: E402

TUNNEL_SH = REPO_DIR / "scripts" / "tunnel.sh"
_DIRECT = build_opener(ProxyHandler({}))


class _TunnelProxy(ThreadingHTTPServer):
    """Forwards to ``upstream`` the way a tunnel does.

    mode "tunnel": adds the forwarding headers cloudflared adds.
    mode "bare":   forwards with no forwarding headers (a misconfigured proxy).
    mode "edge":   answers 530 to everything, as Cloudflare does when no tunnel is running.
    """

    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, port: int, upstream: str, mode: str = "tunnel"):
        super().__init__(("127.0.0.1", port), _TunnelProxyHandler)
        self.upstream = upstream.rstrip("/")
        self.mode = mode


class _TunnelProxyHandler(BaseHTTPRequestHandler):
    server: _TunnelProxy  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _forward(self) -> None:
        if self.server.mode == "edge":
            self._send(530, {"Content-Type": "text/html"}, b"<html>error code: 1033</html>")
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        headers = {k: v for k, v in self.headers.items() if k.lower() not in ("connection", "content-length")}
        if self.server.mode == "tunnel":
            headers["X-Forwarded-For"] = "203.0.113.7"
            headers["Cf-Connecting-Ip"] = "203.0.113.7"
            headers["X-Forwarded-Proto"] = "http"
        req = Request(self.server.upstream + self.path, data=body, headers=headers, method=self.command)
        try:
            with _DIRECT.open(req, timeout=5) as resp:
                status, rheaders, raw = resp.status, resp.headers, resp.read()
        except HTTPError as exc:
            status, rheaders, raw = exc.code, exc.headers, exc.read()
        except (URLError, OSError):
            self._send(502, {"Content-Type": "text/plain"}, b"bad gateway")
            return
        keep = {k: v for k, v in rheaders.items()
                if k.lower() not in ("connection", "content-length", "transfer-encoding", "server", "date")}
        self._send(status, keep, raw)

    def _send(self, status: int, headers: Dict[str, str], raw: bytes) -> None:
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = _forward
    do_POST = _forward


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _by_name(results: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    return {r["name"]: r for r in results}


class TestPublicCheck(_ServerCase):
    # The personal install turns local admin on, so the outside check has to prove
    # that a request through the tunnel does not get it.
    local_admin = True

    def setUp(self) -> None:
        super().setUp()
        self.proxies: List[_TunnelProxy] = []

    def tearDown(self) -> None:
        for p in self.proxies:
            p.shutdown()
            p.server_close()
        super().tearDown()

    def start_tunnel(self, port: int = 0, mode: str = "tunnel", upstream: str = "") -> str:
        proxy = _TunnelProxy(port, upstream or self.base, mode)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        self.proxies.append(proxy)
        return f"http://127.0.0.1:{proxy.server_address[1]}"

    def check(self, url: str) -> List[Dict[str, Any]]:
        return public_check.run_checks(url, timeout=5, allow_http=True)

    def test_fails_while_the_tunnel_is_down_and_passes_once_it_is_up(self) -> None:
        port = _free_port()
        url = f"http://127.0.0.1:{port}"
        down = self.check(url)
        self.assertFalse(public_check.passed(down))
        self.assertFalse(_by_name(down)["reachable"]["ok"])
        self.assertIn("Is the tunnel running?", _by_name(down)["reachable"]["detail"])
        self.assertNotIn("oauth metadata", _by_name(down))

        self.start_tunnel(port)
        up = self.check(url)
        self.assertTrue(public_check.passed(up), public_check.format_results(url, up))
        self.assertEqual([r["name"] for r in up],
                         ["address", "dns", "reachable", "oauth metadata", "token required", "mcp sign-in"])
        self.assertIn("All checks passed.", public_check.format_results(url, up))

    def test_cloudflare_without_a_running_tunnel_says_to_start_it(self) -> None:
        url = self.start_tunnel(mode="edge")
        res = _by_name(self.check(url))
        self.assertFalse(res["reachable"]["ok"])
        self.assertIn("HTTP 530", res["reachable"]["detail"])
        self.assertIn("tunnel.sh run", res["reachable"]["detail"])

    def test_a_tunnel_pointing_at_a_stopped_board_says_so(self) -> None:
        url = self.start_tunnel(upstream=f"http://127.0.0.1:{_free_port()}")
        res = _by_name(self.check(url))
        self.assertFalse(res["reachable"]["ok"])
        self.assertIn("could not reach the board (HTTP 502)", res["reachable"]["detail"])

    def test_a_tunnel_pointing_at_another_service_fails(self) -> None:
        other = _TunnelProxy(0, "http://127.0.0.1:1", mode="edge")
        other.RequestHandlerClass = _NotTheBoard
        threading.Thread(target=other.serve_forever, daemon=True).start()
        self.proxies.append(other)
        url = self.start_tunnel(upstream=f"http://127.0.0.1:{other.server_address[1]}")
        res = _by_name(self.check(url))
        self.assertFalse(res["reachable"]["ok"])
        self.assertIn("not as agent-board", res["reachable"]["detail"])

    def test_a_board_that_does_not_know_its_public_address_fails(self) -> None:
        self.srv.public_url = "https://old-name.example.com"
        url = self.start_tunnel()
        res = _by_name(self.check(url))
        self.assertTrue(res["reachable"]["ok"])
        self.assertFalse(res["oauth metadata"]["ok"])
        self.assertIn("https://old-name.example.com", res["oauth metadata"]["detail"])
        self.assertIn(f"AGENT_BOARD_PUBLIC_URL={url}", res["oauth metadata"]["detail"])
        self.assertFalse(res["mcp sign-in"]["ok"])
        self.assertTrue(res["token required"]["ok"])

    def test_setting_the_public_address_fixes_it(self) -> None:
        port = _free_port()
        url = f"http://127.0.0.1:{port}"
        self.srv.public_url = url
        self.start_tunnel(port)
        self.assertTrue(public_check.passed(self.check(url)))

    def test_a_proxy_that_hides_forwarding_would_hand_out_local_admin(self) -> None:
        url = self.start_tunnel(mode="bare")
        res = _by_name(self.check(url))
        self.assertFalse(res["token required"]["ok"])
        self.assertIn("local admin", res["token required"]["detail"])
        self.assertIn("--no-local-admin", res["token required"]["detail"])

    def test_the_same_proxy_is_safe_when_local_admin_is_off(self) -> None:
        self.srv.local_admin = False
        url = self.start_tunnel(mode="bare")
        self.assertTrue(public_check.passed(self.check(url)))

    def test_address_rules(self) -> None:
        cases = {
            "http://board.example.com": "need HTTPS",
            "https://127.0.0.1:8731": "local address",
            "https://localhost": "local address",
            "https://192.168.1.20": "local address",
            "https://board.example.com/mcp": "not a site address",
            "board.example.com": "not a site address",
            "": "not a site address",
        }
        for url, want in cases.items():
            with self.subTest(url=url):
                res = public_check.run_checks(url)
                self.assertEqual(len(res), 1)
                self.assertFalse(res[0]["ok"])
                self.assertIn(want, res[0]["detail"])

    def test_no_dns_record_points_at_setup(self) -> None:
        with mock.patch("board.public_check.socket.getaddrinfo", side_effect=socket.gaierror("Name or service not known")):
            res = public_check.run_checks("https://board.example.com")
        self.assertTrue(res[0]["ok"])
        self.assertFalse(res[1]["ok"])
        self.assertIn("tunnel.sh setup --hostname board.example.com", res[1]["detail"])
        self.assertIn("not checked", public_check.format_results("https://board.example.com", res))

    def _run(self, argv: List[str]) -> subprocess.CompletedProcess:
        env = dict(os.environ, PYTHONPATH=str(REPO_DIR))
        env.pop("AGENT_BOARD_PUBLIC_URL", None)
        return subprocess.run(argv, cwd=str(REPO_DIR), env=env, capture_output=True, text=True, timeout=60)

    def test_the_cli_and_the_script_fail_while_down_and_pass_when_up(self) -> None:
        port = _free_port()
        url = f"http://127.0.0.1:{port}"
        cli = [sys.executable, "-m", "board.cli", "--json", "public-check", url, "--allow-http", "--timeout", "5"]
        script = ["bash", str(TUNNEL_SH), "check", url, "--allow-http"]

        down_cli = self._run(cli)
        self.assertEqual(down_cli.returncode, 1, down_cli.stderr)
        self.assertFalse(json.loads(down_cli.stdout)["passed"])
        down_sh = self._run(script)
        self.assertEqual(down_sh.returncode, 1)
        self.assertIn("FAIL  reachable", down_sh.stdout)

        self.start_tunnel(port)
        up_cli = self._run(cli)
        self.assertEqual(up_cli.returncode, 0, up_cli.stdout + up_cli.stderr)
        self.assertTrue(json.loads(up_cli.stdout)["passed"])
        up_sh = self._run(script)
        self.assertEqual(up_sh.returncode, 0, up_sh.stdout + up_sh.stderr)
        self.assertIn("All checks passed.", up_sh.stdout)

    def test_the_cli_needs_an_address(self) -> None:
        res = self._run([sys.executable, "-m", "board.cli", "public-check"])
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("Give the public address", res.stdout + res.stderr)


class _NotTheBoard(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        raw = b'{"ok": true, "service": "something-else"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


FAKE_CLOUDFLARED = textwrap.dedent('''\
    #!/usr/bin/env python3
    """A stand-in for cloudflared: logs each call and keeps tunnels and DNS in a JSON file."""
    import json, os, sys, uuid
    state_dir = os.environ["FAKE_CF_STATE"]
    path = os.path.join(state_dir, "state.json")
    st = json.load(open(path)) if os.path.exists(path) else {"tunnels": [], "dns": {}}
    args = sys.argv[1:]
    with open(os.path.join(state_dir, "calls.log"), "a") as f:
        f.write(json.dumps(args) + "\\n")
    def save():
        json.dump(st, open(path, "w"))
    def tid_of(name):
        return next((t["id"] for t in st["tunnels"] if t["name"] == name), None)
    if args[:2] == ["tunnel", "login"]:
        d = os.path.join(os.environ["HOME"], ".cloudflared")
        os.makedirs(d, exist_ok=True)
        open(os.path.join(d, "cert.pem"), "w").write("fake cert")
        print("You have successfully logged in.")
    elif args[:2] == ["tunnel", "list"]:
        print(json.dumps([{"id": t["id"], "name": t["name"], "deleted_at": "0001-01-01T00:00:00Z"}
                          for t in st["tunnels"]]))
    elif args[:2] == ["tunnel", "create"]:
        rest = args[2:]
        cred = None
        if "--credentials-file" in rest:
            i = rest.index("--credentials-file")
            cred = rest[i + 1]
            del rest[i:i + 2]
        name = rest[0]
        if tid_of(name):
            sys.exit("failed to create tunnel: tunnel with name already exists")
        tid = str(uuid.uuid4())
        with open(cred, "w") as f:
            json.dump({"AccountTag": "acct", "TunnelSecret": "c2VjcmV0", "TunnelID": tid}, f)
        st["tunnels"].append({"id": tid, "name": name})
        save()
        print(f"Created tunnel {name} with id {tid}")
    elif args[:3] == ["tunnel", "route", "dns"]:
        rest = [a for a in args[3:] if a != "--overwrite-dns"]
        name, host = rest
        tid = tid_of(name)
        cur = st["dns"].get(host)
        if cur and cur != tid and "--overwrite-dns" not in args:
            sys.exit("Failed to add route: code: 1003, reason: An A, AAAA, or CNAME record with that host already exists.")
        st["dns"][host] = tid
        save()
        print(f"Added CNAME {host} which will route to this tunnel")
    elif args[-2:] == ["tunnel", "run"]:
        print("fake tunnel running")
    else:
        sys.exit(f"fake cloudflared: unexpected {args}")
    ''')

FAKE_SYSTEMCTL = textwrap.dedent('''\
    #!/usr/bin/env bash
    echo "$*" >> "$FAKE_CF_STATE/systemctl.log"
    ''')


class TestTunnelSetup(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.home = root / "home"
        self.prefix = root / "stage"
        self.state = root / "cf-state"
        self.bin = root / "bin"
        for d in (self.home, self.prefix, self.state, self.bin):
            d.mkdir()
        for name, text in (("cloudflared", FAKE_CLOUDFLARED), ("systemctl", FAKE_SYSTEMCTL)):
            p = self.bin / name
            p.write_text(text)
            p.chmod(0o755)
        self.is_root = os.geteuid() == 0
        self.conf_dir = (self.prefix / "etc/cloudflared") if self.is_root else (self.home / ".cloudflared")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def env(self, path: Optional[str] = None) -> Dict[str, str]:
        env = dict(os.environ, HOME=str(self.home), FAKE_CF_STATE=str(self.state),
                   PATH=path if path is not None else f"{self.bin}:{os.environ.get('PATH', '')}")
        env.pop("TUNNEL_ORIGIN_CERT", None)
        env.pop("AGENT_BOARD_PUBLIC_URL", None)
        return env

    def tunnel(self, *args: str, path: Optional[str] = None) -> subprocess.CompletedProcess:
        return subprocess.run(["bash", str(TUNNEL_SH), *args, "--prefix", str(self.prefix)],
                              env=self.env(path), capture_output=True, text=True, timeout=60)

    def setup(self, *extra: str) -> subprocess.CompletedProcess:
        return self.tunnel("setup", "--hostname", "Board.Example.com", "--port", "9123", "--no-check", *extra)

    def calls(self) -> List[List[str]]:
        log = self.state / "calls.log"
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    def state_json(self) -> Dict[str, Any]:
        return json.loads((self.state / "state.json").read_text())

    def test_setup_logs_in_creates_routes_and_writes_the_config(self) -> None:
        res = self.setup("--no-start")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        calls = self.calls()
        cred = self.conf_dir / "agent-board.json"
        self.assertEqual(calls[0], ["tunnel", "login"])
        self.assertIn(["tunnel", "create", "--credentials-file", str(cred), "agent-board"], calls)
        self.assertEqual(calls[-1], ["tunnel", "route", "dns", "agent-board", "board.example.com"])

        tid = self.state_json()["tunnels"][0]["id"]
        self.assertEqual(self.state_json()["dns"], {"board.example.com": tid})
        config = self.conf_dir / "agent-board.yml"
        text = config.read_text()
        self.assertIn(f"tunnel: {tid}", text)
        self.assertIn(f"credentials-file: {cred}", text)
        self.assertIn("  - hostname: board.example.com\n    service: http://127.0.0.1:9123\n", text)
        self.assertTrue(text.rstrip().endswith("- service: http_status:404"))
        for p in (config, cred):
            self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600, p)

        unit_dir = (self.prefix / "etc/systemd/system") if self.is_root else (self.home / ".config/systemd/user")
        unit = (unit_dir / "agent-board-tunnel.service").read_text()
        self.assertIn(f"ExecStart={self.bin / 'cloudflared'} --no-autoupdate --config {config} tunnel run", unit)
        self.assertIn("Restart=on-failure", unit)
        self.assertFalse((self.state / "systemctl.log").exists(), "--no-start must not touch systemd")
        self.assertIn("bash scripts/tunnel.sh check https://board.example.com", res.stdout)

    def test_running_setup_again_reuses_the_login_and_the_tunnel(self) -> None:
        self.assertEqual(self.setup("--no-start").returncode, 0)
        first = self.state_json()
        res = self.setup("--no-start")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        again = self.calls()[len(self.calls()) // 2:]
        self.assertNotIn(["tunnel", "login"], again)
        self.assertFalse(any(c[:2] == ["tunnel", "create"] for c in again))
        self.assertEqual(self.state_json(), first)
        self.assertIn("Already logged in", res.stdout)
        self.assertIn("exists", res.stdout)

    def test_a_dns_record_in_the_way_needs_overwrite_dns(self) -> None:
        (self.state / "state.json").write_text(json.dumps({"tunnels": [], "dns": {"board.example.com": "someone-else"}}))
        res = self.setup("--no-start")
        self.assertEqual(res.returncode, 1)
        self.assertIn("run again with --overwrite-dns", res.stderr)
        self.assertEqual(self.state_json()["dns"]["board.example.com"], "someone-else")

        res = self.setup("--no-start", "--overwrite-dns")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn(["tunnel", "route", "dns", "--overwrite-dns", "agent-board", "board.example.com"], self.calls())
        self.assertEqual(self.state_json()["dns"]["board.example.com"], self.state_json()["tunnels"][0]["id"])

    def test_a_tunnel_of_that_name_without_its_credentials_stops_setup(self) -> None:
        (self.state / "state.json").write_text(json.dumps({"tunnels": [{"id": "abc", "name": "agent-board"}], "dns": {}}))
        res = self.setup("--no-start")
        self.assertEqual(res.returncode, 1)
        self.assertIn("credentials are not at", res.stderr)
        self.assertIn("cloudflared tunnel delete agent-board", res.stderr)
        self.assertFalse(any(c[:3] == ["tunnel", "route", "dns"] for c in self.calls()))

    def test_the_board_learns_its_public_address(self) -> None:
        unit_dir = self.home / ".config/systemd/user"
        unit_dir.mkdir(parents=True)
        user_unit = unit_dir / "agent-board.service"
        user_unit.write_text('[Service]\nEnvironment="AGENT_BOARD_PUBLIC_URL="\nEnvironment="AGENT_BOARD_LOCAL_ADMIN=1"\n')
        res = self.setup("--no-start", "--no-service")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn('Environment="AGENT_BOARD_PUBLIC_URL=https://board.example.com"\n', user_unit.read_text())
        self.assertIn('Environment="AGENT_BOARD_LOCAL_ADMIN=1"', user_unit.read_text())
        self.assertIn("Restart the board", res.stdout)

    @unittest.skipUnless(os.geteuid() == 0, "the desk profile's env file is only updated as root")
    def test_the_desk_board_learns_its_public_address(self) -> None:
        env_file = self.prefix / "etc/agent-board/desk.env"
        env_file.parent.mkdir(parents=True)
        env_file.write_text("AGENT_BOARD_PORT=8731\nAGENT_BOARD_PUBLIC_URL=\n")
        res = self.setup("--no-start", "--no-service")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertEqual(env_file.read_text(), "AGENT_BOARD_PORT=8731\nAGENT_BOARD_PUBLIC_URL=https://board.example.com\n")

    def test_without_a_board_service_it_says_how_to_set_the_address(self) -> None:
        res = self.setup("--no-start", "--no-service")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("--public-url https://board.example.com", res.stdout)

    def test_run_uses_the_written_config(self) -> None:
        missing = self.tunnel("run")
        self.assertEqual(missing.returncode, 2)
        self.assertIn("No tunnel config", missing.stderr)
        self.assertEqual(self.setup("--no-start", "--no-service").returncode, 0)
        res = self.tunnel("run")
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(self.calls()[-1], ["--no-autoupdate", "--config", str(self.conf_dir / "agent-board.yml"), "tunnel", "run"])

    def test_bad_input_is_refused_before_anything_runs(self) -> None:
        for args, want in (
            (["setup", "--no-check"], "Give the public hostname"),
            (["setup", "--hostname", "https://board.example.com"], "Give the public hostname"),
            (["setup", "--hostname", "board"], "Give the public hostname"),
            (["setup", "--hostname", "board.example.com", "--port", "99999"], "Invalid --port"),
            (["setup", "--hostname", "board.example.com", "--name", "../x"], "Invalid --name"),
            (["setup", "--bogus"], "Unknown argument"),
            (["launch"], "Unknown command"),
        ):
            with self.subTest(args=args):
                res = self.tunnel(*args)
                self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
                self.assertIn(want, res.stderr)
        self.assertEqual(self.calls(), [])

    @unittest.skipIf(shutil.which("cloudflared"), "a real cloudflared is installed here")
    def test_without_cloudflared_it_says_how_to_install_it(self) -> None:
        res = self.tunnel("setup", "--hostname", "board.example.com", path=os.environ.get("PATH", ""))
        self.assertEqual(res.returncode, 2)
        self.assertIn("cloudflared is not installed", res.stderr)
        self.assertIn("brew install cloudflared", res.stderr)


if __name__ == "__main__":
    unittest.main()
