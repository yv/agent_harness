"""Changing the session's mode while a turn runs."""

from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from acp.schema import TextContentBlock
from fakes import FakeClient, ScriptedModel, call
from langchain_core.messages import AIMessage
from pydantic import Field

from agent_harness.acp.server import HarnessServer
from agent_harness.bundle import load_bundle
from agent_harness.trace import TraceRecorder
from agent_harness.trace.show import read_events


class SwitchingModel(ScriptedModel):
    """Runs the hook of an answer, by its number, while the model works on that answer."""

    hooks: dict[int, Callable[[], Awaitable[Any]]] = Field(default_factory=dict)

    async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
        if hook := self.hooks.get(len(self.seen)):
            await hook()
        return self._generate(messages, stop, run_manager, **kwargs)


class SwitchingClient(FakeClient):
    """Runs `on_request` while its first permission request is open."""

    on_request: Callable[[], Awaitable[Any]] | None = None

    async def request_permission(self, session_id, tool_call, options, **kwargs):
        if self.on_request is not None:
            hook, self.on_request = self.on_request, None
            await hook()
        return await super().request_permission(session_id, tool_call, options, **kwargs)


def both(*messages: AIMessage) -> AIMessage:
    return AIMessage("", tool_calls=[c for m in messages for c in m.tool_calls])


def mkdir(name: str, call_id: str = "c1") -> AIMessage:
    return call("execute", call_id=call_id, command=f"mkdir {name}")


async def session(tmp_path, replies, *, start, to, during=None, on_request=False, answers=()):
    """A turn that starts in one mode and is switched to another during an answer of the
    model (by its number) or while the first request is open."""
    workspace = tmp_path / "ws"
    workspace.mkdir()
    model = SwitchingModel(replies=[*replies, AIMessage("done")])
    server = HarnessServer(
        load_bundle(),
        recorder=(recorder := TraceRecorder(tmp_path / "sessions")),
        models={"orchestrator": model, "explorer": ScriptedModel(replies=[])},
        handoff_dir=tmp_path / "handoffs",
    )
    client = SwitchingClient(answers=list(answers))
    server.on_connect(client)
    await server.initialize(protocol_version=1)
    session_id = (await server.new_session(cwd=str(workspace))).session_id
    await server.set_session_mode(mode_id=start, session_id=session_id)

    async def switch():
        await server.set_config_option(config_id="mode", session_id=session_id, value=to)

    if during is not None:
        model.hooks = {during: switch}
    if on_request:
        client.on_request = switch
    await server.prompt([TextContentBlock(type="text", text="go")], session_id)
    recorder.close()
    events = read_events(tmp_path / "sessions" / session_id)
    decided = [e["decided_by"] for e in events if e["type"] == "permission"]
    return client, workspace, decided


def reason(request) -> str:
    return request.content[0].content.text


@pytest.mark.parametrize("during", [0, 1])
async def test_a_looser_mode_applies_to_the_running_turn(tmp_path, during):
    edit = call("write_file", call_id="c2", file_path=str(tmp_path / "ws" / "f"), content="x")
    client, workspace, _ = await session(
        tmp_path,
        [call("execute", command="ls"), both(mkdir("a"), edit)],
        start="ask",
        to="accept_edits",
        during=during,
    )
    assert client.requests == []
    assert (workspace / "a").is_dir() and (workspace / "f").exists()


async def test_a_stricter_mode_applies_to_the_running_turn(tmp_path):
    edit = call("write_file", call_id="c3", file_path=str(tmp_path / "ws" / "f"), content="x")
    client, workspace, decided = await session(
        tmp_path,
        [mkdir("a"), both(mkdir("b", "c2"), edit)],
        start="auto",
        to="ask",
        during=1,
        answers=["reject", "reject"],
    )
    assert len(client.requests) == 2 and "`mkdir b` writes" in reason(client.requests[0])
    assert (workspace / "a").is_dir()
    assert not (workspace / "b").exists() and not (workspace / "f").exists()
    assert decided == ["policy", "user", "user"]


async def test_requests_of_one_answer_keep_their_mode_and_their_reason(tmp_path):
    client, workspace, decided = await session(
        tmp_path,
        [both(mkdir("a"), mkdir("b", "c2")), mkdir("c", "c3")],
        start="ask",
        to="accept_edits",
        on_request=True,
        answers=["approve", "approve"],
    )
    # The answer after the switch is not asked about.
    assert [reason(r).splitlines()[0] for r in client.requests] == [
        "`mkdir a` writes to the workspace",
        "`mkdir b` writes to the workspace",
    ]
    assert client.options[1]["approve_always"] == "Always allow `mkdir` in this session"
    assert all((workspace / name).is_dir() for name in "abc")
    assert decided == ["user", "user", "policy"]


async def test_a_call_let_through_does_not_count_as_approved_after_a_switch(tmp_path):
    # `auto` lets `mkdir` through and asks for `rm`. While that is open the mode becomes `ask`.
    client, workspace, decided = await session(
        tmp_path,
        [both(mkdir("a"), call("execute", call_id="c2", command="rm -rf old")), mkdir("b", "c3")],
        start="auto",
        to="ask",
        on_request=True,
        answers=["approve", "reject"],
    )
    assert len(client.requests) == 2
    assert "rm -rf old" in reason(client.requests[0]) and "mkdir b" in reason(client.requests[1])
    assert (workspace / "a").is_dir() and not (workspace / "b").exists()
    assert sorted(decided) == ["policy", "user", "user"]
