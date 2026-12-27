"""The home directory that Cargo has in the sandbox. No Cargo is started."""

import os

import pytest

from agent_harness.permissions import default_policy
from agent_harness.runtime.cargo import cargo_settings, uses_cargo
from agent_harness.runtime.sandbox import lacking

INDEX = "index.crates.io-1949cf8c6b5b557f"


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
