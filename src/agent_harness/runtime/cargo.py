"""Where Cargo puts what it downloads for a sandboxed command.

Cargo unpacks packages in `~/.cargo`, and does not check them again: whoever can write there changes
later builds outside the sandbox. A build runs code of the project and of packages, so for it
`~/.cargo` stays closed. `cargo fetch` only downloads. So what is missing is fetched in a step of its
own, which may write there and which nothing in the project can turn into something else:

- It runs in `/`. Cargo and rustup look for settings from the current directory upwards, and those of
  the project may name programs (`rustc-wrapper`, a provider of logins, a toolchain).
- It cannot write to the project, where a link could lead to `~/.cargo`. If `Cargo.lock` has to change,
  an ordinary sandboxed command does that first, with a home of its own for the index.

If that is not enough (settings of the project that the step does not see, an unusual target), the
session gets a home of its own, which shows the user's crates through links. Cargo then compiles
every dependency again, since the path of its source is another one.
Design: proposals/registry_logins_concept.md, "Cargo".
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import tempfile
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from agent_harness.permissions.classifier import Classification

HOME = "cargo"
_INDEX_HOME = "cargo-index"
_CONFIGS = ("config.toml", "config")
_STORES = ("registry", "git")
_LOCKS = (".package-cache", ".package-cache-mutate")
# A name, and not a path to a toolchain.
_CHANNEL = re.compile(r"[A-Za-z0-9][\w.-]*")
_STALE = re.compile(r"because --(?:locked|frozen) was passed")


@dataclass(frozen=True)
class Project:
    """Where a command of the line starts Cargo."""

    manifest: str
    # The user of the command wants `Cargo.lock` to stay as it is.
    locked: bool = False


def changes_packages(result: Classification) -> bool:
    """Whether the line itself says which packages the project needs (`cargo add`)."""
    return any(p.key in ("cargo add", "cargo update") for p in result.parts)


def cargo_projects(result: Classification, workspace: str) -> tuple[Project, ...]:
    """The projects for which the line may need packages, as far as its text tells."""
    found: dict[Project, None] = {}
    for part in result.parts:
        if not (part.key or "").startswith("cargo ") or not part.directory:
            continue
        try:
            words = shlex.split(part.text)
        except ValueError:
            continue
        if any(word.startswith("--manifest-path") for word in words):
            continue
        directory = Path(part.directory)
        for candidate in (directory, *directory.parents):
            if not candidate.is_relative_to(workspace):
                break
            if (candidate / "Cargo.toml").is_file():
                locked = bool({"--locked", "--frozen"} & set(words))
                found[Project(str(candidate / "Cargo.toml"), locked)] = None
                break
    return tuple(found)


def user_home(env: Mapping[str, str]) -> Path:
    return Path(env.get("CARGO_HOME") or os.path.expanduser("~/.cargo"))


def stores(env: Mapping[str, str]) -> tuple[str, ...]:
    """The only places that the step may write: the packages, and the locks for them."""
    home = user_home(env)
    for name in _STORES:
        (home / name).mkdir(parents=True, exist_ok=True)
    for name in _LOCKS:
        (home / name).touch()
    return tuple(os.path.realpath(home / name) for name in (*_STORES, *_LOCKS))


def fetch_command(project: Project, env: Mapping[str, str], closed: Iterable[str], *, every: bool):
    """The shell text of the step. `closed` are directories that a command of the agent can write:
    no program comes from there. With `every` it loads packages for all platforms."""
    closed = [os.path.realpath(directory) for directory in closed]
    path = [
        entry
        for entry in env.get("PATH", "").split(os.pathsep)
        if os.path.isabs(entry)
        and not any(Path(os.path.realpath(entry)).is_relative_to(d) for d in closed)
    ]
    lines = [f"export PATH={shlex.quote(os.pathsep.join(path))}", "cd / || exit 1"]
    if channel := _channel(Path(project.manifest).parent):
        lines.append(f"export RUSTUP_TOOLCHAIN={shlex.quote(channel)}")
    fetch = f"cargo fetch --locked --manifest-path {shlex.quote(project.manifest)}"
    if not every:
        lines.append("host=$(rustc -vV | sed -n 's/^host: //p')")
        fetch += ' ${host:+--target "$host"}'
    return "\n".join([*lines, fetch])


def is_stale(output: str) -> bool:
    """Whether the step failed because `Cargo.lock` lacks something."""
    return bool(_STALE.search(output))


def index_settings(tmp: str, project: str, env: Mapping[str, str]) -> str:
    """The shell text that selects a home for commands that say what a project needs. No other
    command uses it, so nothing that was compiled refers to it."""
    home = Path(tmp, _INDEX_HOME)
    if not home.is_dir():
        home.mkdir(exist_ok=True)
        _link_settings(user_home(env), home, project)
    return f"export CARGO_HOME={shlex.quote(str(home))}\n"


def lock_command(project: Project, tmp: str, env: Mapping[str, str]) -> str:
    """The shell text that brings `Cargo.lock` up to date, as a build would. It only loads the
    index, and runs like any other command of the project."""
    directory = shlex.quote(os.path.dirname(project.manifest))
    settings = index_settings(tmp, project.manifest, env)
    return f"{settings}cd {directory} && cargo update --workspace"


def is_closed(output: str, env: Mapping[str, str]) -> bool:
    """Whether Cargo stopped because it could not write a package to the user's home. It goes on
    without writing to the index."""
    home = user_home(env)
    names = "|".join(re.escape(f"{h}/") for h in {str(home), os.path.realpath(home)})
    pattern = (
        r"failed to unpack package `|"
        rf"failed to (?!write cache)[^\n]*(?:{names})(?:registry/(?:cache|src)|git)\b"
    )
    return bool(re.search(pattern, output))


def uses_cargo(command: str, workspace: str) -> bool:
    """Whether the command may start Cargo, maybe through another tool (`npm run tauri build`)."""
    return "cargo" in command or any(
        next(Path(workspace).glob(pattern), None) for pattern in ("Cargo.toml", "*/Cargo.toml")
    )


def has_home(tmp: str) -> bool:
    return Path(tmp, HOME).is_dir()


def cargo_settings(
    tmp: str, shown_as: str, workspace: str, env: Mapping[str, str], *, make: bool
) -> str:
    """The shell text that selects the session's home below `tmp`, if there is one. With `make` it
    is made. `shown_as` is the name of `tmp` inside the sandbox."""
    home = Path(tmp, HOME)
    if make and not home.is_dir():
        # Another command may do the same at this moment.
        making = Path(tempfile.mkdtemp(prefix="cargo-new-", dir=tmp))
        try:
            _fill(user_home(env), making, workspace)
        except OSError:
            pass  # what is not there is downloaded
        try:
            making.rename(home)
        except OSError:
            shutil.rmtree(making, ignore_errors=True)
    return f"export CARGO_HOME={shlex.quote(f'{shown_as}/{HOME}')}\n" if home.is_dir() else ""


def _channel(directory: Path) -> str:
    """The toolchain that the project names. Only read here: rustup would also take a path."""
    for candidate in (directory, *directory.parents):
        for name in ("rust-toolchain.toml", "rust-toolchain"):
            try:
                text = (candidate / name).read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
            try:
                section = tomllib.loads(text).get("toolchain")
                channel = section.get("channel") if isinstance(section, dict) else None
            except tomllib.TOMLDecodeError:
                channel = text.strip()  # the older form: only the name
            named = isinstance(channel, str) and _CHANNEL.fullmatch(channel)
            return channel if named else ""
    return ""


def _link_settings(source: Path, home: Path, project: str) -> None:
    # Cargo finds the settings itself if they are in a directory above the project, and would
    # read them twice.
    if Path(project).is_relative_to(source.resolve().parent):
        return
    for name in _CONFIGS:
        if (source / name).is_file():
            (home / name).symlink_to((source / name).resolve())


def _fill(source: Path, home: Path, workspace: str) -> None:
    _link_settings(source, home, workspace)
    registry = source / "registry"
    for crate in registry.glob("cache/*/*.crate"):
        _link(crate, home / crate.relative_to(source))
    # Cargo writes this file last. Without it, it would unpack the crate again, into the link.
    for done in registry.glob("src/*/*/.cargo-ok"):
        _link(done.parent, home / done.parent.relative_to(source))
    # Cargo changes these files. Only the sparse kind: the other is a large git repository.
    for index in registry.glob("index/*/.cache"):
        if (index.parent / "config.json").is_file():
            shutil.copytree(index.parent, home / index.parent.relative_to(source))


def _link(source: Path, link: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(source.resolve())
