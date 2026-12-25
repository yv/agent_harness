"""The `PATH` of the user's terminal, for shell commands."""

import os
import time

import pytest

from agent_harness.bundle import load_bundle
from agent_harness.runtime import HarnessContext, terminal
from agent_harness.runtime.orchestrator import shell_backend
from agent_harness.runtime.terminal import terminal_path

ENV = {"PATH": "/usr/bin:/bin"}


@pytest.fixture
def shell(tmp_path, monkeypatch):
    """A login shell whose start file is the text passed to the fixture."""

    def make(start, name="zsh"):
        path = tmp_path / name
        # Called as `zsh -i -l -c COMMAND`.
        path.write_text(f'#!/bin/sh\n{start}\nexec /bin/sh -c "$4"\n')
        path.chmod(0o755)
        monkeypatch.setenv("SHELL", str(path))

    return make


def test_the_terminals_path_comes_first(tmp_path, shell):
    shell("echo Welcome; export PATH=/opt/node/bin:/usr/bin")
    assert terminal_path(tmp_path, ENV) == "/opt/node/bin:/usr/bin:/bin"


def test_the_shell_starts_in_the_directory(tmp_path, shell):
    (tmp_path / "project").mkdir()
    shell("export PATH=$(pwd -P)/tools:$PATH")
    found = terminal_path(tmp_path / "project", ENV)
    assert found.split(":")[0] == os.path.realpath(tmp_path / "project" / "tools")


def test_the_link_that_fnm_makes_for_a_shell_is_resolved(tmp_path, shell):
    (tmp_path / "v22" / "bin").mkdir(parents=True)
    (tmp_path / "fnm_multishells").mkdir()
    (tmp_path / "fnm_multishells" / "1_2").symlink_to(tmp_path / "v22")
    shell(f"export PATH={tmp_path}/fnm_multishells/1_2/bin:$PATH")
    assert terminal_path(tmp_path, ENV).split(":")[0] == os.path.realpath(tmp_path / "v22/bin")


def test_relative_entries_are_left_out(tmp_path, shell):
    shell("export PATH=.:node_modules/.bin::/usr/bin")
    assert terminal_path(tmp_path, ENV) == "/usr/bin:/bin"


@pytest.mark.parametrize("start", ["exit 1", "exec sleep 30"])
def test_a_shell_that_gives_no_answer(tmp_path, shell, monkeypatch, start):
    monkeypatch.setattr(terminal, "SECONDS", 0.3)
    shell(start)
    begin = time.monotonic()
    assert terminal_path(tmp_path, ENV) is None and time.monotonic() - begin < 5


def test_an_unknown_shell_is_not_started(tmp_path, shell):
    shell("touch started", name="csh")
    assert terminal_path(tmp_path, ENV) is None and not (tmp_path / "started").exists()


def test_commands_get_the_path(tmp_path):
    ctx = HarnessContext(bundle=load_bundle(), models=None, cwd=tmp_path, path="/opt/x:/usr/bin")
    assert shell_backend(ctx).execute("echo $PATH").output.strip() == "/opt/x:/usr/bin"
