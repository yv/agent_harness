"""Drive the ACP server in-process with scripted models: no network, no API keys."""

import json
from pathlib import Path
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

from agent_harness.acp_server import HarnessServer
from agent_harness.bundle import load_bundle
from agent_harness.trace import TraceRecorder

ROOT = Path(__file__).parent / "fixtures" / "repo_py"


class ScriptedModel(BaseChatModel):
    replies: list[AIMessage]
    seen: list[list[Any]] = Field(default_factory=list)
    tool_names: list[str] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def bind_tools(self, tools, **kwargs):
        self.tool_names[:] = sorted(getattr(t, "name", None) or t["name"] for t in tools)
        return self

    def _generate(self, messages, stop=None, run_manager=None, **kwargs) -> ChatResult:
        self.seen.append(messages)
        return ChatResult(generations=[ChatGeneration(message=self.replies.pop(0))])


class FakeClient:
    def __init__(self):
        self.updates = []

    async def session_update(self, session_id, update, **kwargs):
        self.updates.append((session_id, update))


def _text(update) -> str:
    content = getattr(update, "content", None)
    return getattr(content, "text", "") or ""


async def _session(server):
    client = FakeClient()
    server.on_connect(client)
    await server.initialize(protocol_version=1)
    session = await server.new_session(cwd=str(ROOT))
    return client, session.session_id


async def test_prompt_delegates_to_explorer_and_records_trace(tmp_path):
    from acp.schema import TextContentBlock

    orchestrator = ScriptedModel(
        replies=[
            AIMessage(
                content="",
                tool_calls=[
                    {
                        "name": "task",
                        "id": "call_1",
                        "args": {
                            "subagent_type": "explorer",
                            "description": "Where is apply_discount defined?",
                        },
                    }
                ],
            ),
            AIMessage(content="apply_discount is defined at pkg/pricing.py:4."),
        ]
    )
    explorer = ScriptedModel(
        replies=[
            AIMessage(
                content="",
                tool_calls=[
                    {"name": "find_symbol", "id": "call_2", "args": {"name": "apply_discount"}}
                ],
            ),
            AIMessage(
                content="ANSWER\nDefined in pkg/pricing.py.\n\nEVIDENCE\n- pkg/pricing.py:4-8 — definition"
            ),
        ]
    )
    bundle = load_bundle()
    recorder = TraceRecorder(tmp_path / "trace", {"bundle_hash": bundle.hash})
    server = HarnessServer(
        bundle, recorder=recorder, models={"orchestrator": orchestrator, "explorer": explorer}
    )
    client, session_id = await _session(server)

    response = await server.prompt(
        [TextContentBlock(type="text", text="Where is apply_discount defined?")], session_id
    )

    assert response.stop_reason == "end_turn"
    assert not orchestrator.replies and not explorer.replies
    # The explorer got only the delegated question, under its own system prompt.
    explorer_input = explorer.seen[0]
    assert "code exploration specialist" in explorer_input[0].text
    assert [m.type for m in explorer_input[1:]] == ["human"]
    # The explorer is read-only; the orchestrator can edit, run commands and delegate.
    assert {"find_symbol", "outline", "search_pattern", "search_text", "read_span"} <= set(
        explorer.tool_names
    )
    assert not {"write_file", "edit_file", "execute", "delete", "task"} & set(explorer.tool_names)
    assert {"edit_file", "execute", "task"} <= set(orchestrator.tool_names)
    # The orchestrator received the explorer's report as the task result.
    assert "pkg/pricing.py:4-8" in orchestrator.seen[1][-1].text
    # The client saw the final answer.
    assert "pkg/pricing.py:4" in "".join(_text(u) for _, u in client.updates)

    events = [
        json.loads(line) for line in (tmp_path / "trace" / "events.jsonl").read_text().splitlines()
    ]
    tools = [e["tool"] for e in events if e["type"] == "tool_start"]
    assert tools == ["task", "find_symbol"]
    find_symbol_end = next(e for e in events if e["type"] == "tool_end")
    assert "pkg/pricing.py:4-8" in json.dumps(find_symbol_end["output"])
    assert sum(e["type"] == "llm_end" for e in events) == 4
    assert all(e["thread_id"] == session_id for e in events if e["type"] == "llm_start")


async def test_missing_api_key_is_reported_in_the_conversation(monkeypatch):
    from acp.schema import TextContentBlock

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    server = HarnessServer(load_bundle())
    client, session_id = await _session(server)
    response = await server.prompt([TextContentBlock(type="text", text="hi")], session_id)
    assert response.stop_reason == "end_turn"
    assert "OPENROUTER_API_KEY not set" in "".join(_text(u) for _, u in client.updates)


async def test_session_can_be_reopened_after_restart(tmp_path):
    from acp.schema import TextContentBlock
    from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

    bundle = load_bundle()
    database = str(tmp_path / "sessions.db")

    async with AsyncSqliteSaver.from_conn_string(database) as saver:
        model = ScriptedModel(replies=[AIMessage(content="The discount bug is in pricing.py.")])
        server = HarnessServer(
            bundle, checkpointer=saver, models={"orchestrator": model, "explorer": model}
        )
        client, session_id = await _session(server)
        init = await server.initialize(protocol_version=1)
        assert init.agent_capabilities.load_session is True
        await server.prompt([TextContentBlock(type="text", text="Find the bug")], session_id)

    # A new process: fresh server, same database file.
    async with AsyncSqliteSaver.from_conn_string(database) as saver:
        model = ScriptedModel(replies=[])
        server = HarnessServer(
            bundle, checkpointer=saver, models={"orchestrator": model, "explorer": model}
        )
        client = FakeClient()
        server.on_connect(client)
        await server.initialize(protocol_version=1)
        await server.load_session(cwd=str(ROOT), session_id=session_id)

    replayed = "".join(_text(u) for _, u in client.updates)
    assert "Find the bug" in replayed
    assert "The discount bug is in pricing.py." in replayed
