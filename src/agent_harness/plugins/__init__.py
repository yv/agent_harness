"""What `plugin.py` of a plugin is written with: declarations of a program's commands.

    from agent_harness.plugins import Flag, Repo, Text, Tool, opt

    gh = Tool("gh", variables=["GH_*"])

    @gh.read
    def pr_view(pr: Text(r"\\d+"), comments: Flag = opt("-c"), repo: Repo = opt("-R")):
        '''What the agent is told when the command is refused.'''

The signature lists the arguments: without a default a word, with `opt()` an option (`--comments`,
and the names given to `opt`). The annotation says what kind an argument is, the decorator what
the command does at the service. The functions are never called and have no body.

`harness plugin build` runs the file once and keeps the data (`describe`). What the kinds mean is
in `agent_harness.permissions.remote`. Design: proposals/infrastructure_plugins_concept.md.
"""

from __future__ import annotations

import ast
import inspect
import re
import runpy
import textwrap
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

__all__ = [
    "Body",
    "Code",
    "CodeFlag",
    "Field",
    "Flag",
    "Jq",
    "Login",
    "Method",
    "PluginError",
    "RawField",
    "Repo",
    "Saves",
    "Sends",
    "Server",
    "Text",
    "Tool",
    "opt",
    "when",
]

EFFECTS = ("read", "write", "unknown", "destructive")


class PluginError(ValueError):
    """A declaration that means nothing, or not what it looks like."""


class Kind:
    """What an argument is. `Text(r"\\d+")` is a text of that form."""

    def __init__(self, name: str, pattern: str | None = None) -> None:
        self.name, self.pattern = name, pattern

    def __call__(self, pattern: str) -> Kind:
        re.compile(pattern)
        return Kind(self.name, pattern)

    def data(self) -> dict[str, Any]:
        return {"kind": self.name, **({"pattern": self.pattern} if self.pattern else {})}


Flag = Kind("flag")
Text = Kind("text")
Repo = Kind("repo")
Jq = Kind("jq")
# A place on this machine that is written to, and a file here that goes to the service.
Saves = Kind("path")
Sends = Kind("sends")
Server = Kind("server")
Login = Kind("login")
# A program that is started here: the value is one, or the option without a value starts one.
Code = Kind("code")
CodeFlag = Kind("code_flag")
# For `Tool.http`.
Method = Kind("method")
Field = Kind("field")
RawField = Kind("raw_field")
Body = Kind("body")


class Option:
    def __init__(self, names: tuple[str, ...], raises: str | None) -> None:
        self.names, self.raises = names, raises


def opt(*names: str, raises: str | None = None) -> Any:
    """An option, by its long name, that of the parameter, and by these. With `raises` the
    command has at least this effect if the option is given."""
    if raises is not None and raises not in EFFECTS:
        raise PluginError(f"raises={raises!r} is not one of {EFFECTS}")
    return Option(names, raises)


class When:
    """A condition on the arguments, as data: it can be combined with `&`, `|` and `~`."""

    def __init__(self, data: dict[str, Any]) -> None:
        self.data = data

    def __and__(self, other: When) -> When:
        return When({"all": [self.data, other.data]})

    def __or__(self, other: When) -> When:
        return When({"any": [self.data, other.data]})

    def __invert__(self) -> When:
        return When({"not": self.data})

    def __bool__(self) -> bool:
        raise PluginError("a condition is data: combine it with &, | and ~, not and, or, not, if")


def when(argument: str, matches: str | None = None) -> When:
    """True if the argument is given or, with a pattern, if one of its values matches it."""
    return When({"arg": argument, **({"matches": matches} if matches is not None else {})})


# The tools of the file that `describe` is running.
_TOOLS: list[Tool] = []


class Tool:
    """One program. `variables` are those of the environment that change what it does."""

    def __init__(
        self, program: str, *, variables: Iterable[str] = (), tested_with: Iterable[str] = ()
    ) -> None:
        self.program = program
        self.variables, self.tested_with = list(variables), list(tested_with)
        self.common: dict[str, Any] = {}
        self.commands: dict[str, dict[str, Any]] = {}
        self.login_files: list[str] = []
        self.login_places: list[str] = []
        _TOOLS.append(self)

    def options(self, function: Callable) -> Callable:
        """Options that every command takes, before or after its name."""
        options, words, rest = _signature(function)
        if words or rest:
            raise PluginError(f"{self.program}: only options can belong to all commands")
        self.common.update(options)
        return function

    def logins(self, *, files: Iterable[str] = (), places: Iterable[str] = ()) -> None:
        """Where the logins are: `files` that hold one, which are not shown without a question,
        and `places` (files or directories) that the sandbox closes as a whole."""
        self.login_files += files
        self.login_places += places

    def command(
        self,
        name: str,
        effect: str,
        *,
        options: dict[str, Any] | None = None,
        words: Iterable[dict[str, Any]] = (),
        rest: dict[str, Any] | None = None,
        secret: bool | When = False,
        writes_here: bool = False,
        graphql: str | None = None,
        hint: str = "",
    ) -> None:
        """One command as data, for plugins that make theirs in a loop."""
        if name in self.commands:
            raise PluginError(f"{self.program} {name}: declared twice")
        entry: dict[str, Any] = {"effect": effect}
        for key, value in (
            ("options", options),
            ("words", list(words)),
            ("rest", rest),
            ("secret", secret.data if isinstance(secret, When) else secret),
            ("writes_here", writes_here),
            ("graphql", graphql),
            ("hint", hint),
        ):
            if value:
                entry[key] = value
        self.commands[name] = entry

    def _declare(self, effect: str, function: Callable | None, **settings: Any) -> Any:
        def declare(function: Callable) -> Callable:
            options, words, rest = _signature(function)
            names = settings.pop("name", None) or function.__name__.strip("_").replace("_", " ")
            for name in [names] if isinstance(names, str) else names:
                self.command(
                    name,
                    effect,
                    options=options,
                    words=words,
                    rest=rest,
                    hint=" ".join((inspect.getdoc(function) or "").split()),
                    **settings,
                )
            return function

        return declare if function is None else declare(function)

    def read(self, function: Callable | None = None, **settings: Any) -> Any:
        """It only shows something. `name` gives another name than that of the function, or
        several; `secret` says when it shows a login; with `writes_here` it fills files on this
        machine, below a `Saves` argument or in its own cache."""
        return self._declare("read", function, **settings)

    def write(self, function: Callable | None = None, **settings: Any) -> Any:
        """It changes something that can be changed back."""
        return self._declare("write", function, **settings)

    def destructive(self, function: Callable | None = None, **settings: Any) -> Any:
        """It loses data, or takes away something that others use."""
        return self._declare("destructive", function, **settings)

    def unknown(self, function: Callable | None = None, **settings: Any) -> Any:
        """Nobody has judged it yet. It is asked for, but "always allow" can remember it."""
        return self._declare("unknown", function, **settings)

    def http(self, function: Callable | None = None, **settings: Any) -> Any:
        """The effect follows from the request (`Method`, `Field`, `RawField`, `Body`); the first
        word is the address. `graphql` names the address that takes queries."""
        return self._declare("http", function, **settings)

    def data(self) -> dict[str, Any]:
        return {
            "program": self.program,
            **({"tested_with": self.tested_with} if self.tested_with else {}),
            **({"variables": self.variables} if self.variables else {}),
            **({"options": self.common} if self.common else {}),
            "commands": self.commands,
        }


def _signature(function: Callable) -> tuple[dict[str, Any], list[Any], dict[str, Any] | None]:
    """The options, the words, and what any number of further words are."""
    _check_body(function)
    options: dict[str, Any] = {}
    words: list[dict[str, Any]] = []
    rest = None
    for name, parameter in inspect.signature(function, eval_str=True).parameters.items():
        where = f"{function.__name__}: {name}"
        kind = parameter.annotation
        if not isinstance(kind, Kind):
            raise PluginError(f"{where} needs a kind, such as `Text`")
        if isinstance(parameter.default, Option):
            option = parameter.default
            long = "--" + name.strip("_").replace("_", "-")
            options[name] = {
                "names": list(dict.fromkeys([long, *option.names])),
                **kind.data(),
                **({"raises": option.raises} if option.raises else {}),
            }
        elif parameter.default is not inspect.Parameter.empty:
            raise PluginError(f"{where}: the default is `opt()` or nothing")
        elif parameter.kind == inspect.Parameter.VAR_POSITIONAL:
            rest = {"name": name, **kind.data()}
        elif parameter.kind == inspect.Parameter.VAR_KEYWORD:
            raise PluginError(f"{where}: options are listed one by one")
        else:
            words.append({"name": name, **kind.data()})
    return options, words, rest


def _check_body(function: Callable) -> None:
    """A body would look like a rule and do nothing."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(function))).body[0]
    if not isinstance(tree, ast.FunctionDef):
        raise PluginError(f"{function.__name__}: must be a plain function")
    for i, statement in enumerate(tree.body):
        value = statement.value if isinstance(statement, ast.Expr) else None
        text = isinstance(value, ast.Constant) and (
            value.value is ... or (i == 0 and isinstance(value.value, str))
        )
        if not text:
            raise PluginError(
                f"{function.__name__}: line {i + 1} of the body would never run. Say it with the "
                "signature, `opt(raises=...)` or `when(...)`"
            )


def describe(path: Path) -> dict[str, Any]:
    """Run the declarations, and give what they say as data."""
    _TOOLS.clear()
    runpy.run_path(str(path))
    if not _TOOLS:
        raise PluginError("it makes no Tool")
    files = {f for tool in _TOOLS for f in tool.login_files}
    places = {p for tool in _TOOLS for p in tool.login_places}
    return {
        "programs": [tool.data() for tool in _TOOLS],
        "logins": {"files": sorted(files), "places": sorted(places - files)},
    }
