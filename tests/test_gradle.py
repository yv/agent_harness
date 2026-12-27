"""The home directory that Gradle has in the sandbox. No Gradle is started."""

import os
import re

import pytest

from agent_harness.runtime.gradle import gradle_settings, uses_gradle
from agent_harness.runtime.sandbox import (
    SandboxedShellBackend,
    ShellAccess,
    available_sandbox,
    make_sandbox,
    shell_access,
)

DIST = "wrapper/dists/gradle-9-bin/abc"


@pytest.fixture
def installed(tmp_path, monkeypatch):
    source = tmp_path / "installed"
    for name in (
        f"{DIST}/gradle-9/bin/gradle",
        f"{DIST}/gradle-9-bin.zip.ok",
        f"{DIST}/gradle-9-bin.zip.lck",
        "wrapper/dists/gradle-8-bin/half/gradle-8-bin.zip.part",
        "jdks/temurin-21/bin/java",
        "caches/modules-2/files-2.1/g/a/1/a.jar",
        "caches/modules-2/metadata-2.107/module-metadata.bin",
        "caches/modules-2/metadata-2.107/x.lock",
        "caches/modules-2/gc.properties",
        "init.d/login.gradle",
    ):
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_text(name)
    (source / "gradle.properties").write_text("password=hunter2\n")
    monkeypatch.setenv("GRADLE_USER_HOME", str(source))
    return source


def values(text):
    return dict(re.findall(r"^export (\w+)=(.*)$", text, re.MULTILINE))


def test_what_the_home_shows(installed, tmp_path):
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    found = values(gradle_settings(str(tmp), str(tmp)))
    home = tmp / "gradle"
    assert found["GRADLE_USER_HOME"] == str(home)
    assert (home / DIST / "gradle-9/bin/gradle").is_file()
    assert (home / DIST / "gradle-9-bin.zip.ok").is_file()
    assert not (home / DIST).is_symlink() and not (home / DIST / "gradle-9-bin.zip.lck").exists()
    assert not (home / "wrapper/dists/gradle-8-bin").exists()
    assert (home / "jdks/temurin-21/bin/java").is_file()
    # No settings of the user, which often hold a login.
    assert (home / "gradle.properties").read_text() == "org.gradle.daemon=false\n"
    assert not (home / "init.d").exists()
    modules = tmp / "gradle-dependencies"
    cache = modules / os.path.basename(found["GRADLE_RO_DEP_CACHE"]) / "modules-2"
    assert (cache / "files-2.1/g/a/1/a.jar").is_file()
    assert [p.name for p in (cache / "metadata-2.107").iterdir()] == ["module-metadata.bin"]
    assert not (cache / "gc.properties").exists()


def test_the_home_stays_and_follows_what_is_installed(installed, tmp_path):
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    first = values(gradle_settings(str(tmp), str(tmp)))
    (tmp / "gradle/kept").touch()
    assert values(gradle_settings(str(tmp), str(tmp))) == first
    (installed / "caches/modules-2/metadata-2.107/module-metadata.bin").write_text("more of it")
    new = installed / "wrapper/dists/gradle-10-bin/x"
    (new / "gradle-10").mkdir(parents=True)
    (new / "gradle-10-bin.zip.ok").touch()
    second = values(gradle_settings(str(tmp), str(tmp)))
    assert second["GRADLE_RO_DEP_CACHE"] != first["GRADLE_RO_DEP_CACHE"]
    # A build that still runs keeps the one it has.
    assert os.path.isdir(first["GRADLE_RO_DEP_CACHE"])
    assert (tmp / "gradle/kept").exists()
    assert (tmp / "gradle/wrapper/dists/gradle-10-bin/x/gradle-10").is_dir()


def test_without_an_installed_gradle(tmp_path, monkeypatch):
    monkeypatch.setenv("GRADLE_USER_HOME", str(tmp_path / "none"))
    found = values(gradle_settings(str(tmp_path), "/tmp"))
    assert found == {"GRADLE_USER_HOME": "/tmp/gradle"}


def test_when_it_is_needed(tmp_path):
    assert uses_gradle("./gradlew test", str(tmp_path))
    assert not uses_gradle("make test", str(tmp_path))
    (tmp_path / "gradlew").touch()
    assert uses_gradle("make test", str(tmp_path))


@pytest.mark.skipif(available_sandbox() is None, reason="no sandbox works here")
@pytest.mark.parametrize("interactive", [True, False])
def test_a_command_can_write_there_and_not_in_the_real_one(installed, tmp_path, interactive):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    shell = SandboxedShellBackend(
        root_dir=workspace, sandbox=make_sandbox(workspace), inherit_env=True
    )
    (workspace / "gradlew").write_text(
        f'cat "$GRADLE_USER_HOME/{DIST}/gradle-9/bin/gradle" || exit 1\n'
        f'touch "$GRADLE_USER_HOME/{DIST}/gradle-9-bin.zip.lck" || exit 1\n'
        f'touch "$GRADLE_USER_HOME/{DIST}/gradle-9/made" 2>/dev/null && exit 1\n'
        'cat "$GRADLE_RO_DEP_CACHE/modules-2/files-2.1/g/a/1/a.jar"\n'
    )
    with shell_access(ShellAccess(interactive=interactive)):
        done = shell.execute("sh ./gradlew")
    assert done.exit_code == 0, done.output
    assert "a.jar" in done.output and not (installed / DIST / "gradle-9/made").exists()
