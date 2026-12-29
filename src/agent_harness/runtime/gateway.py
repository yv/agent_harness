"""A route to package registries for commands in the sandbox, which never see a login.

A proxy on this machine, outside the sandbox. A command reaches it and nothing else. It opens
the TLS connection, refuses hosts and methods that are not listed, removes what the client sent as a
login and adds the one that belongs to the host. A redirect goes back to the client, so a login
does not follow it. Each command has a `Route` with a password or a socket of its own, which ends
with it.
Design: proposals/registry_logins_concept.md.
"""

from __future__ import annotations

import base64
import http.client
import logging
import os
import re
import secrets
import socket
import socketserver
import ssl
import tempfile
import threading
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit
from urllib.request import getproxies_environment, proxy_bypass_environment

import certifi
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

from agent_harness.permissions.registries import Login, Reach
from agent_harness.permissions.scope import NetworkHostRule, match_host

logger = logging.getLogger(__name__)

TIMEOUT = 60
# For a command with a loopback of its own (`bwrap`): the socket in its directory, and the port at
# which `forwarder` listens. Not one that systems give to a program that asks for any.
SOCKET = "gateway.sock"
FORWARDED_PORT = 61234
_CHUNK = 64 * 1024
_MAX_DRAINED = 16 * 1024 * 1024
_LOCAL = {"localhost", "127.0.0.1", "[::1]", "::1"}
# They belong to one connection, or name an identity. `Host` is set to the host of the tunnel, so
# that no other site behind the same address is reached.
_NOT_SENT = {
    "host",
    "authorization",
    "cookie",
    "npm-otp",
    "connection",
    "keep-alive",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
    "expect",
}
_NOT_RETURNED = {
    "connection",
    "keep-alive",
    "transfer-encoding",
    "trailer",
    "upgrade",
    "set-cookie",
}


@dataclass
class Route:
    """What one command may reach, and what it was refused."""

    # Registries, and hosts that only serve downloads and never get a login.
    registries: frozenset[str]
    downloads: frozenset[str] = frozenset()
    logins: tuple[Login, ...] = ()
    # Logins that wait for the user, by host.
    pending: Mapping[str, Reach] = field(default_factory=dict)
    # Patterns for the paths to which a POST only asks something.
    posts: tuple[re.Pattern[str], ...] = ()
    # Hosts explicitly forbidden by scope (`network.deny_hosts`).
    blocked_hosts: tuple[str, ...] = ()
    password: str = field(default_factory=lambda: secrets.token_urlsafe(24), repr=False)
    refused: set[Reach] = field(default_factory=set)
    # Requests that are never let through, for the agent.
    denied: set[str] = field(default_factory=set)
    # `(method, host, status)` of every request.
    requests: list[tuple[str, str, int]] = field(default_factory=list)
    # General HTTPS destinations explicitly granted to a container session.
    general: frozenset[str] = frozenset()
    container: bool = False
    rules: Mapping[str, NetworkHostRule] = field(default_factory=dict)

    def login(self, host: str, path: str) -> Login | None:
        if host not in self.registries:
            return None
        found = [
            entry
            for entry in self.logins
            if entry.host == host and (path + "/").startswith(entry.path.rstrip("/") + "/")
        ]
        # The most exact one, and among equals one that is meant for the registry.
        return max(found, key=lambda e: (len(e.path), not e.general), default=None)

    def host_problem(self, host: str) -> str | None:
        if self.blocked_hosts and match_host(host, self.blocked_hosts):
            if not self.container:
                self.denied.add(f"{host} (forbidden by scope)")
            return f"{host} is forbidden by network.deny_hosts"
        if not self.allows_host(host):
            if not self.container:
                self.refused.add(self.pending.get(host, Reach(host)))
            return f"{host} is not a host that this command may reach"
        return None

    def problem(self, method: str, host: str, path: str) -> str | None:
        """Why a request is not sent, if so."""
        if forbidden := self.host_problem(host):
            return forbidden
        if self.container and (not path.startswith("/") or path.startswith("//")):
            return "the request target must be an origin path"
        raw_path = path.split("?", 1)[0]
        plain = unquote(unquote(raw_path)).replace("\\", "/")
        if ".." in plain.split("/"):
            return "a path with `..`"
        rule = self.rules.get(host)
        if rule is not None:
            ambiguous = rule.paths is not None and (
                re.search(r"%(?:2f|5c|25)|\\", raw_path, re.IGNORECASE)
                or re.search(r"[;\x00-\x1f\x7f]", plain)
                or "." in plain.split("/")
                or "//" in plain
            )
            if ambiguous or not rule.permits(method, plain):
                return f"{method} to this path is forbidden by network.rules"
        if (
            host in self.general
            or method in ("GET", "HEAD")
            or (method == "POST" and any(p.search(plain) for p in self.posts))
        ):
            return None
        if not self.container:
            self.denied.add(f"{method} to {host}")
        return f"{method} is not allowed: this route only reads"

    def allows_host(self, host: str) -> bool:
        return host in self.registries or host in self.downloads or host in self.general


class _Authority:
    """Certificates for the hosts, by an authority that only lives in this process."""

    def __init__(self) -> None:
        self._key = ec.generate_private_key(ec.SECP256R1())
        self._leaf = ec.generate_private_key(ec.SECP256R1())
        self._name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Agent Harness gateway")])
        self._contexts: dict[str, ssl.SSLContext] = {}
        self._lock = threading.Lock()
        usage = x509.KeyUsage(False, False, False, False, False, True, True, False, False)
        builder = self._builder(self._name, self._key).add_extension(usage, critical=True)
        self.certificate = self._sign(
            builder.add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        )

    def _builder(self, name: x509.Name, key: ec.EllipticCurvePrivateKey):
        now = datetime.now(UTC)
        issuer = x509.AuthorityKeyIdentifier.from_issuer_public_key(self._key.public_key())
        return (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(self._name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=90))
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
            .add_extension(issuer, False)
        )

    def _sign(self, builder) -> bytes:
        signed = builder.sign(self._key, hashes.SHA256())
        return signed.public_bytes(serialization.Encoding.PEM)

    def context(self, host: str) -> ssl.SSLContext:
        with self._lock:
            if host not in self._contexts:
                name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host[:64])])
                usage = x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH])
                certificate = self._sign(
                    self._builder(name, self._leaf)
                    .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), False)
                    .add_extension(x509.BasicConstraints(ca=False, path_length=None), True)
                    .add_extension(usage, False)
                )
                key = self._leaf.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                context.set_alpn_protocols(["http/1.1"])
                # `ssl` only loads a key from a file.
                with tempfile.NamedTemporaryFile() as file:
                    file.write(key + certificate)
                    file.flush()
                    context.load_cert_chain(file.name)
                self._contexts[host] = context
            return self._contexts[host]


def _split(address: str) -> tuple[str, int]:
    host, _, port = address.rpartition(":")
    return (host, int(port)) if host and port.isdigit() else (address, 443)


class Gateway:
    """The proxy of one session. It starts with the first route."""

    def __init__(
        self,
        env: Mapping[str, str] | None = None,
        *,
        dial: Callable[[str, int], tuple[str, int]] = lambda host, port: (host, port),
        authorities: tuple[str, ...] = (),
    ) -> None:
        """`env` is the user's, for a proxy and the certificates of a company. `authorities` are
        more files with certificates to trust, and `dial` says where a host is (for tests)."""
        self._env = dict(env or {})
        self._dial = dial
        self._routes: dict[str, Route] = {}
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._authority: _Authority | None = None
        self._trust = ssl.create_default_context(cafile=certifi.where())
        named = (self._env.get(n) for n in ("SSL_CERT_FILE", "NODE_EXTRA_CA_CERTS"))
        for file in (*filter(None, named), *authorities):
            try:
                self._trust.load_verify_locations(file)
            except (OSError, ssl.SSLError) as error:
                logger.warning("cannot read the certificates in %s: %s", file, error)

    def trust(self, file: str) -> None:
        self._trust.load_verify_locations(file)

    @property
    def certificate(self) -> bytes:
        self._start()
        assert self._authority is not None
        return self._authority.certificate

    @contextmanager
    def open(self, route: Route, directory: str = "") -> Iterator[str]:
        """The address of the proxy for a command, as long as it runs. With `directory` the command
        has a loopback of its own: the gateway also listens on a Unix socket in there, for the
        forwarder that the command has at this address. Whoever connects there is this command,
        so the address has no password, which the npm of Debian and Ubuntu would leave out."""
        self._start()
        assert self._server is not None
        address = f"harness:{route.password}@127.0.0.1:{self._server.server_port}"
        if directory:
            address = f"127.0.0.1:{FORWARDED_PORT}"
        with self._lock:
            self._routes[route.password] = route
        try:
            with self._listen(directory, route) if directory else nullcontext():
                yield f"http://{address}"
        finally:
            with self._lock:
                self._routes.pop(route.password, None)

    @contextmanager
    def _listen(self, directory: str, route: Route) -> Iterator[None]:
        # The path of a socket can only have 107 bytes, and that of the directory may be longer.
        opened = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        try:
            handler = type("Handler", (_Handler,), {"gateway": self, "only": route})
            server = _SocketServer(f"/proc/self/fd/{opened}/{SOCKET}", handler)
        finally:
            os.close(opened)
        thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            server.server_close()

    @contextmanager
    def open_socket(self, route: Route, path: str) -> Iterator[None]:
        """Serve a route on a private host socket for the container relay."""
        self._start()
        handler = type("Handler", (_Handler,), {"gateway": self, "only": route})
        with _SocketServer(path, handler) as server:
            with self._lock:
                self._routes[route.password] = route
            thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            try:
                yield
            finally:
                with self._lock:
                    self._routes.pop(route.password, None)
                server.shutdown()

    def close(self) -> None:
        with self._lock:
            server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()

    def _start(self) -> None:
        with self._lock:
            if self._server is not None:
                return
            self._authority = self._authority or _Authority()
            handler = type("Handler", (_Handler,), {"gateway": self})
            self._server = _Server(("127.0.0.1", 0), handler)
            threading.Thread(
                target=self._server.serve_forever, name="registry-gateway", daemon=True
            ).start()

    def route(self, header: str | None) -> Route | None:
        scheme, _, value = (header or "").partition(" ")
        if scheme.lower() != "basic":
            return None
        try:
            password = base64.b64decode(value).decode().partition(":")[2]
        except ValueError:
            return None
        with self._lock:
            return self._routes.get(password)

    def is_open(self, route: Route) -> bool:
        with self._lock:
            return route.password in self._routes

    def context(self, host: str) -> ssl.SSLContext:
        assert self._authority is not None
        return self._authority.context(host)

    def connect(self, address: str, *, tls: bool) -> http.client.HTTPConnection:
        """A connection to the host itself, through the user's proxy if there is one."""
        host, port = _split(address)
        proxies = getproxies_environment_of(self._env)
        proxy = proxies.get("https" if tls else "http")
        if proxy and not proxy_bypass_environment(f"{host}:{port}", proxies) and tls:
            via = urlsplit(proxy if "://" in proxy else f"http://{proxy}")
            made = http.client.HTTPSConnection(
                via.hostname or "", via.port or 80, timeout=TIMEOUT, context=self._trust
            )
            headers = {}
            if via.username:
                login = f"{unquote(via.username)}:{unquote(via.password or '')}"
                encoded = base64.b64encode(login.encode()).decode()
                headers["Proxy-Authorization"] = f"Basic {encoded}"
            made.set_tunnel(host, port, headers)
            return made
        where = self._dial(host, port)
        if not tls:
            return http.client.HTTPConnection(*where, timeout=TIMEOUT)
        made = http.client.HTTPSConnection(host, port, timeout=TIMEOUT, context=self._trust)
        made._create_connection = lambda _, *args, **kw: socket.create_connection(
            where, *args, **kw
        )  # type: ignore[attr-defined]
        return made


def getproxies_environment_of(env: Mapping[str, str]) -> dict[str, str]:
    """`getproxies_environment` for another environment than that of this process."""
    if env == dict(os.environ):
        return getproxies_environment()
    found = {}
    for name in ("https", "http", "no"):
        value = env.get(f"{name}_proxy") or env.get(f"{name.upper()}_PROXY")
        if value:
            found[name] = value
    return found


class _Quiet:
    daemon_threads = True
    # The connections of a parallel install arrive together.
    request_queue_size = 128

    def handle_error(self, request, client_address) -> None:
        # A client that went away. The text could name a request, so only its kind is logged.
        logger.debug("a connection to the gateway ended early")


class _Server(_Quiet, ThreadingHTTPServer):
    pass


class _SocketServer(_Quiet, socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    pass


class _Handler(BaseHTTPRequestHandler):
    gateway: Gateway
    protocol_version = "HTTP/1.1"
    timeout = TIMEOUT * 5
    # The route of every connection, if the socket is that of one command.
    only: Route | None = None
    route: Route | None = None
    # Inside a tunnel: its host, and the connection to it.
    host: str = ""
    upstream: http.client.HTTPConnection | None = None

    def log_message(self, format, *args) -> None:
        """Nothing: a request can hold what is secret."""

    def _drain(self) -> None:
        """Read what the client still sends. Closing before that resets the connection, and the
        client would not see the answer."""
        length = self.headers.get("Content-Length") or "0"
        left = min(int(length), _MAX_DRAINED) if length.isdigit() else 0
        while left > 0 and (data := self.rfile.read(min(left, _CHUNK))):
            left -= len(data)

    def _answer(self, status: int, text: str, **headers: str) -> None:
        body = f"{text}\n".encode()
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    def _find_route(self) -> Route | None:
        route = self.only or self.gateway.route(self.headers.get("Proxy-Authorization"))
        if route is None or not self.gateway.is_open(route):
            self._answer(
                407, "no route for this program", Proxy_Authenticate='Basic realm="harness"'
            )
        return route

    def do_CONNECT(self) -> None:
        if self.host:
            self._answer(400, "a tunnel in a tunnel")
            return
        route = self._find_route()
        if route is None:
            return
        host = self.path.lower().removesuffix(":443")
        if problem := route.host_problem(host):
            self._answer(403, problem)
            return
        self.send_response(200)
        self.end_headers()
        context = self.gateway.context(_split(host)[0])
        self.connection = context.wrap_socket(self.connection, server_side=True)
        self.rfile = self.connection.makefile("rb", -1)
        self.wfile = _Writer(self.connection)
        self.route, self.host = route, host
        self.close_connection = False

    def finish(self) -> None:
        if self.upstream is not None:
            self.upstream.close()
        super().finish()
        if self.host:
            self.connection.close()

    def _forward(self) -> None:
        if self.host:
            route, host, path, tls = self.route, self.host, self.path, True
            assert route is not None
            if not self.gateway.is_open(route):
                self._answer(403, "the command of this route has ended")
                return
        else:
            route = self._find_route()
            if route is None:
                return
            split = urlsplit(self.path)
            path = (split.path or "/") + (f"?{split.query}" if split.query else "")
            host, tls = f"{(split.hostname or '').lower()}:{split.port or 80}", False
            if split.scheme != "http" or split.hostname not in _LOCAL:
                self._answer(403, "only https, except on this machine")
                return
        if problem := route.problem(self.command, host, path):
            self._drain()
            self._answer(403, problem)
            return
        if self.headers.get("Transfer-Encoding"):
            self._answer(411, "a body without a length")
            return
        length = int(given) if (given := self.headers.get("Content-Length") or "0").isdigit() else 0
        if route.container and length > _MAX_DRAINED:
            self._answer(413, "the request body is too large for the egress broker")
            return
        body = self.rfile.read(length) if length else None
        named = {n.strip().lower() for n in (self.headers.get("Connection") or "").split(",")}
        headers = {
            name: value
            for name, value in self.headers.items()
            if name.lower() not in _NOT_SENT | named and not name.lower().startswith("proxy-")
        }
        if route.container:
            for name in tuple(headers):
                if name.lower() in {"x-http-method", "x-http-method-override", "x-method-override"}:
                    del headers[name]
        login = route.login(host, path)
        if login is not None:
            headers["Authorization"] = login.header
        try:
            retry = not route.container or self.command in ("GET", "HEAD")
            response = self._send(host, tls, path, body, headers, retry=retry)
        except (OSError, http.client.HTTPException) as error:
            if not route.container:
                route.requests.append((self.command, host, 502))
            self._answer(502, f"{host} cannot be reached: {type(error).__name__}: {error}")
            return
        if not route.container:
            route.requests.append((self.command, host, response.status))
        if login is None and response.status in (401, 403, 404) and host in route.pending:
            route.refused.add(route.pending[host])
        if route.container and response.status in (301, 302, 303, 307, 308):
            try:
                location = urlsplit(response.getheader("Location") or "")
                target = location.netloc.lower().removesuffix(":443")
            except ValueError:
                target = "@invalid"
                location = urlsplit("")
            if (location.scheme and location.scheme != "https") or (
                target
                and (not route.allows_host(target) or match_host(target, route.blocked_hosts))
            ):
                assert self.upstream is not None
                self.upstream.close()
                self.upstream = None
                self._answer(403, "the redirect target is forbidden by the egress policy")
                return
        self._return(response)

    def _send(self, host, tls, path, body, headers, *, retry=True) -> http.client.HTTPResponse:
        for fresh in (self.upstream is None or not retry, True):
            if self.upstream is None:
                self.upstream = self.gateway.connect(host, tls=tls)
            try:
                self.upstream.request(self.command, path, body, headers)
                return self.upstream.getresponse()
            except (OSError, http.client.HTTPException):
                self.upstream.close()
                self.upstream = None
                if fresh:
                    raise
        raise AssertionError("not reached")

    def _return(self, response: http.client.HTTPResponse) -> None:
        self.send_response(response.status, response.reason)
        for name, value in response.getheaders():
            if name.lower() not in _NOT_RETURNED:
                self.send_header(name, value)
        bodiless = self.command == "HEAD" or response.status in (204, 304)
        chunked = not bodiless and response.getheader("Content-Length") is None
        if chunked:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        if bodiless:
            response.read()
            return
        # Not all at once: a wheel can have gigabytes. If the source ends early, so does this, and
        # the client notices by the length.
        try:
            while data := response.read(_CHUNK):
                self.wfile.write(b"%x\r\n%b\r\n" % (len(data), data) if chunked else data)
        except http.client.HTTPException:
            self.close_connection = True
            return
        if chunked:
            self.wfile.write(b"0\r\n\r\n")
        elif response.length:
            self.close_connection = True

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _forward


class _Writer:
    """Writes to the socket at once, as the server does for a connection without TLS."""

    closed = False

    def __init__(self, connection: ssl.SSLSocket) -> None:
        self._connection = connection

    def write(self, data: bytes) -> int:
        self._connection.sendall(data)
        return len(data)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True
