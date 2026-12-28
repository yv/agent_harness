from __future__ import annotations

import os
from dataclasses import FrozenInstanceError
from pathlib import Path

import pytest

from agent_harness.runtime.toolchain import (
    MissingToolEscalation,
    ToolchainInventory,
    detect_missing_tool,
    discover_toolchains,
    extract_rc_path_entries,
    is_excluded_path,
)


def _norm_real(path: Path | str) -> str:
    return os.path.realpath(path)


# --- Dataclasses ----------------------------------------------------------------------------


def test_toolchain_inventory_properties_and_serialization() -> None:
    inv = ToolchainInventory(
        allowed_path=("/opt/homebrew/bin", "/usr/bin"),
        dropped_path=("/Applications/Foo.app/Contents/MacOS",),
        read_roots=("/opt/homebrew",),
        explicit_roots=("/custom/jdk",),
        rc_path_entries=("/opt/homebrew/bin",),
    )
    assert inv.filtered_path_str == os.pathsep.join(["/opt/homebrew/bin", "/usr/bin"])
    assert inv.to_dict() == {
        "allowed_read_roots": ["/opt/homebrew"],
        "allowed_path": ["/opt/homebrew/bin", "/usr/bin"],
        "dropped_path": ["/Applications/Foo.app/Contents/MacOS"],
        "rc_path_entries": ["/opt/homebrew/bin"],
    }
    with pytest.raises(FrozenInstanceError):
        inv.allowed_path = ()  # type: ignore[misc]


def test_missing_tool_escalation_is_frozen() -> None:
    esc = MissingToolEscalation(
        kind="missing_tool",
        target="gradle",
        detail="zsh: command not found: gradle",
        message="Missing executable: gradle",
    )
    assert esc.kind == "missing_tool"
    with pytest.raises(FrozenInstanceError):
        esc.target = "mvn"  # type: ignore[misc]


# --- Shell RC PATH extraction ---------------------------------------------------------------


def test_extract_rc_path_entries_parses_common_forms(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    marker = tmp_path / "should_not_be_created"

    (home / ".zshrc").write_text(
        "\n".join(
            [
                '# export PATH="/commented/out:$PATH"',
                'export PATH="$HOME/.local/bin:${HOME}/.cargo/bin:$PATH" # inline comment',
                "PATH='/opt/single-quoted/bin:$PATH'",
                "export PATH=~/unquoted/bin:/opt/tools/bin/:${PATH}",
                f'export PATH="$(touch {marker})/bin:`uname`/bin:$CUSTOM_DIR/bin:$HOME_DIR/bin:$PATH"',
                'export PATH="./relative/bin:relative2:~otheruser/bin:$HOME/valid/bin"',
                'export PATH="$HOME/dir with spaces/bin:$PATH"; export FOO=bar',
                'if [ -d "$HOME/cond/bin" ]; then export PATH="$HOME/cond/bin:$PATH"; fi',
                'PYTHONPATH="/not/a/path/entry"',
                'echo "PATH=/not/an/assignment"',
                'path=(/opt/zsh-one/bin "$HOME/zsh-two/bin" ~/zsh-three/bin $path)',
                "path+=(",
                "  # comment inside zsh array",
                '  "/opt/zsh spaced/bin"',
                "  $HOME/.local/bin",  # duplicate of earlier entry
                "  $UNEXPANDED/bin",
                ")",
                "fpath=(/opt/not-path $fpath)",
            ]
        ),
        encoding="utf-8",
    )
    (home / ".bashrc").write_text(
        'PATH="$HOME/from-bash/bin:$PATH"; export PATH\nPATH+=":/opt/appended/bin"\n',
        encoding="utf-8",
    )

    entries = extract_rc_path_entries(home)
    assert not marker.exists()

    expected = (
        str(home / ".local/bin"),
        str(home / ".cargo/bin"),
        "/opt/single-quoted/bin",
        str(home / "unquoted/bin"),
        "/opt/tools/bin",
        str(home / "valid/bin"),
        str(home / "dir with spaces/bin"),
        str(home / "cond/bin"),
        "/opt/zsh-one/bin",
        str(home / "zsh-two/bin"),
        str(home / "zsh-three/bin"),
        "/opt/zsh spaced/bin",
        str(home / "from-bash/bin"),
        "/opt/appended/bin",
    )
    assert entries == expected


def test_extract_rc_path_entries_reads_all_rc_files_in_order(tmp_path: Path) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / ".zprofile").write_text("export PATH=/opt/from-zprofile/bin:$PATH\n", encoding="utf-8")
    (home / ".zshenv").write_text("export PATH=/opt/from-zshenv/bin:$PATH\n", encoding="utf-8")
    (home / ".bash_profile").write_text(
        "export PATH=/opt/from-bash-profile/bin:$PATH\n", encoding="utf-8"
    )
    (home / ".profile").write_text("PATH=/opt/from-profile/bin:$PATH\n", encoding="utf-8")

    assert extract_rc_path_entries(home) == (
        "/opt/from-zprofile/bin",
        "/opt/from-zshenv/bin",
        "/opt/from-bash-profile/bin",
        "/opt/from-profile/bin",
    )


def test_extract_rc_path_entries_handles_missing_home_gracefully(tmp_path: Path) -> None:
    assert extract_rc_path_entries(tmp_path / "does_not_exist") == ()


# --- Exclusion rules ------------------------------------------------------------------------


def test_is_excluded_path_blocks_apps_and_app_bundles() -> None:
    home = Path("/Users/alice")
    assert is_excluded_path("/Applications", home=home)
    assert is_excluded_path("/Applications/IntelliJ IDEA.app/Contents/jbr/bin", home=home)
    assert is_excluded_path("/System/Applications/Utilities", home=home)
    assert is_excluded_path("/Users/alice/Applications/Custom.app/Contents/MacOS", home=home)
    assert is_excluded_path("~/Applications/MyTool", home=home)
    assert is_excluded_path("/opt/SomeTool.app/Contents/Home/bin", home=home)


def test_is_excluded_path_blocks_other_users_and_generic_dirs() -> None:
    mac_home = Path("/Users/alice")
    assert is_excluded_path("/Users/bob", home=mac_home)
    assert is_excluded_path("/Users/bob/.ssh", home=mac_home)
    assert is_excluded_path("/Users/Shared/tools/bin", home=mac_home)
    assert not is_excluded_path("/Users/alice/.cargo/bin", home=mac_home)

    linux_home = Path("/home/alice")
    assert is_excluded_path("/home/bob/bin", home=linux_home)
    assert not is_excluded_path("/home/alice/.local/bin", home=linux_home)
    assert not is_excluded_path("/home/linuxbrew/.linuxbrew/bin", home=linux_home)

    for exact in ("/", "/Users", "/home", "/tmp", "/private/tmp", "/var/tmp", str(mac_home)):
        assert is_excluded_path(exact, home=mac_home), f"expected {exact} to be excluded"


def test_is_excluded_path_blocks_logins_and_symlinks_to_excluded_targets(tmp_path: Path) -> None:
    home = tmp_path / "home"
    ssh_dir = home / ".ssh"
    ssh_dir.mkdir(parents=True)
    app_bin = tmp_path / "Fake.app" / "Contents" / "MacOS"
    app_bin.mkdir(parents=True)

    link_to_ssh = tmp_path / "safe_name_ssh"
    link_to_ssh.symlink_to(ssh_dir)
    link_to_app = tmp_path / "safe_name_app"
    link_to_app.symlink_to(app_bin)

    logins = ("~/.ssh", "~/.aws", ".gnupg")
    assert is_excluded_path(str(ssh_dir), home=home, logins=logins)
    assert is_excluded_path(str(ssh_dir / "id_ed25519"), home=home, logins=logins)
    assert is_excluded_path(str(home / ".gnupg" / "bin"), home=home, logins=logins)
    assert is_excluded_path(str(link_to_ssh), home=home, logins=logins)
    assert is_excluded_path(str(link_to_app), home=home, logins=logins)


def test_is_excluded_path_explicit_roots_override_exclusions() -> None:
    home = Path("/Users/alice")
    explicit = ("/Applications/CustomJDK.app/Contents/Home", "/Users/Shared/team-tools")
    assert not is_excluded_path(
        "/Applications/CustomJDK.app/Contents/Home/bin",
        home=home,
        explicit_roots=explicit,
    )
    assert not is_excluded_path(
        "/Users/Shared/team-tools/bin",
        home=home,
        explicit_roots=explicit,
    )
    # Unrelated excluded paths remain blocked.
    assert is_excluded_path(
        "/Applications/Other.app/Contents/Home/bin",
        home=home,
        explicit_roots=explicit,
    )


# --- Toolchain discovery & symlink resolution -----------------------------------------------


def test_discover_toolchains_filters_path_and_protects_cargo_gradle_local(tmp_path: Path) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    # Create safe toolchain directories alongside sensitive sibling files.
    cargo_bin = home / ".cargo" / "bin"
    cargo_bin.mkdir(parents=True)
    (home / ".cargo" / "registry").mkdir()
    (home / ".cargo" / "credentials.toml").write_text("token = 'secret'\n", encoding="utf-8")

    gradle_dists = home / ".gradle" / "wrapper" / "dists"
    gradle_dists.mkdir(parents=True)
    (home / ".gradle" / "gradle.properties").write_text("secret=1\n", encoding="utf-8")
    (home / ".gradle" / "init.d").mkdir()

    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (home / ".local" / "share" / "uv").mkdir(parents=True)
    (home / ".local" / "share" / "secret-app").mkdir(parents=True)

    # Custom toolchain on PATH whose parent prefix SHOULD be promoted.
    custom_jdk = tmp_path / "custom-jdk-21"
    custom_jdk_bin = custom_jdk / "bin"
    custom_jdk_bin.mkdir(parents=True)

    # RC file adds custom_jdk_bin and an excluded /Applications path.
    (home / ".zshrc").write_text(
        f'export PATH="{custom_jdk_bin}:/Applications/Evil.app/Contents/MacOS:$PATH"\n',
        encoding="utf-8",
    )

    ssh_dir = home / ".ssh"
    ssh_dir.mkdir()

    raw_path = os.pathsep.join(
        [
            str(cargo_bin),
            str(local_bin),
            str(home),  # home itself must be dropped
            str(ssh_dir),  # login dir must be dropped
            "/Users/otheruser/bin",  # other user must be dropped
            "/usr/bin",  # OS base dir: allowed in PATH, not added to read_roots
            "/bin",
        ]
    )

    inv = discover_toolchains(
        workspace=workspace,
        path=raw_path,
        home=home,
        logins=("~/.ssh",),
        platform="darwin",
    )

    # PATH filtering checks.
    assert str(cargo_bin) in inv.allowed_path
    assert str(local_bin) in inv.allowed_path
    assert str(custom_jdk_bin) in inv.allowed_path
    assert "/usr/bin" in inv.allowed_path
    assert "/bin" in inv.allowed_path

    assert str(home) in inv.dropped_path
    assert str(ssh_dir) in inv.dropped_path
    assert "/Users/otheruser/bin" in inv.dropped_path
    assert "/Applications/Evil.app/Contents/MacOS" in inv.dropped_path

    # Narrow roots: .cargo, .gradle, .local themselves MUST NOT be promoted.
    assert _norm_real(home / ".cargo") not in inv.read_roots
    assert _norm_real(home / ".gradle") not in inv.read_roots
    assert _norm_real(home / ".local") not in inv.read_roots
    assert _norm_real(home) not in inv.read_roots

    # Specific safe subdirs ARE allowed.
    assert _norm_real(cargo_bin) in inv.read_roots
    assert _norm_real(home / ".cargo" / "registry") in inv.read_roots
    assert _norm_real(gradle_dists) in inv.read_roots
    assert _norm_real(local_bin) in inv.read_roots
    assert _norm_real(home / ".local" / "share" / "uv") in inv.read_roots

    # Custom toolchain prefix promoted from custom-jdk-21/bin -> custom-jdk-21 (and child deduplicated).
    assert _norm_real(custom_jdk) in inv.read_roots
    assert _norm_real(custom_jdk_bin) not in inv.read_roots

    # OS base dirs are not added to read_roots.
    assert "/usr/bin" not in inv.read_roots
    assert "/bin" not in inv.read_roots


def test_discover_toolchains_resolves_symlinks_and_extra_binaries(tmp_path: Path) -> None:
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    (workspace / ".venv" / "bin").mkdir(parents=True)

    # Real Python runtime outside workspace, symlinked from workspace .venv/bin/python.
    py_prefix = tmp_path / "runtimes" / "cpython-3.12"
    py_bin = py_prefix / "bin"
    py_bin.mkdir(parents=True)
    py_exe = py_bin / "python3.12"
    py_exe.write_text("#!/bin/sh\n", encoding="utf-8")
    venv_py = workspace / ".venv" / "bin" / "python"
    venv_py.symlink_to(py_exe)

    # Safe tool symlinked from ~/.local/bin -> external prefix.
    ext_tool_prefix = tmp_path / "external" / "ripgrep-14"
    ext_tool_bin = ext_tool_prefix / "bin"
    ext_tool_bin.mkdir(parents=True)
    ext_rg = ext_tool_bin / "rg"
    ext_rg.write_text("#!/bin/sh\n", encoding="utf-8")

    # Excluded .app binary symlinked from ~/.local/bin MUST NOT be added to read_roots!
    app_bin = tmp_path / "Secret.app" / "Contents" / "MacOS"
    app_bin.mkdir(parents=True)
    app_exe = app_bin / "secret-helper"
    app_exe.write_text("#!/bin/sh\n", encoding="utf-8")

    local_bin = home / ".local" / "bin"
    local_bin.mkdir(parents=True)
    (local_bin / "rg").symlink_to(ext_rg)
    (local_bin / "secret-helper").symlink_to(app_exe)

    # Explicit scope read root under a .app bundle (explicit opt-in wins!).
    explicit_app = tmp_path / "Approved.app" / "Contents" / "Home"
    (explicit_app / "bin").mkdir(parents=True)

    inv = discover_toolchains(
        workspace=workspace,
        path=os.pathsep.join([str(local_bin), str(explicit_app / "bin")]),
        scope_read_roots=(str(explicit_app),),
        home=home,
        platform="linux",
        extra_binaries=(str(venv_py),),
    )

    assert _norm_real(py_prefix) in inv.read_roots
    assert _norm_real(ext_tool_prefix) in inv.read_roots
    assert _norm_real(explicit_app) in inv.read_roots
    assert _norm_real(explicit_app) in inv.explicit_roots
    assert str(explicit_app / "bin") in inv.allowed_path

    # Excluded .app symlink target was skipped.
    assert not any("Secret.app" in r for r in inv.read_roots)
    # Child root explicit_app/bin was minimized away in favor of explicit_app.
    assert _norm_real(explicit_app / "bin") not in inv.read_roots


# --- Missing-tool & excluded-root escalation ------------------------------------------------


def test_detect_missing_tool_ignores_success_and_normal_failures() -> None:
    assert detect_missing_tool("pytest", "1 passed", 0) is None
    assert (
        detect_missing_tool(
            "pytest",
            "AssertionError: expected 1 == 2\nFileNotFoundError: No such file or directory: 'a.txt'",
            1,
        )
        is None
    )
    assert detect_missing_tool("echo hi", "some random output", None) is None


def test_detect_missing_tool_excluded_root_macos_app_with_spaces() -> None:
    dropped = ("/Applications/IntelliJ IDEA.app/Contents/jbr/bin",)
    esc = detect_missing_tool(
        '"/Applications/IntelliJ IDEA.app/Contents/jbr/bin/java" -version',
        "sh: /Applications/IntelliJ IDEA.app/Contents/jbr/bin/java: Operation not permitted",
        126,
        allowed_roots=("/opt/homebrew", "/usr/local"),
        dropped_path=dropped,
        home=Path("/Users/alice"),
        platform="darwin",
    )
    assert esc is not None
    assert esc.kind == "excluded_root"
    assert esc.target == "/Applications/IntelliJ IDEA.app/Contents/jbr/bin/java"
    assert "Operation not permitted" in esc.detail
    assert "/Applications/IntelliJ IDEA.app/Contents/jbr/bin" in esc.message
    assert "/opt/homebrew" in esc.message
    assert "Do not probe other host directories" in esc.message
    assert "filesystem.read_roots" in esc.message
    assert "environment: container" in esc.message


def test_detect_missing_tool_excluded_root_other_user_home() -> None:
    esc = detect_missing_tool(
        "ls /Users/bob/.ssh",
        "ls: /Users/bob/.ssh: Permission denied",
        1,
        home=Path("/Users/alice"),
    )
    assert esc is not None
    assert esc.kind == "excluded_root"
    assert esc.target == "/Users/bob/.ssh"

    esc_linux = detect_missing_tool(
        "cat /home/bob/secret.txt",
        "cat: cannot access '/home/bob/secret.txt': No such file or directory",
        1,
        home=Path("/home/alice"),
        platform="linux",
    )
    assert esc_linux is not None
    assert esc_linux.kind == "excluded_root"
    assert esc_linux.target == "/home/bob/secret.txt"


@pytest.mark.parametrize(
    "output",
    [
        "The operation couldn't be completed. Unable to locate a Java Runtime.",
        "No Java runtime present, requesting install.",
        "ERROR: JAVA_HOME is not set and no 'java' command could be found in your PATH.",
        "The JAVA_HOME environment variable is not defined correctly",
    ],
)
def test_detect_missing_tool_java_runtime(output: str) -> None:
    esc = detect_missing_tool(
        "./gradlew test",
        output,
        1,
        allowed_roots=("/opt/homebrew",),
        home=Path("/Users/alice"),
    )
    assert esc is not None
    assert esc.kind == "missing_runtime"
    assert esc.target == "java"
    assert "Do not probe other host directories" in esc.message


@pytest.mark.parametrize(
    ("output", "expected_lib"),
    [
        (
            "dyld[1234]: Library not loaded: /opt/custom/lib/libfoo.1.dylib\n  Referenced from: ...",
            "/opt/custom/lib/libfoo.1.dylib",
        ),
        (
            "mybin: error while loading shared libraries: libcrypto.so.3: cannot open shared object file: No such file or directory",
            "libcrypto.so.3",
        ),
        (
            "ImportError: libcuda.so.1: cannot open shared object file: No such file or directory",
            "libcuda.so.1",
        ),
    ],
)
def test_detect_missing_tool_shared_library(output: str, expected_lib: str) -> None:
    esc = detect_missing_tool("mybin", output, 127)
    assert esc is not None
    assert esc.kind == "missing_library"
    assert esc.target == expected_lib
    assert expected_lib in esc.message


@pytest.mark.parametrize(
    ("command", "output", "exit_code", "expected_prog"),
    [
        ("gradle build", "zsh:1: command not found: gradle", 127, "gradle"),
        ("mvn test", "bash: line 1: mvn: command not found", 127, "mvn"),
        ("cargo test", "/bin/sh: 1: cargo: not found", 127, "cargo"),
        ("rustc --version", "env: rustc: No such file or directory", 127, "rustc"),
        ("FOO=1 env -i mycli --help", "", 127, "mycli"),
        ("foo --bar", "zsh: command not found: foo", None, "foo"),
    ],
)
def test_detect_missing_tool_missing_executable(
    command: str, output: str, exit_code: int | None, expected_prog: str
) -> None:
    esc = detect_missing_tool(command, output, exit_code, allowed_roots=("/usr/local",))
    assert esc is not None
    assert esc.kind == "missing_tool"
    assert esc.target == expected_prog
    assert expected_prog in esc.message
    assert "/usr/local" in esc.message
    assert "scope.yaml" in esc.message


def test_detect_missing_tool_notes_tool_present_in_dropped_path(tmp_path: Path) -> None:
    dropped_dir = tmp_path / "Custom.app" / "Contents" / "MacOS"
    dropped_dir.mkdir(parents=True)
    (dropped_dir / "specialtool").write_text("#!/bin/sh\n", encoding="utf-8")

    esc = detect_missing_tool(
        "specialtool --version",
        "zsh: command not found: specialtool",
        127,
        dropped_path=(str(dropped_dir),),
        home=tmp_path / "home",
    )
    assert esc is not None
    assert esc.kind == "missing_tool"
    assert esc.target == "specialtool"
    assert str(dropped_dir) in esc.message
    assert "dropped PATH entry" in esc.message
