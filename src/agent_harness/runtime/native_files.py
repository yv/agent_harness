"""Use the policy's resolved path without following replacement symlinks."""

from __future__ import annotations

import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import Any

from deepagents.backends import LocalShellBackend
from deepagents.backends.protocol import (
    DeleteResult,
    EditResult,
    GlobResult,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)
from deepagents.backends.utils import perform_string_replacement

from agent_harness.permissions.paths import NO_PATH_RULES, PathRules, real_path

_CLOSED = "off limits by `filesystem.deny_roots` in scope.yaml"
_RECURSIVE = ContextVar("native_recursive_delete", default=True)


@contextmanager
def native_delete_scope(*, recursive: bool) -> Iterator[None]:
    token = _RECURSIVE.set(recursive)
    try:
        yield
    finally:
        _RECURSIVE.reset(token)


def mutation_identity(path: str) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    """The identities of the parent and the file entry shown in a permission request."""

    def identity(entry: str) -> tuple[int, int] | None:
        try:
            info = os.lstat(entry)
        except OSError:
            return None
        return info.st_dev, info.st_ino

    return identity(os.path.dirname(path)), identity(path)


@contextmanager
def _parent(path: str, *, create: bool = False) -> Iterator[tuple[int, str]]:
    directory, name = os.path.split(path)
    if not name:
        raise OSError("the filesystem root cannot be changed")
    if os.open not in os.supports_dir_fd or not hasattr(os, "O_NOFOLLOW"):
        raise OSError("safe native file mutations are unavailable on this platform")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(os.path.sep, flags)
    try:
        for component in directory.split(os.path.sep):
            if not component:
                continue
            try:
                child = os.open(component, flags, dir_fd=parent)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(component, dir_fd=parent)
                except FileExistsError:
                    pass  # A concurrent write may have made this directory.
                child = os.open(component, flags, dir_fd=parent)
            os.close(parent)
            parent = child
        yield parent, name
    finally:
        os.close(parent)


@contextmanager
def _regular_file(parent: int, name: str, flags: int, mode: str):
    fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("native writes need a regular file with one link")
        with os.fdopen(fd, mode, encoding="utf-8", newline="", closefd=False) as file:
            yield file
    finally:
        os.close(fd)


class NativeFiles(LocalShellBackend):
    """Local backend that opens each approved path component relative to its parent, and leaves out
    what `scope.yaml` closes: a search of the workspace goes past it without a question."""

    def __init__(self, *args: Any, path_rules: PathRules = NO_PATH_RULES, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.path_rules = path_rules

    def _open(self, found: list[Any] | None) -> list[Any] | None:
        """The entries that may be shown. A closed directory keeps its own name in a listing."""
        if not found or not self.path_rules:
            return found
        directories: dict[str, str] = {}
        out = []
        for item in found:
            parent, name = os.path.split(os.path.join(self.cwd, item["path"].rstrip("/")))
            if parent not in directories:
                directories[parent] = real_path(parent)
            if not self.path_rules.closes(directories[parent]) and (
                "is_dir" in item or not self.path_rules.closes(f"{directories[parent]}/{name}")
            ):
                out.append(item)
        return out

    def _is_closed(self, path: str | None) -> bool:
        place = os.path.join(self.cwd, os.path.expanduser(path or "."))
        return self.path_rules.closes(place)

    def ls(self, path: str) -> LsResult:
        if self._is_closed(path):
            return LsResult(error=f"{path}: {_CLOSED}", entries=None)
        result = super().ls(path)
        return replace(result, entries=self._open(result.entries))

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        if self._is_closed(file_path):
            return ReadResult(error=f"{file_path}: {_CLOSED}")
        return super().read(file_path, offset, limit)

    def grep(
        self, pattern: str, path: str | None = None, glob: str | None = None, **options: Any
    ) -> GrepResult:
        if self._is_closed(path):
            return GrepResult(error=f"{path}: {_CLOSED}")
        result = super().grep(pattern, path, glob, **options)
        return replace(result, matches=self._open(result.matches))

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        if self._is_closed(path):
            return GlobResult(error=f"{path}: {_CLOSED}", matches=None)
        result = super().glob(pattern, path)
        return replace(result, matches=self._open(result.matches))

    def _mutation_path(self, file_path: str) -> str:
        if self.virtual_mode:
            file_path = file_path.lstrip(os.path.sep)
            if ".." in file_path or file_path.startswith("~"):
                raise OSError("Path traversal not allowed")
        return os.path.abspath(os.path.join(self.cwd, file_path))

    def write(self, file_path: str, content: str) -> WriteResult:
        try:
            with (
                _parent(self._mutation_path(file_path), create=True) as (parent, name),
                _regular_file(parent, name, os.O_WRONLY | os.O_CREAT, "w") as file,
            ):
                file.write(content)
                file.truncate()
        except (OSError, UnicodeError) as error:
            return WriteResult(error=f"Error writing file '{file_path}': {error}")
        return WriteResult(path=file_path)

    def edit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult:
        try:
            with (
                _parent(self._mutation_path(file_path)) as (parent, name),
                _regular_file(parent, name, os.O_RDWR, "r+") as file,
            ):
                result = perform_string_replacement(
                    file.read(), old_string, new_string, replace_all
                )
                if isinstance(result, str):
                    return EditResult(error=result)
                content, occurrences = result
                file.seek(0)
                file.write(content)
                file.truncate()
        except (OSError, UnicodeError) as error:
            return EditResult(error=f"Error editing file '{file_path}': {error}")
        return EditResult(path=file_path, occurrences=int(occurrences))

    def delete(self, file_path: str) -> DeleteResult:
        try:
            with _parent(self._mutation_path(file_path)) as (parent, name):
                if stat.S_ISDIR(os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode):
                    if not _RECURSIVE.get():
                        raise OSError("the target is now a directory and needs a recursive check")
                    if not shutil.rmtree.avoids_symlink_attacks:
                        raise OSError("safe recursive deletion is unavailable on this platform")
                    shutil.rmtree(name, dir_fd=parent)
                else:
                    os.unlink(name, dir_fd=parent)
        except OSError as error:
            return DeleteResult(error=f"Error deleting '{file_path}': {error}")
        return DeleteResult(path=file_path)
