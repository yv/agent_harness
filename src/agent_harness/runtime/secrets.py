"""Keep credentials out of what the models see (proposals/content_filters_concept.md)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import AIMessage, ToolMessage

from agent_harness.models import env_file
from agent_harness.permissions import EXECUTE, FILE_WRITE_TOOLS, CredentialSources, Policy
from agent_harness.permissions.secrets import PLACEHOLDER, CredentialFilter, known_values
from agent_harness.tools.web import WEB_TOOLS

# These would put a placeholder where the value was.
_WRITING = frozenset({EXECUTE, *FILE_WRITE_TOOLS})
_NO_PLACEHOLDER = (
    "Not run: `{found}` stands for a value that you cannot see, and it would be written or run as "
    "it is. For a change to the file, choose an `old_string` and a `new_string` without that "
    "value. In code or in a command, use the name of the variable that holds it."
)
_NOTHING_OUT = (
    "Not run: the arguments of `{tool}` hold a credential ({kinds}), and they would leave this "
    "machine. Leave it out."
)


def learn_credentials(
    filter: CredentialFilter, policy: Policy, credentials: CredentialSources
) -> None:
    """Have the filter look for the credentials that this process and the workspace have."""
    files: list[str | Path] = [*credentials.paths, env_file()]
    filter.learn(known_values(os.environ, files, policy.tables.credentials))


class CredentialMiddleware(AgentMiddleware):
    """Replace credentials in tool results and in what is sent to the model.

    It goes behind `GuardMiddleware`, which cuts long results: a private key that is cut has lost
    the line that shows where it ends. What the model wrote itself is left as it is: it has never
    seen a value, and thinking blocks may not be changed.
    """

    def __init__(self, filter: CredentialFilter) -> None:
        super().__init__()
        self.filter = filter

    def _refusal(self, request) -> ToolMessage | None:
        call = request.tool_call
        name, args = call["name"], call.get("args") or {}
        leaves = name in WEB_TOOLS or name.startswith("mcp__")
        text = None
        if name in _WRITING or leaves:
            found = next((m[0] for t in _strings(args) if (m := PLACEHOLDER.search(t))), None)
            if found:
                text = _NO_PLACEHOLDER.format(found=found)
        if text is None and leaves:
            kinds = {kind for part in _strings(args) for kind in self.filter.kinds(part)}
            if kinds:
                text = _NOTHING_OUT.format(tool=name, kinds=", ".join(sorted(kinds)))
        if text is None:
            return None
        return ToolMessage(content=text, tool_call_id=call["id"], name=name, status="error")

    def _cleaned(self, result: Any) -> Any:
        if not isinstance(result, ToolMessage):
            return result
        update = {"content": self.filter.clean_tree(result.content)}
        if result.artifact is not None:
            update["artifact"] = self.filter.clean_tree(result.artifact)
        return result.model_copy(update=update)

    def _request(self, request):
        """The user's messages are clean when they arrive. This is for sessions from before the
        filter, and for text that did not come through a tool, such as project rules."""
        messages = []
        for message in request.messages:
            if not isinstance(message, AIMessage):
                content = self.filter.clean_tree(message.content)
                if content != message.content:
                    message = message.model_copy(update={"content": content})
            messages.append(message)
        system = request.system_message
        if system is not None:
            content = self.filter.clean_tree(system.content)
            if content != system.content:
                system = system.model_copy(update={"content": content})
        return request.override(messages=messages, system_message=system)

    def wrap_model_call(self, request, handler):
        return handler(self._request(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._request(request))

    def wrap_tool_call(self, request, handler):
        return self._refusal(request) or self._cleaned(handler(request))

    async def awrap_tool_call(self, request, handler):
        return self._refusal(request) or self._cleaned(await handler(request))


def _strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        # With its name, by which some credentials are only known.
        named = [f"{k}={v}" for k, v in value.items() if isinstance(v, str)]
        return named + [s for v in value.values() if not isinstance(v, str) for s in _strings(v)]
    if isinstance(value, (list, tuple)):
        return [s for item in value for s in _strings(item)]
    return []
