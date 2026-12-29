"""The project's own rules for agents: the `AGENTS.md` files that apply to a workspace.

A directory without one may have a `CLAUDE.md`, which is read in its place.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from agent_harness.bundle import render
from agent_harness.permissions import Decision, Gate

# In order of preference; one file per directory.
FILE_NAMES = ("AGENTS.md", "CLAUDE.md")
# The files are in every request of the session, so their size is bounded.
MAX_CHARS = 32_000


def _repository(cwd: Path) -> Path:
    """The root of the git repository that `cwd` is in, or `cwd` itself."""
    for directory in (cwd, *cwd.parents):
        if (directory / ".git").exists():
            return directory
    return cwd


def find_instructions(cwd: Path, gate: Gate) -> list[tuple[Path, str]]:
    """The instruction files from the repository's root down to `cwd`, outermost first.

    A link that leaves the repository or shows a credential file is not followed: the content
    goes to the model provider without a question.
    """
    cwd = cwd.resolve()
    root = _repository(cwd)
    directories = [d for d in (cwd, *cwd.parents) if d.is_relative_to(root)]
    found = []
    # The harness reads them on this machine, also for a session in a container.
    scope = replace(gate.scope, environment="local")
    repo_gate = replace(
        gate, scope=scope, internal_read_roots=(*gate.internal_read_roots, str(root))
    )
    for directory in reversed(directories):
        candidates = (directory / name for name in FILE_NAMES)
        file = next((f for f in candidates if f.is_file()), None)
        if file is None or not file.resolve().is_relative_to(root):
            continue
        verdict = repo_gate.check_call("read_file", {"file_path": str(file)})
        if verdict is not None and verdict.decision != Decision.ALLOW:
            continue
        try:
            text = file.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if text:
            found.append((file, text))
    return found


def project_instructions(template: str, cwd: Path, gate: Gate) -> str:
    """The section of the system prompt for the project's rules; empty if it has none."""
    # The file closest to the workspace has the last word, so it is the last one to be cut.
    left = MAX_CHARS
    sections: list[str] = []
    for file, text in reversed(find_instructions(cwd, gate)):
        name = gate.scope.shown_path(file, cwd.resolve())
        if len(text) > left:
            text = text[:left] + f"\n[Cut here. Read the rest in `{name}`.]"
        left = max(left - len(text), 0)
        sections.insert(0, f'<project_instructions path="{name}">\n{text}\n</project_instructions>')
    return render(template, files="\n\n".join(sections)) if sections else ""
