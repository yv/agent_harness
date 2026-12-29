"""The file tools for paths that only the container has, such as `/opt` or its `/tmp`.

The workspace is a live mount, which the harness reads and changes on this machine. Everything
else is looked up where the agent means it, inside the container. An image has to provide only
`/bin/sh` and the usual small programs, so these are shell scripts and not Python. Paths and
patterns are arguments of the scripts and never part of their text.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Callable
from dataclasses import dataclass

from deepagents.backends.protocol import FileInfo, GlobResult, GrepMatch, GrepResult, LsResult
from deepagents.backends.utils import InvalidGlobPatternError, compile_grep_include_glob

# What one call takes out of the container.
READ_LIMIT = 20_000_000
SEARCH_LIMIT = 2_000_000

_MISSING, _DIRECTORY, _DENIED, _NOT_REGULAR = 3, 4, 5, 6
_PROBLEMS = {
    _MISSING: "no such file or directory in the container",
    _DIRECTORY: "it is a directory",
    _DENIED: "permission denied",
    _NOT_REGULAR: "it is not a regular file",
}

_LS = r"""
[ -d "$1" ] || { [ -e "$1" ] && exit 6; exit 3; }
cd -- "$1" 2>/dev/null && [ -r . ] || exit 5
for f in * .[!.]* ..?*; do
  if [ -d "$f" ]; then printf 'd%s\0' "$f"
  elif [ -e "$f" ] || [ -L "$f" ]; then printf 'f%s\0' "$f"; fi
done
"""
_READ = r"""
[ -d "$1" ] && exit 4
[ -e "$1" ] || exit 3
[ -f "$1" ] || exit 6
[ -r "$1" ] || exit 5
head -c "$2" < "$1"
"""
_WRITE = r"""
[ -d "$1" ] && exit 4
[ -e "$1" ] && [ ! -f "$1" ] && exit 6
mkdir -p -- "$(dirname -- "$1")" && cat > "$1"
"""
_DELETE = r"""
[ -e "$1" ] || [ -L "$1" ] || exit 3
if [ -d "$1" ] && [ ! -L "$1" ] && [ "$2" != recursive ]; then exit 4; fi
rm -rf -- "$1"
"""
# Not into the kernel's file systems, nor a second time into the workspace under its other name.
# A search that takes too long gives what it found.
_FIND = r"""
[ -e "$1" ] || exit 3
base=$1 limit=$2 other=$3
if command -v timeout >/dev/null 2>&1; then within='timeout 20'; else within=; fi
search() {
  $within find -H "$base" \( -path /proc -o -path /sys -o -path /dev -o -path "$other" \) -prune \
    -o "$@" 2>/dev/null
  if [ $? -eq 124 ]; then echo stopped >&2; fi
}
"""
_GLOB = _FIND + r"""search \( -type f -o -type l \) -print | head -c "$limit" """
_GREP = (
    _FIND
    + r"""
text=$4 flags=$5
for flag in -I --null; do
  if printf x | grep $flag x >/dev/null 2>&1; then flags="$flags $flag"; fi
done
search -type f -exec grep -HnF $flags -e "$text" -- {} + | head -c "$limit"
"""
)
_MATCH = re.compile(r"(?P<path>[^\0]*?)(?:\0|:)(?P<line>\d+):(?P<text>.*)", re.DOTALL)
_MAGIC = re.compile(r"[*?\[{]")


@dataclass(frozen=True)
class Captured:
    """What a script of the harness wrote in the container."""

    code: int
    output: bytes
    errors: str


# Runs a script with arguments and standard input.
Run = Callable[..., Captured]


def _check(done: Captured) -> None:
    if done.code:
        said = done.errors.strip().splitlines()
        raise OSError(_PROBLEMS.get(done.code) or (said[-1] if said else f"exit {done.code}"))


def split_pattern(pattern: str, path: str | None) -> tuple[str, str | None]:
    """An absolute glob pattern as one below the directory that its fixed part names.

    `/opt/*/bin` is `/*/bin` in `/opt`. With a `path`, a pattern that repeats it is one below it,
    and any other leading slash stands for the path itself, as the tool describes it.
    """
    if not pattern.startswith("/"):
        return pattern, path
    if path is not None and path != "/":
        base = path.rstrip("/")
        return (pattern[len(base) :] if pattern.startswith(base + "/") else pattern), path
    parts = pattern.split("/")
    fixed = next((i for i, part in enumerate(parts) if _MAGIC.search(part)), len(parts) - 1)
    fixed = min(fixed, len(parts) - 1)
    return "/" + "/".join(parts[fixed:]), "/".join(parts[:fixed]) or "/"


def ls(run: Run, path: str) -> LsResult:
    done = run(_LS, path)
    if done.code == _MISSING:
        return LsResult(error=f"Path '{path}': path_not_found")
    if done.code == _NOT_REGULAR:
        return LsResult(error=f"Path '{path}': not_a_directory")
    try:
        _check(done)
    except OSError as error:
        return LsResult(error=f"Cannot list '{path}': {error}")
    entries: list[FileInfo] = []
    for entry in done.output.decode("utf-8", errors="replace").split("\0")[:-1]:
        is_dir = entry[0] == "d"
        name = posixpath.join(path, entry[1:]) + "/" * is_dir
        entries.append({"path": name, "is_dir": is_dir})
    return LsResult(entries=sorted(entries, key=lambda e: e["path"]))


def read(run: Run, path: str) -> bytes:
    done = run(_READ, path, str(READ_LIMIT + 1))
    _check(done)
    if len(done.output) > READ_LIMIT:
        raise OSError(f"it has more than {READ_LIMIT} bytes")
    return done.output


def write(run: Run, path: str, content: str) -> None:
    _check(run(_WRITE, path, body=content.encode("utf-8")))


def delete(run: Run, path: str, *, recursive: bool) -> None:
    _check(run(_DELETE, path, "recursive" if recursive else ""))


def _lines(done: Captured) -> tuple[list[str], bool]:
    """The complete lines of a search, and whether there may be more."""
    cut = len(done.output) >= SEARCH_LIMIT
    lines = done.output.decode("utf-8", errors="replace").split("\n")[:-1]
    return lines, cut or "stopped" in done.errors


def _relative(path: str, base: str) -> str:
    return posixpath.basename(path) if path == base else posixpath.relpath(path, base)


def glob(run: Run, pattern: str, path: str, *, other: str) -> GlobResult:
    try:
        matches = compile_grep_include_glob(pattern)
    except InvalidGlobPatternError as error:
        return GlobResult(error=str(error))
    done = run(_GLOB, path, str(SEARCH_LIMIT), other)
    if done.code == _MISSING:
        return GlobResult(matches=[])
    lines, cut = _lines(done)
    found: list[FileInfo] = [
        {"path": line, "is_dir": False}
        for line in sorted(lines)
        if line != path and matches(_relative(line, path))
    ]
    return GlobResult(matches=found, truncated=cut, truncation_reason="budget" if cut else None)


def grep(
    run: Run,
    text: str,
    path: str,
    include: str | None,
    *,
    other: str,
    max_count: int | None,
    ignore_case: bool,
) -> GrepResult:
    try:
        matches = compile_grep_include_glob(include) if include else None
    except InvalidGlobPatternError as error:
        return GrepResult(error=str(error), matches=[])
    done = run(_GREP, path, str(SEARCH_LIMIT), other, text, "-i" if ignore_case else "")
    if done.code == _MISSING:
        return GrepResult(matches=[])
    lines, cut = _lines(done)
    found: list[GrepMatch] = []
    for line in lines:
        match = _MATCH.fullmatch(line)
        if match is None or (matches and not matches(_relative(match["path"], path))):
            continue
        if max_count is not None and len(found) >= max_count:
            cut = True
            break
        found.append({"path": match["path"], "line": int(match["line"]), "text": match["text"]})
    return GrepResult(matches=found, truncated=cut)
