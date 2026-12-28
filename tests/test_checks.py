"""Tests and linters in the mode that asks for writes (proposals/zones_concept.md, phase 2)."""

import os
import subprocess

import pytest
from fakes import FakeClient
from test_trial import session

from agent_harness.permissions import default_policy
from agent_harness.permissions.zones import EphemeralNames
from agent_harness.runtime import sandbox as sandbox_module
from agent_harness.runtime.checks import fillable, writable_places
from agent_harness.runtime.sandbox import (
    SandboxedShellBackend,
    ShellAccess,
    can_check,
    make_sandbox,
    shell_access,
)
from agent_harness.runtime.trial import Trial

needs_check = pytest.mark.skipif(not can_check(), reason="checks cannot be tried here")
NAMES = default_policy().tables.ephemeral


@pytest.mark.parametrize(
    ("command", "check"),
    [
        ("pytest -q", True),
        ("cd pkg && CI=1 python -m pytest -q 2>&1 | tail -5", True),
        ("pytest -q > /tmp/out.txt 2>&1; tail /tmp/out.txt", True),
        ("ruff check . && npx tsc --noEmit", True),
        ("npm run build", True),
        ("./gradlew clean test 2>&1 | tail", True),
        ("./gradlew publish", False),
        ("java -cp out Main && ./gradlew test", False),
        # Not one that can run twice, or more than a check.
        ("python3 main.py", False),
        ("npm run dev", False),
        ("pytest > out.txt", False),
        ("pytest; rm notes.md", False),
        ("pytest &", False),
        ("npm ci && npm test", False),
        ("pytest; cat .env", False),
        ("pytest; curl https://example.com", False),
        ("mkdir x", False),
    ],
)
def test_what_is_a_check(command, check):
    def verdict(mode, **options):
        gate = default_policy().orchestrator_gate(mode, "/ws", contained=True, **options)
        return gate.check(command)

    found = verdict("ask", checks=True)
    assert found.decision == "ask" and (found.check, found.trial) == (check, check)
    assert not verdict("ask").check
    assert not verdict("accept_edits", checks=True).check
    gate = default_policy().orchestrator_gate("ask", "/ws", contained=True, checks=True)
    assert not gate.check(command, frozenset({"network"})).check


def test_the_directory_that_a_path_belongs_to():
    names = EphemeralNames(
        caches=("__pycache__",),
        outputs=("dist", "node_modules/.cache"),
        not_below=frozenset({"node_modules", ".venv"}),
    )
    assert names.directory_of("a/dist/b/dist/c") == ("a/dist", False)
    assert names.directory_of("node_modules/.cache/x") == ("node_modules/.cache", False)
    assert names.directory_of("node_modules/pkg/dist/x") is None
    assert names.directory_of(".venv/lib/__pycache__/x") is None
    assert names.directory_of(".venv/lib/__pycache__/x", in_packages=True) == (
        ".venv/lib/__pycache__",
        True,
    )
    assert names.directory_of("src/a.py") is None


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "ws"
    (root / "src").mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    (root / ".gitignore").write_text("dist/\n.coverage\n__pycache__/\n.env\n")
    (root / "src/a.py").write_text("A = 1\n")
    (root / "package.json").write_text("{}")
    (root / ".env").write_text("KEY=hunter2\n")
    (root / "dist").mkdir()
    (root / "dist/old").write_text("old")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    return root


def test_where_a_check_may_write(project):
    paths = ["dist/x", "src/__pycache__/a.pyc", "build/x", "src/a.py", ".coverage"]
    root = os.path.realpath(project)
    assert fillable(root, NAMES, paths) == {
        "dist/x": "dist",
        "src/__pycache__/a.pyc": "src/__pycache__",
        ".coverage": ".coverage",
    }
    (project / ".coverage").write_text("x")
    outputs, caches = writable_places(root, NAMES)
    assert {"dist", ".coverage"} <= set(outputs) and "build" not in outputs
    assert "__pycache__" in caches
    # Somebody keeps a file in a cache: then none with that name is one.
    (project / "src/__pycache__").mkdir()
    (project / "src/__pycache__/kept").write_text("x")
    subprocess.run(["git", "add", "-f", "src/__pycache__/kept"], cwd=project, check=True)
    assert "src/__pycache__/a.pyc" not in fillable(root, NAMES, paths)
    assert "__pycache__" not in writable_places(root, NAMES)[1]


@pytest.fixture
def shell(project):
    sandbox = make_sandbox(project, unreadable=(str(project / ".env"),))
    return SandboxedShellBackend(root_dir=project, sandbox=sandbox, inherit_env=True)


def attempt(shell, command, **kwargs):
    trial = Trial(check=True)
    with shell_access(ShellAccess(trial=trial)):
        return shell._execute(command, **{"timeout": None, **kwargs}), trial


def state(root):
    return {
        str(p.relative_to(root)): p.read_text()
        for p in root.rglob("*")
        if p.is_file() and ".git" not in p.relative_to(root).parts
    }


@needs_check
@pytest.mark.parametrize(
    ("command", "made"),
    [
        ("echo n > dist/new", {"dist/old": "old", "dist/new": "n"}),
        ("echo n > dist/old", {"dist/old": "n"}),
        # What a build script does. The directory comes back with nothing old in it.
        ("rm -rf dist && mkdir dist && echo n > dist/new", {"dist/new": "n"}),
        ("rm -rf dist", {}),
        ("mkdir -p src/__pycache__ && echo n > src/__pycache__/x", {"src/__pycache__/x": "n"}),
        ("echo n > .coverage", {".coverage": "n"}),
        (
            'echo n > "$TMPDIR/harness-test-check" && rm "$TMPDIR/harness-test-check"',
            {"dist/old": "old"},
        ),
    ],
)
def test_caches_and_build_output_stay(shell, project, command, made):
    before = {k: v for k, v in state(project).items() if not k.startswith("dist/")}
    if "dist" not in command:
        made = {"dist/old": "old", **made}
    response, trial = attempt(shell, f"{command}; echo done; exit 3")
    assert trial.clean, (trial.denied, trial.problem)
    # A failed check is a result like any other.
    assert response.output.startswith("done") and response.exit_code == 3
    after = {k: v.strip() for k, v in state(project).items()}
    assert after == {k: v.strip() for k, v in (before | made).items()}


@needs_check
@pytest.mark.parametrize(
    "command",
    [
        "echo x >> src/a.py 2>/dev/null; true",
        "touch new 2>/dev/null; true",
        "rm src/a.py 2>/dev/null; true",
        "mv src lib 2>/dev/null; true",
        "chmod 700 src 2>/dev/null; true",
        "mkdir build 2>/dev/null; true",
        "echo x > dist/new; echo x > new 2>/dev/null; true",
        "git add -A 2>/dev/null; git commit -qm x 2>/dev/null; true",
        "git config a.b c 2>/dev/null; echo x > .git/x 2>/dev/null; true",
        "ln -s /etc dist/../link 2>/dev/null; true",
    ],
)
def test_any_other_change_is_found_and_has_no_effect(shell, project, command):
    def everything():
        return {str(p): p.lstat().st_mode for p in project.rglob("*")} | state(project)

    before = everything()
    response, trial = attempt(shell, command)
    assert not trial.clean and trial.denied and response.output == ""
    after = everything()
    if sandbox_module.available_sandbox() is not sandbox_module.Bubblewrap:
        # Without an overlay, build output from before the command was stopped stays.
        for path in ("dist/new", str(project / "dist/new")):
            after.pop(path, None)
    assert after == before


@needs_check
def test_a_file_that_is_only_opened_or_touched_is_not_changed(shell):
    _, trial = attempt(shell, "python3 -c \"open('src/a.py', 'r+').close()\"")
    if can_check() and sandbox_module.available_sandbox() is sandbox_module.Bubblewrap:
        assert trial.clean


@needs_check
def test_what_it_lacked_is_no_result(shell):
    _, trial = attempt(shell, "cat .env")
    assert not trial.clean
    _, trial = attempt(
        shell, "python3 -c \"import socket; socket.create_connection(('192.0.2.1', 80), 3)\""
    )
    assert not trial.clean and "network" in (trial.denied or [trial.problem])[0]


@needs_check
def test_nothing_is_left_of_an_attempt(shell):
    attempt(shell, "touch new; true")
    parent = os.path.dirname(shell.sandbox.limits.prepared or shell.sandbox.limits.tmp)
    left = os.listdir(parent)
    assert not [name for name in left if name.startswith("check-")]


@needs_check
def test_a_link_in_place_of_a_build_directory_is_not_followed(shell, project, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere/kept").write_text("x")
    (project / "dist/old").unlink()
    (project / "dist").rmdir()
    (project / "dist").symlink_to(tmp_path / "elsewhere")
    attempt(shell, "rm dist && mkdir dist && echo n > dist/kept")
    assert (tmp_path / "elsewhere/kept").read_text() == "x"


@needs_check
def test_gradle_gets_a_home_that_it_can_write(shell, project):
    (project / "gradlew").write_text('echo x > "$GRADLE_USER_HOME/lock" && echo built\n')
    response, trial = attempt(shell, "sh gradlew build")
    assert trial.clean, trial.reason
    assert "built" in response.output


TEST = "def test_a():\n    assert True\n"
WRITES = "def test_a():\n    open('made', 'a').write('x')\n"


async def run(tmp_path, monkeypatch, text, answers=(), mode="ask"):
    """A session in a workspace with one test file."""
    import test_trial

    def fake_client(**kwargs):
        (tmp_path / "ws/test_it.py").write_text(text)
        return FakeClient(**kwargs)

    monkeypatch.setattr(test_trial, "FakeClient", fake_client)
    command = "python3 -m pytest -q test_it.py"
    monkeypatch.setenv("PATH", f"{os.path.dirname(os.sys.executable)}:{os.environ['PATH']}")
    return await session(tmp_path, [command], answers, mode)


@needs_check
async def test_tests_run_without_a_question(tmp_path, monkeypatch):
    client, (result,), events, _ = await run(tmp_path, monkeypatch, TEST)
    assert client.requests == [] and "1 passed" in result.text
    (event,) = [e for e in events if e["type"] == "permission"]
    assert (event["decision"], event["decided_by"], event["trial"]) == ("allow", "policy", True)


@needs_check
async def test_tests_that_write_are_asked_for_and_then_run_once(tmp_path, monkeypatch):
    client, (result,), _, workspace = await run(tmp_path, monkeypatch, WRITES, ["approve"])
    (request,) = client.requests
    assert "only write caches and build output" in request.title and "made" in request.title
    assert "1 passed" in result.text and (workspace / "made").read_text() == "x"


@needs_check
async def test_a_rejected_check_has_no_effect(tmp_path, monkeypatch):
    _, (result,), _, workspace = await run(tmp_path, monkeypatch, WRITES, ["reject"])
    assert result.status == "error" and not (workspace / "made").exists()


def test_without_an_overlay_or_a_log_there_is_no_check(monkeypatch):
    monkeypatch.setattr(sandbox_module, "available_sandbox", lambda: None)
    assert can_check.__wrapped__() is False
