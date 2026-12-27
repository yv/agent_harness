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

from agent_harness.permissions.classifier import Classification, Part
from agent_harness.permissions.curl import LOCAL_CURL
from agent_harness.permissions.effects import Effect
from agent_harness.permissions.remote import shell_expands

NETWORK = "network"
# The credential files of the workspace, not those in the home directory.
CREDENTIALS = "credentials"
OUTSIDE = "outside"
# Package registries and hosts for downloads, through the gateway. The agent cannot ask for it.
REGISTRIES = "registries"
ACCESS = (NETWORK, CREDENTIALS, OUTSIDE)

_NEW_FILE = re.compile(r"\d*&?>(?!>)")


@dataclass(frozen=True)
class AccessRules:
    network: tuple[str, ...] = ()
    installers: dict[str, frozenset[str]] = field(default_factory=dict)
    repeatable: tuple[str, ...] = ()
    tried: tuple[str, ...] = ()
    # Builds that get the registries if a package is missing, without a question or with one.
    given: tuple[str, ...] = ()
    asked: tuple[str, ...] = ()
    # What the gateway lets through: hosts of registries, hosts that only serve downloads, and
    # patterns for the paths to which a POST only asks something.
    registries: tuple[str, ...] = ()
    downloads: tuple[str, ...] = ()
    posts: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> AccessRules:
        extra = set(data) - {"network", "installers", "repeatable", "tried", "packages", "gateway"}
        if extra:
            raise ValueError(f"access: unknown keys {sorted(extra)}")
        packages = data.get("packages") or {}
        if extra := set(packages) - {"given", "asked"}:
            raise ValueError(f"access.packages: unknown keys {sorted(extra)}")
        gateway = data.get("gateway") or {}
        if extra := set(gateway) - {"registries", "downloads", "posts", "repositories"}:
            raise ValueError(f"access.gateway: unknown keys {sorted(extra)}")
        hosts = [*(gateway.get("registries") or ()), *(gateway.get("downloads") or ())]
        for host in hosts:
            # A name that stands for many would include some that anybody can rent.
            if not isinstance(host, str) or not re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", host):
                raise ValueError(f"access.gateway: {host!r} is not the exact name of a host")
        if extra := set(gateway.get("repositories") or ()) - set(hosts):
            raise ValueError(f"access.gateway.repositories: {sorted(extra)} are in no other list")
        return cls(
            network=tuple(data.get("network") or ()),
            installers={k: frozenset(v or ()) for k, v in (data.get("installers") or {}).items()},
            repeatable=tuple(data.get("repeatable") or ()),
            tried=tuple(data.get("tried") or ()),
            given=tuple(packages.get("given") or ()),
            asked=tuple(packages.get("asked") or ()),
            registries=tuple(gateway.get("registries") or ()),
            downloads=tuple(gateway.get("downloads") or ()),
            posts=tuple(gateway.get("posts") or ()),
        )

    def is_installer(self, part: Part) -> bool:
        """The text itself is compared, so an assignment or a wrapper in front, an argument
        that is not literal and an option that is not listed all make it an ordinary command.
        Only `timeout` may stand in front: it runs the rest as it is.
        A lookup (`npm view`) was compared by the classifier, which knows the value of `$p`."""
        if part.lookup:
            return True
        try:
            words = without_timeout(shlex.split(part.text))
        except ValueError:
            return False
        return any(
            words[: len(name.split())] == name.split()
            and all(word in options for word in words[len(name.split()) :])
            for name, options in self.installers.items()
        )

    def uses_network(self, part: Part) -> bool:
        if part.remote is not None:
            return True
        if part.installs:
            return False  # it gets the registries in the sandbox, once the user agrees
        key = part.key or ""
        if key == LOCAL_CURL:
            return False
        return not self.is_installer(part) and any(
            key == name or key.startswith(name + " ") for name in self.network
        )

    def often_reads(self, part: Part) -> bool:
        """Whether a program that may write is still worth a read-only attempt before the user is
        asked. The attempt notices a write, so a wrong guess costs a moment."""
        return part.key in self.tried and "runner" in part.rule

    def asks_registries(self, parts: Iterable[Part]) -> bool:
        """Whether what the code lacks, if it lacks the network, is most likely a package. The way
        to the registries is then the next thing to ask for, and not the whole network."""
        parts = tuple(parts)
        names = (*self.given, *self.asked)
        return bool(parts) and all(_is_gradle(p) or p.key in names for p in parts)

    def is_given_registries(self, result: Classification) -> bool:
        """Whether the code in the line gets the registries without a question if a package is
        missing. As for an installer, nothing else in the line may run code or set a variable."""
        code = [p for p in result.parts if runs_code(p)]
        builds = [p for p in code if p.key in self.given]
        others = [p for p in code if p.key not in self.given]
        alone = all(p.script and p.effect == Effect.READ for p in others)
        return bool(builds) and alone and not result.assigns_new

    def is_repeatable(self, result: Classification) -> bool:
        """Whether the whole line can run a second time after it failed the first time."""
        return all(
            p.effect == Effect.READ
            or p.untainted == Effect.READ
            or is_assignment(p)
            or _NEW_FILE.match(p.text)
            or self.repeats(p)
            for p in result.parts
        )

    def repeats(self, part: Part) -> bool:
        if _is_gradle(part):
            return True  # only with tasks from the list, in any combination
        key = (part.key or "").removeprefix("uv run ")
        return any(fnmatch.fnmatchcase(key, pattern) for pattern in self.repeatable)


def _is_gradle(part: Part) -> bool:
    return "runner: gradle" in part.rule


def is_assignment(part: Part) -> bool:
    """`PATH=...` and the like."""
    return (part.key or "").endswith("=")


def without_timeout(words: list[str]) -> list[str]:
    """The command behind `timeout 60` or `timeout -k 5 60`. Other options stay, and with them the
    whole, which is then no command of the program behind it."""
    rest = words[1:] if words[:1] == ["timeout"] else []
    if len(rest) > 2 and rest[0] in ("-k", "-s") and re.fullmatch(r"\w+", rest[1]):
        rest = rest[2:]
    if len(rest) > 1 and re.fullmatch(r"\d+(\.\d+)?[smhd]?", rest[0]):
        return rest[1:]
    return words


def calls_directly(part: Part) -> bool:
    """Whether the part is a command of a service's program and nothing around it: no wrapper but
    `timeout`, no path in front of the name, nothing that the shell would still change."""
    if part.remote is None or shell_expands(part.text):
        return False
    try:
        return without_timeout(shlex.split(part.text))[:1] == [part.remote.program]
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


def local_ports(result: Classification) -> frozenset[int]:
    """The ports of this machine to which the `curl` of a line connects. None if the line runs code,
    except for accepted scripts: it may start the server itself, and mean that one."""
    if any(runs_code(p) and not p.script for p in result.parts):
        return frozenset()
    return frozenset(port for p in result.parts for port in p.ports)


# With these the author of the line has thought of it.
_KEEPS_EXIT_CODE = re.compile(r"\bpipefail\b|\bPIPESTATUS\b")


def hidden_exits(result: Classification) -> tuple[str, ...]:
    """The commands of a line whose failure a pipe hides: `npm test` in `npm test | tail`. Only
    those that run code, and no accepted script, which can only fail with a message."""
    if _KEEPS_EXIT_CODE.search(result.command):
        return ()
    found = (
        p.text
        for p in result.parts
        if p.piped and runs_code(p) and not p.script and p.untainted != Effect.READ
    )
    return tuple(dict.fromkeys(found))


def only_scripts(result: Classification) -> bool:
    """Whether the code in the line is all scripts whose text was accepted. They can do without
    what other programs may need, such as making code from strings."""
    code = [p for p in result.parts if runs_code(p)]
    return bool(code) and all(p.script for p in code)


def keys_of(parts: Iterable[Part]) -> tuple[str, ...]:
    """The names by which access is remembered; empty if a part has none."""
    keys = ["" if p.once else p.key or "" for p in parts]
    return tuple(dict.fromkeys(keys)) if all(keys) else ()


def describe_access(access: Iterable[str]) -> str:
    """For a sentence: `the network and the workspace's credential files`."""
    names = {
        NETWORK: "the network",
        REGISTRIES: "the package registries, with your logins for them",
        CREDENTIALS: "the workspace's credential files",
        OUTSIDE: "to run outside the sandbox",
    }
    return " and ".join(names[a] for a in (*ACCESS, REGISTRIES) if a in set(access))


def consequences(access: frozenset[str]) -> str:
    """What the user should know before allowing exactly this."""
    if OUTSIDE in access:
        return "There the command can read and change everything that you can."
    if {NETWORK, CREDENTIALS} <= access:
        return "With both, the code it runs could send the credentials anywhere."
    if {REGISTRIES, CREDENTIALS} <= access:
        return (
            "With both, the code it runs could put the credentials into a request to a package "
            "registry or download host."
        )
    if REGISTRIES in access:
        return (
            "The code it runs could load what you may load there, but not publish. It cannot see "
            "the logins, read the credential files or write outside the workspace."
        )
    if CREDENTIALS in access:
        return (
            "It can reach servers on this machine but no others. What it prints goes to the "
            "model provider."
        )
    return "The command still cannot read the credential files or write outside the workspace."
