"""What `scope.yaml` says about single directories and files: writable, read-only or off-limits.

The rule closest to a path decides. The workspace is writable unless a rule says otherwise, so
`deny_roots: [private]` with `write_roots: [private/notes]` closes all of `private` but the notes.
"""

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from enum import IntEnum


class PathAccess(IntEnum):
    NONE = 0
    READ = 1
    WRITE = 2


def _spelled_on_disk(path: str) -> str:
    """The path as the disk has it. MacOS finds `Private` under the name `private` too, and
    `realpath` keeps the spelling that it was given."""
    if sys.platform != "darwin":
        return path
    import fcntl

    rest: list[str] = []
    current = path
    while True:
        try:
            fd = os.open(current, getattr(os, "O_EVTONLY", 0x8000))
        except OSError:
            parent, name = os.path.split(current)
            if parent == current:
                return path
            rest.append(name)
            current = parent
            continue
        try:
            found = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024)).rstrip(b"\0")
        except OSError:
            return path
        finally:
            os.close(fd)
        return os.path.join(os.fsdecode(found), *reversed(rest))


def real_path(path: str) -> str:
    return _spelled_on_disk(os.path.realpath(path))


def is_below(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


@dataclass(frozen=True)
class PathRules:
    """Real paths with their access, the outermost first."""

    rules: tuple[tuple[str, PathAccess], ...] = ()

    @staticmethod
    def build(
        workspace: str,
        *,
        read_roots: tuple[str, ...] = (),
        write_roots: tuple[str, ...] = (),
        read_only_roots: tuple[str, ...] = (),
        deny_roots: tuple[str, ...] = (),
    ) -> PathRules:
        """`read_roots` and `write_roots` give access. `read_only_roots` and `deny_roots` take it
        away, and win for the same path. Without either there is nothing to say here."""
        if not read_only_roots and not deny_roots:
            return PathRules()
        granted = dict.fromkeys(map(real_path, (workspace, *write_roots)), PathAccess.WRITE)
        readable = tuple(map(real_path, read_roots))
        found = dict(granted)
        for path in map(real_path, read_only_roots):
            # A rule that takes away does not open a place that was never given.
            if any(is_below(path, root) for root in (*granted, *readable)):
                found[path] = PathAccess.READ
        found |= dict.fromkeys(map(real_path, deny_roots), PathAccess.NONE)
        # A read root inside a writable place takes nothing away from it.
        limits = PathRules._sorted(found)
        for path in readable:
            if path not in found and limits._lexical(path) in (None, PathAccess.NONE):
                found[path] = PathAccess.READ
        return PathRules._sorted(found)

    @staticmethod
    def _sorted(found: dict[str, PathAccess]) -> PathRules:
        return PathRules(tuple(sorted(found.items(), key=lambda r: (r[0].count(os.sep), r[0]))))

    def __bool__(self) -> bool:
        return bool(self.rules)

    def _lexical(self, path: str) -> PathAccess | None:
        return next((a for root, a in reversed(self.rules) if is_below(path, root)), None)

    def at(self, path: str) -> PathAccess | None:
        """The access to a path; None if no rule is about it."""
        return self._lexical(real_path(path)) if self.rules else None

    def closes(self, path: str) -> bool:
        return self.at(path) == PathAccess.NONE

    def limits_below(self, path: str) -> bool:
        """Whether something inside this directory may not be written."""
        if not self.rules:
            return False
        path = real_path(path)
        return any(a < PathAccess.WRITE and is_below(root, path) for root, a in self.rules)

    @property
    def exceptions(self) -> tuple[tuple[str, PathAccess], ...]:
        """The rules that differ from what is around them, and a workspace that is not writable:
        what a sandbox has to set up beyond the workspace and the roots."""
        out = []
        for index, (path, access) in enumerate(self.rules):
            around = PathRules(self.rules[:index])._lexical(path)
            if access != (PathAccess.WRITE if around is None else around):
                out.append((path, access))
        return tuple(out)

    @property
    def parents(self) -> tuple[str, ...]:
        """Directories that have to stay where they are, as a rule names something in them."""
        out: dict[str, None] = {}
        for index, (path, _) in enumerate(self.rules):
            around = [r for r, _ in self.rules[:index] if is_below(path, r)]
            if not around:
                continue
            parent = os.path.dirname(path)
            while parent != around[-1] and is_below(parent, around[-1]):
                out[parent] = None
                parent = os.path.dirname(parent)
        return tuple(out)


NO_PATH_RULES = PathRules()
