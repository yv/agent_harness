"""`curl` in a sandbox with a loopback of its own, and the servers on this machine."""

import contextlib
import http.server
import os
import re
import socket
import subprocess
import tempfile
import threading
import time
from pathlib import Path

import pytest

from agent_harness.permissions import Decision, default_policy, local_ports
from agent_harness.runtime.local import curl_takes_socket, fits, local_route
from agent_harness.runtime.permissions import PermissionMiddleware
from agent_harness.runtime.sandbox import (
    SandboxedShellBackend,
    ShellAccess,
    available_sandbox,
    make_sandbox,
    shell_access,
)

PATH = os.environ["PATH"]
new_curl = pytest.mark.skipif(
    not curl_takes_socket(PATH, "/nonexistent"), reason="curl cannot use a socket"
)
own_loopback = pytest.mark.skipif(
    not getattr(available_sandbox(), "own_loopback", False), reason="needs bwrap"
)


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self._answer(f"got {self.path}")

    def do_POST(self):
        self._answer(f"sent {self.rfile.read(int(self.headers['Content-Length'])).decode()}")

    def _answer(self, text):
        self.send_response(200)
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        self.wfile.write(text.encode())

    def log_message(self, *args):
        pass


@pytest.fixture
def port():
    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        yield server.server_port
        server.shutdown()


@pytest.fixture
def parent():
    # Shorter than `tmp_path`, which is too long for a socket.
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        yield directory


def free_port():
    with socket.create_server(("127.0.0.1", 0)) as server:
        return server.getsockname()[1]


def ask(route, command, **variables):
    return subprocess.run(
        ["/bin/sh", "-c", route.settings + command],
        env={"PATH": PATH, **variables},
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )


@new_curl
def test_curl_reaches_the_named_ports_of_this_machine_and_nothing_else(parent, port):
    other = free_port()
    with local_route(parent, frozenset({port, other})) as route:
        for host in ("localhost", "127.0.0.1"):
            assert ask(route, f"curl -sS http://{host}:{port}/a").stdout == "got /a"
        assert ask(route, f"curl -sS -d a=b http://localhost:{port}/").stdout == "sent a=b"
        assert not route.silent
        assert ask(route, f"curl -sS http://localhost:{other}/").returncode == 97
        assert route.silent == {other}
        # The user's own proxy, or an exception from it, does not lead past this one.
        elsewhere = dict.fromkeys(("http_proxy", "all_proxy"), "http://127.0.0.1:1")
        variables = {**elsewhere, "NO_PROXY": "*", "no_proxy": "localhost"}
        done = ask(route, f"curl -sS http://localhost:{port}/b", **variables)
        assert done.stdout == "got /b", done.stderr
    with local_route(parent, frozenset({other})) as route:
        for address in (f"localhost:{port}", f"example.com:{other}", f"127.0.0.2:{other}"):
            assert ask(route, f"curl -sS http://{address}/").returncode == 97
        assert not route.silent
    assert os.listdir(parent) == []


def test_what_is_no_socks_request_ends_the_connection(parent, port):
    with local_route(parent, frozenset({port})) as route:
        for data in (b"GET / HTTP/1.1\r\n\r\n", b"\x05\x01\x02", b"\x05", b""):
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(5)
                client.connect(route.socket)
                client.sendall(data)
                client.shutdown(socket.SHUT_WR)
                with contextlib.suppress(ConnectionResetError):
                    assert client.recv(10) == b""


@pytest.mark.parametrize(
    ("text", "takes"),
    [
        ("curl 8.18.0 (x)\nFeatures: SSL UnixSockets", True),
        ("curl 7.84.0 (x)\nFeatures: UnixSockets", True),
        ("curl 7.81.0 (x)\nFeatures: UnixSockets", False),
        ("curl 8.18.0 (x)\nFeatures: SSL", False),
        ("something else", False),
    ],
)
def test_the_version_of_curl_decides(text, takes):
    with tempfile.TemporaryDirectory(dir="/var/tmp") as directory:
        program = Path(directory, "curl")
        program.write_text(f"#!/bin/sh\ntouch {directory}/ran\necho '{text}'\n")
        program.chmod(0o755)
        path = f"{directory}:/usr/bin:/bin"
        # One that the agent can write is not started.
        assert not curl_takes_socket(path, directory)
        assert not Path(directory, "ran").exists()
        assert curl_takes_socket(path, "/nonexistent") == takes
    assert not curl_takes_socket("/nonexistent", "/nonexistent")


def test_a_directory_that_is_too_long_for_a_socket():
    assert fits("/tmp/harness-abcdefgh/prepared")
    assert not fits("/tmp/" + "d" * 90)
    assert not fits("/tmp/a b")


@pytest.mark.parametrize(
    ("command", "ports"),
    [
        ("curl -s http://localhost:3000/ | head", {3000}),
        ("curl localhost; curl -k https://127.0.0.1/", {80, 443}),
        ("curl -s 'http://[::1]:5/a' http://localhost:6/", {5, 6}),
        ("curl -d a=b localhost:7/ | python3 -c 'import sys; print(sys.stdin.read())'", {7}),
        ("for i in 1 2; do curl -s localhost:3000/$i; done", {3000}),
        ("curl https://example.com:3000/", set()),
        # It may mean the server that the line starts.
        ("npm run dev & curl localhost:3000/", set()),
        ("ls", set()),
    ],
)
def test_the_ports_that_a_line_names(command, ports):
    gate = default_policy().orchestrator_gate("accept_edits", "/ws", contained=True)
    assert local_ports(gate.classify(command)) == ports


def run(workspace, command, *, expected_decision=Decision.ALLOW, **options):
    """Run a command as a session in `accept_edits` does, with what the policy decides."""
    sandbox = make_sandbox(workspace)
    gate = default_policy().orchestrator_gate(
        "accept_edits", workspace, contained=True, unsandboxed=sandbox.unsandboxed
    )
    verdict = gate.check(command)
    assert verdict.decision == expected_decision, verdict.reason
    access = PermissionMiddleware(gate, asked=True)._access(verdict)
    shell = SandboxedShellBackend(root_dir=workspace, sandbox=sandbox, inherit_env=True, **options)
    with shell_access(access):
        return access, shell.execute(command), sandbox


@new_curl
@own_loopback
def test_a_read_of_a_server_stays_in_the_sandbox(tmp_path, port):
    access, done, sandbox = run(tmp_path, f"curl -sS http://localhost:{port}/a | cat")
    assert not access.outside and done.output.strip() == "got /a"
    access, done, _ = run(
        tmp_path,
        f"curl -sS -d a=b localhost:{port}/ | python3 -c 'import sys; print(sys.stdin.read())'",
    )
    assert not access.outside and done.output.strip() == "sent a=b"
    assert os.listdir(sandbox.limits.prepared) == []
    # Nothing else gets out: not without the proxy, and not to a port that the line does not name.
    shell = SandboxedShellBackend(root_dir=tmp_path, sandbox=sandbox, inherit_env=True)
    with shell_access(ShellAccess(ports=frozenset({port}))):
        assert "got" not in shell.execute(f"curl -sS --noproxy '*' localhost:{port}/").output
        assert "got" in shell.execute(f"curl -sS localhost:{port}/").output
        assert shell.execute("curl -sS -m 5 http://1.1.1.1/").exit_code == 97
    with shell_access(ShellAccess(ports=frozenset({1}))):
        assert "got" not in shell.execute(f"curl -sS localhost:{port}/").output


@new_curl
@own_loopback
def test_the_agent_is_told_that_no_server_answers(tmp_path):
    port = free_port()
    _, done, _ = run(tmp_path, f"curl -s http://localhost:{port}/ || echo down")
    assert "down" in done.output
    assert f"No server on this machine answered on port {port}." in done.output


@new_curl
@own_loopback
def test_a_server_that_the_line_starts_is_the_one_it_asks(tmp_path):
    port = free_port()
    (tmp_path / "serve.py").write_text(
        f"import http.server as h\nh.test(h.SimpleHTTPRequestHandler, port={port}, bind='127.0.0.1')\n"
    )
    (tmp_path / "mine").write_text("mine")
    command = f"(python3 serve.py >/dev/null 2>&1 &) ; sleep 2; curl -sS localhost:{port}/mine"
    started = time.monotonic()
    access, done, _ = run(tmp_path, command)
    assert not access.outside and done.output.strip() == "mine"
    assert time.monotonic() - started < 15


@own_loopback
def test_with_an_old_curl_it_asks_to_run_outside(tmp_path, port, monkeypatch):
    monkeypatch.setattr("agent_harness.runtime.sandbox.curl_takes_socket", lambda *_: False)
    access, done, sandbox = run(
        tmp_path, f"curl -sS http://localhost:{port}/a", expected_decision=Decision.ASK
    )
    assert "curl localhost" in sandbox.unsandboxed
    assert access.outside and re.search("got /a", done.output)
