"""Whether a `psql` command only talks to a database server that a container session reaches.

`psql` can also run programs and write files here (`\\!`, `\\o`, `\\copy`, `-f`, `-o`). Every option
is on a list, and a command that starts with a backslash has to be one that only describes something.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Protocol
from urllib.parse import urlsplit


class Word(Protocol):
    """An argument (`classifier.Arg`)."""

    text: str
    value: str | None
    glob: bool
    quoted: bool


_LOCAL = frozenset({"localhost", "127.0.0.1", "::1"})
_FLAGS = "tAxqXlwbeEa1"
_LONG_FLAGS = frozenset(
    {"--tuples-only", "--no-align", "--expanded", "--quiet", "--no-psqlrc", "--list", "--csv"}
    | {"--no-password", "--echo-errors", "--echo-queries", "--single-transaction", "--html"}
)
_VALUES = {
    "h": "--host",
    "p": "--port",
    "U": "--username",
    "d": "--dbname",
    "c": "--command",
    "v": "--set",
    "P": "--pset",
    "F": "--field-separator",
    "R": "--record-separator",
}
_LONG_VALUES = frozenset({*_VALUES.values(), "--variable"})
# The address in a variable of the container's own environment. The network decides where it leads.
_ADDRESS = re.compile(r'"\$(?:\w*(?:URL|URI|DSN)|\{\w*(?:URL|URI|DSN)\})"')
# No backquotes, which run a program, and no second backslash, which starts another command.
_DESCRIBES = re.compile(r"\\(?:d[a-zA-Z]*|l|z|sf|sv|conninfo|encoding)[+S]*(?:\s[^`\\]*)?")


def only_connects(
    args: Sequence[Word], services: frozenset[str], script: str | None = None
) -> bool:
    """`script` is a here-document on its standard input."""
    allowed = services | _LOCAL
    rest = list(args)
    names = 0
    acts = False
    while rest:
        arg = rest.pop(0)
        if arg.glob:
            return False
        if arg.value is None:
            if names or not _ADDRESS.fullmatch(arg.text):
                return False
            names += 1
            continue
        shown = arg.value
        if not shown.startswith("-"):
            names += 1
            if names > 2 or (names == 1 and not _is_database(shown, allowed)):
                return False
            continue
        if shown.startswith("--"):
            option, equals, value = shown.partition("=")
            if option in _LONG_FLAGS and not equals:
                acts |= option == "--list"
                continue
            given = value if equals else None
        else:
            letters = shown[1:].lstrip(_FLAGS)
            flags = shown[1 : len(shown) - len(letters)]
            acts |= "l" in flags
            if not letters:
                if not flags:
                    return False
                continue
            option, given = _VALUES.get(letters[0], ""), letters[1:] or None
        if option not in _LONG_VALUES:
            return False
        if given is None:
            word = rest.pop(0) if rest else None
            if word is None or word.glob:
                return False
            given = word.value
            if given is None:
                # A query may contain a variable, as long as it shows that it is a query.
                query = option == "--command" and word.quoted
                if option == "--dbname" and _ADDRESS.fullmatch(word.text):
                    names += 1
                    continue
                if not query or not re.match(r'"\s*[A-Za-z(]', word.text):
                    return False
                acts = True
                continue
        if option == "--host" and given.lower() not in allowed:
            return False
        if option == "--dbname":
            names += 1
            if not _is_database(given, allowed):
                return False
        if option == "--command":
            command = given.strip()
            if command.startswith("\\") and not _DESCRIBES.fullmatch(command):
                return False
            acts = True
    if acts:
        return True
    # Otherwise it reads its commands, where a backslash can stand anywhere.
    return script is not None and "\\" not in script


def _is_database(text: str, allowed: frozenset[str]) -> bool:
    """A name, or an address whose server is one of `allowed`."""
    if re.match(r"postgres(?:ql)?://", text):
        try:
            address = urlsplit(text)
            host = address.hostname
        except ValueError:
            return False
        # `?host=` names another server, and a comma several of them.
        return (host is None or host in allowed) and "host" not in address.query
    return re.fullmatch(r"[\w.-]+", text) is not None
