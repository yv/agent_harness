"""What a command gets beyond the sandbox: the network, the credential files, or no sandbox.

The class of a command says whether it may run. This says with what, for a command that runs
code nobody was asked about. The rules only choose the starting point: the sandbox enforces
it, so a command they judge wrongly fails and leaks nothing. Design:
proposals/shell_permissions_concept.md, phase 7.
"""

from __future__ import annotations

import fnmatch
import re
import shlex
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from agent_harness.permissions.classifier import LOCAL_CURL, Classification, Part
from agent_harness.permissions.effects import Effect
from agent_harness.permissions.remote import shell_expands

NETWORK = "network"
# The credential files of the workspace, not those in the home directory.
CREDENTIALS = "credentials"
OUTSIDE = "outside"
ACCESS = (NETWORK, CREDENTIALS, OUTSIDE)

_ASSIGNMENT = re.compile(r"(?:^|[\s;&|({\"'])[A-Za-z_]\w*\+?=")
_PATH = re.compile(r"(?<![\w-])PATH=")
_NEW_FILE = re.compile(r"\d*&?>(?!>)")


@dataclass(frozen=True)
class Lookup:
    """A command that only asks a package index something."""

    options: frozenset[str] = frozenset()
    arguments: re.Pattern[str] | None = None

    @classmethod
    def from_dict(cls, name: str, data: dict[str, Any]) -> Lookup:
        extra = set(data) - {"options", "arguments"}
        if extra:
            raise ValueError(f"access: lookups: {name}: unknown keys {sorted(extra)}")
        pattern = data.get("arguments")
        return cls(frozenset(data.get("options") or ()), re.compile(pattern) if pattern else None)

    def accepts(self, word: str) -> bool:
        return word in self.options or bool(self.arguments and self.arguments.fullmatch(word))


@dataclass(frozen=True)
class AccessRules:
    network: tuple[str, ...] = ()
    installers: dict[str, frozenset[str]] = field(default_factory=dict)
    lookups: dict[str, Lookup] = field(default_factory=dict)
    repeatable: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AccessRules:
        extra = set(data) - {"network", "installers", "lookups", "repeatable"}
        if extra:
            raise ValueError(f"access: unknown keys {sorted(extra)}")
        return cls(
            network=tuple(data.get("network") or ()),
            installers={k: frozenset(v or ()) for k, v in (data.get("installers") or {}).items()},
            lookups={
                k: Lookup.from_dict(k, v or {}) for k, v in (data.get("lookups") or {}).items()
            },
            repeatable=tuple(data.get("repeatable") or ()),
        )

    def gets_network(self, part: Part) -> bool:
        """Whether the part is a listed installer or lookup, which has the network without a
        question. The text itself is compared, so an assignment or a wrapper in front, an argument
        that is not literal and an option that is not listed all make it an ordinary command."""
        try:
            words = shlex.split(part.text)
        except ValueError:
            return False
        accepted = {name: options.__contains__ for name, options in self.installers.items()}
        accepted |= {name: lookup.accepts for name, lookup in self.lookups.items()}
        return any(
            words[: len(name.split())] == name.split()
            and all(map(accepts, words[len(name.split()) :]))
            for name, accepts in accepted.items()
        )

    def uses_network(self, part: Part) -> bool:
        if part.remote is not None:
            return True
        key = part.key or ""
        if key == LOCAL_CURL:
            return False
        return not self.gets_network(part) and any(
            key == name or key.startswith(name + " ") for name in self.network
        )

    def is_repeatable(self, result: Classification) -> bool:
        """Whether the whole line can run a second time after it failed the first time."""
        return all(
            p.effect == Effect.READ
            or p.untainted == Effect.READ
            or is_assignment(p)
            or _NEW_FILE.match(p.text)
            or self._repeats(p)
            for p in result.parts
        )

    def _repeats(self, part: Part) -> bool:
        key = (part.key or "").removeprefix("uv run ")
        return any(fnmatch.fnmatchcase(key, pattern) for pattern in self.repeatable)


def is_assignment(part: Part) -> bool:
    """`PATH=...` and the like."""
    return (part.key or "").endswith("=")


def calls_directly(part: Part) -> bool:
    """Whether the part is a command of a service's program and nothing around it: no wrapper, no
    path in front of the name, nothing that the shell would still change."""
    if part.remote is None or shell_expands(part.text):
        return False
    try:
        return shlex.split(part.text)[:1] == [part.remote.program]
    except ValueError:
        return False


def runs_code(part: Part) -> bool:
    """Whether what the part does depends on more than its text: a runner, or a command that
    is not classified. `git commit` and `mkdir` do what they say. A script counts even if its
    text was accepted, so that the sandbox holds it."""
    if is_assignment(part):
        return False  # it makes the parts after it unclear, and they count themselves
    if part.script:
        return True
    if part.effect == Effect.WRITE:
        return "runner" in part.rule or part.rule.startswith("uv run")
    return part.effect.rank >= Effect.UNKNOWN.rank


def only_scripts(result: Classification) -> bool:
    """Whether the code in the line is all scripts whose text was accepted. They can do without
    what other programs may need, such as making code from strings."""
    code = [p for p in result.parts if runs_code(p)]
    return bool(code) and all(p.script for p in code)


def sets_variables(result: Classification) -> bool:
    """Whether the line may set a variable (an index address, say) for the commands in it.

    Not what `echo` prints (`echo "exit=$?"`), nor a `PATH` that only has directories that were in
    it already: the classifier leaves no part for one."""
    text = result.command
    for part in result.parts:
        if part.key == "echo" and part.effect == Effect.READ:
            text = text.replace(part.text, " ")
    if not any(part.key == "PATH=" for part in result.parts):
        text = _PATH.sub(" ", text)
    return bool(_ASSIGNMENT.search(text))


def keys_of(parts: Iterable[Part]) -> tuple[str, ...]:
    """The names by which access is remembered; empty if a part has none."""
    keys = ["" if p.once else p.key or "" for p in parts]
    return tuple(dict.fromkeys(keys)) if all(keys) else ()


def describe_access(access: Iterable[str]) -> str:
    """For a sentence: `the network and the workspace's credential files`."""
    names = {
        NETWORK: "the network",
        CREDENTIALS: "the workspace's credential files",
        OUTSIDE: "to run outside the sandbox",
    }
    return " and ".join(names[a] for a in ACCESS if a in set(access))


def consequences(access: frozenset[str]) -> str:
    """What the user should know before allowing exactly this."""
    if OUTSIDE in access:
        return "There the command can read and change everything that you can."
    if {NETWORK, CREDENTIALS} <= access:
        return "With both, the code it runs could send the credentials anywhere."
    if CREDENTIALS in access:
        return (
            "It can reach servers on this machine but no others. What it prints goes to the "
            "model provider."
        )
    return "The command still cannot read the credential files or write outside the workspace."
