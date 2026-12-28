"""Make the data of a plugin: run its `plugin.py` once, in the sandbox, and keep what it says.

The declarations are code, and that of somebody else for a plugin that was copied from somewhere.
So they run without the network, without logins and without the keys of the harness, on a copy of
the directory. What comes back is read as data and validated.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

from agent_harness.permissions import default_policy, find_credentials
from agent_harness.permissions.plugins import (
    DATA,
    DECLARATIONS,
    FORMAT,
    Plugin,
    parse_plugin,
    read_examples,
    source_digest,
)
from agent_harness.runtime.sandbox import make_sandbox

SECONDS = 60
MAX_BYTES = 50_000_000
_SOURCE_ROOT = Path(__file__).parents[2]
_PROGRAM = (
    "import json, pathlib, sys; sys.path.insert(0, sys.argv[1]); "
    "from agent_harness.plugins import describe; "
    "print(json.dumps(describe(pathlib.Path(sys.argv[2]))))"
)


class BuildError(Exception):
    """A plugin that cannot be built, with the reason."""


@dataclass(frozen=True)
class Built:
    plugin: Plugin
    # What was there before, if that can still be read.
    before: Plugin | None


def _run(directory: Path, *, sandboxed: bool) -> str:
    with tempfile.TemporaryDirectory(prefix="harness-plugin-") as holder:
        root = Path(holder).resolve()
        copy = root / "plugin"
        shutil.copytree(directory, copy, ignore=shutil.ignore_patterns("__pycache__", ".*"))
        words = [sys.executable, "-I", "-B", "-c", _PROGRAM, str(_SOURCE_ROOT)]
        command = shlex.join([*words, str(copy / DECLARATIONS)])
        if sandboxed:
            rules = default_policy().tables.credentials
            python_roots = tuple(
                dict.fromkeys(
                    p
                    for p in (
                        str(_SOURCE_ROOT),
                        os.path.realpath(sys.prefix),
                        os.path.realpath(sys.base_prefix),
                        str(Path(os.path.abspath(sys.executable)).parent.parent),
                    )
                    if p and os.path.exists(p)
                )
            )
            sandbox = make_sandbox(
                copy,
                unreadable=find_credentials(copy, rules, Path.home()).paths,
                logins=rules.logins,
                git_writable=False,
                scope_read_roots=python_roots,
            )
            if sandbox is None:
                raise BuildError(
                    "no sandbox works on this machine, and the declarations of a plugin are code. "
                    "For a plugin that you wrote or have read, use --no-sandbox"
                )
            command = sandbox.wrap(command)
        # None of the variables of the harness, with its keys.
        environment = {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "HOME": str(root),
            "LANG": "C.UTF-8",
        }
        try:
            done = subprocess.run(
                ["/bin/sh", "-c", command],
                cwd=copy,
                env=environment,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=SECONDS,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise BuildError(f"{DECLARATIONS} did not end within {SECONDS} seconds") from None
    if done.returncode != 0:
        lines = done.stderr.decode(errors="replace").strip().splitlines()
        raise BuildError(f"{DECLARATIONS}: {lines[-1] if lines else 'it failed'}")
    if len(done.stdout) > MAX_BYTES:
        raise BuildError(f"{DECLARATIONS} makes more than {MAX_BYTES} bytes of data")
    return done.stdout.decode(errors="replace")


def make(directory: Path, *, sandboxed: bool = True) -> Built:
    """The plugin as its declarations describe it now. Nothing is written."""
    if not (directory / DECLARATIONS).is_file():
        raise BuildError(f"{directory} has no {DECLARATIONS}")
    digest = source_digest(directory)
    try:
        said = json.loads(_run(directory, sandboxed=sandboxed))
    except ValueError:
        raise BuildError(f"{DECLARATIONS} must not print anything") from None
    if not isinstance(said, dict):
        raise BuildError(f"{DECLARATIONS} did not describe a plugin")
    data = {"format": FORMAT, "source": digest, **said}
    raw = (json.dumps(data, indent=1, ensure_ascii=False) + "\n").encode()
    try:
        plugin = parse_plugin(directory.name, directory, raw)
        plugin = replace(plugin, examples=read_examples(directory))
    except ValueError as exc:
        raise BuildError(str(exc)) from exc
    try:
        before = parse_plugin(directory.name, directory, (directory / DATA).read_bytes())
    except (OSError, ValueError):
        before = None
    return Built(plugin, before)


def save(plugin: Plugin) -> None:
    path = plugin.directory / DATA
    temporary = path.with_name(f".{DATA}.new")
    temporary.write_bytes(plugin.raw)
    os.replace(temporary, path)
