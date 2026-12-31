"""Programs that work with a service elsewhere: what one of their commands does there.

The facts come from plugins (`plugins/NAME/plugin.json`): the commands of a program, their
arguments, and what kind each argument is. The kinds are fixed, and what they mean for safety is
here, once for all programs. Anything that is not listed is `unknown`: a command, an option, a word
that does not have the listed form. Design: proposals/infrastructure_plugins_concept.md.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Any

from agent_harness.permissions.effects import Effect, strictest

if TYPE_CHECKING:
    from agent_harness.permissions.classifier import Arg

# What an argument is:
#   flag       an option without a value
#   text       a value that only selects or describes something at the service
#   repo       OWNER/NAME; with a host in front it names another server
#   jq         an expression for the output, which may not read the environment
#   path       written to on this machine; checked like the target of `cp`
#   sends      a local file whose content goes to the service
#   server     another server than the one the login is for
#   login      another identity
#   code       the value is a program that is started on this machine
#   code_flag  an option without a value that starts one (an editor, the browser)
# and in an `http` command, whose effect follows from the request:
#   method     GET reads, DELETE deletes, the others write
#   field      `NAME=VALUE`; without a method it makes the request a POST. `@FILE` sends a file
#   raw_field  the same, but `@` has no meaning
#   body       a local file that is sent as the request
FLAGS = frozenset({"flag", "code_flag"})
HTTP_KINDS = frozenset({"method", "field", "raw_field", "body"})
KINDS = FLAGS | HTTP_KINDS | {"text", "repo", "jq", "path", "sends", "server", "login", "code"}
# Kinds that choose where a command goes. They are part of the name for "always allow".
_TARGETS = frozenset({"repo", "server"})
HTTP = "http"

_REPO = re.compile(r"[\w.-]+/[\w.-]+")
_API_REPO = re.compile(r"^/?repos/([\w.-]+/[\w.-]+)(?:/|$|\?)")
_JQ_ENV = re.compile(r"\benv\b|\$ENV")
_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
# What the shell would still change in a word that is not quoted.
_EXPANDS = re.compile(r"[*?\[{~\\]")
_GRAPHQL_WRITES = re.compile(r"\b(?:mutation|subscription)\b")


def shell_expands(text: str) -> bool:
    return bool(_EXPANDS.search(_QUOTED.sub("", text)))


@dataclass(frozen=True)
class Parameter:
    kind: str
    pattern: re.Pattern[str] | None = None
    # For an option: the effect that the command has at least if it is given.
    raises: Effect | None = None
    names: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, where: str, data: Any, *, option: bool) -> Parameter:
        fields = {"kind", "pattern"} | ({"raises", "names"} if option else set())
        _check_keys(where, data, fields, {"kind"} | ({"names"} if option else set()))
        kind = data["kind"]
        if kind not in KINDS:
            raise ValueError(f"{where}: kind {kind!r} is not one of {sorted(KINDS)}")
        if not option and kind in FLAGS | {"method", "field", "raw_field"}:
            raise ValueError(f"{where}: a word cannot be of the kind {kind!r}")
        names = tuple(_strings(where, data.get("names", []))) if option else ()
        if option and not names:
            raise ValueError(f"{where}: an option needs a name")
        for name in names:
            if not re.fullmatch(r"-[^\s=-]|--[^\s=-][^\s=]*", name):
                raise ValueError(f"{where}: {name!r} is not the name of an option")
        return cls(
            kind=kind,
            pattern=_pattern(where, data["pattern"]) if "pattern" in data else None,
            raises=_effect(where, data["raises"]) if "raises" in data else None,
            names=names,
        )

    def problem(self, value: str) -> str | None:
        """What is wrong with this value, if anything."""
        if self.kind == "repo" and not _REPO.fullmatch(value):
            return "may name another server"
        if self.kind == "jq" and _JQ_ENV.search(value):
            return "reads the environment"
        if self.kind in ("sends", "body") and "://" in value:
            return "names an address, not a file"
        if self.kind == "server":
            return "names another server"
        if self.kind == "login":
            return "names another login"
        if self.kind in ("code", "code_flag"):
            return "starts a program"
        if self.pattern is not None and not self.pattern.fullmatch(value):
            return "does not have the listed form"
        return None


@dataclass(frozen=True)
class Command:
    name: str
    # None for an `http` command.
    effect: Effect | None
    options: Mapping[str, Parameter] = field(default_factory=dict)
    words: tuple[tuple[str, Parameter], ...] = ()
    # For any number of words after those.
    rest: tuple[str, Parameter] | None = None
    # It shows a login: always, or under a condition on the arguments.
    secret: Any = False
    # It also writes on this machine: below a `path`, and in the program's own cache.
    writes_here: bool = False
    # For an `http` command: the address at which queries are sent in a language of their own.
    graphql: str | None = None
    # What the agent is told when the command is refused.
    hint: str = ""

    @classmethod
    def from_dict(cls, where: str, name: str, data: Any) -> Command:
        fields = {"effect", "options", "words", "rest", "secret", "writes_here", "graphql", "hint"}
        _check_keys(where, data, fields, {"effect"})
        effect = None if data["effect"] == HTTP else _effect(where, data["effect"])
        options = _options(where, data.get("options"))
        words = tuple(_word(where, w) for w in data.get("words") or ())
        rest = _word(where, data["rest"]) if data.get("rest") else None
        parameters = [*options.values(), *(p for _, p in words), *([rest[1]] if rest else [])]
        names = {*options, *(n for n, _ in words), *([rest[0]] if rest else [])}
        if len(names) != len(options) + len(words) + bool(rest):
            raise ValueError(f"{where}: two arguments have the same name")
        if effect is None:
            if not words or "secret" in data:
                raise ValueError(f"{where}: an http command needs an address, and has no `secret`")
        elif "graphql" in data or any(p.kind in HTTP_KINDS for p in parameters):
            raise ValueError(f"{where}: only an http command has a method, fields or a body")
        secret = data.get("secret", False)
        if not isinstance(secret, bool):
            _check_condition(where, secret, names)
        return cls(
            name=name,
            effect=effect,
            options=options,
            words=words,
            rest=rest,
            secret=secret,
            writes_here=_bool(where, data.get("writes_here", False)),
            graphql=data.get("graphql"),
            hint=str(data.get("hint") or ""),
        )

    def request(self, given: Mapping[str, list[str]]) -> tuple[Effect, str]:
        """The effect of an `http` command, and why."""
        of_kind: dict[str, list[str]] = {kind: [] for kind in HTTP_KINDS}
        for name, values in given.items():
            option = self.options.get(name)
            if option is not None and option.kind in HTTP_KINDS:
                of_kind[option.kind] += values
        sent = of_kind["field"] + of_kind["raw_field"]
        files = [f for f in of_kind["field"] if "=@" in f]
        if len(of_kind["method"]) > 1:
            return Effect.UNKNOWN, "more than one method"
        posts = bool(sent or of_kind["body"])
        method = of_kind["method"][0].upper() if of_kind["method"] else "POST" if posts else "GET"
        address = (given.get(self.words[0][0]) or [""])[0]
        if self.graphql is not None and address.split("?")[0].strip("/") == self.graphql:
            queries = [f.partition("=")[2] for f in sent if f.startswith("query=")]
            if method != "POST" or len(queries) != 1 or files or of_kind["body"]:
                return Effect.UNKNOWN, "the query is not in the line"
            if _GRAPHQL_WRITES.search(queries[0]):
                return Effect.WRITE, "a query that may change something"
            return Effect.READ, "a query"
        if method in ("GET", "HEAD"):
            if files or of_kind["body"]:
                return Effect.UNKNOWN, f"a {method} that sends a file"
            return Effect.READ, f"a {method}"
        if method == "DELETE":
            return Effect.DESTRUCTIVE, "a DELETE"
        if method in ("POST", "PUT", "PATCH"):
            return Effect.WRITE, f"a {method}"
        return Effect.UNKNOWN, f"the method {method[:20]}"


@dataclass(frozen=True)
class RemoteUse:
    """What a command does at the service of its program, and on this machine."""

    program: str
    # At the service.
    effect: Effect
    rule: str
    # On this machine; None if it changes nothing here.
    here: Effect | None = None
    command: str | None = None
    # The arguments that were given, by the name of the parameter.
    given: frozenset[str] = frozenset()
    # Parsed parameter values (sorted `(name, tuple(values))`) for scope checks.
    values: tuple[tuple[str, tuple[str, ...]], ...] = ()
    # Repository identifiers (`owner/repo`) referenced by the command, if any.
    repos: tuple[str, ...] = ()
    # What it writes to on this machine.
    paths: tuple[str, ...] = ()
    # Local files whose content it reads or sends to the service.
    reads: tuple[str, ...] = ()
    secret: bool = False
    # The name by which "always allow" may remember it.
    name: str | None = None
    hint: str = ""
    arguments_known: bool = True

    def unclear(self, why: str) -> RemoteUse:
        return replace(
            self, effect=strictest(self.effect, Effect.UNKNOWN), rule=why, arguments_known=False
        )


def together(uses: Iterable[RemoteUse | None], here: Iterable[Effect]) -> RemoteUse | None:
    """For a command that runs others (`bash -c`): the strictest of what they do in each place."""
    found = [u for u in uses if u is not None]
    if not found:
        return None
    worst = max(found, key=lambda u: u.effect.rank)
    local = strictest(*here, *(u.here for u in found if u.here is not None))
    return replace(
        worst,
        here=None if local == Effect.READ else local,
        paths=tuple(p for u in found for p in u.paths),
        reads=tuple(p for u in found for p in u.reads),
        name=None,
    )


@dataclass(frozen=True)
class RemoteProgram:
    program: str
    options: Mapping[str, Parameter]
    commands: Mapping[str, Command]
    # Patterns (`GH_*`) for environment variables that change what its commands mean.
    variables: tuple[str, ...] = ()
    tested_with: tuple[str, ...] = ()
    _beginnings: frozenset[str] = frozenset()
    _variables: re.Pattern[str] | None = None

    @classmethod
    def from_dict(cls, data: Any) -> RemoteProgram:
        fields = {"program", "options", "commands", "variables", "tested_with"}
        _check_keys("tool", data, fields, {"program", "commands"})
        program = data["program"]
        if not isinstance(program, str) or not re.fullmatch(r"[\w.+][\w.+-]*", program):
            raise ValueError(f"{program!r} is not the name of a program")
        common = _options(program, data.get("options"))
        commands = {}
        for name, entry in data["commands"].items():
            where = f"{program} {name}"
            if not re.fullmatch(r"[\w][\w-]*( [\w][\w-]*)*", name):
                raise ValueError(f"{where}: the name of a command is one or more words")
            command = commands[name] = Command.from_dict(where, name, entry)
            _option_names(where, {**common, **command.options})
            if set(common) & set(command.options):
                raise ValueError(f"{where}: an option is also one of all commands")
        variables = tuple(_strings(program, data.get("variables", [])))
        for pattern in variables:
            if not re.fullmatch(r"\w+\*?", pattern):
                raise ValueError(f"{program}: {pattern!r} is not a variable (`NAME` or `NAME_*`)")
        names = "|".join(v.replace("*", r"\w*") for v in variables)
        return cls(
            program=program,
            options=common,
            commands=commands,
            variables=variables,
            tested_with=tuple(_strings(program, data.get("tested_with", []))),
            _beginnings=frozenset(
                " ".join(name.split()[: i + 1]) for name in commands for i in range(name.count(" "))
            ),
            _variables=re.compile(rf"\b(?:{names})\b") if names else None,
        )

    def names_variable(self, line: str) -> bool:
        """Whether a line mentions a variable that changes what the program does."""
        return self._variables is not None and bool(self._variables.search(line))

    def judge(self, args: list[Arg]) -> RemoteUse:
        """What the command with these arguments does. It never guesses: the first thing that
        is not listed ends it with `unknown`, or with more if the command itself is worse."""
        found: list[str] = []
        command: Command | None = None
        given: dict[str, list[str]] = {}
        positionals: list[str] = []
        raised: list[Effect] = []
        targets: list[str] = []
        problems: list[str] = []
        unlisted: str | None = None
        rest = list(args)

        def settle() -> None:
            nonlocal command
            command = command or self.commands.get(" ".join(found))

        while rest and unlisted is None:
            arg = rest.pop(0)
            if not _literal(arg):
                settle()
                unlisted = "an argument is not literal"
                break
            if not arg.is_option:
                longer = " ".join([*found, arg.value])
                if command is None and (longer in self.commands or longer in self._beginnings):
                    found.append(arg.value)
                    continue
                settle()
                if command is None:
                    unlisted = f"`{longer}` is not listed"
                positionals.append(arg.value)
                continue
            settle()
            word, joined, value = arg.value.partition("=")
            options = {**self.options, **(command.options if command else {})}
            entry = next(((n, o) for n, o in options.items() if word in o.names), None)
            if entry is None:
                unlisted = f"{word} is not listed"
                break
            name, option = entry
            if option.kind in FLAGS:
                if joined:
                    unlisted = f"{word} takes no value"
                    break
                value = ""
            else:
                if not joined and rest:
                    following = rest.pop(0)
                    if not _literal(following):
                        unlisted = "an argument is not literal"
                        break
                    value = following.value or ""
                if not value or value.startswith("-"):
                    unlisted = f"{word} without a value"
                    break
            given.setdefault(name, []).append(value)
            if option.raises is not None:
                raised.append(option.raises)
            if option.kind in _TARGETS:
                targets += [word, value]
            problem = option.problem(value)
            if problem:
                problems.append(f"{word} {problem}")
        settle()
        if command is None:
            shown = " ".join(found) or "no command"
            return RemoteUse(
                self.program,
                Effect.UNKNOWN,
                f"{self.program}: {unlisted or shown + ' is not listed'}",
            )

        label = f"{self.program} {command.name}"
        paths = [
            v for n, values in given.items() for v in values if self._kind(command, n) == "path"
        ]
        reads: list[str] = []
        for n, values in given.items():
            kind = self._kind(command, n)
            if kind in ("sends", "body"):
                reads.extend(v for v in values if v and v != "-")
            elif kind == "field":
                for v in values:
                    _, sep, after = v.partition("=@")
                    if sep and after and after != "-":
                        reads.append(after)
        slots = [*command.words, *([command.rest] if command.rest else [])]
        for i, value in enumerate(positionals):
            if i >= len(slots) and command.rest is None:
                unlisted = unlisted or f"{value[:40]!r} is one argument too many"
                break
            name, parameter = slots[min(i, len(slots) - 1)]
            given.setdefault(name, []).append(value)
            problem = parameter.problem(value)
            if parameter.kind == "path":
                paths.append(value)
            elif parameter.kind in ("sends", "body") and value and value != "-":
                reads.append(value)
            elif parameter.kind == "text" and ".." in value.split("/"):
                problem = problem or "leaves its place"
            if problem:
                problems.append(f"{value[:40]!r} {problem}")

        if command.effect is None:
            effect, rule = command.request(given)
            rule = f"{label}: {rule}"
        else:
            effect, rule = command.effect, label
        if raised and strictest(*raised).rank > effect.rank:
            effect = strictest(*raised)
            rule = f"{label} with an option that does more"
        secret = (
            command.secret if isinstance(command.secret, bool) else _holds(command.secret, given)
        )
        name = shlex.join([self.program, *targets, *command.name.split()])
        if (
            effect == Effect.DESTRUCTIVE
            or command.effect is None
            or unlisted is not None
            or secret
            or "login" in {self._kind(command, n) for n in given}
        ):
            name = None  # asked for every time
        repos: list[str] = []
        for param_name, vals in given.items():
            kind = self._kind(command, param_name)
            if kind == "repo" or param_name == "repo_id":
                for val in vals:
                    if _REPO.fullmatch(val):
                        repos.append(val.lower())
        if command.effect is None and command.words:
            endpoint = (given.get(command.words[0][0]) or [""])[0]
            if match := _API_REPO.match(endpoint):
                repos.append(match.group(1).lower())
        use = RemoteUse(
            program=self.program,
            effect=effect,
            rule=rule,
            here=Effect.WRITE if paths or command.writes_here else None,
            command=command.name,
            given=frozenset(given),
            values=tuple((k, tuple(v)) for k, v in sorted(given.items())),
            repos=tuple(dict.fromkeys(repos)),
            paths=tuple(paths),
            reads=tuple(dict.fromkeys(reads)),
            secret=secret,
            name=name,
            hint=command.hint,
        )
        why = unlisted or (problems[0] if problems else None)
        return use.unclear(f"{label}: {why}") if why else use

    def _kind(self, command: Command, name: str) -> str | None:
        option = command.options.get(name) or self.options.get(name)
        return option.kind if option else None


def _literal(arg: Arg) -> bool:
    return arg.value is not None and not arg.glob and not shell_expands(arg.text)


def service_for_program(program: RemoteProgram) -> str | None:
    """Identify a logical service from a plugin program's declared environment variables."""
    variables = {variable.upper() for variable in program.variables}
    if any(variable.startswith("GITHUB") for variable in variables):
        return "github"
    if any(variable.startswith(("HUGGINGFACE", "HUGGING_FACE")) for variable in variables):
        return "huggingface"
    return None


# --- conditions on arguments ---------------------------------------------------------------


def _check_condition(where: str, data: Any, names: set[str]) -> None:
    if not isinstance(data, dict) or not data:
        raise ValueError(f"{where}: a condition is made with `when`")
    if set(data) in ({"all"}, {"any"}):
        for part in next(iter(data.values())):
            _check_condition(where, part, names)
    elif set(data) == {"not"}:
        _check_condition(where, data["not"], names)
    elif set(data) in ({"arg"}, {"arg", "matches"}):
        if data["arg"] not in names:
            raise ValueError(f"{where}: the condition is on {data['arg']!r}, which is no argument")
        if "matches" in data:
            _pattern(where, data["matches"])
    else:
        raise ValueError(f"{where}: unknown condition {sorted(data)}")


def _holds(condition: dict[str, Any], given: Mapping[str, list[str]]) -> bool:
    if "all" in condition:
        return all(_holds(c, given) for c in condition["all"])
    if "any" in condition:
        return any(_holds(c, given) for c in condition["any"])
    if "not" in condition:
        return not _holds(condition["not"], given)
    values = given.get(condition["arg"])
    if "matches" in condition:
        return any(re.search(condition["matches"], v) for v in values or ())
    return values is not None


# --- validation ----------------------------------------------------------------------------


def _check_keys(where: str, data: Any, known: set[str], needed: set[str]) -> None:
    if not isinstance(data, dict):
        raise ValueError(f"{where}: must be a mapping")  # noqa: TRY004
    if extra := set(data) - known:
        raise ValueError(f"{where}: unknown keys {sorted(extra)}")
    if missing := needed - set(data):
        raise ValueError(f"{where}: lacks {sorted(missing)}")


def _strings(where: str, value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
        raise ValueError(f"{where}: must be a list of texts")
    return value


def _bool(where: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{where}: must be true or false")  # noqa: TRY004
    return value


def _effect(where: str, value: Any) -> Effect:
    try:
        return Effect(value)
    except ValueError:
        raise ValueError(f"{where}: {value!r} is not an effect") from None


def _pattern(where: str, value: Any) -> re.Pattern[str]:
    try:
        return re.compile(value)
    except (re.error, TypeError) as exc:
        raise ValueError(f"{where}: {value!r} is not a pattern: {exc}") from None


def _word(where: str, data: Any) -> tuple[str, Parameter]:
    if not isinstance(data, dict) or not isinstance(data.get("name"), str):
        raise ValueError(f"{where}: a word needs a name")  # noqa: TRY004
    entry = {k: v for k, v in data.items() if k != "name"}
    return data["name"], Parameter.from_dict(f"{where}: {data['name']}", entry, option=False)


def _options(where: str, data: Any) -> dict[str, Parameter]:
    if data is not None and not isinstance(data, dict):
        raise ValueError(f"{where}: options must be a mapping")
    options = {
        name: Parameter.from_dict(f"{where}: {name}", entry, option=True)
        for name, entry in (data or {}).items()
    }
    _option_names(where, options)
    return options


def _option_names(where: str, options: Mapping[str, Parameter]) -> None:
    seen: set[str] = set()
    for option in options.values():
        for name in option.names:
            if name in seen:
                raise ValueError(f"{where}: {name} is there twice")
            seen.add(name)
