"""Run a check, such as tests or a linter, where it can only change what can be made again.

The class of `pytest` does not say what it writes. So in the mode that asks for writes it is run
first, and its result counts only if it changed nothing but caches and build output. On macOS the
sandbox denies the rest and logs it (`runtime.trial`). On Linux nobody reports a denied write, so
the command gets an overlay: it sees its changes, the workspace does not, and they are looked at
afterwards. Design: proposals/zones_concept.md, phase 2.
"""

from __future__ import annotations

import filecmp
import os
import shutil
import stat
from collections.abc import Iterator

from agent_harness.permissions.zones import EphemeralNames, git_lists, only_ignored

_OPAQUE = ("user.overlay.opaque", "trusted.overlay.opaque")


def fillable(workspace: str, names: EphemeralNames, paths: list[str]) -> dict[str, str]:
    """For those of `paths` (relative) that a tool may write: the ephemeral directory or file
    each belongs to. A rule in `.gitignore` that is not committed yet is enough for this."""
    found = {p: d for p in paths if (d := names.directory_of(p, in_packages=True))}
    outputs = {d for d, is_cache in found.values() if not is_cache}
    ignored = set(only_ignored(workspace, sorted(outputs)))
    caches = {d for d, is_cache in found.values() if is_cache}
    # None: git gives no answer, so nothing is known to be a cache.
    tracked = (
        git_lists(workspace, "ls-files", "--", *(f":(literal){d}" for d in sorted(caches)))
        if caches
        else []
    )
    if tracked is None:
        caches = set()
    else:
        caches = {d for d in caches if not any(t.startswith(f"{d}/") for t in tracked)}
    return {p: d for p, (d, _) in found.items() if d in ignored or d in caches}


def writable_places(workspace: str, names: EphemeralNames) -> tuple[list[str], list[str]]:
    """For a sandbox that has to know beforehand: the build directories that exist or that a tool
    would make next to a project file, and the names of caches, which count anywhere."""
    listed = git_lists(workspace, "ls-files", "--", *(f":(glob)**/{m}" for m in _MANIFESTS))
    beside = {os.path.dirname(p) for p in listed or ()} | {""}
    existing = git_lists(
        workspace, "ls-files", "--others", "--ignored", "--exclude-standard", "--directory"
    )
    candidates = {os.path.join(d, name) for d in beside for name in names.outputs}
    candidates |= {
        p.rstrip("/")
        for p in existing or ()
        if (d := names.directory_of(p.rstrip("/"))) and d == (p.rstrip("/"), False)
    }
    # Git gives no answer about a path behind a link, and it could lead anywhere.
    plain = [
        d
        for d in sorted(candidates)
        if os.path.realpath(f"{workspace}/{d}") == os.path.normpath(f"{workspace}/{d}")
    ]
    tracked = git_lists(workspace, "ls-files", "--", *(f":(glob)**/{c}/**" for c in names.caches))
    caches = [
        c
        for c in names.caches
        if tracked is not None and not any(c in t.split("/") for t in tracked)
    ]
    return only_ignored(workspace, plain), caches


_MANIFESTS = (
    "package.json",
    "pyproject.toml",
    "setup.py",
    "Cargo.toml",
    "build.gradle",
    "build.gradle.kts",
    "pom.xml",
    "Makefile",
)


def changed(upper: str, workspace: str) -> list[str]:
    """What a command changed in the overlay `upper` of `workspace`, as relative paths. A file
    that was only opened for writing, or touched, is not changed. A new directory is named
    besides what is in it."""
    return list(_changed(upper, workspace, ""))


def _changed(upper: str, lower: str, relative: str) -> Iterator[str]:
    with os.scandir(os.path.join(upper, relative)) as entries:
        for entry in sorted(entries, key=lambda e: e.name):
            path = os.path.join(relative, entry.name)
            below = os.path.join(lower, path)
            if entry.is_dir(follow_symlinks=False):
                status = entry.stat(follow_symlinks=False)
                if (
                    not os.path.isdir(below)
                    or os.path.islink(below)
                    or _is_opaque(entry.path)
                    or stat.S_IMODE(status.st_mode) != stat.S_IMODE(os.lstat(below).st_mode)
                ):
                    yield path
                yield from _changed(upper, lower, path)
            elif not _is_same(entry.path, below):
                yield path


def _is_same(one: str, other: str) -> bool:
    try:
        first, second = os.lstat(one), os.lstat(other)
    except FileNotFoundError:
        return False
    if first.st_mode != second.st_mode:
        return False
    if stat.S_ISLNK(first.st_mode):
        return os.readlink(one) == os.readlink(other)
    return stat.S_ISREG(first.st_mode) and filecmp.cmp(one, other, shallow=False)


def _is_opaque(directory: str) -> bool:
    """Whether the command removed the directory and made it again."""
    return any(name in _OPAQUE for name in os.listxattr(directory, follow_symlinks=False))


def _is_deleted(path: str) -> bool:
    status = os.lstat(path)
    return stat.S_ISCHR(status.st_mode) and status.st_rdev == 0


def keep(upper: str, workspace: str, zones: set[str]) -> None:
    """Take over what the command did in these ephemeral directories and files."""
    for zone in sorted(zones):
        source, target = os.path.join(upper, zone), os.path.join(workspace, zone)
        parent = os.path.dirname(target)
        # Not through a link that came in between, and not into a directory that is gone.
        if os.path.realpath(parent) == os.path.normpath(parent) and os.path.lexists(source):
            _merge(source, target)


def _merge(source: str, target: str) -> None:
    if _is_deleted(source):
        _remove(target)
        return
    if stat.S_ISDIR(os.lstat(source).st_mode):
        if not os.path.isdir(target) or os.path.islink(target) or _is_opaque(source):
            _remove(target)
            os.mkdir(target)
        for name in os.listdir(source):
            _merge(os.path.join(source, name), os.path.join(target, name))
        return
    _remove(target)
    shutil.move(source, target)


def _remove(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    elif os.path.lexists(path):
        os.unlink(path)
