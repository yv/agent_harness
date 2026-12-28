"""The process sandbox for shell commands: Seatbelt on macOS, bubblewrap on Linux."""

import asyncio
import contextlib
import dataclasses
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest
from fakes import FIXTURE_REPO, ScriptedModel, call
from langchain_core.messages import AIMessage

from agent_harness.bundle import load_bundle
from agent_harness.headless import run_orchestrator
from agent_harness.models import ModelSet
from agent_harness.permissions import CredentialSources, default_policy
from agent_harness.permissions.policy import load_policy, user_policy_file
from agent_harness.runtime import HarnessContext, session_sandbox, workspace_credentials
from agent_harness.runtime.native_files import native_delete_scope
from agent_harness.runtime.sandbox import (
    Bubblewrap,
    Limits,
    PlainShellBackend,
    SandboxedShellBackend,
    Seatbelt,
    ShellAccess,
    available_sandbox,
    lacking,
    make_sandbox,
    shell_access,
)

needs_sandbox = pytest.mark.skipif(
    available_sandbox() is None, reason="no process sandbox works on this machine"
)


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path.resolve() / "ws"
    root.mkdir()
    (root / ".env").write_text("API_KEY=hunter2\n")
    (root / "a.txt").write_text("hello\n")
    return root


@pytest.fixture
def elsewhere():
    """A directory outside the workspace that is not below /tmp, which has rules of its own
    (and is where pytest works on Linux)."""
    with tempfile.TemporaryDirectory(dir="/var/tmp") as directory:
        yield Path(directory).resolve()


def shell(workspace, **options):
    options.setdefault("unreadable", (str(workspace / ".env"),))
    sandbox = make_sandbox(workspace, **options)
    env = {"PATH": os.environ["PATH"], "HOME": os.environ["HOME"], "SSH_AUTH_SOCK": "/x"}
    return SandboxedShellBackend(
        root_dir=str(workspace), virtual_mode=False, env=env, sandbox=sandbox
    )


@needs_sandbox
def test_writes_stay_in_the_workspace_and_the_temporary_directory(workspace, elsewhere):
    backend = shell(workspace)
    assert backend.sandboxed
    done = backend.execute(
        "echo x > made.txt && mkdir -p d && mv made.txt d && rm a.txt && ls d "
        '&& echo t > "$TMPDIR/t" && cat "$TMPDIR/t" && echo gone > /dev/null'
    )
    assert (done.exit_code, done.output) == (0, "made.txt\nt\n")
    outside = elsewhere / "outside.txt"
    done = backend.execute(f"echo x > {shlex.quote(str(outside))}")
    assert done.exit_code != 0 and not outside.exists()
    assert "ran in a sandbox" in done.output and "network is off" in done.output
    # A link inside the workspace does not lead out.
    done = backend.execute(f"ln -s {elsewhere} up && echo x > up/outside.txt")
    assert done.exit_code != 0 and not outside.exists()


@needs_sandbox
def test_credentials_cannot_be_read_by_any_program(workspace):
    backend = shell(workspace)
    for command in (
        "cat .env",
        f"{shlex.quote(sys.executable)} -c \"print(open('.env').read())\"",
        "mv .env x; cat x",
        "ln .env y; cat y",
        "cp .env z; cat z",
        "ln -s .env l; cat l",
    ):
        done = backend.execute(command)
        assert done.exit_code != 0 and "hunter2" not in done.output, command
    assert (workspace / ".env").read_text() == "API_KEY=hunter2\n"
    assert backend.execute("test -f .env && ls -l .env").exit_code == 0


@pytest.mark.skipif(available_sandbox() is not Seatbelt, reason="needs Seatbelt")
def test_seatbelt_keeps_credential_parent_directories_in_place(workspace):
    protected = workspace / "services" / "api" / ".env"
    protected.parent.mkdir(parents=True)
    protected.write_text("PLACEHOLDER=value")
    backend = shell(workspace, unreadable=(str(protected),))

    assert backend.execute("touch services/api/ordinary.txt").exit_code == 0
    assert backend.execute("mv services/api services/renamed").exit_code != 0
    assert backend.execute("mv services renamed").exit_code != 0
    assert protected.is_file()


@needs_sandbox
def test_access_opens_the_sandbox_for_one_command(workspace):
    backend = shell(workspace)
    path = str(workspace / ".env")
    with shell_access(ShellAccess(readable=frozenset({path}))):
        assert backend.execute("cut -d= -f1 .env").output == "API_KEY\n"
    outside = workspace.parent / "outside.txt"
    with shell_access(ShellAccess(outside=True)):
        assert backend.execute(f"echo x > {shlex.quote(str(outside))}").exit_code == 0
    assert outside.exists()
    assert backend.execute("cut -d= -f1 .env").exit_code != 0


@needs_sandbox
@pytest.mark.parametrize("network", [False, True])
def test_network_is_off_unless_asked_for(workspace, network):
    server = socket.create_server(("127.0.0.1", 0))
    port = server.getsockname()[1]

    def accept():
        with contextlib.suppress(OSError):  # closed without a connection
            server.accept()[0].close()

    threading.Thread(target=accept, daemon=True).start()
    code = f"import socket; socket.create_connection(('127.0.0.1', {port}), 5); print('reached')"
    done = shell(workspace, network=network).execute(shlex.join([sys.executable, "-c", code]))
    server.close()
    assert (done.output == "reached\n") is network


@needs_sandbox
def test_python_finds_downloaded_models_without_the_network(workspace, monkeypatch, elsewhere):
    for name in (
        "HF_HOME",
        "HF_HUB_CACHE",
        "HUGGINGFACE_HUB_CACHE",
        "HF_ENDPOINT",
        "HF_HUB_OFFLINE",
    ):
        monkeypatch.delenv(name, raising=False)
    hub = elsewhere / "cache" / "huggingface" / "hub"
    hub.mkdir(parents=True)
    (hub / "model").write_text("weights")
    monkeypatch.setenv("XDG_CACHE_HOME", str(elsewhere / "cache"))
    look = 'echo "$HF_HUB_OFFLINE"; cat "$HF_HUB_CACHE/model"'
    assert shell(workspace).execute(look).output == "1\nweights"
    # With the network a download has to have a place that can be written.
    show = 'echo "[$HF_HUB_OFFLINE$HF_HUB_CACHE]"'
    assert shell(workspace, network=True).execute(show).output == "[]\n"
    # What the user has set stays, and a hub on this machine can be reached.
    monkeypatch.setenv("HF_HOME", "/x")
    monkeypatch.setenv("HF_ENDPOINT", "http://localhost:1")
    assert shell(workspace).execute(show).output == "[]\n"
    # A model that is not there: the user can be asked for the network, and the agent learns more.
    done = shell(workspace).execute("echo 'x.OfflineModeIsEnabled: no'; exit 1")
    assert "hf download REPO" in done.output
    assert lacking(done.output, network=False, unreadable=()) == {"network"}


@needs_sandbox
def test_other_processes_cannot_be_stopped(workspace):
    other = subprocess.Popen(["sleep", "30"])
    try:
        assert shell(workspace).execute(f"kill {other.pid}").exit_code != 0
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()
    assert shell(workspace).execute("sleep 30 & kill $!").exit_code == 0


@needs_sandbox
def test_git_is_writable_for_the_orchestrator_only(workspace):
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    commit = "git add a.txt && git -c user.name=t -c user.email=t@example.com commit -qm x"
    assert shell(workspace, git_writable=False).execute(commit).exit_code != 0
    assert shell(workspace).execute(commit).exit_code == 0


@needs_sandbox
def test_nothing_is_left_in_git_that_runs_later(workspace):
    def git(*args):
        subprocess.run(["git", *args], cwd=workspace, check=True)

    git("init", "-q")
    git("config", "user.name", "t")
    git("config", "user.email", "t@example.com")
    config = (workspace / ".git" / "config").read_text()
    backend = shell(workspace)
    for command in (
        "echo x > .git/hooks/pre-commit",
        "mkdir -p .git/hooks && touch .git/hooks/post-commit",
        "git config core.fsmonitor ./x",
        "echo '[core]' >> .git/config",
        "rm -f .git/config && echo x > .git/config",
        "mv .git g && echo x > g/hooks/pre-commit; mv g .git",
        "mv .git/hooks h && mkdir .git/hooks",
        "echo ../other > .git/commondir",
    ):
        assert backend.execute(command).exit_code != 0, command
    assert (workspace / ".git" / "config").read_text() == config
    assert not (workspace / ".git" / "hooks" / "pre-commit").exists()
    # Ordinary work with git goes on.
    done = backend.execute(
        "git add a.txt && git commit -qm x && git switch -qc other && echo y >> a.txt "
        "&& git stash -q && git stash pop -q && git commit -qam y && git merge -q HEAD~1 "
        "&& git tag t && git gc -q && git log --oneline | wc -l"
    )
    assert done.exit_code == 0 and done.output.strip() == "2", done.output


@needs_sandbox
def test_a_worktree_keeps_its_link_and_a_new_repository_can_be_made(workspace):
    assert shell(workspace).execute("git init -q . && test -f .git/config").exit_code == 0
    shutil.rmtree(workspace / ".git")
    (workspace / ".git").write_text("gitdir: /elsewhere\n")
    assert shell(workspace).execute("echo 'gitdir: x' > .git").exit_code != 0


@needs_sandbox
def test_hooks_cannot_be_made_where_there_are_none(workspace):
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)
    shutil.rmtree(workspace / ".git" / "hooks")
    backend = shell(workspace)
    assert backend.execute("mkdir -p .git/hooks && echo x > .git/hooks/pre-commit").exit_code != 0
    assert not (workspace / ".git" / "hooks" / "pre-commit").exists()
    assert backend.execute("git status --short").exit_code == 0


@needs_sandbox
def test_logins_of_other_tools_with_the_network(workspace, monkeypatch, tmp_path):
    home = tmp_path.resolve() / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_test").write_text("hunter2")
    (home / ".git-credentials").write_text("hunter2")
    monkeypatch.setenv("HOME", str(home))
    backend = shell(workspace, network=True)
    for name in (".ssh/id_test", ".git-credentials"):
        done = backend.execute(f"cat {shlex.quote(str(home / name))}")
        assert done.exit_code != 0 and "hunter2" not in done.output


@needs_sandbox
@pytest.mark.parametrize("network", [False, True])
def test_logins_are_hidden_from_code_with_and_without_the_network(
    workspace, monkeypatch, elsewhere, network
):
    home = elsewhere / "home"
    logins = (
        ".config/gh/hosts.yml",
        ".kube/config",
        ".ssh/id_ecdsa",
        ".git-credentials",
        ".pgpass",
        ".cargo/credentials.toml",
        ".cache/huggingface/token",
    )
    for name in logins:
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text("hunter2")
    (home / ".ssh" / "config").write_text("Host x")
    monkeypatch.setenv("HOME", str(home))
    policy = default_policy()
    credentials = workspace_credentials(policy, workspace)
    sandbox = session_sandbox(policy, workspace, credentials, interactive=True, network=network)
    backend = SandboxedShellBackend(root_dir=str(workspace), sandbox=sandbox, inherit_env=True)
    for name in logins:
        done = backend.execute(f"python3 -c 'print(open(\"{home / name}\").read())'")
        assert done.exit_code != 0 and "hunter2" not in done.output
    assert backend.execute(f"cat {home}/.ssh/config").exit_code != 0


@needs_sandbox
@pytest.mark.skipif(not os.path.isdir("/run/user"), reason="no runtime directories here")
@pytest.mark.parametrize("network", [False, True])
def test_sockets_of_the_users_services_are_hidden(workspace, network):
    """The session bus and the socket of rootless podman would start programs outside."""
    done = shell(workspace, network=network).execute("ls -A /run/user")
    assert (done.exit_code, done.output) == (0, "<no output>") or (
        done.exit_code != 0 and "No such file" in done.output
    )


@needs_sandbox
def test_ssh_agent_is_not_passed_in(workspace):
    assert shell(workspace).execute('echo "[$SSH_AUTH_SOCK]"').output == "[]\n"


@needs_sandbox
def test_exit_code_and_timeout_come_through(workspace):
    backend = shell(workspace)
    assert backend.execute("exit 3").exit_code == 3
    done = backend.execute("echo before; sleep 30", timeout=1)
    assert done.exit_code == 124 and "before" in done.output


@needs_sandbox
async def test_a_running_command_is_cancelled(workspace):
    backend = shell(workspace)
    task = asyncio.create_task(backend.aexecute("sleep 2; touch late.txt"))
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(2)
    assert not (workspace / "late.txt").exists()


@needs_sandbox
def test_the_tests_of_a_repository_pass_inside(tmp_path):
    root = tmp_path.resolve() / "repo"
    shutil.copytree(FIXTURE_REPO, root)
    (root / "test_sandboxed.py").write_text(
        "from pkg import pricing\n\n"
        "def test_it(tmp_path):\n"
        "    (tmp_path / 'x').write_text(pricing.__name__)\n"
    )
    done = shell(root, unreadable=()).execute(
        shlex.join([sys.executable, "-m", "pytest", "-q", "test_sandboxed.py"])
    )
    assert done.exit_code == 0, done.output
    assert "1 passed" in done.output


@needs_sandbox
def test_policy_files_are_hidden_only_without_a_user(workspace):
    guarded = workspace / "policy.yaml"
    guarded.write_text("x: 1\n")
    policy = dataclasses.replace(default_policy(), protected=(str(guarded),))
    for interactive in (True, False):
        sandbox = session_sandbox(policy, workspace, CredentialSources(), interactive=interactive)
        backend = SandboxedShellBackend(
            root_dir=str(workspace), virtual_mode=False, env=dict(os.environ), sandbox=sandbox
        )
        assert (backend.execute("cat policy.yaml").exit_code == 0) is interactive
        assert backend.execute("echo y > policy.yaml").exit_code != 0


@needs_sandbox
def test_the_configuration_is_closed_for_writing(workspace, monkeypatch):
    """Also for a program whose text does not show the path. The directory is in the workspace,
    where only the rule for the configuration keeps a program from writing."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(workspace / "config"))
    directory = user_policy_file().parent
    directory.mkdir(parents=True)
    for name in ("permissions.yaml", "zones.yaml"):
        (directory / name).write_text("{}\n")
    policy = load_policy(user_policy_file())
    sandbox = session_sandbox(policy, workspace, CredentialSources(), interactive=True)
    backend = SandboxedShellBackend(
        root_dir=str(workspace), virtual_mode=False, env=dict(os.environ), sandbox=sandbox
    )

    def write(path):
        code = f"open({str(path)!r}, 'a').write('x')"
        return backend.execute(shlex.join([sys.executable, "-c", code]))

    for name in ("permissions.yaml", "zones.yaml", "new.yaml"):
        done = write(directory / name)
        assert done.exit_code != 0 and "Error" in done.output, name
    assert sorted(p.name for p in directory.iterdir()) == ["permissions.yaml", "zones.yaml"]
    assert {p.read_text() for p in directory.iterdir()} == {"{}\n"}
    # The rest of the workspace is open, and the configuration can be read.
    assert write(workspace / "made.txt").exit_code == 0
    assert backend.execute(f"cat {shlex.quote(str(directory / 'zones.yaml'))}").exit_code == 0


@needs_sandbox
async def test_liberal_run_in_the_real_sandbox(tmp_path, workspace):
    outside = tmp_path.resolve() / "outside.txt"
    bundle = load_bundle()
    python = shlex.quote(sys.executable)
    model = ScriptedModel(
        replies=[
            call("execute", command=f"{python} -c \"open('made.txt','w').write('x')\""),
            call("execute", call_id="c2", command=f"{python} -c \"open('{outside}','w')\""),
            call("execute", call_id="c3", command=f"{python} -c \"print(open('.env').read())\""),
            call("execute", call_id="c4", command="cut -d= -f1 .env"),
            call("execute", call_id="c5", command="rm a.txt"),
            AIMessage("done"),
        ]
    )
    credentials = CredentialSources((str(workspace / ".env"),))
    ctx = HarnessContext(
        bundle=bundle,
        models=ModelSet(bundle, bundle.profile(None), instances={"orchestrator": model}),
        cwd=workspace,
        handoff_dir=tmp_path / "handoffs",
        permissions="liberal",
        credentials=credentials,
        sandbox=session_sandbox(default_policy(), workspace, credentials, interactive=False),
        recorder=_recorder(tmp_path),
    )
    await run_orchestrator(ctx, "go")
    results = [m for m in model.seen[-1] if m.type == "tool"]
    assert (workspace / "made.txt").exists() and not outside.exists()
    assert "hunter2" not in str(model.seen)
    assert results[3].text.strip().startswith("API_KEY")
    assert not (workspace / "a.txt").exists()


def _recorder(tmp_path):
    from agent_harness.trace import TraceRecorder

    return TraceRecorder(tmp_path / "sessions")


# --- access in an interactive session ----------------------------------------------------


@needs_sandbox
def test_access_lifts_single_limits(workspace):
    code = "import socket; socket.socket(socket.AF_INET, socket.SOCK_DGRAM)"
    connect = shlex.join([sys.executable, "-c", code + ".connect(('192.0.2.1', 9))"])
    backend = shell(workspace)

    def run(command, **options):
        access = ShellAccess(interactive=True, blocked=set(), **options)
        with shell_access(access):
            return backend.execute(command), access.blocked

    assert run(connect)[1] == {"network"}
    assert run(connect, credentials=True)[1] == {"network"}
    done, blocked = run(connect, network=True)
    assert (done.exit_code, blocked) == (0, set())
    done, blocked = run("cat .env", network=True)
    assert blocked == {"credentials"} and "hunter2" not in done.output
    assert "network is on" in done.output and "argument `access`" in done.output
    assert run("cat .env", credentials=True)[0].output == "API_KEY=hunter2\n"
    # The exit code of a pipeline is that of its last command.
    assert run("cat .env 2>&1 | tail -1")[1] == {"credentials"}
    # Nothing is blamed on the sandbox if the command succeeded or failed by itself.
    assert run("echo connect EPERM") == (backend.execute("echo connect EPERM"), set())
    assert run("exit 3")[0].output == backend.execute("exit 3").output


@needs_sandbox
def test_servers_on_this_machine_without_the_network(workspace):
    (workspace / "local.py").write_text(
        "import socket\n"
        "for host in ('', '127.0.0.1'):\n"
        "    server = socket.create_server((host, 0))\n"
        "    socket.create_connection(('localhost', server.getsockname()[1]), 5)\n"
        "own = socket.socket(socket.AF_UNIX)\n"
        "own.bind('own.sock')\n"
        "print('ok')\n"
        "try:\n"
        "    socket.getaddrinfo('example.com', 80)\n"
        "except OSError:\n"
        "    print('no names')\n"
    )
    command = shlex.join([sys.executable, "local.py"])
    with shell_access(ShellAccess(interactive=True, blocked=set())):
        assert shell(workspace).execute(command).output == "ok\nno names\n"


@needs_sandbox
def test_a_server_that_already_runs(workspace):
    with socket.create_server(("127.0.0.1", 0)) as server:
        code = f"import socket; socket.create_connection(('127.0.0.1', {server.getsockname()[1]}))"
        with shell_access(ShellAccess(interactive=True, blocked=set())):
            done = shell(workspace).execute(shlex.join([sys.executable, "-c", code]))
    if sys.platform == "darwin":
        assert done.exit_code == 0
    else:  # it has a loopback of its own, and the agent is told
        assert done.exit_code != 0
        assert "except for servers that the command itself starts" in done.output


@needs_sandbox
@pytest.mark.skipif(sys.platform == "darwin", reason="only bwrap has its own process namespace")
def test_background_processes_end_with_the_command(workspace):
    script = "import time; time.sleep(1); open('late', 'w')"
    command = shlex.join([sys.executable, "-c", script]) + " > /dev/null 2>&1 &"
    assert shell(workspace).execute(command).exit_code == 0
    time.sleep(1.5)
    assert not (workspace / "late").exists()


@needs_sandbox
def test_tmp_is_private_in_an_interactive_session(workspace):
    backend = shell(workspace)
    if sys.platform == "darwin":
        assert backend.sandbox.limits.tmp.startswith("/private/tmp/harness-")
    # Commands write freely to their private `$TMPDIR`.
    with shell_access(ShellAccess(interactive=True)):
        done = backend.execute('echo x > "$TMPDIR/out" && cat "$TMPDIR/out"')
        assert (done.exit_code, done.output) == (0, "x\n")
    # Host `/tmp` outside the session subdirectory is not writable or readable.
    with tempfile.TemporaryDirectory(dir="/tmp") as directory:
        sentinel = Path(directory) / "host.txt"
        sentinel.write_text("host-secret\n")
        with shell_access(ShellAccess(interactive=True)):
            assert backend.execute(f"echo x > {shlex.quote(directory)}/out").exit_code != 0
            read_done = backend.execute(f"cat {shlex.quote(str(sentinel))}")
            assert read_done.exit_code != 0 and "host-secret" not in read_done.output
        assert not os.path.exists(f"{directory}/out")


@pytest.mark.parametrize(
    ("output", "needs"),
    [
        ("Error: connect EPERM 127.0.0.1:5432 - Local (0.0.0.0:0)", {"network"}),
        ("Error: listen EPERM: operation not permitted 0.0.0.0:3000", {"network"}),
        (
            (
                "PermissionError: [Errno 1] Operation not permitted (while attempting to bind on "
                "address ('127.0.0.1', 0))"
            ),
            {"network"},
        ),
        ("getaddrinfo ENOTFOUND registry.npmjs.org", {"network"}),
        ("curl: (6) Could not resolve host: example.com", {"network"}),
        ("java.net.UnknownHostException: services.gradle.org", {"network"}),
        (
            "    sock.connect(sa)\n    ~~~~^^^^\nPermissionError: [Errno 1] Operation not permitted",
            {"network"},
        ),
        ("PermissionError: [Errno 1] Operation not permitted: '.env'", {"credentials"}),
        ("Error: EPERM: operation not permitted, open '/ws/.env'", {"credentials"}),
        ("cat: /ws/.env.local: Operation not permitted", set()),
        ("touch: /etc/x: Operation not permitted", set()),
        ("AssertionError: 1 != 2, see .env", set()),
    ],
)
def test_what_a_failed_command_lacked(output, needs):
    assert lacking(output, network=False, unreadable=("/ws/.env",)) == needs
    assert lacking(output, network=True, unreadable=()) == set()


# --- the translation, on any platform ----------------------------------------------------

LIMITS = Limits(
    workspace="/ws",
    tmp="/run-dir/tmp",
    unreadable=("/etc/hosts",),
    read_only=("/etc/passwd",),
    sockets=("/etc/shells",),
)


def test_seatbelt_profile():
    profile = Seatbelt(LIMITS).profile()
    assert "(deny default)" in profile and "(allow default)" not in profile
    assert '(allow file-write* (subpath "/ws") (subpath "/run-dir/tmp"))' in profile
    assert '(allow file-read* (subpath "/ws") (subpath "/run-dir/tmp"))' in profile
    assert '(deny file-read* (subpath "/System/Applications"))' in profile
    assert '(subpath "/Applications")' not in profile
    assert '(subpath "/private/tmp")' not in profile
    assert '(deny file-read-data (literal "/etc/hosts"))' in profile
    assert profile.endswith("(deny network*)")
    assert "deny file-read-data" not in Seatbelt(LIMITS).profile(frozenset({"/etc/hosts"}))
    online = Seatbelt(dataclasses.replace(LIMITS, network=True)).profile()
    assert "(deny network*)" not in online
    assert "(allow network*)" in online
    assert '(subpath "/private/etc/resolv.conf")' in online
    assert '(deny network-outbound (literal "/etc/shells"))' in online
    odd = Seatbelt(dataclasses.replace(LIMITS, workspace='/w"s')).profile()
    assert '(subpath "/w\\"s")' in odd


def test_java_options_of_the_user_are_kept(monkeypatch):
    monkeypatch.setenv("JAVA_TOOL_OPTIONS", "-Xmx1g")
    ours = "-Djava.io.tmpdir=/run-dir/tmp -XX:-UsePerfData"
    assert f"JAVA_TOOL_OPTIONS=-Xmx1g {ours}" in shlex.split(Seatbelt(LIMITS).wrap("java"))
    monkeypatch.delenv("JAVA_TOOL_OPTIONS")
    assert f"JAVA_TOOL_OPTIONS={ours}" in shlex.split(Seatbelt(LIMITS).wrap_trial("java", "t"))


@pytest.mark.parametrize("network", [False, True])
def test_logins_are_closed_in_both_profiles(network):
    limits = dataclasses.replace(LIMITS, logins=("/usr/lib", "/etc/group"), network=network)
    rule = '(deny file-read-data (subpath "/usr/lib") (subpath "/etc/group"))'
    assert rule in Seatbelt(limits).profile()
    arguments = " ".join(Bubblewrap(limits, "/denied").arguments())
    assert "--tmpfs /usr/lib --ro-bind /denied /etc/group" in arguments


def test_seatbelt_pins_workspace_ancestors_of_masked_credentials():
    limits = dataclasses.replace(
        LIMITS,
        unreadable=("/ws/services/api/.env", "/ws/services/db/secret.key", "/other/.env"),
        pinned=("/ws/.git",),
    )
    seatbelt = Seatbelt(limits)
    for profile in (seatbelt.profile(), seatbelt.trial_profile("test", check=True)):
        pinned = next(
            line for line in profile.splitlines() if line.startswith("(deny file-write-unlink (")
        )
        for path in ("/ws/services/api", "/ws/services/db", "/ws/services", "/ws"):
            assert f'(literal "{path}")' in pinned
        assert '(literal "/other")' not in pinned


def test_native_backend_rejects_symlink_components_and_deletes_only_the_link(tmp_path):
    workspace = tmp_path.resolve() / "workspace"
    workspace.mkdir()
    sibling = tmp_path.resolve() / "sibling"
    sibling.mkdir()
    document = sibling / "document.txt"
    document.write_text("unchanged")
    link = workspace / "link"
    link.symlink_to(sibling, target_is_directory=True)
    backend = PlainShellBackend(root_dir=str(workspace), virtual_mode=False)

    assert backend.write(str(link / "new.txt"), "new").error
    assert backend.edit(str(link / document.name), "unchanged", "changed").error
    assert backend.delete(str(link / document.name)).error
    assert backend.delete(str(link)).error is None
    assert document.read_text() == "unchanged"
    assert not (sibling / "new.txt").exists()


def test_native_backend_keeps_virtual_paths_within_its_root(workspace):
    backend = PlainShellBackend(root_dir=str(workspace), virtual_mode=True)
    assert backend.write("/a.txt", "updated").error is None
    assert (workspace / "a.txt").read_text() == "updated"
    assert backend.write("/../outside.txt", "outside").error
    assert not (workspace.parent / "outside.txt").exists()


def test_native_backend_needs_recursive_scope_for_directory_deletion(workspace):
    child = workspace / "directory"
    child.mkdir()
    (child / "keep.txt").write_text("keep")
    backend = PlainShellBackend(root_dir=str(workspace), virtual_mode=False)
    with native_delete_scope(recursive=False):
        assert "recursive check" in backend.delete(str(child)).error
    assert (child / "keep.txt").read_text() == "keep"


def test_bubblewrap_keeps_tmp_and_home_private(tmp_path):
    extra_read = tmp_path / "toolchain"
    extra_write = tmp_path / "out"
    cache_dir = tmp_path / "cache"
    for d in (extra_read, extra_write, cache_dir):
        d.mkdir()
    limits = dataclasses.replace(
        LIMITS,
        home="/home/alice",
        read_roots=(str(extra_read),),
        extra_writable=(str(extra_write),),
        cache_dir=str(cache_dir),
    )
    arguments = " ".join(Bubblewrap(limits, "/denied").arguments())
    assert "--ro-bind / /" not in arguments
    assert "--tmpfs /home/alice" in arguments
    assert "--bind /run-dir/tmp /tmp" in arguments
    assert "--bind /tmp /tmp" not in arguments
    assert f"--ro-bind {extra_read} {extra_read}" in arguments
    assert f"--bind {extra_write} {extra_write}" in arguments
    assert f"--bind {cache_dir} {cache_dir}" in arguments
    # Interactive wrapping never shares host `/tmp`.
    wrapped = Bubblewrap(limits, "/denied").wrap("echo hi", interactive=True)
    assert "--bind /tmp /tmp" not in wrapped and "--bind /run-dir/tmp /tmp" in wrapped
    assert "TMPDIR=/tmp" in wrapped


def test_bubblewrap_arguments():
    arguments = " ".join(Bubblewrap(LIMITS, "/denied").arguments())
    assert "--unshare-net" in arguments and "--ro-bind / /" not in arguments
    assert "--dev /dev --proc /proc" in arguments
    if os.path.exists("/opt") and not os.path.islink("/opt"):
        assert "--ro-bind /opt /opt" in arguments
        # Deduplicated when `/opt` is also present in `read_roots`.
        with_opt = " ".join(
            Bubblewrap(dataclasses.replace(LIMITS, read_roots=("/opt",)), "/denied").arguments()
        )
        assert with_opt.count("--ro-bind /opt /opt") == 1
    assert "--bind /run-dir/tmp /tmp" in arguments and "--bind /ws /ws" in arguments
    assert "--ro-bind /etc/passwd /etc/passwd" in arguments
    assert "--ro-bind /denied /etc/hosts" in arguments
    assert "--ro-bind /denied /etc/shells" in arguments
    assert "--ro-bind /etc/resolv.conf /etc/resolv.conf" not in arguments
    git = dataclasses.replace(LIMITS, pinned=("/ws/.git",), read_only=("/ws/.git/hooks",))
    arguments = " ".join(Bubblewrap(git, "/denied").arguments())
    assert "--bind /ws/.git /ws/.git --tmpfs /ws/.git/hooks --remount-ro" in arguments
    lifted = " ".join(Bubblewrap(LIMITS, "/denied").arguments(frozenset({"/etc/hosts"})))
    assert "/denied /etc/hosts" not in lifted
    online = " ".join(Bubblewrap(dataclasses.replace(LIMITS, network=True), "/denied").arguments())
    assert "--unshare-net" not in online
    if os.path.exists("/etc/resolv.conf"):
        assert "--ro-bind /etc/resolv.conf /etc/resolv.conf" in online


@needs_sandbox
def test_read_allowlist_blocks_applications_unrelated_home_and_allows_declared_roots(
    workspace, tmp_path
):
    unrelated = tmp_path.resolve() / "unrelated-repo"
    unrelated.mkdir()
    (unrelated / "secret.txt").write_text("do-not-read\n")
    declared = tmp_path.resolve() / "declared-toolchain"
    (declared / "bin").mkdir(parents=True)
    tool = declared / "bin" / "my-declared-tool"
    tool.write_text("#!/bin/sh\necho declared-ok\n")
    tool.chmod(0o755)
    # Symlink target inside a separate prefix should be resolved when declared in read_roots.
    real_prefix = tmp_path.resolve() / "real-prefix"
    (real_prefix / "bin").mkdir(parents=True)
    real_bin = real_prefix / "bin" / "real-tool"
    real_bin.write_text("#!/bin/sh\necho symlink-ok\n")
    real_bin.chmod(0o755)
    (declared / "bin" / "linked-tool").symlink_to(real_bin)

    backend = shell(workspace, scope_read_roots=(str(declared),))
    # Unrelated directory outside workspace and read_roots is unreadable.
    denied = backend.execute(f"cat {shlex.quote(str(unrelated / 'secret.txt'))}")
    assert denied.exit_code != 0 and "do-not-read" not in denied.output

    # Declared toolchain root and its symlink target execute cleanly.
    ok1 = backend.execute(shlex.quote(str(tool)))
    assert (ok1.exit_code, ok1.output) == (0, "declared-ok\n")
    ok2 = backend.execute(shlex.quote(str(declared / "bin" / "linked-tool")))
    assert (ok2.exit_code, ok2.output) == (0, "symlink-ok\n")

    # On macOS, `/Applications` is unreadable even when it exists on disk.
    if sys.platform == "darwin" and os.path.isdir("/Applications"):
        app_ls = backend.execute("ls /Applications")
        assert app_ls.exit_code != 0
        assert "Do not probe other host directories" in app_ls.output


@needs_sandbox
def test_missing_tool_and_excluded_app_jvm_escalate_cleanly(workspace):
    backend = shell(workspace, dropped_path=("/Applications/FakeIDE.app/Contents/jbr/bin",))
    missing = backend.execute("definitely_nonexistent_harness_tool_xyz --version")
    assert missing.exit_code == 127
    assert "Missing executable in allowed sandbox roots" in missing.output
    assert "Do not probe other host directories" in missing.output
    assert "filesystem.read_roots" in missing.output
    assert "environment: container" in missing.output

    app_jvm = backend.execute("/Applications/FakeIDE.app/Contents/jbr/bin/java -version")
    assert app_jvm.exit_code != 0
    assert "Blocked host path outside sandbox allowlist" in app_jvm.output
    assert "Do not probe other host directories" in app_jvm.output

    other_ssh = backend.execute("cat /Users/other_nonexistent_user/.ssh/id_rsa")
    assert other_ssh.exit_code != 0
    assert "Blocked host path outside sandbox allowlist" in other_ssh.output
    assert "Do not probe other host directories" in other_ssh.output


@pytest.mark.skipif(sys.platform != "darwin", reason="services of macOS")
@pytest.mark.parametrize("network", [False, True])
def test_services_of_macos(tmp_path, network):
    """Which services can be reached. None of them is used."""
    names = [
        "com.apple.SecurityServer",
        "com.apple.securityd.xpc",
        "com.apple.pasteboard.1",
        "com.apple.cfprefsd.daemon",
        "com.apple.coreservices.launchservicesd",
        "com.apple.FSEvents",
        "com.apple.SystemConfiguration.configd",
        "com.apple.TrustEvaluationAgent",  # the system's curl checks certificates with it
    ]
    code = (
        "import ctypes, sys\n"
        "lib = ctypes.CDLL('/usr/lib/libSystem.dylib')\n"
        "port = ctypes.c_uint.in_dll(lib, 'bootstrap_port')\n"
        "for name in sys.argv[1:]:\n"
        "    if lib.bootstrap_look_up(port, name.encode(), ctypes.byref(ctypes.c_uint())) == 0:\n"
        "        print(name)\n"
    )
    sandbox = make_sandbox(tmp_path, network=network)
    if sandbox is None:
        pytest.skip("no process sandbox works on this machine")
    command = shlex.join([sys.executable, "-c", code, *names])
    done = subprocess.run(
        sandbox.wrap(command), shell=True, cwd=tmp_path, capture_output=True, text=True, check=True
    )
    expected = names[-3:] if network else names[-3:-2]
    assert done.stdout.split() == expected


def test_a_workspace_that_is_closed_for_writing():
    closed = dataclasses.replace(LIMITS, read_only_workspace=True)
    workspace = LIMITS.workspace
    assert f"--bind {workspace} {workspace}" in " ".join(Bubblewrap(LIMITS, "/denied").arguments())
    arguments = Bubblewrap(closed, "/denied").arguments()
    assert f"--ro-bind {workspace} {workspace}" in " ".join(arguments)
    assert workspace not in closed.writable and closed.tmp in closed.writable
    assert not any(
        arguments[i] == "--bind" and arguments[i + 1].startswith(workspace)
        for i in range(len(arguments) - 1)
    )
