"""Which files are ephemeral: they can be made again, and nothing is lost with them.

A known name alone does not show it (`build/` can be source), and neither does git, which also
ignores `.env`, `.venv` and data. So both have to agree, and what cannot be found out counts as
not ephemeral. Design: proposals/zones_concept.md.
"""

from __future__ import annotations

import glob
import os
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class EphemeralNames:
    """The names that count (`ephemeral` in `commands.yaml`). A name may have two parts."""

    # Never source: only needs to hold nothing that git tracks.
    caches: tuple[str, ...] = ()
    # Git has to ignore the directory and everything in it.
    outputs: tuple[str, ...] = ()
    # Installed packages have directories with these names too, and need them.
    not_below: frozenset[str] = frozenset()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EphemeralNames:
        if extra := set(data) - set(cls.__dataclass_fields__):
            raise ValueError(f"ephemeral: unknown keys {sorted(extra)}")
        return cls(
            caches=tuple(data.get("caches") or ()),
            outputs=tuple(data.get("outputs") or ()),
            not_below=frozenset(data.get("not_below") or ()),
        )

    def directory_of(self, relative: str, *, in_packages: bool = False) -> tuple[str, bool] | None:
        """The outermost directory in `relative` that has one of the names, and whether it is a
        cache. `in_packages`: also a cache among installed packages."""
        parts = relative.split("/")
        packages = False
        for i in range(1, len(parts) + 1):
            if _ends_with(parts[:i], self.caches) and (in_packages or not packages):
                return "/".join(parts[:i]), True
            if _ends_with(parts[:i], self.outputs):
                # `node_modules/.cache`, but not `node_modules/pkg/dist`.
                named = max(len(n.split("/")) for n in self.outputs if _ends_with(parts[:i], (n,)))
                if not any(p in self.not_below for p in parts[: i - named]):
                    return "/".join(parts[:i]), False
            packages = packages or parts[i - 1] in self.not_below
        return None

    def is_installed(self, relative: str) -> bool:
        """Whether the path is a directory of installed packages or in one, and not a cache that
        tools keep there. Upper and lower case are alike, as a file system may see them."""
        packages = self.not_below - {".git"}
        inside = any(name in packages for name in relative.lower().split("/"))
        return inside and self.directory_of(relative, in_packages=True) is None


# So many files a pattern may match before it counts as not known.
_MAX_MATCHES = 20_000


class Zones(Protocol):
    """What the classifier asks about a path. All paths are absolute and normalized."""

    def is_ephemeral(self, path: str) -> bool:
        """Whether nothing is lost if `path` is changed or removed."""

    def only_caches(self, start: str, name: str) -> bool:
        """Whether all directories called `name` at or below `start` are caches."""

    def is_directory(self, path: str) -> bool: ...

    def is_link(self, path: str) -> bool: ...

    def exists(self, path: str) -> bool: ...

    def leads_to(self, path: str, *, itself: bool = False, pattern: bool = False) -> list[str]:
        """Where `path` leads through symbolic links, with `..` as the system takes it. `itself`: a
        link at its end is meant, and not what it names. For a pattern, also where its matches
        lead; empty if there are too many."""


@dataclass(frozen=True)
class DiskZones:
    workspace: str
    names: EphemeralNames
    temp_dirs: tuple[str, ...] = ()
    # The credential files that exist.
    credentials: tuple[str, ...] = ()
    # A sandbox can mount its private host directory at a different path.
    mounted_tmp: tuple[str, str] | None = None
    _real: str = field(init=False, default="")

    def __post_init__(self) -> None:
        object.__setattr__(self, "workspace", os.path.normpath(self.workspace))
        object.__setattr__(self, "_real", os.path.realpath(self.workspace))

    def is_directory(self, path: str) -> bool:
        return os.path.isdir(path)

    def is_link(self, path: str) -> bool:
        return os.path.islink(path)

    def exists(self, path: str) -> bool:
        return os.path.lexists(path)

    def leads_to(self, path: str, *, itself: bool = False, pattern: bool = False) -> list[str]:
        if self.mounted_tmp:
            target, source = self.mounted_tmp
            relative = _below(target, path, itself=True)
            if relative is not None:
                # Check the directory that the sandbox sees. Links can cross mounts, so
                # host realpath cannot resolve them as the sandbox would.
                components = relative.split(os.sep)
                if ".." in components or (pattern and any(map(glob.has_magic, components[:-1]))):
                    return []
                for component in components[:-1]:
                    source = os.path.join(source, component)
                    if os.path.islink(source):
                        return []
                if not itself:
                    leaf = os.path.join(source, components[-1])
                    matches = glob.iglob(leaf) if pattern else (leaf,)
                    for count, match in enumerate(matches):
                        if count == _MAX_MATCHES or os.path.islink(match):
                            return []
                return [os.path.normpath(path)]
            if _below(target, os.path.normpath(path), itself=True) is not None:
                return []
        if not pattern:
            return [self._led(path, itself)]
        parent, last = os.path.split(path.rstrip("/"))
        if glob.has_magic(parent):
            out = {os.path.normpath(path): None}
        else:
            out = {os.path.join(self._led(parent, False), last): None}
            if itself:
                return list(out)
        for count, match in enumerate(glob.iglob(path)):
            if count == _MAX_MATCHES:
                return []
            led = self._led(match, itself)
            if led != os.path.normpath(match):
                out[led] = None
        return list(out)

    def _led(self, path: str, itself: bool) -> str:
        parent, last = os.path.split(path)
        if itself and last not in ("", ".", ".."):
            real = os.path.join(os.path.realpath(parent), last)
        else:
            real = os.path.realpath(path)
        # In the words of the policy, which knows the workspace and /tmp by these names.
        for root in (self.workspace, *self.temp_dirs):
            relative = _below(os.path.realpath(root), real, itself=True)
            if relative is not None:
                return os.path.normpath(os.path.join(root, relative))
        return real

    def is_ephemeral(self, path: str) -> bool:
        """`path` is where links lead (`leads_to`). If it is a link, it is the link that counts."""
        relative = _below(self.workspace, path)
        if relative is None:
            # A workspace may itself be below /tmp.
            above = _below(path, self.workspace, itself=True) is not None
            return not above and self._is_temporary(path)
        parent = os.path.dirname(path)
        if os.path.realpath(parent) != self._as_real(parent):
            return False
        found = self.names.directory_of(relative)
        if found is None:
            return False
        directory, is_cache = found
        return self._is_cache(directory) if is_cache else self._is_output(directory)

    def only_caches(self, start: str, name: str) -> bool:
        relative = _below(self.workspace, start, itself=True)
        if relative is None or name not in self.names.caches:
            return False
        if os.path.realpath(start) != self._as_real(start) or self._has_credentials(start, name):
            return False
        prefix = "" if relative == "." else f"{relative}/"
        listed = git_lists(self._real, "ls-files", "--", f":(glob){_literal(prefix)}**/{name}/**")
        return listed == []

    def _is_temporary(self, path: str) -> bool:
        parent = os.path.realpath(os.path.dirname(path))
        roots = {os.path.realpath(d) for d in self.temp_dirs}
        return any(_below(d, path) for d in self.temp_dirs) and any(
            parent == r or _below(r, parent) for r in roots
        )

    def _is_cache(self, directory: str) -> bool:
        return (
            self._is_plain(directory)
            and git_lists(self._real, "ls-files", "--", f":(literal){directory}") == []
        )

    def _is_output(self, directory: str) -> bool:
        return self._is_plain(directory) and only_ignored(
            self._real, [directory], settled=True
        ) == [directory]

    def _is_plain(self, directory: str) -> bool:
        """Spelled as on disk, since a file system may ignore case and git does not, and without
        a credential file or a repository in it."""
        at = self._real
        for part in directory.split("/"):
            try:
                if part not in os.listdir(at) and os.path.lexists(f"{at}/{part}"):
                    return False
            except OSError:
                break  # does not exist yet
            at = f"{at}/{part}"
        top = f"{self._real}/{directory}"
        if self._has_credentials(f"{self.workspace}/{directory}"):
            return False
        try:
            inside = [e.path for e in os.scandir(top) if e.is_dir(follow_symlinks=False)]
        except FileNotFoundError:
            return True
        except OSError:
            return False
        return not any(os.path.lexists(f"{d}/.git") for d in (top, *inside))

    def _has_credentials(self, directory: str, name: str | None = None) -> bool:
        for path in self.credentials:
            for root in (directory, self._as_real(directory)):
                inside = _below(root, path)
                if inside and (name is None or name in inside.split("/")):
                    return True
        return False

    def _as_real(self, path: str) -> str:
        """`path` in the workspace, below the real path of the workspace."""
        return os.path.normpath(f"{self._real}/{os.path.relpath(path, self.workspace)}")


def only_ignored(workspace: str, directories: Iterable[str], *, settled: bool = False) -> list[str]:
    """Those of `directories` (relative) that git ignores with everything in them.

    `settled` leaves out those that a rule ignores which is not committed yet: whoever may delete
    what is ignored could otherwise first write the rule."""
    directories = list(directories)
    if not directories:
        return []
    # The slash says that it is a directory, also where it does not exist yet.
    found = git_lists(
        workspace,
        "check-ignore",
        "--stdin",
        "--verbose",
        stdin=[f"{d}/" for d in directories],
        # 1: none of them is ignored
        accept=(0, 1),
    )
    ignored: dict[str, str] = {}
    for source, _, pattern, path in zip(*[iter(found or ())] * 4, strict=False):
        if not pattern.startswith("!"):
            ignored[path.rstrip("/")] = source
    out = [d for d in directories if d in ignored]
    if settled:
        sources = {s for s in ignored.values() if not _is_settled(workspace, s)}
        out = [d for d in out if ignored[d] not in sources]
    if not out:
        return []
    # Tracked files, and new ones that git would offer to add: `build/*` with `!build/keep.txt`
    # makes git say that `build/` is ignored.
    seen = git_lists(
        workspace,
        "ls-files",
        "--cached",
        "--others",
        "--exclude-standard",
        "--",
        *(f":(literal){d}" for d in out),
    )
    if seen is None:
        return []
    return [d for d in out if not any(s == d or s.startswith(f"{d}/") for s in seen)]


def _is_settled(workspace: str, source: str) -> bool:
    if source.endswith("info/exclude"):
        return False  # the repository's own list: git does not say when it was changed
    if os.path.isabs(source):
        return True  # the user's own list, outside the repository
    return git_lists(workspace, "status", "--porcelain", "--", f":(literal){source}") == []


def git_lists(
    workspace: str,
    *arguments: str,
    stdin: list[str] | None = None,
    accept: tuple[int, ...] = (0,),
) -> list[str] | None:
    """What a git command with `-z` lists. Empty where there is no repository, and None if git
    gives no answer."""
    command, *rest = arguments
    try:
        done = subprocess.run(
            ["git", "-c", "core.fsmonitor=false", command, "-z", *rest],
            cwd=workspace,
            env={**os.environ, "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"},
            capture_output=True,
            input="\0".join(stdin or ()),
            text=True,
            timeout=20,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    if done.returncode not in accept:
        return [] if "not a git repository" in done.stderr else None
    return [line for line in done.stdout.split("\0") if line]


def _ends_with(parts: list[str], names: tuple[str, ...]) -> bool:
    return any(parts[-len(n.split("/")) :] == n.split("/") for n in names)


def _literal(path: str) -> str:
    return "".join(f"\\{c}" if c in "*?[\\" else c for c in path)


def _below(root: str, path: str, *, itself: bool = False) -> str | None:
    """`path` relative to `root`, if it is below it."""
    if path == root:
        return "." if itself else None
    prefix = root.rstrip("/") + "/"
    return path.removeprefix(prefix) if path.startswith(prefix) else None
