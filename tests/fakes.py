"""Test doubles: a chat model that replays scripted replies, and a recording ACP client."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

FIXTURE_REPO = Path(__file__).parent / "fixtures" / "repo_py"


def call(name: str, call_id: str = "c1", **args: Any) -> AIMessage:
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


class FakeClient:
    def __init__(self) -> None:
        self.updates: list[tuple[str, Any]] = []

    async def session_update(self, session_id, update, **kwargs):
        self.updates.append((session_id, update))

    def text(self) -> str:
        out = []
        for _, update in self.updates:
            content = getattr(update, "content", None)
            out.append(getattr(content, "text", "") or "")
        return "".join(out)
