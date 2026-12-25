"""Apply the permission policy to an agent's tool calls.

`PermissionMiddleware` sits on every agent that can run a shell command. It lets a call
through, or returns a refusal to the model as the tool result. Questions to the user are not
raised here: `execute_interrupts` configures the stock approval step, which asks once per
model turn for all calls that need it, in the form the ACP layer shows.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from contextlib import nullcontext
from functools import cache
from typing import Any, Literal, Protocol

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool
from pydantic import BaseModel, Field, create_model

from agent_harness.permissions import (
    CREDENTIALS,
    EXECUTE,
    FILE_WRITE_TOOLS,
    NETWORK,
    OUTSIDE,
    Decision,
    Effect,
    Gate,
    Verdict,
)
from agent_harness.runtime.sandbox import ShellAccess, shell_access

_APPROVE = ["approve", "reject"]
# The tools of the orchestrator that a question can be about. `read_file` and `grep` only
# when they would show a credential.
_ASKED_TOOLS = (EXECUTE, *sorted(FILE_WRITE_TOOLS), "grep", "read_file")


def _check(gate: Gate, call: dict[str, Any]) -> Verdict | None:
    return gate.check_call(call["name"], call.get("args") or {})


def _path(call: dict[str, Any]) -> str:
    args = call.get("args") or {}
    path = args.get("file_path") or args.get("path")
    return path if isinstance(path, str) else ""


def execute_interrupts(gate: Gate, *, ask_for_edits: bool) -> dict[str, Any]:
    """The `interrupt_on` table of an interactive orchestrator.

    A call is asked for when the policy says `ask`, and a file edit in the mode that asks
    for edits.
    """

    def ask(request) -> bool:
        verdict = _check(gate, request.tool_call)
        if verdict is not None and verdict.decision == Decision.ASK:
            return True
        return ask_for_edits and request.tool_call["name"] in FILE_WRITE_TOOLS

    def describe(tool_call, state, runtime) -> str:
        verdict = _check(gate, tool_call)
        if verdict is not None and verdict.decision == Decision.ASK:
            return verdict.request_text()
        return f"{tool_call['name']} `{_path(tool_call)}`"

    entry = {"allowed_decisions": _APPROVE, "when": ask, "description": describe}
    return {tool: dict(entry) for tool in _ASKED_TOOLS}


class Approver(Protocol):
    """The user of an interactive session, for questions that come up while a command runs."""

    def granted(self, keys: Iterable[str]) -> frozenset[str]:
        """The access the user has allowed for the session to every one of these commands."""

    async def may_rerun(self, call: dict[str, Any], question: Verdict) -> bool:
        """Ask whether a command that failed in the sandbox may run again with more access."""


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


class PermissionMiddleware(AgentMiddleware):
    """Refuse what the policy refuses, and record every decision.

    Args:
        gate: The policy for this agent and workspace.
        emit: Receives one `permission` event per shell command, and per file call that the
            policy decides.
        asked: True if an approval step in front of this middleware has already asked the
            user for every call the policy marks `ask`, so that such a call arrives here
            approved. Without it nobody can be asked, and `ask` is a refusal.
        approver: Asked when a command fails in the sandbox and could run again with more
            access. Without it the agent gets the failure.
    """

    def __init__(
        self,
        gate: Gate,
        *,
        emit: Callable[..., None] | None = None,
        asked: bool = False,
        approver: Approver | None = None,
    ) -> None:
        super().__init__()
        self.gate = gate
        self._emit = emit or (lambda *args, **kwargs: None)
        self.asked = asked
        self.approver = approver

    def _refuse(self, request, verdict: Verdict) -> ToolMessage:
        call = request.tool_call
        return ToolMessage(
            content=verdict.refusal_text(),
            tool_call_id=call["id"],
            name=call["name"],
            status="error",
        )

    def _check(self, request) -> tuple[ToolMessage | None, Verdict | None]:
        """The refusal, or None and the verdict that the call runs under."""
        call = request.tool_call
        verdict = _check(self.gate, call)
        if verdict is None:
            return None, None
        event: dict[str, Any] = {"tool": call["name"], **verdict.event()}
        if call["name"] != EXECUTE:
            event["path"] = _path(call)
        approved = verdict.decision == Decision.ASK and self.asked
        if verdict.decision == Decision.ALLOW or approved:
            event["decision"] = Decision.ALLOW.value
            event["decided_by"] = "user" if approved else "policy"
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
        return verdict.access | self.approver.granted(verdict.access_keys)

    def _access(self, verdict: Verdict) -> ShellAccess:
        """Whether a command that may run does so in the sandbox, if there is one, and with what.

        Without a user every command stays inside. In an interactive session `read` commands
        do, so that a wrong table entry cannot write, and code that nobody was asked about
        does, with the access that was allowed. What the user approved by its command line, and
        plain writes that the mode allows (`git commit`, `mkdir`), run outside.
        """
        result = verdict.classification
        if result is None:
            return ShellAccess()
        if verdict.code:
            access = self._granted(verdict)
            return ShellAccess(
                outside=OUTSIDE in access,
                network=NETWORK in access,
                credentials=CREDENTIALS in access,
                interactive=True,
                blocked=set(),
            )
        plain_read = result.effect == Effect.READ and not result.flags
        return ShellAccess(
            outside=self.asked and not plain_read,
            # The whole line is known, and none of it shows the values.
            readable=frozenset(result.masked) if plain_read else frozenset(),
        )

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
        has = {NETWORK} if access.network else set()
        has |= {CREDENTIALS} if access.credentials else set()
        wants = frozenset(access.blocked - has)
        return verdict.wanting(wants, frozenset(has)) if wants else None

    def _offer(self, request):
        if not self.gate.contained:
            return request
        return request.override(tools=[_offer_access(tool) for tool in request.tools])

    def wrap_model_call(self, request, handler):
        return handler(self._offer(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._offer(request))

    def wrap_tool_call(self, request, handler):
        refused, verdict = self._check(request)
        if refused is not None:
            return refused
        with shell_access(self._access(verdict)) if verdict else nullcontext():
            return handler(self._without_access(request))

    async def awrap_tool_call(self, request, handler):
        refused, verdict = self._check(request)
        if refused is not None:
            return refused
        request = self._without_access(request)
        if verdict is None:
            return await handler(request)
        access = self._access(verdict)
        while True:
            with shell_access(access):
                result = await handler(request)
            # Each round asks for something the command did not have, so this ends.
            question = self._question(verdict, access)
            if question is None:
                return result
            allowed = await self.approver.may_rerun(request.tool_call, question)
            self._emit(
                "sandbox_rerun",
                command=verdict.classification.command,
                access=sorted(question.access),
                wants=sorted(question.wants),
                decision="allow" if allowed else "reject",
            )
            if not allowed:
                return _with_note(result, "The user was asked to allow more and declined.")
            access = ShellAccess(
                network=NETWORK in question.access,
                credentials=CREDENTIALS in question.access,
                interactive=True,
                blocked=set(),
            )


def _with_note(result: Any, note: str) -> Any:
    if isinstance(result, ToolMessage) and isinstance(result.content, str):
        return result.model_copy(update={"content": f"{result.content}\n[{note}]"})
    return result
