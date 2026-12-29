"""Package registries: settings files, the gateway, and commands in the sandbox that use it."""

import base64
import configparser
import dataclasses
import http.client
import http.server
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import tomllib
import urllib.error
import urllib.request

import pytest
from acp.schema import TextContentBlock
from fakes import FakeClient, ScriptedModel, call
from langchain_core.messages import AIMessage

from agent_harness.acp import server as acp_server
from agent_harness.acp.server import HarnessServer
from agent_harness.bundle import load_bundle
from agent_harness.permissions import default_policy, find_credentials
from agent_harness.permissions.registries import (
    BUN,
    HOME_FILES,
    NPMRC,
    PIP,
    UV,
    YARN,
    Login,
    Reach,
    Settings,
    SettingsError,
    bun_file,
    bun_settings,
    cleaned,
    has_secret,
    merged_npmrc,
    merged_pip,
    read_settings,
    read_variables,
)
from agent_harness.permissions.scope import NetworkHostRule, NetworkScope, Scope
from agent_harness.runtime import forwarder
from agent_harness.runtime import gateway as gateway_module
from agent_harness.runtime.gateway import Gateway, Route
from agent_harness.runtime.registries import LoginStore, Registries
from agent_harness.runtime.sandbox import (
    SandboxedShellBackend,
    ShellAccess,
    available_sandbox,
    make_sandbox,
    shell_access,
)
from agent_harness.trace import TraceRecorder

HOST = "npm.corp.test"
TOKEN = "s3cret-token"
SCOPED = f"@corp:registry=https://{HOST}/\n//{HOST}/:_authToken="


# --- settings files ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "text", "secret"),
    [
        (NPMRC, "@corp:registry=https://x.y/\nsave-exact=true\n", False),
        (NPMRC, "//x.y/:_authToken=${NPM_TOKEN}\n", False),
        (NPMRC, "//x.y/:_authToken=abc\n", True),
        (NPMRC, "//x.y/:_authToken=abc${NPM_TOKEN}\n", True),
        (NPMRC, "//x.y/:username=me\n//x.y/:_password=YWJj\n", True),
        (NPMRC, "# //x.y/:_authToken=abc\n", False),
        (NPMRC, "registry=https://u:p@x.y/\n", True),
        (PIP, "[global]\nindex-url = https://x.y/simple\n", False),
        (PIP, "[global]\nindex-url = https://u:p@x.y/simple\n", True),
        (UV, 'index-url = "https://u:p@x.y/simple"\n', True),
        (YARN, "npmAuthToken: abc\n", True),
        (YARN, 'npmAuthToken: "${NPM_TOKEN}"\n', False),
        (BUN, '[install.scopes]\ncorp = {url = "https://x.y/", token = "$NPM_TOKEN"}\n', False),
        (BUN, '[install.scopes]\ncorp = {url = "https://x.y/", token = "abc"}\n', True),
        (BUN, '[install]\nregistry = "https://u:p@x.y/"\n', True),
        (BUN, '[install.scopes]\ncorp = "https://u:$PASS@x.y/"\n', True),
        (BUN, '[install]\nregistry = "https://x.y/"\n[test]\ncoverage = true\n', False),
    ],
)
def test_the_content_says_whether_a_file_is_a_secret(kind, text, secret):
    assert has_secret(kind, text) is secret
    assert not has_secret(kind, cleaned(kind, text)) or kind in (YARN, BUN)


def test_a_cleaned_copy_keeps_the_other_settings():
    text = f"{SCOPED}{TOKEN}\nregistry=https://u:p@x.y/npm/\nsave-exact=true\n"
    assert cleaned(NPMRC, text).splitlines() == [
        f"@corp:registry=https://{HOST}/",
        "registry=https://x.y/npm/",
        "save-exact=true",
    ]


def test_logins_of_an_npmrc():
    out = Settings()
    text = (
        "//a.test/:_authToken=one\n//b.test/team/:_auth=dTpw\n//c.test:8443/:username=u\n"
        "//c.test:8443/:_password=cA==\n//d.test/:_authToken=${MISSING}\n//e.test/:_authToken=${SET}\n"
    )
    read_settings(out, NPMRC, text, {"SET": "two"}, home=True)
    basic = "Basic " + base64.b64encode(b"u:p").decode()
    assert [(x.host, x.path, x.header, x.variable) for x in out.logins] == [
        ("a.test", "/", "Bearer one", ""),
        ("b.test", "/team", "Basic dTpw", ""),
        ("c.test:8443", "/", basic, ""),
        ("e.test", "/", "Bearer two", "SET"),
    ]
    assert "one" not in repr(out)


def test_logins_of_a_bunfig():
    out = Settings()
    text = """[install]
registry = {url = "https://a.test/npm/", token = "$SET"}
[install.scopes]
one = {url = "https://b.test/", username = "u", password = "p"}
"@two" = "https://u:p@c.test/"
three = {url = "https://d.test/", token = "$MISSING"}
"""
    read_settings(out, BUN, text, {"SET": "two"}, home=False)
    basic = "Basic " + base64.b64encode(b"u:p").decode()
    assert {(x.host, x.path, x.header, x.variable) for x in out.logins} == {
        ("a.test", "/npm", "Bearer two", "SET"),
        ("b.test", "/", basic, ""),
        ("c.test", "/", basic, ""),
    }
    # The user's token would go to the registry that the project names, so it has to be asked for.
    read_variables(out, {"BUN_CONFIG_TOKEN": "t"})
    login = out.logins[-1]
    assert (login.host, login.home, login.variable) == ("a.test", False, "BUN_CONFIG_TOKEN")
    named = Settings()
    read_variables(
        named, {"BUN_CONFIG_TOKEN": "t", "BUN_CONFIG_REGISTRY": "https://mine.test/", "X": "y"}
    )
    assert (named.logins[-1].host, named.logins[-1].home) == ("mine.test", True)


def test_the_settings_for_bun_are_those_of_all_its_files():
    npmrcs = [
        ("~/.npmrc", "@corp:registry=https://a.test\n//a.test/:_authToken=hidden\n", True),
        (".npmrc", "registry=https://b.test/\n", False),
    ]
    bunfigs = [
        ("~", '[install.scopes]\nx = {url = "https://c.test/", token = "hidden"}\n', True),
        ("p", '[install]\nexact = true\ncafile = "own.pem"\n[test]\ncoverage = true\n', False),
    ]
    text = bun_file(bun_settings(npmrcs, bunfigs, {}), "/x/ca.pem")
    assert tomllib.loads(text) == {
        "test": {"coverage": True},
        "install": {
            "exact": True,
            "cafile": "/x/ca.pem",
            "registry": "https://b.test/",
            "scopes": {"@corp": "https://a.test/", "@x": "https://c.test/"},
        },
    }
    # Which of the two files wins depends on the version of bun.
    other = [("p", '[install.scopes]\ncorp = "https://other.test/"\n', False)]
    with pytest.raises(SettingsError, match="different registries for @corp"):
        bun_settings(npmrcs, other, {})
    with pytest.raises(SettingsError, match="q and p name different registries for @corp"):
        two = [*other, ("q", '[install.scopes]\ncorp = "https://third.test/"\n', False)]
        bun_settings([], two, {})


def test_project_files_that_disagree_cannot_be_one():
    same = [("a", "x=1\n"), ("b", "x=1\ny=2\n")]
    assert "y=2" in merged_npmrc(same)
    with pytest.raises(SettingsError, match="sets x differently from a"):
        merged_npmrc([("a", "x=1\n"), ("b", "x=2\n")])


def test_the_copy_for_uv_has_the_settings_of_the_project_too(tmp_path):
    # `UV_CONFIG_FILE` hides `[tool.uv]`: without its index, uv would ask the public one.
    home, workspace = tmp_path / "home", tmp_path / "ws"
    (home / ".config/uv").mkdir(parents=True)
    (workspace / "sub").mkdir(parents=True)
    (home / ".config/uv/uv.toml").write_text(
        'offline = false\n[[index]]\nurl = "https://u:hidden@home.test/simple"\n'
    )
    pyproject = workspace / "pyproject.toml"
    pyproject.write_text(
        '[tool.uv]\noffline = true\n[[tool.uv.index]]\nname = "a \\"b"\nurl = "https://project.test/simple"\n'
        '[tool.uv.sources]\nx = {index = "a"}\n'
    )
    rules = default_policy().access
    registries = Registries(
        workspace, rules, env={}, store=LoginStore(tmp_path / "l.json"), home=home
    )
    copy = tomllib.loads(registries._find().copies[UV])
    assert copy == {
        "offline": True,
        "index": [
            {"name": 'a "b', "url": "https://project.test/simple"},
            {"url": "https://home.test/simple"},
        ],
    }
    (workspace / "sub" / "uv.toml").write_text("offline = false\n")
    registries = Registries(workspace, rules, env={}, store=registries.store, home=home)
    # Only uv is stopped by this, and shows the line.
    problem = registries._find().copies[UV]
    assert "the settings of uv in" in problem and "differ" in problem
    with pytest.raises(tomllib.TOMLDecodeError):
        tomllib.loads(problem)


def test_pip_files_are_merged_as_pip_does():
    first = "[global]\nindex-url = https://a.test/\ntimeout = 5\n"
    second = "[global]\nindex-url = https://b.test/\n[install]\npre = yes\n"
    parser = configparser.RawConfigParser()
    parser.read_string(merged_pip([first, second]))
    assert dict(parser["global"]) == {"index-url": "https://b.test/", "timeout": "5"}
    assert dict(parser["install"]) == {"pre": "yes"}


def test_only_settings_with_a_login_are_credential_files(tmp_path):
    home, workspace = tmp_path / "home", tmp_path / "ws"
    (home / ".config" / "pip").mkdir(parents=True)
    (home / ".local/share/uv/credentials").mkdir(parents=True)
    (workspace / "web").mkdir(parents=True)
    (workspace / ".npmrc").write_text("//x.y/:_authToken=${NPM_TOKEN}\n")
    (workspace / "web" / ".npmrc").write_text("//x.y/:_authToken=abc\n")
    (home / ".npmrc").write_text("save-exact=true\n")
    (home / ".config/pip/pip.conf").write_text("[global]\nindex-url=https://u:p@x.y/\n")
    (home / ".local/share/uv/credentials/credentials.toml").write_text("")
    found = find_credentials(workspace, default_policy().tables.credentials, home).paths
    root = os.path.realpath(tmp_path)
    assert [p.removeprefix(root) for p in found] == [
        "/home/.config/pip/pip.conf",
        "/home/.local/share/uv/credentials/credentials.toml",
        "/ws/web/.npmrc",
    ]
    assert HOME_FILES[PIP]


# --- the gateway ---------------------------------------------------------------------------


@pytest.fixture
def registry(tmp_path):
    """A private registry with TLS that wants the token, and what it was asked."""
    asked: list[tuple[str, str, dict[str, str]]] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def answer(self):
            length = int(self.headers.get("Content-Length") or 0)
            self.rfile.read(length)
            asked.append((self.command, self.path, dict(self.headers)))
            known = self.headers.get("Authorization") == f"Bearer {TOKEN}"
            if self.path == "/moved":
                self.send_response(302)
                self.send_header("Location", "https://storage.test/x")
                self.send_header("Set-Cookie", "session=1")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            body = b"granted" if known else b"denied"
            self.send_response(200 if known else 401)
            if self.path == "/chunked":
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                self.wfile.write(b"7\r\ngranted\r\n0\r\n\r\n")
                return
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        do_GET = do_HEAD = do_POST = do_PUT = answer

    authority = gateway_module._Authority()
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server.handle_error = lambda *args: None
    server.socket = authority.context(HOST).wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    certificate = tmp_path / "registry-authority.pem"
    certificate.write_bytes(authority.certificate)

    def gateway(env=None):
        return Gateway(
            env or {},
            dial=lambda host, port: ("127.0.0.1", server.server_port),
            authorities=(str(certificate),),
        )

    yield gateway, asked
    server.shutdown()
    server.server_close()


def client(gateway, address):
    context = ssl.create_default_context(cadata=gateway.certificate.decode())
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": address, "http": address}),
        urllib.request.HTTPSHandler(context=context),
    )


def fetch(opener, url, **options):
    try:
        with opener.open(urllib.request.Request(url, **options), timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as error:
        return error.code, error.read()


def route(**options):
    options.setdefault("registries", frozenset({HOST}))
    options.setdefault("logins", (Login(HOST, f"Bearer {TOKEN}"),))
    return Route(posts=(re.compile("/audits$"),), **options)


def test_the_gateway_adds_the_login_and_takes_away_any_other(registry):
    make, asked = registry
    gateway = make()
    with gateway.open(route()) as address:
        opener = client(gateway, address)
        headers = {"Authorization": "Bearer mine", "Cookie": "a=b", "Host": "other.test"}
        assert fetch(opener, f"https://{HOST}/x", headers=headers) == (200, b"granted")
        assert fetch(opener, f"https://{HOST}/chunked") == (200, b"granted")
    sent = {name.lower(): value for name, value in asked[0][2].items()}
    assert sent["authorization"] == f"Bearer {TOKEN}" and "cookie" not in sent
    assert sent["host"] == HOST and "proxy-authorization" not in sent
    gateway.close()


def test_the_gateway_only_reads(registry):
    make, asked = registry
    gateway = make()
    asks = route()
    with gateway.open(asks) as address:
        opener = client(gateway, address)
        assert fetch(opener, f"https://{HOST}/x", data=b"{}", method="PUT")[0] == 403
        assert fetch(opener, f"https://{HOST}/x", data=b"{}")[0] == 403
        assert fetch(opener, f"https://{HOST}/audits", data=b"{}") == (200, b"granted")
    assert [(method, path) for method, path, _ in asked] == [("POST", "/audits")]
    assert asks.denied == {f"PUT to {HOST}", f"POST to {HOST}"}
    gateway.close()


def test_container_egress_separates_api_writes_from_registry_reads(registry):
    make, asked = registry
    gateway = make()
    general = Route(registries=frozenset(), general=frozenset({HOST}), container=True)
    with gateway.open(general) as address:
        opener = client(gateway, address)
        assert (
            fetch(
                opener,
                f"https://{HOST}/x",
                method="PUT",
                headers={"Authorization": "Bearer synthetic", "X-HTTP-Method-Override": "DELETE"},
            )[0]
            == 401
        )
        assert fetch(opener, f"https://{HOST}/moved")[0] == 403
    registry_only = route(container=True)
    with gateway.open(registry_only) as address:
        opener = client(gateway, address)
        assert fetch(opener, f"https://{HOST}/x", method="PUT")[0] == 403
        assert fetch(opener, f"https://{HOST}/x") == (200, b"granted")
    assert [item[:2] for item in asked] == [("PUT", "/x"), ("GET", "/moved"), ("GET", "/x")]
    assert "authorization" not in {key.lower() for key in asked[0][2]}
    assert "x-http-method-override" not in {key.lower() for key in asked[0][2]}
    gateway.close()


@pytest.mark.parametrize("home", [True, False])
def test_a_private_registry_in_the_scope_keeps_its_login(tmp_path, registry, home):
    make, asked = registry
    for name in ("home", "ws", "client"):
        (tmp_path / name).mkdir()
    settings = tmp_path / ("home" if home else "ws") / ".npmrc"
    settings.write_text(f"{SCOPED}{TOKEN if home else '${CORP_TOKEN}'}\n")
    store = LoginStore(tmp_path / "logins.json")
    network = NetworkScope(
        mode="allowlist", hosts=(HOST, "api.test", "github.com"), deny_hosts=("denied.test",)
    )
    registries = Registries(
        tmp_path / "ws",
        default_policy().access,
        env={"CORP_TOKEN": TOKEN},
        store=store,
        home=tmp_path / "home",
        gateway=make(),
        scope=Scope(configured=True, environment="container", network=network),
    )
    if not home:
        # A login that a project asks for is only used after the user allowed it.
        assert not registries.container_route(tmp_path / "client", "/m", "http://x")[0].logins
        store.allow(registries.workspace, [Reach(HOST, "CORP_TOKEN")])
    allowed, _ = registries.container_route(tmp_path / "client", "/m", "http://x")
    assert (allowed.registries, allowed.downloads) == ({HOST}, {"github.com"})
    assert allowed.general == {"api.test"}
    with registries.gateway.open(allowed) as address:
        opener = client(registries.gateway, address)
        forged = {"Authorization": "Bearer forged"}
        assert fetch(opener, f"https://{HOST}/x", headers=forged) == (200, b"granted")
        assert fetch(opener, f"https://{HOST}/x", method="PUT")[0] == 403
        assert fetch(opener, "https://api.test/x")[0] in (401, 502)
    assert ("PUT", "/x") not in [item[:2] for item in asked]
    assert [TOKEN in str(item[2]) for item in asked] == [True] + [False] * (len(asked) - 1)
    # The same holds for a local session.
    local = registries._route(registries._find().settings, frozenset())
    assert HOST in local.registries and local.login(HOST, "/x") is not None
    registries.gateway.close()


def test_container_egress_restricts_paths_and_methods_after_connect(registry):
    make, asked = registry
    gateway = make()
    policy = Route(
        registries=frozenset(),
        general=frozenset({HOST}),
        container=True,
        rules={HOST: NetworkHostRule(methods=("PUT",), paths=("/allowed",))},
    )
    with gateway.open(policy) as address:
        opener = client(gateway, address)
        assert fetch(opener, f"https://{HOST}/allowed/x", method="PUT")[0] == 401
        assert fetch(opener, f"https://{HOST}/allowed/x")[0] == 403
        assert fetch(opener, f"https://{HOST}/allowed-elsewhere", method="PUT")[0] == 403
        assert fetch(opener, f"https://{HOST}/allowed/%2e%2e/refused", method="PUT")[0] == 403
    assert [item[:2] for item in asked] == [("PUT", "/allowed/x")]
    gateway.close()


def test_other_hosts_are_refused_and_named(registry):
    make, asked = registry
    gateway = make()
    pending = {"team.test": Reach("team.test", "TEAM_TOKEN")}
    asks = route(downloads=frozenset({"files.test"}), pending=pending)
    with gateway.open(asks) as address:
        opener = client(gateway, address)
        for host in ("other.test", "team.test", f"{HOST}:8443"):
            with pytest.raises(urllib.error.URLError):
                fetch(opener, f"https://{host}/")
        assert fetch(opener, "http://other.test/")[0] == 403
        # A host for downloads is open, without a login.
        with socket.create_connection(("127.0.0.1", int(address.rsplit(":", 1)[1]))) as raw:
            raw.sendall(b"CONNECT other.test:443 HTTP/1.1\r\n\r\n")
            assert b" 407 " in raw.recv(200).splitlines()[0]
    assert asks.refused == {
        Reach("other.test"),
        Reach("team.test", "TEAM_TOKEN"),
        Reach(f"{HOST}:8443"),
    }
    assert asked == []
    gateway.close()


def test_a_login_belongs_to_a_host_and_a_path():
    asks = route(
        registries=frozenset({HOST}),
        downloads=frozenset({"github.com"}),
        logins=(
            Login(HOST, "all"),
            Login(HOST, "team", "/team"),
            Login("github.com", "git", general=True),
        ),
    )
    assert asks.login(HOST, "/x").header == "all"
    assert asks.login(HOST, "/team/x").header == "team"
    assert asks.login(HOST, "/teams/x").header == "all"
    assert asks.login("github.com", "/x") is None
    assert asks.problem("GET", HOST, "/team/%2e%2e/x") and asks.problem("GET", HOST, "/a/../b")


def test_a_redirect_goes_back_without_the_login(registry):
    make, _ = registry
    gateway = make()
    with gateway.open(route()) as address:
        host, port = address.rsplit("@", 1)[1].split(":")
        password = address.split("//")[1].split("@")[0].encode()
        connection = http.client.HTTPSConnection(
            host, int(port), context=ssl.create_default_context(cadata=gateway.certificate.decode())
        )
        login = "Basic " + base64.b64encode(password).decode()
        connection.set_tunnel(HOST, headers={"Proxy-Authorization": login})
        connection.request("GET", "/moved")
        response = connection.getresponse()
        assert response.status == 302 and response.getheader("Location") == "https://storage.test/x"
        assert response.getheader("Set-Cookie") is None
        response.read()
    # The tunnel is still there, but the command it belonged to has ended.
    connection.request("GET", "/x")
    assert connection.getresponse().status == 403
    gateway.close()


# --- commands ------------------------------------------------------------------------------

# Stands in for a package manager: asks its registry for a package, as `HTTPS_PROXY` says.
FAKE_NPM = f"""#!/usr/bin/env python3
import os, ssl, sys, urllib.request
settings = os.environ.get("npm_config_userconfig")
print("settings:", open(settings).read().split() if settings else None)
print("token:", os.environ.get("CORP_TOKEN"))
context = ssl.create_default_context(cafile=os.environ["SSL_CERT_FILE"])
opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=context))
print(opener.open("https://{HOST}/x", timeout=10).read().decode())
"""

needs_gateway = pytest.mark.skipif(available_sandbox() is None, reason="no sandbox works here")


def project(tmp_path, *, home="", local=""):
    for name in ("home", "ws", "bin"):
        (tmp_path / name).mkdir()
    if home:
        (tmp_path / "home" / ".npmrc").write_text(home)
    if local:
        (tmp_path / "ws" / ".npmrc").write_text(local)
    npm = tmp_path / "bin" / "npm"
    npm.write_text(FAKE_NPM)
    npm.chmod(0o755)
    return tmp_path / "ws"


def backend(tmp_path, workspace, gateway, env=None):
    policy = default_policy()
    home = tmp_path / "home"
    path = f"{tmp_path / 'bin'}:{os.environ['PATH']}"
    env = {"PATH": path, "HOME": str(home), **(env or {})}
    hidden = find_credentials(workspace, policy.tables.credentials, home).paths
    store = LoginStore(tmp_path / "logins.json")
    registries = Registries(
        workspace, policy.access, env=env, store=store, home=home, gateway=gateway
    )
    return SandboxedShellBackend(
        root_dir=str(workspace),
        virtual_mode=False,
        env=env,
        sandbox=make_sandbox(workspace, unreadable=hidden, path=path),
        registries=registries,
    )


def run(shell, command, **options):
    access = ShellAccess(interactive=True, blocked=set(), **options)
    with shell_access(access):
        return shell.execute(command), access


@needs_gateway
def test_a_command_uses_a_login_that_it_cannot_see(tmp_path, registry):
    make, asked = registry
    workspace = project(tmp_path, home=f"{SCOPED}{TOKEN}\n")
    shell = backend(tmp_path, workspace, make())
    done, access = run(shell, "npm ci", registries=True)
    assert "granted" in done.output and access.refused == set()
    assert f"@corp:registry=https://{HOST}/" in done.output and TOKEN not in done.output
    # Not in the environment, in no file it can read, and not in what is left behind.
    look = "cat ~/.npmrc; env; cat $(dirname $TMPDIR)/prepared/*/*"
    assert TOKEN not in run(shell, look, registries=True)[0].output
    assert os.listdir(shell.sandbox.limits.prepared) == []
    # A command without the route gets the settings, but does not reach the registry.
    alone, _ = run(shell, "npm ci")
    assert alone.exit_code and "granted" not in alone.output and len(asked) == 1


@needs_gateway
@pytest.mark.parametrize("file", [".npmrc", ".bunfig.toml"])
def test_bun_gets_its_settings_without_the_login(tmp_path, registry, file):
    make, _ = registry
    workspace = project(tmp_path)
    bunfig = f'[install.scopes]\ncorp = {{url = "https://{HOST}/", token = "{TOKEN}"}}\n'
    text = bunfig if file == ".bunfig.toml" else f"{SCOPED}{TOKEN}\n"
    (tmp_path / "home" / file).write_text(text)
    shell = backend(tmp_path, workspace, make(), {"BUN_OPTIONS": "--smol"})
    look = f'echo "$BUN_OPTIONS"; cat "${{BUN_OPTIONS##*=}}"; cat ~/{file}'
    done, _ = run(shell, look, registries=True)
    assert "--smol --config=" in done.output and TOKEN not in done.output
    assert f'"@corp" = "https://{HOST}/"' in done.output
    # `--config` also replaces what `bun test` reads, so other commands do not get it.
    assert "--config" not in run(shell, 'echo "$BUN_OPTIONS"')[0].output
    # A problem with bun's settings is only one for bun.
    (workspace / "bunfig.toml").write_text("not toml")
    assert "granted" in run(shell, "npm ci", registries=True)[0].output
    assert "Not usable in the sandbox" in run(shell, look, registries=True)[0].output


@needs_gateway
def test_a_route_is_for_one_command(tmp_path, registry):
    make, _ = registry
    shell = backend(tmp_path, project(tmp_path, home=f"{SCOPED}{TOKEN}\n"), make())
    waiting = threading.Thread(
        target=run, args=(shell, "touch started; sleep 3"), kwargs={"registries": True}
    )
    waiting.start()
    prepared = shell.sandbox.limits.prepared
    while not (tmp_path / "ws" / "started").exists():
        time.sleep(0.02)
    (directory,) = os.listdir(prepared)
    other, _ = run(shell, f"ls {prepared}; cat {prepared}/{directory}/env")
    assert other.exit_code and "PROXY" not in other.output
    waiting.join()


@needs_gateway
def test_a_login_that_a_project_names_waits_for_the_user(tmp_path, registry):
    make, asked = registry
    workspace = project(tmp_path, local=f"{SCOPED}${{CORP_TOKEN}}\n")
    shell = backend(tmp_path, workspace, make(), {"CORP_TOKEN": TOKEN})
    done, access = run(shell, "npm ci", registries=True)
    wanted = Reach(HOST, "CORP_TOKEN")
    assert access.refused == {wanted} and asked == []
    assert f"did not let this command reach {HOST}" in done.output and TOKEN not in done.output
    # The host alone is not what was asked, so the login still waits.
    _, access = run(shell, "npm ci", registries=True, reach=frozenset({Reach(HOST)}))
    assert access.refused == {wanted}
    assert asked[-1][2].get("Authorization") is None
    allowed, _ = run(shell, "npm ci", registries=True, reach=frozenset({wanted}))
    assert "granted" in allowed.output and "token: held-by-the-harness" in allowed.output
    # Remembered for this project, and for no other variable.
    shell.registries.store.allow(shell.registries.workspace, [wanted])
    assert "granted" in run(shell, "npm ci", registries=True)[0].output
    (workspace / ".npmrc").write_text(f"{SCOPED}${{OTHER}}\n")
    shell.registries.env["OTHER"] = "x"
    _, access = run(shell, "npm ci", registries=True)
    assert access.refused == {Reach(HOST, "OTHER")}


@needs_gateway
def test_settings_that_cannot_be_read_stop_the_command(tmp_path, registry):
    make, asked = registry
    shell = backend(tmp_path, project(tmp_path, home="[x]\n//x.y/:_authToken=a\n"), make())
    done, _ = run(shell, "npm ci", registries=True)
    assert done.exit_code == 1 and "Not run: ~/.npmrc cannot be used" in done.output
    assert asked == [] and run(shell, "echo fine")[0].output.strip() == "fine"


async def session(tmp_path, monkeypatch, registry, answers, commands, **files):
    make, _ = registry
    workspace = project(tmp_path, **files)
    env = {"PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "HOME": str(tmp_path / "home")}
    env["CORP_TOKEN"] = TOKEN
    store = LoginStore(tmp_path / "logins.json")

    def registries(policy, cwd, _):
        home = tmp_path / "home"
        return Registries(cwd, policy.access, env=env, store=store, home=home, gateway=make())

    monkeypatch.setattr(acp_server, "session_registries", registries)
    monkeypatch.setattr(acp_server, "terminal_path", lambda cwd, e: env["PATH"])
    replies = [call("execute", call_id=f"c{i}", command=c) for i, c in enumerate(commands)]
    model = ScriptedModel(replies=[*replies, AIMessage("done")])
    recorder = TraceRecorder(tmp_path / "sessions")
    server = HarnessServer(
        load_bundle(),
        recorder=recorder,
        models={"orchestrator": model, "explorer": ScriptedModel(replies=[])},
        handoff_dir=tmp_path / "handoffs",
    )
    client = FakeClient(answers=list(answers))
    server.on_connect(client)
    await server.initialize(protocol_version=1)
    opened = await server.new_session(cwd=str(workspace))
    await server.set_session_mode(mode_id="accept_edits", session_id=opened.session_id)
    await server.prompt([TextContentBlock(type="text", text="go")], opened.session_id)
    recorder.close()
    trace = (tmp_path / "sessions" / opened.session_id / "events.jsonl").read_text()
    return client, [m.text for m in model.seen[-1] if m.type == "tool"], trace, store


@needs_gateway
async def test_the_user_is_asked_once_for_the_login_of_a_project(tmp_path, monkeypatch, registry):
    client, results, trace, store = await session(
        tmp_path,
        monkeypatch,
        registry,
        ["approve_always"],
        ["npm ci", "npm ci"],
        local=f"{SCOPED}${{CORP_TOKEN}}\n",
    )
    (request,) = client.requests
    question = f"Send `CORP_TOKEN` to `{HOST}` as the login for this project's packages?"
    assert request.title == f"{question} Run again: `npm ci`"
    assert client.options[0]["approve_always"] == (
        f"Always send `CORP_TOKEN` to `{HOST}` for this project"
    )
    assert all("granted" in text for text in results)
    assert TOKEN not in trace
    (event,) = [json.loads(x) for x in trace.splitlines() if "registry_reach" in x]
    assert event["allowed"] == [[HOST, "CORP_TOKEN"]]
    assert store.allowed(os.path.realpath(tmp_path / "ws")) == {Reach(HOST, "CORP_TOKEN")}


@needs_gateway
async def test_a_host_is_asked_for_by_name_and_a_no_is_kept(tmp_path, monkeypatch, registry):
    client, results, _, store = await session(
        tmp_path, monkeypatch, registry, ["reject"], ["npm ci", "npm ci"]
    )
    (request,) = client.requests
    assert f"load something from `{HOST}`, which is not on the list" in request.title
    assert client.options[0]["approve_always"] == f"Allow `{HOST}` in this session"
    assert len(results) == 2 and not any("granted" in text for text in results)
    assert not store.path.exists()


@needs_gateway
def test_corepack_finds_what_is_installed(tmp_path, monkeypatch):
    cache = tmp_path / "corepack"
    (cache / "v1" / "pnpm" / "10.1.0").mkdir(parents=True)
    (cache / "v1" / "pnpm" / "10.1.0" / "marker").write_text("installed")
    (cache / "lastKnownGood.json").write_text('{"pnpm": "10.1.0"}')
    monkeypatch.setenv("COREPACK_HOME", str(cache))
    (tmp_path / "ws").mkdir()
    sandbox = make_sandbox(tmp_path / "ws")
    command = 'cd "$XDG_CACHE_HOME/node/corepack" && cat lastKnownGood.json v1/pnpm/*/marker && mkdir v1/pnpm/11'
    env = {"PATH": os.environ["PATH"]}
    done = subprocess.run(
        sandbox.wrap(command, interactive=True),
        check=False,
        shell=True,
        env=env,
        capture_output=True,
        text=True,
    )
    assert done.stdout == '{"pnpm": "10.1.0"}installed' and done.returncode == 0
    assert not (cache / "v1" / "pnpm" / "11").exists()


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="Linux names open files there")
def test_a_command_with_its_own_loopback_reaches_the_gateway_by_a_socket(tmp_path, registry):
    make, asked = registry
    # Longer than the path of a socket can be.
    directory = tmp_path / ("d" * 120)
    directory.mkdir()
    gateway = make()
    with gateway.open(route(), str(directory)) as address:
        # No password: not every npm sends one, and only this command has the socket.
        assert address == f"http://127.0.0.1:{gateway_module.FORWARDED_PORT}"
        (directory / "authority.pem").write_bytes(gateway.certificate)
        # `--noproxy`: the registry is not on a list of exceptions of this machine.
        ask = (
            'curl -sS --noproxy "" --cacert authority.pem -x "$0" "$1"; echo; ps -o stat= --ppid $$'
        )
        done = subprocess.run(
            [sys.executable, "-I", "-S", forwarder.__file__]
            + [f"{directory}/{gateway_module.SOCKET}", str(gateway_module.FORWARDED_PORT)]
            + ["/bin/sh", "-c", ask, address, f"https://{HOST}/x"],
            cwd=directory,
            capture_output=True,
            text=True,
            check=False,
            timeout=20,
        )
    subprocess.run(["pkill", "-f", str(directory)], check=False)  # here no sandbox ends it
    assert done.stdout.splitlines()[0] == "granted", done.stderr
    # The command has no child but `ps`: the forwarder is none of its own.
    assert len(done.stdout.splitlines()) == 2 and len(asked) == 1
    gateway.close()


@needs_gateway
def test_with_a_route_the_network_and_the_logins_of_other_tools_are_closed(tmp_path, registry):
    make, _ = registry
    workspace = project(tmp_path, home=f"{SCOPED}{TOKEN}\n")
    shell = backend(tmp_path, workspace, make())
    ssh = tmp_path / "home" / "ssh"
    ssh.mkdir()
    (ssh / "id").write_text("private key")
    limits = dataclasses.replace(shell.sandbox.limits, logins=(os.path.realpath(ssh),))
    shell.sandbox.limits = limits
    done, _ = run(shell, f"cat {ssh}/id; echo end", registries=True)
    assert "private key" not in done.output and "end" in done.output
    # Past the proxy there is nothing: not by address, not by name.
    for host in ("1.1.1.1", "example.com"):
        done, _ = run(shell, f"curl -sS -m 5 --noproxy '*' http://{host}/", registries=True)
        assert done.exit_code not in (0, 28), done.output


@needs_gateway
def test_a_command_with_a_route_keeps_its_exit_code_input_and_servers(tmp_path, registry):
    make, _ = registry
    shell = backend(tmp_path, project(tmp_path, home=f"{SCOPED}{TOKEN}\n"), make())
    assert run(shell, "exit 7", registries=True)[0].exit_code == 7
    started = time.monotonic()
    serve = (
        "python3 -m http.server 61877 --bind 127.0.0.1 >/dev/null 2>&1 & server=$!; "
        "for i in 1 2 3 4 5 6 7 8 9 10; do curl -sf http://127.0.0.1:61877/ >/dev/null && echo up "
        "&& break; sleep 0.3; done; kill $server; wait; echo over"
    )
    done, _ = run(shell, serve, registries=True)
    # `wait` waits for what the command started, and not for the forwarder.
    assert "up" in done.output and "over" in done.output and time.monotonic() - started < 15
