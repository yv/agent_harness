"""Drive the ACP server in-process with scripted models: no network, no API keys."""

import dataclasses
import json

import yaml
from acp.schema import TextContentBlock
from fakes import FIXTURE_REPO, FakeClient, ScriptedModel, call
from langchain_core.messages import AIMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from agent_harness.acp.server import HarnessServer
from agent_harness.bundle import Budget, load_bundle
from agent_harness.trace import TraceRecorder


def text(value: str) -> list:
    return [TextContentBlock(type="text", text=value)]


async def connect(server):
    client = FakeClient()
    server.on_connect(client)
    await server.initialize(protocol_version=1)
    session = await server.new_session(cwd=str(FIXTURE_REPO))
    return client, session.session_id


def events_of(directory):
    return [json.loads(line) for line in (directory / "events.jsonl").read_text().splitlines()]


async def test_prompt_delegates_through_typed_tool_and_records_trace(tmp_path):
    orchestrator = ScriptedModel(
        replies=[
            call(
                "explorer",
                question="Where is apply_discount defined and what does it do?",
                kind="locate",
                symbols=["apply_discount"],
            ),
            AIMessage(content="apply_discount is defined at pkg/pricing.py:4."),
        ]
    )
    explorer = ScriptedModel(
        replies=[
            call("read_span", path="pkg/pricing.py", start=4, end=8),
            call(
                "submit_report",
                answer="It is defined in pkg/pricing.py and applies a rate from DISCOUNTS.",
                locations=[
                    {
                        "path": "pkg/pricing.py",
                        "start_line": 4,
                        "end_line": 8,
                        "role": "definition",
                        "why": "the definition",
                    }
                ],
            ),
        ]
    )
    bundle = load_bundle()
    recorder = TraceRecorder(tmp_path / "sessions", base_meta={"bundle_hash": bundle.hash})
    server = HarnessServer(
        bundle,
        recorder=recorder,
        models={"orchestrator": orchestrator, "explorer": explorer},
        handoff_dir=tmp_path / "handoffs",
    )
    client, session_id = await connect(server)

    response = await server.prompt(text("Where is apply_discount defined?"), session_id)

    assert response.stop_reason == "end_turn"
    assert not orchestrator.replies and not explorer.replies
    # The orchestrator delegates through the typed tool; deepagents' generic one is hidden.
    assert "explorer" in orchestrator.offered[-1] and "task" not in orchestrator.offered[-1]
    assert {"edit_file", "execute"} <= set(orchestrator.offered[-1])
    # The explorer is read-only and saw only its task, with the symbol looked up for it.
    assert not {"write_file", "edit_file", "execute", "task"} & set(explorer.offered[-1])
    task_message = explorer.seen[0]
    assert [m.type for m in task_message] == ["system", "human"]
    assert "## Strategy: symbol_first" in task_message[1].text
    assert "pkg/pricing.py:4-8  [def] def apply_discount" in task_message[1].text
    # The orchestrator got the compact handoff, and can read the full one.
    handoff = orchestrator.seen[1][-1].text
    assert "[explorer] status: ok" in handoff
    assert "- pkg/pricing.py:4-8 (apply_discount) — the definition" in handoff
    stored = list((tmp_path / "handoffs").glob("h_*.json"))
    assert len(stored) == 1 and f"/handoffs/{stored[0].name}" in handoff
    assert "pkg/pricing.py:4" in client.text()

    directory = tmp_path / "sessions" / session_id
    meta = json.loads((directory / "meta.json").read_text())
    assert meta["bundle_hash"] == bundle.hash and meta["cwd"] == str(FIXTURE_REPO)
    assert meta["models"] == {
        "explorer": "instance:explorer",
        "orchestrator": "instance:orchestrator",
        "worker": bundle.profile(None).model_for("worker"),
    }
    events = events_of(directory)
    kinds = [e["type"] for e in events]
    assert kinds[0] == "user_message" and kinds[-1] == "turn_end"
    assert kinds.index("handoff_in") < kinds.index("handoff_out")
    by_agent = {
        a: [e["type"] for e in events if e["agent"] == a] for a in ("orchestrator", "explorer")
    }
    assert by_agent["explorer"].count("llm_call") == 2
    assert by_agent["orchestrator"].count("llm_call") == 2
    tools = [(e["agent"], e["tool"]) for e in events if e["type"] == "tool_call"]
    assert tools == [
        ("explorer", "read_span"),
        ("explorer", "submit_report"),
        ("orchestrator", "explorer"),
    ]
    usage = events[-1]["usage"]
    assert usage["orchestrator"]["llm_calls"] == 2
    assert [k for k in usage if k.startswith("explorer/h_")]


async def test_bad_delegation_arguments_come_back_as_a_tool_error(tmp_path):
    orchestrator = ScriptedModel(
        replies=[
            call("explorer", kind="guess"),
            AIMessage(content="I could not delegate."),
        ]
    )
    server = HarnessServer(
        load_bundle(),
        models={"orchestrator": orchestrator, "explorer": ScriptedModel(replies=[])},
        handoff_dir=tmp_path / "handoffs",
    )
    _, session_id = await connect(server)
    await server.prompt(text("hi"), session_id)
    error = orchestrator.seen[1][-1]
    assert error.type == "tool" and "question" in error.text and "kind" in error.text
    assert not list((tmp_path / "handoffs").glob("*.json"))


async def test_orchestrator_cannot_use_the_generic_task_tool(tmp_path):
    orchestrator = ScriptedModel(
        replies=[
            call("task", description="look around", subagent_type="general-purpose"),
            AIMessage(content="ok"),
        ]
    )
    server = HarnessServer(
        load_bundle(), models={"orchestrator": orchestrator, "explorer": ScriptedModel(replies=[])}
    )
    _, session_id = await connect(server)
    await server.prompt(text("hi"), session_id)
    assert "not available" in orchestrator.seen[1][-1].text


async def test_turn_budget_stops_the_orchestrator_and_resets_next_turn(tmp_path):
    bundle = load_bundle()
    bundle = dataclasses.replace(bundle, orchestrator_budget=Budget(max_steps=1))
    orchestrator = ScriptedModel(
        replies=[
            call("ls", path=str(FIXTURE_REPO)),
            call("ls", call_id="c2", path=str(FIXTURE_REPO)),
        ]
    )
    recorder = TraceRecorder(tmp_path / "sessions")
    server = HarnessServer(
        bundle,
        recorder=recorder,
        models={"orchestrator": orchestrator, "explorer": ScriptedModel(replies=[])},
    )
    client, session_id = await connect(server)
    await server.prompt(text("look around"), session_id)
    # One model call was allowed; the second was replaced by a notice, not sent.
    assert len(orchestrator.replies) == 1
    assert (
        "Stopped before finishing: budget: step limit of 1 reached. Send `continue`"
        in client.text()
    )
    events = events_of(tmp_path / "sessions" / session_id)
    assert [e["type"] for e in events].count("budget") == 1
    # The budget is per turn.
    await server.prompt(text("again"), session_id)
    assert not orchestrator.replies


async def test_the_cost_limit_ends_an_interactive_turn():
    budget = Budget(max_steps=9, max_cost_usd=0)
    bundle = dataclasses.replace(load_bundle(), orchestrator_budget=budget)
    model = ScriptedModel(replies=[])
    server = HarnessServer(bundle, models={"orchestrator": model, "explorer": model})
    client, session_id = await connect(server)
    await server.prompt(text("hi"), session_id)
    assert "cost limit of $0.00 reached. Send `continue`" in client.text()


def notes(messages):
    return [i for i, m in enumerate(messages) if "This is a check-in" in m.text]


async def test_check_in_after_some_steps_and_the_turn_goes_on(tmp_path):
    budget = Budget(max_steps=6, check_in_every=2)
    bundle = dataclasses.replace(load_bundle(), orchestrator_budget=budget)
    names = ("a", "b", "c", "d")
    model = ScriptedModel(
        replies=[
            call("ls", path=str(FIXTURE_REPO)),
            *(call("glob", call_id=f"g{n}", pattern=n, path=str(FIXTURE_REPO)) for n in names),
            AIMessage(content="all done"),
            AIMessage(content="hello"),
        ]
    )
    database = str(tmp_path / "sessions.db")
    async with AsyncSqliteSaver.from_conn_string(database) as saver:
        server = HarnessServer(
            bundle,
            checkpointer=saver,
            recorder=TraceRecorder(tmp_path / "sessions"),
            models={"orchestrator": model, "explorer": model},
        )
        client, session_id = await connect(server)
        await server.prompt(text("refactor it"), session_id)
        # Before the third and the fifth call; the first note keeps its place.
        assert [len(notes(m)) for m in model.seen] == [0, 0, 1, 1, 2, 2]
        assert "made 2 model calls" in model.seen[2][-1].text
        assert notes(model.seen[2])[0] == notes(model.seen[5])[0]
        assert "all done" in client.text() and "Stopped before" not in client.text()
        # The count is per turn.
        await server.prompt(text("hi"), session_id)
        assert len(notes(model.seen[-1])) == 2
        events = events_of(tmp_path / "sessions" / session_id)
        assert [e["steps"] for e in events if e["type"] == "check_in"] == [2, 4]

        # The user sees the note neither live nor when the session is loaded again.
        again = FakeClient()
        server.on_connect(again)
        await server.load_session(cwd=str(FIXTURE_REPO), session_id=session_id)
        assert "refactor it" in again.text()
        assert "check-in" not in client.text() + again.text()


async def test_session_can_be_reopened_after_restart(tmp_path):
    bundle = load_bundle()
    database = str(tmp_path / "sessions.db")

    async with AsyncSqliteSaver.from_conn_string(database) as saver:
        model = ScriptedModel(replies=[AIMessage(content="The discount bug is in pricing.py.")])
        server = HarnessServer(
            bundle, checkpointer=saver, models={"orchestrator": model, "explorer": model}
        )
        _, session_id = await connect(server)
        init = await server.initialize(protocol_version=1)
        assert init.agent_capabilities.load_session is True
        await server.prompt(text("Find the bug"), session_id)

    # A new process: fresh server, same database file.
    async with AsyncSqliteSaver.from_conn_string(database) as saver:
        model = ScriptedModel(replies=[])
        server = HarnessServer(
            bundle, checkpointer=saver, models={"orchestrator": model, "explorer": model}
        )
        client = FakeClient()
        server.on_connect(client)
        await server.initialize(protocol_version=1)
        await server.load_session(cwd=str(FIXTURE_REPO), session_id=session_id)

    assert "Find the bug" in client.text()
    assert "The discount bug is in pricing.py." in client.text()


async def test_model_selector_offers_every_set_in_models_yaml(tmp_path):
    model = ScriptedModel(replies=[])
    bundle = load_bundle()
    server = HarnessServer(bundle, models={"orchestrator": model, "explorer": model})
    client = FakeClient()
    server.on_connect(client)
    await server.initialize(protocol_version=1)
    session = await server.new_session(cwd=str(FIXTURE_REPO))
    options = {o["id"]: o for o in (c.model_dump() for c in session.config_options)}
    choices = {o["value"]: o for o in options["model"]["options"]}
    configured = yaml.safe_load((bundle.path / "models.yaml").read_text(encoding="utf-8"))
    sets = ["default"] + [
        key.removeprefix("models_") for key in configured if key.startswith("models_")
    ]
    assert options["model"]["current_value"] == "default"
    assert list(choices) == sets
    assert choices["anthropic"]["name"] == "anthropic: claude-sonnet-5.6 + claude-haiku-5.5"
    assert "explorer: openrouter:anthropic/claude-haiku-5.5" in choices["anthropic"]["description"]
    assert choices["gemini"]["name"] == "gemini: gemini-4-neon + gemini-4-hydrogen"
    assert "explorer: openrouter:google/gemini-4-hydrogen" in choices["gemini"]["description"]


async def test_missing_api_key_is_reported_in_the_conversation(monkeypatch, tmp_path):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    # With stored sessions the agent is assembled when the session is created, before any
    # prompt, so that must work without a key too.
    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "sessions.db")) as saver:
        server = HarnessServer(load_bundle(), checkpointer=saver)
        client, session_id = await connect(server)
        response = await server.prompt(text("hi"), session_id)
    assert response.stop_reason == "end_turn"
    assert "OPENROUTER_API_KEY not set" in client.text()
