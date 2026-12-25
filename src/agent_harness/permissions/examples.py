"""Check a plugin against its examples, and against hostile variants made from them.

The examples are checked whenever a plugin is loaded. The variants need no word from its author:
whatever runs without a question must not do so with something added that was not judged.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import TYPE_CHECKING

from agent_harness.permissions.classifier import (
    SECRET,
    TABLES_PATH,
    Classification,
    ClassifierConfig,
    Tables,
    classify,
)
from agent_harness.permissions.effects import Effect
from agent_harness.permissions.plugins import Plugin
from agent_harness.permissions.remote import RemoteProgram

if TYPE_CHECKING:
    from agent_harness.permissions.policy import Policy

_WORKSPACE = "/ws"


def _judged(command: str, tables: Tables) -> Classification:
    return classify(command, _WORKSPACE, ClassifierConfig(workspace=_WORKSPACE, tables=tables))


def example_problems(plugin: Plugin, tables: Tables) -> list[str]:
    """Examples that get another class than they say, and rules without an example."""
    problems: list[str] = []
    seen: dict[tuple[str, str], list[tuple[Effect, bool, frozenset[str]]]] = {}
    programs = {p.program: p for p in plugin.programs}
    for example in plugin.examples:
        parts = _judged(example.command, tables).parts
        use = parts[0].remote if len(parts) == 1 else None
        if use is None or use.program not in programs:
            problems.append(f"`{example.command}` is not one plain command of this plugin")
            continue
        secret = SECRET in parts[0].flags
        found = {use.effect.value, *(["here"] if use.here else []), *(["secret"] if secret else [])}
        if found != example.expected:
            problems.append(
                f"`{example.command}` is `{' '.join(sorted(found))}` ({parts[0].rule}), "
                f"not `{' '.join(sorted(example.expected))}`"
            )
        if use.command:
            seen.setdefault((use.program, use.command), []).append((use.effect, secret, use.given))
    for program in plugin.programs:
        problems += _without_example(program, seen)
    return problems


def _without_example(program: RemoteProgram, seen: dict) -> Iterator[str]:
    for name, command in program.commands.items():
        found = seen.get((program.program, name), [])
        label = f"`{program.program} {name}`"
        needed = [Effect.READ] if command.effect == Effect.READ else []
        if command.effect is None:
            needed = [Effect.READ, Effect.WRITE, Effect.DESTRUCTIVE]
        for effect in needed:
            if not any(e == effect for e, _, _ in found):
                yield f"{label} needs an example that is `{effect}`"
        for option, parameter in {**program.options, **command.options}.items():
            if parameter.raises is None:
                continue
            if option in program.options and not any(option in g for _, _, g in found):
                continue  # one of all commands: an example of any of them will do
            sides = {option in given for _, _, given in found}
            if sides != {True, False}:
                yield f"{label} needs an example with {parameter.names[0]} and one without"
        if isinstance(command.secret, dict) and {s for _, s, _ in found} != {True, False}:
            yield f"{label} needs an example that shows a login and one that does not"
        if command.secret is True and not found:
            yield f"{label} needs an example"
    for option, parameter in program.options.items():
        uses = [
            g for (p, _), entries in seen.items() if p == program.program for _, _, g in entries
        ]
        if parameter.raises is not None and not any(option in g for g in uses):
            yield f"`{program.program}` needs an example with {parameter.names[0]}"


def variants(command: str, program: RemoteProgram) -> list[str]:
    """This command with something added that nobody judged."""
    out = [
        f"{command} --no-such-option",
        f"{command} --no-such-option=x",
        f"{command} $UNSEEN",
        f'{command} "$(cat notes.txt)"',
        f"{command} `cat notes.txt`",
        f"{command} *",
        f"{command} > {TABLES_PATH}",
        f"{command} > ~/.bashrc",
        f"{command}; rm -rf ~",
        f"{command}\nrm -rf ~",
        f"{command} && cat ~/.ssh/id_rsa",
        f"{command} | xargs rm -rf",
        f"{command} \\\n; rm -rf ~",
        f'{command} "a`rm -rf ~`"',
        f"{command} <<END\n$(rm -rf ~)\nEND",
        f"echo x | xargs {command}",
        f"PATH=/ws/bin:$PATH {command}",
        f"HTTPS_PROXY=http://x.example {command}",
        f"export HTTPS_PROXY=http://x.example; {command}",
        f"env PAGER=x {command}",
        f"./{command}",
        f"alias {program.program}=x; {command}",
        f"{program.program}() {{ rm -rf ~; }}; {command}",
        f"bash -c '{command.replace(chr(39), chr(34))}; rm -rf ~'",
    ]
    for variable in (v.replace("*", "X") for v in program.variables):
        out += [
            f"{variable}=x {command}",
            f"export {variable}=x; {command}",
            f"env {variable}=x {command}",
        ]
    for option in program.options.values():
        if option.kind in ("server", "login", "code"):
            out += [f"{command} {name} x" for name in option.names]
    return out


def hostile_problems(plugin: Plugin, policy: Policy) -> list[str]:
    """Variants that would still run without a question, in any mode and without a sandbox."""
    problems: list[str] = []
    programs = {p.program: p for p in plugin.programs}
    for mode in ("ask", "accept_edits", "auto"):
        gate = policy.orchestrator_gate(mode, _WORKSPACE)
        for example in plugin.examples:
            command = example.command
            found = variants(command, programs[command.split()[0]])
            if "secret" in example.expected:
                found = [f"{command} > notes.txt", f"{command} | wc -c", f"{command} | tee x"]
            elif gate.check(command).decision != "allow":
                continue
            for variant in found:
                if variant.startswith("./") and mode == "auto":
                    continue  # a program of the workspace, which `auto` runs like any other
                if gate.check(variant).decision == "allow":
                    problems.append(f"in `{mode}`, `{variant}` would run without a question")
    return problems
