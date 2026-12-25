"""`harness plugin list | show | check | build`."""

from __future__ import annotations

import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from agent_harness.permissions import Effect, PolicyError, load_policy, user_policy_file
from agent_harness.permissions.examples import example_problems, hostile_problems
from agent_harness.permissions.plugins import (
    DECLARATIONS,
    PACKAGED,
    Plugin,
    plugin_directories,
    read_plugin,
)
from agent_harness.permissions.policy import user_plugins_directory
from agent_harness.permissions.remote import Command, Parameter, RemoteProgram
from agent_harness.plugins.build import BuildError, make, save

_VALUES = {
    "repo": "OWNER/NAME",
    "jq": "EXPRESSION",
    "path": "PATH in the workspace or /tmp",
    "method": "GET",
    "sends": "FILE",
}
_ASKED_KINDS = {"server", "login", "code", "code_flag", "field", "raw_field", "body"}


def find(name: str) -> Path:
    """The directory of a plugin: a path, one of the user's, or a packaged one."""
    candidates = [user_plugins_directory() / name, PACKAGED / name]
    if "/" in name or name in (".", ".."):
        candidates = [Path(name).expanduser().resolve()]
    for directory in candidates:
        if (directory / DECLARATIONS).is_file():
            return directory
    raise BuildError(f"no plugin '{name}' in {user_plugins_directory()} or among the packaged ones")


def _others(plugin: Plugin) -> list[Plugin]:
    """The plugins it would be loaded with, as far as they can be read."""
    out: dict[str, Plugin] = {}
    for base in (PACKAGED, user_plugins_directory()):
        for directory in plugin_directories(base):
            if directory.name != plugin.name:
                try:
                    out[directory.name] = read_plugin(directory, packaged=base == PACKAGED)
                except (OSError, ValueError):
                    continue
    return list(out.values())


def problems(plugin: Plugin) -> list[str]:
    """Everything that is wrong with a plugin, next to the others."""
    try:
        policy = load_policy(plugins=(plugin, *_others(plugin)))
    except PolicyError as exc:
        return [str(exc)]
    return example_problems(plugin, policy.tables) or hostile_problems(plugin, policy)


# --- what runs without a question -------------------------------------------------------------


def _shown(name: str, parameter: Parameter) -> str:
    value = _VALUES.get(parameter.kind, name.upper().replace("_", "-"))
    if parameter.pattern is not None and parameter.kind == "text":
        value = f"{value}~{parameter.pattern.pattern}"
    return "" if parameter.kind == "flag" else value


def _unasked(program: RemoteProgram, command: Command) -> list[str]:
    """The arguments with which a command stays a read, one per entry."""
    words = [*command.words, *([command.rest] if command.rest else [])]
    out = [_shown(n, p) + ("..." if p is (command.rest or (0, 0))[1] else "") for n, p in words]
    for name, option in {**command.options, **program.options}.items():
        if option.kind not in _ASKED_KINDS and option.raises in (None, Effect.READ):
            out.append(" ".join(filter(None, ("|".join(option.names), _shown(name, option)))))
    return out


def unasked(plugin: Plugin) -> dict[str, list[str]]:
    """The commands that may run without a question, with their arguments."""
    return {
        f"{program.program} {name}": _unasked(program, command)
        for program in plugin.programs
        for name, command in program.commands.items()
        if command.effect in (Effect.READ, None) and command.secret is not True
    }


def newly_unasked(before: Plugin | None, after: Plugin) -> list[str]:
    old = unasked(before) if before else {}
    out = []
    for name, arguments in unasked(after).items():
        if name not in old:
            out.append(f"{name}  {' '.join(f'[{a}]' for a in arguments)}".rstrip())
        elif more := [a for a in arguments if a not in old[name]]:
            out.append(f"{name}  now also with {' '.join(f'[{a}]' for a in more)}")
    return out


def _print_list(title: str, entries: Iterable[str]) -> None:
    entries = list(entries)
    if entries:
        print(f"\n{title}")
        for entry in entries:
            print(f"  {entry}")


def show(plugin: Plugin) -> None:
    print(f"{plugin.name}: {plugin.directory}")
    for program in plugin.programs:
        if program.tested_with:
            print(f"Tested with {program.program} {', '.join(program.tested_with)}")
    by_name = {f"{p.program} {n}": c for p in plugin.programs for n, c in p.commands.items()}
    lines = []
    for name, arguments in unasked(plugin).items():
        command = by_name[name]
        note = " (only a GET or a query)" if command.effect is None else ""
        note += " (writes files here, asked for where writes are)" if command.writes_here else ""
        note += " (asked for if it shows a login)" if command.secret else ""
        lines.append(f"{name}{note}")
        lines += [f"    {argument}" for argument in arguments]
    _print_list("Runs without a question, with these arguments only:", lines)
    print("\nAsked for, or refused where nobody can be asked; so is everything not listed:")
    for effect in (Effect.WRITE, Effect.DESTRUCTIVE, Effect.UNKNOWN):
        names = [n for n, c in by_name.items() if c.effect == effect]
        names += [n for n, c in by_name.items() if effect == Effect.WRITE and c.secret is True]
        if names:
            print(f"  {effect.value}: {', '.join(sorted(names))}")
    _print_list(
        "Logins, protected even if the plugin is switched off:",
        sorted({*plugin.login_files, *plugin.login_places}),
    )
    _print_list(
        "A line that sets one of these is asked for:",
        sorted({v for p in plugin.programs for v in p.variables}),
    )


def _list() -> int:
    policy = load_policy(user_policy_file())
    for plugin in policy.plugins:
        origin = "packaged" if plugin.packaged else "yours"
        state = ", switched off" if plugin.name in policy.disabled else ""
        programs = ", ".join(p.program for p in plugin.programs)
        reads = len(unasked(plugin))
        total = sum(len(p.commands) for p in plugin.programs)
        print(
            f"{plugin.name} ({origin}{state}): {programs}; {total} commands, "
            f"{reads} of them can run without a question"
        )
    return 0


def _check(names: list[str]) -> int:
    if names:
        plugins = [read_plugin(find(name)) for name in names]
    else:
        plugins = list(load_policy(user_policy_file()).plugins)
    failed = False
    for plugin in plugins:
        found = problems(plugin)
        failed = failed or bool(found)
        print(f"{plugin.name}: {len(plugin.examples)} examples, {len(found)} problems")
        for problem in found:
            print(f"  {problem}")
    return 1 if failed else 0


def _build(name: str, *, sandboxed: bool) -> int:
    built = make(find(name), sandboxed=sandboxed)
    if found := problems(built.plugin):
        print(f"{built.plugin.name}: not built, {len(found)} problems", file=sys.stderr)
        for problem in found:
            print(f"  {problem}", file=sys.stderr)
        return 1
    save(built.plugin)
    print(f"{built.plugin.name}: built")
    _print_list(
        "Runs without a question from now on, and did not before:",
        newly_unasked(built.before, built.plugin),
    )
    return 0


def plugin_command(args: Any) -> int:
    try:
        if args.plugin_command == "list":
            return _list()
        if args.plugin_command == "show":
            show(read_plugin(find(args.name)))
            return 0
        if args.plugin_command == "check":
            return _check(args.name)
        return _build(args.name, sandboxed=not args.no_sandbox)
    except (BuildError, OSError, ValueError) as exc:
        print(f"harness: plugin: {exc}", file=sys.stderr)
        return 2
