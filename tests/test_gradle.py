"""The home directory that Gradle has in the sandbox. No Gradle is started."""

import os
import re
import shutil
import subprocess
import tempfile
import threading
from pathlib import Path

import pytest

from agent_harness.permissions import default_policy
from agent_harness.runtime.gateway import Gateway
from agent_harness.runtime.gradle import gradle_settings, uses_gradle
from agent_harness.runtime.registries import LoginStore, Registries
from agent_harness.runtime.sandbox import (
    SandboxedShellBackend,
    ShellAccess,
    available_sandbox,
    make_sandbox,
    shell_access,
)

DIST = "wrapper/dists/gradle-9-bin/abc"


@pytest.fixture
def installed(monkeypatch):
    # Not in /tmp, where pytest works on Linux: a command there has another one, or can write it.
    with tempfile.TemporaryDirectory(dir="/var/tmp") as directory:
        yield _installed(Path(os.path.realpath(directory)), monkeypatch)


def _installed(source, monkeypatch):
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


def routed_shell(tmp_path):
    workspace, home = tmp_path / "ws", tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    rules, store = default_policy().access, LoginStore(tmp_path / "logins.json")
    registries = Registries(workspace, rules, env={}, store=store, home=home, gateway=Gateway({}))
    return SandboxedShellBackend(
        root_dir=workspace,
        sandbox=make_sandbox(workspace),
        registries=registries,
        inherit_env=True,
    )


def run(shell, command, **options):
    with shell_access(ShellAccess(interactive=True, **options)):
        return shell.execute(command)


@pytest.mark.skipif(available_sandbox() is None, reason="no sandbox works here")
def test_a_command_with_a_route_has_its_settings_in_a_home_of_its_own(installed, tmp_path):
    shell = routed_shell(tmp_path)
    show = 'echo gradle > /dev/null; echo "$GRADLE_USER_HOME"; cat "$GRADLE_USER_HOME/gradle.properties"'
    done = run(shell, f'{show}; echo x > "$GRADLE_USER_HOME/caches/made"', registries=True)
    home, *lines = done.output.splitlines()
    settings = dict(line.split("=", 1) for line in lines if "=" in line)
    assert settings["org.gradle.daemon"] == "false"
    assert settings["systemProp.https.proxyHost"] == "127.0.0.1"
    assert settings["systemProp.jdk.http.auth.tunneling.disabledSchemes"] == ""
    # Gone with the command. What Gradle keeps is there for the next one, with or without a route.
    assert not os.path.lexists(home)
    again = run(shell, f'{show}; cat "$GRADLE_USER_HOME/caches/made"')
    assert "proxy" not in again.output and again.output.rstrip().endswith("x")
    third = run(shell, f'{show}; cat "$GRADLE_USER_HOME/caches/made"', registries=True)
    assert third.output.splitlines()[0] != home and third.output.rstrip().endswith("x")


@pytest.mark.skipif(available_sandbox() is None, reason="no sandbox works here")
def test_the_way_to_the_gateway_is_for_one_command(installed, tmp_path):
    shell = routed_shell(tmp_path)
    waiting = threading.Thread(
        target=run, args=(shell, "touch started; sleep 3 # gradle"), kwargs={"registries": True}
    )
    waiting.start()
    try:
        look = (
            "for i in 1 2 3 4 5 6 7 8 9; do [ -e started ] && break; sleep 0.2; done; "
            'ls "$TMPDIR/gradle-homes"; cat "$TMPDIR"/gradle-homes/*/gradle.properties'
        )
        seen = run(shell, look).output
    finally:
        waiting.join()
    assert "proxyHost" not in seen


@pytest.mark.skipif(available_sandbox() is None, reason="no sandbox works here")
def test_java_reads_the_certificate(installed, tmp_path):
    keytool = shutil.which("keytool")
    if (
        not keytool
        or subprocess.run([keytool, "-help"], check=False, capture_output=True).returncode
    ):
        pytest.skip("needs a JDK")
    file = (
        "$(sed -n 's/^systemProp.javax.net.ssl.trustStore=//p' $GRADLE_USER_HOME/gradle.properties)"
    )
    # A copy, since `keytool` looks at the directories above the file, as Gradle does not.
    line = (
        f'cp "{file}" $TMPDIR/t && keytool -list -keystore $TMPDIR/t -storepass changeit # gradle'
    )
    done = run(routed_shell(tmp_path), line, registries=True)
    assert "trustedCertEntry" in done.output, done.output
