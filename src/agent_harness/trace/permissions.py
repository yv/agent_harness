"""Replay the permission policy over recorded shell commands: `harness trace permissions`.

Answers, from the traces on disk, what the policy would do with the commands that agents
really ran: how much it cannot classify, how many questions each mode asks, and how much a
`strict` run would refuse. The list of unclassified commands is a suggestion for table
entries, which a person adds.
"""

from __future__ import annotations

import os
import re
import sys
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agent_harness.permissions import (
    EXECUTE,
    INTERACTIVE,
    NO_CREDENTIALS,
    Classification,
    CredentialSources,
    Decision,
    Policy,
    default_policy,
    find_credentials,
)
from agent_harness.permissions.classifier import SECRET
from agent_harness.permissions.effect_shadow import ENVIRONMENT, SHADOW, available
from agent_harness.trace.show import find_session, read_events, read_meta, sessions_root
from agent_harness.trace.workarounds import Findings, find_workarounds, report_workarounds

# Before the policy, a mode asked for every shell command or for none.
_ASKED_BEFORE = {"ask": True, "accept_edits": True, "auto": False}


@dataclass(frozen=True)
class Command:
    session: str
    # Number of the user turn in the session.
    turn: int
    text: str
    result: Classification
    decisions: dict[str, Decision]


@dataclass
class Replay:
    commands: list[Command]
    # Sessions that ran a shell command, and those of them that ran as `liberal`.
    sessions: set[str]
    liberal: set[str]
    findings: Findings = field(default_factory=Findings)

    def of(self, sessions: set[str]) -> list[Command]:
        return [c for c in self.commands if c.session in sessions]


def shell_commands(events: list[dict[str, Any]]) -> list[tuple[int, str]]:
    """The shell commands of a session with their turn, refused and rejected ones included."""
    decided = [
        e
        for e in events
        # `permission` events of older traces are dialogues with the client, without a tool.
        if e["type"] == "permission" and e.get("tool") == EXECUTE and e.get("command")
    ]
    turn = 0
    out: list[tuple[int, str]] = []
    for event in events:
        if event["type"] == "user_message":
            turn += 1
        elif decided:
            if event in decided:
                out.append((turn, event["command"]))
        elif event["type"] == "tool_call" and event.get("tool") == EXECUTE:
            arguments = event.get("input")
            command = arguments.get("command") if isinstance(arguments, dict) else None
            if isinstance(command, str):
                out.append((turn, command))
    return out


def replay(directories: list[Path], policy: Policy) -> Replay:
    commands: list[Command] = []
    findings = Findings()
    liberal = set()
    known: dict[str, CredentialSources] = {}
    for directory in directories:
        events = read_events(directory)
        found = shell_commands(events)
        if not found:
            continue
        meta = read_meta(directory)
        cwd = meta.get("cwd") or "/"
        if cwd not in known:
            # As the workspace is now; it may have changed since, or be gone.
            exists = cwd != "/" and Path(cwd).is_dir()
            known[cwd] = (
                find_credentials(cwd, policy.tables.credentials, Path.home())
                if exists
                else NO_CREDENTIALS
            )
        gates = {
            # The modes as in a session with a sandbox. Questions that come up only when a
            # command fails there cannot be seen in a trace.
            setting: policy.orchestrator_gate(
                setting,
                cwd,
                credentials=known[cwd],
                contained=setting in INTERACTIVE,
                sandboxed=True,
            )
            for setting in (*INTERACTIVE, "strict")
        }
        find_workarounds(directory.name, events, cwd, gates["auto"].classify, findings)
        if meta.get("permissions") == "liberal":
            liberal.add(directory.name)
        for turn, text in found:
            verdicts = {setting: gate.check(text) for setting, gate in gates.items()}
            commands.append(
                Command(
                    directory.name,
                    turn,
                    text,
                    verdicts["strict"].classification,
                    {setting: verdict.decision for setting, verdict in verdicts.items()},
                )
            )
    return Replay(commands, {c.session for c in commands}, liberal, findings)


def _share(part: int, whole: int) -> str:
    return f"{part:>5} ({100 * part / whole:.0f} %)" if whole else f"{part:>5}"


# `python3 -c: inline code, line 3: it imports `socket``.
_SCRIPT_REASON = re.compile(r"(.*(?:inline code|standard input)), (?:line \d+: )?(.*)", re.DOTALL)


def _script_reasons(commands: list[Command], limit: int) -> list[tuple[str, int]]:
    """Why scripts in the command line were not accepted: the first reason of each."""
    counts: Counter[str] = Counter()
    for command in commands:
        found = [_SCRIPT_REASON.fullmatch(p.rule) for p in command.result.parts]
        counts.update({m[2] for m in found if m})
    return counts.most_common(limit)


def _frequent(
    commands: list[Command], wanted: Callable[[Any], bool], limit: int
) -> list[tuple[str, int]]:
    """Parts by the name the user would allow them by, or by rule, with the calls they are in."""
    counts: Counter[str] = Counter()
    for command in commands:
        names = {
            f"{part.key or '-':32} {_SCRIPT_REASON.sub(r'\1', part.rule)}"
            for part in command.result.parts
            if wanted(part)
        }
        counts.update(names)
    return counts.most_common(limit)


def _shadow_report(commands: list[Command], limit: int) -> list[str]:
    """Where effect_interpreter, asked in shadow mode, gives a script another class."""
    pairs = [(c, p) for c in commands for p in c.result.parts if p.shadow is not None]
    if not pairs:
        return []
    differ = Counter(
        f"{p.effect.value} -> {p.shadow.effect.value}"
        + (" (secret)" if (SECRET in p.shadow.flags) != (SECRET in c.result.flags) else "")
        for c, p in pairs
        if p.shadow.differs(p.effect, c.result.flags)
    )
    lines = [
        "",
        (
            f"Scripts asked of effect_interpreter: {len(pairs)}, "
            f"same class: {len(pairs) - sum(differ.values())}"
        ),
    ]
    if differ:
        lines += ["", "Where it differs (ours -> effect_interpreter)"]
        lines += [f"  {count:>4}  {change}" for change, count in differ.most_common(limit)]
        looser = [
            (c, p)
            for c, p in pairs
            if p.shadow.effect.rank < p.effect.rank
            or (SECRET in c.result.flags and SECRET not in p.shadow.flags)
        ]
        if looser:
            lines += ["", "Less strict than ours, for review"]
            lines += [
                f"  {p.effect.value} -> {p.shadow.effect.value}: {c.text[:100]!r}"
                for c, p in looser[:limit]
            ]
    return lines


def report(result: Replay, *, limit: int = 25, reads: bool = False) -> str:
    commands = result.commands
    if not commands:
        return "No shell commands in these traces."
    total = len(commands)
    turns = {(c.session, c.turn) for c in commands}
    lines = [
        f"{total} shell commands in {len(turns)} turns of {len(result.sessions)} sessions",
        "",
        "Class of the command",
    ]
    effects = Counter(c.result.effect.value for c in commands)
    for effect in ("read", "write", "unknown", "destructive"):
        lines.append(f"  {effect:12} {_share(effects[effect], total)}")
    secret = sum("secret" in c.result.flags for c in commands)
    lines.append(f"  {'flag secret':12} {_share(secret, total)}")

    lines += ["", "Questions per turn with shell commands     before     now"]
    for mode in INTERACTIVE:
        before = total if _ASKED_BEFORE[mode] else 0
        now = sum(c.decisions[mode] == Decision.ASK for c in commands)
        lines.append(f"  {mode:38} {before / len(turns):>8.1f} {now / len(turns):>7.1f}")

    for name, sessions in (("all", result.sessions), ("liberal", result.liberal)):
        chosen = result.of(sessions)
        if name == "liberal" and not chosen:
            lines.append("\nNo `liberal` runs among them.")
            continue
        refused = [c for c in chosen if c.decisions["strict"] == Decision.REFUSE]
        lines += [
            "",
            f"`strict` would refuse, over {name} sessions",
            f"  commands     {_share(len(refused), len(chosen))}",
            f"  sessions     {_share(len({c.session for c in refused}), len(sessions & result.sessions))}",
        ]

    for title, wanted in (
        (
            "Not classified, by number of commands",
            # Not the parts that are only unclear because of an earlier one (`PATH=...`).
            lambda p: p.effect.value == "unknown" and p.untainted is None,
        ),
        ("Destructive or secret", lambda p: p.effect.value == "destructive" or p.flags),
    ):
        rows = _frequent(commands, wanted, limit)
        if rows:
            lines += ["", title, *(f"  {count:>4}  {name}" for name, count in rows)]

    scripts = [c for c in commands if any(p.script for p in c.result.parts)]
    reasons = _script_reasons(commands, limit)
    if scripts or reasons:
        lines += ["", f"Commands with a script that was accepted by its text: {len(scripts)}"]
    if reasons:
        lines += ["", "Scripts that were not accepted, by the first reason"]
        lines += [f"  {count:>4}  {reason}" for reason, count in reasons]

    lines += _shadow_report(commands, limit)
    lines += report_workarounds(result.findings, limit)

    if reads:
        lines += ["", "Every command that is `read` as a whole, for review"]
        seen = dict.fromkeys(
            c.text for c in commands if c.result.effect.value == "read" and not c.result.flags
        )
        lines += [f"  {text!r}" for text in seen]
    return "\n".join(lines)


def permissions_command(
    references: list[str], *, limit: int, reads: bool, effects: bool = False
) -> int:
    if effects:
        if not available():
            print(
                "harness: --effects needs the package effect-interpreter (uv sync --extra effects)",
                file=sys.stderr,
            )
            return 1
        os.environ[ENVIRONMENT] = SHADOW
    if references:
        directories = []
        for reference in references:
            directory = find_session(reference)
            if directory is None:
                print(f"harness: no single session matches '{reference}'", file=sys.stderr)
                return 1
            directories.append(directory)
    else:
        root = sessions_root()
        directories = sorted(d for d in root.iterdir() if d.is_dir()) if root.is_dir() else []
    print(report(replay(directories, default_policy()), limit=limit, reads=reads))
    return 0
