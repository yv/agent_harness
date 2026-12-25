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

from agent_harness.bundle import DEFAULT_BUNDLE, Bundle
from agent_harness.models import ModelSet
from agent_harness.permissions import Policy, default_policy, load_policy, user_policy_file
from agent_harness.runtime import DEFAULT_MODE, HarnessContext, build_orchestrator
from agent_harness.trace import TraceRecorder, git_commit, plain, state_dir

_MODES = SessionModeState(
    current_mode_id=DEFAULT_MODE,
    available_modes=[
        SessionMode(
            id="ask",
            name="Ask",
            description="Ask before file edits and before shell commands that change something",
        ),
        SessionMode(
            id="accept_edits",
            name="Accept edits",
            description="Edit files and run ordinary shell commands without asking; ask "
            "before commands that cannot be classified or are destructive",
        ),
        SessionMode(
            id="auto",
            name="Auto",
            description="Edit files and run shell commands without asking; ask only before "
            "destructive commands",
        ),
    ],
)


def _prompt_text(prompt: list) -> str:
    return "\n".join(
        getattr(block, "text", None) or f"[{type(block).__name__}]" for block in prompt
    )


class HarnessServer(AgentServerACP):
    """The deepagents ACP server, with model profiles, tracing and a missing-key message."""

    def __init__(
        self,
        bundle: Bundle,
        *,
        profile: str | None = None,
        recorder: TraceRecorder | None = None,
        models: dict[str, BaseChatModel] | None = None,
        checkpointer: Checkpointer = None,
        handoff_dir: Path | None = None,
        policy: Policy | None = None,
    ) -> None:
        self._bundle = bundle
        self._policy = policy or default_policy()
        self._default_profile = bundle.profile(profile).name
        self._recorder = recorder
        self._model_overrides = models
        self._handoff_dir = handoff_dir
        self._client: dict[str, Any] = {}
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

    def _model_set(self, profile_name: str | None) -> ModelSet:
        return ModelSet(
            self._bundle,
            self._bundle.profile(profile_name or self._default_profile),
            instances=self._model_overrides,
        )

    def _build(self, context: AgentSessionContext) -> CompiledStateGraph:
        ctx = HarnessContext(
            bundle=self._bundle,
            models=self._model_set(context.model),
            cwd=Path(context.cwd),
            recorder=self._recorder,
            policy=self._policy,
        )
        if self._handoff_dir is not None:
            ctx.handoff_dir = self._handoff_dir
        return build_orchestrator(
            ctx,
            mode=context.mode,
            checkpointer=self._checkpointer,
            callbacks=[self._recorder] if self._recorder else None,
        )

    def _open_trace(self, session_id: str, cwd: str) -> None:
        if self._recorder is None:
            return
        models = self._model_set(self._session_models.get(session_id))
        self._recorder.open_session(
            session_id,
            {
                "kind": "acp",
                "cwd": cwd,
                "workspace_commit": git_commit(cwd),
                "profile": models.profile.name,
                "models": models.describe(),
                "client": self._client,
                "policy_hash": self._policy.hash,
            },
        )

    async def initialize(
        self, protocol_version, client_capabilities=None, client_info=None, **kwargs
    ):
        self._client = {
            "info": plain(client_info) if client_info is not None else None,
            "capabilities": plain(client_capabilities) if client_capabilities is not None else None,
            "protocol_version": protocol_version,
        }
        return await super().initialize(
            protocol_version, client_capabilities, client_info, **kwargs
        )

    async def new_session(self, cwd, *args, **kwargs):
        response = await super().new_session(cwd, *args, **kwargs)
        self._open_trace(response.session_id, cwd)
        return response

    async def load_session(self, cwd, session_id, *args, **kwargs):
        response = await super().load_session(cwd, session_id, *args, **kwargs)
        self._open_trace(session_id, cwd)
        self._emit(session_id, "session_loaded")
        return response

    def _emit(self, session_id: str, kind: str, **payload: Any) -> None:
        if self._recorder is not None:
            self._recorder.emit(session_id, kind, agent="orchestrator", **payload)

    async def prompt(self, prompt: list, session_id: str, **kwargs: Any) -> PromptResponse:
        models = self._model_set(self._session_models.get(session_id))
        missing = models.missing_api_keys()
        self._emit(
            session_id, "user_message", text=_prompt_text(prompt), profile=models.profile.name
        )
        if missing:
            await self._log_text(
                session_id,
                f"Cannot reach the models for profile '{models.profile.name}': "
                f"{' and '.join(missing)} not set.\n\n"
                f"Set it in the environment the ACP client starts this agent with, or put "
                f"`{missing[0]}=...` in `{env_file()}`, then start a new session.",
            )
            return PromptResponse(stop_reason="end_turn")
        try:
            response = await super().prompt(prompt, session_id, **kwargs)
        except Exception as exc:
            self._emit(session_id, "error", error=repr(exc))
            raise
        usage = self._recorder.usage(session_id) if self._recorder else {}
        self._emit(session_id, "turn_end", stop_reason=response.stop_reason, usage=usage)
        return response

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        self._emit(session_id, "cancel")
        await super().cancel(session_id, **kwargs)

    async def _handle_interrupts(self, *, current_state, session_id, pending_interrupts=None):
        decisions = await super()._handle_interrupts(
            current_state=current_state,
            session_id=session_id,
            pending_interrupts=pending_interrupts,
        )
        if decisions:
            requested = [
                getattr(interrupt, "value", None)
                for interrupt in (pending_interrupts or current_state.interrupts or [])
            ]
            self._emit(session_id, "permission_request", requested=requested, decisions=decisions)
            # A call the user approved is recorded when it runs; a rejected one never does.
            actions = [
                action
                for value in requested
                if isinstance(value, dict)
                for action in value.get("action_requests") or []
            ]
            if len(actions) == len(decisions):
                for action, decision in zip(actions, decisions, strict=True):
                    if decision.get("type") == "reject":
                        args = action.get("args") or {}
                        self._emit(
                            session_id,
                            "permission",
                            tool=action.get("name"),
                            command=args.get("command"),
                            path=args.get("file_path"),
                            reason=action.get("description"),
                            decision="reject",
                            decided_by="user",
                        )
        return decisions


def env_file() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "agent-harness" / "env"


def base_meta(bundle: Bundle) -> dict[str, Any]:
    return {
        "bundle_path": str(bundle.path),
        "bundle_hash": bundle.hash,
        "harness_commit": git_commit(DEFAULT_BUNDLE.parent),
        # The bundle hash does not cover the permission policy, which is not in the bundle.
        "policy_hash": default_policy().hash,
    }


async def serve(bundle: Bundle, profile: str | None = None) -> None:
    active = bundle.profile(profile)
    # Interactive sessions use the packaged policy plus the user's own file.
    policy = load_policy(user_policy_file())
    recorder = TraceRecorder(prices=bundle.prices, base_meta=base_meta(bundle))
    database = state_dir() / "sessions.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    try:
        async with AsyncSqliteSaver.from_conn_string(str(database)) as checkpointer:
            await run_agent(
                HarnessServer(
                    bundle,
                    profile=active.name,
                    recorder=recorder,
                    checkpointer=checkpointer,
                    policy=policy,
                ),
                observers=[recorder.acp_observer],
            )
    finally:
        recorder.close()
