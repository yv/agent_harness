"""Network and credentials for code in the sandbox of an interactive session."""

import asyncio
import json
import os
import re
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import pytest
from acp.schema import TextContentBlock
from fakes import FakeClient, ScriptedModel, call
from langchain_core.messages import AIMessage

from agent_harness.acp.server import HarnessServer
from agent_harness.bundle import load_bundle
from agent_harness.runtime.sandbox import SandboxedShellBackend, available_sandbox
from agent_harness.trace import TraceRecorder

pytestmark = pytest.mark.skipif(
    available_sandbox() is None, reason="no process sandbox works on this machine"
)

# Stand-ins for a project's tests, run as `make test`: they note each run in `runs`.
PROGRAMS = {
    "env": "print(open('.env').read())",
    # Connecting a datagram socket sends nothing, but the sandbox still refuses it.
    "network": (
        "import socket\n"
        "socket.socket(socket.AF_INET, socket.SOCK_DGRAM).connect(('192.0.2.1', 9))\n"
        "print('reached')"
    ),
    "both": (
        "import socket\n"
        "socket.socket(socket.AF_INET, socket.SOCK_DGRAM).connect(('192.0.2.1', 9))\n"
        "print(len(open('.env').read()))"
    ),
    "server": (
        "import socket\n"
        "server = socket.create_server(('', 0))\n"
        "socket.create_connection(('localhost', server.getsockname()[1]), 5)\n"
        "print('connected')"
    ),
    # Not below /tmp, which these commands may write.
    "outside": "open(open('target').read(), 'w').write('x')",
    "plain": "print('fine')",
    "fails": "raise SystemExit('one test failed')",
    "sleep": "import time\ntime.sleep(30)",
}


@pytest.fixture
def outside(tmp_path):
    with tempfile.TemporaryDirectory(dir="/var/tmp") as directory:
        (tmp_path / "ws").mkdir()
        (tmp_path / "ws" / "target").write_text(f"{directory}/outside.txt")
        yield Path(directory) / "outside.txt"


def project(tmp_path, program):
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    (workspace / ".env").write_text("API_KEY=hunter2\n")
    (workspace / "check.py").write_text("open('runs', 'a').write('x')\n" + PROGRAMS[program] + "\n")
    (workspace / "Makefile").write_text(
        "test:\n\t@python3 check.py\ndeploy:\n\t@python3 check.py\n"
    )
    return workspace


async def session(tmp_path, program, replies, answers=(), mode="accept_edits", *, next_turn=None):
    workspace = project(tmp_path, program)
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
    await server.set_session_mode(mode_id=mode, session_id=opened.session_id)
    await server.prompt([TextContentBlock(type="text", text="go")], opened.session_id)
    if next_turn is not None:
        update, later = next_turn
        update(workspace)
        model.replies.extend([*later, AIMessage("done")])
        await server.prompt([TextContentBlock(type="text", text="continue")], opened.session_id)
    recorder.close()
    path = tmp_path / "sessions" / opened.session_id / "events.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    results = [m for m in model.seen[-1] if m.type == "tool"]
    runs = workspace / "runs"
    return client, results, events, len(runs.read_text()) if runs.exists() else 0


def run(command, call_id="c1", **args):
    return call("execute", call_id=call_id, command=command, **args)


async def test_a_command_that_needs_nothing_runs_once_without_a_question(tmp_path):
    client, results, events, runs = await session(tmp_path, "plain", [run("make test")])
    assert client.requests == [] and runs == 1 and "fine" in results[0].text
    (event,) = [e for e in events if e["type"] == "permission"]
    assert event["contained"] is True and event["access"] == []


async def test_new_workspace_credential_is_masked_in_an_open_session(tmp_path):
    def add_credential(workspace):
        project = workspace / "service"
        project.mkdir()
        (project / ".env").write_text("API_KEY=FixtureSecret2026\n")
        (workspace / "check.py").write_text(
            "from pathlib import Path\n"
            "try:\n"
            "    available = bool(Path('service/.env').read_bytes())\n"
            "except OSError:\n"
            "    available = False\n"
            "print('credential available' if available else 'credential masked')\n"
        )

    client, results, _, _ = await session(
        tmp_path, "plain", [run("ls")], next_turn=(add_credential, [run("make test", "c2")])
    )
    assert not client.requests
    assert "credential masked" in results[-1].text


async def test_rotated_credential_is_scrubbed_in_an_open_session(tmp_path):
    def rotate_credential(workspace):
        (workspace / ".env").write_text("API_KEY=FixtureSecret2026\n")

    client, results, _, _ = await session(
        tmp_path,
        "plain",
        [run("ls")],
        ["approve"],
        next_turn=(rotate_credential, [call("read_file", call_id="c2", file_path=".env")]),
    )
    assert len(client.requests) == 1
    assert "[credential: known value #" in results[-1].text
    assert "FixtureSecret2026" not in results[-1].text


@pytest.mark.parametrize("existing", [False, True])
async def test_registry_config_is_masked_and_sanitized_in_an_open_session(tmp_path, existing):
    workspace = tmp_path / "ws"
    package = workspace / "service"
    package.mkdir(parents=True)
    config = package / ".npmrc"
    if existing:
        config.write_text("save-exact=false\n")

    def configure(workspace):
        config.write_text(
            "save-exact=true\n//registry.example.test/:_authToken=FixtureSecret2026\n"
        )
        (workspace / "check.py").write_text(
            "import os\n"
            "from pathlib import Path\n"
            "try:\n"
            "    available = bool(Path('service/.npmrc').read_bytes())\n"
            "except OSError:\n"
            "    available = False\n"
            "assert not available\n"
            "config = Path(os.environ['npm_config_userconfig']).read_text()\n"
            "assert '_authToken' not in config and 'save-exact=true' in config\n"
            "print('registry config sanitized')\n"
        )

    client, results, _, _ = await session(
        tmp_path, "plain", [run("ls")], next_turn=(configure, [run("make test", "c2")])
    )
    assert not client.requests
    assert "registry config sanitized" in results[-1].text


HIDDEN = "[Exit code 0 does not say whether `make test"


@pytest.mark.parametrize("mode", ["accept_edits", "ask"])
async def test_a_failure_behind_a_pipe_is_not_reported_as_a_success(tmp_path, mode):
    line = "make test 2>&1 | tail -5"
    _, results, _, _ = await session(tmp_path, "fails", [run(line)], ["approve"], mode=mode)
    text = results[0].text
    assert "one test failed" in text and "with exit code 0]" in text and HIDDEN in text


async def test_an_exit_code_that_counts_needs_no_note(tmp_path):
    lines = ["make test", "set -o pipefail; make test | tail", "ls | head"]
    _, results, _, _ = await session(
        tmp_path, "fails", [run(line, f"c{i}") for i, line in enumerate(lines)], ["approve"] * 3
    )
    assert not any("Exit code 0 does not say" in r.text for r in results)
    assert "with exit code 0]" not in results[0].text + results[1].text


GRADLEW = """echo x >> runs
grep -q proxyHost "$GRADLE_USER_HOME/gradle.properties" && echo routed && exit 0
echo "Could not resolve a:b:1"; exit 1
"""


async def test_gradle_is_offered_the_registries_and_not_the_network(tmp_path):
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "gradlew").write_text(GRADLEW)
    (tmp_path / "ws" / "gradlew").chmod(0o755)
    lines = [run("./gradlew build"), run("./gradlew build", "c2"), run("./gradlew test", "c3")]
    client, results, _, _ = await session(tmp_path, "plain", lines, ["approve_always", "reject"])
    first, second = client.requests
    assert "`./gradlew build` asks for" not in second.title
    assert "asks for the package registries" in first.title
    assert client.options[0]["approve_always"].startswith("Always allow `gradlew build` to use")
    assert "routed" in results[0].text and "routed" in results[1].text
    assert "routed" not in results[2].text


async def test_gradle_that_asks_for_the_network_gets_the_registries(tmp_path):
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "gradlew").write_text(GRADLEW)
    (tmp_path / "ws" / "gradlew").chmod(0o755)
    line = run("./gradlew build", access=["network"])
    client, results, _, _ = await session(tmp_path, "plain", [line], ["approve"])
    assert "asks for the package registries" in client.requests[0].title
    assert "routed" in results[0].text


CARGO = """#!/bin/sh
printf x >> ../runs
if [ -n "$CARGO_HTTP_PROXY" ]; then echo routed; touch "$CARGO_HOME/loaded"; exit 0; fi
[ -e "$CARGO_HOME/loaded" ] && echo loaded && exit 0
echo "Could not resolve host: index.crates.io"; exit 101
"""


def cargo(tmp_path, monkeypatch):
    """A `cargo` that needs a package, and a project in a subdirectory."""
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin" / "cargo").write_text(CARGO)
    (tmp_path / "bin" / "cargo").chmod(0o755)
    (tmp_path / "ws" / "app").mkdir(parents=True)
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "none"))
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    monkeypatch.setattr("agent_harness.acp.server.terminal_path", lambda *_: None)
    return "cd app && cargo {} 2>&1 | tail -30"


async def test_a_cargo_build_gets_the_registries_without_a_question(tmp_path, monkeypatch):
    line = cargo(tmp_path, monkeypatch)
    calls = [run(line.format("build")), run(line.format("test"), "c2")]
    client, results, events, runs = await session(tmp_path, "plain", calls)
    assert client.requests == [] and runs == 3
    assert "routed" in results[0].text and "Could not resolve" not in results[0].text
    # The home with what was downloaded stays, so the tests need no registry.
    assert "loaded" in results[1].text
    (rerun,) = [e for e in events if e["type"] == "sandbox_rerun"]
    assert (rerun["wants"], rerun["decided_by"]) == (["registries"], "policy")


async def test_the_shell_knows_the_cargo_project_of_the_line(tmp_path, monkeypatch):
    line = cargo(tmp_path, monkeypatch)
    (tmp_path / "ws" / "app" / "Cargo.toml").touch()
    fetched = []
    monkeypatch.setattr(
        SandboxedShellBackend, "_fetch", lambda self, project, *_, **__: fetched.append(project)
    )
    _, results, _, _ = await session(tmp_path, "plain", [run(line.format("build"))])
    assert "routed" in results[0].text
    assert [p.manifest for p in fetched] == [str(tmp_path / "ws" / "app" / "Cargo.toml")]


async def test_cargo_test_asks_for_the_registries(tmp_path, monkeypatch):
    line = cargo(tmp_path, monkeypatch)
    calls = [run(line.format("test"))]
    client, results, _, _ = await session(tmp_path, "plain", calls, ["approve"])
    assert "asks for the package registries" in client.requests[0].title
    assert "routed" in results[0].text


async def test_a_cargo_build_that_asks_for_the_network_gets_the_registries(tmp_path, monkeypatch):
    line = cargo(tmp_path, monkeypatch)
    calls = [run(line.format("build"), access=["network"])]
    client, results, _, runs = await session(tmp_path, "plain", calls)
    assert client.requests == [] and runs == 1 and "routed" in results[0].text


async def test_a_line_with_other_code_is_asked_about(tmp_path, monkeypatch):
    line = cargo(tmp_path, monkeypatch).format("build") + "; cd ..; make test"
    client, _, _, _ = await session(tmp_path, "plain", [run(line)], ["reject"])
    assert len(client.requests) == 1


async def test_a_test_with_a_local_server_needs_no_question(tmp_path):
    client, results, _, runs = await session(tmp_path, "server", [run("make test")])
    assert client.requests == [] and runs == 1 and "connected" in results[0].text


async def test_git_hooks_are_asked_for_in_every_mode(tmp_path):
    hook = str(tmp_path / "ws" / ".git" / "hooks" / "pre-commit")
    client, _, _, _ = await session(
        tmp_path,
        "plain",
        [
            call("write_file", call_id="c1", file_path=hook, content="x"),
            run("cp check.py .git/hooks/pre-commit", "c2"),
            run("git config core.hooksPath .", "c3"),
        ],
        ["reject"] * 3,
        mode="auto",
    )
    assert len(client.requests) == 3
    assert all("git hooks or configuration" in r.content[0].content.text for r in client.requests)
    assert not any("approve_always" in options for options in client.options)
    assert not (tmp_path / "ws" / ".git").exists()


async def test_a_blocked_test_runs_again_with_the_network_if_allowed(tmp_path):
    client, results, events, runs = await session(
        tmp_path, "network", [run("make test"), run("make test", "c2")], ["approve", "reject"]
    )
    first, second = client.requests
    assert first.title == (
        "It failed in the sandbox. This command asks for the network. The command still cannot "
        "read the credential files or write outside the workspace. Run again: `make test`"
    )
    assert first.tool_call_id == "c1"
    assert first.content[0].content.text == (
        "It failed in the sandbox. `make test` asks for the network. The command still cannot "
        "read the credential files or write outside the workspace."
    )
    assert client.options[0]["approve_always"] == (
        "Always allow `make test` to use the network in this session"
    )
    assert "reached" in results[0].text
    # Allowed once, so the second call starts without it again.
    assert second.tool_call_id == "c2" and "declined" in results[1].text
    assert runs == 3
    reruns = [e for e in events if e["type"] == "sandbox_rerun"]
    assert [(e["decision"], e["wants"]) for e in reruns] == [
        ("allow", ["network"]),
        ("reject", ["network"]),
    ]


async def test_always_allow_starts_the_next_run_with_the_access(tmp_path):
    client, results, events, runs = await session(
        tmp_path, "network", [run("make test"), run("make test 2>&1", "c2")], ["approve_always"]
    )
    assert len(client.requests) == 1 and runs == 3
    assert all("reached" in r.text for r in results)
    assert [e["access"] for e in events if e["type"] == "permission"] == [[], ["network"]]


async def test_the_second_question_names_the_combination(tmp_path):
    client, results, _, runs = await session(
        tmp_path, "both", [run("make test")], ["approve_always", "approve"]
    )
    network, credentials = client.requests
    assert "could send" not in network.content[0].content.text
    assert "asks for the workspace's credential files" in credentials.content[0].content.text
    assert "could send the credentials anywhere" in credentials.content[0].content.text
    assert results[0].text.startswith("16") and runs == 3


async def test_a_command_that_may_not_repeat_goes_back_to_the_agent(tmp_path):
    client, results, _, runs = await session(
        tmp_path,
        "env",
        [run("make deploy"), run("make deploy", "c2", access=["credentials"])],
        ["approve"],
    )
    failed, done = results
    assert "argument `access`" in failed.text and "hunter2" not in failed.text
    # The one question is about the agent's own request.
    (request,) = client.requests
    assert request.title.startswith("This command asks for the workspace's credential files")
    assert request.title.endswith(" Execute: `make deploy`")
    assert "goes to the model provider" in request.content[0].content.text
    assert "hunter2" in done.text and runs == 2


CONFINED_NOTE = "If you approve, it runs in the sandbox."
STOPPED_NOTE = (
    "Earlier in this turn the sandbox stopped a command that needed the workspace's "
    "credential files."
)


async def test_explicit_host_request_mentions_what_the_sandbox_stopped(tmp_path):
    client, results, _, _ = await session(
        tmp_path,
        "env",
        [
            # The failure is in a file, and shows only when that is read.
            run("make deploy > out.txt 2> err.txt; echo ended"),
            run("tail err.txt", "c2"),
            run("make -C . deploy", "c3", access=["outside"]),
        ],
        ["approve"],
    )
    assert "ended" in results[0].text and "PermissionError" in results[1].text
    (request,) = client.requests
    text = request.content[0].content.text
    assert "cannot be classified" in text and "runs outside the sandbox" in text
    assert STOPPED_NOTE in text
    # Verre shows only the title.
    assert f"{STOPPED_NOTE} Execute: `make -C . deploy`" in request.title
    assert "hunter2" in results[2].text


def refusing_repository(tmp_path):
    """Pushes to a repository that refuses them, and then to another one."""
    workspace = project(tmp_path, "plain")
    git = ["git", "-c", "user.name=a", "-c", "user.email=a@b", "-c", "core.hooksPath="]
    for name in ("one.git", "two.git"):
        subprocess.run(["git", "init", "--bare", str(tmp_path / name)], check=True)
    hook = tmp_path / "one.git" / "hooks" / "pre-receive"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    for args in (
        ["init", "-b", "main"],
        ["remote", "add", "origin", str(tmp_path / "one.git")],
        ["commit", "--allow-empty", "-m", "x"],
    ):
        subprocess.run([*git, *args], cwd=workspace, check=True)
    other = tmp_path / "two.git"
    return ["git push origin main 2>&1 | tail -3", f"git push {other} main"]


async def test_a_push_after_a_refused_one_is_asked_about_with_the_refusal(tmp_path):
    lines = refusing_repository(tmp_path)
    client, results, _, _ = await session(
        tmp_path,
        "plain",
        [run(lines[0], access=["outside"]), run(lines[1], "c2")],
        ["approve", "reject"],
    )
    assert "[remote rejected]" in results[0].text
    first, second = (r.content[0].content.text for r in client.requests)
    assert "was refused" not in first and "not to the address of `origin`" in second
    assert "Earlier in this turn a push was refused: `! [remote rejected] main" in second


async def test_without_a_failure_the_question_only_names_the_sandbox(tmp_path):
    client, _, _, runs = await session(
        tmp_path,
        "plain",
        [run("make test"), run("make -C . deploy", "c2"), run("rm runs", "c3")],
        ["reject", "reject"],
    )
    unclear, known = (r.content[0].content.text for r in client.requests)
    assert CONFINED_NOTE in unclear and "Earlier" not in unclear
    assert known == "`rm runs` is destructive" and runs == 1


async def test_access_that_was_allowed_is_not_reported_as_stopped(tmp_path):
    client, _, _, _ = await session(
        tmp_path,
        "env",
        [run("make test"), run("make -C . deploy", "c2")],
        ["approve", "reject"],
    )
    assert "Earlier" not in client.requests[1].title


async def test_access_asked_for_and_refused_does_not_run(tmp_path):
    client, _, _, runs = await session(
        tmp_path, "outside", [run("make test", access=["outside"])], ["reject"]
    )
    assert "outside the sandbox" in client.requests[0].content[0].content.text
    assert runs == 0


async def test_outside_is_only_by_request(tmp_path, outside):
    client, results, _, runs = await session(
        tmp_path,
        "outside",
        [run("make test"), run("make test", "c2", access=["outside"]), run("make test", "c3")],
        ["approve"],
    )
    assert "argument `access`" in results[0].text
    assert "approve_always" not in client.options[0]
    assert runs == 3 and outside.exists()
    assert "argument `access`" in results[2].text


async def test_in_ask_mode_an_approved_test_stays_in_the_sandbox(tmp_path, outside):
    client, results, events, runs = await session(
        tmp_path, "outside", [run("make test")], ["approve"], mode="ask"
    )
    (request,) = client.requests
    assert "If you approve, it runs in the sandbox." in request.title
    assert "ran in a sandbox" in results[0].text and runs == 1 and not outside.exists()
    (event,) = [e for e in events if e["type"] == "permission"]
    assert event["contained"] is True and event["decided_by"] == "user"


async def test_in_ask_mode_more_than_writing_is_a_second_question(tmp_path):
    client, results, _, runs = await session(
        tmp_path,
        "network",
        [run("make test"), run("make test", "c2")],
        ["approve_always", "approve", "reject"],
        mode="ask",
    )
    first, second, third = client.requests
    assert "asks for the network" not in first.title
    assert client.options[0]["approve_always"] == "Always allow `make test` in this session"
    assert "asks for the network" in second.title and "reached" in results[0].text
    # The write was allowed for the session, the network only once.
    assert "asks for the network" in third.title and runs == 3


async def test_in_ask_mode_the_credentials_stay_closed(tmp_path):
    client, results, _, _ = await session(
        tmp_path, "env", [run("make test")], ["approve", "reject"], mode="ask"
    )
    assert "credential files" in client.requests[1].title
    assert "hunter2" not in results[0].text


async def test_a_remembered_path_does_not_lift_the_sandbox(tmp_path, outside):
    line = 'export PATH="/nowhere:$PATH"; make test'
    client, results, _, _ = await session(
        tmp_path,
        "outside",
        [run(line), run(line, "c2")],
        ["approve_always"],
    )
    assert len(client.requests) == 1
    assert all("ran in a sandbox" in r.text for r in results)
    assert not outside.exists()


async def test_the_model_can_request_host_access_without_a_sandbox(tmp_path, monkeypatch):
    from agent_harness.runtime import permissions as module

    seen = []
    offer = module._offer_access

    def spy(tool):
        out = offer(tool)
        if getattr(out, "name", "") == "execute":
            seen.append(out.tool_call_schema.model_json_schema()["properties"])
        return out

    monkeypatch.setattr(module, "_offer_access", spy)
    await session(tmp_path, "plain", [run("ls")])
    assert set(seen[0]) == {"command", "timeout", "access"}
    assert seen[0]["access"]["items"]["enum"] == ["network", "credentials", "outside"]
    seen.clear()
    monkeypatch.setattr("agent_harness.runtime.sandbox.available_sandbox", lambda: None)
    (tmp_path / "b").mkdir()
    _, results, _, _ = await session(tmp_path / "b", "plain", [run("ls")])
    assert "access" in seen[0] and "No shell sandbox is available" in results[0].text


async def test_questions_of_parallel_commands_come_one_at_a_time(tmp_path):
    client = FakeClient()
    asked = []

    async def answer(session_id, tool_call, options, **kwargs):
        asked.append(tool_call.tool_call_id)
        assert client.answers == []
        client.answers.append("busy")
        await asyncio.sleep(0.05)
        client.answers.clear()
        return type("R", (), {"outcome": type("O", (), {"option_id": "approve_always"})()})()

    client.request_permission = answer
    workspace = project(tmp_path, "network")
    both = AIMessage(
        "", tool_calls=[*run("make test").tool_calls, *run("make test", "c2").tool_calls]
    )
    model = ScriptedModel(replies=[both, AIMessage("done")])
    server = HarnessServer(
        load_bundle(),
        models={"orchestrator": model, "explorer": ScriptedModel(replies=[])},
        handoff_dir=tmp_path / "handoffs",
    )
    server.on_connect(client)
    await server.initialize(protocol_version=1)
    opened = await server.new_session(cwd=str(workspace))
    await server.set_session_mode(mode_id="auto", session_id=opened.session_id)
    await server.prompt([TextContentBlock(type="text", text="go")], opened.session_id)
    results = [m for m in model.seen[-1] if m.type == "tool"]
    assert len(asked) == 1  # the first answer covers the second command
    assert all("reached" in r.text for r in results)


async def test_local_curl_stays_confined_and_ps_requests_host_access(tmp_path):
    server = await asyncio.start_server(_answer, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        client, results, _, _ = await session(
            tmp_path,
            "plain",
            [
                run(f"curl -s http://127.0.0.1:{port}/"),
                run(f"ps -p {os.getpid()} -o pid=", "c2", access=["outside"]),
            ],
            answers=["approve"],
            mode="ask",
        )
    assert len(client.requests) == 1 and "ps -p" in client.requests[0].title
    assert "hello" in results[0].text and str(os.getpid()) in results[1].text


async def _answer(reader, writer):
    await reader.readuntil(b"\r\n\r\n")
    writer.write(b"HTTP/1.0 200 OK\r\nContent-Length: 5\r\n\r\nhello")
    await writer.drain()
    writer.close()


async def test_stopping_a_server_from_an_earlier_command_needs_host_approval(tmp_path):
    """And one that the agent did not start is asked about, and lives on when declined."""
    word = f"hk{uuid.uuid4().hex}"
    program = f"python3 check.py {word}"
    theirs = subprocess.Popen(  # noqa: ASYNC220
        [sys.executable, "-c", "import time; time.sleep(30)", f"{word}-user"]
    )
    try:
        replies = [
            run(f"({program}-own > /dev/null 2>&1 &) ; sleep 1; echo started"),
            run(f"pkill -f {word}-own", call_id="c2", access=["outside"]),
            run(f"pkill -f {word}-user", call_id="c3", access=["outside"]),
            run(f"({program}-line > /dev/null 2>&1 &) ; sleep 1; pkill -f {word}", call_id="c4"),
        ]
        client, results, _, _ = await session(
            tmp_path, "sleep", replies, answers=["approve", "reject"]
        )
        assert "started" in results[0].text
        assert len(client.requests) == 2 and f"{word}-user" in str(client.requests[1])
        assert theirs.poll() is None
        found = subprocess.run(  # noqa: ASYNC221
            ["pgrep", "-f", word], capture_output=True, text=True, check=False
        )
        assert found.stdout.split() == [str(theirs.pid)], [r.text for r in results]
    finally:
        theirs.kill()
        theirs.wait()


async def test_a_download_uses_the_login_of_its_tool_and_nothing_else_does(tmp_path, monkeypatch):
    with tempfile.TemporaryDirectory(dir="/var/tmp") as directory:
        home, tools = Path(directory).resolve() / "home", Path(directory).resolve() / "bin"
        token = home / ".cache" / "huggingface" / "token"
        token.parent.mkdir(parents=True)
        token.write_text("hunter2")
        tools.mkdir()
        # Shows that it could read the login and write to its cache, not the login itself.
        (tools / "hf").write_text(f"#!/bin/sh\nwc -c < {token}\ntouch {token.parent}/model\n")
        (tools / "hf").chmod(0o755)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("SHELL", "")
        monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
        (tmp_path / "ws").mkdir()
        (tmp_path / "ws" / "GNUmakefile").write_text(f"test:\n\t@cat {token}\n")
        client, results, _, _ = await session(
            tmp_path,
            "plain",
            [run("hf download org/model", access=["outside"]), run("make test", "c2")],
            ["approve"],
        )
        download, other = results
        assert download.text.split()[0] == "7" and (token.parent / "model").exists()
        assert len(client.requests) == 1 and "outside the sandbox" in client.requests[0].title
        assert "hunter2" not in other.text
        # `bwrap` and Seatbelt word it differently.
        assert re.search("Permission denied|Operation not permitted", other.text)
