"""ACP front end: serves the agent to an editor or GUI over stdio."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from acp import run_agent
from acp.schema import PromptResponse, SessionMode, SessionModeState
from deepagents_acp.server import AgentServerACP, AgentSessionContext
from langchain_core.language_models import BaseChatModel
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Checkpointer

from agent_harness.agent import DEFAULT_MODE, build_agent, missing_api_keys
from agent_harness.bundle import Bundle
from agent_harness.trace import TraceRecorder, state_dir

_MODES = SessionModeState(
    current_mode_id=DEFAULT_MODE,
    available_modes=[
        SessionMode(
            id="ask",
            name="Ask",
            description="Ask before file edits and shell commands",
        ),
        SessionMode(
            id="accept_edits",
            name="Accept edits",
            description="Edit files without asking; ask before shell commands",
        ),
        SessionMode(
            id="auto",
            name="Auto",
            description="Edit files and run shell commands without asking",
        ),
    ],
)


class HarnessServer(AgentServerACP):
    """The deepagents ACP server, with model profiles and a clear missing-key message."""

    def __init__(
        self,
        bundle: Bundle,
        *,
        profile: str | None = None,
        recorder: TraceRecorder | None = None,
        models: dict[str, BaseChatModel] | None = None,
        checkpointer: Checkpointer = None,
    ) -> None:
        self._bundle = bundle
        self._default_profile = bundle.profile(profile).name
        self._recorder = recorder
        self._model_overrides = models
        # A checkpointer passed in is taken to be durable, so the client is told it can
        # reopen past sessions. Without one, sessions last only as long as this process.
        self._checkpointer = checkpointer or MemorySaver()

        # The client's model selector chooses a profile (orchestrator and subagent models
        # together), so the default profile is listed first.
        names = [self._default_profile] + [
            name for name in bundle.profiles if name != self._default_profile
        ]
        choices = [{"value": name, "name": bundle.profiles[name].label} for name in names]
        super().__init__(
            agent=self._build,
            modes=_MODES,
            models=choices,
            load_sessions=checkpointer is not None,
        )

    def _build(self, context: AgentSessionContext) -> CompiledStateGraph:
        return build_agent(
            self._bundle,
            cwd=context.cwd,
            profile=self._bundle.profile(context.model or self._default_profile),
            mode=context.mode,
            checkpointer=self._checkpointer,
            callbacks=[self._recorder] if self._recorder else None,
            models=self._model_overrides,
        )

    async def prompt(self, prompt: list, session_id: str, **kwargs: Any) -> PromptResponse:
        profile = self._bundle.profile(
            self._session_models.get(session_id) or self._default_profile
        )
        missing = [] if self._model_overrides else missing_api_keys(profile)
        if missing:
            await self._log_text(
                session_id,
                f"Cannot reach the models for profile '{profile.name}': "
                f"{' and '.join(missing)} not set.\n\n"
                f"Set it in the environment the ACP client starts this agent with, or put "
                f"`{missing[0]}=...` in `{env_file()}`, then start a new session.",
            )
            return PromptResponse(stop_reason="end_turn")
        return await super().prompt(prompt, session_id, **kwargs)


def env_file() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "agent-harness" / "env"


async def serve(bundle: Bundle, profile: str | None = None) -> None:
    active = bundle.profile(profile)
    recorder = TraceRecorder.create(
        {
            "bundle_path": str(bundle.path),
            "bundle_hash": bundle.hash,
            "default_profile": active.name,
            "profiles": {name: p.roles for name, p in bundle.profiles.items()},
        }
    )
    database = state_dir().parent / "sessions.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    async with AsyncSqliteSaver.from_conn_string(str(database)) as checkpointer:
        await run_agent(
            HarnessServer(bundle, profile=active.name, recorder=recorder, checkpointer=checkpointer)
        )
