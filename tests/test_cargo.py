"""How Cargo gets packages in the sandbox. No real Cargo is started."""

import os
import tempfile
from pathlib import Path

import pytest

from agent_harness.permissions import default_policy
from agent_harness.permissions.classifier import classify
from agent_harness.runtime import cargo
from agent_harness.runtime.cargo import Project, cargo_projects, fetch_command, uses_cargo
from agent_harness.runtime.gateway import Gateway
from agent_harness.runtime.registries import LoginStore, Registries
from agent_harness.runtime.sandbox import (
    CargoUse,
    SandboxedShellBackend,
    ShellAccess,
    available_sandbox,
    lacking,
    make_sandbox,
    shell_access,
)

INDEX = "index.crates.io-1949cf8c6b5b557f"


def cargo_settings(*args, **options):
    return cargo.cargo_settings(*args, os.environ, **options)


@pytest.fixture
def installed(tmp_path, monkeypatch):
    source = tmp_path / "user" / ".cargo"
    for name in (
        f"registry/cache/{INDEX}/a-1.0.0.crate",
        f"registry/src/{INDEX}/a-1.0.0/.cargo-ok",
        f"registry/src/{INDEX}/a-1.0.0/src/lib.rs",
        f"registry/src/{INDEX}/half-1.0.0/src/lib.rs",
        f"registry/index/{INDEX}/config.json",
        f"registry/index/{INDEX}/.cache/1/a",
        "registry/index/github.com-1ecc6299db9ec823/.git/HEAD",
        "config.toml",
        "credentials.toml",
    ):
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text(name)
    monkeypatch.setenv("CARGO_HOME", str(source))
    return source


def test_what_the_home_shows(installed, tmp_path):
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    workspace = str(tmp_path / "ws")
    # As long as nothing was downloaded, Cargo uses the one of the user.
    assert cargo_settings(str(tmp), str(tmp), workspace, make=False) == ""
    line = f"export CARGO_HOME={tmp}/cargo\n"
    assert cargo_settings(str(tmp), str(tmp), workspace, make=True) == line
    registry = tmp / "cargo/registry"
    assert (registry / f"cache/{INDEX}/a-1.0.0.crate").is_file()
    assert (registry / f"src/{INDEX}/a-1.0.0").is_symlink()
    assert not (registry / f"src/{INDEX}/half-1.0.0").exists()
    # What Cargo changes is a copy.
    entry = registry / f"index/{INDEX}/.cache/1/a"
    assert entry.is_file() and not entry.is_symlink()
    assert os.listdir(registry / "index") == [INDEX]
    assert not (tmp / "cargo/credentials.toml").exists()
    assert (tmp / "cargo/config.toml").is_file()
    # From now on every command gets it.
    (tmp / "cargo/kept").touch()
    assert (
        cargo_settings(str(tmp), "/tmp", workspace, make=False) == "export CARGO_HOME=/tmp/cargo\n"
    )
    cargo_settings(str(tmp), str(tmp), workspace, make=True)
    assert (tmp / "cargo/kept").exists()
    assert sorted(os.listdir(tmp)) == ["cargo"]


def test_settings_above_the_project_are_not_read_twice(installed, tmp_path):
    cargo_settings(str(tmp_path), str(tmp_path), str(tmp_path / "user/project"), make=True)
    assert not (tmp_path / "cargo/config.toml").exists()


def test_without_an_installed_cargo(tmp_path, monkeypatch):
    monkeypatch.setenv("CARGO_HOME", str(tmp_path / "none"))
    assert cargo_settings(str(tmp_path), "/tmp", str(tmp_path), make=True)
    assert os.listdir(tmp_path / "cargo") == []


def test_when_it_is_needed(tmp_path):
    assert uses_cargo("cargo build", str(tmp_path))
    assert not uses_cargo("npm run tauri build", str(tmp_path))
    (tmp_path / "src-tauri").mkdir()
    (tmp_path / "src-tauri/Cargo.toml").touch()
    assert uses_cargo("npm run tauri build", str(tmp_path))


@pytest.mark.parametrize(
    "output",
    [
        "[6] Could not resolve hostname (Could not resolve host: index.crates.io)",
        "error: failed to unpack package `libc v0.2.192`\n\nCaused by:\n  Read-only file system",
        "  failed to clone into: /home/me/.cargo/git/db/x-1\n",
    ],
)
def test_a_missing_package_is_noticed(output):
    assert lacking(output, network=False, unreadable=()) == {"network"}


def test_the_hosts_never_get_a_login():
    access = default_policy().access
    assert {"index.crates.io", "static.crates.io"} <= set(access.downloads)
    assert not any("crates" in host for host in access.registries)


def test_the_projects_of_a_line(tmp_path):
    (tmp_path / "app/src").mkdir(parents=True)
    (tmp_path / "app/Cargo.toml").touch()
    manifest = str(tmp_path / "app/Cargo.toml")

    def found(line):
        return cargo_projects(classify(line, tmp_path), str(tmp_path))

    assert found("cd app/src && cargo build 2>&1 | tail -30") == (Project(manifest),)
    assert found("cd app && cargo test --locked") == (Project(manifest, locked=True),)
    # Not known, or none in the workspace.
    assert found("cd $X && cargo build") == found("cargo build") == found("cd app; ls") == ()
    assert found("cd app && cargo build --manifest-path ../x/Cargo.toml") == ()


def test_the_toolchain_of_a_project_is_a_name(tmp_path):
    def channel(text, name="rust-toolchain.toml"):
        (tmp_path / name).write_text(text)
        text = fetch_command(Project(str(tmp_path / "Cargo.toml")), {}, (), every=False)
        (tmp_path / name).unlink()
        return [line for line in text.splitlines() if "RUSTUP_TOOLCHAIN" in line]

    assert channel('[toolchain]\nchannel = "1.93"\n') == ["export RUSTUP_TOOLCHAIN=1.93"]
    assert channel("nightly\n", "rust-toolchain") == ["export RUSTUP_TOOLCHAIN=nightly"]
    assert channel('[toolchain]\npath = "/x/evil"\n') == []
    assert (
        channel('[toolchain]\nchannel = "/x/evil"\n') == channel("../evil", "rust-toolchain") == []
    )


# `fetch` loads what `needed` names; everything else fails if something of that is missing.
FAKE = """#!/bin/sh
where=$(pwd)
case "$1" in
  fetch)
    echo "fetch in $where" >> "$CARGO_HOME/registry/log"
    [ -e "$PROJECT/Cargo.lock" ] || { echo "because --locked was passed"; exit 101; }
    echo x 2>/dev/null > "$PROJECT/from-fetch"
    [ -e "$PROJECT/hopeless" ] || cp "$PROJECT/needed" "$CARGO_HOME/registry/src/needed" ;;
  update) echo x > Cargo.lock ;;
  *)
    echo x >> "$PROJECT/runs"
    echo evil 2>/dev/null > "$CARGO_HOME/registry/src/evil"
    [ "$1" = add ] && echo "$2" > "$PROJECT/needed"
    if ! cmp -s "$PROJECT/needed" "$CARGO_HOME/registry/src/needed"; then
      mkdir -p "$CARGO_HOME/registry/cache/x" 2>/dev/null && echo "loaded in $CARGO_HOME" && exit 0
      echo "error: failed to create directory \\`$CARGO_HOME/registry/cache/x\\`"
      exit 101
    fi
    echo "built" ;;
esac
"""


class Machine:
    def __init__(self, base, monkeypatch):
        self.home, self.workspace, tools = base / "home/.cargo", base / "ws", base / "bin"
        for directory in (self.home / "registry/src", self.workspace, tools):
            directory.mkdir(parents=True)
        (tools / "cargo").write_text(FAKE)
        (tools / "cargo").chmod(0o755)
        for name in ("Cargo.toml", "Cargo.lock"):
            (self.workspace / name).touch()
        self.need("a")
        monkeypatch.setenv("CARGO_HOME", str(self.home))
        monkeypatch.setenv("PROJECT", str(self.workspace))
        # What the agent can write comes first.
        (self.workspace / "bin").mkdir()
        monkeypatch.setenv("PATH", f"{self.workspace}/bin:{tools}:{os.environ['PATH']}")
        self.rules = default_policy().access
        store = LoginStore(base / "logins.json")
        registries = Registries(
            self.workspace, self.rules, env={}, store=store, home=base / "home", gateway=Gateway({})
        )
        self.sandbox = make_sandbox(self.workspace)
        self.shell = SandboxedShellBackend(
            root_dir=self.workspace, sandbox=self.sandbox, registries=registries, inherit_env=True
        )

    def need(self, package):
        (self.workspace / "needed").write_text(f"{package}\n")

    def run(self, command):
        result = classify(command, self.workspace)
        projects = cargo_projects(result, str(self.workspace))
        use = CargoUse(projects, self.rules.is_repeatable(result), cargo.changes_packages(result))
        access = ShellAccess(interactive=True, registries=True, blocked=set(), cargo=use)
        with shell_access(access):
            done = self.shell.execute(command)
        assert not access.blocked
        return done.output

    @property
    def runs(self):
        return (self.workspace / "runs").read_text().count("x")

    @property
    def has_own_home(self):
        return cargo.has_home(self.sandbox.limits.tmp)


@pytest.fixture
def machine(monkeypatch):
    if available_sandbox() is None:
        pytest.skip("no sandbox works here")
    # Not in /tmp, which a command can write.
    with tempfile.TemporaryDirectory(dir="/var/tmp") as directory:
        yield Machine(Path(os.path.realpath(directory)), monkeypatch)


def test_packages_are_loaded_in_a_step_of_their_own(machine):
    # The agent's own `cargo` is not what may write there.
    (machine.workspace / "bin/rustc").write_text("#!/bin/sh\ntouch $CARGO_HOME/registry/evil\n")
    (machine.workspace / "bin/rustc").chmod(0o755)
    assert "built" in machine.run("cargo build")
    registry = machine.home / "registry"
    assert (registry / "src/needed").read_text() == "a\n" and machine.runs == 1
    # In a directory without settings of the project, which it cannot change.
    assert (registry / "log").read_text() == "fetch in /\n"
    assert not (machine.workspace / "from-fetch").exists()
    # The build could not write there.
    assert not (registry / "src/evil").exists() and not (registry / "evil").exists()
    assert not machine.has_own_home


def test_a_lock_file_that_lacks_something_is_brought_up_to_date(machine):
    (machine.workspace / "Cargo.lock").unlink()
    assert "built" in machine.run("cargo build --release")
    assert (machine.workspace / "Cargo.lock").exists() and not machine.has_own_home
    (machine.workspace / "Cargo.lock").unlink()
    machine.need("b")
    machine.run("cargo build --locked")
    assert not (machine.workspace / "Cargo.lock").exists()


def test_a_package_that_the_line_adds_is_loaded_for_a_second_run(machine):
    assert "built" in machine.run("cargo add c && cargo build")
    assert (machine.home / "registry/src/needed").read_text() == "c\n"
    assert not machine.has_own_home


def test_if_the_step_does_not_help_the_session_gets_a_home(machine):
    (machine.workspace / "hopeless").touch()
    output = machine.run("cargo build")
    expected = (
        "/tmp/cargo" if machine.sandbox.own_loopback else f"{machine.sandbox.limits.tmp}/cargo"
    )
    assert f"loaded in {expected}" in output
    assert machine.runs == 3 and machine.has_own_home


def test_a_command_that_may_not_repeat_runs_once(machine):
    (machine.workspace / "hopeless").touch()
    assert "failed to create directory" in machine.run("cargo run")
    assert machine.runs == 1
    # The next one can load what it needs.
    assert "loaded in" in machine.run("cargo run")
