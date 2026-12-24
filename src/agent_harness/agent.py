"""Build the agent graph: an orchestrator that delegates code exploration to a subagent."""

from __future__ import annotations

import os
from typing import Any

from deepagents import create_deep_agent
from deepagents.backends import LocalShellBackend
from deepagents.middleware.filesystem import FilesystemMiddleware
from langchain.chat_models import init_chat_model
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models import BaseChatModel
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Checkpointer

from agent_harness.bundle import Bundle, Profile, render
from agent_harness.tools.code_search import make_code_tools

API_KEY_ENV = {"openrouter": "OPENROUTER_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}

# Tools that need the user's approval in each mode.
_APPROVE = {"allowed_decisions": ["approve", "reject"]}
MODES: dict[str, dict[str, Any]] = {
    "ask": {"edit_file": _APPROVE, "write_file": _APPROVE, "execute": _APPROVE},
    "accept_edits": {"execute": _APPROVE},
    "auto": {},
}
DEFAULT_MODE = "ask"


def missing_api_keys(profile: Profile) -> list[str]:
    """Environment variables the profile's providers need and that are not set."""
    names = [API_KEY_ENV[p] for p in sorted(profile.providers) if p in API_KEY_ENV]
    return [name for name in names if not os.environ.get(name)]


def resolve_model(model: str | BaseChatModel) -> BaseChatModel:
    return model if isinstance(model, BaseChatModel) else init_chat_model(model)


def build_agent(
    bundle: Bundle,
    *,
    cwd: str,
    profile: Profile,
    mode: str = DEFAULT_MODE,
    checkpointer: Checkpointer = None,
    callbacks: list[BaseCallbackHandler] | None = None,
    models: dict[str, BaseChatModel] | None = None,
) -> CompiledStateGraph:
    """Assemble the orchestrator and its subagents for one workspace.

    `models` overrides the profile per role with ready chat models; tests use it to run
    without a provider.
    """
    models = models or {}
    backend = LocalShellBackend(root_dir=cwd, virtual_mode=True, inherit_env=True)

    explorer = bundle.explorer
    explorer_spec = {
        "name": explorer.name,
        "description": explorer.description,
        "system_prompt": render(explorer.prompt, cwd=cwd),
        "model": models.get(explorer.model_role)
        or resolve_model(profile.model_for(explorer.model_role)),
        "tools": make_code_tools(cwd),
        # Replaces the default file tools with a read-only subset: no write, edit or shell.
        "middleware": [FilesystemMiddleware(backend=backend, tools=list(explorer.file_tools))],
    }

    graph = create_deep_agent(
        model=models.get("orchestrator") or resolve_model(profile.model_for("orchestrator")),
        system_prompt=render(bundle.orchestrator_prompt, cwd=cwd),
        subagents=[explorer_spec],
        backend=backend,
        interrupt_on=MODES.get(mode, MODES[DEFAULT_MODE]),
        checkpointer=checkpointer,
        name="orchestrator",
    )
    if callbacks:
        graph = graph.with_config({"callbacks": callbacks})
    return graph
