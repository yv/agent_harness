"""What an ACP client sees of subagents, todos, usage and cost."""

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

from acp.schema import (
    ClientCapabilities,
    FileEditToolCallContent,
    SessionNotification,
    TextContentBlock,
    ToolCallLocation,
    ToolCallStart,
)
from fakes import FIXTURE_REPO, FakeClient, ScriptedModel, call
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.outputs import ChatGenerationChunk
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from agent_harness.acp.server import HarnessServer
from agent_harness.bundle import load_bundle
from agent_harness.permissions.scope import Scope
from agent_harness.trace import TraceRecorder
from agent_harness.trace.show import read_events, total_usage

REPORT = {
    "answer": "It is in pkg/pricing.py.",
    "locations": [{"path": "pkg/pricing.py", "start_line": 4, "end_line": 8, "why": "definition"}],
}

SIZE = {"max_input_tokens": 1_000_000}


class SizedModel(ScriptedModel):
    """A scripted model whose context window is known, like those of the real providers."""

    profile: Any = SIZE

    def _stream(self, *args, **kwargs):
        # Like a provider: tool calls arrive as chunks, from which the server shows them.
        message = self._generate(*args, **kwargs).generations[0].message
        chunks = [
            {"name": c["name"], "args": json.dumps(c["args"]), "id": c["id"], "index": index}
            for index, c in enumerate(message.tool_calls)
        ]
        yield ChatGenerationChunk(
            message=AIMessageChunk(
                content=message.content,
                tool_call_chunks=chunks,
                usage_metadata=message.usage_metadata,
                response_metadata=message.response_metadata,
            )
        )


def billed(message: AIMessage, tokens: int, cost: float) -> AIMessage:
    message.usage_metadata = {
        "input_tokens": tokens,
        "output_tokens": 10,
        "total_tokens": tokens + 10,
    }
    message.response_metadata = {"cost": cost}
    return message


def text(value: str) -> list:
    return [TextContentBlock(type="text", text=value)]


def models():
    question = "Where is apply_discount defined?"
    orchestrator = SizedModel(
        replies=[
            billed(call("explorer", "o1", question=question), 100, 0.01),
            billed(AIMessage(content="In pkg/pricing.py."), 200, 0.02),
        ]
    )
    explorer = SizedModel(
        replies=[
            billed(call("read_span", "e1", path="pkg/pricing.py", start=4, end=8), 50, 0.001),
            billed(call("submit_report", "e2", **REPORT), 60, 0.002),
        ]
    )
    return {"orchestrator": orchestrator, "explorer": explorer}


async def start(tmp_path, scripted, *, subagents: bool, **options):
    server = HarnessServer(
        load_bundle(),
        recorder=TraceRecorder(tmp_path / "sessions"),
        models=scripted,
        handoff_dir=tmp_path / "handoffs",
        **options,
    )
    client = FakeClient()
    server.on_connect(client)
    capabilities = ClientCapabilities.model_validate({"subagents": {}} if subagents else {})
    await server.initialize(protocol_version=1, client_capabilities=capabilities)
    session = await server.new_session(cwd=str(FIXTURE_REPO))
    return server, client, session.session_id


def sent(client) -> list[tuple[str, dict]]:
    """The updates as they go over the wire, checked against the protocol's schema."""
    out = []
    for session_id, update in client.updates:
        wire = SessionNotification(session_id=session_id, update=update).model_dump(
            mode="json", by_alias=True, exclude_none=True
        )
        SessionNotification.model_validate(wire)
        out.append((session_id, wire["update"]))
    return out


def costs(updates, session_id):
    return [
        (u["used"], u["size"], u["cost"]["amount"])
        for s, u in updates
        if s == session_id and u["sessionUpdate"] == "usage_update"
    ]


async def test_client_without_child_sessions_sees_the_steps_in_the_tool_call(tmp_path):
    server, client, session_id = await start(tmp_path, models(), subagents=False)
    await server.prompt(text("Where is it?"), session_id)
    updates = sent(client)

    assert {s for s, _ in updates} == {session_id}
    starts = [u for _, u in updates if u["sessionUpdate"] == "tool_call"]
    # The explorer's own calls are not mixed with those of the orchestrator.
    assert [(u["toolCallId"], u["title"]) for u in starts] == [
        ("o1", "explorer `Where is apply_discount defined?`")
    ]
    progress = [u for _, u in updates if u["sessionUpdate"] == "tool_call_update"]
    assert {u["toolCallId"] for u in progress} == {"o1"}
    assert [u["status"] for u in progress] == ["in_progress", "in_progress", "completed"]
    assert progress[1]["content"][0]["content"]["text"] == "- Read `pkg/pricing.py:4-8`"
    result, footer = (c["content"]["text"] for c in progress[-1]["content"])
    assert "[explorer] status: ok" in result
    assert footer.startswith("explorer: ok, 2 model calls, 1 tool calls")
    assert footer.endswith("$0.0030")
    # The orchestrator's context, and the cost of the session with what it delegated.
    assert costs(updates, session_id) == [
        (110, 1_000_000, 0.01),
        (110, 1_000_000, 0.011),
        (110, 1_000_000, 0.013),
        (210, 1_000_000, 0.033),
        (210, 1_000_000, 0.033),
    ]


async def test_client_with_child_sessions_gets_one_per_subagent(tmp_path):
    server, client, session_id = await start(tmp_path, models(), subagents=True)
    await server.prompt(text("Where is it?"), session_id)
    updates = sent(client)

    children = [u for s, u in updates if u["sessionUpdate"] == "subagent_update"]
    child = children[0]["sessionId"]
    assert children[0]["title"] == "explorer: Where is apply_discount defined?"
    assert [u["state"]["state"] for u in children] == ["running", "idle"]
    assert children[-1]["state"]["stopReason"] == "end_turn"
    # The child is announced before anything is sent on it or links to it.
    announced = next(i for i, (_, u) in enumerate(updates) if u is children[0])
    assert all(child not in json.dumps(u) and s != child for s, u in updates[:announced])

    own = [u for s, u in updates if s == child]
    assert own[0]["sessionUpdate"] == "session_message"
    assert own[0]["senderSessionId"] == session_id
    assert "Question: Where is apply_discount defined?" in own[0]["content"][0]["text"]
    calls = [u for u in own if u["sessionUpdate"].startswith("tool_call")]
    assert [(u["toolCallId"], u["status"]) for u in calls] == [
        ("e1", "in_progress"),
        ("e1", "completed"),
    ]
    assert costs(updates, child) == [(60, 1_000_000, 0.001), (70, 1_000_000, 0.003)]
    assert own[-1]["content"]["text"] == REPORT["answer"]

    # The parent's call links to the child, also after its result has arrived.
    progress = [
        u for s, u in updates if s == session_id and u["sessionUpdate"] == "tool_call_update"
    ]
    link = {"type": "session", "sessionId": child}
    assert progress[0]["content"] == [link]
    assert progress[-1]["status"] == "completed" and link in progress[-1]["content"]


async def test_messages_of_a_child_session_are_logged_with_its_parent(tmp_path):
    recorder = TraceRecorder(tmp_path)
    recorder.open_session("parent")
    recorder.adopt("child", "parent")

    message = {"method": "session/update", "params": {"sessionId": "child"}}
    recorder.acp_observer(SimpleNamespace(direction="outgoing", message=message))
    assert "child" in (tmp_path / "parent" / "acp.jsonl").read_text()
    assert not (tmp_path / "child").exists()


async def test_todo_list_is_offered_and_shown_as_the_plan(tmp_path):
    todos = [
        {"content": "Read the code", "status": "completed"},
        {"content": "Fix it", "status": "in_progress"},
    ]
    orchestrator = ScriptedModel(
        replies=[call("write_todos", "t1", todos=todos), AIMessage(content="Working on it.")]
    )
    server, client, session_id = await start(
        tmp_path, {"orchestrator": orchestrator, "explorer": orchestrator}, subagents=False
    )
    await server.prompt(text("Fix the bug"), session_id)
    assert "write_todos" in orchestrator.offered[-1]
    plans = [u for _, u in sent(client) if u["sessionUpdate"] == "plan"]
    assert [(e["content"], e["status"]) for e in plans[-1]["entries"]] == [
        ("Read the code", "completed"),
        ("Fix it", "in_progress"),
    ]


async def test_cost_goes_on_after_a_restart(tmp_path):
    database = str(tmp_path / "sessions.db")
    async with AsyncSqliteSaver.from_conn_string(database) as saver:
        server, _, session_id = await start(tmp_path, models(), subagents=False, checkpointer=saver)
        await server.prompt(text("Where is it?"), session_id)
    async with AsyncSqliteSaver.from_conn_string(database) as saver:
        again = SizedModel(replies=[billed(AIMessage(content="Yes."), 300, 0.1)])
        server, client, _ = await start(
            tmp_path,
            {"orchestrator": again, "explorer": again},
            subagents=False,
            checkpointer=saver,
        )
        await server.load_session(cwd=str(FIXTURE_REPO), session_id=session_id)
        assert costs(sent(client), session_id) == [(210, 1_000_000, 0.033)]
        await server.prompt(text("Sure?"), session_id)
        assert costs(sent(client), session_id)[-1] == (310, 1_000_000, 0.133)
    events = read_events(tmp_path / "sessions" / session_id)
    assert round(total_usage(events).cost_usd, 6) == 0.133


class StuckModel(SizedModel):
    """A model that never answers."""

    async def _astream(self, *args, **kwargs):
        self.seen.append([])
        await asyncio.Event().wait()
        yield


async def test_cancel_stops_a_subagent_at_once_and_the_session_goes_on(tmp_path):
    scripted = models() | {"explorer": StuckModel(replies=[])}
    server, client, session_id = await start(tmp_path, scripted, subagents=True)
    turn = asyncio.create_task(server.prompt(text("Where is it?"), session_id))
    async with asyncio.timeout(10):
        while not scripted["explorer"].seen:
            await asyncio.sleep(0.01)
        await server.cancel(session_id)
        response = await turn
    assert response.stop_reason == "cancelled"
    children = [u for _, u in sent(client) if u["sessionUpdate"] == "subagent_update"]
    assert children[-1]["state"] == {"state": "idle", "stopReason": "cancelled"}
    response = await server.prompt(text("Never mind, just answer"), session_id)
    assert response.stop_reason == "end_turn"
    assert "In pkg/pricing.py." in client.text()


async def test_the_client_gets_files_of_a_container_by_their_path_here(tmp_path):
    server, client, session = await start(tmp_path, models(), subagents=False)
    workspace = replace(server._workspace(str(FIXTURE_REPO)), scope=Scope(environment="container"))
    server._session_workspaces[session] = workspace
    path = "/workspace/pkg/pricing.py"
    diff = FileEditToolCallContent(type="diff", path=path, new_text="a", old_text="b")
    args = {"path": path, "content": diff}
    update = ToolCallStart(
        session_update="tool_call",
        tool_call_id="1",
        title="Edit",
        content=[diff],
        locations=[ToolCallLocation(path=path)],
        raw_input=args,
    )
    client.updates.clear()
    await server._conn.session_update(session_id=session, update=update)
    ((_, wire),) = sent(client)
    here = str(FIXTURE_REPO / "pkg/pricing.py")
    assert wire["content"][0]["path"] == wire["locations"][0]["path"] == here
    assert wire["rawInput"]["path"] == wire["rawInput"]["content"]["path"] == here
    assert args["path"] == path
