"""Turn the class of a shell command into a decision: allow, ask the user, or refuse.

The policy is package data (`policy.yaml`, `commands.yaml`): the limit on what any agent may
do, kept out of the bundle so the improve loop cannot edit it. A `Gate` applies it for one
agent in one workspace. Design: proposals/shell_permissions_concept.md.
"""

from __future__ import annotations

import hashlib
import os
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cache
from pathlib import Path
from typing import Any

import yaml

from agent_harness.permissions.classifier import (
    PROTECTED,
    TABLES_PATH,
    Classification,
    ClassifierConfig,
    Effect,
    Part,
    Tables,
    classify,
)

POLICY_PATH = Path(__file__).with_name("policy.yaml")

INTERACTIVE = ("ask", "accept_edits", "auto")
HEADLESS = ("strict", "liberal")
PROFILES = ("none", "read", "scratch")
ROWS = ("read", "write", "unknown", "destructive", "secret", PROTECTED)
FILE_WRITE_TOOLS = frozenset({"write_file", "edit_file"})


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


@dataclass(frozen=True)
class Policy:
    tables: Tables
    orchestrator: dict[str, dict[str, Decision]]
    subagents: dict[str, str]
    # Identifies the tables and decisions a run had, next to the bundle hash.
    hash: str
    # The policy files themselves, as paths no agent may write without a question.
    protected: tuple[str, ...] = ()

    def profile(self, subagent: str, *, scratch_workspace: bool = False) -> str:
        profile = self.subagents.get(subagent, "none")
        if profile == "scratch" and not scratch_workspace:
            return "read"
        return profile

    def orchestrator_gate(self, setting: str, workspace: Path | str) -> Gate:
        if setting not in self.orchestrator:
            raise PolicyError(f"no orchestrator column '{setting}' in the policy")
        return Gate(self, str(workspace), setting=setting)

    def subagent_gate(
        self,
        subagent: str,
        workspace: Path | str,
        *,
        liberal: bool = False,
        scratch_workspace: bool = False,
    ) -> Gate:
        profile = self.profile(subagent, scratch_workspace=scratch_workspace)
        return Gate(self, str(workspace), profile=profile, liberal=liberal)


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

    def request_text(self) -> str:
        """What the user is shown with a question."""
        return self.reason or "This command needs approval."

    def refusal_text(self) -> str:
        """The tool result the model gets instead of the command's output."""
        text = f"Not run: {self.reason}"
        hint = _hint(self.part) if self.part else None
        return f"{text} {hint}" if hint else text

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
                }
                for p in result.parts
            ]
        if self.part is not None:
            out["deciding"] = self.part.text
        if self.marker:
            out["marker"] = self.marker
        return out


_HINTS = (
    ("inline code", "Put the code in a file in the workspace and run the file."),
    ("standard input", "Put the code in a file in the workspace and run the file."),
    ("outside the workspace", "Only paths inside the workspace can be written or deleted."),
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


def _hint(part: Part) -> str | None:
    if PROTECTED in part.flags:
        return "The permission policy files cannot be changed by an agent."
    return next((hint for needle, hint in _HINTS if needle in part.rule), None)


def _describe(part: Part) -> str:
    text = " ".join(part.text.split())
    if len(text) > 120:
        text = text[:117] + "..."
    if PROTECTED in part.flags:
        return f"`{text}` changes a permission policy file"
    detail = "" if part.rule in (part.effect.value, text.split(" ")[0]) else f" ({part.rule})"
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

    @property
    def can_ask(self) -> bool:
        return self.setting in INTERACTIVE

    def classify(self, command: str, cwd: str | None = None) -> Classification:
        config = ClassifierConfig(
            workspace=self.workspace,
            home=self.home,
            tables=self.policy.tables,
            protected=self.policy.protected,
        )
        return classify(command, cwd or self.workspace, config)

    def check(self, command: str) -> Verdict:
        """The decision for a shell command."""
        result = self.classify(command)
        if self.setting is not None:
            return self._orchestrator(result)
        return self._subagent(result)

    def check_file(self, path: str) -> Verdict | None:
        """The decision for a file tool that writes `path`; None if the policy does not care."""
        if not self.protects(path):
            return None
        reason = f"`{path}` is a permission policy file"
        if self.can_ask:
            return Verdict(Decision.ASK, reason=reason)
        return Verdict(
            Decision.REFUSE,
            reason=reason + ", which an agent cannot change in this run.",
        )

    def protects(self, path: str) -> bool:
        target = Path(path).expanduser()
        if not target.is_absolute():
            target = Path(self.workspace) / target
        resolved = os.path.realpath(target)
        return any(
            resolved == guarded or resolved.startswith(guarded + os.sep)
            for guarded in self.policy.protected
        )

    def _orchestrator(self, result: Classification) -> Verdict:
        row = self.policy.orchestrator[self.setting]
        decision, part = Decision.ALLOW, None
        for candidate in result.parts:
            for key in (candidate.effect.value, *sorted(candidate.flags)):
                found = row.get(key, Decision.REFUSE)
                # Among parts with the same decision, name the one with the worst class:
                # the `rm`, not the `export PATH` in front of it.
                worse = found == decision and part is not None
                worse = worse and candidate.effect.rank > part.effect.rank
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
        if decision == Decision.REFUSE:
            reason += f", which is refused in a `{self.setting}` run."
        return Verdict(decision, part=part, reason=reason, classification=result)

    def _subagent(self, result: Classification) -> Verdict:
        refused = max(
            (p for p in result.parts if not self._profile_allows(p)),
            key=lambda p: p.effect.rank,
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
        if part.flags or self.profile == "none":
            return False
        if part.effect == Effect.READ:
            return True
        if self.profile != "scratch":
            return False
        if part.effect == Effect.WRITE:
            return part.confined is not False
        if part.effect == Effect.DESTRUCTIVE:
            # Only where every target is a literal path inside the scratch workspace.
            return part.confined is True
        return self.liberal  # unknown: runs, and is recorded, in a sandbox only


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


def load_policy(user_file: Path | None = None) -> Policy:
    """Load the packaged policy, and on top of it a user's file for interactive sessions.

    The user's file may add or replace table entries (`commands`, `runners`) and decisions
    of the interactive columns (`orchestrator.ask|accept_edits|auto`). It cannot change the
    headless columns or the subagent profiles.
    """
    digest = hashlib.sha256()
    tables_data = _read_yaml(TABLES_PATH)
    policy_data = _read_yaml(POLICY_PATH)
    for path in (TABLES_PATH, POLICY_PATH):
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

    protected = [TABLES_PATH, POLICY_PATH, user_policy_file()]
    if user_file is not None and user_file.is_file():
        user = _read_yaml(user_file)
        extra = set(user) - {"commands", "runners", "orchestrator"}
        if extra:
            raise PolicyError(
                f"{user_file}: only commands, runners and orchestrator can be set here, "
                f"not {sorted(extra)}"
            )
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
            tables_data[key] = {**(tables_data.get(key) or {}), **entries}
        digest.update(user_file.read_bytes())
        protected.append(user_file)

    try:
        tables = Tables.from_dict(tables_data)
    except ValueError as exc:
        raise PolicyError(f"{user_file or TABLES_PATH}: {exc}") from exc
    return Policy(
        tables=tables,
        orchestrator=orchestrator,
        subagents=dict(subagents),
        hash=digest.hexdigest()[:16],
        protected=tuple(dict.fromkeys(os.path.realpath(p) for p in protected)),
    )


@cache
def default_policy() -> Policy:
    """The packaged policy alone: what headless runs, eval and subagents use."""
    return load_policy()
