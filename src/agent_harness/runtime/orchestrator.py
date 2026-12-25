"""Build the orchestrator: the agent the user talks to, which delegates to subagents."""

from __future__ import annotations

from typing import Any

from deepagents import create_deep_agent
from deepagents.backends import CompositeBackend, FilesystemBackend, LocalShellBackend
from langchain_core.callbacks import BaseCallbackHandler
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Checkpointer

import agent_harness.subagents  # noqa: F401 - registers the subagent implementations
from agent_harness.bundle import render
from agent_harness.runtime.context import HarnessContext
from agent_harness.runtime.guard import GuardMiddleware, RunTracker
from agent_harness.runtime.subagent import delegation_tool
from agent_harness.trace import AGENT_KEY, MODEL_KEY

# Tools that need the user's approval in each mode.
_APPROVE = {"allowed_decisions": ["approve", "reject"]}
MODES: dict[str, dict[str, Any]] = {
    "ask": {"edit_file": _APPROVE, "write_file": _APPROVE, "execute": _APPROVE},
    "accept_edits": {"execute": _APPROVE},
    "auto": {},
}
DEFAULT_MODE = "ask"
ORCHESTRATOR = "orchestrator"


def build_orchestrator(
    ctx: HarnessContext,
    *,
    mode: str = DEFAULT_MODE,
    checkpointer: Checkpointer = None,
    callbacks: list[BaseCallbackHandler] | None = None,
) -> CompiledStateGraph:
    """Assemble the orchestrator and its delegation tools for one workspace."""
    bundle = ctx.bundle
    model_spec = ctx.models.spec(ORCHESTRATOR)
    tracker = RunTracker()

    def emit(kind: str, **payload: Any) -> None:
        ctx.emit(kind, agent=ORCHESTRATOR, **payload)

    guard = GuardMiddleware(
        tracker,
        budget=bundle.orchestrator_budget,
        repeat_limit=bundle.orchestrator_repeat_limit,
        max_result_chars=bundle.tool_result_max_chars,
        price=bundle.prices.get(model_spec),
        # deepagents adds a generic `task` tool; delegation here goes through typed tools.
        hidden_tools=frozenset({"task"}),
        emit=emit,
        per_turn=True,
    )
    ctx.handoff_dir.mkdir(parents=True, exist_ok=True)
    backend = CompositeBackend(
        # Real paths, not a virtual root: the client opens files by the paths in tool calls,
        # and relative paths (as in subagent evidence) resolve against the workspace.
        default=LocalShellBackend(root_dir=str(ctx.cwd), virtual_mode=False, inherit_env=True),
        # Full subagent results, readable by the orchestrator, kept out of the workspace.
        routes={"/handoffs/": FilesystemBackend(root_dir=str(ctx.handoff_dir), virtual_mode=True)},
    )
    graph = create_deep_agent(
        model=ctx.models.resolve(ORCHESTRATOR, lenient=True),
        system_prompt=render(bundle.orchestrator_prompt, cwd=str(ctx.cwd)),
        tools=[delegation_tool(ctx, spec, tracker) for spec in bundle.subagents.values()],
        middleware=[guard],
        backend=backend,
        interrupt_on=MODES.get(mode, MODES[DEFAULT_MODE]),
        checkpointer=checkpointer,
        name=ORCHESTRATOR,
    )
    config: dict[str, Any] = {"metadata": {AGENT_KEY: ORCHESTRATOR, MODEL_KEY: model_spec}}
    if callbacks:
        config["callbacks"] = callbacks
    return graph.with_config(config)
