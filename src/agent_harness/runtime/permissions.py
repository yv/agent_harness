"""Apply the permission policy to an agent's tool calls.

`PermissionMiddleware` sits on every agent that can run a shell command. It lets a call
through, or returns a refusal to the model as the tool result. Questions to the user are not
raised here: `execute_interrupts` configures the stock approval step, which asks once per
model turn for all calls that need it, in the form the ACP layer shows.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import ToolMessage

from agent_harness.permissions import FILE_WRITE_TOOLS, Decision, Gate, Verdict

EXECUTE = "execute"
_APPROVE = ["approve", "reject"]


def _command(call: dict[str, Any]) -> str:
    command = (call.get("args") or {}).get("command")
    return command if isinstance(command, str) else ""


def _file_path(call: dict[str, Any]) -> str:
    path = (call.get("args") or {}).get("file_path")
    return path if isinstance(path, str) else ""


def execute_interrupts(gate: Gate, *, ask_for_edits: bool) -> dict[str, Any]:
    """The `interrupt_on` table of an interactive orchestrator.

    A shell command is asked for when the policy says `ask`. A file edit is asked for in
    the mode that asks for edits, and in every mode when it changes a policy file.
    """

    def ask_for_command(request) -> bool:
        return gate.check(_command(request.tool_call)).decision == Decision.ASK

    def describe_command(tool_call, state, runtime) -> str:
        return gate.check(_command(tool_call)).request_text()

    def ask_for_file(request) -> bool:
        return ask_for_edits or gate.check_file(_file_path(request.tool_call)) is not None

    def describe_file(tool_call, state, runtime) -> str:
        verdict = gate.check_file(_file_path(tool_call))
        if verdict is not None:
            return verdict.request_text()
        return f"{tool_call['name']} `{_file_path(tool_call)}`"

    table: dict[str, Any] = {
        EXECUTE: {
            "allowed_decisions": _APPROVE,
            "when": ask_for_command,
            "description": describe_command,
        }
    }
    for tool in sorted(FILE_WRITE_TOOLS):
        table[tool] = {
            "allowed_decisions": _APPROVE,
            "when": ask_for_file,
            "description": describe_file,
        }
    return table


class PermissionMiddleware(AgentMiddleware):
    """Refuse what the policy refuses, and record every decision.

    Args:
        gate: The policy for this agent and workspace.
        emit: Receives one `permission` event per shell command.
        asked: True if an approval step in front of this middleware has already asked the
            user for every call the policy marks `ask`, so that such a call arrives here
            approved. Without it nobody can be asked, and `ask` is a refusal.
    """

    def __init__(
        self,
        gate: Gate,
        *,
        emit: Callable[..., None] | None = None,
        asked: bool = False,
    ) -> None:
        super().__init__()
        self.gate = gate
        self._emit = emit or (lambda *args, **kwargs: None)
        self.asked = asked

    def _refuse(self, request, verdict: Verdict) -> ToolMessage:
        call = request.tool_call
        return ToolMessage(
            content=verdict.refusal_text(),
            tool_call_id=call["id"],
            name=call["name"],
            status="error",
        )

    def _check(self, request) -> ToolMessage | None:
        call = request.tool_call
        name = call["name"]
        if name == EXECUTE:
            verdict = self.gate.check(_command(call))
        elif name in FILE_WRITE_TOOLS:
            verdict = self.gate.check_file(_file_path(call))
            if verdict is None:
                return None
        else:
            return None
        event: dict[str, Any] = {"tool": name, **verdict.event()}
        if name != EXECUTE:
            event["path"] = _file_path(call)
        approved = verdict.decision == Decision.ASK and self.asked
        if verdict.decision == Decision.ALLOW or approved:
            event["decision"] = Decision.ALLOW.value
            event["decided_by"] = "user" if approved else "policy"
            self._emit("permission", **event)
            return None
        event["decision"] = Decision.REFUSE.value
        event["decided_by"] = "policy"
        self._emit("permission", **event)
        return self._refuse(request, verdict)

    def wrap_tool_call(self, request, handler):
        refused = self._check(request)
        return refused if refused is not None else handler(request)

    async def awrap_tool_call(self, request, handler):
        refused = self._check(request)
        return refused if refused is not None else await handler(request)
