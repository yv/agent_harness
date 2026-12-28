"""Test doubles: a chat model that replays scripted replies, and a recording ACP client."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from acp.schema import AllowedOutcome, RequestPermissionResponse
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from agent_harness.runtime.sandbox import Limits

FIXTURE_REPO = Path(__file__).parent / "fixtures" / "repo_py"


def call(name: str, /, call_id: str = "c1", **args: Any) -> AIMessage:
    """An assistant message that makes one tool call."""
    return AIMessage(content="", tool_calls=[{"name": name, "id": call_id, "args": args}])


class ScriptedModel(BaseChatModel):
    """Returns `replies` in order and records what it was asked."""

    replies: list[AIMessage]
    seen: list[list[Any]] = Field(default_factory=list)
    offered: list[list[str]] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        self.offered.append(sorted(getattr(t, "name", None) or t["name"] for t in tools))
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.seen.append(messages)
        if not self.replies:
            raise AssertionError("ScriptedModel ran out of replies")
        return ChatResult(generations=[ChatGeneration(message=self.replies.pop(0))])


class OpenSandbox:
    """Stands in for a sandbox where one may not be available: it limits nothing."""

    name = "open"
    routes = False
    own_loopback = False
    unsandboxed = ()

    def __init__(self, workspace: Path) -> None:
        self.limits = Limits(workspace=str(workspace.resolve()), tmp="/nonexistent")

    def wrap(self, command: str, readable: frozenset[str] = frozenset(), **lifted: bool) -> str:
        return command


class FakeClient:
    """Records what the server sends. `answers` are the option ids it gives to permission
    requests, in order; a request without an answer left fails the test."""

    def __init__(self, answers: list[str] | None = None) -> None:
        self.updates: list[tuple[str, Any]] = []
        self.answers = list(answers or [])
        self.requests: list[Any] = []
        self.options: list[dict[str, str]] = []

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        self.requests.append(tool_call)
        self.options.append({o.option_id: o.name for o in options})
        if not self.answers:
            raise AssertionError(f"unexpected permission request: {tool_call.title}")
        return RequestPermissionResponse(outcome=AllowedOutcome(optionId=self.answers.pop(0)))

    def asked_about(self, calls: list[str]) -> bool:
        """Whether the requests were about these calls. Their titles may start with a reason."""
        titles = [r.title for r in self.requests]
        return len(titles) == len(calls) and all(map(str.endswith, titles, calls))

    async def session_update(self, session_id, update, **kwargs):
        self.updates.append((session_id, update))

    def text(self) -> str:
        out = []
        for _, update in self.updates:
            content = getattr(update, "content", None)
            out.append(getattr(content, "text", "") or "")
        return "".join(out)
