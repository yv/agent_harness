"""Give an agent the web tools, if a key is configured, and account for what they cost."""

from __future__ import annotations

from collections.abc import Callable

from langchain_core.tools import BaseTool

from agent_harness.contracts import Usage
from agent_harness.runtime.context import HarnessContext
from agent_harness.runtime.guard import RunTracker
from agent_harness.tools.web import make_web_tools


def web_tools(
    ctx: HarnessContext, tracker: RunTracker, emit: Callable[..., None]
) -> list[BaseTool]:
    """The web tools for one agent run; none without a key, so that no model hears of them."""
    if not ctx.exa_key:
        return []

    def on_cost(usd: float | None) -> None:
        usage = Usage(cost_usd=usd) if usd is not None else Usage(unpriced_calls=1)
        tracker.usage.add(usage)
        emit("tool_cost", service="exa", usage=usage)

    return make_web_tools(
        ctx.exa_key,
        ctx.bundle.tool_descriptions,
        max_chars=ctx.bundle.tool_result_max_chars,
        on_cost=on_cost,
    )
