"""The way for `curl` from inside `bwrap` to the servers on this machine.

There a command has a loopback of its own, so `localhost` is not the machine's. `curl` can ask a SOCKS
proxy behind a Unix socket (from 7.84 on): `ALL_PROXY=socks5h://localhost/path/to/socket`. That socket
is only in the sandbox of the one command, and the proxy only connects to this machine, on the ports
that the command line names. It passes the bytes on without looking at them.
Design: proposals/shell_permissions_concept.md, phase 11.
"""

from __future__ import annotations

import contextlib
import os
import re
import shutil
import socket
import socketserver
import subprocess
import tempfile
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache

from agent_harness.runtime.forwarder import pump

_NAME = "local.sock"
# The longest path that a socket can have on Linux; macOS has a few bytes less.
_LONGEST = 103 if os.uname().sysname == "Darwin" else 107
_FIRST_VERSION = (7, 84)
_HOSTS = {"localhost": ("::1", "127.0.0.1"), "127.0.0.1": ("127.0.0.1",), "::1": ("::1",)}
_HANDSHAKE_SECONDS = 10
# Any of them would send `curl` elsewhere, or past the proxy.
_VARIABLES = "all_proxy http_proxy https_proxy HTTPS_PROXY no_proxy NO_PROXY"

# Answers of a SOCKS proxy.
_GRANTED, _NOT_ALLOWED, _REFUSED = 0, 2, 5


@dataclass
class LocalRoute:
    """The way of one command to servers on this machine."""

    socket: str
    ports: frozenset[int]
    # Ports on which no server answered.
    silent: set[int] = field(default_factory=set)

    @property
    def settings(self) -> str:
        """Shell text to put before the command."""
        return f"unset {_VARIABLES}\nexport ALL_PROXY='socks5h://localhost{self.socket}'\n"


def fits(directory: str) -> bool:
    """Whether a socket in a new directory below this one can be named, also in an address."""
    longest = len(f"{directory}/tmp12345678/{_NAME}")
    return longest <= _LONGEST and re.fullmatch(r"[\w./-]+", directory, re.ASCII) is not None


@lru_cache
def curl_takes_socket(path: str, workspace: str) -> bool:
    """Whether the `curl` on this `PATH` can use a proxy behind a Unix socket. One from where the
    agent writes is not started to find out."""
    program = shutil.which("curl", path=path)
    if program is None or not os.path.isabs(program):
        return False
    places = (program, os.path.realpath(program))
    closed = tuple(f"{os.path.realpath(p)}/" for p in (workspace, "/tmp"))
    if any(p.startswith((*closed, "/tmp/")) for p in places):
        return False
    try:
        # `-q`: without the user's settings.
        done = subprocess.run(
            [program, "-q", "--version"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
        return False
    version = re.match(r"curl (\d+)\.(\d+)", done.stdout)
    if done.returncode or version is None or "UnixSockets" not in done.stdout:
        return False
    return (int(version[1]), int(version[2])) >= _FIRST_VERSION


@contextmanager
def local_route(parent: str, ports: frozenset[int], directory: str = "") -> Iterator[LocalRoute]:
    """Listen for one command: in `directory`, or in a new one below `parent`."""
    own = "" if directory else tempfile.mkdtemp(dir=parent)
    try:
        route = LocalRoute(f"{directory or own}/{_NAME}", ports)
        with _Server(route.socket, _Handler) as server:
            server.route = route
            # The end of the command waits for one round of this.
            thread = threading.Thread(target=server.serve_forever, args=(0.005,), daemon=True)
            thread.start()
            try:
                yield route
            finally:
                server.shutdown()
    finally:
        if own:
            shutil.rmtree(own, ignore_errors=True)


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    block_on_close = False
    route: LocalRoute

    def handle_error(self, request, client_address) -> None:
        pass  # a connection that ended early, about which `curl` says what there is to say


class _Handler(socketserver.BaseRequestHandler):
    request: socket.socket
    server: _Server

    def handle(self) -> None:
        self.request.settimeout(_HANDSHAKE_SECONDS)
        version, methods = self._read(2)
        if version != 5 or 0 not in self._read(methods):
            return
        self.request.sendall(b"\x05\x00")
        host, port = self._target()
        if host not in _HOSTS or port not in self.server.route.ports:
            self._answer(_NOT_ALLOWED)
            return
        target = _connect(host, port)
        if target is None:
            self.server.route.silent.add(port)
            self._answer(_REFUSED)
            return
        with target:
            self._answer(_GRANTED)
            self.request.settimeout(None)
            back = threading.Thread(target=pump, args=(target, self.request), daemon=True)
            back.start()
            pump(self.request, target)
            back.join()

    def _target(self) -> tuple[str, int]:
        """Host and port of a request to connect; an empty host for any other one."""
        _, command, _, kind = self._read(4)
        if kind == 1:
            host = socket.inet_ntop(socket.AF_INET, self._read(4))
        elif kind == 4:
            host = socket.inet_ntop(socket.AF_INET6, self._read(16))
        elif kind == 3:
            host = self._read(self._read(1)[0]).decode("ascii", "replace").lower()
        else:
            return "", 0
        port = int.from_bytes(self._read(2), "big")
        return (host if command == 1 else ""), port

    def _answer(self, code: int) -> None:
        self.request.sendall(bytes([5, code, 0, 1]) + bytes(6))

    def _read(self, count: int) -> bytes:
        data = b""
        while len(data) < count:
            more = self.request.recv(count - len(data))
            if not more:
                raise EOFError
            data += more
        return data


def _connect(host: str, port: int) -> socket.socket | None:
    for address in _HOSTS[host]:
        with contextlib.suppress(OSError):
            made = socket.create_connection((address, port), timeout=_HANDSHAKE_SECONDS)
            made.settimeout(None)
            return made
    return None
