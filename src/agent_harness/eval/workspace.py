"""Disposable workspaces and blocking resource lifecycles for evaluation tasks."""

from __future__ import annotations

import asyncio
import os
import shutil
import stat
import tempfile
from collections.abc import AsyncIterator, Iterator
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from agent_harness.permissions import default_policy
from agent_harness.permissions.scope import Scope

if TYPE_CHECKING:
    from agent_harness.runtime.container import ContainerBackend


@asynccontextmanager
async def task_resource[T](resource: AbstractContextManager[T]) -> AsyncIterator[T]:
    """Keep a blocking resource off the event loop and wait for cleanup on cancellation."""
    opening = asyncio.create_task(asyncio.to_thread(resource.__enter__))
    try:
        value = await asyncio.shield(opening)
    except asyncio.CancelledError:
        await asyncio.gather(opening, return_exceptions=True)
        if opening.exception() is None:
            await asyncio.to_thread(resource.__exit__, None, None, None)
        raise
    try:
        yield value
    finally:
        closing = asyncio.create_task(asyncio.to_thread(resource.__exit__, None, None, None))
        try:
            await asyncio.shield(closing)
        except asyncio.CancelledError:
            await closing
            raise


def copy_workspace(source: Path, destination: Path) -> None:
    """Copy benchmark files, keeping host paths, Git metadata and credentials out of the copy."""
    source = source.resolve(strict=True)
    credentials = default_policy().tables.credentials

    def blocked(path: Path) -> bool:
        relative = path.relative_to(source)
        return any(part.lower() == ".git" for part in relative.parts) or any(
            credentials.is_file(candidate.as_posix()) for candidate in (relative, *relative.parents)
        )

    def ignore_directory(directory: str, names: list[str]) -> list[str]:
        ignored: list[str] = []
        for name in names:
            path = Path(directory) / name
            mode = path.lstat().st_mode
            if blocked(path):
                ignored.append(name)
            elif stat.S_ISLNK(mode):
                target = path.readlink()
                if target.is_absolute():
                    ignored.append(name)
                    continue
                # Check both lexical and resolved targets so an alias cannot expose skipped files.
                try:
                    lexical = Path(os.path.normpath(path.parent / target))
                    resolved = path.resolve(strict=True)
                except (OSError, RuntimeError):
                    ignored.append(name)
                    continue
                if any(
                    not candidate.is_relative_to(source) or blocked(candidate)
                    for candidate in (lexical, resolved)
                ):
                    ignored.append(name)
            elif not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                ignored.append(name)
        return ignored

    shutil.copytree(source, destination, symlinks=True, ignore=ignore_directory)


@contextmanager
def container_workspace(cwd: Path, scope: Scope) -> Iterator[tuple[Path, ContainerBackend]]:
    """Start a network-closed task container on a private copy and discard it after the task."""
    from agent_harness.runtime.container import ContainerBackend
    from agent_harness.runtime.sandbox import Limits

    if scope.network.mode != "closed":
        raise ValueError("evaluation containers require closed networking")
    with tempfile.TemporaryDirectory(prefix="agent-harness-eval-") as temporary:
        workspace = Path(temporary).resolve() / "workspace"
        copy_workspace(cwd, workspace)
        scope_path = workspace / ".agent-harness" / "scope.yaml"
        limits = Limits(
            workspace=str(workspace),
            tmp="/tmp",
            read_only=(str(scope_path),) if scope_path.is_file() else (),
            read_only_workspace=True,
        )
        sandbox = ContainerBackend(scope, limits)
        try:
            sandbox.start()
            yield workspace, sandbox
        finally:
            sandbox.close()
