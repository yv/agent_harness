"""ACP front end: serves the agent to an editor or GUI over stdio."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterable
from contextvars import ContextVar
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from acp import run_agent
from acp.schema import (
    ContentToolCallContent,
    PermissionOption,
    PromptResponse,
    SessionMode,
    SessionModeState,
    TextContentBlock,
    ToolCallStart,
    ToolCallUpdate,
)
from deepagents_acp.server import AgentServerACP, AgentSessionContext
from langchain_core.language_models import BaseChatModel
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph.state import CompiledStateGraph
from langgraph.types import Checkpointer

from agent_harness.acp.display import SessionDisplay, call_title
from agent_harness.bundle import DEFAULT_BUNDLE, Bundle
from agent_harness.capabilities import (
    NO_CAPABILITIES,
    Capabilities,
    McpConnections,
    load_capabilities,
)
from agent_harness.models import ModelSet, context_size, env_file, exa_key, shell_env
from agent_harness.permissions import (
    OUTSIDE,
    CredentialSources,
    Decision,
    Effect,
    Gate,
    Policy,
    PolicyError,
    Scope,
    ScopeError,
    Verdict,
    default_policy,
    load_policy,
    load_scope,
    user_policy_file,
    user_scope_file,
)
from agent_harness.permissions.access import describe_access
from agent_harness.permissions.credentials import named_credentials
from agent_harness.permissions.registries import Reach
from agent_harness.permissions.secrets import CredentialFilter
from agent_harness.runtime import (
    DEFAULT_MODE,
    MODES,
    HarnessContext,
    build_orchestrator,
    session_registries,
    session_sandbox,
    session_toolchains,
    workspace_credentials,
)
from agent_harness.runtime.container import ContainerBackend
from agent_harness.runtime.context import current_thread_id
from agent_harness.runtime.orchestrator import ORCHESTRATOR
from agent_harness.runtime.permissions import leaves_sandbox
from agent_harness.runtime.processes import OwnProcesses
from agent_harness.runtime.registries import Registries
from agent_harness.runtime.sandbox import Sandbox, companion_services, shell_tmpdir
from agent_harness.runtime.secrets import learn_credentials
from agent_harness.runtime.subagent import IMPLS
from agent_harness.runtime.terminal import terminal_path
from agent_harness.tools.web import WEB_TOOLS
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
            "before commands that cannot be classified, are destructive or show credentials, and "
            "before tests and scripts use the network or credentials",
        ),
        SessionMode(
            id="auto",
            name="Auto",
            description="Edit files and run shell commands without asking; ask only before "
            "destructive commands, commands that show credentials, and use of the network",
        ),
    ],
)


def _prompt_text(prompt: list) -> str:
    return "\n".join(
        getattr(block, "text", None) or f"[{type(block).__name__}]" for block in prompt
    )


@dataclass(frozen=True)
class _Workspace:
    """What is found out once per session about its directory."""

    credentials: CredentialSources
    sandbox: Sandbox | None
    path: str
    processes: OwnProcesses
    registries: Registries | None
    scope: Scope


_BUILD_WORKSPACE: ContextVar[_Workspace | None] = ContextVar("build_workspace", default=None)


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
        history_dir: Path | None = None,
        policy: Policy | None = None,
        scope_file: Path | None = None,
        exa_key: str | None = None,
        container_override: dict[str, Any] | None = None,
    ) -> None:
        self._bundle = bundle
        self._exa_key = exa_key
        self._display = SessionDisplay(recorder, self._local_path)
        # The turn that runs in each session, so that it can be cancelled at once.
        self._turns: dict[str, asyncio.Future[PromptResponse]] = {}
        self._policy = policy or default_policy()
        self._scope_file = scope_file
        self._container_override = container_override
        self._default_profile = bundle.profile(profile).name
        self._recorder = recorder
        self._secrets = CredentialFilter(self._policy.tables.credentials)
        if recorder is not None:
            recorder.clean = self._secrets.clean_tree
        self._model_overrides = models
        self._handoff_dir = handoff_dir
        self._history_dir = history_dir
        self._client: dict[str, Any] = {}
        self._workspaces: dict[str, _Workspace] = {}
        self._session_workspaces: dict[str, _Workspace] = {}
        self._containers: set[ContainerBackend] = set()
        self._mcp = McpConnections()
        self._capabilities: dict[str, Capabilities] = {}
        # Per session: what the user is told at the first prompt.
        self._notices: dict[str, tuple[str, ...]] = {}
        # Per session: what the user allowed for the rest of it, by command name and
        # subcommand (or tool name), with the strictest class it was allowed for.
        self._always_allowed: dict[str, dict[str, Effect]] = {}
        # Likewise what a command may use in the sandbox (`permissions.access`).
        self._granted_access: dict[str, dict[str, frozenset[str]]] = {}
        # Hosts that package managers may reach beyond the lists, and those that were declined.
        self._reachable: dict[str, frozenset[Reach]] = {}
        self._unreachable: dict[str, frozenset[Reach]] = {}
        # What the sandbox kept from commands in the current turn, per session.
        self._stopped: dict[str, frozenset[str]] = {}
        # What git said when it refused a push in the current turn.
        self._push_refused: dict[str, str] = {}
        self._asking: dict[str, asyncio.Lock] = {}
        # The mode in which the calls of the model's latest answer are decided. The user may
        # have selected another one since (`SessionMode`).
        self._deciding_modes: dict[str, str] = {}
        # A checkpointer passed in is taken to be durable, so the client is told it can
        # reopen past sessions. Without one, sessions last only as long as this process.
        self._checkpointer = checkpointer or MemorySaver()

        # The client's model selector chooses a profile (orchestrator and subagent models
        # together), so the default profile is listed first.
        names = [self._default_profile] + [
            name for name in bundle.profiles if name != self._default_profile
        ]
        choices = [
            {
                "value": name,
                "name": bundle.profiles[name].label,
                "description": bundle.profiles[name].description,
            }
            for name in names
        ]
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

    def _workspace(self, cwd: str) -> _Workspace:
        if cwd not in self._workspaces:
            try:
                scope = load_scope(
                    cwd, user_file=self._scope_file, container_override=self._container_override
                )
            except ScopeError as exc:
                raise PolicyError(str(exc)) from exc
            credentials = workspace_credentials(self._policy, cwd)
            learn_credentials(self._secrets, self._policy, credentials)
            env = shell_env()
            path = ""
            toolchains = None
            if scope.environment != "container":
                raw_path = terminal_path(cwd, env) or env.get("PATH", "")
                toolchains = session_toolchains(self._policy, cwd, path=raw_path, scope=scope)
                path = toolchains.filtered_path_str or raw_path
            sandbox = session_sandbox(
                self._policy,
                cwd,
                credentials,
                interactive=True,
                path=path,
                scope=scope,
                toolchains=toolchains,
            )
            registries = (
                (
                    session_registries(self._policy, cwd, env, scope=scope)
                    if scope.configured
                    else session_registries(self._policy, cwd, env)
                )
                if sandbox and not isinstance(sandbox, ContainerBackend)
                else None
            )
            if isinstance(sandbox, ContainerBackend):
                self._containers.add(sandbox)
            self._workspaces[cwd] = _Workspace(
                credentials, sandbox, path, OwnProcesses(), registries, scope
            )
        return self._workspaces[cwd]

    def _build(self, context: AgentSessionContext) -> CompiledStateGraph:
        workspace = _BUILD_WORKSPACE.get() or self._workspace(context.cwd)
        ctx = HarnessContext(
            bundle=self._bundle,
            models=self._model_set(context.model),
            cwd=Path(context.cwd),
            recorder=self._recorder,
            policy=self._policy,
            scope=workspace.scope,
            credentials=workspace.credentials,
            sandbox=workspace.sandbox,
            secrets=self._secrets,
            registries=workspace.registries,
            approver=self,
            session_mode=self,
            observer=self._display,
            exa_key=self._exa_key,
            path=workspace.path,
            processes=workspace.processes,
            capabilities=self._capabilities.get(context.cwd, NO_CAPABILITIES),
        )
        if self._handoff_dir is not None:
            ctx.handoff_dir = self._handoff_dir
        if self._history_dir is not None:
            ctx.history_dir = self._history_dir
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
        workspace = self._session_workspace(session_id, cwd)
        sandbox = workspace.sandbox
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
                **({"scope_hash": workspace.scope.hash} if workspace.scope.configured else {}),
                **(
                    {"scope_sources": list(workspace.scope.sources)}
                    if workspace.scope.sources
                    else {}
                ),
                "sandbox": sandbox.name if sandbox else False,
                "web": self._exa_key is not None,
                "capabilities": self._capabilities.get(cwd, NO_CAPABILITIES).describe(),
            },
        )

    def on_connect(self, conn: Any) -> None:
        super().on_connect(self._display.connect(conn))

    async def initialize(
        self, protocol_version, client_capabilities=None, client_info=None, **kwargs
    ):
        self._client = {
            "info": plain(client_info) if client_info is not None else None,
            "capabilities": plain(client_capabilities) if client_capabilities is not None else None,
            "protocol_version": protocol_version,
        }
        self._display.child_sessions = getattr(client_capabilities, "subagents", None) is not None
        return await super().initialize(
            protocol_version, client_capabilities, client_info, **kwargs
        )

    def _session_workspace(self, session_id: str, cwd: str) -> _Workspace:
        return self._session_workspaces.get(session_id) or self._workspace(cwd)

    def _local_path(self, session_id: str, path: str) -> str:
        """Where the client finds a file that the agent names by its path in the container."""
        workspace = self._session_workspaces.get(session_id)
        if workspace is None:
            return path
        inside = workspace.scope.checkout_path(path)
        if inside == path:
            return path
        cwd = self._session_cwds.get(session_id) or self._cwd
        return os.path.normpath(os.path.join(cwd, inside))

    def _reset_agent(self, session_id: str) -> None:
        workspace = self._session_workspaces.get(session_id) or _BUILD_WORKSPACE.get()
        token = _BUILD_WORKSPACE.set(workspace)
        try:
            super()._reset_agent(session_id)
        finally:
            _BUILD_WORKSPACE.reset(token)

    async def _look_again(self, cwd: str) -> _Workspace:
        """Find out about the directory anew: files and settings may have changed since."""
        # The gateway of the one before stays: an open session may still use it.
        self._workspaces.pop(cwd, None)
        workspace = self._workspace(cwd)
        self._capabilities[cwd] = await load_capabilities(
            self._bundle, self._mcp, cwd, path=workspace.path
        )
        return workspace

    async def close(self) -> None:
        """Stop the MCP servers and remove this server's containers."""
        try:
            await self._mcp.close()
        finally:
            containers, self._containers = self._containers, set()
            results = await asyncio.gather(
                *(asyncio.to_thread(container.close) for container in containers),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result

    async def new_session(self, cwd, *args, **kwargs):
        workspace = await self._look_again(cwd)
        token = _BUILD_WORKSPACE.set(workspace)
        try:
            response = await super().new_session(cwd, *args, **kwargs)
        finally:
            _BUILD_WORKSPACE.reset(token)
        if isinstance(workspace.sandbox, ContainerBackend):
            self._session_workspaces[response.session_id] = workspace
        self._open_trace(response.session_id, cwd)
        self._notices[response.session_id] = self._capabilities[cwd].problems
        return response

    async def load_session(self, cwd, session_id, *args, **kwargs):
        workspace = await self._look_again(cwd)
        if isinstance(workspace.sandbox, ContainerBackend):
            self._session_workspaces[session_id] = workspace
        token = _BUILD_WORKSPACE.set(workspace)
        try:
            response = await super().load_session(cwd, session_id, *args, **kwargs)
        finally:
            _BUILD_WORKSPACE.reset(token)
        self._open_trace(session_id, cwd)
        self._emit(session_id, "session_loaded")
        state = await self._checkpointed_agent(session_id).aget_state(
            self._session_config(session_id)
        )
        model = self._model_set(self._session_models.get(session_id)).resolve(
            ORCHESTRATOR, lenient=True
        )
        await self._display.restore_usage(
            session_id, state.values.get("messages") or [], context_size(model)
        )
        self._notices[session_id] = self._capabilities[cwd].problems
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
        prompt, kinds = self._without_credentials(prompt)
        notices = self._notices.pop(session_id, ())
        if kinds:
            note = (
                f"A credential in your message ({', '.join(kinds)}) was replaced by a placeholder, "
                "and the model does not get it. If a program needs it, put it into `.env`."
            )
            notices = (*notices, note)
        if notices:
            await self._log_text(session_id, "\n".join(f"- {n}" for n in notices) + "\n\n")
        self._stopped.pop(session_id, None)
        self._push_refused.pop(session_id, None)
        turn = asyncio.ensure_future(super().prompt(prompt, session_id, **kwargs))
        self._turns[session_id] = turn
        try:
            response = await turn
        except asyncio.CancelledError:
            if session_id not in self._cancelled_sessions:
                raise  # the connection ends, not the turn
            self._cancelled_sessions.discard(session_id)
            response = PromptResponse(stop_reason="cancelled")
        except Exception as exc:
            self._emit(session_id, "error", error=repr(exc))
            raise
        finally:
            if self._turns.get(session_id) is turn:
                del self._turns[session_id]
        await self._display.show_usage(session_id)
        usage = self._recorder.usage(session_id) if self._recorder else {}
        self._emit(session_id, "turn_end", stop_reason=response.stop_reason, usage=usage)
        return response

    def _without_credentials(self, prompt: list) -> tuple[list, tuple[str, ...]]:
        """The blocks of a prompt with placeholders, and the kinds of what was replaced."""
        kinds: dict[str, None] = {}

        def cleaned(block: Any) -> Any:
            text = getattr(block, "text", None)
            if not isinstance(text, str) or not (found := self._secrets.kinds(text)):
                return block
            kinds.update(dict.fromkeys(found))
            return block.model_copy(update={"text": self._secrets.clean(text)})

        blocks = []
        for block in prompt:
            resource = getattr(block, "resource", None)  # a file that the user attached
            if resource is not None:
                block = block.model_copy(update={"resource": cleaned(resource)})
            blocks.append(cleaned(block))
        return blocks, tuple(kinds)

    async def cancel(self, session_id: str, **kwargs: Any) -> None:
        self._emit(session_id, "cancel")
        await super().cancel(session_id, **kwargs)
        # The stock server looks at its flag only when the model or a tool has something to
        # show, which can take minutes while a subagent or a command runs.
        if turn := self._turns.get(session_id):
            turn.cancel()

    def _create_tool_call_start(
        self, tool_id: str, tool_name: str, tool_args: dict[str, Any]
    ) -> ToolCallStart:
        start = super()._create_tool_call_start(tool_id, tool_name, tool_args)
        if tool_name in {*self._bundle.subagents, *WEB_TOOLS, "write_todos"}:
            start.title = call_title(tool_name, tool_args)
        if tool_name in WEB_TOOLS:
            start.kind = "fetch"
        return start

    # Permission requests ----------------------------------------------------------------

    def _selected_mode(self, session_id: str) -> str:
        mode = self._session_modes.get(session_id, DEFAULT_MODE)
        return mode if mode in MODES else DEFAULT_MODE

    def _deciding_mode(self, session_id: str) -> str:
        return self._deciding_modes.get(session_id) or self._selected_mode(session_id)

    # The `SessionMode` of the orchestrator. It is asked inside the session's graph.

    def follow(self) -> None:
        session_id = current_thread_id() or ""
        self._deciding_modes[session_id] = self._selected_mode(session_id)

    def deciding(self) -> str:
        return self._deciding_mode(current_thread_id() or "")

    def _gate(self, session_id: str) -> Gate:
        """The policy as the session's agent applies it to the calls that wait."""
        cwd = self._session_cwds.get(session_id) or self._cwd
        workspace = self._session_workspace(session_id, cwd)
        handoff_dir = self._handoff_dir or (state_dir() / "handoffs")
        history_dir = self._history_dir or (state_dir() / "history")
        return self._policy.orchestrator_gate(
            self._deciding_mode(session_id),
            cwd,
            credentials=workspace.credentials,
            contained=workspace.sandbox is not None,
            path=workspace.path,
            unsandboxed=workspace.sandbox.unsandboxed if workspace.sandbox else (),
            targets=workspace.processes.targets,
            sandboxed=workspace.sandbox is not None,
            require_sandbox=True,
            scope=workspace.scope,
            private_tmp=workspace.sandbox.limits.tmp if workspace.sandbox else "",
            shell_tmpdir=shell_tmpdir(workspace.sandbox),
            services=companion_services(workspace.sandbox),
            internal_read_roots=(str(handoff_dir), str(history_dir)),
            toolchain_read_roots=workspace.sandbox.limits.read_roots if workspace.sandbox else (),
            mcp=self._capabilities.get(cwd, NO_CAPABILITIES).mcp_effects(
                self._bundle.orchestrator_uses
            ),
        )

    async def _handle_interrupts(self, *, current_state, session_id, pending_interrupts=None):
        """Ask the client about each tool call that waits for approval.

        This replaces the stock handling, which offers "always allow" for any tool, policy
        files and destructive commands included, and does not say why it asks.
        """
        gate = self._gate(session_id)
        workspace = None
        decisions: list[dict[str, Any]] = []
        requested: list[Any] = []
        for interrupt in pending_interrupts or current_state.interrupts or []:
            requested.append(interrupt.value)
            actions = interrupt.value.get("action_requests") or []
            for action in actions:
                scope = gate.credential_scope(action["name"], action.get("args") or {})
                if scope is None:
                    if workspace is None:
                        workspace = await asyncio.to_thread(
                            workspace_credentials, self._policy, gate.workspace
                        )
                    current_gate = replace(gate, credentials=workspace)
                elif scope:
                    credentials = await asyncio.to_thread(
                        named_credentials, scope, self._policy.tables.credentials
                    )
                    current_gate = replace(gate, credentials=credentials)
                else:
                    current_gate = gate
                decisions.append(await self._ask(session_id, current_gate, interrupt.id, action))
        if decisions:
            self._emit(session_id, "permission_request", requested=requested, decisions=decisions)
        # The other fields are for the trace.
        return [{k: d[k] for k in ("type", "message") if k in d} for d in decisions]

    async def _ask(
        self,
        session_id: str,
        gate: Gate,
        request_id: str,
        action: dict[str, Any],
        before: str = "",
        *,
        question: Verdict | None = None,
    ) -> dict[str, Any]:
        tool = action.get("name") or "tool"
        args = action.get("args") or {}
        verdict = question if question is not None else gate.check_call(tool, args)
        if verdict is not None and verdict.decision == Decision.ASK:
            keys, access_keys = verdict.keys, verdict.access_keys
        else:
            verdict = None
            keys, access_keys = ((tool, Effect.WRITE),), ()  # an edit, where the mode asks
        wants = verdict.wants if verdict else frozenset()
        if wants and not verdict.outside:
            # With what the command already has, so that the user sees the combination.
            verdict = verdict.wanting(wants, self._granted(session_id, access_keys))
        allowed = self._always_allowed.setdefault(session_id, {})
        known = all(key in allowed and allowed[key].rank >= e.rank for key, e in keys)
        rememberable = bool(access_keys if wants else keys)
        if rememberable and known and wants <= self._granted(session_id, access_keys):
            names = [*(key for key, _ in keys), *(access_keys if wants else ())]
            return {"type": "approve", "allowed_before": names}

        if verdict is not None:
            verdict = verdict.without(lambda k: k[0] in allowed and allowed[k[0]].rank >= k[1].rank)
        after = self._notes(session_id, gate, verdict)
        chosen = await self._request(
            session_id,
            request_id,
            _with_reason(_request_title(tool, args), verdict, before, after),
            args,
            _request_content(verdict, before, after),
            _always_label(verdict, keys) if rememberable else None,
        )
        if chosen == "approve_always":
            for key, effect in keys:
                known_effect = allowed.get(key)
                if known_effect is None or effect.rank > known_effect.rank:
                    allowed[key] = effect
            if wants:
                self._grant(session_id, access_keys, wants)
            names = [*(key for key, _ in keys), *(access_keys if wants else ())]
            return {"type": "approve", "remembered": names, "access": sorted(wants)}
        if chosen == "approve":
            return {"type": "approve"}
        # A call the user approved is recorded when it runs; a rejected one never does.
        details = verdict.event() if verdict else {}
        details |= {
            "tool": tool,
            "command": args.get("command"),
            "path": args.get("file_path") or args.get("path"),
            "reason": action.get("description"),
            "decision": "reject",
            "decided_by": "user",
        }
        self._emit(session_id, "permission", **details)
        message = verdict.rejection_text() if verdict else None
        return {"type": "reject", **({"message": message} if message else {})}

    def _notes(self, session_id: str, gate: Gate, verdict: Verdict | None) -> str:
        """What the user should know next to the question: `_outside_note`, and for a push that
        an earlier one was refused, since this one may be a way around that."""
        note = self._outside_note(session_id, gate, verdict)
        refused = self._push_refused.get(session_id)
        if refused and verdict is not None and any(p.push for p in verdict.asked):
            note = f"Earlier in this turn a push was refused: `{refused}`. {note}".rstrip()
        return note

    def _outside_note(self, session_id: str, gate: Gate, verdict: Verdict | None) -> str:
        """Explain confinement for uncertain commands and why a host request may follow one."""
        if verdict is not None and verdict.writes and not verdict.wants:
            return "If you approve, it runs in the sandbox."
        if verdict is None or verdict.classification is None:
            return ""
        if not leaves_sandbox(verdict):
            if gate.contained and verdict.classification.effect == Effect.UNKNOWN:
                return "If you approve, it runs in the sandbox."
            return ""
        stopped = self._stopped.get(session_id)
        return (
            f"Earlier in this turn the sandbox stopped a command that needed {describe_access(stopped)}."
            if stopped
            else ""
        )

    async def _request(
        self,
        session_id: str,
        tool_call_id: str,
        title: str,
        args: dict[str, Any],
        content: list[ContentToolCallContent] | None,
        always: str | None,
    ) -> str | None:
        """The option the user chose; "approve_always" only if `always` offered it."""
        options = [
            PermissionOption(option_id="approve", name="Approve", kind="allow_once"),
            PermissionOption(option_id="reject", name="Reject", kind="reject_once"),
        ]
        if always:
            options.append(
                PermissionOption(option_id="approve_always", name=always, kind="allow_always")
            )
        response = await self._conn.request_permission(
            session_id=session_id,
            tool_call=ToolCallUpdate(
                tool_call_id=tool_call_id, title=title, raw_input=args, content=content
            ),
            options=options,
        )
        chosen = getattr(response.outcome, "option_id", None)
        return chosen if chosen in {o.option_id for o in options} else None

    def _granted(self, session_id: str, keys: Iterable[str]) -> frozenset[str]:
        known = self._granted_access.get(session_id, {})
        found = [known.get(key, frozenset()) for key in keys]
        return frozenset.intersection(*found) if found else frozenset()

    def _grant(self, session_id: str, keys: Iterable[str], access: frozenset[str]) -> None:
        known = self._granted_access.setdefault(session_id, {})
        for key in keys:
            known[key] = known.get(key, frozenset()) | access

    # The `Approver` of the permission middleware. It runs inside the session's graph.

    def granted(self, keys: Iterable[str]) -> frozenset[str]:
        return self._granted(current_thread_id() or "", keys)

    async def may_approve_once(self, call: dict[str, Any], question: Verdict) -> bool:
        session_id = current_thread_id() or ""
        action = {**call, "description": question.request_text()}
        async with self._asking.setdefault(session_id, asyncio.Lock()):
            decision = await self._ask(
                session_id, self._gate(session_id), call["id"], action, question=question
            )
        self._emit(
            session_id,
            "permission_request",
            requested=[{"action_requests": [action]}],
            decisions=[decision],
        )
        return decision["type"] == "approve"

    async def may_rerun(self, call: dict[str, Any], question: Verdict) -> bool:
        session_id = current_thread_id() or ""
        keys = question.access_keys
        # Commands run in parallel; the user gets one question at a time.
        async with self._asking.setdefault(session_id, asyncio.Lock()):
            if keys and question.wants <= self._granted(session_id, keys):
                return True
            args = call.get("args") or {}
            failed = "It failed in the sandbox."
            chosen = await self._request(
                session_id,
                call["id"],
                _with_reason(f"Run again: `{args.get('command', '')}`", question, failed),
                args,
                _request_content(question, failed),
                _always_label(question, ()) if keys else None,
            )
            if chosen == "approve_always":
                self._grant(session_id, keys, question.wants)
            return chosen in ("approve", "approve_always")

    def reachable(self) -> frozenset[Reach]:
        return self._reachable.get(current_thread_id() or "", frozenset())

    async def may_reach(self, call: dict[str, Any], wanted: frozenset[Reach]) -> frozenset[Reach]:
        session_id = current_thread_id() or ""
        async with self._asking.setdefault(session_id, asyncio.Lock()):
            known = self._reachable.get(session_id, frozenset())
            left = wanted - known - self._unreachable.get(session_id, frozenset())
            allowed = wanted & known
            args = call.get("args") or {}
            for reach in sorted(left):
                chosen = await self._request(
                    session_id,
                    call["id"],
                    f"{_reach_question(reach)} Run again: `{args.get('command', '')}`",
                    args,
                    [_text_content(_reach_question(reach))],
                    f"Always send `{reach.variable}` to `{reach.host}` for this project"
                    if reach.variable
                    else f"Allow `{reach.host}` in this session",
                )
                if chosen is None or chosen == "reject":
                    declined = self._unreachable.get(session_id, frozenset())
                    self._unreachable[session_id] = declined | {reach}
                    continue
                allowed |= {reach}
                if chosen != "approve_always":
                    continue
                self._reachable[session_id] = self.reachable() | {reach}
                registries = self._session_workspace(
                    session_id, self._session_cwds.get(session_id) or self._cwd
                )
                if reach.variable and registries.registries is not None:
                    store = registries.registries.store
                    store.allow(registries.registries.workspace, [reach])
            return allowed

    def allowed_before(self, call: dict[str, Any], question: Verdict) -> bool:
        allowed = self._always_allowed.get(current_thread_id() or "", {})
        return bool(question.keys) and all(
            key in allowed and allowed[key].rank >= effect.rank for key, effect in question.keys
        )

    def stopped(self, lacked: frozenset[str]) -> None:
        session_id = current_thread_id() or ""
        self._stopped[session_id] = self._stopped.get(session_id, frozenset()) | lacked

    def push_refused(self, said: str) -> None:
        self._push_refused[current_thread_id() or ""] = said

    async def may_run(self, call: dict[str, Any], question: Verdict, tried: str) -> dict[str, Any]:
        session_id = current_thread_id() or ""
        async with self._asking.setdefault(session_id, asyncio.Lock()):
            return await self._ask(
                session_id,
                self._gate(session_id),
                call["id"],
                {**call, "description": question.reason},
                (
                    "Tried first where it can only write caches and build output, and not finished: "
                    if question.check
                    else "Tried read-only first, and stopped: "
                )
                + f"{tried}.",
            )


def _always_label(verdict: Verdict | None, keys: tuple[tuple[str, Effect], ...]) -> str:
    names = [key for key, _ in keys]
    suffix = ""
    if verdict is not None and verdict.wants:
        names += verdict.access_keys
        what = describe_access(verdict.wants)
        suffix = f" {what}" if verdict.wants == {OUTSIDE} else f" to use {what}"
    names = list(dict.fromkeys(names))
    return f"Always allow {', '.join(f'`{name}`' for name in names)}{suffix} in this session"


def _reach_question(reach: Reach) -> str:
    if reach.variable:
        names = " and ".join(f"`{name}`" for name in reach.variable.split())
        return f"Send {names} to `{reach.host}` as the login for this project's packages?"
    return (
        f"The command wants to load something from `{reach.host}`, which is not on the list of "
        "package registries and download hosts. It would get no login."
    )


def _text_content(text: str) -> ContentToolCallContent:
    return ContentToolCallContent(type="content", content=TextContentBlock(type="text", text=text))


def _request_title(tool: str, args: dict[str, Any]) -> str:
    if tool == "execute":
        return f"Execute: `{args.get('command', '')}`"
    if tool.startswith("mcp__"):
        return f"Call `{tool}`"
    if tool in IMPLS:
        files = ", ".join(f"`{name}`" for name in args.get("files") or [])
        check = f", check with `{args['check']}`" if args.get("check") else ""
        return f"Let `{tool}` edit {files}{check}: {args.get('goal', '')}"
    path = args.get("file_path") or args.get("path") or "."
    verb = {
        "write_file": "Write",
        "edit_file": "Edit",
        "delete": "Delete",
        "read_file": "Read",
        "ls": "List",
        "glob": "Glob",
    }
    return f"{verb.get(tool, tool)} `{path}`"


def _with_reason(title: str, verdict: Verdict | None, before: str = "", after: str = "") -> str:
    """The title with the reason in front. Clients may show the title and not the content (Verre
    does). The call itself is never shortened: the user approves what is written there."""
    if verdict is None:
        return title  # an edit, where the mode asks: there is no other reason
    return " ".join(text for text in (before, verdict.headline(), after, title) if text)


def _request_content(
    verdict: Verdict | None, before: str = "", after: str = ""
) -> list[ContentToolCallContent] | None:
    """Why the user is asked: the deciding part, then every part of the line with its class."""
    if verdict is None:
        return None
    lines = [f"{before} {verdict.request_text()}".strip()]
    if after:
        lines += ["", after]
    parts = verdict.classification.parts if verdict.classification else ()
    if len(parts) > 1:
        lines.append("")
        for part in parts:
            text = " ".join(part.text.split())
            text = text if len(text) <= 100 else text[:97] + "..."
            kind = ", ".join([part.effect.value, *sorted(part.flags)])
            line = f"- `{text}`: {kind}"
            lines.append(f"{line} **(asks)**" if part in verdict.asked else line)
    return [_text_content("\n".join(lines))]


def base_meta(bundle: Bundle) -> dict[str, Any]:
    return {
        "bundle_path": str(bundle.path),
        "bundle_hash": bundle.hash,
        "harness_commit": git_commit(DEFAULT_BUNDLE.parent),
        # The bundle hash does not cover the permission policy, which is not in the bundle.
        "policy_hash": default_policy().hash,
    }


async def serve(
    bundle: Bundle,
    profile: str | None = None,
    scope_file: Path | None = None,
    *,
    container_override: dict[str, Any] | None = None,
) -> None:
    active = bundle.profile(profile)
    # Interactive sessions use the packaged policy plus the user's own file.
    policy = load_policy(user_policy_file())
    recorder = TraceRecorder(prices=bundle.prices, base_meta=base_meta(bundle))
    database = state_dir() / "sessions.db"
    database.parent.mkdir(parents=True, exist_ok=True)
    try:
        async with AsyncSqliteSaver.from_conn_string(str(database)) as checkpointer:
            server = HarnessServer(
                bundle,
                profile=active.name,
                recorder=recorder,
                checkpointer=checkpointer,
                policy=policy,
                scope_file=scope_file if scope_file is not None else user_scope_file(),
                container_override=container_override,
                exa_key=exa_key(),
            )
            try:
                await run_agent(server, observers=[recorder.acp_observer])
            finally:
                await server.close()
    finally:
        recorder.close()
