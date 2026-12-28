"""Commands that cannot be classified, tried read-only before the user is asked."""

import json
import subprocess
import sys
import threading

import pytest
from acp.schema import TextContentBlock
from deepagents.backends.local_shell import _CommandCancelled
from fakes import FakeClient, ScriptedModel, call
from langchain_core.messages import AIMessage

from agent_harness.acp.server import HarnessServer
from agent_harness.bundle import load_bundle
from agent_harness.permissions import default_policy
from agent_harness.runtime import sandbox as sandbox_module
from agent_harness.runtime.sandbox import (
    SandboxedShellBackend,
    ShellAccess,
    can_try,
    make_sandbox,
    shell_access,
)
from agent_harness.runtime.trial import DenialLog, Trial, describe_denial
from agent_harness.trace import TraceRecorder

needs_trial = pytest.mark.skipif(not can_try(), reason="commands cannot be tried here")


def _has_java() -> bool:
    """macOS has a `java` in any case, which only says that there is none."""
    if sys.platform != "darwin":
        return False
    done = subprocess.run(["/usr/libexec/java_home"], check=False, capture_output=True)
    return done.returncode == 0


needs_java = pytest.mark.skipif(not _has_java(), reason="needs a JDK on macOS")


@pytest.mark.parametrize(
    ("command", "trial"),
    [
        ("node -e 'x(1)'", True),
        ("python3 - <<'X'\nimport ftplib\nX", True),
        ("export PATH=/x:$PATH; node -v", True),
        ("git grep x $(cat revs) 2>&1 | head", True),
        # Runs code of the project, but often only to look.
        ("java -cp out Main x.xml | head", True),
        # Known to do more than read, so a trial could only fail.
        ("javac A.java && java A", False),
        ("java A > out.txt", False),
        ("./gradlew test", False),
        ("node -e x > out.txt", False),
        ("mkdir x && node -e x", False),
        ("export PATH=/x:$PATH; npm test", False),
        ("rm x; node -e x", False),
        ("curl https://example.com; node -e x", False),
        ("cat .env; node -e x", False),
        # No result to wait for, and a question that the sandbox answers wrongly.
        ("node server.js &", False),
        ("[ -w x ] && node -e x", False),
    ],
)
def test_what_is_tried(command, trial):
    gate = default_policy().orchestrator_gate("ask", "/ws", contained=True, trial=True)
    verdict = gate.check(command)
    assert verdict.decision == "ask" and verdict.trial is trial
    # With access asked for, and without a way to try, the question comes first.
    assert not gate.check(command, frozenset({"network"})).trial
    gate = default_policy().orchestrator_gate("ask", "/ws", contained=True)
    assert not gate.check(command).trial


def test_what_needs_no_question_is_not_tried():
    gate = default_policy().orchestrator_gate("auto", "/ws", contained=True, trial=True)
    verdict = gate.check("node -e x")
    assert verdict.decision == "allow" and not verdict.trial


def test_a_denial_in_words():
    said = "Sandbox: python3.13(12) deny(1) file-write-create /a b\nharness-1"
    assert describe_denial(said) == "`python3.13` tried to write /a b"
    said = "Sandbox: curl(12) deny(1) network-outbound remote:*:80"
    assert describe_denial(said) == "`curl` tried to use the network"
    assert "special rights" in describe_denial("Sandbox: bash(1) deny(1) forbidden-exec-sugid")
    # Internal macOS daemons like coreservicesd and sysctl-write are never blamed verbatim.
    cs = describe_denial(
        "Sandbox: java(12) deny(1) mach-lookup com.apple.CoreServices.coreservicesd"
    )
    assert "coreservicesd" not in cs and "allowed sandbox roots" in cs
    sw = describe_denial("Sandbox: java(12) deny(1) sysctl-write kern.grade_cputype")
    assert "sysctl-write" not in sw


@pytest.fixture
def shell(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / ".env").write_text("API_KEY=hunter2\n")
    (workspace / "a.txt").write_text("one\n")
    sandbox = make_sandbox(workspace, unreadable=(str(workspace / ".env"),))
    return SandboxedShellBackend(root_dir=workspace, sandbox=sandbox, inherit_env=True)


def attempt(shell, command, **kwargs):
    trial = Trial()
    with shell_access(ShellAccess(trial=trial)):
        return shell._execute(command, **{"timeout": None, **kwargs}), trial


@needs_trial
@pytest.mark.parametrize(
    ("command", "output"),
    [
        ("cat a.txt | wc -l | tr -d ' '", "1"),
        ("python3 - <<'X'\nprint(41 + 1)\nX", "42"),
        ("cd /usr && cat <<X\nhere\nX", "here"),
        ("echo x > $TMPDIR/t && cat $TMPDIR/t 2>/dev/null", "x"),
    ],
)
def test_a_read_gives_its_result(shell, command, output):
    response, trial = attempt(shell, command)
    assert trial.clean and trial.denied == [] and response.output.strip() == output


@needs_trial
@needs_java
def test_java_can_be_tried(shell):
    # By name: the launcher in /usr/bin looks for the JDK, and was what failed.
    response, trial = attempt(shell, "/usr/bin/java -version")
    assert trial.clean, trial.reason
    assert response.exit_code == 0 and "Runtime Environment" in response.output


@needs_trial
@needs_java
@pytest.mark.parametrize("tried", [True, False])
def test_java_has_the_temporary_directory_of_the_run(shell, tried):
    code = (
        "public class T { public static void main(String[] a) throws Exception {"
        ' System.out.println("made " + java.nio.file.Files.createTempFile("x", "y")); } }'
    )
    (shell.cwd / "T.java").write_text(code)
    command = 'echo "in $TMPDIR/"; /usr/bin/java T.java 2>/dev/null'
    if tried:
        response, trial = attempt(shell, command)
        assert trial.clean, trial.reason
    else:
        response = shell.execute(command)
    directory, made = response.output.splitlines()[:2]
    assert made.startswith("made " + directory.removeprefix("in "))


@needs_trial
@needs_java
def test_java_cannot_write_in_a_trial(shell):
    (shell.cwd / "T.java").write_text("public class T { }")
    _, trial = attempt(shell, "/usr/bin/javac T.java 2>/dev/null; true")
    assert "tried to write" in trial.reason
    assert not (shell.cwd / "T.class").exists()


@needs_trial
@pytest.mark.parametrize(
    ("command", "reason"),
    [
        # Each hides the error, and exits with 0.
        ("touch made 2>/dev/null | wc -l", "tried to write"),
        ("rm a.txt 2>/dev/null || true", "tried to write"),
        ("python3 -c \"open('.env')\" 2>/dev/null; true", "tried to read"),
        ("ln .env copy 2>/dev/null; true", ".env"),
        ("ps ax 2>/dev/null | wc -l", "special rights"),
        # Port 9 of an address for documentation; nothing is sent.
        (
            "python3 -c \"import socket as s; s.socket(2, 2).connect(('192.0.2.1', 9))\" 2>&-; true",
            "use the network",
        ),
    ],
)
def test_a_hidden_failure_is_seen(shell, command, reason):
    response, trial = attempt(shell, command)
    assert not trial.clean and reason in trial.reason and response.output == ""
    assert sorted(p.name for p in shell.cwd.iterdir()) == [".env", "a.txt"]


@needs_trial
def test_a_program_that_tries_again_is_stopped(shell):
    code = (
        "import time\n"
        "while True:\n"
        "    try: open('made', 'w')\n"
        "    except OSError: time.sleep(0.05)\n"
    )
    _, trial = attempt(shell, f"python3 - <<'X'\n{code}X")
    # By the denial, not by the time limit.
    assert "tried to write" in trial.reason and trial.problem == ""


@needs_trial
def test_waiting_ends_and_is_not_a_result(shell):
    _, trial = attempt(shell, "sleep 60 | cat", timeout=1)
    assert not trial.clean and "did not finish in 1 seconds" in trial.reason


@needs_trial
def test_a_cancelled_trial_stays_cancelled(shell):
    event = threading.Event()
    event.set()
    with pytest.raises(_CommandCancelled):
        attempt(shell, "sleep 60", cancellation_event=event)


@needs_trial
@pytest.mark.parametrize(
    "service", ["com.apple.SecurityServer", "com.apple.pasteboard.1", "com.apple.cfprefsd.daemon"]
)
def test_services_of_the_system_are_closed(shell, service):
    # Only asks whether the service can be reached.
    code = (
        "import ctypes\n"
        "lib = ctypes.CDLL('/usr/lib/libSystem.dylib')\n"
        "port = ctypes.c_uint.in_dll(lib, 'bootstrap_port')\n"
        f"lib.bootstrap_look_up(port, b'{service}', ctypes.byref(ctypes.c_uint()))\n"
    )
    _, trial = attempt(shell, f"python3 - <<'X'\n{code}X")
    assert service in trial.reason


@needs_trial
def test_without_the_log_there_is_no_result(shell, monkeypatch):
    monkeypatch.setattr(DenialLog, "reaches", lambda self, seconds: False)
    _, trial = attempt(shell, "echo x")
    assert not trial.clean and "log could not be followed" in trial.reason


def test_only_seatbelt_can_try(monkeypatch):
    monkeypatch.setattr(sandbox_module, "available_sandbox", lambda: sandbox_module.Bubblewrap)
    assert can_try.__wrapped__() is False


async def session(tmp_path, commands, answers=(), mode="ask"):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "a.txt").write_text("one\n")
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
    await server.set_session_mode(mode_id=mode, session_id=opened.session_id)
    await server.prompt([TextContentBlock(type="text", text="go")], opened.session_id)
    recorder.close()
    path = tmp_path / "sessions" / opened.session_id / "events.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    return client, [m for m in model.seen[-1] if m.type == "tool"], events, workspace


# With `io`, which is not on the lists, since the policy knows what a plain script does.
READ = "python3 -c \"import io; print(io.open('a.txt').read() * 2)\""
WRITE = (
    "python3 -c \"import io; io.open('made', 'a').write('x'); print('wrote')\" 2>/dev/null | cat"
)


@needs_trial
@pytest.mark.parametrize("mode", ["ask", "accept_edits"])
async def test_a_command_that_only_reads_needs_no_question(tmp_path, mode):
    client, (result,), events, _ = await session(tmp_path, [READ], mode=mode)
    assert client.requests == [] and "one\none" in result.text
    (event,) = [e for e in events if e["type"] == "permission"]
    assert (event["decision"], event["decided_by"], event["trial"]) == ("allow", "policy", True)


@needs_trial
async def test_a_command_that_writes_is_asked_for_and_then_runs_once(tmp_path):
    client, (result,), events, workspace = await session(tmp_path, [WRITE], ["approve"])
    (request,) = client.requests
    text = request.content[0].content.text
    assert request.title.startswith("Tried read-only first, and stopped: `python3")
    assert request.title.endswith(f"Execute: `{WRITE}`") and request.tool_call_id == "c0"
    assert text.startswith("Tried read-only first, and stopped: `python3")
    assert "tried to write" in text and "cannot be classified" in text
    assert "wrote" in result.text and (workspace / "made").read_text() == "x"
    (event,) = [e for e in events if e["type"] == "permission"]
    assert event["decided_by"] == "user" and "trial" not in event


@needs_trial
async def test_a_rejected_command_has_no_effect(tmp_path):
    _, (result,), events, workspace = await session(tmp_path, [WRITE], ["reject"])
    assert result.status == "error" and "rejected" in result.text and "wrote" not in result.text
    assert not (workspace / "made").exists()
    (event,) = [e for e in events if e["type"] == "permission"]
    assert (event["decision"], event["decided_by"]) == ("reject", "user")


@needs_trial
async def test_always_allow_skips_the_trial(tmp_path):
    client, results, events, workspace = await session(tmp_path, [WRITE, WRITE], ["approve_always"])
    assert len(client.requests) == 1 and all("wrote" in r.text for r in results)
    assert (workspace / "made").read_text() == "xx"
    assert len([e for e in events if e["type"] == "sandbox_trial"]) == 1
