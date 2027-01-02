"""Classify a shell command line by what it does: read, write, destructive or unknown.

`classify()` parses the line with the bash grammar of ast-grep, classifies every simple command
from the tables in `commands.yaml`, and combines the parts: the class of the line is the
strictest class among them. It is a pure function of the command, the directory and the config:
it does not look at the file system, so it can be tested from a table and run over traces.

The walker lists the node kinds it understands. Anything else is `unknown`, so a grammar update
cannot widen what is allowed. Design: proposals/shell_permissions_concept.md.
"""

from __future__ import annotations

import fnmatch
import os
import posixpath
import re
import shlex
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import IntEnum
from functools import cache
from pathlib import Path
from typing import Any

import yaml
from ast_grep_py import SgNode, SgRoot

from agent_harness.permissions.credentials import (
    MASKS_ALL,
    MASKS_VALUES,
    NO_CREDENTIALS,
    CredentialRules,
    CredentialSources,
    Exposure,
    ExposureRules,
    environment_exposure,
    mask_of,
    variable_exposure,
)
from agent_harness.permissions.curl import LOCAL_CURL, is_redirected, read_request
from agent_harness.permissions.effect_shadow import Shadow, ShadowAnalysis
from agent_harness.permissions.effects import Effect, strictest
from agent_harness.permissions.lookups import split_statements
from agent_harness.permissions.paths import NO_PATH_RULES, PathRules
from agent_harness.permissions.plugins import merge, packaged_plugins
from agent_harness.permissions.processes import spares_harness
from agent_harness.permissions.psql import only_connects
from agent_harness.permissions.remote import RemoteProgram, RemoteUse, together
from agent_harness.permissions.repositories import (
    GITHUB,
    HUGGINGFACE,
    Repository,
    RepositoryUse,
    curl_repository_uses,
    git_repository_uses,
    github_checkout_repos,
    parse_address,
)
from agent_harness.permissions.scripts import (
    Look,
    Push,
    Script,
    ScriptRules,
    Text,
    analyse,
    default_script_rules,
    known,
)
from agent_harness.permissions.shell_text import (
    hidden_substitutions,
    with_exact_heredocs,
    with_redirects_first,
    with_separate_lines,
    without_continuations,
)
from agent_harness.permissions.zones import EphemeralNames, Zones

PROTECTED = "protected"
# The user's configuration of the harness, and in it the file that says whether an agent may change it.
CONFIGURATION = "configuration"
SETTINGS = "settings"
_CONFIGURES = [["mcp", word] for word in ("add", "remove", "login", "logout")]
SECRET = "secret"
EPHEMERAL = "ephemeral"
GIT_CONFIG = "git_config"
INSTALLED = "installed"
TABLES_PATH = Path(__file__).with_name("commands.yaml")

MAX_LOOP_WORDS = 32
MAX_LOOP_ROUNDS = 256
MAX_DIRS = 8
MAX_DEPTH = 8
MAX_KEY = 80


@dataclass(frozen=True)
class Part:
    """One simple command, redirect or construct of the line, with the rule that decided."""

    text: str
    effect: Effect
    rule: str
    flags: frozenset[str] = frozenset()
    # For a part that writes or deletes paths: True if every target is a literal path inside
    # the workspace, False if one is outside or cannot be resolved. None without targets.
    confined: bool | None = None
    # The credential whose content the part shows; set together with the flag `secret`.
    exposure: Exposure | None = None
    # Command name and subcommand (`git commit`), by which the user can allow it for a
    # session. None where that would not say what is allowed.
    key: str | None = None
    # The key does not say what the command does (`kubectl` for `kubectl -n x delete`). It still
    # tells which program runs, but an answer about this command is not remembered.
    once: bool = False
    # The effect on its own, if the part is `unknown` only because of what ran before it
    # (`export PATH=...`).
    untainted: Effect | None = None
    # A script whose text was analysed and accepted. The analysis is not what holds it: it runs
    # in the sandbox, like code that nobody was asked about.
    script: bool = False
    # It reads a database that SQLite can only open where it may write next to the file.
    needs_writing: bool = False
    # It reads a file that its text does not name: a read only where the sandbox keeps the
    # credential files closed.
    unnamed_file: bool = False
    # It asks a package registry about packages that the line names, and nothing else.
    lookup: bool = False
    # Code from a temporary directory, or packages that are put into an environment there or in the
    # workspace: like code of the project where a sandbox holds it, and `unknown` elsewhere.
    held: bool = False
    # It fetches packages that the line names, for which it needs the registries.
    installs: bool = False
    # Where `git push` goes, for the question.
    push: Push | None = None
    repository_uses: tuple[RepositoryUse, ...] = ()
    # What it does at a service elsewhere, for a program that a plugin describes. `effect` is the
    # strictest of that and of what it does here.
    remote: RemoteUse | None = None
    # The absolute paths that it writes to or deletes, as far as its text names them. A move
    # touches both ends.
    touches: tuple[str, ...] = ()
    # Closed (`deny_roots`) paths that it reads, as far as its text names them.
    reads: tuple[str, ...] = ()
    # The ports of this machine to which a `curl` connects.
    ports: frozenset[int] = frozenset()
    # External hosts targeted by `curl`, and whether it is a plain HTTPS GET/HEAD suitable for the gateway.
    hosts: tuple[str, ...] = ()
    gateway_read: bool = False
    # It is the first command of a pipe, whose exit code is that of the last one.
    piped: bool = False
    # It only makes or deletes files that can be made again.
    ephemeral: bool = False
    # Where it runs, if the line leaves only one possibility.
    directory: str = ""
    # In a container session: what it is seen to do concerns only the container and the companions
    # on its network.
    enclosed: bool = False
    # For a script: what effect_interpreter says it does, in shadow mode (`effect_shadow.py`).
    # It decides nothing.
    shadow: Shadow | None = None

    @property
    def rows(self) -> tuple[str, ...]:
        """The rows of the policy that decide about the effect: of the place where it is."""
        if self.ephemeral and self.effect == Effect.WRITE:
            return (EPHEMERAL,)
        if self.remote is None:
            return (self.effect.value,)
        here = (self.remote.here.value,) if self.remote.here else ()
        there = self.remote.effect
        if self.effect.rank > strictest(there, self.remote.here or there).rank:
            # What came before it, or runs it (`sudo`), makes it worse than it is on its own.
            there = self.effect
        return (f"remote_{there.value}", *here)

    @property
    def severity(self) -> int:
        """Which of several parts to name: a flag counts like a destructive effect."""
        return max(self.effect.rank, Effect.DESTRUCTIVE.rank if self.flags else 0)


@dataclass(frozen=True)
class Classification:
    command: str
    effect: Effect
    parts: tuple[Part, ...]
    flags: frozenset[str] = frozenset()
    # Credential files that the line reads without showing their values.
    masked: tuple[str, ...] = ()
    # Whether the line sets a variable, for itself or for one of its commands.
    assigns: bool = False
    # The same without a `PATH` that only has directories that were in it already.
    assigns_new: bool = False

    @property
    def deciding(self) -> Part | None:
        """The first part that has the class of the whole line."""
        return next((p for p in self.parts if p.effect == self.effect), None)


@dataclass(frozen=True)
class ToolNames:
    """How to name the commands of one tool for "always allow" (`always_allow.tools`)."""

    names: tuple[re.Pattern[str], ...]
    never: tuple[re.Pattern[str], ...]
    never_options: frozenset[str]
    value_options: frozenset[str]
    flags: frozenset[str]
    target_options: frozenset[str]
    variables: re.Pattern[str]

    @classmethod
    def from_dict(cls, tool: str, data: dict[str, Any]) -> ToolNames:
        extra = set(data) - set(cls.__dataclass_fields__)
        if extra:
            raise ValueError(f"always_allow: {tool}: unknown keys {sorted(extra)}")
        return cls(
            names=tuple(re.compile(p) for p in data["names"]),
            never=tuple(re.compile(p) for p in data.get("never") or ()),
            never_options=frozenset(data.get("never_options") or ()),
            value_options=frozenset(data.get("value_options") or ()),
            flags=frozenset(data.get("flags") or ()),
            target_options=frozenset(data.get("target_options") or ()),
            variables=re.compile(data["variables"]),
        )

    def name(self, tool: str, args: list[Arg]) -> str | None:
        """The subcommand, with the options that choose the target or the login in front. None
        if one of them cannot be told, or if the command is one that is asked for every time."""
        words: list[str] = []
        targets: list[str] = []
        named = False
        rest = list(args)
        while rest:
            arg = rest.pop(0)
            if arg.may_expand_to_option:
                return None
            if arg.value == "--":
                break
            if not arg.is_option:
                if not named:
                    if arg.value is None or arg.glob:
                        return None
                    words.append(arg.value)
                    named = any(p.fullmatch(" ".join(words)) for p in self.names)
                continue
            if arg.value is None:
                return None
            option, joined, value = arg.value.partition("=")
            if not option.startswith("--") and len(option) > 2:
                # `-nshop`, `-Rowner/name`; several letters may hide one that matters.
                if option[:2] in self.value_options | self.target_options:
                    option, joined, value = option[:2], "=", arg.value[2:].removeprefix("=")
                elif {f"-{c}" for c in option[1:]} & (self.target_options | self.never_options):
                    return None
            if option in self.never_options:
                return None
            if option in self.target_options:
                if not joined:
                    value = (rest.pop(0).value if rest else None) or ""
                if not value:
                    return None
                targets += [option, value]
            elif option.startswith("--") and self._abbreviates(option):
                return None
            elif option in self.value_options:
                if not joined and rest:
                    rest.pop(0)
            elif not named and option not in self.flags:
                return None  # the next word may be its value, or the subcommand
        name = " ".join(words)
        if not named or any(p.fullmatch(name) for p in self.never):
            return None
        return shlex.join([tool, *targets, *words])

    def _abbreviates(self, option: str) -> bool:
        """`aws` takes `--prof` for `--profile`."""
        known = self.value_options | self.flags
        watched = self.target_options | self.never_options
        return option not in known and any(o.startswith(option) for o in watched)


@dataclass(frozen=True)
class Tables:
    commands: dict[str, dict]
    wrappers: dict[str, dict]
    interpreters: dict[str, dict]
    shells: frozenset[str]
    shell_state_commands: frozenset[str]
    taint_variables: tuple[str, ...]
    standard_dirs: frozenset[str]
    # Where a project keeps the tools it installed, relative to any directory in it.
    tool_dirs: tuple[str, ...]
    null_targets: frozenset[str]
    temp_dirs: tuple[str, ...] = ()
    harmless_variables: frozenset[str] = frozenset()
    ephemeral: EphemeralNames = field(default_factory=EphemeralNames)
    credentials: CredentialRules = field(default_factory=CredentialRules)
    # What a command prints, by level (`Shape`), and the filters that keep it.
    shapes: dict[str, tuple[re.Pattern[str], ...]] = field(default_factory=dict)
    # For "always allow": tools with subcommands, and programs whose words are none.
    tools: dict[str, ToolNames] = field(default_factory=dict)
    no_subcommands: frozenset[str] = frozenset()
    # Programs that work with a service elsewhere, from the plugins.
    remote: dict[str, RemoteProgram] = field(default_factory=dict)
    remote_services: dict[str, str] = field(default_factory=dict)
    # Hosts from which `curl` may get something like a lookup does (`access.gateway`).
    repositories: frozenset[str] = frozenset()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Tables:
        commands = dict(data.get("commands") or {})
        for name, entry in (data.get("runners") or {}).items():
            if name in commands:
                raise ValueError(f"{name} is both in commands and in runners")
            commands[name] = entry
        for name, entry in commands.items():
            _validate_entry(name, entry)
        interpreters = dict(data.get("interpreters") or {})
        for name, entry in list(interpreters.items()):
            if isinstance(entry, str):
                interpreters[name] = interpreters[entry]
        return cls(
            commands=commands,
            wrappers=dict(data.get("wrappers") or {}),
            interpreters=interpreters,
            shells=frozenset(data.get("shells") or ()),
            shell_state_commands=frozenset(data.get("shell_state_commands") or ()),
            taint_variables=tuple(data.get("taint_variables") or ()),
            standard_dirs=frozenset(data.get("standard_dirs") or ()),
            tool_dirs=tuple(data.get("tool_dirs") or ()),
            null_targets=frozenset(data.get("null_targets") or ()),
            harmless_variables=frozenset(data.get("harmless_variables") or ()),
            temp_dirs=tuple(posixpath.normpath(d) for d in data.get("temp_dirs") or ()),
            ephemeral=EphemeralNames.from_dict(data.get("ephemeral") or {}),
            credentials=CredentialRules.from_dict(data.get("credentials") or {}),
            shapes={
                name: tuple(re.compile(p) for p in patterns)
                for name, patterns in (data.get("shapes") or {}).items()
            },
            tools={
                name: ToolNames.from_dict(name, entry)
                for name, entry in ((data.get("always_allow") or {}).get("tools") or {}).items()
            },
            no_subcommands=frozenset((data.get("always_allow") or {}).get("no_subcommands") or ()),
            remote=dict(data.get("remote") or {}),
            remote_services=dict(data.get("remote_services") or {}),
            repositories=frozenset(
                ((data.get("access") or {}).get("gateway") or {}).get("repositories") or ()
            ),
        )


_ENTRY_FIELDS = {
    "effect",
    "runner",
    "options",
    "patterns",
    "literal_args",
    "no_args",
    "with_args",
    "max_args",
    "paths",
    "zones",
    "links",
    "subcommands",
    "skip_options",
    "default",
    "lookup",
    "read_options",
    "tasks",
    "task_options",
    "task_values",
    "installs",
}


def _validate_entry(name: str, entry: Any) -> None:
    if not isinstance(entry, dict):
        raise ValueError(f"{name}: entry must be a mapping")  # noqa: TRY004
    extra = set(entry) - _ENTRY_FIELDS
    if extra:
        raise ValueError(f"{name}: unknown fields {sorted(extra)}")
    if not ({"effect", "runner", "subcommands", "lookup", "installs"} & set(entry)):
        raise ValueError(f"{name}: needs effect, runner, lookup or subcommands")
    if "lookup" in entry:
        lookup = entry["lookup"]
        if not isinstance(lookup, dict) or set(lookup) - {"bare"} != {
            "options",
            "first",
            "others",
        }:
            raise ValueError(f"{name}: lookup needs options, first and others")
        for key in ("first", "others"):
            re.compile(lookup[key])
    for key in ("effect", "no_args", "with_args", "default"):
        if key in entry:
            Effect(entry[key])
    if "tasks" in entry:
        re.compile(entry["tasks"])
        for option in entry.get("task_options") or ():
            re.compile(option)
    for key in ("options", "patterns"):
        for value in (entry.get(key) or {}).values():
            Effect(value)
    for pattern in entry.get("patterns") or {}:
        re.compile(pattern)
    if entry.get("paths") not in (None, "all", "last"):
        raise ValueError(f"{name}: paths must be all or last")
    if entry.get("zones") not in (None, "free", "moves"):
        raise ValueError(f"{name}: zones must be free or moves")
    if entry.get("links") not in (None, "itself"):
        raise ValueError(f"{name}: links must be itself")
    for sub, sub_entry in (entry.get("subcommands") or {}).items():
        _validate_entry(f"{name} {sub}", sub_entry)


@cache
def default_tables() -> Tables:
    return Tables.from_dict(merge(yaml.safe_load(TABLES_PATH.read_text()), packaged_plugins()))


@dataclass(frozen=True)
class ClassifierConfig:
    workspace: str
    home: str | None = None
    # Paths no agent may change without a question (the policy files). A part that writes
    # or deletes one of them carries the flag `protected`.
    protected: tuple[str, ...] = ()
    # The same with the flags `configuration` and `settings`.
    configuration: tuple[str, ...] = ()
    settings: tuple[str, ...] = ()
    tables: Tables = field(default_factory=default_tables)
    # The credential files that exist, for reads that do not name their files.
    credentials: CredentialSources = NO_CREDENTIALS
    # The directories in the shell's `PATH`. Putting one of them first adds no program.
    path_dirs: frozenset[str] = frozenset()
    # For scripts in the command line (`python3 -c`): what they may contain, and how to find out
    # what their text does not say. Without `look` every such script is `unknown`.
    scripts: ScriptRules = field(default_factory=default_script_rules)
    look: Look | None = None
    # Which files can be made again. Without it only temporary directories count.
    zones: Zones | None = None
    # Whether the sandbox can close the credential files to a script that reads unnamed files.
    hides_credentials: bool = False
    # The value supplied by the sandbox, in its own filesystem namespace.
    tmpdir: str | None = None
    # The network of a container session: its loopback, the other containers by these names, and
    # nothing else but the egress broker. None for commands that run on this machine.
    services: frozenset[str] | None = None
    # Where a container session has the workspace, besides its own path.
    mounted_as: str = ""
    repository_scope: bool = False
    github_origin: str | None = None
    write_roots: tuple[str, ...] = ()
    path_rules: PathRules = NO_PATH_RULES
    # A second opinion on scripts, recorded beside the verdict (shadow mode). None: not asked.
    effects: ShadowAnalysis | None = None


def classify(
    command: str, cwd: str | Path, config: ClassifierConfig | None = None
) -> Classification:
    """Classify `command` as run in `cwd`. Without a config the workspace is `cwd`."""
    cwd = posixpath.normpath(str(cwd))
    if config is None:
        config = ClassifierConfig(workspace=cwd)
    walker = _Walker(config)
    variables = {"TMPDIR": config.tmpdir} if config.tmpdir else {}
    parts = walker.line(command, _State(dirs=frozenset({cwd}), vars=variables), depth=0)
    return Classification(
        command=command,
        effect=strictest(*(p.effect for p in parts)),
        parts=tuple(parts),
        flags=frozenset().union(*(p.flags for p in parts)),
        masked=tuple(sorted(walker.masked)),
        assigns=walker.assigns,
        assigns_new=walker.assigns_new,
    )


# --- words -------------------------------------------------------------------------------


class Shape(IntEnum):
    """What a word that is not literal can look like once the shell has expanded it."""

    TOKEN = 0  # numbers and hashes
    WORDS = 1  # no word starts with a dash
    LINES = 2  # no line starts with a dash
    ANY = 3


@dataclass(frozen=True)
class Arg:
    """One word of a command. `value` is its text after quote removal, None if not literal."""

    text: str
    value: str | None
    glob: bool = False
    # Credential variables that the word expands.
    secrets: tuple[str, ...] = ()
    # For a word that is not literal; `quoted` if it is one word whatever it expands to.
    shape: Shape = Shape.ANY
    quoted: bool = False
    # For a path: if it is a symbolic link, the command changes the link and not what it names.
    itself: bool = False

    @property
    def may_expand_to_option(self) -> bool:
        """Like `may_be_option`, but goes by what the expansion can look like."""
        if self.value is None:
            return self.shape > (Shape.LINES if self.quoted else Shape.WORDS)
        return self.may_be_option

    @property
    def is_option(self) -> bool:
        shown = self.value if self.value is not None else self.text
        return shown.startswith("-") and shown != "-"

    @property
    def may_be_option(self) -> bool:
        """An argument whose expansion could start with a dash without showing one."""
        if self.value is None:
            return True
        return self.glob and self.value[:1] in "*?["


@dataclass
class _State:
    # Directories the shell may be in at this point; None if that cannot be told.
    dirs: frozenset[str] | None
    # Variables with a known literal value.
    vars: dict[str, str] = field(default_factory=dict)
    # Set once something changed what later command names mean; the reason.
    taint: str | None = None
    # Inside a pipeline a `cd` may run in a subshell: it adds a directory, it does not replace.
    cd_adds: bool = False
    # Variables that were given the value of a credential variable.
    secret_vars: set[str] = field(default_factory=set)
    # In a pipeline: the command reads a pipe, and the credential files the stage before names.
    piped: bool = False
    names: tuple[str, ...] = ()
    # Complex control flow may run statements out of the order in which we inspect them.
    track_assignments: bool = True

    def copy(self) -> _State:
        return _State(
            self.dirs,
            dict(self.vars),
            self.taint,
            self.cd_adds,
            set(self.secret_vars),
            self.piped,
            self.names,
            self.track_assignments,
        )

    def keep_common_vars(self, other: dict[str, str]) -> None:
        self.vars = {name: value for name, value in self.vars.items() if other.get(name) == value}


@dataclass(frozen=True)
class _Stage:
    """What a statement does with the content it gets from a pipe or an input redirect."""

    effect: Effect
    mask: str | None = None
    # It does not print its input at all (`read`, `test`).
    swallows: bool = False
    # Nor its arguments.
    silent: bool = False
    # Credential files whose names it prints, for an `xargs` behind it.
    names: tuple[str, ...] = ()
    # Where its standard output goes if redirected: `kept` (nowhere, or a file in the
    # workspace) or `sent` (anywhere else).
    output: str | None = None


# Runners that a project has as a file of its own, usually in its root.
_PROJECT_SCRIPTS = ("gradlew",)
TO_TEMPORARY = "redirect to a temporary file"
# In the rule of a move that only looks harmless: `mv data /tmp/x`, then `rm -rf /tmp/x`.
_TO_EPHEMERAL = "into a directory whose files may be deleted without a question"

# `ps` shows the environment of programs, with their keys, for `-E` and for `e` without a dash.
_PS_FLAGS = frozenset("AacdefjLlMmrSTvwxy")
_PS_VALUES = frozenset("CGgOoptUu")
_PS_BARE = re.compile(r"[Aacfjlmruvwx]+|[\d,]+")
_PS_LONG = re.compile(r"--(?:sort=[\w,+-]+|no-headers?|headers|forest|(?:ppid|pid)=[\d,]+)")


def _ps_is_read(args: list[Arg]) -> bool:
    rest = list(args)
    while rest:
        arg = rest.pop(0)
        if arg.value is None or arg.glob:
            return False
        word = arg.value
        if not word.startswith("-"):
            if not _PS_BARE.fullmatch(word):
                return False
            continue
        if word.startswith("--"):
            if not _PS_LONG.fullmatch(word):
                return False
            continue
        letters = word[1:].lstrip("".join(_PS_FLAGS))
        if not letters:
            continue
        if letters[0] not in _PS_VALUES:
            return False
        value = letters[1:] or (rest.pop(0).value if rest else None)
        if value is None or not re.fullmatch(r"[\w ,=%./:+-]+", value) or "env" in value.lower():
            return False
    return True


def _shape_of_text(text: str) -> Shape:
    if re.fullmatch(r"[0-9a-f]*", text):
        return Shape.TOKEN
    if text.startswith("-"):
        return Shape.ANY
    return Shape.LINES if re.search(r"\s", text) else Shape.WORDS


_WORD_KINDS = {
    "word",
    "number",
    "string",
    "string_content",
    "raw_string",
    "ansi_c_string",
    "translated_string",
    "concatenation",
    "simple_expansion",
    "expansion",
    "variable_name",
    "special_variable_name",
    "subscript",
    "arithmetic_expansion",
    "binary_expression",
    "unary_expression",
    "ternary_expression",
    "parenthesized_expression",
    "postfix_expression",
    "test_operator",
    "regex",
    "extglob_pattern",
    "brace_expression",
    "command_substitution",
    "process_substitution",
}

# Constructs whose text must end like this; the grammar accepts some of them unfinished.
_CLOSERS = {
    "string": ('"',),
    "raw_string": ("'",),
    "ansi_c_string": ("'",),
    "command_substitution": (")", "`"),
    "process_substitution": (")",),
    "subshell": (")",),
    "compound_statement": ("}", "))"),
    "do_group": ("done",),
    "if_statement": ("fi",),
    "case_statement": ("esac",),
    "expansion": ("}",),
    "arithmetic_expansion": ("))", "]"),
    "test_command": ("]",),
}

_REDIRECT_KINDS = {"file_redirect", "herestring_redirect", "heredoc_redirect"}
_BLOCK_KINDS = {"if_statement", "elif_clause", "else_clause", "do_group", "negated_command"}
_GLOB_CHARS = set("*?[")
_ASSIGNING_BUILTINS = {"read", "printf", "getopts", "mapfile", "readarray"}
_SHELL_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z_0-9]*")
_AUTOMATIC_VARIABLE = re.compile(
    r"BASH\w*|DIRSTACK|EPOCH\w*|LINENO|OLDPWD|OPTARG|OPTIND|PIPESTATUS|PWD|RANDOM|REPLY|SECONDS|SRANDOM|_"
)
# Stages that hand on the file names they read.
_NAME_FILTERS = {"sort", "head", "tail", "uniq", "cat"}
_SQLITE_OPTIONS = frozenset(
    ["-readonly", "-header", "-noheader", "-csv", "-json", "-column", "-line", "-list", "-table"]
    + ["-box", "-markdown", "-tabs", "-bail", "-batch"]
)
_TRANSPARENT_WRAPPERS = {"env", "time", "timeout", "nohup", "nice", "command"}
# Options of `uv run` that bring in no package, file or directory of their own.
_UV_ADDS_NOTHING = {"--frozen", "--locked", "--no-sync", "--offline", "--quiet", "-q"}
_SETSID = {"unknown_options": ["-h", "--help", "-V", "--version"]}
_JSON_TOOL_FLAGS = {"--sort-keys", "--no-ensure-ascii", "--json-lines", "--tab", "--no-indent"}
_JSON_TOOL_FLAGS |= {"--compact"}
_FIND_WRITES = {"-fprint", "-fprint0", "-fprintf", "-fls"}

_SED_ADDRESS = r"(?:\d+|\$|/(?:[^/\\]|\\.)*/)"
_SED_SAFE = re.compile(
    rf"(?:{_SED_ADDRESS}(?:,{_SED_ADDRESS})?)?\s*!?\s*"
    r"(?:[pdqD=]|s(?P<d>[/|#,:@])(?:(?!(?P=d))[^\\\n]|\\.)*(?P=d)(?:(?!(?P=d))[^\\\n]|\\.)*(?P=d)[gpI0-9]*)"
)


def _unescape(text: str) -> tuple[str, bool]:
    """Remove backslash escapes from an unquoted word; say if an unescaped glob char is left."""
    out: list[str] = []
    glob = False
    i = 0
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text):
            out.append(text[i + 1])
            i += 2
            continue
        if c in _GLOB_CHARS:
            glob = True
        out.append(c)
        i += 1
    return "".join(out), glob


# The delimiter of a here-document, and what may follow it on its line: redirects of the output,
# then the end of the command. A `<` or another argument may not.
_HEREDOC = re.compile(
    r"<<(?P<dash>-?)[ \t]*(?P<quote>['\"]?)(?P<end>\w+)(?P=quote)(?P<rest>[^\n]*)\n"
)
_AFTER_HEREDOC = re.compile(
    r"(?:\s*\d?>{1,2}\s*(?:&\d|[\w./-]+)(?=[\s|&;)]|$))*\s*(?:$|[|&;)#][^<]*)"
)
_BEFORE_HEREDOC = re.compile(r"\s*(?P<stdin>-?)\s*(?:2>&1|2>/dev/null)?\s*")


# Without a dot: `error::pkg.Warning` would import `pkg`.
_WARNINGS = re.compile(r"[\w:, ]*")


def _interpreter_name(name: str) -> str:
    """`python3.12` is `python3` to the tables."""
    return re.sub(r"(?<=^python3)\.\d+$", "", name)


def _warning_option(args: list[Arg]) -> int:
    """How many words `-W error` or `-Werror` takes at the start of the arguments of Python."""
    first = args[0].value or ""
    if first == "-W":
        value = args[1].value if len(args) > 1 and not args[1].glob else None
        return 2 if value is not None and _WARNINGS.fullmatch(value) else 0
    return 1 if first.startswith("-W") and _WARNINGS.fullmatch(first[2:]) else 0


def _is_runner(part: Part) -> bool:
    return part.effect in (Effect.WRITE, Effect.UNKNOWN) and (
        part.rule.startswith("uv run") or "runner: " in part.rule
    )


_UNLISTED = " is not in the tables"
# They run no code but that of `pip` and of the environment, and change nothing.
_PIP_LOOKS = ("list", "show", "freeze", "check", "--version")


def _is_pip_install(args: list[Arg]) -> bool:
    return [a.value for a in args[:3]] == ["-m", "pip", "install"]


def _span(node: SgNode) -> tuple[int, int]:
    return node.range().start.index, node.range().end.index


def _misplaced_list(node: SgNode) -> SgNode | None:
    """The list `a && b` that the grammar takes for the first command of a pipeline."""
    while node.kind() == "pipeline":
        first = next((c for c in node.children() if c.is_named()), None)
        if first is None or first.kind() != "redirected_statement":
            return None
        node = next(c for c in first.children() if c.is_named())
        if node.kind() == "list":
            return node if sum(c.is_named() for c in node.children()) == 2 else None
    return None


def _heredocs(command: str, root: SgNode) -> dict[int, tuple[bool, str]]:
    """The here-documents that are the standard input of one simple command, by the place where
    that command starts: whether a `-` stands before the `<<`, and the text.

    The grammar attaches a here-document to the whole list or pipeline, loses the `-`, and drops
    blanks from the text, so this goes by the source. Whatever looks unusual is left out.
    """
    if "<<" not in command:
        return {}
    out = {}
    commands = [c.range() for c in root.find_all(kind="command")]
    for node in root.find_all(kind="heredoc_redirect"):
        start = node.range().start.index
        match = _HEREDOC.match(command, start)
        line = command[command.rfind("\n", 0, start) + 1 : command.find("\n", start)]
        if match is None or line.count("<") != 2:
            continue
        rest = match["rest"]
        balanced = all(rest.count(q) % 2 == 0 for q in "'\"") and not rest.endswith("\\")
        before = max((c for c in commands if c.start.index < start), key=lambda c: c.start.index)
        between = _BEFORE_HEREDOC.fullmatch(command, before.end.index, start)
        if not balanced or before.end.index > start or between is None:
            continue
        if not _AFTER_HEREDOC.fullmatch(rest):
            continue
        body, found = [], False
        for text in command[match.end() :].split("\n"):
            if text == match["end"]:
                found = True
                break
            body.append(text)
        code = "".join(f"{text}\n" for text in body)
        if not found or (match["dash"] and re.search(r"^\t", code, re.MULTILINE)):
            continue
        if not match["quote"] and re.search(r"[$`\\]", code):
            continue  # the shell changes the text
        out[before.start.index] = (bool(between["stdin"]), code)
    return out


def _shown_code(arg: Arg) -> str | None:
    """The text of `-c`, if the shell leaves it as the classifier reads it."""
    if arg.value is None or arg.glob:
        return None
    plain = arg.text.startswith("'") and arg.text.count("'") == 2
    return arg.value if plain or "\\\n" not in arg.text else None


class _Walker:
    def __init__(self, config: ClassifierConfig) -> None:
        self.config = config
        self.tables = config.tables
        self.temp_dirs = (
            (*self.tables.temp_dirs, config.tmpdir) if config.tmpdir else self.tables.temp_dirs
        )
        self.workspace = posixpath.normpath(config.workspace)
        self.guarded = tuple(
            (posixpath.normpath(path), flag)
            for paths, flag in (
                (config.protected, PROTECTED),
                (config.configuration, CONFIGURATION),
                (config.settings, SETTINGS),
            )
            for path in paths
        )
        self.flags: set[str] = set()
        self.rules = ExposureRules(self.tables.credentials, config.credentials, config.home)
        self.masked: set[str] = set()
        # The paths that the part being classified writes to or deletes.
        self.touched: dict[str, None] = {}
        # Closed (`deny_roots`) paths read by the part being classified.
        self.reads: dict[str, None] = {}
        self.write_roots = tuple(
            dict.fromkeys(posixpath.normpath(r) for r in config.write_roots if r)
        )
        self.real_write_roots = tuple(
            dict.fromkeys(os.path.realpath(r) for r in config.write_roots if r)
        )
        self.path_rules = config.path_rules
        # Symbolic links that the line itself makes, and where they lead.
        self.links: dict[str, str] = {}
        # Set while one simple command is classified, read when its part is built.
        self.exposures: list[Exposure] = []
        self.stage = _Stage(Effect.READ)
        self.key: str | None = None
        self.once = False
        self.source = ""
        self.fed: tuple[str, ...] = ()
        # Code on the standard input of commands, and of the one that is being classified.
        self.heredocs: dict[int, tuple[bool, str]] = {}
        self.stdin: tuple[bool, str] | None = None
        # Set while a script is classified (`Part.unnamed_file`).
        self.unnamed_file = False
        # Whether this line, or one around it, sets a variable.
        self.assigns = self.assigns_new = False
        # Lists whose left side ran before the pipeline that the grammar puts them in (`_lead`).
        self.led: set[tuple[int, int]] = set()
        # The directories in the `PYTHONPATH` of the command that is being classified.
        self.python_path: frozenset[str] = frozenset()

    # --- entry ---------------------------------------------------------------------------

    def line(self, command: str, st: _State, depth: int) -> list[Part]:
        if depth > MAX_DEPTH:
            return [Part(command, Effect.UNKNOWN, "nested too deeply")]
        root = SgRoot(command, "bash").root()
        problem = self._malformed(root)
        if problem:
            moved = with_redirects_first(command, root)
            if moved is None or self._malformed(moved[1]):
                return [Part(command, Effect.UNKNOWN, f"parse error: {problem}")]
            command, root = moved
        self.depth = depth
        self.source = self.source or command
        self.assigns = self.assigns or _sets_variables(root)
        self.assigns_new = self.assigns_new or _sets_variables(root, self._known_path)
        self.loop_rounds = 0
        if self.config.look is not None:
            self.heredocs = _heredocs(command, root)
        parts: list[Part] = []
        before = st.copy()
        self._sequence(root.children(), st, parts)
        self._unseen(command, root, before, st, parts)
        seen: set[tuple] = set()
        unique = []
        for p in parts:
            # `npm view "$p"` in a loop is a lookup for one name and not for another.
            key = (p.text, p.effect, p.rule, p.confined, p.flags, p.lookup)
            if key not in seen:
                seen.add(key)
                unique.append(p)
        return unique

    def _inner(self, script: str, st: _State) -> list[Part]:
        """The parts of a command line inside this one (`bash -c`, `eval`, a backtick)."""
        walker = _Walker(self.config)
        walker.source = self.source
        walker.assigns, walker.assigns_new = self.assigns, self.assigns_new
        parts = walker.line(script, st.copy(), self.depth + 1)
        self.masked |= walker.masked
        self.assigns |= walker.assigns
        self.assigns_new |= walker.assigns_new
        return parts

    def _unseen(
        self, command: str, root: SgNode, before: _State, st: _State, parts: list[Part]
    ) -> None:
        """Add what the shell runs and the tree does not show (`shell_text.py`)."""
        for change in (with_separate_lines, without_continuations, with_exact_heredocs):
            text = change(command, root)
            if text != command:
                parts += self._inner(text, before)
                break  # that reading makes the other change, if it needs it
        hidden = hidden_substitutions(command, root)
        if not hidden:
            return
        inside = st.copy()
        inside.vars.clear()
        if st.dirs != before.dirs or re.search(r"\bcd\b", command):
            inside.dirs = None  # it may stand before or behind the `cd`
        for text in hidden:
            if text is None:
                part = Part(command, Effect.UNKNOWN, "unfinished backtick or substitution")
                self._add(parts, st, part)
                continue
            for part in self._inner(text, inside):
                self._add(parts, st, part)

    def _malformed(self, node: SgNode) -> str | None:
        kind = node.kind()
        if kind == "ERROR":
            return f"near {node.text()[:40]!r}"
        closers = _CLOSERS.get(kind)
        if closers and not node.text().rstrip().endswith(closers):
            return f"unfinished {kind.replace('_', ' ')}"
        if kind in ("string", "raw_string") and len(node.text()) < 2:
            return "unfinished string"
        if kind == "command_name" and not node.text():
            return "missing command"
        for child in node.children():
            problem = self._malformed(child)
            if problem:
                return problem
        return None

    # --- statements ----------------------------------------------------------------------

    def _add(self, parts: list[Part], st: _State, part: Part) -> None:
        if st.taint and part.lookup:
            part = replace(part, lookup=False, rule=f"{part.rule}, after {st.taint}")
        if st.taint and part.effect.rank < Effect.UNKNOWN.rank:
            part = replace(
                part,
                effect=Effect.UNKNOWN,
                rule=f"{part.rule}, after {st.taint}",
                untainted=part.effect,
            )
        parts.append(part)

    def _sequence(self, nodes: list[SgNode], st: _State, parts: list[Part]) -> None:
        """Statements one after the other. A `cd` may have failed, so both directories stay."""
        for index, node in enumerate(nodes):
            if not node.is_named():
                continue
            before = st.dirs
            background = index + 1 < len(nodes) and nodes[index + 1].kind() == "&"
            self._statement(node, st.copy() if background else st, parts)
            if st.dirs != before:
                st.dirs = _union(before, st.dirs)

    def _statement(self, node: SgNode, st: _State, parts: list[Part]) -> _Stage | None:
        """Add the parts of a statement. The stage is None for a compound statement."""
        kind = node.kind()
        if kind == "comment":
            return None
        if kind == "command":
            return self._command(node, st, parts)
        elif kind == "list":
            self._list(node, st, parts)
        elif kind == "pipeline":
            return self._pipeline(node, st, parts)
        elif kind == "redirected_statement":
            return self._redirected(node, st, parts)
        elif kind in ("subshell", "command_substitution", "process_substitution"):
            inner = st.copy()
            self._sequence(node.children(), inner, parts)
        elif kind == "compound_statement":
            if node.text().startswith("(("):
                st.vars.clear()
                self._add(parts, st, Part(node.text(), Effect.UNKNOWN, "unhandled: arithmetic"))
            else:
                self._sequence(node.children(), st, parts)
        elif kind == "do_group":
            self._sequence(node.children(), st, parts)
        elif kind in _BLOCK_KINDS:
            with self._uncertain_vars(node, st):
                self._sequence(node.children(), st, parts)
        elif kind == "while_statement":
            with self._uncertain_vars(node, st):
                self._loop(node.children(), st, parts)
        elif kind == "for_statement":
            with self._uncertain_vars(node, st):
                self._for(node, st, parts)
        elif kind == "case_statement":
            with self._uncertain_vars(node, st):
                self._case(node, st, parts)
        elif kind == "test_command":
            start = len(parts)
            self._words(node.children(), st, parts)
            self._absorb(parts, start, _Stage(Effect.READ, swallows=True))
        elif kind in ("variable_assignment", "variable_assignments"):
            self._assignments(node, st, parts)
        elif kind == "declaration_command":
            self._declaration(node, st, parts)
        elif kind == "function_definition":
            # The body runs when the name is called, and the name may hide a table entry.
            self._add(parts, st, Part(node.text(), Effect.UNKNOWN, "defines a function"))
            body = [c for c in node.children() if c.kind() in ("compound_statement", "subshell")]
            self._sequence(body, st.copy(), parts)
            st.taint = st.taint or "a function definition"
        elif kind == "unset_command":
            for child in node.children():
                if child.kind() == "variable_name" or _SHELL_VARIABLE.fullmatch(child.text()):
                    st.vars.pop(child.text(), None)
                elif child.is_named() and not child.text().startswith("-"):
                    st.vars.clear()
        else:
            st.vars.clear()
            self._add(parts, st, Part(node.text(), Effect.UNKNOWN, f"unhandled: {kind}"))
        return None

    @contextmanager
    def _uncertain_vars(self, node: SgNode, st: _State) -> Iterator[None]:
        declarations = node.find_all(kind="declaration_command")
        changes = (
            declarations
            or _sets_variables(node)
            or any(
                node.find(kind=kind) is not None
                for kind in ("unset_command", "arithmetic_expansion")
            )
        )
        tracking = st.track_assignments
        if changes:
            st.vars.clear()
            st.track_assignments = False
        try:
            yield
        finally:
            if changes:
                st.vars.clear()
                st.track_assignments = tracking and all(
                    d.text().startswith("export ") for d in declarations
                )

    def _lead(self, node: SgNode, st: _State, parts: list[Part]) -> bool:
        """Classify the `a &&` of `a && b 2>&1 | c`. For the shell only `b` is in the pipe; the
        grammar puts the whole list there if a redirect stands in front of the `|`. Taken as it
        stands, a `cd` in `a` would not hold for `b`, and `c` would seem to read what `a` prints."""
        found = _misplaced_list(node)
        if found is None or _span(found) in self.led:
            return False
        left = next(c for c in found.children() if c.is_named())
        before = st.dirs
        self._statement(left, st, parts)
        if any(c.kind() == "||" for c in found.children()) and st.dirs != before:
            st.dirs = _union(before, st.dirs)
        self.led.add(_span(found))
        return True

    def _pipeline(self, node: SgNode, st: _State, parts: list[Part]) -> _Stage | None:
        self._lead(node, st, parts)
        outer = (st.cd_adds, st.piped, st.names)
        st.cd_adds = True
        start = len(parts)
        stage = None
        stages = [c for c in node.children() if c.is_named() and c.kind() != "comment"]
        outer_vars = dict(st.vars)
        for i, child in enumerate(stages):
            before, here = st.dirs, len(parts)
            st.vars = dict(outer_vars)
            stage = self._statement(child, st, parts)
            if st.dirs != before:
                st.dirs = _union(before, st.dirs)
            if stage is None:
                stage = _Stage(strictest(*(p.effect for p in parts[here:])))
            if i == 0 and len(stages) > 1:
                parts[here:] = [replace(p, piped=True) for p in parts[here:]]
            if i:
                self._absorb(parts, start, stage, here)
            st.piped, st.names = True, stage.names
        st.cd_adds, st.piped, st.names = outer
        st.keep_common_vars(outer_vars)
        # A redirect behind a pipeline belongs to its last command.
        return stage

    def _absorb(self, parts: list[Part], start: int, stage: _Stage, end: int | None = None) -> None:
        """Let `stage` read what the parts from `start` to `end` print."""
        for i in range(start, len(parts) if end is None else end):
            exposure = parts[i].exposure
            if exposure is None or exposure.sent:
                continue
            masks = stage.mask == MASKS_ALL or (stage.mask == MASKS_VALUES and exposure.keyed)
            if masks or stage.swallows or stage.output == "kept":
                if exposure.path:
                    self.masked.add(exposure.path)
                parts[i] = replace(parts[i], flags=parts[i].flags - {SECRET}, exposure=None)
            elif stage.effect != Effect.READ or stage.output == "sent":
                parts[i] = replace(parts[i], exposure=replace(exposure, sent=True))

    def _take_over(self, inner: list[Part]) -> None:
        """Carry the flags of an inner command line over to the command that runs it."""
        self.touched |= dict.fromkeys(path for p in inner for path in p.touches)
        self.reads |= dict.fromkeys(path for p in inner for path in p.reads)
        self.flags.update(*(p.flags for p in inner))
        self.exposures += [p.exposure for p in inner if p.exposure]

    def _list(self, node: SgNode, st: _State, parts: list[Part]) -> int:
        """Returns where the parts of the last command start."""
        children = node.children()
        named = [c for c in children if c.is_named()]
        operator = next((c.kind() for c in children if c.kind() in ("&&", "||")), "&&")
        if len(named) != 2:
            self._sequence(children, st, parts)
            return len(parts)
        if operator == "&&":
            # `a && b && c` parses left-associatively as `(a && b) && c`. Within the chain,
            # each step only runs if every earlier step succeeded, so earlier assignments hold;
            # after the chain, only assignments guaranteed before any short-circuit survive.
            chain: list[SgNode] = []
            cur = node
            while cur.kind() == "list":
                c_children = cur.children()
                c_named = [c for c in c_children if c.is_named()]
                c_op = next((c.kind() for c in c_children if c.kind() in ("&&", "||")), "&&")
                if len(c_named) != 2 or c_op != "&&":
                    break
                chain.append(c_named[1])
                cur = c_named[0]
            chain.append(cur)
            chain.reverse()
            self._statement(chain[0], st, parts)
            common = dict(st.vars)
            last = len(parts)
            for item in chain[1:]:
                last = len(parts)
                self._statement(item, st, parts)
                common = {k: v for k, v in common.items() if st.vars.get(k) == v}
            st.vars = common
            return last
        before = st.dirs
        self._statement(named[0], st, parts)
        if operator == "||" and st.dirs != before:
            # The right side runs when the left failed, a `cd` in it included.
            st.dirs = _union(before, st.dirs)
        last = len(parts)
        before_vars = dict(st.vars)
        self._statement(named[1], st, parts)
        st.keep_common_vars(before_vars)
        return last

    def _loop(self, body: list[SgNode], st: _State, parts: list[Part]) -> None:
        before = st.dirs
        self._sequence(body, st, parts)
        if st.dirs != before:
            # A later round starts where the last one ended, and that is not known.
            st.dirs = None
            self._sequence(body, st, parts)

    def _for(self, node: SgNode, st: _State, parts: list[Part]) -> None:
        children = [c for c in node.children() if c.is_named()]
        if not children or children[0].kind() != "variable_name":
            self._add(parts, st, Part(node.text(), Effect.UNKNOWN, "unhandled: for"))
            return
        name = children[0].text()
        body = [c for c in children[1:] if c.kind() == "do_group"]
        words = [c for c in children[1:] if c.kind() != "do_group"]
        self._words(words, st, parts)
        args = [self._arg(w, st) for w in words]
        literal = bool(args) and all(a.value is not None and not a.glob for a in args)
        self.loop_rounds += len(args)
        if self._taints(name):
            self._add(parts, st, Part(f"for {name}", Effect.UNKNOWN, f"sets {name}"))
            st.taint = st.taint or f"{name} was set"
        if literal and len(args) <= MAX_LOOP_WORDS and self.loop_rounds <= MAX_LOOP_ROUNDS:
            for arg in args:
                st.vars[name] = arg.value
                self._sequence(body, st, parts)
            st.vars.pop(name, None)
        else:
            st.vars.pop(name, None)
            self._loop(body, st, parts)

    def _case(self, node: SgNode, st: _State, parts: list[Part]) -> None:
        for child in node.children():
            if not child.is_named():
                continue
            if child.kind() != "case_item":
                self._words([child], st, parts)
                continue
            for item in child.children():
                if not item.is_named():
                    continue
                if item.kind() in _WORD_KINDS:
                    self._words([item], st, parts)
                else:
                    before = st.dirs
                    self._statement(item, st, parts)
                    if st.dirs != before:
                        st.dirs = _union(before, st.dirs)

    # --- words and assignments -----------------------------------------------------------

    def _words(self, nodes: list[SgNode], st: _State, parts: list[Part]) -> None:
        """Classify what runs inside words: substitutions. Unlisted kinds are unknown."""
        for node in nodes:
            if not node.is_named():
                continue
            kind = node.kind()
            if kind in ("command_substitution", "process_substitution"):
                self._statement(node, st, parts)
            elif kind in _WORD_KINDS:
                if kind in ("arithmetic_expansion", "subscript") or (
                    kind == "expansion" and any(c.kind() in ("=", ":=") for c in node.children())
                ):
                    st.vars.clear()
                self._words(node.children(), st, parts)
            else:
                self._add(parts, st, Part(node.text(), Effect.UNKNOWN, f"unhandled: {kind}"))

    def _arg(self, node: SgNode, st: _State) -> Arg:
        text = node.text()
        value, glob = self._literal(node, st, split=True)
        # Brace expansion makes several words out of one.
        braces = node.kind() in ("word", "concatenation") and re.search(
            r"(?<!\\)\{[^}]*(,|\.\.)[^}]*\}", text
        )
        if value is not None and braces:
            value = None
        shape = Shape.ANY
        if value is None and not braces:
            shape = self._shape(node, st)
        return Arg(
            text,
            value,
            glob,
            self._secret_names(node, st),
            shape=shape,
            quoted=node.kind() == "string",
        )

    def _shape(self, node: SgNode, st: _State) -> Shape:
        """What the text of a word can look like, from the pieces it is made of."""
        value, _ = self._literal(node, st)
        if value is not None:
            return _shape_of_text(value)
        kind = node.kind()
        if kind == "command_substitution":
            return self._output_shape(node, st)
        if kind in ("simple_expansion", "expansion"):
            return Shape.TOKEN if re.fullmatch(r"\$[#?$]|\$\{#\w+\}", node.text()) else Shape.ANY
        if kind not in ("string", "concatenation"):
            return Shape.ANY
        children = [c for c in node.children() if c.is_named()]
        texts = [
            c.text() if c.kind() == "string_content" else self._literal(c, st)[0] for c in children
        ]
        shapes = [
            self._shape(c, st) if t is None else _shape_of_text(t)
            for c, t in zip(children, texts, strict=True)
        ]
        if not shapes or (kind == "string" and self._starts_with_blank(node, children[0])):
            return Shape.ANY
        if len(shapes) == 1:
            return shapes[0]
        if max(shapes) <= Shape.WORDS:
            return Shape.WORDS
        # Text that starts the word decides how it starts, whatever follows.
        return Shape.LINES if texts[0] and shapes[0] < Shape.ANY else Shape.ANY

    @staticmethod
    def _starts_with_blank(node: SgNode, first: SgNode) -> bool:
        return first.range().start.index > node.range().start.index + 1

    def _output_shape(self, node: SgNode, st: _State) -> Shape:
        """What a command, or the pipelines and lists in `$(...)`, can print."""
        if st.taint:
            return Shape.ANY  # the names may mean something else
        kind = node.kind()
        children = [c for c in node.children() if c.is_named()]
        if kind in ("command_substitution", "list"):
            return max((self._output_shape(c, st) for c in children), default=Shape.ANY)
        if kind == "redirected_statement":
            quiet = all(c.text().replace(" ", "") == "2>/dev/null" for c in children[1:])
            return self._output_shape(children[0], st) if quiet else Shape.ANY
        if kind == "pipeline":
            shape = self._output_shape(children[0], st)
            for child in children[1:]:
                if self._matches("filters", child, st):
                    continue
                shape = Shape.TOKEN if self._matches("token", child, st) else Shape.ANY
            return shape
        if kind != "command":
            return Shape.ANY
        if children and children[0].text() == "cd" and len(children) == 2:
            target = self._arg(children[1], st).value
            return Shape.TOKEN if target and not target.startswith("-") else Shape.ANY
        for name, shape in (("token", 0), ("words", 1), ("lines", 2)):
            if self._matches(name, node, st):
                return Shape(shape)
        return Shape.ANY

    def _matches(self, shape: str, node: SgNode, st: _State) -> bool:
        if node.kind() != "command":
            return False
        words = []
        for child in node.children():
            if not child.is_named():
                continue
            inner = child.children() if child.kind() == "command_name" else [child]
            if child.kind() == "variable_assignment" or len(inner) != 1:
                return False
            value, glob = self._literal(inner[0], st)
            if value is None or glob or not value or re.search(r"\s", value):
                return False
            words.append(value)
        return any(p.fullmatch(" ".join(words)) for p in self.tables.shapes.get(shape, ()))

    def _secret_names(self, node: SgNode, st: _State) -> tuple[str, ...]:
        """Credential variables whose value the word shows. `${X:+set}` and `${#X}` do not."""
        kind = node.kind()
        if kind in ("command_substitution", "process_substitution"):
            return ()  # classified as a command of its own
        out: list[str] = []
        if kind in ("simple_expansion", "expansion"):
            match = re.match(r"\$\{?(#?)!?(\w+)(:?\+)?", node.text().strip())
            if match and not match.group(1) and not match.group(3):
                name = match.group(2)
                known = name in st.vars
                if not known and (name in st.secret_vars or self.rules.rules.is_variable(name)):
                    out.append(name)
        for child in node.children():
            out += self._secret_names(child, st)
        return tuple(dict.fromkeys(out))

    def _literal(self, node: SgNode, st: _State, *, split: bool = False) -> tuple[str | None, bool]:
        kind = node.kind()
        text = node.text()
        if kind in ("word", "number"):
            value, glob = _unescape(text)
            if text.startswith("~"):
                home = self.config.home
                if home is None or not (text == "~" or text.startswith("~/")):
                    return None, glob
                value = home + value[1:]
            return value, glob
        if kind == "raw_string":
            return text[1:-1], False
        if kind == "string":
            out: list[str] = []
            pos = node.range().start.index + 1
            for child in node.children():
                if not child.is_named():
                    continue
                rng = child.range()
                # Text between the children (blanks the grammar does not report).
                out.append(self._source_gap(node, pos, rng.start.index))
                pos = rng.end.index
                if child.kind() == "string_content":
                    out.append(re.sub(r'\\(["\\$`])', r"\1", child.text()))
                else:
                    value, _ = self._literal(child, st)
                    if value is None:
                        return None, False
                    out.append(value)
            out.append(self._source_gap(node, pos, node.range().end.index - 1))
            return "".join(out), False
        if kind in ("simple_expansion", "expansion"):
            match = re.fullmatch(r"\$(\w+)|\$\{(\w+)\}", text)
            name = (match.group(1) or match.group(2)) if match else None
            if name is not None and name in st.vars and not st.taint:
                value = st.vars[name]
                if split and (not value or re.search(r"[ \t\n*?\[]", value)):
                    return None, False
                return value, False
            return None, False
        if kind == "concatenation":
            out = []
            glob = False
            for child in node.children():
                value, child_glob = self._literal(child, st, split=split)
                if value is None:
                    return None, False
                out.append(value)
                glob = glob or child_glob
            return "".join(out), glob
        return None, False

    @staticmethod
    def _source_gap(node: SgNode, start: int, end: int) -> str:
        if end <= start:
            return ""
        base = node.range().start.index
        return node.text()[start - base : end - base]

    def _taints(self, name: str) -> bool:
        if name in self.tables.harmless_variables:
            return False
        return any(fnmatch.fnmatchcase(name, pat) for pat in self.tables.taint_variables)

    def _known_path(self, assignment: str) -> bool:
        """Whether `PATH=...` only names directories that are in `PATH` already."""
        match = re.fullmatch(
            r"PATH=(\"?)([^\"'\\`;*?\[{~]+)\1", assignment.replace("${PATH}", "$PATH")
        )
        if match is None or not self.config.path_dirs:
            return False
        home = self.config.home
        for entry in match[2].split(":"):
            if entry == "$PATH":
                continue
            path = re.sub(r"^\$HOME(?=/)", lambda _: home or "$HOME", entry)
            if posixpath.normpath(path) not in self.config.path_dirs or "$" in path:
                return False
        return True

    def _assignments(self, node: SgNode, st: _State, parts: list[Part]) -> None:
        nodes = [node] if node.kind() == "variable_assignment" else node.children()
        for assignment in nodes:
            if assignment.kind() != "variable_assignment":
                continue
            children = [c for c in assignment.children() if c.is_named()]
            name = re.match(r"\w*", assignment.text()).group(0)
            self._words(children, st, parts)
            binding = None
            if (
                st.track_assignments
                and len(children) == 2
                and _SHELL_VARIABLE.fullmatch(name)
                and assignment.text().startswith(f"{name}=")
                and not self._taints(name)
                and not self.rules.rules.is_variable(name)
                and not _AUTOMATIC_VARIABLE.fullmatch(name)
            ):
                value, glob = self._literal(children[1], st)
                if value and value.startswith("/") and not glob:
                    binding = value
            secrets = any(self._secret_names(c, st) for c in children[1:])
            st.vars.pop(name, None)
            st.secret_vars.discard(name)
            if secrets:
                st.secret_vars.add(name)
            elif binding is not None:
                st.vars[name] = binding
            if self._taints(name) and not self._known_path(assignment.text()):
                part = Part(assignment.text(), Effect.UNKNOWN, f"sets {name}", key=f"{name}=")
                self._add(parts, st, part)
                st.taint = f"{name} was set"

    def _declaration(self, node: SgNode, st: _State, parts: list[Part]) -> None:
        # Attributes such as readonly, integer and nameref change assignment semantics.
        if not node.text().startswith("export "):
            st.vars.clear()
            st.track_assignments = False
        children = [c for c in node.children() if c.is_named()]
        assigned = False
        for child in children:
            if child.kind() == "variable_assignment":
                assigned = True
                self._assignments(child, st, parts)
            elif child.kind() == "variable_name":
                st.vars.pop(child.text(), None)
                assigned = True
            else:
                self._words([child], st, parts)
                if child.text() in ("-p", "-f", "-fp", "-pf"):
                    assigned = False
                    break
                if re.fullmatch(r"-\w*n\w*", child.text()) and not node.text().startswith("export"):
                    # A name reference: a later assignment may set any variable.
                    self._add(parts, st, Part(node.text(), Effect.UNKNOWN, "name reference"))
                    st.taint = st.taint or "a name reference"
                if not child.text().startswith("-"):
                    assigned = True
        if not assigned:
            # `export -p` and a bare `export` print the environment.
            part = Part(node.text(), Effect.READ, "prints variables")
            self._add(parts, st, self._exposing(part, [environment_exposure()]))

    # --- redirects -----------------------------------------------------------------------

    def _redirected(self, node: SgNode, st: _State, parts: list[Part]) -> _Stage | None:
        start = len(parts)
        stage = None
        output = None
        inputs: list[Part] = []
        before_vars = dict(st.vars)
        children = node.children()
        assignment = any(
            c.kind() in ("variable_assignment", "variable_assignments") for c in children
        )
        for child in children:
            if not child.is_named():
                continue
            if child.kind() in _REDIRECT_KINDS:
                redirect_state = replace(st, vars=before_vars) if assignment else st
                output = self._redirect(child, redirect_state, parts, inputs) or output
            elif _span(child) in self.led and child.kind() == "list":
                self.led.discard(_span(child))  # a loop classifies its body more than once
                last = [c for c in child.children() if c.is_named()][-1]
                stage = self._statement(last, st, parts)
            elif child.kind() == "list":
                # The grammar puts the redirect of `a && b > f` around the list, but it belongs
                # to `b` alone: what `a` prints is shown.
                start = self._list(child, st, parts)
            else:
                if self._lead(child, st, parts):
                    start = len(parts)
                stage = self._statement(child, st, parts)
        # A failed redirect can skip the statement.
        st.keep_common_vars(before_vars)
        return self._settle(parts, start, stage, output, inputs, st)

    def _settle(
        self,
        parts: list[Part],
        start: int,
        stage: _Stage | None,
        output: str | None,
        inputs: list[Part],
        st: _State,
    ) -> _Stage | None:
        """Apply the redirects of a statement to the credentials that go through it."""
        here = len(parts)
        for part in inputs:
            self._add(parts, st, part)
        if inputs:
            worst = strictest(*(p.effect for p in parts[start:here]))
            self._absorb(parts, here, stage or _Stage(worst))
        if output is None:
            return stage
        # Only where the content goes matters here, not what the command does to its input.
        self._absorb(parts, start, _Stage(Effect.READ, output=output))
        return replace(stage or _Stage(Effect.READ), output=output)

    def _redirect(
        self, child: SgNode, st: _State, parts: list[Part], inputs: list[Part]
    ) -> str | None:
        """Classify a redirect. Credentials it feeds in are added to `inputs`; the result says
        where it sends standard output (see `_Stage.output`)."""
        kind = child.kind()
        output = None
        if kind == "file_redirect":
            output = self._file_redirect(child, st, parts, inputs)
        elif kind == "herestring_redirect":
            self._words(child.children(), st, parts)
            self._feed(child, st, inputs)
        elif kind == "heredoc_redirect":
            for sub in child.children():
                if not sub.is_named() or sub.kind() in ("heredoc_start", "heredoc_end"):
                    continue
                if sub.kind() == "heredoc_body":
                    self._words(
                        [c for c in sub.children() if c.kind() != "heredoc_content"], st, parts
                    )
                    self._feed(sub, st, inputs)
                elif sub.kind() in _REDIRECT_KINDS:
                    output = self._redirect(sub, st, parts, inputs) or output
                else:
                    # `cat <<EOF | sh`: the grammar puts the rest of the line in here.
                    here = len(parts)
                    stage = self._statement(sub, st, parts)
                    worst = strictest(*(p.effect for p in parts[here:]))
                    self._absorb(inputs, 0, stage or _Stage(worst))
        return output

    def _feed(self, node: SgNode, st: _State, inputs: list[Part]) -> None:
        """Credential variables in the text of a here-document or here-string."""
        exposures = [variable_exposure(name) for name in self._secret_names(node, st)]
        if exposures:
            part = Part(node.text(), Effect.READ, "text for the command")
            inputs.append(self._exposing(part, exposures))

    @staticmethod
    def _exposing(part: Part, exposures: list[Exposure]) -> Part:
        """Flag a part. Of several credentials, name the one that is hardest to mask."""
        shown = min(exposures, key=lambda e: e.keyed)
        shown = replace(shown, sent=any(e.sent for e in exposures))
        return replace(part, flags=part.flags | {SECRET}, exposure=shown)

    def _file_redirect(
        self, node: SgNode, st: _State, parts: list[Part], inputs: list[Part]
    ) -> str | None:
        text = node.text()
        named = [c for c in node.children() if c.is_named() and c.kind() != "file_descriptor"]
        self._words(named, st, parts)
        operator = re.match(r"\d*\s*([<>&|]+)", text)
        op = operator.group(1) if operator else ""
        if named and op in ("<", "<&"):
            target_arg = self._arg(named[0], st)
            if self.path_rules:
                closed_reads = tuple(
                    p for p in (self._places(target_arg, st) or ()) if self.path_rules.closes(p)
                )
                if closed_reads:
                    inputs.append(Part(text, Effect.READ, "input from a file", reads=closed_reads))
            exposures = self.rules.named(target_arg, self._reader(st))
            if exposures:
                part = Part(text, Effect.READ, "input from a file")
                inputs.append(self._exposing(part, exposures))
            return None
        if not named or ">" not in op:
            self._add(parts, st, Part(text, Effect.UNKNOWN, "unhandled: redirect"))
            return None
        target = named[0]
        if "&" in op and target.kind() == "number":
            return None  # to a file descriptor
        arg = self._arg(target, st)
        if arg.value == "-" and "&" in op:
            return None
        descriptor = re.match(r"\d*", text).group(0)
        standard = descriptor in ("", "1")
        if arg.value is not None and not arg.glob and self._is_null_target(arg.value):
            return "kept" if standard and arg.value == "/dev/null" else None
        where = self._locate([arg], st, written=True)
        self._note_protected([arg], st)
        flags, touches = self._take_flags(), self._take_touched()
        if where == "inside":
            part = Part(
                text,
                Effect.WRITE,
                "redirect to a file",
                flags,
                confined=True,
                key="> FILE",
                touches=touches,
            )
            self._add(parts, st, part)
        elif where == "temp":
            part = Part(
                text,
                Effect.WRITE,
                TO_TEMPORARY,
                flags,
                confined=False,
                key="> FILE",
                touches=touches,
            )
            self._add(parts, st, part)
        elif where == "outside":
            self._add(
                parts,
                st,
                Part(
                    text,
                    Effect.DESTRUCTIVE,
                    "redirect outside the workspace",
                    flags,
                    confined=False,
                    touches=touches,
                ),
            )
        else:
            self._add(
                parts,
                st,
                Part(text, Effect.UNKNOWN, "redirect target is not literal", flags, confined=False),
            )
        if not standard:
            return None
        return "sent" if self._leaves_protection(arg, st) else "kept"

    def _leaves_protection(self, arg: Arg, st: _State) -> bool:
        """Whether a credential written to `arg` is no longer known as one by its name, or lies
        where files are deleted without a question."""
        paths = self._places(arg, st)
        if paths is None or self._locate([arg], st, written=True) != "inside":
            return True
        rules, zones = self.rules.rules, self.config.zones
        if any(self._is_ephemeral(p) for p in paths):
            return True
        if all(rules.is_file(p) or rules.is_settings(p) for p in paths):
            return False
        value = arg.value or ""
        into = value.endswith("/") or value in (".", "..")
        into = into or (zones is not None and all(zones.is_directory(p) for p in paths))
        return not into  # in a directory it keeps its name

    def _is_null_target(self, path: str) -> bool:
        return path in self.tables.null_targets or path.startswith("/dev/fd/")

    # --- paths ---------------------------------------------------------------------------

    def _reader(self, st: _State):
        """How the credential rules resolve a word: a glob may match `..`."""
        return lambda arg: self._resolve(arg, st, reading=True)

    def _resolve(self, arg: Arg, st: _State, reading: bool = False) -> list[str] | None:
        """Absolute paths `arg` may name, one per possible directory; None if not literal."""
        value = arg.value
        if value is None or value == "":
            return None
        if arg.glob and not reading:
            # A pattern stays inside the directory it is written in, unless a component can
            # match `..` (`.*` does in older shells).
            for component in value.split("/"):
                dotted = component.startswith(".") and bool(_GLOB_CHARS & set(component))
                if dotted and fnmatch.fnmatchcase("..", component):
                    return None
        if value.startswith("/"):
            return [posixpath.normpath(self._unmounted(value))]
        if st.dirs is None:
            return None
        return [posixpath.normpath(posixpath.join(d, value)) for d in sorted(st.dirs)]

    def _unmounted(self, path: str) -> str:
        """The path here of one below the workspace's directory in the container."""
        mount = self.config.mounted_as
        if mount and (path == mount or path.startswith(mount + "/")):
            return self.workspace + path[len(mount) :]
        return path

    def _places(self, arg: Arg, st: _State) -> list[str] | None:
        """Like `_resolve`, for a path that is changed: where it leads through symbolic links. A
        path that is neither in the workspace nor temporary by its name stays as it is, since a
        link does not make it better."""
        named = self._resolve(arg, st)
        if named is None or (arg.glob and self.links):
            return None  # a pattern may match a link that does not exist yet
        value = arg.value or ""
        # `rm -rf link/` empties what the link names.
        itself = arg.itself and posixpath.basename(value) not in ("", ".", "..")
        dirs = [""] if value.startswith("/") else sorted(st.dirs or ())
        out: dict[str, None] = {}
        for path, directory in zip(named, dirs, strict=True):
            if not (self._inside(path) or self._in_temp(path)):
                out[path] = None
                continue
            # With `..`, which behind a link is not where the text says.
            joined = posixpath.join(directory, self._unmounted(value))
            full = self._through_new_links(joined, itself)
            if self.config.zones is None:
                out[posixpath.normpath(full)] = None
                continue
            led = self.config.zones.leads_to(full, itself=itself, pattern=arg.glob)
            if not led:
                return None
            out |= dict.fromkeys(led)
        return list(out)

    def _through_new_links(self, full: str, itself: bool) -> str:
        for _ in range(8):
            path = posixpath.normpath(full)
            for link, target in self.links.items():
                if path.startswith(link + "/") or (path == link and not itself):
                    full = target + path[len(link) :]
                    break
            else:
                break
        return full

    def _note_links(self, args: list[Arg], st: _State) -> None:
        """Remember the links that `ln -s` makes, as they do not exist yet."""
        options, positionals = _split_options(args)
        if not any(re.match(r"-\w*s|--symbolic$", a.value or "") for a in options):
            return
        *sources, last = positionals if len(positionals) > 1 else [*positionals, Arg(".", ".")]
        for place in self._resolve(last, st) or ():
            into = len(sources) > 1 or (last.value or "").endswith("/") or self._is_directory(place)
            for source in sources:
                # One that is not literal could lead to anything in the workspace.
                named = source.value or self.workspace
                links = [posixpath.join(place, posixpath.basename(named))] if into else []
                if not into or self._is_link(place):
                    links.append(place)
                for link in links:
                    target = posixpath.join(posixpath.dirname(link), named)
                    self.links[link] = posixpath.normpath(target)

    def _is_link(self, path: str) -> bool:
        zones = self.config.zones
        return path in self.links or (zones is not None and zones.is_link(path))

    def _is_directory(self, path: str) -> bool:
        zones = self.config.zones
        return path in self.temp_dirs or (zones is not None and zones.is_directory(path))

    def _is_package(self, path: str) -> bool:
        return self._inside(path) and self.tables.ephemeral.is_installed(
            posixpath.relpath(path, self.workspace)
        )

    def _note_protected(self, args: list[Arg], st: _State) -> None:
        """Remember that a write or delete target is, contains or may match a protected path, by
        its name or by where it leads."""
        home = self.config.home
        for arg in args:
            if arg.value is None and home and "HOME" not in st.vars:
                # `"$HOME/x"` is not literal for the class, but where it leads is known.
                text = re.sub(r"\$(?:HOME\b|\{HOME\})", lambda _: home or "", arg.text.strip('"'))
                if "$" not in text and "`" not in text:
                    arg = replace(arg, value=text)
            paths = [*(self._resolve(arg, st) or ()), *(self._places(arg, st) or ())]
            for path in dict.fromkeys(paths):
                self.touched[path] = None
                if is_git_config(path, glob=arg.glob):
                    self.flags.add(GIT_CONFIG)
                # Without a link `node_modules` the packages are still there.
                only_link = arg.itself and self._is_link(path)
                if self._is_package(posixpath.dirname(path) if only_link else path):
                    self.flags.add(INSTALLED)
                for guarded, flag in self.guarded:
                    hit = path == guarded or guarded.startswith(path.rstrip("/") + "/")
                    hit = hit or path.startswith(guarded + "/")
                    if hit or (arg.glob and fnmatch.fnmatchcase(guarded, path)):
                        self.flags.add(flag)

    def _take_touched(self) -> tuple[str, ...]:
        touched = tuple(self.touched)
        self.touched.clear()
        return touched

    def _take_reads(self) -> tuple[str, ...]:
        reads = tuple(self.reads)
        self.reads.clear()
        return reads

    def _note_closed_reads(self, args: list[Arg], st: _State) -> None:
        if not self.path_rules:
            return
        for arg in args:
            if arg.value is None or arg.is_option:
                continue
            for path in self._places(arg, st) or ():
                if self.path_rules.closes(path):
                    self.reads[path] = None

    def _take_flags(self) -> frozenset[str]:
        flags = frozenset(self.flags)
        self.flags.clear()
        return flags

    def _inside(self, path: str) -> bool:
        return path == self.workspace or path.startswith(self.workspace.rstrip("/") + "/")

    def _in_write_roots(self, path: str) -> bool:
        if not self.write_roots:
            return False
        real = os.path.realpath(path)
        return any(
            p == root or p.startswith(root.rstrip("/") + "/")
            for p in (path, real)
            for root in (*self.write_roots, *self.real_write_roots)
        )

    def _in_temp(self, path: str) -> bool:
        # Below a temporary directory, not the directory itself, and not one that holds the
        # workspace.
        if self.workspace.startswith(path.rstrip("/") + "/"):
            return False
        return any(path.startswith(d.rstrip("/") + "/") for d in self.temp_dirs)

    def _all_temp(self, args: list[Arg], st: _State) -> bool:
        resolved = [self._places(arg, st) for arg in args]
        return bool(resolved) and all(
            paths is not None and all(self._in_temp(p) for p in paths) for paths in resolved
        )

    def _locate(self, args: list[Arg], st: _State, *, written: bool = False) -> str:
        """Where the targets are: inside the workspace, in a temporary directory (some of
        them, none elsewhere), outside, or unresolved. If they are `written`, links are followed;
        a program such as `.venv/bin/python` counts by its name."""
        in_scope = (
            (lambda p: self._inside(p) or self._in_write_roots(p)) if written else self._inside
        )
        result = "inside"
        for arg in args:
            paths = self._places(arg, st) if written else self._resolve(arg, st)
            if paths is None:
                result = "unresolved"
            elif all(in_scope(p) for p in paths):
                continue
            elif all(in_scope(p) or self._in_temp(p) for p in paths):
                if result == "inside":
                    result = "temp"
            else:
                return "outside"
        return result

    # --- simple commands -----------------------------------------------------------------

    def _command(self, node: SgNode, st: _State, parts: list[Part]) -> _Stage | None:
        text = node.text()
        start = len(parts)
        output = None
        inputs: list[Part] = []
        name_node = None
        arg_nodes: list[SgNode] = []
        prefix_names: list[str] = []
        prefix_taint = None
        prefix_loads: dict[str, frozenset[str]] = {}
        for child in node.children():
            if not child.is_named():
                continue
            kind = child.kind()
            if kind == "command_name":
                name_node = child
                self._words(child.children(), st, parts)
            elif kind == "variable_assignment" and name_node is None:
                name = re.match(r"\w*", child.text()).group(0)
                prefix_names.append(name)
                self._words([c for c in child.children() if c.is_named()][1:], st, parts)
                if self._taints(name) and not self._known_path(child.text()):
                    value = [c for c in child.children() if c.is_named()][1:]
                    loads = self._loads(name, self._arg(value[0], st) if value else None, st)
                    if loads is None:
                        prefix_taint = name
                    else:
                        prefix_loads[name] = loads
            elif kind in _REDIRECT_KINDS:
                output = self._redirect(child, st, parts, inputs) or output
            else:
                self._words([child], st, parts)
                arg_nodes.append(child)
        if name_node is None:
            return None
        inner = [c for c in name_node.children() if c.is_named()]
        name_arg = self._arg(inner[0], st) if len(inner) == 1 else Arg(name_node.text(), None)
        args = [self._arg(n, st) for n in arg_nodes]
        self.flags.clear()
        self.touched.clear()
        self.reads.clear()
        self._note_closed_reads(args, st)
        self.exposures = []
        self.stage = _Stage(Effect.UNKNOWN)
        self.key, self.once = None, False
        self.fed = st.names
        self.stdin = self.heredocs.get(node.range().start.index)
        self.python_path = frozenset().union(*prefix_loads.values())
        part = self._argv(name_arg, args, st, text, stdin_args=False)
        for name, directories in prefix_loads.items():
            part = self._with_loaded(part, f"sets {name} for the command", name, directories)
        # Arguments from substitutions: what the command does with them decides.
        stage = replace(self.stage, effect=part.effect)
        self._absorb(parts, start, replace(stage, mask=None, swallows=stage.silent))
        flags = self._take_flags()
        part = replace(
            part,
            flags=part.flags | flags,
            key=self.key,
            once=self.once,
            touches=self._take_touched(),
            reads=self._take_reads(),
            directory=next(iter(st.dirs)) if len(st.dirs or ()) == 1 else "",
        )
        if self.exposures:
            if part.effect != Effect.READ:
                self.exposures = [replace(e, sent=True) for e in self.exposures]
            part = self._exposing(part, self.exposures)
        if prefix_taint and (part.held or part.effect.rank < Effect.UNKNOWN.rank):
            rule = f"sets {prefix_taint} for the command"
            part = replace(part, effect=Effect.UNKNOWN, rule=rule, held=False, installs=False)
        if prefix_taint or prefix_loads:
            part = replace(part, enclosed=False)
        # A prefix on a special builtin can persist in a POSIX shell.
        for name in prefix_names:
            st.vars.pop(name, None)
        self._add(parts, st, part)
        return self._settle(parts, start, stage, output, inputs, st)

    def _loads(self, name: str, value: Arg | None, st: _State) -> frozenset[str] | None:
        """The directories from which a variable makes Python load code, if all of them are in the
        workspace or temporary. None if the variable may do more than that."""
        if value is None or value.value is None or value.glob:
            return None
        if name == "PYTHONWARNINGS":
            return frozenset() if _WARNINGS.fullmatch(value.value) else None
        if name != "PYTHONPATH":
            return None
        out: set[str] = set()
        for entry in value.value.split(":"):
            paths = self._resolve(Arg(entry or ".", entry or "."), st)
            if paths is None or not all(self._inside(p) or self._in_temp(p) for p in paths):
                return None
            out |= set(paths)
        return frozenset(out)

    def _with_loaded(self, part: Part, why: str, name: str, directories: frozenset[str]) -> Part:
        """A command with a variable from `_loads`. Code that the sandbox holds anyway may load more
        code of the same kind. For any other command the variable has an unknown purpose."""
        if part.held or part.effect.rank >= Effect.UNKNOWN.rank:
            code = part.held
        else:
            code = part.script or _is_runner(part)
        if not code:
            if part.effect.rank < Effect.UNKNOWN.rank:
                part = replace(part, effect=Effect.UNKNOWN, rule=why)
            return part
        rule = part.rule if _is_runner(part) else f"runner: {part.rule}, with {name}"
        # What the text of a script says is not all that it does if it loads other modules.
        part = replace(part, script=False, rule=rule)
        return self._as_code(part, all(self._inside(d) for d in directories))

    @staticmethod
    def _as_code(part: Part, inside: bool) -> Part:
        """Code of the project, or code from a temporary directory."""
        worse = Effect.DESTRUCTIVE if part.effect == Effect.DESTRUCTIVE else Effect.WRITE
        if inside and not part.held:
            return replace(part, effect=worse)
        return replace(part, effect=strictest(worse, Effect.UNKNOWN), held=True)

    def _environment_python(self, name_arg: Arg, st: _State) -> str | None:
        """The interpreter that `.venv/bin/python` or `/tmp/env/bin/python3.12` stands for. Where the
        program itself comes from is the same place as that of the code it runs."""
        directory, base = posixpath.split(name_arg.value or "")
        name = _interpreter_name(base)
        if (
            name_arg.glob
            or name not in ("python", "python3")
            or name not in self.tables.interpreters
        ):
            return None
        paths = self._resolve(name_arg, st)
        if not paths:
            return None
        if all(self._inside(p) for p in paths):
            listed = (d for d in self.tables.tool_dirs if d.endswith("/bin"))
            return name if any(f"/{directory}".endswith(f"/{d}") for d in listed) else None
        return name if all(self._in_temp(p) for p in paths) and directory.endswith("/bin") else None

    def _by_environment(
        self, name: str, name_arg: Arg, args: list[Arg], st: _State, text: str
    ) -> Part:
        inside = self._locate([name_arg], st) == "inside"
        if _is_pip_install(args):
            self.key, self.once = "pip install", False
            rule = f"runner: {name} -m pip install"
            return Part(text, Effect.UNKNOWN, rule, held=True, installs=True)
        by_path = self.key, self.once
        self.key, self.once = _command_key(self.tables, name, args), False
        part = self._interpreter(name, self.tables.interpreters[name], args, st, text)
        if part.rule.endswith(_UNLISTED) and "-m pip" not in part.rule:
            # A package that is installed there.
            part = replace(part, rule=f"runner: {part.rule.removesuffix(_UNLISTED)}")
            return self._as_code(part, inside)
        if not part.held and part.effect.rank >= Effect.UNKNOWN.rank:
            self.key, self.once = by_path
            if part.effect == Effect.UNKNOWN:
                part = replace(part, rule=f"{part.rule}, and the command is given by path")
            return part
        rule = part.rule if _is_runner(part) else f"runner: {part.rule}"
        return self._as_code(replace(part, script=False, rule=rule), inside)

    def _note_command(self, name: str, args: list[Arg], st: _State, stdin_args: bool) -> None:
        """Work out the credentials a command shows, what it masks, and its key."""
        rules = self.rules.rules
        listed = next((a.value for a in args if not a.is_option), None) if name == "git" else None
        label = f"git {listed}" if listed else name
        exposures = self.rules.of_command(
            name,
            args,
            resolve=self._reader(st),
            outside=lambda arg: self._locate([arg], st, written=True) != "inside",
            unprotected=lambda arg: self._leaves_protection(arg, st),
            piped=st.piped,
            fed=self.fed if stdin_args else (),
        )
        mask = mask_of(name, args)
        for exposure in exposures:
            if mask == MASKS_ALL or (mask == MASKS_VALUES and exposure.keyed):
                if exposure.path:
                    self.masked.add(exposure.path)
            else:
                self.exposures.append(exposure)
        names: tuple[str, ...] = ()
        if name in _NAME_FILTERS and not any(not a.is_option for a in args):
            names = st.names
        elif name in ("ls", "echo", "printf") or (mask == MASKS_ALL and name != "wc"):
            shown = [e for a in args for e in self.rules.named(a, self._reader(st))]
            names = tuple(e.path for e in (*shown, *exposures) if e.path)
        self.stage = _Stage(
            Effect.READ,
            # With xargs the input is arguments, not text that the command filters.
            mask=None if stdin_args else mask,
            swallows=not stdin_args
            and name != "tee"
            and (name in rules.silent or label in rules.no_content),
            silent=name in rules.silent,
            names=names,
        )
        self._set_key(name, args, st, stdin_args)

    def _set_key(self, name: str, args: list[Arg], st: _State, stdin_args: bool) -> None:
        """The name of a command, and whether an answer about it can be remembered by that."""
        self.key, self.once = _command_key(self.tables, name, args), False
        if self.key is None or name in self.tables.remote:
            return  # `_service` names those
        tool = self.tables.tools.get(name)
        if tool is not None:
            # `AWS_PROFILE=prod aws ...`, an `export` before it, or a file that was sourced.
            moved = tool.variables.search(self.source) or (
                st.taint is not None and st.taint != "PATH was set"
            )
            remembered = None if stdin_args or moved else tool.name(name, args)
        else:
            remembered = _remembered_key(self.tables, name, args, self.key, stdin_args)
        if remembered is None or len(remembered) > MAX_KEY or "\n" in remembered:
            self.once = True
        else:
            self.key = remembered

    def _is_project_tool(self, name_arg: Arg, st: _State) -> bool:
        """`./node_modules/.bin/tsc` is what `npx tsc` runs. Only for tools that are a runner
        as a whole: `npm ci` gets the network by its name, which another program could take."""
        directory, base = posixpath.split(name_arg.value or "")
        return (
            (self.tables.commands.get(base) or {}).get("runner") is True
            and any(f"/{directory}".endswith(f"/{d}") for d in self.tables.tool_dirs)
            and self._starts_inside(name_arg, st)
        )

    def _starts_inside(self, name_arg: Arg, st: _State) -> bool:
        """Whether a program given by path can only be one of the workspace. After `cd server && x`
        on a line of its own the shell may still be where it was, since the `cd` may have failed.
        From there `../gradlew` is outside, but if no such file exists, nothing would start."""
        paths = None if name_arg.glob else self._resolve(name_arg, st)
        inside = [p for p in paths or () if self._inside(p)]
        return bool(inside) and all(p in inside or not self._may_exist(p) for p in paths or ())

    def _may_exist(self, path: str) -> bool:
        zones = self.config.zones
        return path in self.links or zones is None or zones.exists(path)

    def _argv(
        self, name_arg: Arg, args: list[Arg], st: _State, text: str, stdin_args: bool
    ) -> Part:
        """Classify a command given as name and arguments. May change `st` (cd, taint)."""
        tables = self.tables
        name = name_arg.value
        base_name = _interpreter_name(posixpath.basename(name or ""))
        if base_name not in tables.wrappers and not (base_name == "uv" and "run" in _values(args)):
            self._note_command(base_name, args, st, stdin_args)
        if name is None or name_arg.glob or name == "":
            st.vars.clear()
            self.key = None
            return Part(text, Effect.UNKNOWN, "command name is not literal")
        if "/" in name:
            directory, base = posixpath.split(name)
            if self._is_project_tool(name_arg, st):
                self.key, self.once = base, False
            elif base in _PROJECT_SCRIPTS and self._starts_inside(name_arg, st):
                pass  # named by its tasks
            elif directory not in tables.standard_dirs:
                python = None if stdin_args else self._environment_python(name_arg, st)
                self.key, self.once = name, False
                if not self._starts_inside(name_arg, st):
                    # Not a script of the project: the same rule as for a program by name.
                    words = _leading_words(args)
                    self.once = words is None or stdin_args
                    self.key = " ".join([name, *(words or ())])
                if _only_destroys(tables, base):
                    # `./node_modules/.bin/cdk deploy`
                    return self._entry(base, tables.commands[base], args, st, text, stdin_args)
                if python is not None:
                    return self._by_environment(python, name_arg, args, st, text)
                uses = (
                    (RepositoryUse(Effect.UNKNOWN, None),)
                    if self.config.repository_scope
                    and (
                        base == "git"
                        or tables.remote_services.get(base) in ("github", "huggingface")
                    )
                    else ()
                )
                return Part(text, Effect.UNKNOWN, "command given by path", repository_uses=uses)
            name = base
        if name == "git" and _sets_git_config(args):
            self.flags.add(GIT_CONFIG)
        if name == "harness" and [a.value for a in args[:2]] in _CONFIGURES:
            self.flags.add(CONFIGURATION)
        if name in tables.shell_state_commands:
            part = Part(text, Effect.UNKNOWN, f"{name} changes the shell")
            if name in ("eval", "trap") and args and not stdin_args:
                # A literal command line is at least what it says.
                words = args if name == "eval" else args[:1]
                if all(a.value is not None and not a.glob for a in words):
                    script = " ".join(a.value for a in words)
                    inner = self._inner(script, st)
                    self._take_over(inner)
                    worst = strictest(*(p.effect for p in inner))
                    if worst == Effect.DESTRUCTIVE:
                        deciding = next(p for p in inner if p.effect == worst)
                        part = Part(text, worst, f"{name}: {deciding.rule}", confined=False)
                    remote = _together(inner)
                    if remote is not None:
                        part = replace(part, remote=remote.unclear(part.rule))
                    part = replace(part, repository_uses=_repository_uses(inner))
            st.taint = st.taint or f"`{name}`"
            st.dirs = None
            st.vars.clear()
            return part
        if name in ("let", "shopt", "unset", "export", "declare", "local", "readonly", "typeset"):
            st.vars.clear()
            st.track_assignments = False
        if name in _ASSIGNING_BUILTINS:
            if name != "printf" or any(
                arg.value is None or arg.value.startswith("-v") for arg in args
            ):
                st.vars.clear()
            for arg in args:
                if arg.value is None:
                    continue
                st.vars.pop(arg.value, None)
                if self._taints(arg.value):
                    st.taint = st.taint or f"{arg.value} was set"
                    self.key = None
                    return Part(text, Effect.UNKNOWN, f"sets {arg.value}")
        if stdin_args and (name in tables.shells or name in tables.interpreters):
            if name in tables.interpreters:
                part = self._interpreter(name, tables.interpreters[name], args, st, text)
                if part.effect == Effect.DESTRUCTIVE:
                    return part
            return Part(text, Effect.UNKNOWN, f"{name} with arguments the line does not show")
        if name == "cd":
            return self._cd(args, st, text)
        if name == "uv" and args and args[0].value == "run" and "uv run" in tables.wrappers:
            spec = tables.wrappers["uv run"]
            return self._wrapper("uv run", spec, args[1:], st, text, stdin_args)
        if name in tables.wrappers:
            return self._wrapper(name, tables.wrappers[name], args, st, text, stdin_args)
        if name in tables.shells:
            return self._shell(name, args, st, text)
        interpreter = _interpreter_name(name)
        if interpreter in tables.interpreters:
            return self._interpreter(interpreter, tables.interpreters[interpreter], args, st, text)
        if name == "sqlite3" and self.config.look is not None and not stdin_args:
            return self._sqlite(args, st, text)
        if name == "sed":
            return self._sed(args, st, text, stdin_args)
        if name == "find":
            return self._find(args, st, text)
        if name == "curl":
            return self._curl(args, st, text, stdin_args)
        if name == "setsid" and self.config.services is not None:
            part = self._wrapper("setsid", _SETSID, args, st, text, stdin_args)
            # A server of the project, left running: the usual reason for `setsid`.
            starts = part.effect == Effect.WRITE and _is_runner(part) and not part.installs
            return replace(part, enclosed=True) if starts else part
        if name == "pkill" and self.config.services is not None and not stdin_args:
            if spares_harness(args):
                return Part(text, Effect.UNKNOWN, "pkill in the container", enclosed=True)
            return Part(text, Effect.UNKNOWN, "pkill may stop what keeps the container running")
        if name == "psql":
            return self._psql(args, text, stdin_args)
        if name == "ps":
            if not stdin_args and _ps_is_read(args):
                return Part(text, Effect.READ, "ps")
            return Part(text, Effect.UNKNOWN, "ps: may show the environment of programs")
        if name == "dd":
            return self._dd(args, st, text)
        if name in tables.remote:
            return self._service(tables.remote[name], args, st, text, stdin_args)
        entry = tables.commands.get("mkfs" if name.startswith("mkfs.") else name)
        if entry is None:
            uses = (
                (RepositoryUse(Effect.UNKNOWN, None),)
                if self.config.repository_scope
                and tables.remote_services.get(name) in ("github", "huggingface")
                else ()
            )
            return Part(text, Effect.UNKNOWN, f"{name} is not in the tables", repository_uses=uses)
        part = self._entry(name, entry, args, st, text, stdin_args)
        launched = _launched(name, args)
        if launched is not None and _only_destroys(tables, launched.program):
            entry = tables.commands[launched.program]
            inner = self._entry(launched.program, entry, launched.args, st, text, stdin_args)
            if inner.effect.rank > part.effect.rank:
                return inner
        if name == "git" and part.rule.startswith("git push") and not stdin_args:
            push = self._push(args, st)
            if push.address and push.address != push.origin:
                self.once = True  # `always` for a push to `origin` does not cover another address
            part = replace(part, push=push)
        if self.config.repository_scope and name == "git":
            part = replace(
                part, repository_uses=self._git_repositories(args, st, part.effect, stdin_args)
            )
        return part

    def _service(
        self, tool: RemoteProgram, args: list[Arg], st: _State, text: str, stdin_args: bool
    ) -> Part:
        """A command of a program that a plugin describes."""
        use = tool.judge(args)
        moved = tool.names_variable(self.source)
        if stdin_args:
            use = use.unclear(f"{tool.program} with arguments the line does not show")
        elif moved or self.assigns:
            # `GH_HOST=...`, or one that every program heeds (`HTTPS_PROXY`, `PAGER`).
            use = use.unclear(f"{tool.program} in a line that sets variables")
        elif st.taint is not None:
            use = use.unclear(f"{tool.program}, after {st.taint}")
        name = use.name
        if stdin_args or moved or (st.taint is not None and st.taint != "PATH was set"):
            name = None
        if name is None or len(name) > MAX_KEY or "\n" in name:
            self.key, self.once = tool.program, True
        else:
            self.key, self.once = name, False
        if use.secret:
            hint = use.hint or "Do not print logins: they would go to the model provider."
            # Even into a file or a count: nothing needs the login but the program itself.
            shown = Exposure(f"the login of {tool.program}", False, hint, sent=True)
            self.exposures.append(shown)
        confined, rule = None, use.rule
        if use.paths:
            targets = [Arg(p, p) for p in use.paths]
            confined, here, why = self._targets(targets, st, Effect.WRITE, use.rule, False)
            if here != Effect.WRITE:
                use, rule = replace(use, here=here), why
        effect = strictest(use.effect, use.here or Effect.READ)
        repository_uses = ()
        if self.config.repository_scope:
            service = self.tables.remote_services.get(tool.program)
            if service == "github":
                repository_uses = self._github_repositories(
                    use, st, stdin_args or moved or self.assigns
                )
            elif service == "huggingface":
                repository_uses = self._huggingface_repositories(
                    use, st, stdin_args or moved or self.assigns
                )
        return Part(
            text, effect, rule, confined=confined, remote=use, repository_uses=repository_uses
        )

    def _dd(self, args: list[Arg], st: _State, text: str) -> Part:
        """`dd` is not known to be harmless, and destroys what it writes to elsewhere."""
        for arg in args:
            if arg.value is None or not arg.value.startswith("of="):
                continue
            path = arg.value[3:]
            target = replace(arg, text=path, value=path)
            if not path or self._is_null_target(path):
                continue
            where = self._locate([target], st, written=True)
            self._note_protected([target], st)
            if where == "outside":
                return Part(
                    text, Effect.DESTRUCTIVE, "dd: target outside the workspace", confined=False
                )
        return Part(text, Effect.UNKNOWN, "dd is not in the tables")

    def _curl(self, args: list[Arg], st: _State, text: str, stdin_args: bool) -> Part:
        """By the host that it talks to. This machine: a read, or a write if it sends something, as a
        program of the project could do as well. A package repository, only getting something: a
        lookup, which the gateway holds to that, also behind a redirect. Any other: `unknown`, and
        an answer is remembered for this host."""
        services = self.config.services
        request = (
            None
            if stdin_args or is_redirected(self.source)
            else read_request(args, services or frozenset())
        )
        # Without a name that says where it goes, an answer is for this command alone.
        self.key, self.once = "curl", True
        if request is None:
            return Part(text, Effect.UNKNOWN, "curl: the line does not show all that it does")
        if request.writes and self._locate(list(request.writes), st, written=True) != "temp":
            return Part(text, Effect.UNKNOWN, "curl writes a file outside /tmp")
        # In a container a redirect leads to the same network, or to the broker with its own list.
        stays = not request.follows or services is not None
        if request.local and not request.hosts and stays:
            self.key, self.once = LOCAL_CURL, False
            changes = request.writes or not request.only_gets
            effect = Effect.WRITE if changes else Effect.READ
            return Part(text, effect, LOCAL_CURL, ports=request.ports)
        if request.name is not None:
            self.key, self.once = request.name, False
        gateway_read = (
            not request.local
            and request.only_gets
            and request.secure
            and not request.insecure
            and request.literal
        )
        lookup = gateway_read and all(host in self.tables.repositories for host in request.hosts)
        repository_uses = ()
        if self.config.repository_scope:
            urls = [a.value for a in args if a.value and "://" in a.value]
            repository_uses = curl_repository_uses(urls, only_gets=request.only_gets)
        return Part(
            text,
            Effect.UNKNOWN,
            "curl uses the network",
            lookup=lookup,
            hosts=request.hosts,
            gateway_read=gateway_read,
            repository_uses=repository_uses,
        )

    def _psql(self, args: list[Arg], text: str, stdin_args: bool) -> Part:
        services = self.config.services
        script = self.stdin[1] if self.stdin is not None else None
        if services is None or stdin_args or not only_connects(args, services, script):
            return Part(text, Effect.UNKNOWN, "psql is not in the tables")
        return Part(text, Effect.UNKNOWN, "psql uses a database server", enclosed=True)

    @staticmethod
    def _lookup(label: str, spec: dict, args: list[Arg], text: str, stdin_args: bool) -> Part:
        """A question to a package registry, if every word has the listed form. Another one could
        name an address, a directory or another registry. It is `unknown` like an installer: without
        the gateway it is a command that uses the network."""
        words = [a.value for a in args if not a.is_option]
        clear = not stdin_args and all(a.value is not None and not a.glob for a in args)
        clear = clear and all(a.value in spec["options"] for a in args if a.is_option)
        listed = (
            clear
            and (bool(words) or bool(spec.get("bare")))
            and all(re.fullmatch(spec["first"], w) for w in words[:1])
            and all(re.fullmatch(spec["others"], w) for w in words[1:])
        )
        return Part(text, Effect.UNKNOWN, f"{label} uses the network", lookup=listed)

    @staticmethod
    def _tasks(label: str, entry: dict, args: list[Arg], text: str, stdin_args: bool) -> Part:
        """A build tool whose words are all tasks (`gradle clean test`). Every one has to be in the
        list, and every option too: others name another build, or a task may publish."""
        tasks, unlisted = _task_words(entry, args)
        if stdin_args:
            return Part(text, Effect.UNKNOWN, f"{label} with arguments the line does not show")
        if unlisted is not None:
            return Part(text, Effect.UNKNOWN, f"{label} {unlisted} is not in the tables")
        if not tasks:
            return Part(text, Effect.UNKNOWN, f"{label} without a task")
        for task in tasks:
            if not re.fullmatch(entry["tasks"], task):
                return Part(text, Effect.UNKNOWN, f"{label} {task} is not in the tables")
        return Part(text, Effect.WRITE, f"runner: {label}")

    def _entry(
        self, label: str, entry: dict, args: list[Arg], st: _State, text: str, stdin_args: bool
    ) -> Part:
        subcommands = entry.get("subcommands")
        base = entry.get("effect")
        if subcommands:
            rest = list(args)
            skip = set(entry.get("skip_options") or ())
            while rest and rest[0].value in skip:
                rest.pop(0)
            first = rest[0] if rest else None
            if first is not None and first.value in subcommands:
                return self._entry(
                    f"{label} {first.value}",
                    subcommands[first.value],
                    rest[1:],
                    st,
                    text,
                    stdin_args,
                )
            if first is None and not stdin_args:
                pass  # the bare command: its own effect
            elif first is not None and first.value is not None and first.is_option and base:
                if label == "git":
                    return Part(text, Effect.UNKNOWN, f"git option {first.value}")
            elif "default" in entry and first is not None and first.value is not None:
                base = entry["default"]
            else:
                shown = first.value if first is not None and first.value else "..."
                return Part(text, Effect.UNKNOWN, f"{label} {shown} is not in the tables")
            if base is None:
                return Part(text, Effect.UNKNOWN, f"{label} without a listed subcommand")
            args = rest

        if len(args) == 1 and not stdin_args and args[0].value in (entry.get("read_options") or ()):
            return Part(text, Effect.READ, f"{label} {args[0].value}")
        if "tasks" in entry:
            return self._tasks(label, entry, args, text, stdin_args)
        if "lookup" in entry:
            return self._lookup(label, entry["lookup"], args, text, stdin_args)
        installs = bool(entry.get("installs"))
        if installs or entry.get("runner"):
            effect, rule = Effect.WRITE, f"runner: {label}"
        else:
            effect, rule = Effect(base), label

        def raise_to(new: str, why: str) -> None:
            nonlocal effect, rule
            if Effect(new).rank > effect.rank:
                effect, rule = Effect(new), why

        options, positionals = _split_options(args)
        if not args and not stdin_args and "no_args" in entry:
            raise_to(entry["no_args"], f"{label} without arguments")
        for key, new in (entry.get("options") or {}).items():
            if any(_option_matches(key, a.value) for a in options if a.value is not None):
                raise_to(new, f"{label} {key}")
        for pattern, new in (entry.get("patterns") or {}).items():
            if any(a.value is not None and re.search(pattern, a.value) for a in args):
                raise_to(new, f"{label}: argument matches {pattern}")
        if entry.get("literal_args") and any(a.value is None for a in args):
            raise_to("unknown", f"{label}: argument is not literal")
        if positionals and "with_args" in entry:
            raise_to(entry["with_args"], f"{label} with an argument")
        if "max_args" in entry and (len(positionals) > entry["max_args"] or stdin_args):
            raise_to("unknown", f"{label}: more than {entry['max_args']} arguments")
        depends_on_args = any(k in entry for k in ("options", "patterns", "with_args", "max_args"))
        unseen = [a for a in args if a.value is None]
        if unseen and "patterns" in entry:
            raise_to("unknown", f"{label}: argument is not literal")
        if "max_args" in entry and any(not a.quoted for a in unseen):
            raise_to("unknown", f"{label}: more than {entry['max_args']} arguments")
        if depends_on_args and (stdin_args or any(a.may_expand_to_option for a in args)):
            raise_to("unknown", f"{label}: an argument may hide an option")

        if installs and effect == Effect.WRITE and not stdin_args:
            return Part(text, Effect.UNKNOWN, rule, held=True, installs=True)
        confined, ephemeral = None, False
        if entry.get("paths"):
            targets = positionals[-1:] if entry["paths"] == "last" else positionals
            before = effect
            if entry.get("links") == "itself":
                targets = [replace(a, itself=True) for a in targets]
                if entry.get("zones") == "moves" and self._leads_to_directory(targets, st):
                    targets[-1] = replace(targets[-1], itself=False)  # it goes into it
            confined, effect, rule = self._targets(targets, st, effect, rule, stdin_args)
            zones = entry.get("zones")
            if stdin_args:
                pass  # targets that the line does not show
            elif zones == "free" and self._all_ephemeral(targets, st):
                # An option may have made it worse than the command is.
                if before == Effect(base) and effect in (Effect.WRITE, Effect.DESTRUCTIVE):
                    ephemeral, effect = True, Effect.WRITE
                    rule = rule if "temporary" in rule else f"{label}: can be made again"
            elif zones == "moves" and effect == Effect.WRITE and self._takes_away(targets, st):
                effect, rule = Effect.DESTRUCTIVE, f"{label}: {_TO_EPHEMERAL}"
            if label == "ln":
                self._note_links(args, st)
        return Part(text, effect, rule, confined=confined, ephemeral=ephemeral)

    def _all_ephemeral(self, targets: list[Arg], st: _State) -> bool:
        zones = self.config.zones
        if zones is None or not targets:
            return False
        for arg in targets:
            paths = self._places(arg, st)
            # `build/*/` goes through every link that is there when it runs.
            if not paths or (arg.glob and (arg.value or "").endswith("/")):
                return False
            if not all(zones.is_ephemeral(p) for p in paths):
                return False
        return True

    def _is_ephemeral(self, path: str) -> bool:
        if not self._inside(path) and self._in_temp(path):
            return True
        return self.config.zones is not None and self.config.zones.is_ephemeral(path)

    def _leads_to_directory(self, targets: list[Arg], st: _State) -> bool:
        """Whether the last target is a directory or a link to one."""
        paths = self._resolve(targets[-1], st) if targets else None
        return any(p in self.links or self._is_directory(p) for p in paths or ())

    def _only_links(self, targets: list[Arg], st: _State) -> bool:
        """Whether only symbolic links are removed, and what may go anyway."""
        found = False
        for arg in targets:
            for path in self._places(arg, st) or ("",):
                if arg.itself and self._names_link(arg) and self._is_link(path):
                    found = True
                elif not path or not self._is_ephemeral(path):
                    return False
        return found

    @staticmethod
    def _names_link(arg: Arg) -> bool:
        return not arg.glob and not (arg.value or "").endswith("/")

    def _takes_away(self, targets: list[Arg], st: _State) -> bool:
        """Whether a move takes something to a place where the next command may delete it."""
        resolved = [self._places(arg, st) or [] for arg in targets]
        # Also the temporary directory itself, which `_in_temp` leaves out.
        temp = self.temp_dirs
        if len(resolved) < 2 or not any(p in temp or self._is_ephemeral(p) for p in resolved[-1]):
            return False
        # Nothing is lost with a link.
        return not all(
            self._is_ephemeral(p) or (self._names_link(arg) and self._is_link(p))
            for arg, paths in zip(targets[:-1], resolved[:-1], strict=True)
            for p in paths
        )

    def _targets(
        self, targets: list[Arg], st: _State, effect: Effect, rule: str, stdin_args: bool
    ) -> tuple[bool, Effect, str]:
        """Apply the path rule to write or delete targets."""
        where = self._locate(targets, st, written=True)
        self._note_protected(targets, st)
        if where != "outside" and (stdin_args or not targets):
            where = "unresolved"
        if where == "outside":
            return False, Effect.DESTRUCTIVE, f"{rule}: target outside the workspace"
        if where == "unresolved":
            if effect == Effect.WRITE:
                return False, Effect.UNKNOWN, f"{rule}: target is not literal"
            return False, effect, rule
        # Temporary files are not inside the workspace, and nothing there is work that can be
        # lost: deleting them is an ordinary write. Only if all targets are there.
        if where == "temp" and effect == Effect.DESTRUCTIVE and self._all_temp(targets, st):
            return False, Effect.WRITE, f"{rule}: temporary files"
        if effect == Effect.DESTRUCTIVE and self._only_links(targets, st):
            return where == "inside", Effect.WRITE, f"{rule}: a symbolic link, not what it names"
        return where == "inside", effect, rule

    # --- commands with their own logic ---------------------------------------------------

    def _cd(self, args: list[Arg], st: _State, text: str) -> Part:
        _, positionals = _split_options(args)
        target = positionals[0] if positionals else Arg("~", self.config.home)
        new: frozenset[str] | None = None
        if len(positionals) <= 1 and target.value not in (None, "-") and not target.glob:
            paths = self._resolve(target, st)
            if paths is not None:
                new = frozenset(paths)
        if new is None:
            st.dirs = None
        elif st.cd_adds:
            st.dirs = _union(st.dirs, new)
        else:
            st.dirs = new
        return Part(text, Effect.READ, "cd")

    def _wrapper(
        self, label: str, spec: dict, args: list[Arg], st: _State, text: str, stdin_args: bool
    ) -> Part:
        floor = spec.get("floor")
        value_options = set(spec.get("value_options") or ())
        unknown_options = set(spec.get("unknown_options") or ())
        rest = list(args)
        if rest and rest[0].value in set(spec.get("read_options") or ()):
            return Part(text, Effect.READ, f"{label} {rest[0].value}")
        tainted = None
        loaded: dict[str, frozenset[str]] = {}
        while rest:
            arg = rest[0]
            if arg.value is None:
                break
            if arg.value == "--":
                rest.pop(0)
                break
            if arg.is_option:
                key = arg.value.split("=", 1)[0]
                unknown = _wrapper_option(arg.value, unknown_options, value_options)
                if unknown is not None:
                    return Part(text, Effect.UNKNOWN, f"{label} {unknown}")
                rest.pop(0)
                if key in value_options and "=" not in arg.value and rest:
                    rest.pop(0)
                continue
            if spec.get("assignments") and re.match(r"\w+=", arg.value):
                name = arg.value.split("=", 1)[0]
                if self._taints(name):
                    value = arg.value.split("=", 1)[1]
                    loads = None if arg.glob else self._loads(name, Arg(value, value), st)
                    if loads is None:
                        tainted = name
                    else:
                        loaded[name] = loads
                        self.python_path |= loads
                rest.pop(0)
                continue
            break
        for _ in range(spec.get("skip", 0)):
            if rest:
                rest.pop(0)
        if not rest:
            self.key, self.once = label, False
            if label == "env":
                self.exposures.append(environment_exposure())
            if "empty" in spec:
                return Part(text, Effect(spec["empty"]), label)
            effect = strictest(Effect.UNKNOWN, Effect(floor or "read"))
            return Part(text, effect, f"{label} without a command")
        stdin_args = stdin_args or bool(spec.get("stdin_args"))
        inner = self._argv(rest[0], rest[1:], st, text, stdin_args=stdin_args)
        for name, directories in loaded.items():
            inner = self._with_loaded(inner, f"sets {name}", name, directories)
        if label not in _TRANSPARENT_WRAPPERS | {"setsid"} and self.key:
            self.key = f"{label} {self.key}"
        effect, rule, confined = inner.effect, f"{label}: {inner.rule}", inner.confined
        if spec.get("keep_unlisted") and not stdin_args:
            # An entry point or a script of the project: its code is in the workspace.
            by_path = inner.rule == "command given by path" and not rest[0].glob
            if inner.rule.endswith("is not in the tables") and "/" not in (rest[0].value or "/"):
                effect, rule = Effect.WRITE, f"runner: {label}"
            elif by_path and self._locate([rest[0]], st) == "inside":
                effect, rule = Effect.WRITE, f"runner: {label} FILE"
        if tainted and (inner.held or effect.rank < Effect.UNKNOWN.rank):
            effect, rule = Effect.UNKNOWN, f"{label} sets {tainted}"
            inner = replace(inner, held=False, installs=False)
        if floor and Effect(floor).rank > effect.rank:
            effect, rule = Effect(floor), f"{label}: {inner.rule}" if floor != "write" else rule
        if inner.script and label == "env" and args[0] is not rest[0] and args[0].is_option:
            # `env -i` would take away what the sandbox sets for scripts.
            effect, rule = Effect.UNKNOWN, f"{label} {args[0].value}: {inner.rule}"
        before = {a.value for a in args[: len(args) - len(rest)]}
        plain = label in ("timeout", "nohup", "setsid") or (
            label == "uv run" and before <= _UV_ADDS_NOTHING
        )
        if not plain or tainted or loaded:
            inner = replace(inner, enclosed=False)
        remote = inner.remote
        if remote is not None and effect.rank >= Effect.UNKNOWN.rank and effect != inner.effect:
            remote = replace(remote, effect=strictest(remote.effect, effect))
        return replace(inner, text=text, effect=effect, rule=rule, confined=confined, remote=remote)

    def _shell(self, name: str, args: list[Arg], st: _State, text: str) -> Part:
        self.key = None
        for i, arg in enumerate(args):
            if arg.value is None or not arg.is_option:
                break
            if re.fullmatch(r"-[a-z]*c[a-z]*", arg.value):
                script = args[i + 1] if i + 1 < len(args) else None
                if script is None or script.value is None:
                    return Part(text, Effect.UNKNOWN, f"{name} -c: command line is not literal")
                # The child may have a different environment (prefix assignments, env -i),
                # and ordinary shell variables are not inherited.
                inside = st.copy()
                inside.vars.clear()
                inner = self._inner(script.value, inside)
                self._take_over(inner)
                effect = strictest(*(p.effect for p in inner))
                deciding = next((p for p in inner if p.effect == effect), None)
                rule = f"{name} -c: {deciding.rule}" if deciding else f"{name} -c"
                confined = None
                if any(p.confined is False for p in inner):
                    confined = False
                elif any(p.confined for p in inner):
                    confined = True
                script = any(p.script for p in inner)
                if script and any(not p.script and p.effect != Effect.READ for p in inner):
                    effect = strictest(effect, Effect.UNKNOWN)
                    rule = f"{name} -c: a script next to other commands"
                return Part(
                    text,
                    effect,
                    rule,
                    confined=confined,
                    script=script,
                    needs_writing=any(p.needs_writing for p in inner),
                    unnamed_file=any(p.unnamed_file for p in inner),
                    remote=_together(inner),
                    repository_uses=_repository_uses(inner),
                )
        return Part(text, Effect.UNKNOWN, f"{name} runs a script the command line does not show")

    def _interpreter(self, name: str, spec: dict, args: list[Arg], st: _State, text: str) -> Part:
        skip = set(spec.get("skip_options") or ())
        rest = list(args)
        while rest and rest[0].value is not None and not rest[0].glob:
            if rest[0].value in skip:
                rest.pop(0)
            elif name != "node" and (used := _warning_option(rest)):
                del rest[:used]
            else:
                break
        stdin_code = self.stdin
        if stdin_code is not None and stdin_code[0]:
            rest.append(Arg("-", "-"))
        if not rest or rest[0].value == "-":
            rule = f"{name} reads code from standard input"
            if stdin_code is None:
                return Part(text, Effect.UNKNOWN, rule)
            # Node counts the `-` as an argument of the script, Python does not.
            argv = rest if name == "node" else rest[1:]
            return self._script(name, rule, stdin_code[1], argv, st, text)
        first = rest[0]
        if first.value is None:
            return Part(text, Effect.UNKNOWN, f"{name}: argument is not literal")
        if len(args) == 1 and first.value in set(spec.get("read_options") or ()):
            return Part(text, Effect.READ, f"{name} {first.value}")
        if first.value in set(spec.get("inline") or ()):
            rule = f"{name} {first.value}: inline code"
            code = _shown_code(rest[1]) if len(rest) > 1 else None
            if code is None:
                return Part(text, Effect.UNKNOWN, rule)
            return self._script(name, rule, code, rest[2:], st, text)
        if first.value == "-m" and spec.get("modules"):
            module = rest[1].value if len(rest) > 1 else None
            if module == "venv":
                problem = self._venv_problem(rest[2:], st)
                if problem:
                    return Part(text, Effect.UNKNOWN, f"{name} -m venv {problem}")
            if module == "pip" and len(rest) > 2 and rest[2].value in _PIP_LOOKS:
                self.key, self.once = f"pip {rest[2].value.lstrip('-')}", False
                return Part(text, Effect.WRITE, f"runner: {name} -m pip {rest[2].value}")
            if module == "json.tool" and self.config.services is not None:
                part = self._json_tool(name, rest[2:], st, text)
                if part is not None:
                    return part
            if module in spec["modules"]:
                return Part(text, Effect.WRITE, f"runner: {name} -m {module}")
            found = self._finds(module.split(".")[0], st) if module else None
            if found is not None:
                part = Part(text, Effect.WRITE, f"runner: {name} -m {module}")
                return self._as_code(part, found == "inside")
            return Part(text, Effect.UNKNOWN, f"{name} -m {module or '...'}{_UNLISTED}")
        if first.is_option:
            return Part(text, Effect.UNKNOWN, f"{name} {first.value}")
        if not first.glob and self._locate([first], st) == "inside":
            return Part(text, Effect.WRITE, f"runner: {name} FILE")
        if not first.glob and self._all_temp([first], st):
            return Part(text, Effect.UNKNOWN, f"runner: {name} FILE below /tmp", held=True)
        return Part(text, Effect.UNKNOWN, f"{name}: file is not a literal path in the workspace")

    def _json_tool(self, name: str, args: list[Arg], st: _State, text: str) -> Part | None:
        """`python -m json.tool` that only prints: a second file name is where it writes."""
        look = self.config.look
        files = [a for a in args if a.value not in _JSON_TOOL_FLAGS]
        if look is None or st.dirs is None or len(files) > 1:
            return None
        if any(a.value is None or a.glob or a.is_option for a in files):
            return None
        # `-m` looks in the current directory first.
        if any(look.shadowed(d, ("json",)) for d in st.dirs) or self.python_path:
            return None
        if self._script_reads(tuple(known(a.value) for a in files if a.value != "-"), st):
            return None
        return Part(text, Effect.READ, f"{name} -m json.tool")

    def _venv_problem(self, args: list[Arg], st: _State) -> str | None:
        """Why `python -m venv` may do more than make an environment here or below /tmp."""
        if any(a.value is None or a.value.startswith("--cl") for a in args):
            return "may empty a directory"
        places = [a for a in args if not a.is_option]
        if all(self._locate([a], st) in ("inside", "temp") for a in places):
            return None
        return "writes outside the workspace"

    def _push(self, args: list[Arg], st: _State) -> Push:
        """Where `git push` goes, with the address if the directory and the options tell it."""
        rest, directories, known = list(args), st.dirs, True
        while rest and rest[0].value != "push":
            option = rest.pop(0)
            if option.value == "-C" and rest:
                paths = self._resolve(rest.pop(0), st)
                directories = frozenset(paths) if paths else None
            else:
                known = False  # `-c remote.origin.url=...`, `--git-dir`
        name = None
        rest = rest[1:]
        while rest:
            arg = rest.pop(0)
            if arg.value in ("-o", "--push-option", "--receive-pack", "--exec"):
                rest = rest[1:]
            elif arg.value is not None and arg.value.startswith("--repo"):
                known = False
            elif arg.value is None or not arg.is_option:
                if arg.value is None or arg.glob:
                    return Push()
                name = arg.value
                break
        look = self.config.look
        if not known or look is None or not directories or len(directories) != 1:
            return Push(name)
        return look.push_target(next(iter(directories)), name)

    def _git_repositories(
        self, args: list[Arg], st: _State, effect: Effect, unreliable: bool
    ) -> tuple[RepositoryUse, ...]:
        directories = st.dirs
        rest = list(args)
        while rest and rest[0].value in self.tables.commands["git"]["skip_options"]:
            rest.pop(0)
        if len(rest) >= 2 and rest[0].value == "-C":
            directories = frozenset(self._resolve(rest[1], st) or ())
            rest = rest[2:]
        if not rest or rest[0].value in ("--version", "--help"):
            return ()
        directory = next(iter(directories)) if directories and len(directories) == 1 else None
        words = [arg.value if not arg.glob else None for arg in rest]
        if unreliable or st.taint or self.assigns:
            directory = None
        return git_repository_uses(directory, words, effect)

    def _github_repositories(
        self, use: RemoteUse, st: _State, unreliable: bool
    ) -> tuple[RepositoryUse, ...]:
        if use.command in ("auth status", "auth token"):
            return ()
        unknown = (RepositoryUse(use.effect, None),)
        if unreliable or st.taint or not use.arguments_known or "hostname" in use.given:
            return unknown
        values = dict(use.values)
        if use.command in ("repo fork", "repo rename", "pr checkout"):
            return unknown  # may affect a second repository that the command does not identify
        if use.command == "pr create":
            heads = values.get("head", ())
            if len(heads) != 1 or ":" in heads[0]:
                return (
                    unknown  # the client may push to a fork without a branch in the same repository
                )
        if use.command == "api":
            endpoint = next(iter(values.get("endpoint", ())), "")
            if "%" in endpoint.partition("?")[0]:
                return unknown
        if os.environ.get("GH_HOST", GITHUB).lower() != GITHUB:
            return unknown
        if use.repos:
            return tuple(
                RepositoryUse(use.effect, Repository.parse(GITHUB, repo)) for repo in use.repos
            )
        group, _, subcommand = (use.command or "").partition(" ")
        if group == "repo":
            explicit = next(
                iter(values.get("which") or values.get("words") or values.get("name") or ()), ""
            )
            if explicit:
                target = Repository.parse(GITHUB, explicit) or parse_address(explicit)
                return (RepositoryUse(use.effect, target),)
            if subcommand not in ("view", "sync", "edit", "archive", "delete"):
                return unknown
        elif group not in (
            "pr",
            "issue",
            "run",
            "workflow",
            "release",
            "label",
            "cache",
            "variable",
            "secret",
            "ruleset",
        ):
            return unknown
        if use.effect == Effect.UNKNOWN:
            return unknown
        if override := os.environ.get("GH_REPO"):
            return (RepositoryUse(use.effect, Repository.parse(GITHUB, override)),)
        dirs = st.dirs
        if self.config.github_origin and dirs == {self.workspace}:
            return (RepositoryUse(use.effect, Repository.parse(GITHUB, self.config.github_origin)),)
        targets = github_checkout_repos(next(iter(dirs))) if dirs and len(dirs) == 1 else ()
        return tuple(RepositoryUse(use.effect, target) for target in targets) or unknown

    def _huggingface_repositories(
        self, use: RemoteUse, st: _State, unreliable: bool
    ) -> tuple[RepositoryUse, ...]:
        if use.command in ("auth token", "auth whoami", "cache list", "cache ls", "cache verify"):
            return ()
        unknown = (RepositoryUse(use.effect, None),)
        if unreliable or st.taint or not use.arguments_known or os.environ.get("HF_ENDPOINT"):
            return unknown
        if use.command in ("repos duplicate", "repos move"):
            return unknown
        if use.repos:
            return tuple(
                RepositoryUse(use.effect, Repository.parse(HUGGINGFACE, repo)) for repo in use.repos
            )
        return unknown

    def _finds(self, module: str, st: _State) -> str | None:
        """Where Python finds a module, if it is code of the project or below /tmp."""
        look = self.config.look
        if look is None:
            return None
        for directory in (*sorted(self.python_path), *sorted(st.dirs or ())):
            if look.is_project_module(directory, module):
                return "inside"
            if self._inside(directory) or not self._in_temp(directory):
                continue
            if look.is_module(directory, module):
                return "temp"
        return None

    # --- scripts in the command line -------------------------------------------------------

    def _script(
        self, name: str, rule: str, code: str, args: list[Arg], st: _State, text: str
    ) -> Part:
        """Classify code by its text (`scripts.py`). `rule` says where the code is. In shadow
        mode the part also carries what effect_interpreter says about the same code."""
        part = self._script_verdict(name, rule, code, args, st, text)
        analysis = self.config.effects
        if analysis is None:
            return part
        argv = tuple(a.value if a.value is not None and not a.glob else None for a in args)
        cwd = next(iter(st.dirs)) if st.dirs is not None and len(st.dirs) == 1 else None
        zones = self.config.zones
        shadow = analysis(
            code,
            "node" if name == "node" else "python",
            argv,
            cwd,
            is_ephemeral=zones.is_ephemeral if zones is not None else self._in_temp,
        )
        if shadow is None:
            return part
        return replace(part, shadow=self._columns(shadow))

    def _columns(self, shadow: Shadow) -> Shadow:
        """Sensitive columns among the queries that effect_interpreter found, as the classifier
        checks them for its own analysis."""
        look = self.config.look
        if look is None or SECRET in shadow.flags:
            return shadow
        for database, note in shadow.queries:
            sql = note.removeprefix("sql: ")
            if sql == note or not os.path.exists(database):
                continue
            result = look.query(database, known(sql), self.config.scripts.databases)
            if result.sensitive:
                reason = f"it reads `{result.sensitive[0]}`"
                return replace(shadow, flags=shadow.flags | {SECRET}, reason=reason)
        return shadow

    def _script_verdict(
        self, name: str, rule: str, code: str, args: list[Arg], st: _State, text: str
    ) -> Part:
        look = self.config.look

        def unknown(reason: str) -> Part:
            return Part(text, Effect.UNKNOWN, f"{rule}, {reason}", enclosed=client)

        client = False
        if look is None:
            return Part(text, Effect.UNKNOWN, rule)
        where = name if self.stdin else rule.removesuffix(": inline code")
        argv: list[str | None] = []
        for arg in args:
            # How many words another one becomes is not known, so neither are those after it.
            clear = arg.value is not None and not arg.glob and None not in argv
            argv.append(arg.value if clear else None)
        temporary: set[str] = set()

        def finds(module: str) -> bool:
            found = self._finds(module, st)
            if found == "temp":
                temporary.add(module)
            return found is not None

        script = analyse(
            code,
            "javascript" if name == "node" else "python",
            tuple(argv),
            self.config.scripts,
            finds,
        )
        self.exposures += [
            variable_exposure(v) for v in script.variables if self.rules.rules.is_variable(v)
        ]
        if script.environment:
            self.exposures.append(environment_exposure())
        harm = self._harm(script, where, st, text)
        if harm is not None:
            return harm
        if script.client and self.config.services:
            # Here too the credential files that it names have to be noted.
            client = self._script_reads(script.reads, st) is None
        if name == "node" and any(a.may_expand_to_option or a.is_option for a in args):
            return unknown("an argument may be an option")
        if st.dirs is None:
            return unknown("the directory is not known")
        if script.reasons:
            return unknown(str(script.reasons[0]))
        if name != "node":
            for directory in sorted(st.dirs):
                shadow = look.shadowed(directory, script.modules)
                if shadow is not None:
                    return unknown(f"it would import `{shadow}` from the directory it runs in")
        self.unnamed_file = False
        problem = self._script_reads(script.reads, st)
        if problem is None and script.databases:
            problem = self._queries(script.databases, script.queries, st)
        if problem is not None:
            return unknown(problem)
        effect, shown, confined = Effect.READ, f"{where}: a script that only reads", None
        writes = [self._path_arg(t) for t in script.writes]
        writes = [w for w in writes if w.value is None or not self._is_null_target(w.value)]
        if writes:
            if any(w.glob for w in writes):
                return unknown("it writes files that its text does not name")
            label = f"{where}: a script that writes files"
            confined, effect, shown = self._targets(writes, st, Effect.WRITE, label, False)
        if script.project:
            imports = [self._path_arg(t) for t in script.imports]
            if self._locate(imports, st) != "inside":
                return unknown("it imports a file outside the workspace")
            if effect.rank <= Effect.WRITE.rank:
                effect, shown = Effect.WRITE, f"runner: {where} imports code of the project"
                if temporary:
                    effect, shown = Effect.UNKNOWN, f"runner: {where} imports code below /tmp"
        return Part(
            text,
            effect,
            shown,
            confined=confined,
            script=not script.project,
            needs_writing=self._need_writing(script.databases, st),
            unnamed_file=self.unnamed_file,
            held=bool(temporary) and effect == Effect.UNKNOWN,
            enclosed=client,
        )

    def _harm(self, script: Script, where: str, st: _State, text: str) -> Part | None:
        """What a script is known to delete, or to run that the shell would be asked about. None
        says nothing about the script."""
        inside = st.copy()
        if script.moves:
            inside.dirs = None
        found: list[Part] = []
        for deletion in script.deletions:
            label = f"{where}: line {deletion.line}: it calls `{deletion.function}`"
            # `os.truncate` empties the file behind a link, and `rmtree` stops at one.
            itself = "truncate" not in deletion.function
            target = [replace(self._path_arg(deletion.path), itself=itself)]
            confined, effect, label = self._targets(
                target, inside, Effect.DESTRUCTIVE, label, False
            )
            if effect == Effect.DESTRUCTIVE:
                found.append(Part(text, effect, label, confined=confined))
        for command in script.commands:
            harmful = [
                p
                for p in self._inner(command.text, inside)
                if p.effect == Effect.DESTRUCTIVE
                or p.flags
                or (p.remote is not None and p.remote.effect != Effect.READ)
            ]
            if harmful:
                self._take_over(harmful)
                worst = max(harmful, key=lambda p: p.severity)
                label = f"{where}: line {command.line}: it runs `{worst.text}`"
                effect = strictest(Effect.UNKNOWN, *(p.effect for p in harmful))
                found.append(
                    Part(
                        text,
                        effect,
                        label,
                        confined=False,
                        remote=_together(harmful),
                        repository_uses=_repository_uses(harmful),
                    )
                )
        return max(found, key=lambda p: p.severity, default=None)

    @staticmethod
    def _path_arg(path: Text) -> Arg:
        """A path in a script, as a word that names the same file."""
        value = path.value
        if value is None:
            return Arg("...", None)
        # `..` behind a link is not where the text says.
        value = posixpath.normpath(value) if value and ".." not in value.split("/") else value
        if value.startswith("-"):
            value = f"./{value}"  # not an option
        return Arg(value, value, path.glob)

    def _script_reads(self, reads: tuple[Text, ...], st: _State) -> str | None:
        """Note the credentials among the files that a script reads. The result says why the
        files are not known."""
        rules = self.rules.rules
        for path in reads:
            arg = self._path_arg(path)
            if arg.value is None:
                # `d + "/.env"` names a credential file, wherever it is.
                last, ending = path.pieces[-1] or "", path.ending
                sources = self.config.credentials.paths
                if (last and (rules.is_file(last) or rules.is_file(f"x{last}"))) or (
                    ending and any(p.lower().endswith(ending.lower()) for p in sources)
                ):
                    return f"it reads a file that ends in `{last}`, like a credential file"
                if ending is None and not self.config.hides_credentials:
                    return "it reads a file that its text does not name"
                self.unnamed_file |= ending is None
                continue
            found = self.rules.named(arg, self._reader(st))
            if path.hidden:
                # `Path.glob`: `*` matches a leading dot too.
                patterns = [
                    p.replace("**/", "*").lower() for p in self._resolve(arg, st, True) or ()
                ]
                found += [
                    self.rules.file(p, posixpath.basename(p))
                    for p in self.config.credentials.paths
                    if any(fnmatch.fnmatchcase(p.lower(), pattern) for pattern in patterns)
                ]
            self.exposures += found
        return None

    def _database_files(self, databases: tuple[Text, ...], st: _State) -> list[str] | None:
        """The files, if all of them are in the workspace or temporary."""
        out: list[str] = []
        for database in databases:
            arg = self._path_arg(database)
            paths = None if arg.glob or arg.value == ":memory:" else self._places(arg, st)
            if paths is None or not all(self._inside(p) or self._in_temp(p) for p in paths):
                return None
            out += paths
        return out

    def _queries(
        self, databases: tuple[Text, ...], queries: tuple[Text, ...], st: _State
    ) -> str | None:
        """Check what the queries do, and note the credentials that they read. Which query goes
        to which database is not known, so one of them has to fit."""
        look = self.config.look
        files = self._database_files(databases, st)
        if files is None or look is None:
            return "it opens a database that is not known to be one of the project"
        for database in databases:
            self.exposures += self.rules.named(self._path_arg(database), self._reader(st))
        for query in queries:
            results = [look.query(f, query, self.config.scripts.databases) for f in files]
            fitting = [r for r in results if not r.problem]
            if not fitting:
                return results[0].problem
            for column in dict.fromkeys(c for r in fitting for c in r.sensitive):
                hint = (
                    f"Name the columns that you need instead of `*`, without `{column}`, or ask "
                    "for `count(*)`."
                )
                self.exposures.append(Exposure(column, False, hint))
        return None

    def _need_writing(self, databases: tuple[Text, ...], st: _State) -> bool:
        look = self.config.look
        files = self._database_files(databases, st) or ()
        return look is not None and any(look.needs_writing(f) for f in files)

    def _sqlite(self, args: list[Arg], st: _State, text: str) -> Part:
        """`sqlite3 [OPTIONS] FILE "select ..."`."""
        rest = list(args)
        while rest and rest[0].value in _SQLITE_OPTIONS:
            rest.pop(0)
        if len(rest) < 2 or any(a.glob or a.value is None or a.is_option for a in rest):
            return Part(text, Effect.UNKNOWN, "sqlite3 without a file and a query that are literal")
        statements = [s for a in rest[1:] for s in split_statements(a.value or "")]
        # `.shell`, `.output`.
        if any(re.search(r"^\s*\.", a.value or "", re.MULTILINE) for a in rest[1:]):
            return Part(text, Effect.UNKNOWN, "sqlite3 with a command of its own")
        database = (known(rest[0].value or ""),)
        problem = self._queries(database, tuple(known(s) for s in statements), st)
        if problem is not None:
            return Part(text, Effect.UNKNOWN, f"sqlite3: {problem}")
        return Part(
            text,
            Effect.READ,
            "sqlite3: a query that only reads",
            script=True,
            needs_writing=self._need_writing(database, st),
        )

    def _sed(self, args: list[Arg], st: _State, text: str, stdin_args: bool) -> Part:
        if stdin_args or any(a.may_be_option for a in args):
            return Part(text, Effect.UNKNOWN, "sed: an argument may hide an option")
        scripts: list[str] = []
        files: list[Arg] = []
        in_place = False
        rest = list(args)
        while rest:
            arg = rest.pop(0)
            value = arg.value
            if value == "--":
                files += rest
                break
            if not arg.is_option:
                files.append(arg)
            elif value in ("-e", "--expression"):
                if not rest:
                    return Part(text, Effect.UNKNOWN, "sed -e without a script")
                scripts.append(rest.pop(0).value)
            elif value.startswith("--expression="):
                scripts.append(value.split("=", 1)[1])
            elif value == "--in-place" or value.startswith("--in-place="):
                in_place = True
            elif value.startswith("--"):
                if value not in ("--quiet", "--silent", "--regexp-extended", "--posix"):
                    return Part(text, Effect.UNKNOWN, f"sed {value}")
            else:
                letters = value[1:]
                if "i" in letters:
                    in_place = True
                    # BSD sed takes the backup suffix as the next word: `sed -i '' ...`.
                    if letters.endswith("i") and rest and rest[0].value == "":
                        rest.pop(0)
                    letters = letters.split("i", 1)[0]
                if set(letters) - set("nEru"):
                    return Part(text, Effect.UNKNOWN, f"sed {value}")
        if not scripts:
            if not files:
                return Part(text, Effect.UNKNOWN, "sed without a script")
            scripts.append(files.pop(0).value)
        for script in scripts:
            for command in re.split(r"\s*;\s*|\n", script.strip()):
                if command and not _SED_SAFE.fullmatch(command):
                    return Part(
                        text, Effect.UNKNOWN, f"sed script {command!r} is not in the tables"
                    )
        if not in_place:
            return Part(text, Effect.READ, "sed")
        confined, effect, rule = self._targets(files, st, Effect.WRITE, "sed -i", False)
        return Part(text, effect, rule, confined=confined)

    def _find(self, args: list[Arg], st: _State, text: str) -> Part:
        if any(a.may_be_option for a in args):
            return Part(text, Effect.UNKNOWN, "find: an argument may hide an option")
        starts: list[Arg] = []
        for arg in args:
            if arg.is_option or arg.value in ("(", "!", ")"):
                break
            starts.append(arg)
        effect, rule, confined = Effect.READ, "find", None
        # What the commands do that it runs, and what it does itself.
        inside: list[Part] = []
        own = Effect.READ
        origins = [(a.value, p) for a in starts for p in self._resolve(a, st, True) or ()]
        if not starts:
            origins = [(".", d) for d in sorted(st.dirs or ())]
        reached = self.rules.find_reaches(origins, args[len(starts) :])
        self.stage = replace(self.stage, names=reached)
        find_stage = self.stage
        if self._removes_caches([p for _, p in origins], args[len(starts) :]):
            rule = "find -exec rm: can be made again"
            return Part(text, Effect.WRITE, rule, confined=True, ephemeral=True)
        i = len(starts)
        while i < len(args):
            value = args[i].value
            i += 1
            if value in ("-exec", "-execdir", "-ok", "-okdir"):
                end = i
                while end < len(args) and args[end].value not in (";", "+"):
                    end += 1
                # `{}` stands for the files found: arguments the line does not show.
                found = any("{}" in (a.value or "") for a in args[i:end])
                inner_args = [a for a in args[i:end] if a.value != "{}"]
                i = end + 1
                if not inner_args:
                    return Part(text, Effect.UNKNOWN, f"find {value} without a command")
                self.fed = reached
                inner = self._argv(inner_args[0], inner_args[1:], st, text, stdin_args=found)
                self.stage, self.key = replace(find_stage, names=()), None
                if inner.script:
                    inner = replace(inner, effect=Effect.UNKNOWN, rule="runs a script")
                inside.append(inner)
                if inner.effect.rank > effect.rank:
                    effect, rule, confined = inner.effect, f"find {value}: {inner.rule}", False
            elif value == "-delete":
                # Without `-L`, which is not taken for a start, it does not go through a link.
                starts = [replace(a, itself=True) for a in starts]
                where = self._locate(starts, st, written=True) if starts else "unresolved"
                self._note_protected(starts, st)
                rule = "find -delete"
                if where == "outside":
                    rule += ": target outside the workspace"
                effect, confined = Effect.DESTRUCTIVE, where == "inside"
                if where == "temp" and self._all_temp(starts, st):
                    effect, rule = Effect.WRITE, "find -delete: temporary files"
                own = effect
            elif value in _FIND_WRITES:
                own = strictest(own, Effect.UNKNOWN)
                if Effect.UNKNOWN.rank > effect.rank:
                    effect, rule = Effect.UNKNOWN, f"find {value}"
        remote = _together([*inside, Part(text, own, "find")])
        return Part(
            text,
            effect,
            rule,
            confined=confined,
            remote=remote,
            repository_uses=_repository_uses(inside),
        )

    def _removes_caches(self, starts: list[str], tests: list[Arg]) -> bool:
        zones = self.config.zones
        if zones is None or not starts or any(a.value is None or a.glob for a in tests):
            return False
        match = _REMOVES_NAMED.fullmatch(" ".join(a.value for a in tests))
        return match is not None and all(zones.only_caches(s, match["name"]) for s in starts)


# `find . -type d -name __pycache__ -exec rm -rf {} +`, and no other test in it.
_REMOVES_NAMED = re.compile(
    r"(?:-type d )?-name (?P<name>[\w.]+) (?:-type d )?(?:-prune )?"
    r"-exec rm (?:-[rRf]+ )+\{\} [+;]"
)


def _together(parts: list[Part]) -> RemoteUse | None:
    """What the commands inside one do at services, and the rest of them here."""
    return together((p.remote for p in parts), (p.effect for p in parts if p.remote is None))


def _repository_uses(parts: list[Part]) -> tuple[RepositoryUse, ...]:
    return tuple(use for part in parts for use in part.repository_uses)


def _sets_variables(root: SgNode, harmless: Callable[[str], bool] = lambda _: False) -> bool:
    """Whether the line may set a variable for one of its commands: by an assignment that is not
    `harmless`, `env`, or a builtin that takes the name of one."""
    if any(not harmless(n.text()) for n in root.find_all(kind="variable_assignment")):
        return True
    for name in root.find_all(kind="command_name"):
        word = posixpath.basename(name.text().strip("'\""))
        if word == "printf" and not re.search(r"\s['\"]?-v", name.parent().text()):
            continue
        if word == "env" or word in _ASSIGNING_BUILTINS:
            return True
    # `for HTTPS_PROXY in ...`; the names that programs heed are in capitals.
    return any(re.match(r"for\s+[A-Z_]", n.text()) for n in root.find_all(kind="for_statement"))


def _union(a: frozenset[str] | None, b: frozenset[str] | None) -> frozenset[str] | None:
    if a is None or b is None:
        return None
    merged = a | b
    return merged if len(merged) <= MAX_DIRS else None


def _task_words(entry: dict, args: list[Arg]) -> tuple[list[str], str | None]:
    """The tasks of a build tool's command line, and the first argument that is neither a task
    nor a listed option."""
    tasks: list[str] = []
    values = entry.get("task_values") or ()
    unlisted = None
    rest = list(args)
    while rest:
        arg = rest.pop(0)
        if arg.value is None or arg.glob:
            unlisted = unlisted or "..."
        elif arg.value in values:
            # A value that could turn out to be several words would hide a task.
            if not rest or (rest[0].value is None and not rest[0].quoted) or rest[0].glob:
                unlisted = unlisted or arg.value
            rest = rest[1:]
        elif not arg.is_option:
            tasks.append(arg.value)
        elif not any(re.fullmatch(p, arg.value) for p in entry.get("task_options") or ()) and (
            arg.value.split("=", 1)[0] not in values or "=" not in arg.value
        ):
            unlisted = unlisted or arg.value
    return tasks, unlisted


def _split_options(args: list[Arg]) -> tuple[list[Arg], list[Arg]]:
    """Options and other arguments; after `--` everything is an argument."""
    options: list[Arg] = []
    positionals: list[Arg] = []
    for i, arg in enumerate(args):
        if arg.value == "--":
            positionals += args[i + 1 :]
            break
        (options if arg.is_option else positionals).append(arg)
    return options, positionals


def _option_matches(key: str, value: str) -> bool:
    if key.startswith("--"):
        # Most programs take a long option by its first letters: `git reset --har`.
        name = value.split("=", 1)[0]
        return len(name) > 2 and key.startswith(name)
    if len(key) == 2:
        return not value.startswith("--") and key[1] in value[1:]
    return value == key


def _wrapper_option(value: str, unknown: set[str], with_value: set[str]) -> str | None:
    """The option among `unknown` that a word sets: `--split-s=X`, `-iSX`."""
    if value.startswith("--"):
        return next((k for k in sorted(unknown) if _option_matches(k, value)), None)
    for letter in value[1:]:
        if f"-{letter}" in unknown:
            return f"-{letter}"
        if f"-{letter}" in with_value:
            return None  # the rest is its value
    return None


# What git runs or obeys the next time it is called: hooks, and programs named in the
# configuration. `commondir` and `gitdir` send it elsewhere for both, and the last two hold the
# same files for submodules and worktrees.
_GIT_CONFIG = ("hooks", "config", "config.worktree", "commondir", "gitdir", "modules", "worktrees")


def is_git_config(path: str, *, glob: bool = False) -> bool:
    """Whether writing or moving `path` changes the hooks or the configuration of a repository.

    `.git` as a whole counts: it can be replaced, and in a worktree it is a file that says where
    the repository is. The comparison ignores case, as the file system may.
    """
    names = path.lower().split("/")

    def matches(name: str, pattern: str) -> bool:
        if not glob:
            return name == pattern
        # In the shell `*` does not match a leading dot.
        return pattern[:1] in (".", *name[:1], *"*?[") and fnmatch.fnmatchcase(name, pattern)

    for i, name in enumerate(names):
        if matches(".git", name) and name.startswith("."):
            below = names[i + 1] if i + 1 < len(names) else ""
            if not below or any(matches(entry, below) for entry in _GIT_CONFIG):
                return True
    return False


_GIT_CONFIG_READS = {"--get", "--get-all", "--get-regexp", "--get-urlmatch", "--list", "-l"}


def _sets_git_config(args: list[Arg]) -> bool:
    """`git config` in any form that is not known to only read."""
    rest = list(args)
    while rest and rest[0].is_option:
        takes_value = rest.pop(0).value in ("-C", "-c", "--git-dir", "--work-tree")
        if takes_value and rest:
            rest.pop(0)
    if not rest or rest[0].value != "config":
        return False
    if any(a.value is None for a in rest):
        return True
    values = [a.value for a in rest[1:]]
    if _GIT_CONFIG_READS & set(values) or values[:1] in (["get"], ["list"]):
        return False
    options = [v for v in values if v.startswith("-")]
    scopes = {"--global", "--local", "--system", "--worktree", "--show-origin", "--show-scope"}
    # `git config user.name` prints the value.
    return bool(set(options) - scopes) or len(values) - len(options) != 1


def _values(args: list[Arg]) -> list[str | None]:
    return [a.value for a in args[:1]]


def _known_entry(tables: Tables, name: str) -> dict | None:
    """The entry of a command whose name says what it does. One that only tells when an unknown
    command destroys (`rsync`) does not count: its name is no more than that of any other."""
    return None if _only_destroys(tables, name) else tables.commands.get(name)


def _only_destroys(tables: Tables, name: str) -> bool:
    """Whether the entry of a command is only there to say when it destroys."""
    entry = tables.commands.get(name)
    return entry is not None and entry.get("effect") == "unknown" and "subcommands" not in entry


@dataclass(frozen=True)
class _Launched:
    """A program that `npx` and the like start."""

    program: str
    args: list[Arg]
    # The launcher as part of a name for "always allow". None for a script of the project, which
    # has a name of its own, and where an option chooses another package.
    prefix: str | None


# The words after which the program stands. `run` starts a script, which is often named after the
# program (`npm run cdk -- deploy`), and without a word yarn, pnpm and bun do the same.
_LAUNCHERS = {
    "npx": ("",),
    "bunx": ("",),
    "npm": ("exec", "x", "run", "run-script"),
    "pnpm": ("exec", "dlx", "run", ""),
    "yarn": ("exec", "dlx", "run", ""),
    "bun": ("x", "run", ""),
}
_LAUNCH_FLAGS = {
    "-y",
    "--yes",
    "--no",
    "--no-install",
    "-q",
    "--quiet",
    "-s",
    "--silent",
    "--bun",
    "--",
}
_LAUNCH_PACKAGE = {"-p", "--package"}


def _launched(name: str, args: list[Arg]) -> _Launched | None:
    """The program in `npx cdk deploy`. None if there is none, or if it cannot be told."""
    words = _LAUNCHERS.get(name)
    if words is None:
        return None
    rest = list(args)
    word = ""
    named = True
    while rest and rest[0].value is not None:
        value = rest[0].value
        if value in _LAUNCH_FLAGS:
            rest.pop(0)
        elif value in _LAUNCH_PACKAGE:
            named = False
            del rest[:2]
        elif value.startswith("--package="):
            named = False
            rest.pop(0)
        elif not word and value and value in words:
            word = value
            rest.pop(0)
        else:
            break
    if not rest or rest[0].value is None or rest[0].is_option or (not word and "" not in words):
        return None
    program = re.sub(r"(?<=.)@[^/@]*$", "", rest[0].value)
    script = word in ("run", "run-script") or (not word and name not in ("npx", "bunx"))
    prefix = None if script or not named else " ".join(filter(None, (name, word)))
    return _Launched(program, rest[1:], prefix)


def _command_key(tables: Tables, name: str, args: list[Arg]) -> str | None:
    """Command name and subcommand, as the user would say what to allow."""
    if name in tables.shell_state_commands and name not in ("source", "."):
        return None
    entry = _known_entry(tables, name)
    words = [name]
    rest = list(args)
    while entry is not None and "subcommands" in entry:
        while rest and rest[0].is_option and rest[0].value not in entry["subcommands"]:
            rest.pop(0)
        if not rest:
            break
        if rest[0].value is None:
            return None
        words.append(rest[0].value)
        entry = entry["subcommands"].get(rest.pop(0).value, {})
    if words[1:] == ["run"] and name in ("npm", "pnpm", "yarn", "bun"):
        # The script is what runs, not npm.
        if not rest or rest[0].value is None:
            return None
        words.append(rest[0].value)
    elif entry is not None and "tasks" in entry:
        tasks, unlisted = _task_words(entry, rest)
        if unlisted is not None and "..." in unlisted:
            return None
        words += tasks
    elif name == "make" and rest and not rest[0].is_option:
        if rest[0].value is None:
            return None
        words.append(rest[0].value)
    elif name in tables.interpreters:
        inline = tables.interpreters[name].get("inline") or ()
        shown = [a.value for a in rest]
        first = next((i for i, a in enumerate(rest) if not a.is_option or a.value in inline), None)
        if "-m" in shown[:first]:
            words += ["-m", *shown[shown.index("-m") + 1 :][:1]]
        elif first is not None:
            words.append(shown[first])
        if None in words:
            return None
    elif entry is None and name not in ("sed", "find") and rest and not rest[0].is_option:
        # A command that is not in the tables may have subcommands.
        if rest[0].value is None:
            return None
        words.append(rest[0].value)
    key = " ".join(words)
    return key if len(key) <= MAX_KEY and "\n" not in key else None


def _leading_words(args: list[Arg]) -> list[str] | None:
    """The words before the first option. None if more words follow, since one of them may be the
    subcommand, or if a word is not literal."""
    words: list[str] = []
    options = False
    for arg in args:
        if arg.value is None:
            return None
        if arg.is_option:
            options = True
        elif options:
            return None
        else:
            words.append(arg.value)
    return words


def _remembered_key(
    tables: Tables, name: str, args: list[Arg], key: str, stdin_args: bool
) -> str | None:
    """The key by which "always allow" may remember a command; None if there is none."""
    entry = _known_entry(tables, name)
    launched = _launched(name, args)
    listed = (entry or {}).get("subcommands") or {}
    if launched is not None and launched.prefix is not None and launched.program not in listed:
        # `npx cdk` would also be the name of `npx cdk destroy`.
        words = _leading_words(launched.args)
        if words is None or stdin_args:
            return None
        return " ".join([launched.prefix, launched.program, *words])
    if entry is not None and "tasks" in entry:
        # The name has all tasks. An option that is not listed can choose another build.
        tasks, unlisted = _task_words(entry, args)
        return key if tasks and unlisted is None and not stdin_args else None
    if entry is not None:
        known = {*(entry.get("subcommands") or ()), *(entry.get("skip_options") or ())}
        first = next((a for a in args if a.value not in known or not a.is_option), None)
        # `git -C DIR push`: the key would be `git DIR`.
        hidden = "subcommands" in entry and (stdin_args if first is None else first.is_option)
        return None if hidden else key
    if name in tables.interpreters or name in tables.no_subcommands:
        return key
    if name in tables.shell_state_commands or name in ("sed", "find", "ps"):
        return key
    words = _leading_words(args)
    return None if words is None or stdin_args else " ".join([name, *words])
