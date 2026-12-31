"""Build the orchestrator: the agent the user talks to, which delegates to subagents."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from deepagents import create_deep_agent
from deepagents.backends import CompositeBackend, FilesystemBackend
from langchain.agents.middleware import TodoListMiddleware
from langchain_core.callbacks import BaseCallbackHandler
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Checkpointer

import agent_harness.subagents  # noqa: F401 - registers the subagent implementations
from agent_harness.bundle import render
from agent_harness.models import context_size
from agent_harness.permissions import Effect
from agent_harness.runtime.compaction import CompactionMiddleware
from agent_harness.runtime.container import ContainerBackend
from agent_harness.runtime.context import HarnessContext
from agent_harness.runtime.guard import CheckInMiddleware, GuardMiddleware, RunTracker
from agent_harness.runtime.instructions import project_instructions
from agent_harness.runtime.observer import ObserverMiddleware
from agent_harness.runtime.permissions import PermissionMiddleware, execute_interrupts
from agent_harness.runtime.sandbox import can_check, can_try, companion_services, shell_tmpdir
from agent_harness.runtime.secrets import CredentialMiddleware
from agent_harness.runtime.shell import shell_backend
from agent_harness.runtime.subagent import IMPLS, delegation_tool
from agent_harness.runtime.web import web_tools
from agent_harness.trace import AGENT_KEY, MODEL_KEY

# The session modes. Which shell commands a mode asks for is in the permission policy
# (`agent_harness/permissions/policy.yaml`); a mode itself only says whether file edits
# are asked for.
MODES: dict[str, dict[str, Any]] = {
    "ask": {"ask_for_edits": True},
    "accept_edits": {"ask_for_edits": False},
    "auto": {"ask_for_edits": False},
}
DEFAULT_MODE = "ask"
ORCHESTRATOR = "orchestrator"
STOP_HINT = "Send `continue` to go on from here; the limits then count anew."


def build_orchestrator(
    ctx: HarnessContext,
    *,
    mode: str = DEFAULT_MODE,
    checkpointer: Checkpointer = None,
    callbacks: list[BaseCallbackHandler] | None = None,
) -> CompiledStateGraph:
    """Assemble the orchestrator and its delegation tools for one workspace.

    With `ctx.permissions` set (a run without a user) nothing is asked: the policy column of
    that setting decides, and `mode` is ignored. With `ctx.session_mode` the turn follows the
    mode that the user selects while it runs, and `mode` is only where it starts.
    """
    bundle = ctx.bundle
    model_spec = ctx.models.spec(ORCHESTRATOR)
    tracker = RunTracker()
    budget = bundle.orchestrator_budget
    if ctx.permissions is not None:
        # A run without a user, such as a benchmark: nobody could decide to spend more.
        budget = replace(budget, max_cost_usd=None)
    mcp = ctx.capabilities.mcp_effects(bundle.orchestrator_uses)

    writers = frozenset(name for name in bundle.subagents if IMPLS[name].writes)

    def emit(kind: str, **payload: Any) -> None:
        ctx.emit(kind, agent=ORCHESTRATOR, **payload)

    guard = GuardMiddleware(
        tracker,
        budget=budget,
        repeat_limit=bundle.orchestrator_repeat_limit,
        max_result_chars=bundle.tool_result_max_chars,
        price=bundle.prices.get(model_spec),
        # deepagents adds a generic `task` tool; delegation here goes through typed tools.
        hidden_tools=frozenset({"task"}),
        emit=emit,
        per_turn=True,
        stop_hint=STOP_HINT if ctx.permissions is None else "",
        mutating_tools=writers
        | frozenset(name for name, effect in mcp.items() if effect != Effect.READ),
    )
    if ctx.permissions is not None:
        if ctx.permissions == "liberal" and not ctx.sandboxed:
            raise ValueError("`liberal` permissions need a sandbox")
        gate = ctx.policy.orchestrator_gate(
            ctx.permissions,
            ctx.cwd,
            credentials=ctx.credentials,
            writable=ctx.sandbox.limits.writable if ctx.sandbox else None,
            mcp=mcp,
            sandboxed=ctx.sandboxed,
            scope=ctx.scope,
            private_tmp=ctx.sandbox.limits.tmp if ctx.sandbox else "",
            shell_tmpdir=shell_tmpdir(ctx.sandbox),
            services=companion_services(ctx.sandbox),
            internal_read_roots=(str(ctx.handoff_dir), str(ctx.history_dir)),
            toolchain_read_roots=ctx.sandbox.limits.read_roots if ctx.sandbox else (),
        )
        interrupt_on: dict[str, Any] = {}
        permissions = PermissionMiddleware(
            gate, emit=emit, asked=False, approver=ctx.approver, discover=ctx.discover_credentials
        )
    else:
        mode = mode if mode in MODES else DEFAULT_MODE
        gate = ctx.policy.orchestrator_gate(
            mode,
            ctx.cwd,
            credentials=ctx.credentials,
            contained=ctx.sandboxed,
            trial=ctx.sandboxed
            and ctx.approver is not None
            and ctx.scope.environment != "container"
            and can_try(),
            checks=ctx.sandboxed
            and ctx.approver is not None
            and ctx.scope.environment != "container"
            and can_check(),
            path=ctx.path,
            unsandboxed=ctx.sandbox.unsandboxed if ctx.sandbox else (),
            targets=ctx.processes.targets,
            mcp=mcp,
            sandboxed=ctx.sandboxed,
            require_sandbox=ctx.approver is not None,
            scope=ctx.scope,
            private_tmp=ctx.sandbox.limits.tmp if ctx.sandbox else "",
            shell_tmpdir=shell_tmpdir(ctx.sandbox),
            services=companion_services(ctx.sandbox),
            internal_read_roots=(str(ctx.handoff_dir), str(ctx.history_dir)),
            toolchain_read_roots=ctx.sandbox.limits.read_roots if ctx.sandbox else (),
        )
        # The modes differ only in the column of the policy.
        gates = {name: replace(gate, setting=name) for name in MODES}
        session_mode = ctx.session_mode

        def deciding() -> str:
            return session_mode.deciding() if session_mode is not None else mode

        permissions = PermissionMiddleware(
            lambda: gates[deciding()],
            emit=emit,
            asked=True,
            approver=ctx.approver,
            answered=session_mode.follow if session_mode is not None else None,
            discover=ctx.discover_credentials,
        )
        interrupt_on = execute_interrupts(
            permissions.preflight_verdict,
            ask_for_edits=lambda: MODES[deciding()]["ask_for_edits"],
            mcp=gate.mcp,
            writers=writers,
        )
    ctx.handoff_dir.mkdir(parents=True, exist_ok=True)
    in_container = ctx.scope.environment == "container"
    routes = {"/handoffs/": FilesystemBackend(root_dir=str(ctx.handoff_dir), virtual_mode=True)}
    if in_container:
        # The agent only knows paths of the container, and this directory has none there.
        ctx.history_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        routes["/history/"] = FilesystemBackend(root_dir=str(ctx.history_dir), virtual_mode=True)
    history = "/history" if in_container else str(ctx.history_dir)
    backend = CompositeBackend(
        default=shell_backend(ctx),
        # Full subagent results, readable by the orchestrator, kept out of the workspace.
        routes=routes,
        # Where deepagents stores what it takes out of a request. Its default is the root of
        # the file system.
        artifacts_root=history,
    )
    model = ctx.models.resolve(ORCHESTRATOR, lenient=True)
    prompt = render(bundle.orchestrator_prompt, cwd=ctx.scope.shown_path(ctx.cwd, ctx.cwd))
    rules = project_instructions(bundle.project_instructions, ctx.cwd, gate)
    compaction = ctx.models.compaction(ORCHESTRATOR, bundle.orchestrator_compaction, model)
    parts = [prompt, bundle.compaction_texts.policy if compaction.strategy != "off" else "", rules]
    if in_container:
        parts.append(
            f"The shell starts in `{ctx.scope.container.workdir}` inside the container, where the "
            "repository is. Every path in the shell, the file tools and their results is one of the "
            "container: `ls` of `/opt` lists the container's. Besides the repository only `/tmp` can "
            "be written. Two directories exist for the file tools alone: `/handoffs` and `/history`."
        )
        if isinstance(ctx.sandbox, ContainerBackend):
            parts.append(ctx.sandbox.describe_environment())
    observer = None
    if ctx.observer is not None:
        observer = ObserverMiddleware(
            ctx.observer, agent=ORCHESTRATOR, context_size=context_size(model)
        )
    # The guard before the permissions: a refused command counts for the loop guard like any
    # failed call. deepagents adds no todo list of its own.
    middleware = [
        *([observer] if observer else []),
        guard,
        CheckInMiddleware(
            tracker,
            budget=budget,
            text=bundle.orchestrator_check_in,
            emit=emit,
        ),
        *([CredentialMiddleware(ctx.secrets)] if ctx.secrets else []),
        permissions,
        TodoListMiddleware(),
        # Takes the place of deepagents' own, which goes by the same name.
        CompactionMiddleware(
            model,
            backend=backend,
            settings=compaction,
            texts=bundle.compaction_texts,
            history_dir=ctx.history_dir,
            shown_dir=history,
            stopping=lambda: bool(tracker.stop_reason or tracker.over_budget(budget)),
            emit=emit,
            compacted=observer.compacted if observer else None,
        ),
    ]
    graph = create_deep_agent(
        model=model,
        system_prompt="\n\n".join(part for part in parts if part),
        tools=[
            *(delegation_tool(ctx, spec, tracker) for spec in bundle.subagents.values()),
            *web_tools(ctx, tracker, emit),
            *ctx.capability_tools(bundle.orchestrator_uses),
        ],
        middleware=middleware,
        backend=backend,
        interrupt_on=interrupt_on,
        checkpointer=checkpointer,
        name=ORCHESTRATOR,
    )
    config: dict[str, Any] = {"metadata": {AGENT_KEY: ORCHESTRATOR, MODEL_KEY: model_spec}}
    if callbacks:
        config["callbacks"] = callbacks
    return graph.with_config(config)
