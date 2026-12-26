"""Guard rails that apply to every agent: budget, loop guard, tool-result truncation.

One `RunTracker` holds the counters of one agent run. `GuardMiddleware` updates it around
each model and tool call and steps in when a limit is reached.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from agent_harness.bundle import Budget, Compaction, Price, render
from agent_harness.contracts import Usage
from agent_harness.models import usage_from_message

# Tools that change the workspace. A different call to one of them means the state moved
# on, so earlier calls may legitimately be repeated afterwards.
MUTATING_TOOLS = frozenset({"write_file", "edit_file", "delete", "execute"})

Span = tuple[str, int, int]


@dataclass
class RunTracker:
    """Counters and observations of one agent run."""

    usage: Usage = field(default_factory=Usage)
    recent_calls: list[str] = field(default_factory=list)
    loop_warned: bool = False
    stop_reason: str | None = None
    final_requested: bool = False
    # Model calls made when the agent was last told to review its plan.
    checked_in: int = 0
    repairs: int = 0
    submission: Any = None
    # Line spans tool output has shown, per file, and the spans read in full.
    seen: dict[str, list[tuple[int, int]]] = field(default_factory=dict)
    reads: list[Span] = field(default_factory=list)
    # The size of the last request with its reply, and where and how the agent was told that
    # the end is near.
    context: int = 0
    reminder: tuple[int, str] | None = None

    def reset(self) -> None:
        self.__init__()

    def note_spans(self, spans: list[Span], *, read: bool = False) -> None:
        for path, start, end in spans:
            self.seen.setdefault(path, []).append((start, end))
        if read:
            self.reads.extend(spans)

    def saw(self, path: str, start: int, end: int) -> bool:
        return any(s <= end and start <= e for s, e in self.seen.get(path, ()))

    def over_budget(self, budget: Budget) -> str | None:
        if self.usage.llm_calls >= budget.max_steps:
            return f"step limit of {budget.max_steps} reached"
        if budget.max_tokens is not None and self.usage.uncached_tokens >= budget.max_tokens:
            return f"token limit of {budget.max_tokens} reached"
        if budget.max_cost_usd is not None and self.usage.cost_usd >= budget.max_cost_usd:
            return f"cost limit of ${budget.max_cost_usd:.2f} reached"
        return None


def _tool_name(tool: Any) -> str | None:
    if isinstance(tool, dict):
        return tool.get("name") or tool.get("function", {}).get("name")
    return getattr(tool, "name", None)


class GuardMiddleware(AgentMiddleware):
    """Budget, loop guard, truncation and contract repair for one agent.

    Args:
        tracker: Counters for the run. Reset at the start of each run when `per_turn`.
        budget: Limits. When one is reached the agent gets one last model call restricted
            to `final_tool` (if it has one); otherwise the run ends with a short notice.
        repeat_limit: An identical tool call is refused the Nth time it is made in a row
            without a workspace change in between. A second refusal ends the run.
        max_result_chars: Longer tool results are cut before the model sees them.
        price: For cost accounting when the provider reports none.
        final_tool: Name of the tool that submits the result of a subagent.
        hidden_tools: Tools never offered to the model and refused if called.
        emit: Receives guard events (`budget`, `loop_guard`, `contract_repair`).
        compaction: For an agent with the strategy `report`: it is reminded before its step
            limit and before `compact_at`, and stopped at `compact_at` as by the budget.
        reminder: The text of that reminder.
        stop_hint: Added to the notice that ends a run without `final_tool`.
        per_turn: Reset the tracker when a run starts (for an agent that lives across turns).
        mutating_tools: Tools that change something, besides `MUTATING_TOOLS`.
    """

    def __init__(
        self,
        tracker: RunTracker,
        *,
        budget: Budget,
        repeat_limit: int,
        max_result_chars: int,
        price: Price | None = None,
        final_tool: str | None = None,
        hidden_tools: frozenset[str] = frozenset(),
        emit: Callable[..., None] | None = None,
        per_turn: bool = False,
        max_repairs: int = 1,
        mutating_tools: frozenset[str] = frozenset(),
        compaction: Compaction | None = None,
        reminder: str = "",
        stop_hint: str = "",
    ) -> None:
        super().__init__()
        self.tracker = tracker
        self.budget = budget
        self.repeat_limit = repeat_limit
        self.max_result_chars = max_result_chars
        self.price = price
        self.final_tool = final_tool
        self.hidden_tools = hidden_tools
        self._emit = emit or (lambda *args, **kwargs: None)
        self.per_turn = per_turn
        self.max_repairs = max_repairs
        self.mutating_tools = MUTATING_TOOLS | mutating_tools
        reports = compaction is not None and compaction.strategy == "report"
        self.compaction = compaction if reports else None
        self.reminder = reminder
        self.stop_hint = stop_hint

    # Run start -------------------------------------------------------------------------

    def before_agent(self, state, runtime):
        if self.per_turn:
            self.tracker.reset()

    async def abefore_agent(self, state, runtime):
        self.before_agent(state, runtime)

    # Model calls -----------------------------------------------------------------------

    def _before_model(self, request):
        tracker = self.tracker
        if tracker.submission is not None:
            # A valid result was submitted: end the loop without another model call. (A
            # `return_direct` tool would also end it after a submission that failed
            # validation, which must get its repair attempt.)
            return AIMessage(content="")
        if tracker.stop_reason is None:
            reason = tracker.over_budget(self.budget) or self._context_full()
            if reason:
                tracker.stop_reason = f"budget: {reason}"
                self._emit("budget", reason=reason, usage=tracker.usage)
        if self.hidden_tools:
            request = request.override(
                tools=[t for t in request.tools if _tool_name(t) not in self.hidden_tools]
            )
        request = self._with_reminder(request)
        if tracker.stop_reason is None:
            return request
        if self.final_tool and not tracker.final_requested:
            tracker.final_requested = True
            note = (
                f"You must stop now ({tracker.stop_reason}). Call `{self.final_tool}` "
                "immediately with what you have found so far. No other tool is available."
            )
            return request.override(
                tools=[t for t in request.tools if _tool_name(t) == self.final_tool],
                messages=[*request.messages, HumanMessage(content=note)],
            )
        # No tool calls in the reply ends the agent loop.
        if self.final_tool:
            return AIMessage(content="")
        notice = f"Stopped before finishing: {tracker.stop_reason}."
        return AIMessage(content=f"{notice} {self.stop_hint}".rstrip())

    def _context_full(self) -> str | None:
        if self.compaction is None or self.tracker.context < self.compaction.compact_at:
            return None
        return f"context limit of {self.compaction.compact_at} tokens reached"

    def _with_reminder(self, request):
        """Tell the agent once that the end is near. The note keeps its place in the later
        calls, because moving it would invalidate the cache behind it."""
        settings, tracker = self.compaction, self.tracker
        if settings is None:
            return request
        if tracker.reminder is None and tracker.stop_reason is None:
            steps = self.budget.max_steps - tracker.usage.llm_calls
            if tracker.usage.llm_calls and steps <= settings.remind_steps:
                left = f"You have {steps} steps left" if steps > 1 else "You have one step left"
            elif tracker.context and tracker.context >= (
                settings.compact_at - settings.remind_before
            ):
                left = "Your context is nearly full"
            else:
                return request
            tracker.reminder = (len(request.messages), render(self.reminder, left=left))
            self._emit("report_reminder", reason=left, context=tracker.context)
        if tracker.reminder is None:
            return request
        index, text = tracker.reminder
        messages = [*request.messages[:index], HumanMessage(text), *request.messages[index:]]
        return request.override(messages=messages)

    def _after_model(self, response) -> None:
        for message in getattr(response, "result", None) or []:
            if isinstance(message, AIMessage):
                usage = usage_from_message(message, self.price)
                self.tracker.usage.add(usage)
                self.tracker.context = usage.tokens
                break

    def wrap_model_call(self, request, handler):
        prepared = self._before_model(request)
        if isinstance(prepared, AIMessage):
            return prepared
        response = handler(prepared)
        self._after_model(response)
        return response

    async def awrap_model_call(self, request, handler):
        prepared = self._before_model(request)
        if isinstance(prepared, AIMessage):
            return prepared
        response = await handler(prepared)
        self._after_model(response)
        return response

    # Tool calls ------------------------------------------------------------------------

    def _refuse(self, request, text: str) -> ToolMessage:
        call = request.tool_call
        return ToolMessage(content=text, tool_call_id=call["id"], name=call["name"], status="error")

    def _before_tool(self, request) -> ToolMessage | None:
        tracker = self.tracker
        call = request.tool_call
        name = call["name"]
        if name in self.hidden_tools:
            return self._refuse(request, f"The tool `{name}` is not available.")
        if name == self.final_tool:
            return None
        if tracker.stop_reason is not None:
            return self._refuse(request, f"Not run: the agent is stopping ({tracker.stop_reason}).")

        key = name + " " + json.dumps(call.get("args"), sort_keys=True, default=str)
        recent = tracker.recent_calls
        if name in self.mutating_tools and recent and recent[-1] != key:
            recent.clear()
        repeated = recent.count(key) >= self.repeat_limit - 1
        last = recent[-4:]
        alternating = len(last) == 4 and last[0] == last[2] == key and last[1] == last[3] != key
        recent.append(key)
        del recent[:-12]
        if not (repeated or alternating):
            tracker.usage.tool_calls += 1
            return None

        pattern = "the same call again" if repeated else "the same two calls in alternation"
        if tracker.loop_warned:
            tracker.stop_reason = f"loop guard: {pattern} after a warning"
            self._emit("loop_guard", action="stop", tool=name, args=call.get("args"))
            return self._refuse(request, "Not run: repeated calls after a warning. Stopping.")
        tracker.loop_warned = True
        self._emit("loop_guard", action="warn", tool=name, args=call.get("args"))
        return self._refuse(
            request,
            f"Not run: you are making {pattern} and the result will not change. "
            "Use what you already have, try a different approach, or finish. "
            "Repeating once more ends the run.",
        )

    def _after_tool(self, request, result):
        tracker = self.tracker
        if request.tool_call["name"] == self.final_tool and tracker.submission is None:
            tracker.repairs += 1
            error = getattr(result, "content", None)
            self._emit("contract_repair", attempt=tracker.repairs, error=error)
            if tracker.repairs > self.max_repairs:
                tracker.stop_reason = "contract: the final result failed validation twice"
                # It has had its chance to submit; do not ask again.
                tracker.final_requested = True
            return result
        content = getattr(result, "content", None)
        if isinstance(content, str) and len(content) > self.max_result_chars:
            cut = len(content) - self.max_result_chars
            result = result.model_copy(
                update={
                    "content": content[: self.max_result_chars]
                    + f"\n... [{cut} more characters cut. Narrow the request to see the rest.]"
                }
            )
        return result

    def wrap_tool_call(self, request, handler):
        refused = self._before_tool(request)
        if refused is not None:
            return refused
        return self._after_tool(request, handler(request))

    async def awrap_tool_call(self, request, handler):
        refused = self._before_tool(request)
        if refused is not None:
            return refused
        return self._after_tool(request, await handler(request))


class CheckInMiddleware(AgentMiddleware):
    """Have an agent review its plan every `budget.check_in_every` model calls, and go on.

    The note becomes part of the conversation, so that it keeps its place and the cache behind
    it holds. Apart from `GuardMiddleware`, because the hook is one more graph step per call.
    """

    def __init__(
        self,
        tracker: RunTracker,
        *,
        budget: Budget,
        text: str,
        emit: Callable[..., None] | None = None,
    ) -> None:
        super().__init__()
        self.tracker = tracker
        self.budget = budget
        self.text = text
        self._emit = emit or (lambda *args, **kwargs: None)

    def before_model(self, state, runtime):
        tracker, every = self.tracker, self.budget.check_in_every
        steps = tracker.usage.llm_calls
        if not every or steps - tracker.checked_in < every:
            return None
        if tracker.stop_reason or tracker.over_budget(self.budget):
            return None
        tracker.checked_in = steps
        self._emit("check_in", steps=steps, usage=tracker.usage)
        # With this source the ACP server does not show it, neither live nor on a reload.
        source = {"lc_source": "local_context"}
        note = HumanMessage(render(self.text, steps=str(steps)), additional_kwargs=source)
        return {"messages": [note]}

    async def abefore_model(self, state, runtime):
        return self.before_model(state, runtime)
