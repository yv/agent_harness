"""Commands that real runs were asked about for no good reason, or that were taken for others."""

import subprocess
import tempfile
from pathlib import Path

import pytest

from agent_harness.permissions import (
    ClassifierConfig,
    CredentialSources,
    Effect,
    classify,
    default_policy,
    find_credentials,
)
from agent_harness.runtime.permissions import leaves_sandbox

CONFIG = ClassifierConfig(
    workspace="/ws", home="/home/u", credentials=CredentialSources(("/ws/.env",))
)


def gate(workspace="/ws", mode="accept_edits", **options):
    policy = default_policy()
    options = {"contained": True, "sandboxed": True, **options}
    return policy.orchestrator_gate(mode, str(workspace), **options)


# --- the sandbox's temporary directory -----------------------------------------------------


@pytest.mark.parametrize("backend", ["seatbelt", "bwrap"])
def test_shell_tmpdir_uses_the_path_seen_by_the_command(tmp_path, backend):
    import shlex

    from agent_harness.runtime.sandbox import Bubblewrap, Limits, Seatbelt, shell_tmpdir

    workspace = tmp_path / "workspace"
    scratch = tmp_path / "scratch space"
    workspace.mkdir()
    scratch.mkdir()
    limits = Limits(workspace=str(workspace), tmp=str(scratch))
    sandbox = Seatbelt(limits) if backend == "seatbelt" else Bubblewrap(limits)
    expected = str(scratch) if backend == "seatbelt" else "/tmp"
    assert shell_tmpdir(sandbox) == expected
    assert f"TMPDIR={expected}" in shlex.split(sandbox.wrap("true"))
    session = gate(workspace, private_tmp=str(scratch), shell_tmpdir=shell_tmpdir(sandbox))
    for command in (
        'echo ok > "$TMPDIR/log"',
        'cp fixture "${TMPDIR}/copy"',
        'D="$TMPDIR/foo"; rm -rf "$D"',
        'D=$TMPDIR/foo; rm -rf "${D}"',
        'COOKIE="$TMPDIR/pp-cookies.txt" && rm -f "$COOKIE"',
        'cd . && COOKIE="$TMPDIR/pp-cookies.txt" && rm -f "$COOKIE"',
        'rm -rf "$TMPDIR/foo/"*',
    ):
        verdict = session.check(command)
        assert verdict.decision == "allow"
        assert verdict.classification.effect == Effect.WRITE
        assert any(
            p.startswith(f"{expected}/")
            for part in verdict.classification.parts
            for p in part.touches
        )
    (scratch / "link").symlink_to(workspace, target_is_directory=True)
    assert session.check('rm -rf "$TMPDIR/link/src"').decision == "ask"
    if backend == "seatbelt":
        assert session.check("D=$TMPDIR/foo; rm -rf $D").decision == "ask"


def test_unquoted_simple_temporary_path_alias(tmp_path):
    session = gate(shell_tmpdir=str(tmp_path))
    assert session.check("D=$TMPDIR/foo; rm -rf $D").decision == "allow"


@pytest.mark.parametrize(
    "command",
    [
        'D=/ws/src; false && D="$TMPDIR/foo"; rm -rf "$D"',
        'D=/ws/src; false && D="$TMPDIR/foo" && true; rm -rf "$D"',
        'D=/ws/src; true && D="$TMPDIR/foo" && false || rm -rf "$D"',
        'D=/ws/src; { D="$TMPDIR/foo"; } | cat; rm -rf "$D"',
        'D=/ws/src; D="$TMPDIR/foo" & rm -rf "$D"',
        'D=/ws/src; (D="$TMPDIR/foo"); rm -rf "$D"',
        'D=/ws/src; if false; then D="$TMPDIR/foo"; fi; rm -rf "$D"',
        'D=/ws/src; { D="$TMPDIR/foo"; } > /ws/missing/log; rm -rf "$D"',
        'D="$TMPDIR/foo"; read D; rm -rf "$D"',
        'D="$TMPDIR/foo"; unset D; rm -rf "$D"',
        'D="$TMPDIR/foo"; D=$(cat path); rm -rf "$D"',
        'D="$TMPDIR/foo"; D=/ws/src bash -c \'rm -rf "$D"\'',
        'D="$TMPDIR/foo"; D=/ws/src :; rm -rf "$D"',
        'D="$TMPDIR/foo"; rm -rf "$D" /ws/src',
        'rm -rf "$TMPDIR/link/src"',
    ],
)
def test_a_temporary_path_is_used_only_when_known(tmp_path, command):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    (scratch / "link").symlink_to(workspace, target_is_directory=True)
    session = gate(workspace, shell_tmpdir=str(scratch))
    command = command.replace("/ws/src", str(workspace / "src"))
    verdict = session.check(command)
    assert verdict.decision == "ask"
    assert any(part.effect == Effect.DESTRUCTIVE for part in verdict.classification.parts)


def test_outside_approval_uses_no_sandbox_tmpdir(tmp_path):
    session = gate(shell_tmpdir=str(tmp_path), unsandboxed=("ps",))
    for command, access in (
        ('rm -rf "$TMPDIR/foo"', frozenset({"outside"})),
        ('rm -rf "$TMPDIR/foo"; ps', frozenset()),
    ):
        verdict = session.check(command, access)
        assert verdict.decision == "ask"
        assert verdict.outside
        assert verdict.classification.effect == Effect.DESTRUCTIVE


# --- pipes -----------------------------------------------------------------------------------


@pytest.mark.parametrize("tail", ["| tail", "2>&1 | tail", "2>&1 | cat 2>&1 | tail", "< f | tail"])
@pytest.mark.parametrize("before", ["", "x=1 && ", "ls | wc && "])
def test_a_cd_in_front_of_a_pipe_holds_for_its_first_command(before, tail):
    result = classify(f"cd /tmp/x && {before}rm -f b.aot && ls {tail}", "/ws", CONFIG)
    assert [p.rule for p in result.parts if p.text.startswith("rm")] == ["rm: temporary files"]
    result = classify(f"cd /tmp/x && {before}rm -f b.aot {tail}", "/ws", CONFIG)
    assert result.effect == Effect.WRITE


@pytest.mark.parametrize("place", ["/ws", "/home/u"])
def test_a_pipe_does_not_make_a_delete_elsewhere_temporary(place):
    result = classify(f"cd {place} && rm -rf src 2>&1 | tail", "/ws", CONFIG)
    assert result.effect == Effect.DESTRUCTIVE


@pytest.mark.parametrize(
    "command",
    [
        "cat .env && ls 2>&1 | wc -l",
        "cat .env || ls 2>&1 | wc -l",
        "cat .env && ls 2>&1 | wc -l > n",
        "cat .env && ls 2>&1 | cat 2>&1 | wc -l",
        "cat .env && ls < f | wc -l",
        "for i in 1 2; do cat .env && ls 2>&1 | wc -l; done",
        "ls && cat .env && ls 2>&1 | wc -l",
    ],
)
def test_what_stands_before_a_pipe_is_shown_and_not_counted(command):
    assert "secret" in classify(command, "/ws", CONFIG).flags


@pytest.mark.parametrize("command", ["cat .env 2>&1 | wc -l", "ls && cat .env 2>&1 | wc -l"])
def test_what_is_in_the_pipe_is_only_counted(command):
    assert "secret" not in classify(command, "/ws", CONFIG).flags


def test_a_group_is_in_the_pipe_as_a_whole():
    for command in ("{ cat .env && ls; } 2>&1 | wc -l", "(cat .env && ls) 2>&1 | wc -l"):
        assert "secret" not in classify(command, "/ws", CONFIG).flags


# --- redirects behind the word of a here-document --------------------------------------------

BEHIND = [
    "cat <<'X' 2>&1 | tr a b\naa\nX",
    "cat <<X 2>/dev/null | tr a b\naa\nX",
    "cat <<'X' 2>&1 && echo c\naa\nX",
    "cat <<'X' > /dev/null 2>&1 && echo c\naa\nX",
    "cat <<-X 2>&1 | tr a b\n\taa\n\tX\necho d",
    "cat <<'X' 2>&1 | tr a b\naa <<Y 2>&1 | c\nX",
]


@pytest.mark.parametrize("command", BEHIND)
def test_a_redirect_behind_a_here_document_is_understood(command, tmp_path):
    from ast_grep_py import SgRoot

    from agent_harness.permissions.shell_text import with_redirects_first

    assert classify(command, "/ws", CONFIG).effect.rank <= Effect.WRITE.rank
    moved, _ = with_redirects_first(command, SgRoot(command, "bash").root())

    def output(line):
        return subprocess.run(
            ["bash", "-c", line], cwd=tmp_path, capture_output=True, check=True
        ).stdout

    assert output(moved) == output(command) != b""


@pytest.mark.parametrize(
    "command",
    [
        "cat <<'X' 2>&1 | rm -rf src\na\nX",
        "cat <<'X' 2>&1 | tail\na\nX\nrm -rf src",
        "cat <<X 2>&1 | tail\n$(rm -rf src)\nX",
        "rm -rf src <<'X' 2>&1 | tail\na\nX",
    ],
)
def test_nothing_hides_behind_such_a_redirect(command):
    assert classify(command, "/ws", CONFIG).effect == Effect.DESTRUCTIVE


# --- Python in the sandbox -------------------------------------------------------------------


@pytest.mark.parametrize(
    "command",
    [
        "python3.12 /tmp/edit_init.py",
        "/tmp/es_venv/bin/python -m pytest -q 2>&1 | tail -5",
        "/tmp/es_venv/bin/python3.12 -c 'import json'",
        "PYTHONPATH=/tmp/es_stub:src python3.12 -m pytest",
        "env PYTHONPATH=/tmp/es_stub python3 -m unittest",
    ],
)
def test_code_below_tmp_runs_only_in_the_sandbox(command):
    verdict = gate().check(command)
    assert verdict.decision == "allow" and verdict.code
    assert gate(contained=False).check(command).decision == "ask"
    assert gate(mode="strict", contained=False).check(command).decision == "refuse"


@pytest.mark.parametrize(
    "command",
    [
        "/tmp/env/bin/python -c 'import shutil; shutil.rmtree(\"src\")'",
        "/tmp/env/bin/python -c 'print(open(\".env\").read())'",
        "/tmp/env/bin/python -m pip uninstall x",
        "/tmp/env/../../bin/python x.py",
        "/opt/env/bin/python x.py",
        "python3 /tmp/../etc/x.py",
        "sudo python3 /tmp/x.py",
        "LD_PRELOAD=/tmp/x.so python3 /tmp/x.py",
        "env LD_PRELOAD=/tmp/x.so /tmp/env/bin/python -m pytest",
        "PYTHONPATH=/opt/x python3 /tmp/x.py",
        "PYTHONPATH=src gh pr view 3",
        "python3 -m pip install x",
        "python3 -W error::app.Warning -m pytest",
    ],
)
def test_other_forms_are_still_asked_about(command):
    assert gate(credentials=CONFIG.credentials).check(command).decision == "ask"


@pytest.mark.parametrize(
    "command",
    ["uv pip install --python /tmp/env x", "/tmp/env/bin/python -m pip install x",
     ".venv/bin/python -m pip install -e ."],
)  # fmt: skip
def test_packages_go_into_an_environment_through_the_gateway(command):
    verdict = gate().check(command)
    assert verdict.decision == "ask" and verdict.wants == {"registries"}
    assert verdict.code and not leaves_sandbox(verdict)
    assert gate(contained=False).check(command).decision == "ask"


def test_a_module_below_tmp_is_code_and_one_of_the_project_too(tmp_path):
    (tmp_path / "src" / "app").mkdir(parents=True)
    (tmp_path / "src" / "app" / "__main__.py").write_text("")
    here = gate(tmp_path)
    assert here.check("PYTHONPATH=src python3 -m app").decision == "allow"
    assert here.check("PYTHONPATH=src python3 -c 'import app'").code
    assert here.check("python3 -m other").decision == "ask"


# --- `timeout` -------------------------------------------------------------------------------


@pytest.fixture
def tools():
    """A directory for programs that is not below /tmp, where pytest works on Linux: a `gh` that
    lies there is not taken for the real one."""
    with tempfile.TemporaryDirectory(dir="/var/tmp") as directory:
        yield Path(directory).resolve()


@pytest.mark.parametrize(
    ("command", "decision"),
    [
        ("timeout 60 gh pr view 3", "ask"),
        ("timeout -k 5 60s gh pr checks 3", "ask"),
        ("timeout 60 gh auth status", "ask"),
        ("timeout 60 gh auth status --show-token", "ask"),
        ("timeout 60 gh pr merge 3", "ask"),
        ("timeout 60 env gh pr view 3", "ask"),
        ("timeout 60 npm ci", "allow"),
        ("timeout 60 npm install evil", "ask"),
        ("cargo --version", "allow"),
        ("timeout 60 cargo fetch", "allow"),
        ("cargo doc --no-deps", "allow"),
        ("cargo add evil", "ask"),
        ("cargo update", "ask"),
        ("cargo install evil", "ask"),
        ("cargo publish", "ask"),
    ],
)
def test_timeout_changes_nothing(command, decision, tools):
    for name in ("gh", "timeout"):
        (tools / name).write_text("#!/bin/sh\n")
        (tools / name).chmod(0o755)
    assert gate(path=str(tools)).check(command).decision == decision


# --- `git push` ------------------------------------------------------------------------------


@pytest.fixture
def repository(tmp_path):
    for line in (
        "init -b main",
        "remote add origin https://TOKEN@github.com/u/x.git",
        "remote add fork git@github.com:me/x.git",
    ):
        subprocess.run(["git", *line.split()], cwd=tmp_path, check=True, capture_output=True)
    return tmp_path


HARM = ", and may overwrite or delete what is there"
ORIGIN = "`https://github.com/u/x.git`"


@pytest.mark.parametrize(
    ("command", "where", "always"),
    [
        ("git push", f"pushes to `origin` ({ORIGIN})", True),
        ("timeout 9 git push -u origin main", f"pushes to `origin` ({ORIGIN})", True),
        (
            "git push ssh://git@github.com/u/x.git main",
            f"pushes to `ssh://git@github.com/u/x.git`, not to the address of `origin` ({ORIGIN})",
            False,
        ),
        (
            "git push --force fork",
            f"pushes to `fork` (`git@github.com:me/x.git`), not to the address of `origin` ({ORIGIN})"
            + HARM,
            False,
        ),
    ],
)
def test_the_question_names_where_a_push_goes(repository, command, where, always):
    verdict = gate(repository).check(command)
    assert verdict.decision == "ask" and verdict.request_text() == f"`{command}` {where}"
    assert bool(verdict.keys) == always


def test_a_push_follows_the_settings_of_the_branch(repository):
    subprocess.run(["git", "config", "branch.main.pushRemote", "fork"], cwd=repository, check=True)
    assert "`fork`" in gate(repository).check("git push").request_text()


def test_a_push_that_cannot_be_followed_does_not_name_an_address(repository):
    for command in ("git -C .. push", "git -c remote.origin.url=x:y push origin", "git push $X"):
        verdict = gate(repository).check(command)
        assert verdict.decision == "ask" and "pushes to" not in verdict.request_text()


def test_credentials_are_found_as_before(tmp_path):
    (tmp_path / ".env").write_text("API_KEY=x\n")
    policy = default_policy()
    found = find_credentials(str(tmp_path), policy.tables.credentials, tmp_path)
    verdict = gate(tmp_path, mode="auto", credentials=found).check("cat .env && ls 2>&1 | wc -l")
    assert verdict.decision == "ask"
