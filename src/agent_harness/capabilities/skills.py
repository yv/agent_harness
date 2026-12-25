"""Skills in the Agent Skills format (https://agentskills.io/specification).

They are read from `~/.agents/skills` and from `.agents/skills` in the workspace and in the
directories above it up to the root of the repository: the places that Codex and Pi share.
An agent sees names and descriptions in the description of the `read_skill` tool, and loads
the instructions with it. That works the same for an agent without general file tools.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

import yaml
from langchain_core.tools import BaseTool, StructuredTool, ToolException

SKILL_FILE = "SKILL.md"
READ_SKILL = "read_skill"
# Limits of the specification, and of the search below a skills directory.
_MAX_DESCRIPTION = 1024
_MAX_DEPTH = 4
# Below the limit for tool results, so that the note about the rest is not cut off.
_PAGE_CHARS = 10_000


class SkillError(ValueError):
    """A SKILL.md that cannot be used."""


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    directory: Path


def user_skills_dir() -> Path:
    return Path.home() / ".agents" / "skills"


def skill_roots(cwd: Path | str) -> list[Path]:
    """The skills directories for a workspace, the nearest first."""
    cwd = Path(cwd).resolve()
    levels = [cwd, *cwd.parents]
    top = next((i for i, d in enumerate(levels) if (d / ".git").exists()), 0)
    roots = [d / ".agents" / "skills" for d in levels[: top + 1]]
    return list(dict.fromkeys([*roots, user_skills_dir()]))


def _skill_files(directory: Path, depth: int = 0) -> Iterator[Path]:
    """Every SKILL.md below a directory. Links are followed: installers use them."""
    if (directory / SKILL_FILE).is_file():
        yield directory / SKILL_FILE
        return
    if depth == _MAX_DEPTH:
        return
    try:
        children = sorted(directory.iterdir())
    except OSError:
        return
    for child in children:
        if child.is_dir() and not child.name.startswith(".") and child.name != "node_modules":
            yield from _skill_files(child, depth + 1)


def _front_matter(text: str) -> dict:
    lines = text.lstrip("\ufeff").splitlines()
    if not lines or lines[0].strip() != "---":
        raise SkillError("no front matter")
    end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
    if end is None:
        raise SkillError("the front matter has no end")
    data = yaml.safe_load("\n".join(lines[1:end]))
    if not isinstance(data, dict):
        raise SkillError("the front matter is not a mapping")
    return data


def find_skills(cwd: Path | str) -> tuple[tuple[Skill, ...], list[str]]:
    """The skills for a workspace, and what is wrong with those that cannot be used.

    Of several skills with one name the nearest to the workspace counts. A skill with
    `disable-model-invocation` is left out: only a user could call it, by a command.
    """
    skills: dict[str, Skill] = {}
    problems = []
    for root in skill_roots(cwd):
        for file in _skill_files(root):
            try:
                data = _front_matter(file.read_text(encoding="utf-8"))
                name = data.get("name") or file.parent.name
                description = data.get("description")
                if not isinstance(name, str):
                    raise SkillError("'name' is not a string")
                if not isinstance(description, str) or not description.strip():
                    raise SkillError("no description")
            except (OSError, ValueError, yaml.YAMLError) as exc:
                problems.append(f"Skill {file} is not used: {' '.join(str(exc).split())}")
                continue
            if name in skills or data.get("disable-model-invocation") is True:
                continue
            description = " ".join(description.split())[:_MAX_DESCRIPTION]
            skills[name] = Skill(name, description, file.parent.resolve())
    return tuple(skills.values()), problems


def _page(text: str, start: int) -> str:
    """Whole lines from line `start` on, as many as fit."""
    lines = text.splitlines()
    out: list[str] = []
    size = 0
    for line in lines[start - 1 :]:
        size += len(line) + 1
        if out and size > _PAGE_CHARS:
            following = start + len(out)
            out.append(f"\n[{len(lines)} lines in all; go on with start_line={following}]")
            break
        out.append(line)
    return "\n".join(out)


def read_skill_tool(
    skills: tuple[Skill, ...], description: str, hidden: Callable[[str], bool]
) -> BaseTool:
    """The tool by which an agent loads a skill. `description` has a slot `{{skills}}`."""
    by_name = {skill.name: skill for skill in skills}

    def read_skill(name: str, file: str = SKILL_FILE, start_line: int = 1) -> str:
        skill = by_name.get(name)
        if skill is None:
            raise ToolException(f"No skill '{name}'. There are: {', '.join(by_name)}")
        path = (skill.directory / file).resolve()
        if not path.is_relative_to(skill.directory):
            raise ToolException(f"`{file}` is not in the directory of the skill")
        if hidden(str(path)) or hidden(str(skill.directory / file)):
            raise ToolException(f"`{file}` may hold credentials and is not shown")
        if not path.is_file():
            raise ToolException(f"The skill has no file `{file}`")
        text = path.read_text(encoding="utf-8", errors="replace")
        head = f"[{file} of the skill {name}, whose directory is {skill.directory}]\n\n"
        return head + _page(text, max(start_line, 1))

    listing = "\n".join(f"- {skill.name}: {skill.description}" for skill in skills)
    return StructuredTool.from_function(
        read_skill,
        name=READ_SKILL,
        description=description.replace("{{skills}}", listing),
        handle_tool_error=True,
    )
