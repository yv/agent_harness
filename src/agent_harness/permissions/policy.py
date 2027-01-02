"""Turn the class of a shell command into a decision: allow, ask the user, or refuse.

The policy is package data (`policy.yaml`, `commands.yaml`): the limit on what any agent may
do, kept out of the bundle so the improve loop cannot edit it. A `Gate` applies it for one
agent in one workspace. Design: proposals/shell_permissions_concept.md.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from enum import StrEnum
from functools import cache
from pathlib import Path
from types import MappingProxyType
from typing import Any

import yaml

from agent_harness.permissions.access import (
    ACCESS,
    CREDENTIALS,
    NETWORK,
    OUTSIDE,
    REGISTRIES,
    AccessRules,
    calls_directly,
    consequences,
    describe_access,
    is_assignment,
    keys_of,
    runs_code,
)
from agent_harness.permissions.classifier import (
    CONFIGURATION,
    EPHEMERAL,
    GIT_CONFIG,
    INSTALLED,
    LOCAL_CURL,
    PROTECTED,
    SECRET,
    SETTINGS,
    TABLES_PATH,
    TO_TEMPORARY,
    Classification,
    ClassifierConfig,
    Effect,
    Part,
    Tables,
    classify,
    is_git_config,
    strictest,
)
from agent_harness.permissions.credentials import (
    NO_CREDENTIALS,
    CredentialSources,
    Exposure,
    ExposureRules,
    ripgrep_reaches,
)
from agent_harness.permissions.effect_shadow import Places, ShadowAnalysis, shadow_analysis
from agent_harness.permissions.examples import example_problems
from agent_harness.permissions.lookups import DiskLook
from agent_harness.permissions.paths import PathAccess, PathRules
from agent_harness.permissions.plugins import (
    Plugin,
    merge,
    packaged_plugins,
    plugin_directories,
    read_plugin,
)
from agent_harness.permissions.repositories import (
    RepositoryAccess,
    has_repository_limits,
    repository_access,
)
from agent_harness.permissions.scope import (
    CONTAINER_HOME,
    EMPTY_SCOPE,
    Scope,
    evaluate_aws,
    evaluate_curl_hosts,
    evaluate_kubernetes,
    evaluate_remote_service,
    evaluate_ssh,
    git_origin_repo,
    is_status_read,
    match_host,
    project_scope_file,
    user_scope_file,
)
from agent_harness.permissions.scripts import SCRIPTS_PATH, Push, ScriptRules, default_script_rules
from agent_harness.permissions.zones import DiskZones

POLICY_PATH = Path(__file__).with_name("policy.yaml")

INTERACTIVE = ("ask", "accept_edits", "auto")
HEADLESS = ("strict", "liberal")
PROFILES = ("none", "read", "files", "scratch")
# Effects on this machine, those at a service elsewhere, and the flags.
ROWS = (
    EPHEMERAL,
    *(e.value for e in Effect),
    *(f"remote_{e.value}" for e in Effect),
    SECRET,
    PROTECTED,
    GIT_CONFIG,
    INSTALLED,
)
EXECUTE = "execute"
FILE_WRITE_TOOLS = frozenset({"write_file", "edit_file", "delete"})
# Tools that inspect or show the content of the file/directory in this argument. The first
# four are deepagents', the others the code search tools of the subagents.
FILE_READ_TOOLS = {
    "read_file": "file_path",
    "grep": "path",
    "ls": "path",
    "glob": "path",
    "read_span": "path",
    "outline": "path",
    "find_symbol": "path",
    "find_references": "path",
    "search_pattern": "path",
    "search_rule": "path",
    "search_text": "path",
}
# The code search tools of the subagents. They run on this machine and only know the workspace.
SEARCH_TOOLS = FILE_READ_TOOLS.keys() - {"read_file", "grep", "ls", "glob"} | {"list_dir"}
# Directories that the harness itself serves to the file tools. A container has neither.
_STORES = ("/handoffs", "/history")


_MCP_REASONS = {
    Effect.READ: "`{tool}` only reads, by what its MCP server declares",
    Effect.WRITE: "`{tool}` changes something, by what its MCP server declares",
    Effect.DESTRUCTIVE: "`{tool}` may delete or overwrite, by what its MCP server declares",
    Effect.UNKNOWN: "the MCP server of `{tool}` does not declare what the tool may change",
}
NO_MCP: Mapping[str, Effect] = MappingProxyType({})


class PolicyError(Exception):
    """A policy file that cannot be used. The message names the file and the entry."""


class Decision(StrEnum):
    ALLOW = "allow"
    ASK = "ask"
    REFUSE = "refuse"

    @property
    def rank(self) -> int:
        return _DECISION_RANK[self]


_DECISION_RANK = {Decision.ALLOW: 0, Decision.ASK: 1, Decision.REFUSE: 2}


def user_policy_file() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "agent-harness" / "permissions.yaml"


def mcp_servers_file() -> Path:
    """The user's MCP servers. An entry is a program that the harness starts outside the
    sandbox, so this file is protected like the policy itself."""
    return user_policy_file().with_name("mcp.json")


def registry_logins_file() -> Path:
    """Which project may use which login of the user for a package registry."""
    return user_policy_file().with_name("registry-logins.json")


def user_plugins_directory() -> Path:
    """The user's plugins. What one calls a read runs without a question."""
    return user_policy_file().with_name("plugins")


@dataclass(frozen=True)
class Policy:
    tables: Tables
    orchestrator: dict[str, dict[str, Decision]]
    subagents: dict[str, str]
    # Identifies the tables and decisions a run had, next to the bundle hash.
    hash: str
    # The policy files themselves, as paths no agent may write without a question.
    protected: tuple[str, ...] = ()
    # The user's configuration of the harness, and what happens if an agent wants to change it:
    # `agent_configuration` in the user's file. That file, `settings`, no agent may change.
    configuration: tuple[str, ...] = ()
    settings: tuple[str, ...] = ()
    agent_configuration: Decision = Decision.REFUSE
    access: AccessRules = field(default_factory=AccessRules)
    scripts: ScriptRules = field(default_factory=default_script_rules)
    # The plugins that are in the tables, and the names of those that are switched off.
    plugins: tuple[Plugin, ...] = ()
    disabled: frozenset[str] = frozenset()

    def profile(self, subagent: str, *, scratch_workspace: bool = False) -> str:
        profile = self.subagents.get(subagent, "none")
        if profile == "scratch" and not scratch_workspace:
            return "read"
        return profile

    def orchestrator_gate(
        self,
        setting: str,
        workspace: Path | str,
        *,
        credentials: CredentialSources = NO_CREDENTIALS,
        writable: tuple[str, ...] | None = None,
        contained: bool = False,
        trial: bool = False,
        checks: bool = False,
        path: str = "",
        unsandboxed: tuple[str, ...] = (),
        targets: Callable[[str], Targets | None] | None = None,
        mcp: Mapping[str, Effect] = NO_MCP,
        sandboxed: bool = False,
        require_sandbox: bool = False,
        scope: Scope = EMPTY_SCOPE,
        private_tmp: str = "",
        shell_tmpdir: str | None = None,
        internal_read_roots: tuple[str, ...] = (),
        toolchain_read_roots: tuple[str, ...] = (),
        services: tuple[str, ...] = (),
    ) -> Gate:
        if setting not in self.orchestrator:
            raise PolicyError(f"no orchestrator column '{setting}' in the policy")
        return Gate(
            self,
            str(workspace),
            setting=setting,
            credentials=credentials,
            writable=writable,
            contained=contained,
            trial=trial,
            checks=checks,
            path=path,
            unsandboxed=unsandboxed,
            targets=targets,
            mcp=mcp,
            sandboxed=sandboxed,
            require_sandbox=require_sandbox,
            scope=scope,
            private_tmp=private_tmp,
            shell_tmpdir=shell_tmpdir,
            internal_read_roots=internal_read_roots,
            toolchain_read_roots=toolchain_read_roots,
            services=services,
        )

    def subagent_gate(
        self,
        subagent: str,
        workspace: Path | str,
        *,
        liberal: bool = False,
        scratch_workspace: bool = False,
        credentials: CredentialSources = NO_CREDENTIALS,
        sandboxed: bool = False,
        writable: tuple[str, ...] | None = None,
        private_tmp: str = "",
        shell_tmpdir: str | None = None,
        internal_read_roots: tuple[str, ...] = (),
        toolchain_read_roots: tuple[str, ...] = (),
        services: tuple[str, ...] = (),
        scope: Scope = EMPTY_SCOPE,
    ) -> Gate:
        profile = self.profile(subagent, scratch_workspace=scratch_workspace)
        return Gate(
            self,
            str(workspace),
            profile=profile,
            liberal=liberal,
            credentials=credentials,
            writable=writable,
            sandboxed=sandboxed,
            private_tmp=private_tmp,
            shell_tmpdir=shell_tmpdir,
            internal_read_roots=internal_read_roots,
            toolchain_read_roots=toolchain_read_roots,
            services=services,
            scope=scope,
        )


# The rule of a command that ends other programs, as long as the tables have no entry for it.
_STOPS = re.compile(r"\b(?:kill|killall|pkill) is not in the tables$")


@dataclass(frozen=True)
class Targets:
    """The programs that a `kill` or `pkill` would stop."""

    # Process ids of those that the agent started.
    own: tuple[int, ...] = ()
    # The others, described for the user.
    foreign: tuple[str, ...] = ()


@dataclass(frozen=True)
class Verdict:
    """The decision for one tool call, with what the user, the model and the trace need."""

    decision: Decision
    # Why: the part of the command that decided, its class and the rule.
    part: Part | None = None
    reason: str = ""
    classification: Classification | None = None
    # Set when a run allows what a stricter one would not: `unclassified` or `destructive`.
    marker: str | None = None
    # The parts that need the question.
    asked: tuple[Part, ...] = ()
    # The parts that run code nobody was asked about, so that the line runs in the sandbox.
    # Empty for a line without such parts, and where the question was about the command itself.
    code: tuple[Part, ...] = ()
    # The parts asked about only because the mode asks before every write. Approved, a line whose
    # code is all of this kind gets what `accept_edits` gives it: it may write, in the sandbox.
    writes: tuple[Part, ...] = ()
    # What such a line gets in the sandbox (`access.ACCESS`) once the decision is `allow`, and
    # which of it the question is about.
    access: frozenset[str] = frozenset()
    wants: frozenset[str] = frozenset()
    # The question can wait: nothing in the line is known to do more than read, so it can be
    # tried where it cannot do more.
    trial: bool = False
    # Such a try may write what can be made again: caches and build output. For tests and linters.
    check: bool = False
    # This command needs or explicitly requests execution outside the sandbox.
    outside: bool = False
    # Explicitly authorized by the workspace/user Scope declaration.
    scoped: bool = False
    # The resolved target of a native mutation that needs approval.
    mutation_target: str | None = None
    # The resolved target of an out-of-scope native read that needs one-time approval.
    read_target: str | None = None

    @property
    def access_keys(self) -> tuple[str, ...]:
        """The command names by which the user can allow the access for the session."""
        if self.outside or (self.classification and self.classification.flags):
            return ()
        return keys_of(self.own_code)

    @property
    def own_code(self) -> tuple[Part, ...]:
        """Without the `tail` in `PATH=...; npm test | tail`, which is only unclear because of
        what was set. It gets the access as well, but it is not what asks for it."""
        return tuple(p for p in self.code if p.untainted != Effect.READ) or self.code

    def without(self, allowed: Callable[[tuple[str, Effect]], bool]) -> Verdict:
        """The same question, about a part that the user has not allowed for the session."""
        if self.wants or self.part is None:
            return self

        def settled(part: Part) -> bool:
            if part.flags or part.effect == Effect.DESTRUCTIVE or part.once or not part.key:
                return False
            return allowed((part.key, part.untainted or part.effect))

        left = [p for p in self.asked if not settled(p)]
        if not left or not settled(self.part):
            return self
        part = max(left, key=lambda p: p.severity)
        return replace(self, part=part, reason=_describe(part), asked=tuple(left))

    def wanting(self, wants: frozenset[str], granted: frozenset[str] = frozenset()) -> Verdict:
        """The question whether this line may have `wants`, on top of what it has."""
        total = self.access | wants | granted
        names = ", ".join(dict.fromkeys(f"`{shorten(p.text)}`" for p in self.own_code))
        verb = "asks for" if len(self.own_code) == 1 else "ask for"
        if wants == {OUTSIDE}:
            verb = verb.removesuffix(" for")
        reason = f"{names} {verb} {describe_access(wants)}. {consequences(total)}"
        return replace(
            self,
            decision=Decision.ASK,
            reason=reason,
            asked=tuple(dict.fromkeys((*self.asked, *self.code))),
            access=total,
            wants=wants,
        )

    @property
    def keys(self) -> tuple[tuple[str, Effect], ...]:
        """What the user would allow with "always": command names with the class each was asked
        for. Empty if the command must be asked for every time: when it is destructive, shows
        a credential or changes the policy, and when a part has no name that says what it
        does."""
        # A question about access is not one about the class; see `access_keys`.
        if self.outside or self.mutation_target is not None or self.read_target is not None:
            return ()
        asked = [p for p in self.asked if p not in self.code or p in self.writes]
        if any(p.flags or p.effect == Effect.DESTRUCTIVE or p.once or not p.key for p in asked):
            return ()
        return tuple(dict.fromkeys((p.key, p.untainted or p.effect) for p in asked if p.key))

    def request_text(self) -> str:
        """What the user is shown with a question."""
        return self.reason or "This command needs approval."

    def headline(self) -> str:
        """The same in one sentence that goes in front of the command, and does not repeat it."""
        text = self.request_text()
        if self.part is not None and self.part.exposure and self.part.exposure.included:
            text = _included(self.part.exposure)
        elif self.classification is not None:
            whole = f"`{shorten(self.classification.command)}` "
            if text.startswith(whole):
                text = f"This command {text.removeprefix(whole)}"
        text = text[:1].upper() + text[1:]
        return text if text.endswith(".") else f"{text}."

    def rejection_text(self) -> str | None:
        """What the model is told when the user says no: another way, if the policy knows one that
        does not show what the user protects, and otherwise to stop. None for a question that
        says nothing about the call, which the standard text answers."""
        if self.part is None:
            return None
        if self.part.exposure is None:
            return f"none given. The call was not executed; do not repeat it unless the user asks. {STOP}"
        return (
            "none given. The call was not executed; do not repeat it as it is. The permission "
            f"check had asked because: {self.reason}. If you still need the rest of it: "
            f"{self.part.exposure.hint}"
        )

    def refusal_text(self) -> str:
        """The tool result the model gets instead of the command's output."""
        text = f"Not run: {self.reason}"
        hint = (_hint(self.part) if self.part else None) or STOP
        return f"{text}{'' if text.endswith('.') else '.'} {hint}"

    def event(self) -> dict[str, Any]:
        """The fields of the `permission` trace event."""
        out: dict[str, Any] = {"decision": self.decision.value, "reason": self.reason}
        result = self.classification
        if result is not None:
            out["command"] = result.command
            out["effect"] = result.effect.value
            out["flags"] = sorted(result.flags)
            out["parts"] = [
                {
                    "text": p.text,
                    "effect": p.effect.value,
                    "rule": p.rule,
                    "flags": sorted(p.flags),
                    "confined": p.confined,
                    **({"touches": list(p.touches)} if p.touches else {}),
                    **({"zone": EPHEMERAL} if p.ephemeral else {}),
                    **({"remote": p.remote.effect.value} if p.remote else {}),
                    **({"exposes": p.exposure.what} if p.exposure else {}),
                    **({"shadow": p.shadow.event()} if p.shadow else {}),
                }
                for p in result.parts
            ]
        if self.part is not None:
            out["deciding"] = self.part.text
        if self.marker:
            out["marker"] = self.marker
        if self.code:
            out["contained"] = True
            out["access"] = sorted(self.access)
        if self.outside:
            out["contained"] = False
            out["access"] = [OUTSIDE]
        if self.scoped:
            out["scoped"] = True
        if self.mutation_target is not None:
            out["target"] = self.mutation_target
        elif self.read_target is not None:
            out["target"] = self.read_target
        return out


# Where the policy knows no accepted way. An agent that is only told "no" looks for another way to
# the same result (proposals/workaround_classifier_concept.md).
STOP = (
    "If the task needs this, stop and report what you wanted to do and why. "
    "Do not reach the same result another way."
)

_SCRIPT_HINT = (
    "Inline code runs here only if its text shows that it just reads, or writes files that it "
    f"names. {STOP}"
)

_HINTS = (
    ("inline code", _SCRIPT_HINT),
    ("standard input", _SCRIPT_HINT),
    ("outside the workspace", "Only paths inside the workspace can be written or deleted."),
    (
        "may be deleted without a question",
        "Move it to another place in the workspace, or copy it.",
    ),
    ("is not literal", "Write the path out literally, without variables or substitutions."),
    ("may hide an option", "Write the arguments out literally, without variables."),
    ("command given by path", "Call the command by its name."),
    ("sets ", "Do not change this variable in the command line."),
    (
        "is not in the tables",
        (
            "Use the file tools or a command the policy knows (grep, find, ls, cat, sed -n, "
            "git status, git diff, the project's test runner)."
        ),
    ),
)


_CONFIGURATION_HINT = (
    "The user has put the configuration of the harness out of reach for agents. Do not try "
    "another way. If the work needs a change there, stop and tell the user which lines to add."
)


def _only_filters(part: Part) -> bool:
    """`| head -n 20`: a part that reads what is piped to it, and names no file."""
    words = part.text.split()
    return words[0] in ("head", "tail", "wc") and all(
        re.fullmatch(r"-[a-z]*\d*", w) or (w.isdigit() and words[i] in ("-n", "-c"))
        for i, w in enumerate(words[1:])
    )


def _hint(part: Part) -> str | None:
    if part.flags & {CONFIGURATION, SETTINGS}:
        return _CONFIGURATION_HINT
    if PROTECTED in part.flags:
        return "The permission policy files cannot be changed by an agent."
    if GIT_CONFIG in part.flags:
        return "Git hooks and configuration cannot be changed in this run."
    if INSTALLED in part.flags:
        return "Use the package manager: `npm ci` or `uv sync` installs again from the lockfile."
    if part.exposure is not None:
        return part.exposure.hint
    if part.remote is not None:
        return part.remote.hint or None
    return next((hint for needle, hint in _HINTS if needle in part.rule), None)


# `&` alone: not `&&`, `2>&1`, `&>file`. One inside quotes counts too.
_BACKGROUND = re.compile(r"(?<![&>])&(?![&>])")

# Whether a file can be written is a question that the sandbox answers with no, unlogged.
_ASKS_WRITABLE = re.compile(r"(?:\btest|\[)\s[^\]]*-w\s|os\.access|accessSync|W_OK")

_INSTALLED_REASON = (
    "changes installed packages by hand, and not through the package manager (`npm ci`, `uv sync`)"
)
_GIT_REASON = "changes git hooks or configuration, which can run programs outside the sandbox"
_CONTAINER_PACKAGE_WRITES = frozenset(
    {
        "npm install",
        "npm i",
        "npm add",
        "npm update",
        "pnpm install",
        "pnpm add",
        "yarn install",
        "yarn add",
        "uv add",
        "uv sync",
        "uv pip install",
        "uv pip sync",
        "pip install",
        "pip3 install",
        "cargo install",
    }
)


def shorten(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= 120 else text[:117] + "..."


def _included(exposure: Exposure) -> str:
    return f"This search includes `{exposure.what}`, so matching lines would show its values"


def _auto_refuse_exposure(exposure: Exposure | None) -> bool:
    """Broad recursive searches that sweep in a credential file, and whole-environment dumps
    (`env`, `printenv`, `set`, `export -p`, ...), are auto-denied with filtering guidance instead
    of interrupting the user."""
    return exposure is not None and (exposure.included or exposure.environment)


def describe_push(push: Push) -> str:
    name, address, origin = push.name, push.address, push.origin
    if address is None:
        return f"pushes to `{name}`"
    said = f"pushes to `{address}`" if name == address else f"pushes to `{name}` (`{address}`)"
    if origin is None or address == origin:
        return said
    return f"{said}, not to the address of `origin` (`{origin}`),"


def _describe(part: Part) -> str:
    text = shorten(part.text)
    if SETTINGS in part.flags:
        return f"`{text}` changes the user's settings for what an agent may do"
    if CONFIGURATION in part.flags:
        return f"`{text}` changes the user's configuration of the harness"
    if PROTECTED in part.flags:
        return f"`{text}` changes a permission policy file"
    if GIT_CONFIG in part.flags:
        return f"`{text}` {_GIT_REASON}"
    if part.exposure is not None:
        if part.exposure.unprotected:
            what = part.exposure.what
            return f"`{text}` puts `{what}` where it is no longer protected as a credential file"
        if part.exposure.opened:
            return f"`{text}` lets other users of this machine read `{part.exposure.what}`"
        if part.exposure.included:
            # The file first: the command may be long, and does not show it.
            return f"{_included(part.exposure)}: `{text}`"
        shown = "" if part.exposure.what in text else f" ({part.exposure.what})"
        return f"`{text}` exposes credentials{shown}"
    if INSTALLED in part.flags:
        return f"`{text}` {_INSTALLED_REASON}"
    detail = "" if part.rule in (part.effect.value, text.split(" ")[0]) else f" ({part.rule})"
    if part.remote is not None:
        program = part.remote.program
        there = Effect(part.rows[0].removeprefix("remote_"))
        if there == Effect.DESTRUCTIVE:
            return f"`{text}` may delete or replace something with the login of `{program}`{detail}"
        if there == Effect.WRITE:
            return f"`{text}` changes something with the login of `{program}`"
        if part.effect == Effect.READ:
            return f"`{text}` reads with the login of `{program}`"
    if part.push is not None and part.push.name:
        harm = " and may overwrite or delete what is there"
        where = f"`{text}` {describe_push(part.push)}"
        return where + harm if part.effect == Effect.DESTRUCTIVE else where.removesuffix(",")
    if part.effect == Effect.UNKNOWN:
        return f"`{text}` cannot be classified{detail}"
    if part.effect == Effect.WRITE:
        if part.rule.startswith("runner"):
            return f"`{text}` runs code of the project"
        return f"`{text}` writes to the workspace"
    return f"`{text}` is {part.effect.value}{detail}"


@dataclass(frozen=True)
class Gate:
    """The policy for one agent in one workspace."""

    policy: Policy
    workspace: str
    # The orchestrator's mode or headless setting; None for a subagent.
    setting: str | None = None
    # A subagent's shell profile.
    profile: str = "none"
    liberal: bool = False
    home: str = field(default_factory=lambda: str(Path.home()))
    # The credential files that exist, for reads that do not name them.
    credentials: CredentialSources = NO_CREDENTIALS
    # Explicit native write roots or subagent task scope. Orchestrators default to the workspace.
    writable: tuple[str, ...] | None = None
    # An interactive session with a sandbox: code that the mode runs without a question runs
    # inside, and gets more only as `access` says.
    contained: bool = False
    # Commands that cannot be classified are tried read-only before the user is asked.
    trial: bool = False
    # Tests and linters are run where they can only write caches and build output, before the user
    # is asked, in the mode that asks for writes.
    checks: bool = False
    # `PATH` of the shell that runs the commands.
    path: str = ""
    # Reads that give no result, or a wrong one, in the sandbox of this session, by their key.
    unsandboxed: tuple[str, ...] = ()
    # Finds what a `kill` or `pkill` would stop; None if it cannot tell.
    targets: Callable[[str], Targets | None] | None = None
    # The tools of MCP servers, with the class that follows from what the server declares.
    mcp: Mapping[str, Effect] = NO_MCP
    # Whether commands run in a sandbox, unless the user approved them.
    sandboxed: bool = False
    require_sandbox: bool = False
    # Explicit user/governance/workspace permission scope.
    scope: Scope = EMPTY_SCOPE
    # Session's private temp directory (e.g. sandbox.limits.tmp), not broad host /tmp.
    private_tmp: str = ""
    shell_tmpdir: str | None = None
    # Harness-internal read-only directories such as handoff_dir and history_dir.
    internal_read_roots: tuple[str, ...] = ()
    # Discovered CLI toolchain read roots from the sandbox, so native and shell reads agree.
    toolchain_read_roots: tuple[str, ...] = ()
    # The other containers on the validated, isolated network of a container session, by name.
    services: tuple[str, ...] = ()
    # Optional override for the workspace's GitHub `owner/repo` origin (resolved lazily if None).
    origin_repo: str | None = None

    @property
    def can_ask(self) -> bool:
        return self.setting in INTERACTIVE

    def _workspace_scope_paths(self, *, existing_only: bool = False) -> tuple[str, ...]:
        ws_scope = project_scope_file(self.workspace)
        if existing_only and not ws_scope.exists():
            return ()
        return _both(ws_scope)

    @property
    def path_rules(self) -> PathRules:
        """What `scope.yaml` closes on this machine. Does not change what the user approves for a
        single command outside the sandbox."""
        return self.scope.filesystem.rules(self.workspace)

    def _check_closed(self, path: str, *, verb: str, write: bool = False) -> Verdict | None:
        access = self.path_rules.at(path)
        if access is None or access >= (PathAccess.WRITE if write else PathAccess.READ):
            return None
        what = (
            "is off limits (`filesystem.deny_roots`"
            if access == PathAccess.NONE
            else "is read-only (`filesystem.read_only_roots`"
        )
        return Verdict(
            Decision.REFUSE,
            reason=f"{verb} `{path}` is not allowed: it {what} in scope.yaml). Do not try another "
            "way. If the task needs it, say so and let the user change the scope",
        )

    def _judge_remote(self, command: str) -> Effect | None:
        """The effect of a command on another machine, where no sandbox holds it. None if it runs
        code, uses the network, shows credentials or is not known."""
        config = ClassifierConfig(
            # Over there no directory is the workspace, and the user has opened the host as a whole.
            workspace="/",
            home="/nonexistent/home",
            tables=self.policy.tables,
        )
        result = classify(command, "/work", config)
        if not result.parts or result.flags or result.assigns or _BACKGROUND.search(command):
            return None
        effects = []
        for part in result.parts:
            if part.effect == Effect.UNKNOWN and is_status_read(part.text):
                effects.append(Effect.READ)
                continue
            effects.append(part.effect)
            if (
                part.effect not in (Effect.READ, Effect.WRITE, Effect.DESTRUCTIVE)
                or part.script
                or (part.effect == Effect.WRITE and runs_code(part))
                or part.remote is not None
                or part.hosts
                or part.installs
                or self.policy.access.uses_network(part)
            ):
                return None
        return strictest(*effects)

    def _effective_origin_repo(self) -> str | None:
        if self.origin_repo is not None:
            return self.origin_repo
        return git_origin_repo(self.workspace)

    @property
    def _repository_rules(self) -> tuple[dict[str, Any], ...]:
        rules = (self.scope.repositories or {}, *self.scope.repository_ceilings)
        return tuple(rule for rule in rules if has_repository_limits(rule))

    def classify(
        self,
        command: str,
        cwd: str | None = None,
        *,
        hides_credentials: bool = False,
        outside: bool = False,
    ) -> Classification:
        tmpdir = self.shell_tmpdir if self.sandboxed and not outside else None
        zones = self._zones
        if tmpdir and tmpdir not in zones.temp_dirs:
            zones = replace(zones, temp_dirs=(*zones.temp_dirs, tmpdir))
        if tmpdir and self.private_tmp and tmpdir != self.private_tmp:
            zones = replace(zones, mounted_tmp=(tmpdir, self.private_tmp))
        config = ClassifierConfig(
            workspace=self.workspace,
            home=self.home,
            tables=self.policy.tables,
            protected=(*self.policy.protected, *self._workspace_scope_paths(existing_only=True)),
            configuration=self.policy.configuration,
            settings=self.policy.settings,
            credentials=self.credentials,
            path_dirs=frozenset(
                os.path.normpath(p) for p in self.path.split(os.pathsep) if p.startswith("/")
            ),
            scripts=self.policy.scripts,
            look=DiskLook(self.workspace),
            hides_credentials=hides_credentials,
            zones=zones,
            tmpdir=tmpdir,
            services=self._reachable_services,
            mounted_as=self._mounted_as,
            repository_scope=bool(self._repository_rules),
            github_origin=self.origin_repo,
            write_roots=self.scope.filesystem.write_roots,
            path_rules=self.path_rules,
            effects=self._shadow_analysis(zones.temp_dirs),
        )
        return classify(command, cwd or self.workspace, config)

    def _shadow_analysis(self, temp_dirs: tuple[str, ...]) -> ShadowAnalysis | None:
        """effect_interpreter's view of scripts, if shadow mode is on (`effect_shadow.py`)."""
        rules = self.policy.tables.credentials
        databases = self.policy.scripts.databases
        git = os.path.join(self.workspace, ".git")
        places = Places(
            workspace=self.workspace,
            home=self.home,
            temp_dirs=temp_dirs,
            credential_paths=self.credentials.paths,
            credential_names=rules.files,
            not_credential_names=rules.not_files,
            protected=(
                *self.policy.protected,
                *self.policy.configuration,
                *self.policy.settings,
                os.path.join(git, "hooks"),
                os.path.join(git, "config"),
            ),
            sensitive_columns=databases.sensitive_columns,
            not_sensitive_columns=databases.not_sensitive,
        )
        return shadow_analysis(places, rules.is_variable)

    @property
    def _zones(self) -> DiskZones:
        tables = self.policy.tables
        return DiskZones(self.workspace, tables.ephemeral, tables.temp_dirs, self.credentials.paths)

    def check(self, command: str, requested: frozenset[str] = frozenset()) -> Verdict:
        """The decision for a shell command. `requested` is the access the agent asks for."""
        container = self.scope.environment == "container"
        if container and requested & {OUTSIDE, CREDENTIALS}:
            return Verdict(
                Decision.REFUSE, reason="This container session cannot grant host access"
            )
        if container and NETWORK in requested:
            if self.scope.network.mode != "allowlist" or not self.scope.network.hosts:
                return Verdict(
                    Decision.REFUSE, reason="The container session has no egress allowlist"
                )
            requested = requested - {NETWORK}
        escape = OUTSIDE in requested
        inside = requested - {OUTSIDE}
        if self.require_sandbox and not self.sandboxed and not escape:
            return Verdict(
                Decision.REFUSE,
                reason='No shell sandbox is available. Request `access: ["outside"]` for one-time approval',
                classification=self.classify(command),
            )
        if self.path_rules and not self.sandboxed and not escape:
            return Verdict(
                Decision.REFUSE,
                reason="scope.yaml closes parts of the disk, and no sandbox is there to enforce it "
                "for a shell command",
                classification=self.classify(command),
            )
        result = self.classify(
            command, hides_credentials=self.sandboxed and not escape, outside=escape
        )
        verdict = self._decide(result, frozenset() if escape else inside)
        if (
            any(p.unnamed_file for p in result.parts)
            and (
                (verdict.decision != Decision.ALLOW and not verdict.writes)
                or verdict.outside
                or result.flags
            )
            and not escape
        ):
            result = self.classify(command)
            verdict = self._decide(result, inside)
        if container and verdict.outside:
            return Verdict(
                Decision.REFUSE,
                part=verdict.part,
                classification=result,
                reason="This command requires host access outside the container session",
            )
        if escape:
            if not self.can_ask:
                return Verdict(
                    Decision.REFUSE,
                    classification=result,
                    reason="Host access requires interactive approval",
                )
            if verdict.decision == Decision.REFUSE:
                return verdict
            reason = f"This command runs outside the sandbox. {consequences(frozenset({OUTSIDE}))}"
            if verdict.reason:
                reason = f"{verdict.reason.rstrip('.')}. {reason}"
            return replace(
                verdict,
                decision=Decision.ASK,
                reason=reason,
                outside=True,
                code=(),
                access=frozenset({OUTSIDE}),
                wants=frozenset({OUTSIDE}),
                writes=(),
            )
        if verdict.outside:
            if self.shell_tmpdir and not verdict.scoped:
                # The host shell has its own environment. Keep the outside approval and
                # describe the effects without assuming the sandbox's TMPDIR there.
                result = self.classify(command, outside=True)
                host_verdict = self._decide(result, inside)
                if host_verdict.decision == Decision.REFUSE:
                    return host_verdict
                if host_verdict.decision == Decision.ASK:
                    verdict = replace(host_verdict, outside=True)
                else:
                    verdict = replace(verdict, classification=result)
            if verdict.scoped and verdict.decision == Decision.ALLOW:
                return verdict
            if not self.can_ask:
                return Verdict(
                    Decision.REFUSE,
                    part=verdict.part,
                    classification=result,
                    reason="Host access requires interactive approval",
                )
            reason = f"This command runs outside the sandbox. {consequences(frozenset({OUTSIDE}))}"
            if verdict.reason:
                reason = f"{verdict.reason.rstrip('.')}. {reason}"
            return replace(
                verdict,
                decision=Decision.ASK,
                reason=reason,
                outside=True,
                code=(),
                access=frozenset({OUTSIDE}),
                wants=frozenset({OUTSIDE}),
                writes=(),
            )
        if inside and self.contained and verdict.decision != Decision.REFUSE and not verdict.code:
            # A request can accompany a command that the policy would already ask about.
            verdict = replace(verdict, code=result.parts)
            question = verdict.wanting(inside)
            if verdict.reason:
                question = replace(
                    question, reason=f"{verdict.reason.rstrip('.')}. {question.reason}"
                )
            return question
        if verdict.decision == Decision.ASK and not requested and self._may_only_read(result):
            return replace(verdict, trial=True)
        if verdict.decision == Decision.ASK and not requested and self._is_check(result):
            return replace(verdict, trial=True, check=True)
        return verdict

    def _is_check(self, result: Classification) -> bool:
        """Whether the line runs tests, a linter or a build, and otherwise only reads. It has to be
        one that can run twice: if it writes more than it may, the user is asked and it starts
        again."""
        access = self.policy.access

        def is_runner(part: Part) -> bool:
            return part.effect == Effect.WRITE and runs_code(part) and access.repeats(part)

        return (
            self.checks
            and result.effect == Effect.WRITE
            and not result.flags
            and not _BACKGROUND.search(result.command)
            and any(is_runner(p) for p in result.parts)
            and all(
                (p.effect == Effect.READ or p.ephemeral or is_runner(p) or p.rule == TO_TEMPORARY)
                and p.remote is None
                and not access.uses_network(p)
                and not access.is_installer(p)
                for p in result.parts
            )
            and self._needs_outside(result) is None
        )

    def _may_only_read(self, result: Classification) -> bool:
        """Whether trying the line read-only makes sense. A line with a part that is known to
        write or to use the network would only fail, and one that leaves a program running in
        the background has no result to wait for."""
        access = self.policy.access
        return (
            self.trial
            and result.effect in (Effect.UNKNOWN, Effect.WRITE)
            and not result.flags
            and not _BACKGROUND.search(result.command)
            and not _ASKS_WRITABLE.search(result.command)
            and self._needs_outside(result) is None
            and not self._stops(result)
            and not any(
                (
                    (p.untainted in (Effect.WRITE, Effect.DESTRUCTIVE) or p.effect == Effect.WRITE)
                    and not access.often_reads(p)
                )
                or access.uses_network(p)
                or access.is_installer(p)
                or p.installs
                for p in result.parts
            )
        )

    def _decide(self, result: Classification, requested: frozenset[str]) -> Verdict:
        ws_scope = self._workspace_scope_paths()
        for part in result.parts:
            if any(self._matches_paths((t, os.path.realpath(t)), ws_scope) for t in part.touches):
                return Verdict(
                    Decision.REFUSE,
                    part=part,
                    reason=(
                        f"`{shorten(part.text)}` modifies the workspace permission scope, "
                        "which an agent may not change"
                    ),
                    classification=result,
                    asked=(part,),
                )
            if self.path_rules:
                for touched in part.touches:
                    real = self._real(touched)
                    if closed := self._check_closed(real, verb="changing", write=True):
                        return Verdict(
                            Decision.REFUSE,
                            part=part,
                            reason=closed.reason,
                            classification=result,
                            asked=(part,),
                        )
                for read_path in part.reads:
                    real = self._real(read_path)
                    if closed := self._check_closed(real, verb="reading"):
                        return Verdict(
                            Decision.REFUSE,
                            part=part,
                            reason=closed.reason,
                            classification=result,
                            asked=(part,),
                        )
        repository_rules = self._repository_rules
        if repository_rules:
            for part in result.parts:
                for use in part.repository_uses:
                    repo = use.target if GIT_CONFIG not in result.flags else None
                    if repo is None:
                        reason = "The target repository cannot be determined under repository scope"
                    else:
                        access = min(
                            (repository_access(rule, repo) for rule in repository_rules),
                            key=lambda level: level.rank,
                        )
                        target = f"`{repo.host}/{repo.path}`"
                        if access == RepositoryAccess.CLOSED:
                            reason = f"{target} is off limits in repository scope"
                        elif access == RepositoryAccess.READONLY and use.effect != Effect.READ:
                            reason = f"{target} is read only in repository scope"
                        else:
                            continue
                    return Verdict(
                        Decision.REFUSE,
                        part=part,
                        reason=reason,
                        classification=result,
                        asked=(part,),
                    )
        if self.setting is not None:
            scoped = self._scope_decision(result)
            if scoped is not None:
                return scoped
            stops = self._stops(result)
            if stops and not any(runs_code(p) for p in result.parts if p not in stops):
                verdict = self._stop(result, stops)
                if verdict is not None:
                    return verdict
                stops = ()
            login = self._own_login(result)
            if login is not None:
                return login
            verdict = self._orchestrator(result, held=stops)
            outside = self._needs_outside(result)
            if outside is not None and verdict.decision == Decision.ALLOW:
                return replace(
                    verdict,
                    part=outside,
                    reason=f"`{shorten(outside.text)}` requires access outside the sandbox",
                    asked=(*verdict.asked, outside, *stops),
                    outside=True,
                )
            # The answer about `PATH=...` is not one about the code that runs after it.
            only_variables = all(is_assignment(p) and not p.flags for p in verdict.asked)
            if self.contained and verdict.decision != Decision.REFUSE and only_variables:
                return self._contain(verdict, result, requested)
            if self.contained and verdict.decision == Decision.ASK:
                writes = self._only_writes(verdict, result, stops)
                held = self._contain(verdict, result, requested) if writes else verdict
                if held.code:
                    return replace(held, writes=writes)
            if verdict.decision == Decision.ASK:
                # Include process stops in any question about the command as a whole.
                more = tuple(p for p in stops if p not in verdict.asked)
                verdict = replace(verdict, asked=(*verdict.asked, *more))
            return verdict
        return self._subagent(result)

    def _scope_decision(self, result: Classification) -> Verdict | None:
        """Apply explicit `scope.yaml` rules (network hosts/denies, GitHub, Hugging Face,
        Kubernetes, AWS) before falling back to generic classification."""
        if not self.scope.configured:
            return None
        row = self.policy.orchestrator[self.setting]
        mode_allows_write = row[Effect.WRITE.value] == Decision.ALLOW
        line_clean = (
            not result.assigns
            and not result.flags
            and not _BACKGROUND.search(result.command)
            and not re.search(r"[$`]|[<>]\(", result.command)
        )

        curl_allowed: list[Part] = []
        curl_reasons: list[str] = []
        service_allowed: list[Part] = []
        service_reasons: list[str] = []
        brokered_services: list[Part] = []

        for part in result.parts:
            if part.hosts:
                if self.scope.environment == "container" and not self._container_egress:
                    return Verdict(
                        Decision.REFUSE,
                        part=part,
                        reason="The container session has no egress allowlist",
                        classification=result,
                    )
                match = evaluate_curl_hosts(
                    self.scope,
                    part.text,
                    part.hosts,
                    in_gateway_read=part.gateway_read,
                    can_ask=self.can_ask and self.scope.environment != "container",
                )
                if match is not None:
                    if match.outcome == "refuse":
                        return Verdict(
                            Decision.REFUSE,
                            part=part,
                            reason=match.reason,
                            classification=result,
                            asked=(part,),
                        )
                    if match.outcome == "ask":
                        return Verdict(
                            Decision.ASK,
                            part=part,
                            reason=match.reason,
                            classification=result,
                            asked=(part,),
                        )
                    if match.outcome == "allow" and self.contained:
                        curl_allowed.append(part)
                        curl_reasons.append(match.reason)
                continue

            if part.remote is not None:
                has_cd = any(p.rule == "cd" for p in result.parts)
                if not has_cd:
                    for read_path in part.remote.reads:
                        real = self._real(self._absolute(read_path))
                        if closed := self._check_closed(real, verb="reading"):
                            return Verdict(
                                Decision.REFUSE,
                                part=part,
                                reason=closed.reason,
                                classification=result,
                                asked=(part,),
                            )
                    for write_path in part.remote.paths:
                        real = self._real(self._absolute(write_path))
                        if closed := self._check_closed(real, verb="changing", write=True):
                            return Verdict(
                                Decision.REFUSE,
                                part=part,
                                reason=closed.reason,
                                classification=result,
                                asked=(part,),
                            )
                    if part.remote.here == Effect.WRITE and not part.remote.paths:
                        real_ws = self._real(self.workspace)
                        if closed := self._check_closed(real_ws, verb="changing", write=True):
                            return Verdict(
                                Decision.REFUSE,
                                part=part,
                                reason=closed.reason,
                                classification=result,
                                asked=(part,),
                            )
                service_name = self.policy.tables.remote_services.get(part.remote.program)
                if service_name is None:
                    continue
                reads_in_scope = True
                if part.remote.reads:
                    if has_cd:
                        reads_in_scope = False
                    elif self.scope.environment != "container":
                        allowed_roots = tuple(
                            os.path.realpath(r)
                            for r in (
                                self.workspace,
                                *self.scope.filesystem.read_roots,
                                *self.scope.filesystem.write_roots,
                                *self.toolchain_read_roots,
                                *((self.private_tmp,) if self.private_tmp else ()),
                                *(r for r in self.internal_read_roots if r),
                            )
                        )
                        for read_path in part.remote.reads:
                            real = self._real(self._absolute(read_path))
                            if not self._matches_paths((real,), allowed_roots):
                                return Verdict(
                                    Decision.ASK if self.can_ask else Decision.REFUSE,
                                    part=part,
                                    reason=(
                                        f"`{part.text}` reads `{real}`, which is outside the "
                                        "workspace and allowed filesystem roots"
                                    ),
                                    classification=result,
                                    asked=(part,),
                                    outside=True,
                                )
                programs = {part.remote.program, *re.findall(r"^timeout\b", part.text)}
                public_download = (
                    self._container_egress
                    and service_name == "huggingface"
                    and part.remote.command == "download"
                    and part.remote.effect == Effect.READ
                    and "huggingface.co" in self.scope.network.hosts
                )
                direct_safe = (
                    line_clean
                    and self.contained
                    and calls_directly(part)
                    and not (part.remote.paths and has_cd)
                    and reads_in_scope
                    and (public_download or all(map(self._is_installed, programs)))
                    and all(map(self._may_fill, part.remote.paths))
                )
                match = evaluate_remote_service(
                    self.scope,
                    service_name,
                    part,
                    origin_repo=self._effective_origin_repo() if service_name == "github" else None,
                    can_ask=self.can_ask,
                    mode_allows_write=mode_allows_write,
                    direct_safe=direct_safe,
                )
                if match is not None:
                    if match.outcome == "refuse":
                        return Verdict(
                            Decision.REFUSE,
                            part=part,
                            reason=match.reason,
                            classification=result,
                            asked=(part,),
                        )
                    if match.outcome == "ask":
                        return Verdict(
                            Decision.ASK,
                            part=part,
                            reason=match.reason,
                            classification=result,
                            asked=(part,),
                            outside=match.outside,
                        )
                    if match.outcome == "allow":
                        service_allowed.append(part)
                        service_reasons.append(match.reason)
                        if public_download:
                            brokered_services.append(part)
                elif (
                    public_download
                    and direct_safe
                    and mode_allows_write
                    and not (self.scope.services.huggingface.configured)
                ):
                    service_allowed.append(part)
                    brokered_services.append(part)
                    service_reasons.append(
                        "The anonymous download uses the container egress allowlist"
                    )
                continue

            match = evaluate_ssh(
                self.scope,
                part,
                judge=self._judge_remote,
                can_ask=self.can_ask,
                mode_allows_write=mode_allows_write,
                direct_safe=line_clean and self.contained and self._is_installed("ssh"),
            )
            if match is not None:
                if match.outcome == "allow":
                    service_allowed.append(part)
                    service_reasons.append(match.reason)
                    continue
                return Verdict(
                    Decision.REFUSE if match.outcome == "refuse" else Decision.ASK,
                    part=part,
                    reason=match.reason,
                    classification=result,
                    asked=(part,),
                    outside=match.outside,
                )

            # Scoped Kubernetes / AWS commands (not backed by a plugin yet).
            if self.scope.services.kubernetes.configured or self.scope.services.aws.configured:
                for prog, evaluator in (
                    ("kubectl", evaluate_kubernetes),
                    ("aws", evaluate_aws),
                ):
                    programs = {prog, *re.findall(r"^timeout\b", part.text)}
                    direct_safe = (
                        line_clean and self.contained and all(map(self._is_installed, programs))
                    )
                    match = evaluator(
                        self.scope, part, can_ask=self.can_ask, direct_safe=direct_safe
                    )
                    if match is None:
                        continue
                    if match.outcome == "refuse":
                        return Verdict(
                            Decision.REFUSE,
                            part=part,
                            reason=match.reason,
                            classification=result,
                            asked=(part,),
                        )
                    if match.outcome == "ask":
                        return Verdict(
                            Decision.ASK,
                            part=part,
                            reason=match.reason,
                            classification=result,
                            asked=(part,),
                            outside=match.outside,
                        )
                    if match.outcome == "allow":
                        service_allowed.append(part)
                        service_reasons.append(match.reason)
                    break

        if curl_allowed and not service_allowed and not result.flags and not result.assigns_new:
            others = [p for p in result.parts if p not in curl_allowed]
            if all(
                (p.effect == Effect.READ and not p.remote) or (p.script and p.effect == Effect.READ)
                for p in others
            ):
                code = tuple(p for p in result.parts if p in curl_allowed or p.script)
                return Verdict(
                    Decision.ALLOW,
                    part=curl_allowed[0],
                    reason=curl_reasons[0],
                    classification=result,
                    code=code,
                    access=frozenset({REGISTRIES}),
                    scoped=True,
                )

        if service_allowed and not curl_allowed and line_clean:
            others = [p for p in result.parts if p not in service_allowed]
            other_ok = all(
                p.remote is None
                and not runs_code(p)
                and not self.policy.access.uses_network(p)
                and all(row.get(k, Decision.REFUSE) == Decision.ALLOW for k in p.rows)
                for p in others
            )
            if self.path_rules and brokered_services != service_allowed:
                # The line runs outside the sandbox, which alone keeps a `cat` from closed files.
                other_ok = other_ok and all(_only_filters(p) for p in others)
                other_ok = other_ok and not any(
                    p.remote and (p.remote.paths or p.remote.here == Effect.WRITE)
                    for p in result.parts
                )
            if other_ok:
                return Verdict(
                    Decision.ALLOW,
                    part=service_allowed[0],
                    reason=service_reasons[0],
                    classification=result,
                    outside=brokered_services != service_allowed,
                    scoped=True,
                )

        return None

    def _only_writes(
        self, verdict: Verdict, result: Classification, stops: tuple[Part, ...]
    ) -> tuple[Part, ...]:
        """The parts asked about, if nothing would be asked about but variables where the mode
        allows writes. The step after reading is then writing, and not everything at once."""
        relaxed = self._orchestrator(result, held=stops, write=Decision.ALLOW)
        if relaxed.decision == Decision.REFUSE:
            return ()
        if any(p.flags or not is_assignment(p) for p in relaxed.asked):
            return ()
        return tuple(p for p in verdict.asked if p not in relaxed.asked)

    def check_call(self, tool: str, args: dict[str, Any]) -> Verdict | None:
        """The decision for a tool call; None if the policy has nothing to say about it."""

        def text(name: str) -> str:
            value = args.get(name)
            return value if isinstance(value, str) else ""

        if tool in self.mcp:
            return self._check_mcp(tool, self.mcp[tool])
        if tool == EXECUTE:
            return self.check(text("command"), requested_access(args))
        if tool in FILE_WRITE_TOOLS:
            return self.check_mutation(tool, text("file_path"))
        if tool == "grep":
            return self._check_search(text("path"), text("glob"), text("output_mode"))
        if tool == "ls":
            return self._check_read_boundary(text("path") or ".", verb="listing")
        if tool == "glob":
            return self._check_read_boundary(text("path") or ".", verb="searching")
        if tool in SEARCH_TOOLS and self._only_in_container(self._searched(text("path"))):
            return Verdict(
                Decision.REFUSE,
                reason=f"`{text('path')}` is outside the repository at "
                f"`{self.scope.container.workdir}`, which is all that `{tool}` can see",
            )
        if tool in FILE_READ_TOOLS:
            path = text(FILE_READ_TOOLS[tool])
            if tool in SEARCH_TOOLS and path:
                path = self._searched(path)
            return self._check_read(path)
        return None

    def _check_mcp(self, tool: str, effect: Effect) -> Verdict:
        """The decision for a tool of an MCP server: that for a command of the same class.

        The server runs outside the sandbox, so `liberal`, which relies on the sandbox, decides
        like `strict` here. Subagents only get tools that read."""
        part = Part(tool, effect, "mcp", key=tool)
        reason = _MCP_REASONS[effect].format(tool=tool)
        if self.setting is None:
            decision = Decision.ALLOW if effect == Effect.READ else Decision.REFUSE
        else:
            setting = "strict" if self.setting == "liberal" else self.setting
            decision = self.policy.orchestrator[setting][effect.value]
        if decision == Decision.REFUSE:
            reason += ", which is refused in this run."
        return Verdict(decision, part=part, reason=reason, asked=(part,))

    def _stops(self, result: Classification) -> tuple[Part, ...]:
        if not self.contained:
            return ()
        return tuple(
            p
            for p in result.parts
            if _STOPS.search(p.rule)
            and p.effect == Effect.UNKNOWN
            and not p.flags
            and p.untainted is None
        )

    def _stop(self, result: Classification, stops: tuple[Part, ...]) -> Verdict | None:
        """A line that stops programs and otherwise only reads. What the agent left running
        from an earlier command can only be stopped from outside the sandbox, so what would be
        stopped is looked up. None if that cannot be told."""
        others = [p for p in result.parts if p not in stops]
        plain = all(p.effect == Effect.READ and not p.flags and not p.remote for p in others)
        if not plain or self.targets is None or re.search(r"[$`]|[<>]\(", result.command):
            return None
        found = [(part, self.targets(part.text)) for part in stops]
        if any(targets is None for _, targets in found):
            return None
        for part, targets in found:
            if targets.foreign:
                more = len(targets.foreign) - 1
                reason = (
                    f"`{shorten(part.text)}` would stop a program that the agent did not start "
                    f"in this session: {targets.foreign[0]}" + (f" and {more} more" if more else "")
                )
                return Verdict(
                    Decision.ASK,
                    part=part,
                    reason=reason,
                    classification=result,
                    asked=stops,
                    outside=True,
                )
        if not any(targets.own for _, targets in found):
            # Nothing to stop. Inside, where a program that starts right now is safe too.
            return Verdict(Decision.ALLOW, classification=result, code=stops)
        decision = self.policy.orchestrator[self.setting][Effect.WRITE.value]
        return Verdict(
            decision,
            part=stops[0],
            reason=f"`{shorten(stops[0].text)}` stops a program that the agent started",
            classification=result,
            asked=stops if decision == Decision.ASK else (),
            outside=True,
        )

    def _own_login(self, result: Classification) -> Verdict | None:
        """A line whose only commands beyond plain reads and writes are ones of a service's
        program, which may use its login. In the sandbox they would have neither the login nor the
        network. None if the line is anything else, or if the policy asks about what it does at
        the service."""
        if (
            not self.contained
            or result.assigns
            or _BACKGROUND.search(result.command)
            or re.search(r"[$`]|[<>]\(", result.command)
        ):
            return None
        row = self.policy.orchestrator[self.setting]
        found: Part | None = None
        asked: list[Part] = []
        for part in result.parts:
            if part.flags or part.effect not in (Effect.READ, Effect.WRITE):
                return None
            if part.remote is not None:
                there, *here = part.rows
                if row[there] != Decision.ALLOW or not calls_directly(part):
                    return None
                if part.remote.paths and any(p.rule == "cd" for p in result.parts):
                    return None  # the paths are relative to a directory that is not followed here
                programs = {part.remote.program, *re.findall(r"^timeout\b", part.text)}
                if not all(map(self._is_installed, programs)):
                    return None
                if not all(map(self._may_fill, part.remote.paths)):
                    return None
                found = found or part
            elif runs_code(part) or self.policy.access.uses_network(part):
                return None
            else:
                here = part.rows
            if any(row[key] == Decision.REFUSE for key in here):
                return None
            if any(row[key] == Decision.ASK for key in here):
                asked.append(part)
        if found is None:
            return None
        program = found.remote.program
        reason = f"`{shorten(found.text)}` uses the login of `{program}`"
        if not asked:
            return Verdict(
                Decision.ALLOW, part=found, reason=reason, classification=result, outside=True
            )
        if found in asked:
            part, reason = found, reason + " and writes files"
        else:
            part = asked[0]
            reason = _describe(part)
        return Verdict(
            Decision.ASK,
            part=part,
            reason=reason,
            classification=result,
            asked=tuple(asked),
            outside=True,
        )

    def _is_installed(self, program: str) -> bool:
        """Whether the shell finds the program where the agent does not write: one from the
        workspace could be anything, and would run outside the sandbox."""
        path = shutil.which(program, path=self.path)
        return path is not None and not self._is_reachable(path)

    def _is_reachable(self, path: str) -> bool:
        return any(self._in_reach(p) for p in (os.path.abspath(path), os.path.realpath(path)))

    def _is_replaced(self, part: Part) -> bool:
        """Whether the program that would get its login is one from where the agent writes."""
        if part.remote is None:
            return False
        path = shutil.which(part.remote.program, path=self.path)
        return path is not None and self._is_reachable(path)

    def _in_reach(self, path: str) -> bool:
        roots = (self.workspace, *self.policy.tables.temp_dirs)
        roots = {r for root in roots for r in (os.path.normpath(root), os.path.realpath(root))}
        return any(path == r or path.startswith(r.rstrip("/") + "/") for r in roots)

    def _may_fill(self, path: str) -> bool:
        """Whether a command may write files of any name below `path`."""
        target = self._real(self._absolute(path))
        holds_policy = any(
            p.startswith(target.rstrip("/") + "/")
            for p in (*self.policy.protected, *self.policy.configuration)
        )
        return (
            self._in_reach(target)
            and self._check_closed(target, verb="changing", write=True) is None
            and not holds_policy
            and not self.protects(target)
            and ".git" not in target.lower().split("/")
        )

    def _needs_outside(self, result: Classification) -> Part | None:
        """A part that the sandbox of this session cannot serve: `ps` sees no other program."""
        if not self.contained:
            return None
        found = [p for p in result.parts if p.key in self.unsandboxed]
        if any(runs_code(p) and not p.script for p in result.parts):
            # What the line starts itself, `curl` and `pgrep` find from inside.
            found = [p for p in found if p.key not in (LOCAL_CURL, "pgrep")]
        return found[0] if found else None

    def _contain(
        self, verdict: Verdict, result: Classification, requested: frozenset[str]
    ) -> Verdict:
        """The sandbox for a line whose code the mode runs without a question.

        The limits hold for the line as a whole. So an installer gets the network by itself
        only if nothing else in the line runs code or sets a variable (`assigns_new`). An accepted script that
        only reads may stand next to it: nothing in its text could use a network.
        """
        code = tuple(p for p in result.parts if runs_code(p))
        if not code or (result.effect == Effect.READ and not requested):
            return verdict  # a known read stays inside anyway, and with less
        # A `pkill` next to other code needs nothing from the sandbox.
        stops = self._stops(result)
        code = tuple(p for p in code if p not in stops) or code
        verdict = replace(verdict, code=code)
        wants = requested
        if any(self.policy.access.is_installer(p) for p in code):
            alone = all(
                self.policy.access.is_installer(p) or (p.script and p.effect == Effect.READ)
                for p in code
            )
            if alone and not result.assigns_new:
                verdict = replace(verdict, access=frozenset({REGISTRIES}))
                # Enough for what an installer is known to do. Any other host is asked for by name.
                wants -= {NETWORK}
            elif NETWORK not in wants:
                wants |= {REGISTRIES}
        if (
            any(p.installs and not self._container_package(p) for p in code)
            and NETWORK not in wants
        ):
            wants |= {REGISTRIES}
        if NETWORK in wants and self.policy.access.is_given_registries(result):
            verdict = replace(verdict, access=verdict.access | {REGISTRIES})
            wants -= {NETWORK}
        if NETWORK in wants and self.policy.access.asks_registries(verdict.own_code):
            wants = wants - {NETWORK} | {REGISTRIES}
        wants -= verdict.access
        return verdict.wanting(wants) if wants else verdict

    @property
    def _mounted_as(self) -> str:
        if self.scope.environment != "container":
            return ""
        return os.path.normpath(self.scope.container.workdir)

    @property
    def _reachable_services(self) -> frozenset[str] | None:
        """What `curl` reaches in a container session without leaving it. A name that the scope
        denies stays an ordinary host, and is refused as one."""
        if self.scope.environment != "container":
            return None
        net = self.scope.network
        return frozenset(
            name.lower()
            for name in self.services
            if not match_host(name, net.deny_hosts)
            and not match_host(name, net.governance_deny_hosts)
        )

    def _stays_in_container(self, part: Part) -> bool:
        """Whether the part only concerns the container itself and its companions."""
        if self.scope.environment != "container":
            return False
        if part.enclosed and not part.installs:
            return part.effect in (Effect.WRITE, Effect.UNKNOWN)
        # Its /tmp is its own, and goes away with it.
        contained = part.key == LOCAL_CURL or part.rule == TO_TEMPORARY
        return contained and part.effect == Effect.WRITE

    @property
    def _container_egress(self) -> bool:
        return (
            self.scope.environment == "container"
            and self.scope.network.mode == "allowlist"
            and bool(self.scope.network.hosts)
        )

    def _container_package(self, part: Part) -> bool:
        return self._container_egress and part.key in _CONTAINER_PACKAGE_WRITES

    def _absolute(self, path: str) -> str:
        """The path that a file tool means. In a container session it is one of the container:
        the workspace is where this machine has it, and see `_only_in_container` for the rest."""
        if self.scope.environment != "container":
            return os.path.normpath(os.path.join(self.workspace, os.path.expanduser(path)))
        if path == "~" or path.startswith("~/"):
            path = CONTAINER_HOME + path[1:]
        path = os.path.normpath(os.path.join(self._mounted_as, path))
        path = "/" + path.lstrip("/")
        return os.path.normpath(os.path.join(self.workspace, self.scope.checkout_path(path)))

    def _only_in_container(self, absolute: str) -> bool:
        """Whether a path from `_absolute` names a place in the container that this machine does
        not have. What is found here under that name is something else."""
        if self.scope.environment != "container":
            return False
        roots = (os.path.normpath(self.workspace), os.path.realpath(self.workspace))
        return not self._matches_paths((absolute,), roots)

    def _real(self, absolute: str) -> str:
        return absolute if self._only_in_container(absolute) else os.path.realpath(absolute)

    def _searched(self, path: str) -> str:
        """The place that a code search tool means. Without a container it takes every path as
        relative to the workspace."""
        if self.scope.environment != "container":
            path = os.path.join(self.workspace, path.lstrip("/"))
        return self._absolute(path or ".")

    def tool_path(self, tool: str, path: str) -> str:
        """The path of a call as the tool of a container session takes it."""
        if tool in SEARCH_TOOLS:
            return os.path.relpath(self._searched(path), os.path.normpath(self.workspace))
        return self.shown_path(self._absolute(path))

    def shown_path(self, path: str) -> str:
        """A path from `_absolute`, or the real one behind it, as the agent knows it."""
        for root in (os.path.normpath(self.workspace), os.path.realpath(self.workspace)):
            if self._matches_paths((path,), (root,)):
                return self.scope.shown_path(path, root)
        return path

    def is_store(self, path: str) -> bool:
        """Whether the harness serves the path from its own files."""
        stores = _STORES if self.scope.environment == "container" else _STORES[:1]
        return self._matches_paths((path,), stores)

    @property
    def _exposure_rules(self) -> ExposureRules:
        return ExposureRules(self.policy.tables.credentials, self.credentials, self.home)

    def _exposed(self, what: str, exposure: Exposure) -> Verdict | None:
        reason = _included(exposure) if exposure.included else f"{what} exposes credentials"
        part = Part(what, Effect.READ, "read", frozenset({SECRET}), exposure=exposure)
        if self.setting is None:
            return Verdict(Decision.REFUSE, part=part, reason=reason + ".")
        auto_refuse = _auto_refuse_exposure(exposure)
        decision = (
            Decision.REFUSE if auto_refuse else self.policy.orchestrator[self.setting][SECRET]
        )
        if decision == Decision.ALLOW:
            return None
        if decision == Decision.REFUSE and not auto_refuse:
            reason += f", which is refused in a `{self.setting}` run."
        return Verdict(decision, part=part, reason=reason, asked=() if auto_refuse else (part,))

    def _check_read_boundary(self, path: str, *, verb: str = "reading") -> Verdict | None:
        raw = path or "."
        if "\x00" in raw:
            return Verdict(Decision.REFUSE, reason="A native read needs a valid path")
        if raw.startswith("/") and self.is_store(os.path.normpath(raw)):
            return None
        if self.scope.environment == "container":
            return None  # as in the shell, which has no more and no less
        absolute = self._absolute(raw)
        real = os.path.realpath(absolute)
        if closed := self._check_closed(real, verb=verb):
            return closed
        roots = [
            self.workspace,
            *self.scope.filesystem.read_roots,
            *self.scope.filesystem.write_roots,
            *self.toolchain_read_roots,
        ]
        if self.private_tmp:
            roots.append(self.private_tmp)
        roots.extend(r for r in self.internal_read_roots if r)
        allowed_roots = tuple(os.path.realpath(r) for r in roots)
        if self._matches_paths((real,), allowed_roots):
            return None
        if self.scope.filesystem.read_roots or self.scope.filesystem.write_roots:
            reason = f"{verb} `{real}` is outside the workspace and allowed `filesystem.read_roots`"
        else:
            reason = f"{verb} `{real}` is outside the workspace"
        if self.can_ask:
            return Verdict(Decision.ASK, reason=reason, read_target=real)
        return Verdict(Decision.REFUSE, reason=reason)

    def _check_read(self, path: str) -> Verdict | None:
        if not path:
            return None
        if "\x00" in path:
            return Verdict(Decision.REFUSE, reason="A native read needs a valid path")
        absolute = self._absolute(path)
        if closed := self._check_closed(self._real(absolute), verb="reading"):
            return closed
        rules = self.policy.tables.credentials
        # The name as given, and the file behind a symbolic link.
        names = (absolute, self._real(absolute))
        if any(rules.is_file(p) or p in self.credentials.paths for p in names):
            return self._exposed(f"reading `{path}`", self._exposure_rules.file(absolute, path))
        return self._check_read_boundary(path, verb="reading")

    def _check_search(self, path: str, glob: str, output_mode: str) -> Verdict | None:
        """The `grep` tool: ripgrep with hidden files, without those that git ignores."""
        boundary = self._check_read_boundary(path or ".", verb="searching")
        if boundary is not None:
            return boundary
        if output_mode != "content":
            return None  # file names and counts
        direct = self._check_read(path)
        if direct is not None:
            return direct
        # The sources are real paths.
        absolute = self._absolute(path or ".")
        if self._only_in_container(absolute):
            return None  # the workspace's credentials are hidden there
        base = os.path.realpath(absolute)
        found = self._exposure_rules.below(
            [base],
            lambda name: "Narrow the search with `path` or `glob`, or ask for file names only.",
            lambda relative, source: ripgrep_reaches(
                relative,
                globs=[glob] if glob else [],
                ignored=source in self.credentials.ignored,
                hidden=True,
            ),
        )
        if not found:
            return None
        return self._exposed(f"a search that includes `{found[0].what}`", found[0])

    def _check_delete(self, path: str) -> Verdict:
        """The `delete` tool: the same decision as `rm`."""
        foreign = self._only_in_container(self._absolute(path))
        if self.scope.environment == "container":
            full = self._absolute(path)
        else:
            full = os.path.join(self.workspace, os.path.expanduser(path)).rstrip("/")
        absolute = full if foreign else self._zones.leads_to(full, itself=True)[0]
        root = os.path.normpath(self.workspace)
        inside = absolute == root or absolute.startswith(root + "/")
        # A workspace may itself be below /tmp; what is in it is not temporary.
        holds_workspace = root.startswith(absolute.rstrip("/") + "/")
        temporary = not (inside or holds_workspace) and any(
            absolute.startswith(d + "/") for d in self.policy.tables.temp_dirs
        )
        ephemeral = not foreign and self._zones.is_ephemeral(absolute)
        only_link = inside and os.path.islink(absolute)
        free = temporary or ephemeral or only_link
        effect = Effect.WRITE if free else Effect.DESTRUCTIVE
        part = Part(f"delete {path}", effect, "delete", ephemeral=ephemeral)
        reason = _describe(part)
        if self.setting is None:
            return Verdict(Decision.REFUSE, part=part, reason=reason + ".")
        decision = self.policy.orchestrator[self.setting][part.rows[0]]
        if decision == Decision.REFUSE:
            reason += f", which is refused in a `{self.setting}` run."
        found = self.setting == "liberal" and effect == Effect.DESTRUCTIVE
        marker = effect.value if found else None
        return Verdict(decision, part=part, reason=reason, marker=marker, asked=(part,))

    def mutation_path(self, tool: str, path: str) -> str:
        return self._behind(path, itself=tool == "delete")

    def credential_scope(self, tool: str, args: dict[str, Any]) -> tuple[str, ...] | None:
        """Named paths to inspect, or None for a call that can visit the workspace tree."""
        if tool in ("ls", "glob"):
            return ()
        if tool == EXECUTE or (
            tool in FILE_READ_TOOLS and tool not in ("read_file", "read_span", "outline")
        ):
            return None
        if tool in FILE_WRITE_TOOLS:
            argument = "file_path"
        elif tool in FILE_READ_TOOLS:
            argument = FILE_READ_TOOLS[tool]
        else:
            return ()
        path = args.get(argument)
        if not isinstance(path, str) or not path or "\x00" in path:
            return ()
        if tool in ("read_span", "outline"):
            path = self._searched(path)
        absolute = self._absolute(path)
        if self._only_in_container(absolute):
            return None if tool == "delete" else ()
        target = self.mutation_path(tool, path)
        if tool == "delete":
            try:
                if stat.S_ISDIR(os.lstat(target).st_mode):
                    return None
            except FileNotFoundError:
                pass
            except OSError:
                return None
        return (absolute, target)

    def check_mutation(self, tool: str, path: str, *, target: str | None = None) -> Verdict | None:
        if not path or "\x00" in path:
            return Verdict(Decision.REFUSE, reason="A native mutation needs a valid file path")
        target = self.mutation_path(tool, path) if target is None else target
        verdict = self.check_file(path, itself=tool == "delete", target=target)
        if verdict is None and tool == "delete":
            verdict = self._check_delete(path)
        if verdict is not None and verdict.decision == Decision.ASK:
            verb = {"write_file": "Write", "edit_file": "Edit", "delete": "Delete"}[tool]
            return replace(
                verdict,
                reason=f"{verdict.reason.rstrip('.')}. {verb} resolved target `{target}`",
                mutation_target=target,
            )
        return verdict

    def check_file(
        self, path: str, *, itself: bool = False, target: str | None = None
    ) -> Verdict | None:
        """The decision for a file tool that writes `path`; None if the policy does not care.
        `itself`: the tool removes a symbolic link, and not what it names."""
        absolute = self._absolute(path)
        real = self._behind(path, itself) if target is None else target
        scope = self._check_writable(real)
        if scope is not None and scope.decision == Decision.REFUSE:
            return scope
        if itself and not os.path.islink(real) and self.path_rules.limits_below(real):
            return Verdict(
                Decision.REFUSE,
                reason=f"deleting `{real}` is not allowed: scope.yaml closes something in it",
            )
        rules = self.policy.tables.credentials
        names = (absolute, real)
        credential = any(rules.is_file(p) or p in self.credentials.paths for p in names)
        credential |= self._matches_paths(names, tuple(os.path.expanduser(p) for p in rules.logins))
        if itself:
            credential |= self._matches_paths(self.credentials.paths, (real,))
        sensitive = scope
        if credential:
            secret = (
                self.policy.orchestrator[self.setting][SECRET] if self.setting else Decision.REFUSE
            )
            decision = (
                Decision.ASK if self.can_ask and secret != Decision.REFUSE else Decision.REFUSE
            )
            reason = f"`{real}` contains or protects credentials"
            sensitive = Verdict(
                decision,
                reason=f"{scope.reason} and contains or protects credentials" if scope else reason,
            )
            if sensitive.decision == Decision.REFUSE:
                return sensitive
        guarded = (*self.policy.configuration, *self.policy.settings)
        ws_scope = self._workspace_scope_paths()
        descendants = tuple(p for p in (*guarded, *self.policy.protected, *ws_scope) if p != real)
        if itself and self._matches_paths(descendants, (real,)):
            return Verdict(Decision.REFUSE, reason=f"`{real}` contains protected harness files")
        if self._matches_paths(names, ws_scope):
            return Verdict(
                Decision.REFUSE,
                reason=f"`{path}` holds the workspace permission scope, which an agent may not change",
            )
        if self._matches_paths(names, guarded):
            decision = self._check_configuration(path, names)
            return (sensitive or decision) if decision.decision == Decision.ALLOW else decision
        if not self._matches_paths(names, self.policy.protected):
            if any(is_git_config(p) for p in (absolute, real)):
                return self._check_flagged(path, GIT_CONFIG, _GIT_REASON) or sensitive
            if itself and os.path.islink(real):
                # Without a link `node_modules` the packages are still there.
                packages = (os.path.dirname(absolute), os.path.dirname(real))
            else:
                packages = (absolute, real)
            if self._is_installed_package(
                packages[0], self.workspace
            ) or self._is_installed_package(packages[1], os.path.realpath(self.workspace)):
                return self._check_flagged(path, INSTALLED, _INSTALLED_REASON) or sensitive
            return sensitive
        reason = f"`{path}` is a permission policy file"
        if os.path.realpath(self._absolute(path)) == os.path.realpath(mcp_servers_file()):
            reason = f"`{path}` sets which MCP servers the harness starts"
        if self.can_ask:
            return Verdict(Decision.ASK, reason=reason)
        return Verdict(
            Decision.REFUSE,
            reason=reason + ", which an agent cannot change in this run.",
        )

    def _check_configuration(self, path: str, names: tuple[str, ...]) -> Verdict:
        flag, what = CONFIGURATION, "is part of the user's configuration of the harness"
        if self._matches_paths(names, self.policy.settings):
            flag, what = SETTINGS, "holds the user's settings for what an agent may do"
        elif os.path.realpath(self._absolute(path)) == os.path.realpath(mcp_servers_file()):
            what = "sets which MCP servers the harness starts"
        part = Part(f"write {path}", Effect.WRITE, "write", frozenset({flag}))
        decision = self._configuration_rows()[flag]
        reason = f"`{path}` {what}"
        if decision == Decision.REFUSE:
            reason += ", which an agent may not change"
        return Verdict(decision, part=part, reason=reason, asked=(part,))

    def _configuration_rows(self) -> dict[str, Decision]:
        changing = self.policy.agent_configuration if self.can_ask else Decision.REFUSE
        return {CONFIGURATION: changing, SETTINGS: Decision.REFUSE}

    def _is_installed_package(self, path: str, workspace: str) -> bool:
        relative = os.path.relpath(path, os.path.normpath(workspace))
        return not relative.startswith("..") and self.policy.tables.ephemeral.is_installed(relative)

    def _check_flagged(self, path: str, flag: str, why: str) -> Verdict | None:
        part = Part(f"write {path}", Effect.WRITE, "write", frozenset({flag}))
        reason = f"writing `{path}` {why}"
        row = self.policy.orchestrator[self.setting] if self.setting else {}
        decision = row.get(flag, Decision.REFUSE)
        if decision == Decision.ALLOW:
            return None
        if decision == Decision.REFUSE:
            reason += ", which is refused in this run."
        return Verdict(decision, part=part, reason=reason, asked=(part,))

    def _check_writable(self, target: str) -> Verdict | None:
        base_roots = self.writable if self.writable is not None else (self.workspace,)
        if self._only_in_container(target):
            if self.writable is None and self._matches_paths((target,), ("/tmp",)):
                return None  # its own, and gone with it
            place = f"`{self._mounted_as}`"
            return Verdict(
                Decision.REFUSE,
                reason=f"`{target}` cannot be changed. In the container only {place} can be"
                if self.writable is not None
                else f"`{target}` cannot be changed. In the container only {place} and `/tmp` can be",
            )
        if closed := self._check_closed(target, verb="changing", write=True):
            return closed
        extra = self.scope.filesystem.write_roots if self.setting is not None else ()
        roots = (*base_roots, *extra)
        if self._matches_paths((target,), tuple(os.path.realpath(root) for root in roots)):
            return None
        reason = (
            f"`{target}` is outside the workspace and allowed `filesystem.write_roots`"
            if extra
            else f"`{target}` is outside the workspace"
        )
        if self.can_ask:
            return Verdict(Decision.ASK, reason=reason)
        if self.setting is None:
            reason = f"`{target}` is not among the files that this task may write."
        return Verdict(Decision.REFUSE, reason=reason)

    @staticmethod
    def _matches_paths(paths: tuple[str, ...], roots: tuple[str, ...]) -> bool:
        return any(
            p == root or p.startswith(root.rstrip(os.sep) + os.sep) for p in paths for root in roots
        )

    def protects(self, path: str) -> bool:
        return self._is_below(path, (*self.policy.protected, *self.policy.configuration))

    def _behind(self, path: str, itself: bool = False) -> str:
        """The real path; of a link `itself`, the real path of its directory and its name."""
        full = self._absolute(path).rstrip("/") or "/"
        if self._only_in_container(full):
            return full
        parent, last = os.path.split(full)
        if itself and last not in ("", ".", ".."):
            return os.path.join(os.path.realpath(parent), last)
        return os.path.realpath(full)

    def _is_below(self, path: str, places: tuple[str, ...], itself: bool = False) -> bool:
        resolved = self._behind(path, itself)
        return any(
            resolved == guarded or resolved.startswith(guarded + os.sep) for guarded in places
        )

    def _orchestrator(
        self,
        result: Classification,
        held: tuple[Part, ...] = (),
        write: Decision | None = None,
    ) -> Verdict:
        """`held` are parts that stop programs, in a line where the sandbox only lets them reach
        what the line itself starts. `write` takes the place of what the mode says about writes."""
        row = {**self.policy.orchestrator[self.setting], **self._configuration_rows()}
        if write is not None:
            row = {**row, Effect.WRITE.value: write}
        decision, part = Decision.ALLOW, None
        asked: list[Part] = []
        rules = self.policy.access
        for candidate in result.parts:
            effect = candidate.effect
            package = self._container_package(candidate)
            if (
                self.contained
                and effect == Effect.UNKNOWN
                and (candidate.held or rules.is_installer(candidate) or package)
            ):
                effect = Effect.WRITE  # like a project's own commands, since the sandbox holds it
            if candidate in held:
                effect = Effect.WRITE
            plain = effect == candidate.effect  # not judged as another class above
            rows = candidate.rows if plain or candidate.remote else (effect.value,)
            for key in (*rows, *sorted(candidate.flags)):
                found = row.get(key, Decision.REFUSE)
                if key == SECRET and _auto_refuse_exposure(candidate.exposure):
                    found = Decision.REFUSE
                if key in rows and self._stays_in_container(candidate):
                    found = Decision.ALLOW  # the isolated network is the boundary
                uses_network = self.contained and not package and rules.uses_network(candidate)
                if found == Decision.ALLOW and (uses_network or self._is_replaced(candidate)):
                    found = Decision.ASK
                # Among parts with the same decision, name the one with the worst class:
                # the `rm`, not the `export PATH` in front of it.
                worse = found == decision and part is not None
                # And rather the command than the variable set for it.
                worse = worse and (
                    candidate.severity > part.severity
                    or (
                        candidate.severity == part.severity
                        and is_assignment(part)
                        and not is_assignment(candidate)
                        and candidate.untainted not in (Effect.READ, Effect.WRITE)
                    )
                )
                if found == Decision.ASK and candidate not in asked:
                    # What is only unclear because of an earlier part (`PATH=...`) is settled
                    # by the answer about that part.
                    own = candidate.untainted
                    settled = own is not None and row[own.value] == Decision.ALLOW
                    if not settled or candidate.flags or candidate.remote:
                        asked.append(candidate)
                if found.rank > decision.rank or worse:
                    decision, part = found, candidate
        if part is None:
            marker = None
            if self.setting == "liberal" and result.effect == Effect.UNKNOWN:
                marker = "unclassified"
            elif self.setting == "liberal" and result.effect == Effect.DESTRUCTIVE:
                marker = "destructive"
            return Verdict(
                Decision.ALLOW,
                part=result.deciding if marker else None,
                classification=result,
                marker=marker,
            )
        reason = _describe(part)
        if (
            self.contained
            and part.remote is None
            and rules.uses_network(part)
            and (row[part.effect.value] != Decision.ASK)
        ):
            reason = f"`{shorten(part.text)}` uses the network"
        if decision == Decision.REFUSE and not _auto_refuse_exposure(part.exposure):
            reason += f", which is refused in a `{self.setting}` run."
        return Verdict(
            decision, part=part, reason=reason, classification=result, asked=tuple(asked)
        )

    def _subagent(self, result: Classification) -> Verdict:
        refused = max(
            (p for p in result.parts if not self._profile_allows(p)),
            key=lambda p: p.severity,
            default=None,
        )
        if refused is None:
            marker = "unclassified" if result.effect == Effect.UNKNOWN else None
            return Verdict(
                Decision.ALLOW,
                part=result.deciding if marker else None,
                classification=result,
                marker=marker,
            )
        reason = _describe(refused) + f", which the shell profile `{self.profile}` does not allow."
        return Verdict(Decision.REFUSE, part=refused, reason=reason, classification=result)

    def _profile_allows(self, part: Part) -> bool:
        if part.flags or part.remote or self.profile == "none":
            return False
        if part.effect == Effect.READ:
            return True
        if self.profile == "files":
            # Code runs, because the sandbox holds it to the files of the task.
            return self.sandboxed and part.effect in (Effect.WRITE, Effect.UNKNOWN)
        if self.profile != "scratch":
            return False
        if part.effect == Effect.WRITE:
            return part.confined is not False
        if part.effect == Effect.DESTRUCTIVE:
            # Only where every target is a literal path inside the scratch workspace.
            return part.confined is True
        return self.liberal  # unknown: runs, and is recorded, in a sandbox only


def requested_access(args: dict[str, Any]) -> frozenset[str]:
    """The `access` argument of an `execute` call, without what is not known."""
    value = args.get("access")
    if isinstance(value, str):
        value = [value]
    return (
        frozenset(a for a in value if isinstance(a, str) and a in ACCESS)
        if isinstance(value, list)
        else frozenset()
    )


# --- loading -----------------------------------------------------------------------------


def _decisions(
    where: str, columns: Any, allowed: tuple[str, ...]
) -> dict[str, dict[str, Decision]]:
    if not isinstance(columns, dict):
        raise PolicyError(f"{where}: 'orchestrator' must map a mode to decisions")
    out: dict[str, dict[str, Decision]] = {}
    for column, rows in columns.items():
        if column not in allowed:
            raise PolicyError(f"{where}: orchestrator column '{column}' is not one of {allowed}")
        if not isinstance(rows, dict):
            raise PolicyError(f"{where}: orchestrator.{column} must map a class to a decision")
        out[column] = {}
        for row, value in rows.items():
            if row not in ROWS:
                raise PolicyError(f"{where}: orchestrator.{column}: unknown class '{row}'")
            try:
                decision = Decision(value)
            except ValueError:
                raise PolicyError(
                    f"{where}: orchestrator.{column}.{row}: '{value}' is not allow, ask or refuse"
                ) from None
            if decision == Decision.ASK and column in HEADLESS:
                raise PolicyError(f"{where}: orchestrator.{column}.{row}: nobody can be asked")
            out[column][row] = decision
    return out


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise PolicyError(f"{path}: {exc}") from exc
    if not isinstance(data, dict):
        raise PolicyError(f"{path}: must be a mapping")
    return data


def load_policy(user_file: Path | None = None, plugins: tuple[Plugin, ...] | None = None) -> Policy:
    """Load the packaged policy, and on top of it a user's file for interactive sessions.

    The user's file may add or replace table entries (`commands`, `runners`) and decisions
    of the interactive columns (`orchestrator.ask|accept_edits|auto`), say whether an agent may
    change the configuration (`agent_configuration: forbid | ask`), add database columns
    that hold credentials (`sensitive_columns`), and switch plugins off or name packaged ones
    that a plugin of the user replaces (`plugins`). It cannot change the headless columns or the
    subagent profiles. With it come the user's plugins, from the directory next to it.

    `plugins` are used instead of all of those, and their examples are not checked: for `harness
    plugin build` and the tests.
    """
    digest = hashlib.sha256()
    tables_data = _read_yaml(TABLES_PATH)
    policy_data = _read_yaml(POLICY_PATH)
    scripts_data = _read_yaml(SCRIPTS_PATH)
    sensitive: tuple[str, ...] = ()
    for path in (TABLES_PATH, POLICY_PATH, SCRIPTS_PATH):
        digest.update(path.read_bytes())

    extra = set(policy_data) - {"orchestrator", "subagents"}
    if extra:
        raise PolicyError(f"{POLICY_PATH}: unknown keys {sorted(extra)}")
    orchestrator = _decisions(
        str(POLICY_PATH), policy_data.get("orchestrator"), INTERACTIVE + HEADLESS
    )
    for column in INTERACTIVE + HEADLESS:
        missing = [row for row in ROWS if row not in orchestrator.get(column, {})]
        if missing:
            raise PolicyError(f"{POLICY_PATH}: orchestrator.{column} lacks {missing}")
    subagents = policy_data.get("subagents") or {}
    for name, profile in subagents.items():
        if profile not in PROFILES:
            raise PolicyError(f"{POLICY_PATH}: subagents.{name}: '{profile}' is not in {PROFILES}")

    protected = [
        TABLES_PATH,
        POLICY_PATH,
        SCRIPTS_PATH,
        user_policy_file(),
        user_scope_file(),
        mcp_servers_file(),
    ]
    protected.append(registry_logins_file())
    protected.append(user_plugins_directory())
    user: dict[str, Any] = {}
    if user_file is not None and user_file.is_file():
        user = _read_yaml(user_file)
        extra = set(user) - {"commands", "runners", "orchestrator", "sensitive_columns", "plugins"}
        extra -= {"agent_configuration"}
        if extra:
            raise PolicyError(
                f"{user_file}: only commands, runners, orchestrator, plugins, "
                f"agent_configuration and sensitive_columns can be set here, not {sorted(extra)}"
            )
    agent_configuration = user.get("agent_configuration", "forbid")
    if agent_configuration not in _AGENT_CONFIGURATION:
        raise PolicyError(f"{user_file}: agent_configuration must be forbid or ask")
    disabled: frozenset[str] = frozenset()
    given = plugins is not None
    if plugins is None:
        plugins, disabled = _plugins(user_file, user.get("plugins"))
    for plugin in plugins:
        digest.update(f"{plugin.name}\0{len(plugin.raw)}\0".encode() + plugin.raw)
        protected += [p for p in plugin.directory.iterdir() if p.is_file()]
    tables_data = _with_plugins(tables_data, plugins, disabled, check=not given)
    if user_file is not None and user_file.is_file():
        columns = user.get("sensitive_columns") or []
        if not isinstance(columns, list) or not all(
            isinstance(c, str) and "." in c for c in columns
        ):
            raise PolicyError(f"{user_file}: sensitive_columns must be a list of 'table.column'")
        sensitive = tuple(columns)
        for column, rows in _decisions(
            str(user_file), user.get("orchestrator") or {}, INTERACTIVE
        ).items():
            orchestrator[column] = {**orchestrator[column], **rows}
        for key in ("commands", "runners"):
            entries = user.get(key) or {}
            if not isinstance(entries, dict):
                raise PolicyError(f"{user_file}: '{key}' must map a command name to an entry")
            other = "runners" if key == "commands" else "commands"
            for name in entries:
                tables_data.get(other, {}).pop(name, None)
                tables_data["remote"].pop(name, None)
            tables_data[key] = {**(tables_data.get(key) or {}), **entries}
        digest.update(user_file.read_bytes())
        protected.append(user_file)

    try:
        access = AccessRules.from_dict(tables_data.get("access") or {})
        tables = Tables.from_dict(tables_data)
    except ValueError as exc:
        raise PolicyError(f"{user_file or TABLES_PATH}: {exc}") from exc
    try:
        scripts = ScriptRules.from_dict(scripts_data, sensitive)
    except (KeyError, TypeError, ValueError) as exc:
        raise PolicyError(f"{SCRIPTS_PATH}: {exc}") from exc
    return Policy(
        tables=tables,
        access=access,
        scripts=scripts,
        orchestrator=orchestrator,
        subagents=dict(subagents),
        hash=digest.hexdigest()[:16],
        protected=tuple(dict.fromkeys(os.path.realpath(p) for p in protected)),
        plugins=plugins,
        disabled=disabled,
        configuration=_both(user_policy_file().parent),
        settings=_both(
            user_policy_file(),
            user_scope_file(),
            *([user_file] if user_file else []),
        ),
        agent_configuration=_AGENT_CONFIGURATION[agent_configuration],
    )


_AGENT_CONFIGURATION = {"forbid": Decision.REFUSE, "ask": Decision.ASK}


def _both(*paths: Path) -> tuple[str, ...]:
    """The paths as they are written, and where links lead."""
    return tuple(
        dict.fromkeys(p for path in paths for p in (os.path.abspath(path), os.path.realpath(path)))
    )


def _plugins(user_file: Path | None, settings: Any) -> tuple[tuple[Plugin, ...], frozenset[str]]:
    """The packaged plugins and, in an interactive session, the user's; and which are off."""
    try:
        packaged = {p.name: p for p in packaged_plugins()}
    except ValueError as exc:
        raise PolicyError(f"packaged plugins: {exc}") from exc
    settings = settings or {}
    if not isinstance(settings, dict) or set(settings) - {"disabled", "replace"}:
        raise PolicyError(f"{user_file}: 'plugins' may have only disabled and replace")
    for key, names in settings.items():
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise PolicyError(f"{user_file}: plugins.{key} must be a list of names")
    replaced = set(settings.get("replace") or ())
    found = dict(packaged)
    for directory in plugin_directories(user_file.with_name("plugins")) if user_file else ():
        name = directory.name
        if name in packaged and name not in replaced:
            raise PolicyError(
                f"{directory}: there is a packaged plugin '{name}'. To use yours, add it to "
                f"plugins.replace in {user_file}"
            )
        try:
            found[name] = read_plugin(directory)
        except (OSError, ValueError) as exc:
            raise PolicyError(f"{directory}: {exc}") from exc
    if missing := {n for n in replaced if n not in found or found[n].packaged}:
        raise PolicyError(f"{user_file}: plugins.replace: you have no plugin {sorted(missing)}")
    disabled = frozenset(settings.get("disabled") or ())
    if missing := disabled - set(found):
        raise PolicyError(f"{user_file}: plugins.disabled: there is no plugin {sorted(missing)}")
    return tuple(found[name] for name in sorted(found)), disabled


def _with_plugins(
    tables_data: dict[str, Any],
    plugins: tuple[Plugin, ...],
    disabled: frozenset[str],
    *,
    check: bool,
) -> dict[str, Any]:
    """The tables with the plugins, each checked against its examples."""
    try:
        merged = merge(tables_data, plugins, disabled)
        tables = Tables.from_dict(merged)
    except ValueError as exc:
        raise PolicyError(str(exc)) from exc
    for plugin in plugins if check else ():
        if plugin.name not in disabled and (problems := example_problems(plugin, tables)):
            raise PolicyError(f"{plugin.directory}: {problems[0]}")
    return merged


@cache
def default_policy() -> Policy:
    """The packaged policy alone: what headless runs, eval and subagents use."""
    return load_policy()
