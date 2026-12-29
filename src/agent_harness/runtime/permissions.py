"""Apply the permission policy to an agent's tool calls.

`execute_interrupts` configures the stock approval step for questions across a model turn.
`PermissionMiddleware` enforces verdicts and requests one-time approval at execution for a
specific native mutation or explicit host command.
"""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import Callable, Iterable
from contextlib import nullcontext
from dataclasses import replace
from functools import cache
from typing import Any, Literal, Protocol

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field, create_model

from agent_harness.permissions import (
    CREDENTIALS,
    EXECUTE,
    FILE_WRITE_TOOLS,
    LOCAL_CURL,
    NETWORK,
    OUTSIDE,
    REGISTRIES,
    SEARCH_TOOLS,
    Classification,
    Decision,
    Effect,
    Gate,
    Verdict,
    hidden_exits,
    local_ports,
    only_scripts,
    shorten,
)
from agent_harness.permissions.credentials import WorkspaceDiscovery
from agent_harness.permissions.registries import Reach
from agent_harness.runtime.cargo import cargo_projects, changes_packages
from agent_harness.runtime.native_files import mutation_identity, native_delete_scope
from agent_harness.runtime.sandbox import CargoUse, ShellAccess, lacking, shell_access
from agent_harness.runtime.trial import Trial

# Where deepagents' file tools have the path.
_PATH_ARGUMENT = {
    **dict.fromkeys(("read_file", *FILE_WRITE_TOOLS), "file_path"),
    **dict.fromkeys(("ls", "glob", "grep"), "path"),
}
_APPROVE = ["approve", "reject"]
# The tools of the orchestrator that a question can be about. `read_file`, `grep`, `ls`,
# and `glob` only when they would expose a credential or read outside the allowed roots.
_ASKED_TOOLS = (EXECUTE, *sorted(FILE_WRITE_TOOLS), "glob", "grep", "ls", "read_file")
_INCOMPLETE = "Workspace credential discovery was incomplete"
_CHANGED = "Credential paths changed during approval. Submit the operation again for approval"


def _check(gate: Gate, call: dict[str, Any]) -> Verdict | None:
    return gate.check_call(call["name"], call.get("args") or {})


def _path(call: dict[str, Any]) -> str:
    args = call.get("args") or {}
    path = args.get("file_path") or args.get("path")
    return path if isinstance(path, str) else ""


class SessionMode(Protocol):
    """The mode of an interactive session, which the user can change while a turn runs.

    A change applies from the next answer of the model. All calls of one answer are decided in
    one mode: the approval step decides again when it resumes, and a call that it let through
    must not count as approved because a stricter mode came in between.
    """

    def follow(self) -> None:
        """An answer of the model has arrived: decide its calls in the mode selected now."""

    def deciding(self) -> str:
        """The mode in which the calls of the latest answer are decided."""


def execute_interrupts(
    verdict_for: Callable[[dict[str, Any]], Verdict | None],
    *,
    ask_for_edits: Callable[[], bool],
    mcp: Iterable[str] = (),
    writers: Iterable[str] = (),
) -> dict[str, Any]:
    """The `interrupt_on` table of an interactive orchestrator.

    A call is asked for when the policy says `ask`, and a file edit in the mode that asks
    for edits. Both are looked up for each call, as the mode can change during a turn.
    `writers` are the subagents that edit: delegating to one is asked for like an edit, once, and
    its own edits are not.
    """
    edits = FILE_WRITE_TOOLS | frozenset(writers)

    def ask(request) -> bool:
        verdict = verdict_for(request.tool_call)
        if verdict is not None and verdict.decision == Decision.REFUSE:
            return False
        if verdict is not None and verdict.decision == Decision.ASK:
            # The execution middleware handles trials and one-time approvals.
            return not (
                verdict.trial
                or verdict.outside
                or verdict.mutation_target is not None
                or verdict.read_target is not None
            )
        return ask_for_edits() and request.tool_call["name"] in edits

    def describe(tool_call, state, runtime) -> str:
        verdict = verdict_for(tool_call)
        if verdict is not None and verdict.decision == Decision.ASK:
            return verdict.request_text()
        goal = (tool_call.get("args") or {}).get("goal")
        return f"{tool_call['name']} `{_path(tool_call) or goal or ''}`"

    entry = {"allowed_decisions": _APPROVE, "when": ask, "description": describe}
    return {tool: dict(entry) for tool in (*_ASKED_TOOLS, *mcp, *writers)}


class Approver(Protocol):
    """The user of an interactive session, for questions that come up while a command runs."""

    def granted(self, keys: Iterable[str]) -> frozenset[str]:
        """The access the user has allowed for the session to every one of these commands."""

    async def may_approve_once(self, call: dict[str, Any], question: Verdict) -> bool:
        """Ask about a native mutation at its resolved target or an explicit host command."""

    async def may_rerun(self, call: dict[str, Any], question: Verdict) -> bool:
        """Ask whether a command that failed in the sandbox may run again with more access."""

    def allowed_before(self, call: dict[str, Any], question: Verdict) -> bool:
        """Whether an answer for the session already covers the question."""

    def stopped(self, lacked: frozenset[str]) -> None:
        """The sandbox kept a command from this, and the user has not allowed it."""

    def push_refused(self, said: str) -> None:
        """A `git push` was refused, with this line of its output."""

    def reachable(self) -> frozenset[Reach]:
        """The hosts beyond the lists that the user has allowed for the session."""

    async def may_reach(self, call: dict[str, Any], wanted: frozenset[Reach]) -> frozenset[Reach]:
        """Ask whether a command that the gateway refused these may run again with them. Returns
        those that were allowed; none if the user declined, now or before in the session."""

    async def may_run(self, call: dict[str, Any], question: Verdict, tried: str) -> dict[str, Any]:
        """Ask the policy's question about a command that could not run read-only. The answer
        has a `type`, and with a rejection maybe a `message` for the model."""


_ACCESS_HELP = (
    "Only if this command failed in the sandbox for lack of it, or certainly will: what it needs "
    "beyond writing to the workspace. `network`: other machines; servers on this one can be reached without it. "
    "`credentials`: reading .env and other credential files of the workspace. `outside`: no "
    "sandbox at all, for a command that has to write elsewhere. The user is asked each time, so "
    "ask for as little as possible, and for the one command that needs it."
)


@cache
def _with_access(schema: type[BaseModel]) -> type[BaseModel]:
    return create_model(
        schema.__name__,
        __base__=schema,
        access=(
            list[Literal["network", "credentials", "outside"]],
            Field(default=[], description=_ACCESS_HELP),
        ),
    )


def _offer_access(tool: Any) -> Any:
    if not isinstance(tool, BaseTool) or tool.name != EXECUTE:
        return tool
    if not isinstance(tool.args_schema, type):
        return tool
    return tool.model_copy(update={"args_schema": _with_access(tool.args_schema)})


def confined(gate: Gate, *, hardened: bool = False) -> ShellAccess:
    """The sandbox for a subagent that writes: only the files of its task."""
    return ShellAccess(only=gate.writable, localhost=True, hardened=hardened)


def _plain_read(result: Classification) -> bool:
    # A command of a service's program needs the network and its login, whatever it does here.
    remote = any(p.remote is not None for p in result.parts)
    return result.effect == Effect.READ and not result.flags and not remote


def leaves_sandbox(verdict: Verdict) -> bool:
    """Whether the command runs outside the sandbox once the user has approved it."""
    return verdict.outside


class PermissionMiddleware(AgentMiddleware):
    """Refuse what the policy refuses, and record every decision.

    Args:
        gate: The policy for this agent and workspace, or a function that returns the one to
            use now, where the session's mode can change.
        emit: Receives one `permission` event per shell command, and per file call that the
            policy decides.
        asked: True if an approval step in front of this middleware has already asked the
            user for every call the policy marks `ask`, so that such a call arrives here
            approved. Without it nobody can be asked, and `ask` is a refusal.
        approver: Asked when a command fails in the sandbox and could run again with more
            access. Without it the agent gets the failure.
        answered: Called when an answer of the model has arrived, before its calls are decided.
    """

    def __init__(
        self,
        gate: Gate | Callable[[], Gate],
        *,
        emit: Callable[..., None] | None = None,
        asked: bool = False,
        approver: Approver | None = None,
        answered: Callable[[], None] | None = None,
        discover: Callable[[tuple[str, ...] | None], WorkspaceDiscovery] | None = None,
    ) -> None:
        super().__init__()
        self._gate = gate
        self._answered = answered or (lambda: None)
        self._emit = emit or (lambda *args, **kwargs: None)
        self.asked = asked
        self.approver = approver
        self._discover = discover
        self._preflight: dict[str, Verdict | None] = {}

    @property
    def gate(self) -> Gate:
        return self._gate if isinstance(self._gate, Gate) else self._gate()

    def _with_discovery(self, discovery: WorkspaceDiscovery | None) -> Gate:
        gate = self.gate
        return replace(gate, credentials=discovery.credentials) if discovery is not None else gate

    def preflight_verdict(self, call: dict[str, Any]) -> Verdict | None:
        if call["id"] in self._preflight:
            return self._preflight[call["id"]]
        return _check(self.gate, call)

    def _scope(self, call: dict[str, Any]) -> tuple[str, ...] | None:
        return self.gate.credential_scope(call["name"], call.get("args") or {})

    def _refuse(self, request, verdict: Verdict) -> ToolMessage:
        call = request.tool_call
        return ToolMessage(
            content=verdict.refusal_text(),
            tool_call_id=call["id"],
            name=call["name"],
            status="error",
        )

    def _check(
        self, request, verdict: Verdict | None, *, once_approved: bool = False
    ) -> tuple[ToolMessage | None, Verdict | None]:
        """The refusal, or None and the verdict that the call runs under."""
        call = request.tool_call
        if verdict is None:
            return None, None
        event: dict[str, Any] = {"tool": call["name"], **verdict.event()}
        if call["name"] != EXECUTE:
            event["path"] = _path(call)
        approved = verdict.decision == Decision.ASK and self.asked
        if (
            verdict.outside
            or verdict.mutation_target is not None
            or verdict.read_target is not None
        ):
            approved = once_approved
        if verdict.decision == Decision.ALLOW or approved:
            event["decision"] = Decision.ALLOW.value
            event["decided_by"] = "user" if approved else "scope" if verdict.scoped else "policy"
            if call["name"] == EXECUTE:
                event["contained"] = self.gate.sandboxed and not leaves_sandbox(verdict)
            if verdict.code:
                event["access"] = sorted(self._granted(verdict))
            self._emit("permission", **event)
            return None, verdict
        event["decision"] = Decision.REFUSE.value
        event["decided_by"] = "policy"
        self._emit("permission", **event)
        return self._refuse(request, verdict), verdict

    def _granted(self, verdict: Verdict) -> frozenset[str]:
        """What a line that runs code gets: by the policy, by this answer, and for the session."""
        if self.approver is None or not verdict.access_keys:
            return verdict.access
        return verdict.access | (self.approver.granted(verdict.access_keys) - {OUTSIDE})

    def _access(self, verdict: Verdict) -> ShellAccess:
        """The sandbox capabilities of an allowed command."""
        result = verdict.classification
        if result is None:
            return ShellAccess()
        scripts = only_scripts(result)
        if self.gate.setting is None and self.gate.writable is not None:
            return confined(self.gate, hardened=scripts)
        if (self.asked or verdict.scoped) and leaves_sandbox(verdict):
            return ShellAccess(outside=True)
        unnamed = any(p.unnamed_file for p in result.parts)
        if verdict.code:
            access = self._granted(verdict)
            return ShellAccess(
                hardened=scripts,
                network=NETWORK in access,
                registries=REGISTRIES in access and NETWORK not in access,
                reach=self.approver.reachable() if self.approver else frozenset(),
                credentials=CREDENTIALS in access,
                interactive=True,
                ports=local_ports(result),
                blocked=set(),
                cargo=self._cargo(verdict),
            )
        plain_read = _plain_read(result)
        return ShellAccess(
            localhost=self.asked and any(p.key == LOCAL_CURL for p in result.parts),
            ports=local_ports(result) if self.asked else frozenset(),
            # The whole line is known, and none of it shows the values.
            readable=frozenset(result.masked) if plain_read and not unnamed else frozenset(),
            hardened=scripts,
            # What the analysis of a script missed cannot change the project.
            read_only=scripts and plain_read and not any(p.needs_writing for p in result.parts),
        )

    def _cargo(self, verdict: Verdict) -> CargoUse | None:
        """What the shell has to know to load packages for Cargo before the command."""
        result = verdict.classification
        projects = cargo_projects(result, self.gate.workspace) if result else ()
        if not projects:
            return None
        repeatable = self.gate.policy.access.is_repeatable(result)
        return CargoUse(projects, repeatable, changes_packages(result))

    def _in_workspace(self, request):
        """The call with an absolute path. deepagents' file tools take `src/a.py` as `/src/a.py`,
        while the policy, and everybody else, takes it as a file of the workspace. In a
        container session every path is one of the container."""
        call = request.tool_call
        args = call.get("args") or {}
        container = self.gate.scope.environment == "container"
        name = _PATH_ARGUMENT.get(call["name"])
        if container and call["name"] in SEARCH_TOOLS:
            name = "path"
        path = args.get(name) if name else None
        if call["name"] in FILE_WRITE_TOOLS:
            return request  # Checked and pinned to the resolved target in _mutation.
        if not isinstance(path, str) or not path or "\x00" in path:
            return request
        if container:
            path = self.gate.tool_path(call["name"], path)
            return request.override(tool_call={**call, "args": {**args, name: path}})
        if path.startswith("/"):
            return request
        if path.startswith("~") and call["name"] != "read_file":
            return request
        path = os.path.normpath(os.path.join(self.gate.workspace, os.path.expanduser(path)))
        return request.override(tool_call={**call, "args": {**args, name: path}})

    def _mutation(self, request, gate: Gate) -> tuple[Any, Verdict | None]:
        call = request.tool_call
        tool = call["name"]
        path = (call.get("args") or {}).get("file_path")
        if not isinstance(path, str) or not path or "\x00" in path:
            return request, gate.check_mutation(tool, "")
        target = gate.mutation_path(tool, path)
        # CompositeBackend routes these virtual namespaces to the harness's stores.
        if gate.is_store(target):
            return request, Verdict(Decision.REFUSE, reason="The harness's store is read-only")
        verdict = gate.check_mutation(tool, path, target=target)
        shown = gate.shown_path(target) if gate.scope.environment == "container" else target
        args = {**call["args"], "file_path": shown}
        return request.override(tool_call={**call, "args": args}), verdict

    @staticmethod
    def _without_access(request):
        """The call as the tool takes it: `access` is for the gate alone."""
        call = request.tool_call
        args = call.get("args") or {}
        if call["name"] != EXECUTE or "access" not in args:
            return request
        args = {k: v for k, v in args.items() if k != "access"}
        return request.override(tool_call={**call, "args": args})

    def _question(self, verdict: Verdict, access: ShellAccess) -> Verdict | None:
        """What to ask the user after the command failed for lack of something, if anything."""
        if not access.blocked or self.approver is None or access.outside:
            return None
        if not self.gate.policy.access.is_repeatable(verdict.classification):
            return None
        has = {NETWORK} if access.network else {REGISTRIES} if access.registries else set()
        has |= {CREDENTIALS} if access.credentials else set()
        wants = frozenset(access.blocked - has)
        if access.refused:
            # The user was asked about those hosts by name, and all of them is not the next question.
            wants -= {NETWORK}
        first = NETWORK in wants and not access.registries
        if first and self.gate.policy.access.asks_registries(verdict.own_code):
            wants = wants - {NETWORK} | {REGISTRIES}
        return verdict.wanting(wants, frozenset(has)) if wants else None

    async def _reach(self, request, verdict: Verdict, access: ShellAccess) -> frozenset[Reach]:
        """Ask about the hosts that the gateway refused, if the command can run a second time."""
        wanted = frozenset(access.refused - access.reach)
        if not wanted or self.approver is None:
            return frozenset()
        if not self.gate.policy.access.is_repeatable(verdict.classification):
            return frozenset()
        allowed = await self.approver.may_reach(request.tool_call, wanted)
        self._emit(
            "registry_reach",
            command=verdict.classification.command,
            wanted=[[r.host, r.variable] for r in sorted(wanted)],
            allowed=[[r.host, r.variable] for r in sorted(allowed)],
        )
        return allowed

    def _note_stopped(self, result: Any, access: ShellAccess) -> None:
        """Tell the approver what the sandbox kept from the command. An agent that rewords the
        command next may come to a form that the user is asked about and that runs outside."""
        if self.approver is None or access.outside or not isinstance(result, ToolMessage):
            return
        lacked = set(access.blocked or ())
        if not access.credentials:
            # Also in a command that succeeds: `python x.py 2> err; tail err`.
            files = (
                access.discovery.credentials.paths
                if access.discovery
                else self.gate.credentials.paths
            )
            lacked |= lacking(result.text, network=True, unreadable=files)
        if access.network:
            lacked.discard(NETWORK)
        if lacked:
            self.approver.stopped(frozenset(lacked))

    def _note_push(self, result: Any, verdict: Verdict) -> None:
        """Tell the approver that a push was refused. The next one may go another way: to another
        address, with another login."""
        if self.approver is None or not isinstance(result, ToolMessage):
            return
        result_of = verdict.classification
        if result_of is None or not any(p.push is not None for p in result_of.parts):
            return
        found = _PUSH_REFUSED.search(result.text)
        if found:
            self.approver.push_refused(shorten(found[0].replace("`", "'")))

    def _offer(self, request):
        if not (self.gate.contained or self.gate.require_sandbox):
            return request
        return request.override(tools=[_offer_access(tool) for tool in request.tools])

    def wrap_model_call(self, request, handler):
        response = handler(self._offer(request))
        self._answered()
        self._preflight = self._prepare_preflight(response) if self.asked else {}
        return response

    async def awrap_model_call(self, request, handler):
        response = await handler(self._offer(request))
        self._answered()
        has_tools = any(
            isinstance(message, AIMessage) and message.tool_calls for message in response.result
        )
        self._preflight = (
            await asyncio.to_thread(self._prepare_preflight, response)
            if self.asked and self._discover is not None and has_tools
            else {}
        )
        return response

    def _prepare_preflight(self, response) -> dict[str, Verdict | None]:
        """Remember the decisions that the stock interrupt will replay after approval."""
        if self._discover is None:
            return {}
        verdicts = {}
        workspace = None
        for message in response.result:
            if not isinstance(message, AIMessage):
                continue
            for call in message.tool_calls:
                scope = self._scope(call)
                if scope == ():
                    continue
                if scope is None:
                    if workspace is None:
                        workspace = self._discover(None)
                    discovery = workspace
                else:
                    discovery = self._discover(scope)
                verdicts[call["id"]] = (
                    _check(self._with_discovery(discovery), call)
                    if discovery.complete
                    else Verdict(Decision.REFUSE, reason=_INCOMPLETE)
                )
        return verdicts

    def _tried(self, request, verdict: Verdict, trial: Trial) -> None:
        call = request.tool_call
        self._emit(
            "sandbox_trial",
            command=verdict.classification.command,
            result="ok" if trial.clean else "stopped",
            reason=None if trial.clean else trial.reason,
            denied=trial.denied,
            check=trial.check,
        )
        if trial.clean:
            event = {"tool": call["name"], **verdict.event()}
            event |= {"decision": Decision.ALLOW.value, "decided_by": "policy", "trial": True}
            self._emit("permission", **event)

    async def _try(
        self, request, verdict: Verdict, handler, discovery: WorkspaceDiscovery | None
    ) -> Any:
        """Run the command read-only. If it needs more, ask the user, who has not been asked
        about it. Returns the result to pass on, or None if the command may now run."""
        call = request.tool_call
        if self.approver is None:
            return self._refuse(request, verdict)
        if self.approver.allowed_before(call, verdict):
            return None
        trial = Trial(check=verdict.check)
        with shell_access(ShellAccess(trial=trial, discovery=discovery)):
            result = await handler(self._without_access(request))
        self._tried(request, verdict, trial)
        if trial.clean:
            return result
        answer = await self.approver.may_run(call, verdict, trial.reason)
        if answer["type"] == "approve":
            return None
        reason = answer.get("message") or "none given. Do not retry it unless the user asks."
        return ToolMessage(
            content=f"User rejected the tool call for `{call['name']}` with reason: {reason}",
            tool_call_id=call["id"],
            name=call["name"],
            status="error",
        )

    def wrap_tool_call(self, request, handler):
        scope = self._scope(request.tool_call)
        discovery = self._discover(scope) if self._discover and scope != () else None
        if discovery is not None and scope != self._scope(request.tool_call):
            return self._check(
                request, Verdict(Decision.REFUSE, reason="The file target changed during discovery")
            )[0]
        if discovery is not None and not discovery.complete:
            return self._check(request, Verdict(Decision.REFUSE, reason=_INCOMPLETE))[0]
        gate = self._with_discovery(discovery)
        if request.tool_call["name"] in FILE_WRITE_TOOLS:
            target, verdict = self._mutation(request, gate)
            refused, _ = self._check(request, verdict)
            if refused is not None:
                return refused
            with native_delete_scope(recursive=scope is None or self._discover is None):
                return handler(target)
        verdict = self._execution_verdict(gate, request.tool_call)
        request = self._in_workspace(request)
        if verdict is not None and verdict.trial:
            return self._refuse(request, verdict)  # nobody was asked, and nobody can be here
        refused, verdict = self._check(request, verdict)
        if refused is not None:
            return refused
        with (
            shell_access(replace(self._access(verdict), discovery=discovery))
            if verdict
            else nullcontext()
        ):
            return _with_hidden_exits(handler(self._without_access(request)), verdict)

    async def awrap_tool_call(self, request, handler):
        scope = self._scope(request.tool_call)
        discover = self._discover if scope != () else None
        discovery = await asyncio.to_thread(discover, scope) if discover else None
        if discovery is not None and scope != self._scope(request.tool_call):
            return self._check(
                request, Verdict(Decision.REFUSE, reason="The file target changed during discovery")
            )[0]
        if discovery is not None and not discovery.complete:
            return self._check(request, Verdict(Decision.REFUSE, reason=_INCOMPLETE))[0]
        gate = self._with_discovery(discovery)
        if request.tool_call["name"] in FILE_WRITE_TOOLS:
            target, verdict = self._mutation(request, gate)
            approved = False
            if verdict is not None and verdict.mutation_target is not None and self.approver:
                identity = mutation_identity(verdict.mutation_target)
                if not await self.approver.may_approve_once(request.tool_call, verdict):
                    return self._refuse(
                        request, replace(verdict, reason="The user declined this mutation")
                    )
                current_scope = self._scope(request.tool_call)
                refreshed = await asyncio.to_thread(discover, current_scope) if discover else None
                current, current_verdict = self._mutation(request, self._with_discovery(refreshed))
                if (
                    current_scope != scope
                    or (refreshed is not None and not refreshed.complete)
                    or current.tool_call != target.tool_call
                    or current_verdict != verdict
                    or mutation_identity(verdict.mutation_target) != identity
                ):
                    changed = replace(
                        verdict,
                        decision=Decision.REFUSE,
                        reason="The target or its permissions changed during approval",
                    )
                    refused, _ = self._check(request, changed)
                    return refused
                approved = True
            refused, _ = self._check(request, verdict, once_approved=approved)
            if refused is not None:
                return refused
            with native_delete_scope(recursive=scope is None or self._discover is None):
                return await handler(target)
        verdict = self._execution_verdict(gate, request.tool_call)
        request = self._in_workspace(request)
        once_approved = False
        needs_read_approval = (
            verdict is not None
            and verdict.read_target is not None
            and verdict.decision == Decision.ASK
            and self.asked
            and self.approver is not None
        )
        if needs_read_approval:
            assert verdict is not None and self.approver is not None
            once_approved = await self.approver.may_approve_once(request.tool_call, verdict)
            if not once_approved:
                return self._refuse(
                    request, replace(verdict, reason="The user declined this out-of-scope read")
                )
            current_scope = self._scope(request.tool_call)
            refreshed = (
                await asyncio.to_thread(discover, current_scope)
                if discover and current_scope != ()
                else None
            )
            current_verdict = _check(self._with_discovery(refreshed), request.tool_call)
            if (
                (refreshed is not None and not refreshed.complete)
                or current_verdict is None
                or current_verdict != verdict
            ):
                changed = replace(
                    verdict,
                    decision=Decision.REFUSE,
                    reason="The target or its permissions changed during approval",
                )
                refused, _ = self._check(request, changed)
                return refused
        needs_outside_approval = (
            verdict is not None
            and verdict.outside
            and verdict.decision == Decision.ASK
            and self.asked
            and self.approver is not None
        )
        if needs_outside_approval:
            assert verdict is not None and self.approver is not None
            once_approved = await self.approver.may_approve_once(request.tool_call, verdict)
            if not once_approved:
                return self._refuse(
                    request, replace(verdict, reason="The user declined host access")
                )
        if verdict is not None and verdict.trial:
            result = await self._try(request, verdict, handler, discovery)
            if result is not None:
                return _with_hidden_exits(result, verdict)
        if verdict is not None and (needs_outside_approval or verdict.trial):
            discovery, reason = await self._refresh_after_approval(discovery)
            if reason:
                return self._check(request, Verdict(Decision.REFUSE, reason=reason))[0]
        refused, verdict = self._check(request, verdict, once_approved=once_approved)
        if refused is not None:
            return refused
        request = self._without_access(request)
        if verdict is None:
            return await handler(request)
        access = replace(self._access(verdict), discovery=discovery)
        while True:
            with shell_access(access):
                result = await handler(request)
            self._note_push(result, verdict)
            # Each round asks for something the command did not have, so this ends.
            reached = await self._reach(request, verdict, access)
            if reached:
                discovery, reason = await self._refresh_after_approval(discovery)
                if reason:
                    return _with_note(result, f"{reason}.")
                access = replace(
                    access,
                    discovery=discovery,
                    reach=access.reach | reached,
                    refused=set(),
                    blocked=set(),
                )
                continue
            question = self._question(verdict, access)
            if question is None:
                self._note_stopped(result, access)
                return _with_hidden_exits(result, verdict)
            given = question.wants == {REGISTRIES} and self.gate.policy.access.is_given_registries(
                verdict.classification
            )
            allowed = given or await self.approver.may_rerun(request.tool_call, question)
            self._emit(
                "sandbox_rerun",
                command=verdict.classification.command,
                access=sorted(question.access),
                wants=sorted(question.wants),
                decision="allow" if allowed else "reject",
                decided_by="policy" if given else "user",
            )
            if not allowed:
                self._note_stopped(result, access)
                result = _with_hidden_exits(result, verdict)
                return _with_note(result, "The user was asked to allow more and declined.")
            discovery, reason = await self._refresh_after_approval(discovery)
            if reason:
                return _with_note(result, f"{reason}.")
            access = ShellAccess(
                discovery=discovery,
                network=NETWORK in question.access,
                registries=REGISTRIES in question.access and NETWORK not in question.access,
                reach=access.reach,
                credentials=CREDENTIALS in question.access,
                interactive=True,
                blocked=set(),
                cargo=self._cargo(verdict),
            )

    async def _refresh_after_approval(
        self, previous: WorkspaceDiscovery | None
    ) -> tuple[WorkspaceDiscovery | None, str]:
        if previous is None or self._discover is None:
            return previous, ""
        current = await asyncio.to_thread(self._discover, None)
        if not current.complete:
            return current, _INCOMPLETE
        return current, _CHANGED if current.credentials != previous.credentials else ""

    def _execution_verdict(self, gate: Gate, call: dict[str, Any]) -> Verdict | None:
        verdict = _check(gate, call)
        if (
            self.asked
            and verdict is not None
            and verdict.decision == Decision.ASK
            and call["id"] in self._preflight
            and self._preflight[call["id"]] != verdict
            and not (verdict.outside or verdict.trial or verdict.read_target is not None)
        ):
            return replace(verdict, decision=Decision.REFUSE, reason=_CHANGED)
        return verdict


# What git says about a push that did not happen. The exit code may be that of `tail`.
_PUSH_REFUSED = re.compile(
    r"! \[(?:remote )?rejected\].*|(?:fatal|error|remote): .*(?:denied|refus|not authorized|"
    r"Authentication failed|could not read|Could not read|Repository not found).*|"
    r".*Permission denied \(publickey.*"
)


def _with_hidden_exits(result: Any, verdict: Verdict | None) -> Any:
    """Say so if the result reports a success that only the end of a pipe had."""
    if verdict is None or verdict.classification is None or not isinstance(result, ToolMessage):
        return result
    if not isinstance(result.artifact, dict) or result.artifact.get("exit_code") != 0:
        return result
    hidden = hidden_exits(verdict.classification)
    if not hidden:
        return result
    names = ", ".join(f"`{shorten(text)}`" for text in hidden[:3])
    names += " and others" if len(hidden) > 3 else ""
    return _with_note(
        result,
        f"Exit code 0 does not say whether {names} succeeded: a pipe has the exit code of its "
        "last command. Look at the output.",
    )


def _with_note(result: Any, note: str) -> Any:
    if isinstance(result, ToolMessage) and isinstance(result.content, str):
        return result.model_copy(update={"content": f"{result.content}\n[{note}]"})
    return result
