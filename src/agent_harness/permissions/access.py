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

from agent_harness.permissions.classifier import LOCAL_CURL, Classification, Effect, Part

NETWORK = "network"
# The credential files of the workspace, not those in the home directory.
CREDENTIALS = "credentials"
OUTSIDE = "outside"
ACCESS = (NETWORK, CREDENTIALS, OUTSIDE)

_ASSIGNMENT = re.compile(r"(?:^|[\s;&|({\"'])[A-Za-z_]\w*\+?=")
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
# What the shell would still change in a word that is not quoted.
_EXPANDS = re.compile(r"[*?\[{~\\]")
_REPO = re.compile(r"[\w.-]+/[\w.-]+")
_JQ_ENV = re.compile(r"\benv\b|\$ENV")
_KINDS = ("flag", "text", "repo", "path", "jq")
_NEW_FILE = re.compile(r"\d*&?>(?!>)")


@dataclass(frozen=True)
class OwnLogin:
    """One entry of `own_login`: the arguments with which a command may use its login."""

    effect: Effect
    options: dict[str, str] = field(default_factory=dict)
    words: str | None = None

    @classmethod
    def from_dict(cls, name: str, data: dict[str, Any]) -> OwnLogin:
        extra = set(data) - {"effect", "options", "words"}
        if extra:
            raise ValueError(f"own_login: {name}: unknown keys {sorted(extra)}")
        options = dict(data.get("options") or {})
        wrong = sorted(o for o, kind in options.items() if kind not in _KINDS)
        if wrong:
            raise ValueError(f"own_login: {name}: options {wrong} are none of {_KINDS}")
        effect = Effect(data.get("effect"))
        if effect not in (Effect.READ, Effect.WRITE):
            raise ValueError(f"own_login: {name}: effect must be read or write")
        return cls(effect, options, data.get("words"))

    def paths(self, words: list[str]) -> list[str] | None:
        """What the command may write to, or None if an argument is not one of the listed."""
        out = []
        rest = iter(words)
        for word in rest:
            if not word.startswith("-"):
                if not self.words or not re.fullmatch(self.words, word) or ".." in word.split("/"):
                    return None
                continue
            name, joined, value = word.partition("=")
            kind = self.options.get(name)
            if kind is None or (kind == "flag" and joined):
                return None
            if kind == "flag":
                continue
            if not joined:
                value = next(rest, "")
            if not value or value.startswith("-"):
                return None
            if kind == "repo" and not _REPO.fullmatch(value):
                return None
            if kind == "jq" and _JQ_ENV.search(value):
                return None
            if kind == "path":
                out.append(value)
        return out


@dataclass(frozen=True)
class AccessRules:
    network: tuple[str, ...] = ()
    installers: dict[str, frozenset[str]] = field(default_factory=dict)
    repeatable: tuple[str, ...] = ()
    own_login: dict[str, OwnLogin] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AccessRules:
        extra = set(data) - {"network", "installers", "repeatable", "own_login"}
        if extra:
            raise ValueError(f"access: unknown keys {sorted(extra)}")
        return cls(
            network=tuple(data.get("network") or ()),
            installers={k: frozenset(v or ()) for k, v in (data.get("installers") or {}).items()},
            repeatable=tuple(data.get("repeatable") or ()),
            own_login={
                k: OwnLogin.from_dict(k, v) for k, v in (data.get("own_login") or {}).items()
            },
        )

    def login_use(self, part: Part) -> tuple[Effect, list[str]] | None:
        """The class of a command that may use its tool's login, and what it writes to; None for
        any other command. Like for an installer, the text itself is compared."""
        if _EXPANDS.search(_QUOTED.sub("", part.text)):
            return None
        try:
            words = shlex.split(part.text)
        except ValueError:
            return None
        for name, entry in self.own_login.items():
            start = name.split()
            if words[: len(start)] == start:
                paths = entry.paths(words[len(start) :])
                return None if paths is None else (entry.effect, paths)
        return None

    def is_installer(self, part: Part) -> bool:
        """The text itself is compared, so an assignment or a wrapper in front, an argument
        that is not literal and an option that is not listed all make it an ordinary command."""
        try:
            words = shlex.split(part.text)
        except ValueError:
            return False
        return any(
            words[: len(name.split())] == name.split()
            and all(word in options for word in words[len(name.split()) :])
            for name, options in self.installers.items()
        )

    def uses_network(self, part: Part) -> bool:
        key = part.key or ""
        if key == LOCAL_CURL:
            return False
        return not self.is_installer(part) and any(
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
    """Whether the line may set a variable (an index address, say) for the commands in it."""
    return bool(_ASSIGNMENT.search(result.command))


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
