"""A home directory for Cargo that a sandboxed command can write.

Cargo unpacks what it downloads in `~/.cargo`, which stays closed: the sources there are compiled in
later builds, outside the sandbox. A command that may download gets a home of its session, which shows
the crates of the user through links. `credentials.toml` is not in it.

The home is only made for the first such command. Cargo compiles every dependency again when the
path of its source changes, so as long as nothing is missing in `~/.cargo`, builds use it as it is.
Design: proposals/registry_logins_concept.md, "Cargo".
"""

from __future__ import annotations

import os
import shlex
import shutil
import tempfile
from pathlib import Path

HOME = "cargo"
_CONFIGS = ("config.toml", "config")


def uses_cargo(command: str, workspace: str) -> bool:
    """Whether the command may start Cargo, maybe through another tool (`npm run tauri build`)."""
    return "cargo" in command or any(
        next(Path(workspace).glob(pattern), None) for pattern in ("Cargo.toml", "*/Cargo.toml")
    )


def cargo_settings(tmp: str, shown_as: str, workspace: str, *, make: bool) -> str:
    """The shell text that selects the home below `tmp`, if there is one. With `make` it is made.
    `shown_as` is the name of `tmp` inside the sandbox."""
    home = Path(tmp, HOME)
    if make and not home.is_dir():
        source = Path(os.environ.get("CARGO_HOME") or os.path.expanduser("~/.cargo"))
        # Another command may do the same at this moment.
        making = Path(tempfile.mkdtemp(prefix="cargo-new-", dir=tmp))
        try:
            _fill(source, making, workspace)
        except OSError:
            pass  # what is not there is downloaded
        try:
            making.rename(home)
        except OSError:
            shutil.rmtree(making, ignore_errors=True)
    return f"export CARGO_HOME={shlex.quote(f'{shown_as}/{HOME}')}\n" if home.is_dir() else ""


def _fill(source: Path, home: Path, workspace: str) -> None:
    # Cargo finds the settings itself if they are in a directory above the project, and would
    # read them twice.
    if not Path(workspace).is_relative_to(source.resolve().parent):
        for name in _CONFIGS:
            if (source / name).is_file():
                (home / name).symlink_to((source / name).resolve())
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
