"""Symbolic links: a change through one is judged by where it leads, and removing one is harmless."""

import os
import tempfile
from pathlib import Path

import pytest
from test_zones import ASKED, FREE, MODES, WRITE, decisions, git, put

from agent_harness.permissions import default_policy
from agent_harness.runtime.sandbox import PlainShellBackend


@pytest.fixture
def places():
    """A project, a directory outside of it, and one below /tmp, with the same links in each place
    where files may be deleted without a question, and in the project itself."""
    with (
        tempfile.TemporaryDirectory(dir="/var/tmp") as directory,
        tempfile.TemporaryDirectory(dir="/tmp") as temporary,
    ):
        base = Path(directory).resolve()
        ws, outside = base / "ws", base / "outside"
        put(base, "ws/src/a.py", "outside/f")
        git(ws, "init", "-q")
        (ws / ".gitignore").write_text("build/\nnode_modules/\n")
        git(ws, "add", ".")
        git(ws, "commit", "-qm", "x")
        put(ws, "build/o", "node_modules/a/x.js")
        for place in (Path(temporary), ws / "build", ws):
            (place / "gitdir").symlink_to(ws / ".git")
            (place / "code").symlink_to(ws / "src")
            (place / "file").symlink_to(ws / "src/a.py")
            (place / "packages").symlink_to(ws / "node_modules/a")
            (place / "out").symlink_to(outside)
            (place / "gone").symlink_to(ws / "nothing")
        yield ws, temporary


PLACES = pytest.mark.parametrize("place", ["{tmp}", "build", "."])


@PLACES
@pytest.mark.parametrize(
    "command",
    [
        "mv {p}/gitdir/config /tmp/foo",
        "rm {p}/gitdir/config",
        "echo x > {p}/gitdir/config",
        "cp src/a.py {p}/gitdir/config",
        "mv src/a.py {p}/gitdir/hooks/",
        "cd {p}/gitdir && mv config /tmp/foo",
        "rm -rf {p}/gitdir/",
        "rm -rf {p}/gitdir/*",
        "rm -rf {p}/gitdir/.",
        "rm {p}/g*/config",
        "rm {p}/code/a.py",
        "mv {p}/code/a.py /tmp/foo",
        "rm {p}/code/../src/a.py",
        "rm -rf {p}/code/",
        "rm -rf {p}/*/",
        "truncate -s 0 {p}/file",
        "find {p}/code/ -name '*.py' -delete",
        "sed -i s/a/b/ {p}/packages/x.js",
        "rm {p}/packages/x.js",
        "touch {p}/out/f",
        "echo x > {p}/out/f",
        "rm {p}/out/f",
        "python3 -c \"import os; os.remove('{p}/code/a.py')\"",
    ],
)
def test_a_change_through_a_link_is_one_of_what_it_leads_to(places, place, command):
    ws, temporary = places
    command = command.format(p=place.format(tmp=temporary))
    assert decisions(ws, command) == ASKED


@PLACES
@pytest.mark.parametrize(
    "command", ["echo x > {p}/file", "touch {p}/code/b.py", "chmod +x {p}/file"]
)
def test_an_ordinary_write_stays_one_through_a_link(places, place, command):
    ws, temporary = places
    assert decisions(ws, command.format(p=place.format(tmp=temporary))) == WRITE


@PLACES
@pytest.mark.parametrize(
    "command",
    [
        *(f"rm {{p}}/{name}" for name in ("gitdir", "code", "file", "packages", "out", "gone")),
        "rm -rf {p}/gitdir",
        "unlink {p}/code",
        "rm {p}/code {p}/out",
    ],
)
def test_a_link_can_be_removed(places, place, command):
    ws, temporary = places
    expected = WRITE if place == "." else FREE
    assert decisions(ws, command.format(p=place.format(tmp=temporary))) == expected


@PLACES
def test_a_link_can_be_moved(places, place):
    ws, temporary = places
    place = place.format(tmp=temporary)
    assert decisions(ws, f"mv {place}/gitdir {place}/other") == WRITE
    assert decisions(ws, f"mv {place}/code /tmp/other") == WRITE


def test_removing_a_link_does_not_cover_the_rest_of_the_line(places):
    ws, _ = places
    assert decisions(ws, "rm code src/a.py") == ASKED
    assert decisions(ws, "unlink src/a.py") == ASKED
    (ws / "node_modules/linked").symlink_to(ws / "src")
    assert decisions(ws, "rm node_modules/linked") == ASKED  # a package that is installed so
    (ws / "sub").mkdir()
    (ws / "sub/node_modules").symlink_to(ws / "node_modules")
    assert decisions(ws, "rm sub/node_modules") == WRITE


@pytest.mark.parametrize(
    "command",
    [
        "ln -s .git /tmp/gitdir-new; mv /tmp/gitdir-new/config /tmp/foo",
        "ln -s {ws}/src /tmp/code-new && rm /tmp/code-new/a.py",
        'ln -s "$(pwd)/src" /tmp/code-new && rm /tmp/code-new/a.py',
        "ln -s {ws}/src /tmp/code-new && rm /tmp/code-*/a.py",
        "ln -s {ws}/src /tmp && rm -rf /tmp/src/",
        "ln -sfn {ws}/src {tmp}/out && rm {tmp}/out/a.py",
        "cd /tmp && ln -s {ws}/src new && cd new && rm a.py",
        "cd /tmp && ln -s {ws}/src/a.py && truncate -s 0 a.py",
    ],
)
def test_a_link_that_the_same_line_makes(places, command):
    ws, temporary = places
    assert decisions(ws, command.format(ws=ws, tmp=temporary)) == ASKED


def test_the_workspace_may_be_behind_a_link(places, tmp_path):
    ws, _ = places
    (tmp_path / "link").symlink_to(ws)
    assert decisions(tmp_path / "link", "rm -rf build") == FREE
    assert decisions(tmp_path / "link", "rm code") == WRITE
    assert decisions(tmp_path / "link", "rm code/a.py") == ASKED


@PLACES
def test_the_delete_tool(places, place):
    ws, temporary = places
    place = Path(ws, place.format(tmp=temporary))

    def decide(name):
        call = {"file_path": f"{place}/{name}"}
        gates = [default_policy().orchestrator_gate(m, ws) for m in MODES]
        return [g.check_call("delete", call).decision.value for g in gates]

    expected = ASKED if place == Path(temporary) else WRITE if place == ws else FREE
    for name in ("gitdir", "code", "packages", "out", "gone"):
        assert decide(name) == expected, name
    for name in ("gitdir/config", "code/a.py", "packages/x.js", "out/f"):
        assert decide(name) == ASKED, name


@pytest.mark.parametrize("absolute", [True, False])
def test_the_delete_tool_removes_the_link_only(places, absolute):
    ws, _ = places
    backend = PlainShellBackend(root_dir=str(ws), virtual_mode=False, env=dict(os.environ))
    assert backend.delete(str(ws / "code") if absolute else "code").error is None
    assert not (ws / "code").is_symlink() and (ws / "src/a.py").exists()
