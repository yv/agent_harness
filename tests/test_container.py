from __future__ import annotations

import os
import shlex
import signal
import stat
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path, PurePosixPath
from types import SimpleNamespace

import pytest
from fakes import ScriptedModel, call
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.prebuilt.tool_node import ToolCallRequest

from agent_harness.bundle import load_bundle
from agent_harness.contracts import WorkerTask
from agent_harness.models import ModelSet
from agent_harness.permissions.policy import SEARCH_TOOLS, default_policy
from agent_harness.permissions.scope import ContainerScope, NetworkScope, Scope
from agent_harness.runtime import HarnessContext, build_orchestrator, container
from agent_harness.runtime.container import (
    ContainerBackend,
    ContainerError,
    ContainerShellBackend,
    _collect,
)
from agent_harness.runtime.container_compose import ComposeError, services
from agent_harness.runtime.container_files import Captured, split_pattern
from agent_harness.runtime.permissions import PermissionMiddleware
from agent_harness.runtime.sandbox import Limits, ShellAccess, shell_access
from agent_harness.subagents.worker import WorkerImpl


def _backend(workspace: Path, **limits) -> ContainerBackend:
    scope = Scope(environment="container", container=ContainerScope(image="python:3.13-slim"))
    return ContainerBackend(scope, Limits(workspace=str(workspace), tmp="/tmp", **limits))


def test_workspace_mounts_hide_credentials_and_protect_control_files(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/config").write_text("[core]\n")
    (tmp_path / ".agent-harness").mkdir()
    secret = tmp_path / ".env"
    secret.write_text("SECRET=synthetic")
    with_secret = _backend(tmp_path, unreadable=(str(secret),))
    try:
        mounts = with_secret._workspace_mounts((), read_only=False, only=None)
        by_target = {str(mount.target): mount for mount in mounts}
        assert not by_target["/workspace"].readonly
        assert by_target["/workspace/.git"].readonly
        assert by_target["/workspace/.agent-harness"].readonly
        masked = by_target["/workspace/.env"]
        assert masked.readonly and masked.source != secret
        assert masked.source.stat().st_size == 0
        before = with_secret._mount_snapshot(mounts)
        (tmp_path / ".env.new").write_text("SECRET=replacement")
        (tmp_path / ".env.new").replace(secret)
        assert with_secret._mount_snapshot(mounts) != before
    finally:
        with_secret.close()


def test_host_socket_and_protected_hard_link_fail_before_runtime(tmp_path, monkeypatch):
    socket_path = tmp_path / "s"
    socket_path.touch()
    backend = _backend(tmp_path)
    original_stat = container._stat
    with monkeypatch.context() as patch:
        patch.setattr(
            container,
            "_stat",
            lambda path: (
                SimpleNamespace(st_mode=stat.S_IFSOCK)
                if path == socket_path
                else original_stat(path)
            ),
        )
        with pytest.raises(ContainerError, match="host socket"):
            backend._workspace_mounts((), read_only=False, only=None)
    secret = tmp_path / ".env"
    secret.touch()
    os.link(secret, tmp_path / "alias")
    with pytest.raises(ContainerError, match="hard links"):
        backend._workspace_mounts((str(secret),), read_only=False, only=None)


def test_worker_mount_exposes_only_existing_selected_writable_paths(tmp_path):
    subtree = tmp_path / "allowed"
    subtree.mkdir()
    backend = _backend(tmp_path)
    mounts = backend._workspace_mounts((), read_only=False, only=(str(subtree),))
    by_target = {mount.target: mount for mount in mounts}
    assert by_target[PurePosixPath("/workspace")].readonly
    assert not by_target[PurePosixPath("/workspace/allowed")].readonly
    with pytest.raises(ContainerError, match="must exist"):
        backend._workspace_mounts((), read_only=False, only=(str(tmp_path / "missing"),))


def test_native_view_rejects_host_paths_and_protects_mutations(tmp_path, monkeypatch):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "data").write_text("inside")
    outside = tmp_path / "outside"
    outside.write_text("outside")
    (workspace / "link").symlink_to(outside)
    backend = _backend(workspace)
    asked = []

    def capture(script, *args, **kwargs):
        asked.append(args[0])
        return Captured(3, b"", "")

    monkeypatch.setattr(backend, "capture", capture)
    shell = ContainerShellBackend(root_dir=str(workspace), sandbox=backend, virtual_mode=False)
    assert shell.read("/workspace/data").error is None
    assert not asked
    assert shell.read(str(outside)).error
    assert shell.read("link").error
    assert shell.write(".git/config", "invalid").error
    assert shell.write(str(outside), "invalid").error
    assert outside.read_text() == "outside"
    # Only the container was asked what these are.
    assert asked == [str(outside), "/workspace/link", str(outside)]
    with shell_access(ShellAccess(outside=True)):
        event = shell.execute("pwd")
    assert event.exit_code == 1 and "outside the container" in event.output


def test_output_collection_bounds_bytes_and_reports_cancellation():
    with subprocess.Popen(
        ["/bin/sh", "-c", "printf 'hello'; printf 'warning' >&2"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        output, truncated, interrupted = _collect(process, 3, None)
    assert output == "hello\n[stderr] warning"
    assert not truncated and not interrupted
    event = threading.Event()
    event.set()
    with subprocess.Popen(
        ["/bin/sh", "-c", "exec sleep 5"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as process:
        assert _collect(process, 3, event)[2] == 130
        process.kill()


def test_managed_compose_rejects_features_that_can_escape_container(tmp_path):
    path = tmp_path / "compose.yml"
    good = """
services:
  app:
    image: python:3.13-slim
    volumes: [.:/workspace]
  db:
    image: postgres:17
    environment:
      POSTGRES_PASSWORD: local-dev
"""
    path.write_text(good)
    app, db = services(path, "app", tmp_path, "/workspace")
    assert app.image == "python:3.13-slim" and db.environment == {"POSTGRES_PASSWORD": "local-dev"}
    for unsafe in (
        good.replace("local-dev", "${HOME}"),
        good.replace(".:/workspace", "/var/run/docker.sock:/var/run/docker.sock"),
        good.replace("image: postgres:17", "image: postgres:17\n    privileged: true"),
    ):
        path.write_text(unsafe)
        with pytest.raises(ComposeError):
            services(path, "app", tmp_path, "/workspace")


def test_resource_limits_have_closed_default(tmp_path):
    backend = _backend(tmp_path)
    assert backend._image_and_network() == ("python:3.13-slim", "none")
    empty = replace(backend.scope.network, mode="allowlist")
    empty_backend = ContainerBackend(replace(backend.scope, network=empty), backend.limits)
    assert not empty_backend.routes
    allowlist = replace(empty, hosts=("registry.example.org",))
    with pytest.raises(ContainerError, match="requires an egress broker"):
        ContainerBackend(replace(backend.scope, network=allowlist), backend.limits)


def test_owned_container_applies_runtime_isolation_before_image_exec(tmp_path, monkeypatch):
    backend = _backend(tmp_path)
    backend._runtime = "docker"
    backend._executable = "docker"
    calls = []
    monkeypatch.setattr(backend, "_control", lambda args, **kwargs: calls.append(args) or "")
    mounts = backend._workspace_mounts((), read_only=False, only=None)
    name = backend._new_container(mounts, broker=True)
    try:
        run = calls[0]
        for flag, value in (
            ("--network", "none"),
            ("--pids-limit", "512"),
            ("--cpus", "2.0"),
            ("--memory", "4g"),
        ):
            assert run[run.index(flag) + 1] == value
        assert "--cap-drop=ALL" in run and "--security-opt=no-new-privileges" in run
        assert "--read-only" in run and "--pull=never" in run
        assert "exec,nosuid,nodev" in run[run.index("--tmpfs") + 1]
        assert int(run[run.index("--user") + 1].split(":")[0]) > 0
        assert calls[1][0] == "exec" and name in calls[1]
    finally:
        backend.close()
    assert calls[-1] == ["rm", "--force", "--volumes", name]


# A container is a file in `$FAKE`. `exec` runs the command here, as long as the file is there.
_FAKE_RUNTIME = """#!/bin/sh
[ "$1" = --remote=false ] && shift
last() { for x; do :; done; echo "$x"; }
case "$1" in
  info) echo true ;;
  run)
    while [ "$1" != --name ]; do shift; done
    touch "$FAKE/starting"; sleep "${START:-0}"; touch "$FAKE/$2" ;;
  container)
    [ -e "$FAKE/$(last "$@")" ] || { echo "Error: no such container" >&2; exit 125; }
    cat "$FAKE/$(last "$@")" | grep . || echo true ;;
  ps) name=$(last "$@"); [ ! -e "$FAKE/${name#name=}" ] || echo "${name#name=}" ;;
  rm) rm -f "$FAKE/$(last "$@")" ;;
  exec)
    while [ "$1" != /bin/sh ]; do name=$1; shift; done
    [ -e "$FAKE/$name" ] && ! grep -q false "$FAKE/$name" || { echo "not running" >&2; exit 125; }
    case "$3" in
      wait) touch "$FAKE/waiting"; while [ -e "$FAKE/$name" ]; do sleep 0.05; done; exit 137 ;;
      umask*) ;;
      *) "$@" ;;
    esac ;;
esac
"""


@pytest.fixture
def fake_podman(tmp_path, monkeypatch):
    """The directory with the containers of a stand-in for podman."""
    (tmp_path / "bin").mkdir()
    program = tmp_path / "bin/podman"
    program.write_text(_FAKE_RUNTIME)
    program.chmod(0o755)
    containers = tmp_path / "containers"
    containers.mkdir()
    (tmp_path / "ws").mkdir()
    monkeypatch.setenv("PATH", f"{program.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE", str(containers))
    return containers


def _podman_backend(workspace: Path) -> ContainerBackend:
    config = ContainerScope(image="python:3.13-slim", runtime="podman")
    scope = Scope(environment="container", container=config)
    return ContainerBackend(scope, Limits(workspace=str(workspace), tmp="/tmp"))


@pytest.mark.parametrize("gone", [True, False])
def test_a_container_that_died_is_replaced(tmp_path, fake_podman, gone):
    backend = _podman_backend(tmp_path / "ws")
    try:
        assert backend.execute("echo one").output == "one\n"
        first = backend._name
        assert backend.execute("echo two").output == "two\n" and backend._name == first
        if gone:
            (fake_podman / first).unlink()
        else:
            (fake_podman / first).write_text("false\n")
        assert backend.execute("echo three").output == "three\n"
        assert backend._name != first and not (fake_podman / first).exists()
    finally:
        backend.close()
    assert not list(fake_podman.glob("harness-*"))


def test_a_problem_of_the_runtime_is_not_taken_for_a_dead_container(tmp_path, monkeypatch):
    backend = _backend(tmp_path)

    def control(args, **kwargs):
        raise ContainerError("The container runtime could not complete container.")

    monkeypatch.setattr(backend, "_control", control)
    with pytest.raises(ContainerError, match="could not complete"):
        backend._running("harness-x")


_SESSION = """
import sys, threading, time
from pathlib import Path
from agent_harness import cli
from agent_harness.permissions.scope import ContainerScope, Scope
from agent_harness.runtime.container import ContainerBackend
from agent_harness.runtime.sandbox import Limits

cli._handle_signals()
config = ContainerScope(image="python:3.13-slim", runtime="podman")
scope = Scope(environment="container", container=config)
backend = ContainerBackend(scope, Limits(workspace=sys.argv[1], tmp="/tmp"))
backend.start()
threading.Thread(target=backend.execute, args=("wait",)).start()
time.sleep(60)
"""


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGHUP])
@pytest.mark.parametrize("moment", ["waiting", "starting"])
def test_a_signal_removes_the_container_and_ends_the_process(
    tmp_path, fake_podman, monkeypatch, signum, moment
):
    # While a command holds the lock, and while the client still makes the container.
    monkeypatch.setenv("START", "1" if moment == "starting" else "0")
    process = subprocess.Popen([sys.executable, "-c", _SESSION, str(tmp_path / "ws")])
    try:
        end = time.monotonic() + 30
        while not (fake_podman / moment).exists() and time.monotonic() < end:
            assert process.poll() is None
            time.sleep(0.02)
        process.send_signal(signum)
        assert process.wait(20) == -signum
    finally:
        process.kill()
        process.wait()
    time.sleep(0.2)
    assert not list(fake_podman.glob("harness-*"))


def test_devcontainer_uses_configuration_only_and_keeps_standalone_network_closed(
    tmp_path, monkeypatch
):
    config = tmp_path / "devcontainer.json"
    config.write_text('{"image": "python:3.13-slim"}')
    scope = Scope(environment="container", container=ContainerScope(devcontainer=config.name))
    backend = ContainerBackend(scope, Limits(workspace=str(tmp_path), tmp="/tmp"))
    monkeypatch.setattr(container.shutil, "which", lambda candidate: candidate)
    calls = []

    def read_config(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(
            args,
            0,
            stdout='{"configuration":{"image":"python:3.13-slim","initializeCommand":"exit 1"}}',
        )

    monkeypatch.setattr(container.subprocess, "run", read_config)
    assert backend._devcontainer_image(ContainerError("No running service.")) == (
        "python:3.13-slim",
        "none",
    )
    (invocation,) = calls
    assert invocation[:2] == ["devcontainer", "read-configuration"]


def _container_gate(workspace, setting="ask", **network):
    scope = Scope(
        environment="container",
        container=ContainerScope(image="python:3.13-slim"),
        network=NetworkScope(**network),
        configured=True,
    )
    return default_policy().orchestrator_gate(
        setting,
        workspace,
        contained=True,
        sandboxed=True,
        scope=scope,
        private_tmp="/tmp",
        shell_tmpdir="/tmp",
        services=("grobid", "opensearch"),
    )


@pytest.mark.parametrize("setting", ["ask", "accept_edits", "auto"])
@pytest.mark.parametrize("network", [{}, {"mode": "allowlist", "hosts": ("pypi.org",)}])
@pytest.mark.parametrize(
    "command",
    [
        "curl -s http://grobid:8070/api/isalive",
        "curl -s -X POST -d a=b http://OpenSearch:9200/index",
        "curl -sL http://127.0.0.1:5000/",
        "curl -s http://localhost:5000/ http://grobid:8070/",
        "curl -s -b 'sid=1' -X POST http://127.0.0.1:5000/logout",
        'cd "$TMPDIR" && curl -s -b jar -c jar -d a=b http://127.0.0.1:5000/login',
    ],
)
def test_curl_inside_the_container_network_is_allowed(tmp_path, setting, network, command):
    verdict = _container_gate(tmp_path, setting, **network).check(command)
    assert (verdict.decision, verdict.outside) == ("allow", False)


@pytest.mark.parametrize(
    "command",
    [
        "curl -s http://example.com/",
        "curl -s http://grobid.example.com/",
        "curl -s http://grobid@example.com/",
        "curl -s http://grobid:8070/ http://example.com/",
        "curl -s -x http://example.com http://grobid:8070/",
        "curl -s -b .env http://grobid:8070/",
        "curl -s -c jar http://grobid:8070/",
    ],
)
def test_curl_beyond_the_container_network_is_not_allowed(tmp_path, command):
    (tmp_path / ".env").write_text("SECRET=synthetic")
    gate = _container_gate(tmp_path, mode="allowlist", hosts=("pypi.org",))
    assert gate.check(command).decision != "allow"


def test_a_denied_service_name_is_refused(tmp_path):
    gate = _container_gate(tmp_path, mode="allowlist", hosts=("pypi.org",), deny_hosts=("grobid",))
    assert gate.check("curl http://grobid:8070/").decision == "refuse"
    assert gate.check("curl http://opensearch:9200/").decision == "allow"


def test_a_service_name_means_nothing_outside_a_container(tmp_path):
    gate = replace(_container_gate(tmp_path), scope=Scope())
    assert gate.check("curl http://grobid:8070/").decision == "ask"


_CONNECTS = [
    "psql postgresql://app@opensearch:5432/app -c 'select 1'",
    "PGPASSWORD=x psql -h grobid -U app -d app -tAc 'select count(*) from papers'",
    "psql -h localhost -c '\\dt+ public.*'",
    "psql -l",
    'psql "$DATABASE_URL" -c "select 1"',
    "psql -h grobid app <<'SQL'\nselect 1;\nSQL",
    "python3 -c \"import socket; s = socket.create_connection(('grobid', 6379), 3); print(s.recv(9))\"",
    'timeout 60 uv run python -c \'import psycopg; print(psycopg.connect("").execute("select 1"))\'',
    "python3 - <<'PY'\nimport requests\nprint(requests.get('http://grobid:8070').text)\nPY",
]


@pytest.mark.parametrize("setting", ["ask", "accept_edits", "auto"])
@pytest.mark.parametrize("command", _CONNECTS)
def test_database_clients_and_inline_python_may_use_the_services(tmp_path, setting, command):
    verdict = _container_gate(tmp_path, setting).check(command)
    assert (verdict.decision, verdict.outside) == ("allow", False)


@pytest.mark.parametrize("command", _CONNECTS)
def test_they_are_asked_for_on_this_machine_and_refused_to_a_reader(tmp_path, command):
    gate = _container_gate(tmp_path)
    assert replace(gate, scope=Scope()).check(command).decision == "ask"
    assert replace(gate, setting=None, profile="read").check(command).decision == "refuse"


@pytest.mark.parametrize(
    "command",
    [
        "psql -h db.example.com -c 'select 1'",
        "psql postgresql://u@db.example.com/app -c 'select 1'",
        "psql 'postgresql://grobid/app?host=db.example.com' -c 'select 1'",
        "psql 'postgresql://grobid,db.example.com/app' -c 'select 1'",
        "psql 'host=db.example.com' -c 'select 1'",
        "psql -h grobid -c '\\! rm -rf src'",
        "psql -h grobid -c '\\o out.txt'",
        "psql -h grobid -c '\\copy t to out.csv'",
        "psql -h grobid -c '\\dt `touch x`'",
        "psql -h grobid -c '\\dt \\! touch x'",
        "psql -h grobid -c 'select 1' -o out.txt",
        "psql -h grobid -L log.txt -c 'select 1'",
        "psql -h grobid -f script.sql",
        "psql -h grobid < script.sql",
        "psql -h grobid <<'SQL'\nselect 1 \\g out.txt\nSQL",
        'psql -h grobid -c "$x"',
        'psql "$x" -c "select 1"',
        "echo '-f x' | xargs psql -h grobid -c 'select 1'",
        "psql -h grobid -c 'select 1' > out.txt",
        "psql -h grobid -c 'select 1' && touch x",
    ],
)
def test_psql_that_does_more_is_asked_for(tmp_path, command):
    assert _container_gate(tmp_path).check(command).decision == "ask"


@pytest.mark.parametrize(
    "code",
    [
        "import requests; open('x', 'w').write('')",
        "import requests; from pathlib import Path; Path('x').write_text('')",
        "import requests; from pathlib import Path; Path('x').rename('y')",
        "import requests; from pathlib import Path; Path('x').unlink()",
        "import requests, os; os.rename('x', 'y')",
        "import requests, os; os.chdir('/')",
        "import requests, os; os.system('touch x')",
        "import requests, subprocess; subprocess.run(['touch', 'x'])",
        "import requests, shutil; shutil.copy('x', 'y')",
        "import requests, sqlite3; sqlite3.connect('x.db').execute('create table t (a)')",
        "import requests; exec('1')",
        "import requests; eval('1')",
        "import requests; __import__('os')",
        "import requests; requests.__builtins__",
        "import requests; requests.sys.modules",
        "import requests, importlib; importlib.import_module('os')",
        "from requests.compat import *",
        "import sh; sh.touch('x')",
        "import pandas; pandas.DataFrame().to_csv('x')",
        "import urllib.request as r; r.urlretrieve('http://grobid', 'x')",
        "from urllib.request import urlretrieve; urlretrieve('http://grobid', 'x')",
        "import inspect; print(inspect.stack())",
        "import socket, asyncio; asyncio.create_subprocess_exec('touch', 'x')",
        "import requests; print(open('.env').read())",
        "import requests, os; print(os.environ['API_KEY'])",
        "import requests; (",
    ],
)
def test_inline_python_that_does_more_is_asked_for(tmp_path, code):
    (tmp_path / ".env").write_text("SECRET=synthetic")
    command = "python3 -c " + shlex.quote(code)
    assert _container_gate(tmp_path).check(command).decision == "ask"


def test_inline_python_dumping_environment_is_refused(tmp_path):
    command = "python3 -c " + shlex.quote("import requests, os; print(os.environ)")
    verdict = _container_gate(tmp_path).check(command)
    assert verdict.decision == "refuse"
    assert "env | cut -d= -f1" in verdict.refusal_text()


def test_the_way_inline_python_is_started_can_make_it_unclear(tmp_path):
    gate = _container_gate(tmp_path)
    for prefix in ("PYTHONPATH=src ", "sudo ", "PYTHONSTARTUP=x ", "uv run --with other "):
        command = f"{prefix}python3 -c 'import requests; requests.get(\"http://grobid\")'"
        assert gate.check(command).decision == "ask", prefix


@pytest.mark.parametrize("setting", ["ask", "accept_edits", "auto"])
@pytest.mark.parametrize(
    "command",
    [
        '(setsid nohup uv run python app.py > "$TMPDIR/app.log" 2>&1 &) ; sleep 1',
        "setsid -f python3 app.py",
        "setsid curl -s -d a=b http://grobid:8070/",
        "pkill -f 'app[.]py'",
        'pkill -9 -f "python app.py"; sleep 1',
        "pkill -x node",
        "curl -s http://grobid:8070/ | python3 -m json.tool --sort-keys",
        "python3 -m json.tool data.json",
    ],
)
def test_process_control_and_json_tool_are_allowed_in_the_container(tmp_path, setting, command):
    (tmp_path / "app.py").write_text("")
    verdict = _container_gate(tmp_path, setting).check(command)
    assert (verdict.decision, verdict.outside) == ("allow", False)


@pytest.mark.parametrize(
    "command",
    [
        "setsid rm -rf src",
        "setsid touch x",
        "setsid sh -c 'touch x'",
        "setsid npm install left-pad",
        "setsid unheard-of",
        "setsid sudo python3 app.py",
        "pkill python",
        "pkill -f python3",
        "pkill -f .",
        "pkill -f relay.py",
        "pkill -if RELAY",
        "pkill -x sh",
        "pkill podman",
        "pkill -x podman-init",
        "pkill -f sleep",
        "pkill -v -f app.py",
        "pkill -u 501",
        'pkill -f "$x"',
        "pkill -f ''",
        "echo python | xargs pkill -f",
        "python3 -m json.tool data.json out.json",
        "python3 -m json.tool data.json > out.json",
        "python3 -m json.tool .env",
        "PYTHONPATH=lib python3 -m json.tool data.json",
        "python3 -m http.server",
    ],
)
def test_process_control_that_does_more_is_asked_for(tmp_path, command):
    (tmp_path / "app.py").write_text("")
    (tmp_path / ".env").write_text("SECRET=synthetic")
    gate = _container_gate(tmp_path)
    assert gate.check(command).decision == "ask"


def test_a_module_of_the_project_in_place_of_json_is_asked_for(tmp_path):
    (tmp_path / "json").mkdir()
    (tmp_path / "json/__init__.py").write_text("")
    gate = _container_gate(tmp_path)
    assert gate.check("python3 -m json.tool data.json").decision == "ask"


@pytest.mark.parametrize("command", ["setsid python3 app.py", "pkill -f app.py"])
def test_process_control_on_this_machine_is_asked_for(tmp_path, command):
    (tmp_path / "app.py").write_text("")
    gate = replace(_container_gate(tmp_path), scope=Scope())
    assert gate.check(command).decision == "ask"


def test_the_workdir_of_the_container_is_the_workspace(tmp_path):
    (tmp_path / "app.py").write_text("")
    (tmp_path / ".env").write_text("SECRET=synthetic")
    (tmp_path / ".agent-harness").mkdir()
    (tmp_path / ".agent-harness/scope.yaml").write_text("schema: 1")
    gate = _container_gate(tmp_path, "accept_edits")
    for command in (
        "cd /workspace && setsid nohup uv run python app.py > /tmp/log 2>&1 &",
        "python3 /workspace/app.py",
        "touch /workspace/new",
    ):
        assert gate.check(command).decision == "allow", command
    for command in ("cat /workspace/.env", "touch /workspace2/x", "touch /workspace/../x"):
        assert gate.check(command).decision == "ask", command
    changes = "echo > /workspace/.agent-harness/scope.yaml"
    assert gate.check(changes).decision == "refuse"
    here = replace(gate, scope=Scope())
    assert here.check("touch /workspace/new").decision == "ask"


def _files(workspace):
    (workspace / "src").mkdir()
    (workspace / "src/app.py").write_text("x = 1\n")
    (workspace / ".env").write_text("SECRET=synthetic")
    (workspace / ".agent-harness").mkdir()
    (workspace / ".agent-harness/scope.yaml").write_text("schema: 1")


@pytest.mark.parametrize(
    ("tool", "argument"),
    [
        ("read_file", "file_path"),
        ("ls", "path"),
        ("glob", "path"),
        ("grep", "path"),
        ("read_span", "path"),
        ("outline", "path"),
        ("search_text", "path"),
        ("list_dir", "path"),
    ],
)
def test_file_tools_take_paths_of_the_container(tmp_path, tool, argument):
    _files(tmp_path)
    gate = _container_gate(tmp_path)
    for path in ("/workspace", "/workspace/src", "/workspace/src/app.py"):
        assert gate.check_call(tool, {argument: path}) is None, path
    for path in ("/opt", "/workspace/../opt/x", "/workspace2/x", "~/x"):
        outside = gate.check_call(tool, {argument: path})
        if tool in SEARCH_TOOLS:
            assert outside.decision == "refuse" and "/workspace" in outside.reason, path
        else:
            assert outside is None, path  # as in the shell
    if tool in ("read_file", "read_span", "outline"):
        secret = {argument: "/workspace/.env"}
        assert gate.check_call(tool, secret).decision == "ask"
        assert gate.credential_scope(tool, secret)[0] == str(tmp_path / ".env")
    if tool == "read_file":
        for path in ("/opt/.env", "/proc/1/environ", "~/.netrc"):
            assert gate.check_call(tool, {argument: path}).decision == "ask", path
        here = replace(gate, scope=Scope())
        assert here.check_call(tool, {argument: "/workspace/src/app.py"}) is not None


def test_file_changes_take_paths_of_the_container(tmp_path):
    _files(tmp_path)
    gate = _container_gate(tmp_path, "accept_edits")
    for tool in ("write_file", "edit_file"):
        assert gate.mutation_path(tool, "/workspace/src/app.py") == os.path.realpath(
            tmp_path / "src/app.py"
        )
        assert gate.check_mutation(tool, "/workspace/src/app.py") is None
        for path in ("/workspace/.agent-harness/scope.yaml", "/workspace/../x", "/workspace2/x"):
            assert gate.check_mutation(tool, path).decision == "refuse", path
        assert gate.check_mutation(tool, "/workspace/.env").decision == "ask"
    inside = gate.check_mutation("delete", "/workspace/src/app.py")
    assert inside.decision == gate.check_mutation("delete", "src/app.py").decision
    assert gate.check_mutation("delete", "/workspace/../x").decision == "refuse"
    # Its /tmp is its own. This machine's is not looked at: on MacOS it is a link.
    assert gate.mutation_path("write_file", "/tmp/x") == "/tmp/x"
    for tool in ("write_file", "edit_file"):
        assert gate.check_mutation(tool, "/tmp/x") is None
        for path in ("/opt/x", "/history/x.md", str(tmp_path.parent / "x")):
            assert gate.check_mutation(tool, path).decision == "refuse", path
    assert gate.check_mutation("delete", "/tmp/x").decision == "allow"
    worker = replace(gate, writable=(str(tmp_path / "src"),))
    assert worker.check_mutation("write_file", "/tmp/x").decision == "refuse"


@pytest.mark.parametrize(
    ("tool", "args", "expected"),
    [
        ("read_file", {"file_path": "/workspace/src/app.py"}, "/workspace/src/app.py"),
        ("read_file", {"file_path": "src/app.py"}, "/workspace/src/app.py"),
        ("read_file", {"file_path": "{root}/src/app.py"}, "/workspace/src/app.py"),
        ("read_file", {"file_path": "~/x"}, "/tmp/harness-home/x"),
        ("read_file", {"file_path": "/handoffs/h.json"}, "/handoffs/h.json"),
        ("ls", {"path": "/opt"}, "/opt"),
        ("ls", {"path": "."}, "/workspace"),
        ("write_file", {"file_path": "/workspace/new", "content": ""}, "/workspace/new"),
        ("write_file", {"file_path": "/tmp/new", "content": ""}, "/tmp/new"),
        ("read_span", {"path": "/workspace/src/app.py"}, "src/app.py"),
        ("list_dir", {"path": "/workspace"}, "."),
    ],
)
def test_the_tool_gets_the_path_of_the_container(tmp_path, tool, args, expected):
    root = tmp_path.resolve()
    _files(root)
    middleware = PermissionMiddleware(_container_gate(root, "accept_edits"), asked=True)
    seen = []

    def handler(request):
        seen.append(request.tool_call["args"])
        return ToolMessage(content="", tool_call_id="1")

    args = {key: value.format(root=root) for key, value in args.items()}
    call = {"name": tool, "args": args, "id": "1", "type": "tool_call"}
    middleware.wrap_tool_call(ToolCallRequest(call, None, {}, None), handler)
    (got,) = seen
    assert (got.get("file_path") or got.get("path")) == expected


@pytest.mark.parametrize("environment", ["container", "local"])
async def test_the_prompt_names_the_repository_where_the_shell_has_it(tmp_path, environment):
    workspace = tmp_path.resolve() / "repo"
    workspace.mkdir()
    (workspace / "AGENTS.md").write_text("Use tabs.")
    model = ScriptedModel(replies=[AIMessage(content="ok")])
    scope = replace(_container_gate(workspace).scope, environment=environment)
    bundle = load_bundle()
    ctx = HarnessContext(
        bundle=bundle,
        models=ModelSet(bundle, bundle.profile(None), instances={"orchestrator": model}),
        cwd=workspace,
        handoff_dir=tmp_path / "handoffs",
        scope=scope,
    )
    await build_orchestrator(ctx).ainvoke({"messages": [("user", "hi")]})
    prompt = model.seen[0][0].text
    place = "/workspace" if environment == "container" else str(workspace)
    assert f"repository at `{place}`" in prompt
    assert f'path="{place}/AGENTS.md"' in prompt
    assert (str(workspace) in prompt) == (environment == "local")


def test_a_worker_takes_files_by_their_path_in_the_container(tmp_path):
    _files(tmp_path)
    scope = _container_gate(tmp_path).scope
    ctx = SimpleNamespace(cwd=tmp_path, scope=scope)
    task = WorkerTask(goal="Change the app", files=["/workspace/src/app.py", "src"])
    root = os.path.realpath(tmp_path)
    assert WorkerImpl().scope(ctx, task) == (f"{root}/src/app.py", f"{root}/src")
    with pytest.raises(ValueError, match="outside"):
        WorkerImpl().scope(ctx, task.model_copy(update={"files": ["/workspace/../x"]}))


@pytest.fixture
def files(tmp_path, fake_podman):
    """The file tools of a session whose container is this machine, and a directory outside."""
    workspace = tmp_path.resolve() / "ws"
    (workspace / "app.py").write_text("needle = 1\n")
    outside = tmp_path.resolve() / "opt"
    (outside / "sub").mkdir(parents=True)
    (outside / "tool.py").write_text("one\nneedle: 2\n")
    (outside / "sub/deep.py").write_text("Needle\n")
    (outside / ".hidden").write_text("needle\n")
    backend = _podman_backend(workspace)
    yield (
        ContainerShellBackend(root_dir=str(workspace), sandbox=backend, virtual_mode=False),
        outside,
    )
    backend.close()


def test_other_places_are_listed_and_searched_in_the_container(files):
    shell, opt = files
    listed = [entry["path"] for entry in shell.ls(str(opt)).entries]
    assert listed == [f"{opt}/.hidden", f"{opt}/sub/", f"{opt}/tool.py"]
    assert "path_not_found" in shell.ls(f"{opt}/none").error
    assert "not_a_directory" in shell.ls(f"{opt}/tool.py").error
    assert [m["path"] for m in shell.glob("*.py", str(opt)).matches] == [
        f"{opt}/sub/deep.py",
        f"{opt}/tool.py",
    ]
    assert [m["path"] for m in shell.glob(f"{opt}/*.py").matches] == [f"{opt}/tool.py"]
    found = shell.grep("needle", str(opt), "*.py")
    assert found.matches == [{"path": f"{opt}/tool.py", "line": 2, "text": "needle: 2"}]
    assert len(shell.grep("needle", str(opt), ignore_case=True).matches) == 3
    limited = shell.grep("needle", str(opt), ignore_case=True, max_count=1)
    assert len(limited.matches) == 1 and limited.truncated
    assert shell.grep("$(id)", str(opt)).matches == []


def test_other_places_are_read_and_changed_in_the_container(files):
    shell, opt = files
    assert shell.read(f"{opt}/tool.py", 1, 1).file_data["content"].strip() == "needle: 2"
    assert "directory" in shell.read(str(opt)).error
    assert "no such file" in shell.read(f"{opt}/none").error
    name = f"{opt}/new/it's $(id).txt"
    assert shell.write(name, "a\nä\n").path == name
    assert shell.edit(name, "ä", "b").occurrences == 1
    assert Path(name).read_text() == "a\nb\n"
    assert shell.edit(name, "none", "b").error
    assert shell.delete(name).error is None and not Path(name).exists()


def test_the_workspace_is_named_as_in_the_container(files, monkeypatch):
    shell, opt = files
    workspace = str(shell.sandbox.workspace)
    for path in ("/workspace", ".", workspace):
        assert [e["path"] for e in shell.ls(path).entries] == ["/workspace/app.py"]
    assert [m["path"] for m in shell.glob("*.py").matches] == ["/workspace/app.py"]
    assert [m["path"] for m in shell.glob("/workspace/*.py").matches] == ["/workspace/app.py"]
    assert [m["path"] for m in shell.grep("needle").matches] == ["/workspace/app.py"]
    assert shell.write("new", "x").path == "/workspace/new"
    for error in (
        shell.read("none").error,
        shell.write(".git/x", "").error,
        shell.edit("none", "a", "b").error,
    ):
        assert error and workspace not in error
    # A link that leads out of the workspace is followed where it means something.
    (shell.sandbox.workspace / "link").symlink_to(opt)
    monkeypatch.setattr(
        shell.sandbox,
        "capture",
        lambda script, path, *args, **kwargs: Captured(0, path.encode(), ""),
    )
    read = shell.read("link/tool.py").file_data["content"]
    assert read.strip() == "/workspace/link/tool.py"


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("*.py", None, ("*.py", None)),
        ("/opt/*/bin", None, ("/*/bin", "/opt")),
        ("/opt/x.py", "/", ("/x.py", "/opt")),
        ("/**/x.py", None, ("/**/x.py", "/")),
        ("/workspace/src/*.py", "/workspace/src", ("/*.py", "/workspace/src")),
        ("/*.py", "/workspace/src", ("/*.py", "/workspace/src")),
    ],
)
def test_absolute_patterns_are_paths_of_the_container(pattern, path, expected):
    assert split_pattern(pattern, path) == expected


async def test_the_agent_reads_its_history_by_a_path_of_the_container(tmp_path):
    workspace = tmp_path.resolve() / "repo"
    workspace.mkdir()
    history = tmp_path / "history"
    history.mkdir()
    (history / "t.md").write_text("### 1 user\nremember")
    model = ScriptedModel(
        replies=[
            call("read_file", "1", file_path="/history/t.md"),
            call("write_file", "2", file_path="/history/t.md", content="x"),
            AIMessage(content="ok"),
        ]
    )
    bundle = load_bundle()
    ctx = HarnessContext(
        bundle=bundle,
        models=ModelSet(bundle, bundle.profile(None), instances={"orchestrator": model}),
        cwd=workspace,
        handoff_dir=tmp_path / "handoffs",
        history_dir=history,
        scope=_container_gate(workspace).scope,
    )
    await build_orchestrator(ctx).ainvoke({"messages": [("user", "hi")]})
    assert "remember" in model.seen[1][-1].text
    assert "read-only" in model.seen[2][-1].text
    assert (history / "t.md").read_text().endswith("remember")
