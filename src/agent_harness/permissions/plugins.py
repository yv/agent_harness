"""Load plugins and merge them into the tables of the policy.

A plugin is a directory with `plugin.py` (declarations, see `agent_harness.plugins`),
`plugin.json` (what `harness plugin build` made of them) and `examples.tsv`. Only the data is
read here; no code of a plugin runs in a session. After `merge` nothing knows what a plugin is.
Design: proposals/infrastructure_plugins_concept.md.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from agent_harness.permissions.remote import RemoteProgram, service_for_program

PACKAGED = Path(__file__).parents[1] / "plugins"
FORMAT = 1
DATA = "plugin.json"
DECLARATIONS = "plugin.py"
EXAMPLES = "examples.tsv"
# Not part of what the data is built from.
_NOT_SOURCES = {DATA, EXAMPLES, "GUIDE.md"}

# Names that the classifier itself knows, besides those in the tables.
_CORE = frozenset(
    [
        "cd",
        "sed",
        "find",
        "ps",
        "curl",
        "dd",
        "sqlite3",
        "uv",
        "env",
        "read",
        "printf",
        "getopts",
        "mapfile",
        "readarray",
        "kill",
        "pkill",
        "killall",
    ]
)


@dataclass(frozen=True)
class Example:
    command: str
    # `read`, with `here` if it also writes on this machine and `secret` if it shows a login.
    expected: frozenset[str]


@dataclass(frozen=True)
class Plugin:
    name: str
    directory: Path
    programs: tuple[RemoteProgram, ...]
    # Files with a login in them, and files and directories that the sandbox closes.
    login_files: tuple[str, ...] = ()
    login_places: tuple[str, ...] = ()
    examples: tuple[Example, ...] = ()
    packaged: bool = True
    # The data as it is on disk, for the policy hash.
    raw: bytes = field(default=b"", repr=False)


def source_digest(directory: Path) -> str:
    """Identifies what the data of a plugin was built from."""
    digest = hashlib.sha256()
    for path in sorted(p for p in directory.rglob("*") if p.is_file()):
        relative = path.relative_to(directory)
        if relative.parts[0] in _NOT_SOURCES or any(
            part == "__pycache__" or part.startswith(".") for part in relative.parts
        ):
            continue
        content = path.read_bytes()
        digest.update(f"{relative.as_posix()}\0{len(content)}\0".encode())
        digest.update(content)
    return digest.hexdigest()


def parse_plugin(
    name: str,
    directory: Path,
    raw: bytes,
    *,
    packaged: bool = False,
    examples: tuple[Example, ...] = (),
) -> Plugin:
    """The plugin that this data describes. Raises ValueError with the entry named."""
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ValueError(f"{DATA} is not JSON: {exc}") from None
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise ValueError(f"{DATA} has another format; run `harness plugin build {name}`")
    if extra := set(data) - {"format", "source", "programs", "logins"}:
        raise ValueError(f"unknown keys {sorted(extra)}")
    entries = data.get("programs")
    if not isinstance(entries, list) or not entries:
        raise ValueError("it describes no program")
    logins = data.get("logins") or {}
    if not isinstance(logins, dict) or set(logins) - {"files", "places"}:
        raise ValueError("logins must be `files` and `places`")
    for path in (paths := [*logins.get("files", []), *logins.get("places", [])]):
        # A plugin adds places that are protected. The home directory itself is not one.
        if not isinstance(path, str) or not re.fullmatch(r"(~/|/)[^*?\[/]+(/.*)?", path):
            raise ValueError(f"logins: {path!r} must start with `~/` or `/` and name a place there")
        if ".." in path.split("/"):
            raise ValueError(f"logins: {path!r} leaves its place")
    if len(set(paths)) != len(paths):
        raise ValueError("logins: a place is there twice")
    return Plugin(
        name=name,
        directory=directory,
        programs=tuple(RemoteProgram.from_dict(entry) for entry in entries),
        login_files=tuple(logins.get("files", [])),
        login_places=tuple(logins.get("places", [])),
        examples=examples,
        packaged=packaged,
        raw=raw,
    )


def read_examples(directory: Path) -> tuple[Example, ...]:
    path = directory / EXAMPLES
    if not path.is_file():
        raise ValueError(f"{EXAMPLES} is missing")
    out = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        expected, tab, command = line.partition("\t")
        if not tab or not command.strip():
            raise ValueError(f"{EXAMPLES}:{number}: must be CLASS, a tab and a command")
        out.append(Example(command.strip(), frozenset(expected.split())))
    return tuple(out)


def read_plugin(directory: Path, *, packaged: bool = False) -> Plugin:
    path = directory / DATA
    if not path.is_file():
        raise ValueError(f"it is not built; run `harness plugin build {directory.name}`")
    raw = path.read_bytes()
    plugin = parse_plugin(
        directory.name, directory, raw, packaged=packaged, examples=read_examples(directory)
    )
    if not packaged and json.loads(raw).get("source") != source_digest(directory):
        raise ValueError(f"it has changed; run `harness plugin build {directory.name}`")
    return plugin


def plugin_directories(base: Path) -> list[Path]:
    if not base.is_dir():
        return []
    return sorted(d for d in base.iterdir() if (d / DECLARATIONS).is_file() or (d / DATA).is_file())


@cache
def packaged_plugins() -> tuple[Plugin, ...]:
    return tuple(read_plugin(d, packaged=True) for d in plugin_directories(PACKAGED))


def _core_programs(tables: dict[str, Any]) -> frozenset[str]:
    """The programs that the tables describe themselves."""
    names: set[str] = set(_CORE)
    for key in ("commands", "runners", "wrappers", "interpreters"):
        names |= {str(name).split()[0] for name in tables.get(key) or {}}
    for key in ("shells", "shell_state_commands"):
        names |= set(tables.get(key) or ())
    credentials = tables.get("credentials") or {}
    # What these do is known, and a plugin would change it for lines without its program.
    for key in ("no_content", "silent"):
        names |= {str(name).split()[0] for name in credentials.get(key) or ()}
    names |= set((tables.get("always_allow") or {}).get("no_subcommands") or ())
    return frozenset(names)


def merge(
    tables: dict[str, Any], plugins: Iterable[Plugin], disabled: frozenset[str] = frozenset()
) -> dict[str, Any]:
    """The tables with what the plugins say. Lists are united, so the order does not matter, and
    a program belongs to one plugin or to the tables. A plugin that is switched off still has its
    logins protected, and its programs still count as using the network."""
    core = _core_programs(tables)
    owners: dict[str, str] = {}
    remote: dict[str, RemoteProgram] = {}
    remote_services: dict[str, str] = {}
    files: set[str] = set()
    places: set[str] = set()
    for plugin in sorted(plugins, key=lambda p: p.name):
        files |= set(plugin.login_files)
        places |= set(plugin.login_places)
        for program in plugin.programs:
            name = program.program
            if name in core or name.split(".")[0] in core:  # `mkfs.ext4`, `python3.13`
                raise ValueError(
                    f"plugin {plugin.name}: `{name}` is a program of the harness's tables"
                )
            if name in owners:
                raise ValueError(f"plugins {owners[name]} and {plugin.name} both describe `{name}`")
            owners[name] = plugin.name
            if service := service_for_program(program):
                remote_services[name] = service
            if plugin.name not in disabled:
                remote[name] = program

    credentials = dict(tables.get("credentials") or {})
    access = dict(tables.get("access") or {})
    always = dict(tables.get("always_allow") or {})
    credentials["files"] = _united(credentials.get("files"), files)
    credentials["logins"] = _united(credentials.get("logins"), places | files)
    access["network"] = _united(access.get("network"), set(owners))
    # What a plugin knows about names replaces an entry there.
    always["tools"] = {k: v for k, v in (always.get("tools") or {}).items() if k not in remote}
    return {
        **tables,
        "credentials": credentials,
        "access": access,
        "always_allow": always,
        "remote": remote,
        "remote_services": remote_services,
    }


def _united(listed: Iterable[str] | None, more: set[str]) -> list[str]:
    listed = list(listed or ())
    return [*listed, *sorted(more - set(listed))]
