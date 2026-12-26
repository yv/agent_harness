"""Follow a run while it happens, for a front end that shows it.

The trace recorder writes down what happened; an `Observer` is told as it happens, in order,
and by agent run. `ObserverMiddleware` reports the model and tool calls of one agent.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage

from agent_harness.contracts import SubagentResult


@dataclass(frozen=True)
class AgentRun:
    """One agent at work: the orchestrator in a session, or a subagent on a task."""

    agent: str
    session_id: str
    # The size of the model's context window in tokens, if it is known.
    context_size: int | None = None
    # Only for a subagent: its run, the call that started it, and its task in short.
    handoff_id: str | None = None
    tool_call_id: str | None = None
    description: str = ""
    task: str = ""


class Observer(Protocol):
    async def subagent_started(self, run: AgentRun) -> None:
        """A subagent was given a task."""

    async def subagent_prompted(self, run: AgentRun, text: str) -> None:
        """The first message the subagent's model gets."""

    async def model_replied(self, run: AgentRun, message: AIMessage) -> None:
        """A model call ended. Its usage is already recorded."""

    async def compacted(self, run: AgentRun, before: int, after: int) -> None:
        """Older messages were replaced by a summary; the sizes are in tokens."""

    async def tool_started(self, run: AgentRun, call: dict[str, Any]) -> None:
        """A tool call begins."""

    async def tool_ended(self, run: AgentRun, call: dict[str, Any], result: Any) -> None:
        """A tool call ended; `result` is what the model sees."""

    async def subagent_ended(self, run: AgentRun, result: SubagentResult | None) -> None:
        """The subagent is done; without a result it was cancelled."""


class ObserverMiddleware(AgentMiddleware):
    """Report the calls of one agent run. It goes first, so that it sees refused calls too."""

    def __init__(self, observer: Observer, run: AgentRun | None = None, **fields: Any) -> None:
        super().__init__()
        self.observer = observer
        self._run = run
        self._fields = fields

    def _current(self) -> AgentRun:
        """The orchestrator's graph serves a session that is only known while it runs."""
        from agent_harness.runtime.context import current_thread_id

        return self._run or AgentRun(session_id=current_thread_id() or "", **self._fields)

    async def compacted(self, before: int, after: int) -> None:
        await self.observer.compacted(self._current(), before, after)

    async def awrap_model_call(self, request, handler):
        response = await handler(request)
        messages = [response] if isinstance(response, AIMessage) else response.result
        for message in messages:
            if isinstance(message, AIMessage):
                await self.observer.model_replied(self._current(), message)
        return response

    async def awrap_tool_call(self, request, handler):
        run = self._current()
        await self.observer.tool_started(run, request.tool_call)
        result = await handler(request)
        await self.observer.tool_ended(run, request.tool_call, result)
        return result
