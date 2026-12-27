"""Ephemeral files: what counts as one, and what the policy allows because of it."""

import os
import subprocess
import tempfile
from pathlib import Path

import pytest

from agent_harness.permissions import CredentialSources, default_policy
from agent_harness.permissions.zones import only_ignored

MODES = ("ask", "accept_edits", "auto", "strict")


def git(root, *arguments):
    identity = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *identity, *arguments], cwd=root, check=True, capture_output=True)


def put(root, *names):
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x")


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    git(root, "init", "-q")
    (root / ".gitignore").write_text("build/\ndist/\n__pycache__/\n.env\ndata/\nnode_modules/\n")
    put(root, "src/a.py", "notes.md")
    git(root, "add", ".")
    git(root, "commit", "-qm", "x")
    put(root, "build/o", "pkg/dist/x.whl", "src/__pycache__/a.pyc", "data/orders.json")
    return root


def decisions(root, command, credentials=()):
    sources = CredentialSources(tuple(str(root / c) for c in credentials))
    policy = default_policy()
    return [
        policy.orchestrator_gate(m, root, credentials=sources).check(command).decision.value
        for m in MODES
    ]


FREE = ["allow"] * 4
ASKED = ["ask", "ask", "ask", "refuse"]
WRITE = ["ask", "allow", "allow", "allow"]


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf build",
        "rm -rf build pkg/dist",
        "rm -rf build/*",
        "cd pkg && rm -rf dist",
        "rm -rf src/__pycache__",
        "rm -rf node_modules/.cache",
        "mkdir -p build/out",
        "mkdir dist",
        "rm -f /tmp/some-file-of-a-session",
        "find . -name __pycache__ -exec rm -rf {} +",
        "find . -type d -name __pycache__ -prune -exec rm -rf {} \\;",
    ],
)
def test_ephemeral_files_can_go_in_every_mode(project, command):
    assert decisions(project, command) == FREE


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf src",
        "rm -rf data",
        "rm -rf build src",
        "rm -rf build/../src",
        "rm -rf build/*/",
        "rm -rf node_modules",
        "rm -rf node_modules/pkg/dist",
        "rm -rf build && rm notes.md",
        "find . -name __pycache__ -o -name src -exec rm -rf {} +",
        "find . -name build -exec rm -rf {} +",
        "find . -name '*' -exec rm -rf {} +",
        "git clean -fdX",
    ],
)
def test_everything_else_is_asked_for(project, command):
    assert decisions(project, command) == ASKED


@pytest.mark.parametrize("command", ["echo x > src/__pycache__/a.pyc", "cp notes.md build/"])
def test_own_content_in_a_cache_is_an_ordinary_write(project, command):
    assert decisions(project, command) == WRITE


def test_the_delete_tool_decides_like_rm(project):
    policy = default_policy()
    for path, expected in (("build", FREE), ("src/__pycache__", FREE), ("src", ASKED)):
        found = [
            policy.orchestrator_gate(m, project).check_call("delete", {"file_path": path})
            for m in MODES
        ]
        assert [v.decision.value for v in found] == expected, path


def test_the_trace_names_the_zone(project):
    event = default_policy().orchestrator_gate("ask", project).check("rm -rf build").event()
    assert event["parts"][0]["zone"] == "ephemeral"


# --- what makes a directory with a known name durable ------------------------------------


def test_a_tracked_file_in_it(project):
    git(project, "add", "-f", "build/o", "src/__pycache__/a.pyc")
    assert decisions(project, "rm -rf build") == ASKED
    assert decisions(project, "rm -rf src/__pycache__") == ASKED
    assert decisions(project, "find . -name __pycache__ -exec rm -rf {} +") == ASKED


def test_a_new_file_that_git_does_not_ignore(project):
    (project / ".gitignore").write_text("build/*\n!build/keep.txt\n")
    git(project, "commit", "-qam", "y")
    assert decisions(project, "rm -rf build") == FREE
    put(project, "build/keep.txt")
    assert decisions(project, "rm -rf build") == ASKED
    assert only_ignored(str(project), ["build"]) == []


def test_it_is_not_ignored_or_the_rule_is_new(project):
    put(project, "target/x")
    assert decisions(project, "rm -rf target") == ASKED
    with (project / ".gitignore").open("a") as file:
        file.write("target/\n")
    assert decisions(project, "rm -rf target") == ASKED
    # A worker may fill it all the same.
    assert only_ignored(str(project), ["target"]) == ["target"]
    git(project, "commit", "-qam", "y")
    assert decisions(project, "rm -rf target") == FREE


def test_the_exclude_list_of_the_repository_is_not_enough(project):
    put(project, "target/x")
    (project / ".git/info").mkdir(exist_ok=True)
    (project / ".git/info/exclude").write_text("target/\n")
    assert decisions(project, "rm -rf target") == ASKED


@pytest.fixture
def elsewhere():
    """A directory that is not below /tmp, where pytest works on Linux and files may go."""
    with tempfile.TemporaryDirectory(dir="/var/tmp") as directory:
        yield Path(directory).resolve()


def test_links(project, elsewhere):
    put(elsewhere, "x")
    (project / "dist").symlink_to(elsewhere)
    (project / "build/link").symlink_to(project / "src")
    assert decisions(project, "rm -rf dist/") == ASKED
    assert decisions(project, "rm -rf dist/x") == ASKED
    assert decisions(project, "rm -rf build/link/") == ASKED
    assert decisions(project, "rm -rf build/link/a.py") == ASKED
    assert decisions(project, "cd build/link && rm -rf a.py") == ASKED
    assert decisions(project, "rm -rf build") == FREE  # removes the link, not what it names


def test_a_credential_or_a_repository_in_it(project):
    put(project, "build/.env")
    assert decisions(project, "rm -rf build", ["build/.env"]) == ASKED
    (project / "pkg/dist/repo/.git").mkdir(parents=True)
    assert decisions(project, "rm -rf pkg/dist") == ASKED


def test_without_a_repository_only_caches_count(tmp_path):
    put(tmp_path, "build/o", "__pycache__/a.pyc")
    assert decisions(tmp_path, "rm -rf build") == ASKED
    assert decisions(tmp_path, "rm -rf __pycache__") == FREE


def test_git_without_an_answer(project, monkeypatch):
    monkeypatch.setenv("PATH", "/nowhere")
    assert decisions(project, "rm -rf build") == ASKED
    assert decisions(project, "rm -rf src/__pycache__") == ASKED


# --- moves --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "mv data /tmp/x",
        "mv src/a.py notes.md /tmp",
        "mv data build/",
        "mv notes.md src/__pycache__/n",
        "mv build/o notes.md /tmp/x",
    ],
)
def test_moving_something_durable_to_an_ephemeral_place_is_asked_for(project, command):
    assert decisions(project, command) == ASKED


@pytest.mark.parametrize(
    "command",
    [
        "mv notes.md src/",
        "mv build/o src/",
        "mv build/o /tmp/x",
        "mv /tmp/a /tmp/b",
        "cp -r data /tmp/x",
    ],
)
def test_other_moves_are_ordinary_writes(project, command):
    assert decisions(project, command) == WRITE


@pytest.mark.parametrize(
    "command",
    [
        "mv .env notes.txt",
        "mv .env build/",
        "cp .env build/.env",
        "cp .env config.txt",
        "ln .env config.txt",
        "cat .env > config.txt",
        "mv .env /tmp/x",
    ],
)
def test_a_credential_that_loses_its_protection_is_asked_for(project, command):
    put(project, ".env")
    assert decisions(project, command, [".env"]) == ASKED


@pytest.mark.parametrize(
    "command",
    ["mv .env .env.bak", "cp .env src/", "cp .env src", "cp .env.example .env"]
    + ["cut -d= -f1 .env > names.txt"],
)
def test_a_credential_that_stays_one_is_not(project, command):
    put(project, ".env", ".env.example")
    assert decisions(project, command, [".env"]) == WRITE


def test_a_refused_move_names_another_way(project):
    verdict = default_policy().orchestrator_gate("strict", project).check("mv data /tmp/x")
    assert "copy it" in verdict.refusal_text()


def test_the_question_says_what_happens_to_the_credential(project):
    put(project, ".env")
    gate = default_policy().orchestrator_gate(
        "auto", project, credentials=CredentialSources((str(project / ".env"),))
    )
    verdict = gate.check("mv .env notes.txt")
    assert "no longer protected as a credential file" in verdict.request_text()
    assert ".env.bak" in verdict.rejection_text()


def test_a_name_in_another_case(project):
    """Where the file system ignores case, `build` may be a tracked `Build`."""
    put(project, "Dist/tracked")
    git(project, "add", "-f", "Dist/tracked")
    if not os.path.exists(project / "dist"):
        pytest.skip("this file system does not ignore case")
    assert decisions(project, "rm -rf dist") == ASKED


def test_a_workspace_below_tmp_is_not_temporary(tmp_path):
    gate = default_policy().orchestrator_gate("strict", "/tmp/a/ws")
    for path in ("/tmp/a/ws", "/tmp/a", "/tmp"):
        assert gate.check(f"rm -rf {path}").decision == "refuse", path
        assert gate.check_call("delete", {"file_path": path}).decision == "refuse", path


@pytest.mark.parametrize(
    "command",
    [
        "touch node_modules/a/x.js",
        "sed -i s/a/b/ node_modules/a/x.js",
        "echo x > .venv/lib/x.py",
        "cp src/a.py pkg/node_modules/a/x.js",
        "cd node_modules && touch a",
        "mv node_modules old",
        "rm -rf Node_Modules",
        "python3 -c \"open('node_modules/a.js', 'w').write('x')\"",
    ],
)
def test_changing_installed_packages_by_hand_is_asked_for(project, command):
    assert decisions(project, command) == ASKED
    verdict = default_policy().orchestrator_gate("auto", project).check(command)
    assert "npm ci" in verdict.reason and verdict.keys == ()
    strict = default_policy().orchestrator_gate("strict", project).check(command)
    assert "Use the package manager" in strict.refusal_text()
    liberal = default_policy().orchestrator_gate("liberal", project).check(command)
    assert liberal.decision == "allow"


@pytest.mark.parametrize(
    "command",
    [
        "cp node_modules/a/x.js src/x.js",
        "touch node_modules/.cache/x",
        "npm install",
        "uv sync",
        "python3 -m venv .venv",
        "touch src/node_modules.txt",
    ],
)
def test_package_managers_and_reading_packages_are_not(project, command):
    gate = default_policy().orchestrator_gate("auto", project, contained=True)
    verdict = gate.check(command)
    assert verdict.decision == "allow" and not verdict.classification.flags


@pytest.mark.parametrize("tool", ["write_file", "edit_file", "delete"])
def test_the_file_tools_ask_before_changing_installed_packages(project, tool):
    gate = default_policy().orchestrator_gate("auto", project)
    verdict = gate.check_call(tool, {"file_path": "node_modules/a/x.js"})
    assert verdict.decision == "ask" and "npm ci" in verdict.reason
    assert tool == "delete" or gate.check_call(tool, {"file_path": "src/a.py"}) is None
    strict = default_policy().orchestrator_gate("strict", project)
    assert strict.check_call(tool, {"file_path": "node_modules/a/x.js"}).decision == "refuse"


@pytest.mark.parametrize("tool", ["write_file", "edit_file", "delete"])
def test_the_file_tools_follow_links_to_installed_packages(project, tmp_path, tool):
    put(project, "node_modules/a/x.js", "node_modules/.cache/x")
    (project / "packages").symlink_to("node_modules/a")
    (project / "cache").symlink_to("node_modules/.cache")
    (project / "code").symlink_to("src")
    (tmp_path / "link").symlink_to(project)
    # The workspace itself may be behind a link, too.
    for workspace in (project, tmp_path / "link"):
        for mode, decision in zip((*MODES, "liberal"), (*ASKED, "allow"), strict=True):
            gate = default_policy().orchestrator_gate(mode, workspace)
            verdict = gate.check_call(tool, {"file_path": "packages/x.js"})
            assert (verdict.decision if verdict else "allow") == decision, (workspace, mode)
        gate = default_policy().orchestrator_gate("auto", workspace)
        for name in ("code/a.py", "cache/x"):
            verdict = gate.check_call(tool, {"file_path": name})
            assert verdict is None or "npm ci" not in verdict.reason, name
