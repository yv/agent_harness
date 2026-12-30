"""What one run of the harness needs: the bundle, its models, a workspace and a trace."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langchain_core.tools import BaseTool
from langgraph.config import get_config

from agent_harness.bundle import Bundle, Uses
from agent_harness.capabilities import NO_CAPABILITIES, Capabilities
from agent_harness.models import ModelSet, shell_env
from agent_harness.permissions import (
    EMPTY_SCOPE,
    NO_CREDENTIALS,
    CredentialSources,
    Policy,
    PolicyError,
    Scope,
    default_policy,
    find_credentials,
    project_scope_file,
    registry_logins_file,
)
from agent_harness.permissions.credentials import (
    WorkspaceDiscovery,
    discover_workspace,
    named_credentials,
)
from agent_harness.permissions.registries import SettingsError
from agent_harness.permissions.secrets import CredentialFilter
from agent_harness.runtime.container import ContainerBackend, ContainerError
from agent_harness.runtime.container_egress import ContainerEgress
from agent_harness.runtime.observer import Observer
from agent_harness.runtime.permissions import Approver, SessionMode
from agent_harness.runtime.processes import OwnProcesses
from agent_harness.runtime.registries import LoginStore, Registries
from agent_harness.runtime.sandbox import Limits, Sandbox, make_sandbox
from agent_harness.runtime.secrets import learn_credentials
from agent_harness.runtime.toolchain import ToolchainInventory, discover_toolchains
from agent_harness.trace import TraceRecorder, state_dir


def current_thread_id() -> str | None:
    """The session id of the graph run this code executes in, if any."""
    try:
        return get_config().get("configurable", {}).get("thread_id")
    except RuntimeError:
        return None


def workspace_credentials(policy: Policy, cwd: Path | str) -> CredentialSources:
    return find_credentials(cwd, policy.tables.credentials, Path.home())


def session_toolchains(
    policy: Policy,
    cwd: Path | str,
    *,
    path: str = "",
    scope: Scope = EMPTY_SCOPE,
) -> ToolchainInventory:
    """Compute the allowed toolchain roots and filtered PATH for a session."""
    import sys

    workspace = os.path.realpath(cwd)
    extra_bins = [sys.executable]
    for venv_py in (f"{workspace}/.venv/bin/python3", f"{workspace}/.venv/bin/python"):
        if os.path.lexists(venv_py):
            extra_bins.append(venv_py)
    return discover_toolchains(
        workspace=workspace,
        path=path or os.environ.get("PATH", ""),
        scope_read_roots=scope.filesystem.read_roots,
        logins=policy.tables.credentials.logins,
        extra_binaries=tuple(extra_bins),
    )


def session_sandbox(
    policy: Policy,
    cwd: Path | str,
    credentials: CredentialSources,
    *,
    interactive: bool,
    network: bool = False,
    path: str = "",
    scope: Scope = EMPTY_SCOPE,
    toolchains: ToolchainInventory | None = None,
) -> Sandbox | None:
    """The orchestrator's sandbox, or None where none works.

    The policy files cannot be written in any session. In a run without a user they cannot be
    read either; an interactive session may show them, as `cat` on them is allowed there.
    `path` is the `PATH` of its commands, if it is not that of the harness.
    """
    policy_files = [p for p in policy.protected if not os.path.isdir(p)]
    ws_scope = project_scope_file(cwd)
    scope_ro = (str(ws_scope),) if ws_scope.exists() else ()
    if scope.environment == "container":
        if network:
            raise PolicyError(
                "container sessions use network.mode and network.hosts instead of --network"
            )
        # Container mounts never inherit the host toolchain, credentials, or extra roots.
        selected_configs = (scope.container.compose_file, scope.container.devcontainer)
        config_paths = tuple(
            os.path.abspath(Path(cwd) / name) for name in selected_configs if name is not None
        )
        limits = Limits(
            workspace=os.path.realpath(cwd),
            tmp="/tmp",
            unreadable=(*policy_files, *credentials.paths),
            read_only=(*policy.protected, *policy.configuration, *scope_ro, *config_paths),
        )
        egress = None
        sandbox = None
        try:
            if scope.network.mode == "allowlist" and scope.network.hosts:
                egress = ContainerEgress(session_registries(policy, cwd, shell_env(), scope=scope))
            sandbox = ContainerBackend(scope, limits, egress=egress)
            sandbox.start()
        except BaseException as exc:
            if sandbox is not None:
                sandbox.close()
            elif egress is not None:
                egress.close()
            if isinstance(exc, (ContainerError, OSError, SettingsError)):
                raise PolicyError(f"container setup failed: {exc}") from exc
            raise
        return sandbox
    cache_dir = ""
    if scope.filesystem.cache_mode == "workspace":
        ws_key = hashlib.sha256(os.path.realpath(cwd).encode("utf-8")).hexdigest()[:16]
        cache_dir = str(state_dir() / "caches" / ws_key)
    inventory = toolchains or session_toolchains(policy, cwd, path=path, scope=scope)
    return make_sandbox(
        cwd,
        unreadable=() if interactive else tuple(policy_files),
        credentials=credentials.paths,
        logins=policy.tables.credentials.logins,
        read_only=(*policy.protected, *policy.configuration, *scope_ro),
        network=network,
        path=inventory.filtered_path_str or path,
        extra_writable=scope.filesystem.write_roots,
        cache_dir=cache_dir,
        scope_read_roots=scope.filesystem.read_roots,
        read_roots=inventory.read_roots,
        dropped_path=inventory.dropped_path,
        path_rules=scope.filesystem.rules(cwd),
    )


def session_registries(
    policy: Policy, cwd: Path | str, env: Mapping[str, str], *, scope: Scope = EMPTY_SCOPE
) -> Registries:
    """The package registries for the commands of an interactive session."""
    return Registries(
        cwd,
        policy.access,
        env=env,
        store=LoginStore(registry_logins_file()),
        skip_dirs=policy.tables.credentials.skip_dirs,
        scope=scope,
    )


@dataclass
class HarnessContext:
    bundle: Bundle
    models: ModelSet
    cwd: Path
    recorder: TraceRecorder | None = None
    handoff_dir: Path = field(default_factory=lambda: state_dir() / "handoffs")
    # What was removed from conversations when they were compacted, one file per session.
    history_dir: Path = field(default_factory=lambda: state_dir() / "history")
    # The permission policy. Interactive sessions may carry the user's additions; headless
    # runs and eval use the packaged one, so that results stay comparable.
    policy: Policy = field(default_factory=default_policy)
    # Declarative user/governance/workspace permission scope.
    scope: Scope = EMPTY_SCOPE
    # For a run without a user: `strict` or `liberal`. None in an interactive session.
    permissions: str | None = None
    # The credential files found when the session was built.
    credentials: CredentialSources = NO_CREDENTIALS
    # The sandbox for shell commands; None if they run directly on the machine.
    sandbox: Sandbox | None = None
    # Replaces credentials in what the models see. A benchmark has none.
    secrets: CredentialFilter | None = None
    # Its way to package registries, in an interactive session.
    registries: Registries | None = None
    # The user of an interactive session, for questions while a command runs.
    approver: Approver | None = None
    # The session's mode, where the user can change it during a turn.
    session_mode: SessionMode | None = None
    # The front end of an interactive session, told what the agents do as they do it.
    observer: Observer | None = None
    # For web search and page reading. Without a key no agent is offered these tools. A
    # benchmark leaves it out: the fix for a public issue can be found on the web.
    exa_key: str | None = None
    # `PATH` for shell commands; empty for that of this process.
    path: str = ""
    # Marks what the shell commands start, so that they may be stopped without a question.
    processes: OwnProcesses = field(default_factory=OwnProcesses)
    # The user's skills and MCP tools. Eval has none, so that results stay comparable.
    capabilities: Capabilities = NO_CAPABILITIES

    def capability_tools(self, uses: Uses, *, read_only: bool = False) -> list[BaseTool]:
        """The skill and MCP tools for an agent with these settings."""
        return self.capabilities.tools(
            uses,
            self.bundle.tool_descriptions,
            read_only=read_only,
            hidden=self.policy.tables.credentials.is_file,
        )

    @property
    def sandboxed(self) -> bool:
        """The condition for `liberal`."""
        return self.sandbox is not None

    def discover_credentials(self, paths: tuple[str, ...] | None = None) -> WorkspaceDiscovery:
        rules = self.policy.tables.credentials
        discovery = (
            discover_workspace(self.cwd, rules, Path.home())
            if paths is None
            else WorkspaceDiscovery(named_credentials(paths, rules), (), True)
        )
        if self.secrets is not None:
            learn_credentials(self.secrets, self.policy, discovery.credentials)
        return discovery

    def emit(
        self,
        kind: str,
        *,
        agent: str | None = None,
        handoff_id: str | None = None,
        thread_id: str | None = None,
        **payload: Any,
    ) -> None:
        if self.recorder is not None:
            self.recorder.emit(
                thread_id or current_thread_id(),
                kind,
                agent=agent,
                handoff_id=handoff_id,
                **payload,
            )
