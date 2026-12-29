"""What an ad-hoc script does, from its text: the parts that Python and JavaScript share.

A script is accepted if everything in it is on the lists of `scripts.yaml`. The analysis then
knows every file it opens and every SQL text it runs. It is pure: what has to be looked up on
disk goes through a `Look`. Design: proposals/script_analysis_concept.md.
"""

from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any, Protocol

import yaml

SCRIPTS_PATH = Path(__file__).with_name("scripts.yaml")

# The most values that one expression is followed to.
MAX_VALUES = 100


@dataclass(frozen=True)
class Text:
    """A string the script makes, as far as its text shows: None stands for an unknown piece."""

    pieces: tuple[str | None, ...]
    # File names from `glob`: the string is a pattern. `hidden` if `*` also matches `.env`.
    glob: bool = False
    hidden: bool = False

    @property
    def value(self) -> str | None:
        if None in self.pieces:
            return None
        return "".join(p for p in self.pieces if p is not None)

    @property
    def ending(self) -> str | None:
        """An extension that the string is known to end with, if its start is not known."""
        last = self.pieces[-1] if self.pieces else None
        if last is None or not re.search(r"\.\w+$", last):
            return None
        return last

    def __add__(self, other: Text) -> Text:
        return Text(
            (*self.pieces, *other.pieces), self.glob or other.glob, self.hidden or other.hidden
        )

    def below(self, other: Text) -> Text:
        """`self / other`."""
        mine, theirs = self.value, other.value
        if mine is None or theirs is None:
            return self + known("/") + other
        joined = posixpath.join(mine, theirs)
        return Text((joined,), self.glob or other.glob, self.hidden or other.hidden)


UNKNOWN = Text((None,))


def known(value: str) -> Text:
    return Text((value,))


@dataclass(frozen=True)
class Reason:
    line: int
    text: str
    # About a member of a value, which says nothing if the value comes from project code.
    member: bool = False
    # It is about a library, or a value from one, and shows no use of files or programs.
    library: bool = False

    def __str__(self) -> str:
        return f"line {self.line}: {self.text}"


@dataclass(frozen=True)
class Deletion:
    """A call that deletes a file or empties it."""

    line: int
    function: str
    path: Text


@dataclass(frozen=True)
class Command:
    """A command that the script runs, as a line for the shell."""

    line: int
    text: str


@dataclass(frozen=True)
class Script:
    # Why the script is not accepted; empty if it is.
    reasons: tuple[Reason, ...] = ()
    reads: tuple[Text, ...] = ()
    writes: tuple[Text, ...] = ()
    databases: tuple[Text, ...] = ()
    queries: tuple[Text, ...] = ()
    # It imports code of the project, which can do anything; `imports` are the files, where the
    # script names them.
    project: bool = False
    imports: tuple[Text, ...] = ()
    # Modules that are looked for in the script's directory first.
    modules: tuple[str, ...] = ()
    # What it is known to delete and to run, whether or not it is accepted. This can only make
    # the class stricter, so nothing depends on it being complete.
    deletions: tuple[Deletion, ...] = ()
    commands: tuple[Command, ...] = ()
    # Variables of the environment whose values it may show, with unknown ones left out;
    # `environment` if it may show all of them.
    variables: tuple[str, ...] = ()
    environment: bool = False
    # It changes its directory, so that a relative path can be anywhere.
    moves: bool = False
    # It uses a library that may talk to a server, and otherwise only does what is understood:
    # its own text writes no file and runs no program. The library itself is not looked at.
    client: bool = False


@dataclass(frozen=True)
class DatabaseRules:
    pragmas: frozenset[str] = frozenset()
    denied_functions: frozenset[str] = frozenset()
    sensitive_columns: tuple[str, ...] = ()
    not_sensitive: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScriptRules:
    python: dict[str, Any] = field(default_factory=dict)
    javascript: dict[str, Any] = field(default_factory=dict)
    databases: DatabaseRules = field(default_factory=DatabaseRules)

    @classmethod
    def from_dict(cls, data: dict[str, Any], sensitive: tuple[str, ...] = ()) -> ScriptRules:
        extra = set(data) - {"python", "javascript", "databases"}
        if extra:
            raise ValueError(f"scripts: unknown keys {sorted(extra)}")
        _check_names(data)
        python, js, databases = (data.get(k) or {} for k in ("python", "javascript", "databases"))
        return cls(
            python={
                "builtins": frozenset(python["builtins"]),
                "modules": {k: frozenset(v) for k, v in python["modules"].items()},
                "members": frozenset(python["members"]),
                "deletes": frozenset(python["deletes"]),
                "deleting_methods": frozenset(python["deleting_methods"]),
                "runs": frozenset(python["runs"]),
            },
            javascript={
                "globals": {k: v if v is True else frozenset(v) for k, v in js["globals"].items()},
                "constructors": frozenset(js["constructors"]),
                "modules": {k: frozenset(v) for k, v in js["modules"].items()},
                "process": frozenset(js["process"]),
                "methods": frozenset(js["methods"]),
                "hidden": frozenset(js["hidden"]),
                "deletes": frozenset(js["deletes"]),
                "deletes_if_recursive": frozenset(js["deletes_if_recursive"]),
                "runs": frozenset(js["runs"]),
            },
            databases=DatabaseRules(
                pragmas=frozenset(databases["pragmas"]),
                denied_functions=frozenset(databases["denied_functions"]),
                sensitive_columns=(*databases["sensitive_columns"], *sensitive),
                not_sensitive=tuple(databases["not_sensitive"]),
            ),
        )


def _check_names(data: Any) -> None:
    """YAML reads a bare `on` as true, which would silently drop the name."""
    if isinstance(data, dict):
        for key, value in data.items():
            _check_names([key])
            if value is not True:
                _check_names(value)
    elif isinstance(data, list):
        for name in data:
            if not isinstance(name, str):
                raise ValueError(f"scripts: {name!r} is not a name; put it in quotes")  # noqa: TRY004


@cache
def default_script_rules() -> ScriptRules:
    return ScriptRules.from_dict(yaml.safe_load(SCRIPTS_PATH.read_text(encoding="utf-8")))


@dataclass(frozen=True)
class QueryResult:
    # Why the statement is not known to be a plain read.
    problem: str = ""
    # Sensitive columns that it reads, as `table.column`.
    sensitive: tuple[str, ...] = ()


@dataclass(frozen=True)
class Push:
    """Where a `git push` goes. Addresses are without a password or token."""

    # The remote or the address that the line or the settings of the repository name.
    name: str | None = None
    address: str | None = None
    origin: str | None = None


class Look(Protocol):
    """What the analysis has to find out on disk."""

    def shadowed(self, directory: str, modules: tuple[str, ...]) -> str | None:
        """A file in `directory` that Python would load in place of one of its own modules."""

    def is_project_module(self, directory: str, name: str) -> bool:
        """Whether `import name` finds code of the project, for a script run in `directory`."""

    def is_module(self, directory: str, name: str) -> bool:
        """Whether `import name` finds code in `directory`, wherever that is."""

    def push_target(self, directory: str, name: str | None) -> Push:
        """Where `git push NAME` goes in `directory`, or `git push`."""

    def needs_writing(self, database: str) -> bool:
        """Whether a database can only be read by a program that may write next to it (WAL)."""

    def query(self, database: str, sql: Text, rules: DatabaseRules) -> QueryResult:
        """What a statement would do, without running it."""


def combine(parts: list[list[Text]]) -> list[Text] | None:
    """Every concatenation of one value from each part."""
    out = [Text(())]
    for values in parts:
        if len(out) * len(values) > MAX_VALUES:
            return None
        out = [a + b for a in out for b in values]
    return out


def shell_lines(line: int, commands: list[Text], directories: list[Text] | None) -> list[Command]:
    """Command lines as the classifier reads them, with `${x}` for what is not known.
    `directories` is where they run, None for the directory of the script."""
    out = []
    for command in commands:
        text = "".join("${x}" if p is None else p for p in command.pieces)
        for directory in [None] if directories is None else directories:
            prefix = "" if directory is None else f"cd {shell_word(directory)} && "
            out.append(Command(line, prefix + text))
    return out


def shell_word(text: Text) -> str:
    return "".join('"${x}"' if p is None else shlex.quote(p) for p in text.pieces if p != "")


def shell_words(words: list[list[Text]]) -> list[Text]:
    """The command lines that a list of arguments can be, from the values of each of them."""
    quoted = [[known(shell_word(v) or "''") for v in values] for values in words]
    joined = combine([part for word in quoted for part in (word, [known(" ")])][:-1])
    if joined is None:  # too many; those that vary are not known then
        words = [w if len(w) == 1 else [UNKNOWN] for w in words]
        joined = [known(" ".join(shell_word(w[0]) or "''" for w in words))]
    return joined


def analyse(
    code: str,
    language: str,
    argv: tuple[str | None, ...] = (),
    rules: ScriptRules | None = None,
    is_project: Callable[[str], bool] = lambda name: False,
) -> Script:
    """Analyse a script. `argv` are the arguments behind it, None for one that is not known."""
    # Imported here, since both use the definitions above.
    from agent_harness.permissions.script_javascript import analyse_javascript
    from agent_harness.permissions.script_python import analyse_python

    rules = rules or default_script_rules()
    if len(code) > 100_000:
        return Script((Reason(1, "the script is too long"),))
    if language == "python":
        return analyse_python(code, argv, rules, is_project)
    return analyse_javascript(code, argv, rules)
