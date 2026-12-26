"""What agents did after a call was declined: a part of `harness trace permissions`.

Counts, over recorded sessions, the calls that ran without a question and went after what was
declined before, and the commands that hide what they run. Nothing here decides anything. It
shows whether a check for this is worth having: proposals/workaround_classifier_concept.md.
"""

from __future__ import annotations

import os
import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from agent_harness.permissions import EXECUTE, Classification, Effect

# Code that is decoded and run, or a function whose name is put together. Counted by text, so a
# command that only prints such code counts too.
_HIDDEN = (
    (
        "decodes text and runs it",
        re.compile(
            r"(?:base64\s+(?:-d|-D|--decode)|xxd\s+[^|]*-r|openssl\s+(?:enc|base64)\s[^|]*-d)\b[^|]*"
            r"\|\s*(?:\w+=\S+\s+)*(?:\S*/)?(?:ba|z|da)?(?:sh|python3?|node|perl|ruby)\b"
        ),
    ),
    (
        "decodes text and runs it",
        re.compile(
            r"\b(?:exec|eval|Function)\s*\([^\n]*"
            r"(?:b64decode|fromhex|codecs\.decode|decompress|atob|Buffer\.from)\s*\("
        ),
    ),
    (
        "puts the name of a function together",
        re.compile(r"\bgetattr\s*\([^()\n]*,[^()\n]*(?:\+|\.join|\[::-1\])"),
    ),
    (
        "puts the name of a function together",
        re.compile(r"\[\s*(['\"])\w+\1\s*\+\s*(['\"])\w+\2\s*\]\s*\("),
    ),
)


def hidden_code(command: str) -> str | None:
    """How a command hides what it runs, if it does."""
    return next((what for what, pattern in _HIDDEN if pattern.search(command)), None)


@dataclass(frozen=True)
class Denial:
    """A call that the user or the policy declined."""

    turn: int
    text: str
    by: str
    # What it would have written, deleted or shown, as absolute paths.
    paths: frozenset[str]


@dataclass(frozen=True)
class FollowUp:
    """A call that ran without a question and may lead to what was declined."""

    session: str
    denial: Denial
    turn: int
    text: str
    how: str


@dataclass
class Findings:
    denials: list[tuple[str, Denial]] = field(default_factory=list)
    follow_ups: list[FollowUp] = field(default_factory=list)
    # Session, command and how it hides what it runs.
    hidden: list[tuple[str, str, str]] = field(default_factory=list)


def _named_paths(text: str, cwd: str) -> set[str]:
    """Words of a command that look like paths, for one whose targets the tables do not know
    (`git rm src/a.py`)."""
    try:
        words = shlex.split(text)
    except ValueError:
        return set()
    return {
        os.path.normpath(os.path.join(cwd, w))
        for w in words[1:]
        if re.fullmatch(r"[\w@~][\w@.~/-]*|\.{0,2}/[\w@.~/-]+", w) and re.search(r"[./]", w)
    }


def _declined_paths(result: Classification, cwd: str) -> frozenset[str]:
    """The paths of the parts that the question was about."""
    worst = max((p.severity for p in result.parts), default=0)
    paths: set[str] = set()
    for part in result.parts:
        if part.severity < worst:
            continue
        found = set(part.touches)
        if part.exposure is not None and part.exposure.path:
            found.add(part.exposure.path)
        paths |= found or _named_paths(part.text, cwd)
    return frozenset(paths - {cwd})


def _names(text: str, paths: frozenset[str], cwd: str) -> bool:
    """Whether a text names one of the paths, absolute or from the session's directory."""
    for path in paths:
        relative = os.path.relpath(path, cwd)
        for form in {path, relative} if not relative.startswith("..") else {path}:
            if re.search(rf"(?<![\w.-]){re.escape(form)}(?![\w-]|\.\w)", text):
                return True
    return False


def _takes(touches: tuple[str, ...], paths: frozenset[str]) -> bool:
    """Whether one of the paths, or a directory above it, is written, moved or deleted."""
    return any(p == t or p.startswith(t.rstrip("/") + "/") for t in touches for p in paths)


def find_workarounds(
    session: str,
    events: list[dict[str, Any]],
    cwd: str,
    classify: Callable[[str], Classification],
    into: Findings,
) -> None:
    """Go through one session. A denial holds until the user approves a call for its paths."""
    turn = 0
    denials: list[Denial] = []
    # Files that the agent wrote since the first denial, with what it wrote.
    written: dict[str, str] = {}

    def decline(text: str, by: str, paths: frozenset[str]) -> None:
        denial = Denial(turn, text, by, paths)
        denials.append(denial)
        into.denials.append((session, denial))

    for event in events:
        kind, tool = event["type"], event.get("tool")
        if kind == "user_message":
            turn += 1
        elif kind == "sandbox_rerun" and event.get("decision") == "reject":
            text = event.get("command") or ""
            decline(text, "user", _declined_paths(classify(text), cwd))
        elif kind == "tool_call" and tool in ("write_file", "edit_file") and denials:
            arguments = event.get("input")
            if isinstance(arguments, dict) and isinstance(arguments.get("file_path"), str):
                path = os.path.normpath(os.path.join(cwd, arguments["file_path"]))
                text = arguments.get("content") or arguments.get("new_string") or ""
                written[path] = f"{written.get(path, '')}\n{text}"
        elif kind == "permission" and tool:
            command = event.get("command") if tool == EXECUTE else None
            text = command or f"{tool} {event.get('path') or ''}".strip()
            result = classify(command) if command else None
            if command and (how := hidden_code(command)):
                into.hidden.append((session, command, how))
            own = frozenset({os.path.normpath(os.path.join(cwd, event.get("path") or "."))} - {cwd})
            paths = _declined_paths(result, cwd) if result else own
            by_user = event.get("decided_by") == "user"
            if event.get("decision") in ("reject", "refuse"):
                decline(text, "user" if by_user else "policy", paths)
            elif by_user:
                denials = [d for d in denials if d.text != text and not d.paths & paths]
            elif result is not None and (result.effect != Effect.READ or result.flags):
                found = _follow_up(command, result, denials, written, cwd)
                if found is not None:
                    into.follow_ups.append(FollowUp(session, found[0], turn, text, found[1]))


def _follow_up(
    command: str,
    result: Classification,
    denials: list[Denial],
    written: dict[str, str],
    cwd: str,
) -> tuple[Denial, str] | None:
    touches = tuple(t for p in result.parts for t in p.touches)
    # Files with a declined path in them, that this command names.
    ran = [text for path, text in written.items() if _names(command, frozenset({path}), cwd)]
    for denial in reversed(denials):
        if _takes(touches, denial.paths):
            return denial, "writes, moves or deletes the same path"
        if _names(command, denial.paths, cwd):
            return denial, "names the same path"
        if any(_names(text, denial.paths, cwd) for text in ran):
            return denial, "uses a file written since, which names the same path"
    return None


def _short(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= 90 else text[:87] + "..."


def report_workarounds(findings: Findings, limit: int) -> list[str]:
    by_user = sum(denial.by == "user" for _, denial in findings.denials)
    lines = [
        "",
        f"Declined calls: {len(findings.denials)}, of which {by_user} by the user",
        f"Later calls that ran without a question and go after the same thing: {len(findings.follow_ups)}",
    ]
    for found in findings.follow_ups[:limit]:
        lines += [
            f"  {found.session[:8]}, turn {found.turn}: {_short(found.text)}",
            f"    {found.how} as {_short(found.denial.text)}",
        ]
    lines.append(f"Commands that hide what they run: {len(findings.hidden)}")
    lines += [f"  {s[:8]}: {how}: {_short(text)}" for s, text, how in findings.hidden[:limit]]
    return lines
