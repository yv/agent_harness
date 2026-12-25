"""What the user has installed for their agents: skills and MCP servers.

Skills come from the directories that Codex and Pi read too (`skills.py`). MCP servers have no
such common place, so the harness has its own file for them (`mcp.py`). Which agent gets which
is set in the bundle (`skills`, `mcp`). Design: proposals/skills_mcp_concept.md.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from langchain_core.tools import BaseTool

from agent_harness.bundle import Bundle, Uses
from agent_harness.capabilities.mcp import McpConnections, McpTool
from agent_harness.capabilities.skills import Skill, find_skills, read_skill_tool
from agent_harness.permissions import Effect

__all__ = [
    "NO_CAPABILITIES",
    "Capabilities",
    "McpConnections",
    "McpTool",
    "Skill",
    "find_skills",
    "load_capabilities",
]


@dataclass(frozen=True)
class Capabilities:
    """The skills and MCP tools of one workspace, before the bundle's opt-outs."""

    skills: tuple[Skill, ...] = ()
    mcp: tuple[McpTool, ...] = ()
    # What could not be loaded, as sentences for the user.
    problems: tuple[str, ...] = ()

    def tools(
        self,
        uses: Uses,
        descriptions: Mapping[str, str],
        *,
        read_only: bool = False,
        hidden: Callable[[str], bool] = lambda path: False,
    ) -> list[BaseTool]:
        """The tools for an agent with these settings.

        Args:
            uses: The agent's settings in the bundle.
            descriptions: The bundle's tool descriptions.
            read_only: Leave out MCP tools that do not declare themselves read-only.
            hidden: Files that `read_skill` does not show.
        """
        tools: list[BaseTool] = []
        if uses.skills and self.skills:
            tools.append(read_skill_tool(self.skills, descriptions["read_skill"], hidden))
        if uses.mcp:
            tools += [t.tool for t in self.mcp if not read_only or t.effect == Effect.READ]
        return tools

    def mcp_effects(self, uses: Uses) -> dict[str, Effect]:
        """The class of each MCP tool the agent has, for the permission policy."""
        return {t.tool.name: t.effect for t in self.mcp} if uses.mcp else {}

    def describe(self) -> dict[str, list[str]]:
        """For the trace: what there was, and what was missing."""
        return {
            "skills": [skill.name for skill in self.skills],
            "mcp_tools": [t.tool.name for t in self.mcp],
            "problems": list(self.problems),
        }


NO_CAPABILITIES = Capabilities()


async def load_capabilities(
    bundle: Bundle, connections: McpConnections, cwd: Path | str, *, path: str = ""
) -> Capabilities:
    """Find the skills of a workspace and connect the MCP servers, as far as any agent of the
    bundle uses them. `path` is the `PATH` that server programs are started with."""
    agents = [bundle.orchestrator_uses, *(spec.uses for spec in bundle.subagents.values())]
    skills: tuple[Skill, ...] = ()
    mcp: tuple[McpTool, ...] = ()
    problems: list[str] = []
    if any(uses.skills for uses in agents):
        skills, found = find_skills(cwd)
        problems += found
    if any(uses.mcp for uses in agents):
        mcp, found = await connections.tools(cwd, path=path)
        problems += found
    return Capabilities(skills, mcp, tuple(problems))
