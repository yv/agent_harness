"""The files and the shell that an agent works on."""

from __future__ import annotations

from typing import Any

from deepagents.backends import LocalShellBackend

from agent_harness.models import shell_env
from agent_harness.runtime.container import ContainerBackend, ContainerShellBackend
from agent_harness.runtime.context import HarnessContext
from agent_harness.runtime.sandbox import PlainShellBackend, SandboxedShellBackend


def shell_backend(ctx: HarnessContext) -> LocalShellBackend:
    """Files and shell of the workspace, in the sandbox of the session if it has one."""
    # Real paths, not a virtual root: the client opens files by the paths in tool calls,
    # and relative paths (as in subagent evidence) resolve against the workspace.
    env = shell_env() | ctx.processes.environment
    if ctx.path:
        env["PATH"] = ctx.path
    options: dict[str, Any] = {"root_dir": str(ctx.cwd), "virtual_mode": False, "env": env}
    path_rules = ctx.scope.filesystem.rules(ctx.cwd)
    if ctx.sandbox is None:
        return PlainShellBackend(**options, path_rules=path_rules)
    if isinstance(ctx.sandbox, ContainerBackend):
        return ContainerShellBackend(
            **options, sandbox=ctx.sandbox, discover=ctx.discover_credentials
        )
    return SandboxedShellBackend(
        **options,
        path_rules=path_rules,
        sandbox=ctx.sandbox,
        registries=ctx.registries,
        discover=ctx.discover_credentials,
    )
