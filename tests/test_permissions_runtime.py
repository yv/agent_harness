"""The permission policy in a running agent: what is asked, refused and recorded."""

import dataclasses
import json

import pytest
from acp.schema import TextContentBlock
from fakes import FIXTURE_REPO, FakeClient, ScriptedModel, call
from langchain_core.messages import AIMessage
from langchain_core.tools import StructuredTool

from agent_harness.acp.server import HarnessServer
from agent_harness.bundle import load_bundle
from agent_harness.cli import main
from agent_harness.contracts import ExplorerTask
from agent_harness.headless import run_orchestrator
from agent_harness.models import ModelSet
from agent_harness.permissions import default_policy
from agent_harness.runtime import HarnessContext, run_subagent
from agent_harness.runtime.subagent import IMPLS
from agent_harness.trace import TraceRecorder


def text(value: str) -> list:
    return [TextContentBlock(type="text", text=value)]


def events_of(directory, kind="permission"):
    lines = (directory / "events.jsonl").read_text().splitlines()
    return [e for e in map(json.loads, lines) if e["type"] == kind]


async def session(tmp_path, replies, *, answers=(), mode=None, policy=None):
    """An ACP session in an empty workspace, with a scripted orchestrator."""
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    model = ScriptedModel(replies=list(replies))
    recorder = TraceRecorder(tmp_path / "sessions")
    server = HarnessServer(
        load_bundle(),
        recorder=recorder,
        models={"orchestrator": model, "explorer": ScriptedModel(replies=[])},
        handoff_dir=tmp_path / "handoffs",
        policy=policy,
    )
    client = FakeClient(answers=list(answers))
    server.on_connect(client)
    await server.initialize(protocol_version=1)
    opened = await server.new_session(cwd=str(workspace))
    if mode:
        await server.set_session_mode(mode_id=mode, session_id=opened.session_id)
    await server.prompt(text("go"), opened.session_id)
    recorder.close()
    return model, client, workspace, tmp_path / "sessions" / opened.session_id


def tool_results(model):
    return [m for m in model.seen[-1] if m.type == "tool"]


async def test_read_commands_run_without_a_question_in_ask_mode(tmp_path):
    model, client, _workspace, trace = await session(
        tmp_path,
        [call("execute", command="ls -la && git status 2>/dev/null | head -3"), AIMessage("done")],
    )
    assert client.requests == []
    assert tool_results(model)[0].status == "success"
    (event,) = events_of(trace)
    assert (event["decision"], event["decided_by"], event["effect"]) == ("allow", "policy", "read")
    assert event["agent"] == "orchestrator" and event["tool"] == "execute"
    assert [p["rule"] for p in event["parts"]] == ["ls", "git status", "head"]


async def test_ask_mode_asks_for_a_write_and_runs_it_when_approved(tmp_path):
    _model, client, workspace, trace = await session(
        tmp_path,
        [call("execute", command="touch made.txt"), AIMessage("done")],
        answers=["approve"],
    )
    assert len(client.requests) == 1 and "touch made.txt" in client.requests[0].title
    assert (workspace / "made.txt").exists()
    (event,) = events_of(trace)
    assert (event["decision"], event["decided_by"], event["effect"]) == ("allow", "user", "write")
    (request,) = events_of(trace, "permission_request")
    assert request["requested"][0]["action_requests"][0]["description"] == (
        "`touch made.txt` writes to the workspace"
    )


async def test_accept_edits_runs_a_write_and_asks_for_what_it_cannot_classify(tmp_path):
    model, client, workspace, trace = await session(
        tmp_path,
        [
            call("execute", command="touch made.txt"),
            call("execute", call_id="c2", command="hostname"),
            AIMessage("done"),
        ],
        answers=["reject"],
        mode="accept_edits",
    )
    assert (workspace / "made.txt").exists()
    assert len(client.requests) == 1 and "hostname" in client.requests[0].title
    events = events_of(trace)
    assert [(e["decision"], e["decided_by"]) for e in events] == [
        ("allow", "policy"),
        ("reject", "user"),
    ]
    assert events[1]["command"] == "hostname"
    assert "cannot be classified" in events[1]["reason"]
    # The rejected command did not run, and the model was told.
    assert tool_results(model)[-1].status == "error"


async def test_auto_mode_still_asks_before_a_destructive_command(tmp_path):
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "keep.txt").write_text("x")
    _model, client, workspace, trace = await session(
        tmp_path,
        [
            call("execute", command="hostname && touch made.txt"),
            call("execute", call_id="c2", command="ls && rm keep.txt"),
            AIMessage("done"),
        ],
        answers=["reject"],
        mode="auto",
    )
    assert (workspace / "made.txt").exists() and (workspace / "keep.txt").exists()
    assert [r.title for r in client.requests] == ["Execute: `ls && rm keep.txt`"]
    (request,) = events_of(trace, "permission_request")
    assert request["requested"][0]["action_requests"][0]["description"] == (
        "`rm keep.txt` is destructive"
    )


async def test_several_commands_in_one_model_turn_get_one_question_each(tmp_path):
    turn = AIMessage(
        content="",
        tool_calls=[
            {"name": "execute", "id": "c1", "args": {"command": "ls"}},
            {"name": "execute", "id": "c2", "args": {"command": "touch a.txt"}},
            {"name": "execute", "id": "c3", "args": {"command": "touch b.txt"}},
        ],
    )
    _model, client, workspace, trace = await session(
        tmp_path, [turn, AIMessage("done")], answers=["approve", "reject"]
    )
    assert [r.title for r in client.requests] == [
        "Execute: `touch a.txt`",
        "Execute: `touch b.txt`",
    ]
    assert (workspace / "a.txt").exists() and not (workspace / "b.txt").exists()
    decisions = {e["command"]: (e["decision"], e["decided_by"]) for e in events_of(trace)}
    assert decisions == {
        "ls": ("allow", "policy"),
        "touch a.txt": ("allow", "user"),
        "touch b.txt": ("reject", "user"),
    }


async def test_edits_are_asked_in_ask_mode_only_except_for_policy_files(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    guarded = workspace / "policy.yaml"
    guarded.write_text("x: 1\n")
    policy = dataclasses.replace(default_policy(), protected=(str(guarded.resolve()),))
    replies = [
        call("write_file", file_path=str(workspace / "notes.md"), content="hi"),
        call("write_file", call_id="c2", file_path=str(guarded), content="x: 2\n"),
        call("execute", call_id="c3", command="echo 'x: 3' > policy.yaml"),
        AIMessage("done"),
    ]
    _model, client, _, trace = await session(
        tmp_path, replies, answers=["reject", "reject"], mode="auto", policy=policy
    )
    assert (workspace / "notes.md").read_text() == "hi"
    assert guarded.read_text() == "x: 1\n"
    assert [r.title for r in client.requests] == [
        f"Write `{guarded}`",
        "Execute: `echo 'x: 3' > policy.yaml`",
    ]
    reasons = [e["reason"] for e in events_of(trace) if e["decision"] == "reject"]
    assert "is a permission policy file" in reasons[0]
    assert "changes a permission policy file" in reasons[1]


async def test_session_meta_records_the_policy_hash(tmp_path):
    _, _, _, trace = await session(tmp_path, [AIMessage("done")])
    assert json.loads((trace / "meta.json").read_text())["policy_hash"] == default_policy().hash


# --- runs without a user -----------------------------------------------------------------


async def headless(tmp_path, replies, permissions):
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    bundle = load_bundle()
    model = ScriptedModel(replies=list(replies))
    recorder = TraceRecorder(tmp_path / "sessions")
    ctx = HarnessContext(
        bundle=bundle,
        models=ModelSet(
            bundle,
            bundle.profile(None),
            instances={"orchestrator": model, "explorer": ScriptedModel(replies=[])},
        ),
        cwd=workspace,
        recorder=recorder,
        handoff_dir=tmp_path / "handoffs",
        permissions=permissions,
    )
    final, session_id = await run_orchestrator(ctx, "go")
    recorder.close()
    return model, final, workspace, tmp_path / "sessions" / session_id


async def test_strict_refusal_goes_back_to_the_model_which_takes_another_step(tmp_path):
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "keep.txt").write_text("x")
    model, final, workspace, trace = await headless(
        tmp_path,
        [
            call("execute", command='python3 -c \'open("made.txt", "w")\''),
            call("execute", call_id="c2", command="rm keep.txt"),
            call("execute", call_id="c3", command="touch made.txt && ls"),
            AIMessage("Created made.txt."),
        ],
        "strict",
    )
    # Each refusal was a tool result with error status that says why and what to do; the
    # model then made a different call, and the run went on to the end.
    first, second, third = tool_results(model)
    assert first.status == "error" and first.text.startswith("Not run: `python3 -c")
    assert "refused in a `strict` run" in first.text
    assert "Put the code in a file in the workspace" in first.text
    assert second.status == "error" and "`rm keep.txt` is destructive" in second.text
    assert third.status == "success"
    assert final == "Created made.txt." and not model.replies
    assert (workspace / "made.txt").exists() and (workspace / "keep.txt").exists()
    events = events_of(trace)
    assert [(e["decision"], e["decided_by"]) for e in events] == [
        ("refuse", "policy"),
        ("refuse", "policy"),
        ("allow", "policy"),
    ]
    assert events[0]["deciding"].startswith("python3 -c")
    meta = json.loads((trace / "meta.json").read_text())
    assert (meta["permissions"], meta["sandbox"]) == ("strict", False)
    assert meta["policy_hash"] == default_policy().hash


async def test_liberal_runs_and_records_what_strict_would_refuse(tmp_path):
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "old.txt").write_text("x")
    model, _final, workspace, trace = await headless(
        tmp_path,
        [
            call("execute", command="hostname"),
            call("execute", call_id="c2", command="rm old.txt"),
            call("execute", call_id="c3", command="ls"),
            AIMessage("done"),
        ],
        "liberal",
    )
    assert [m.status for m in tool_results(model)] == ["success"] * 3
    assert not (workspace / "old.txt").exists()
    events = events_of(trace)
    assert [e.get("marker") for e in events] == ["unclassified", "destructive", None]
    assert events[0]["deciding"] == "hostname" and events[0]["decision"] == "allow"
    assert json.loads((trace / "meta.json").read_text())["permissions"] == "liberal"


async def test_headless_run_edits_files_but_not_the_policy(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    guarded = workspace / "policy.yaml"
    guarded.write_text("x: 1\n")
    bundle = load_bundle()
    model = ScriptedModel(
        replies=[
            call("write_file", file_path=str(workspace / "notes.md"), content="hi"),
            call("write_file", call_id="c2", file_path=str(guarded), content="x: 2\n"),
            AIMessage("done"),
        ]
    )
    ctx = HarnessContext(
        bundle=bundle,
        models=ModelSet(bundle, bundle.profile(None), instances={"orchestrator": model}),
        cwd=workspace,
        recorder=TraceRecorder(tmp_path / "sessions"),
        handoff_dir=tmp_path / "handoffs",
        policy=dataclasses.replace(default_policy(), protected=(str(guarded.resolve()),)),
        permissions="liberal",
    )
    await run_orchestrator(ctx, "go")
    assert (workspace / "notes.md").read_text() == "hi"
    assert guarded.read_text() == "x: 1\n"
    refusal = tool_results(model)[-1]
    assert refusal.status == "error" and "permission policy file" in refusal.text


def test_run_stops_without_a_sandbox_unless_told_to_go_on(capsys, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    assert main(["run", "hi", "--cwd", str(FIXTURE_REPO)]) == 2
    assert "--no-sandbox" in capsys.readouterr().err
    assert (
        main(["run", "hi", "--cwd", str(FIXTURE_REPO), "--no-sandbox", "--permissions", "liberal"])
        == 2
    )
    assert "not offered without a sandbox" in capsys.readouterr().err


# --- subagents ---------------------------------------------------------------------------


@pytest.fixture
def explorer_with_shell(monkeypatch):
    """Give the explorer a shell tool, as a later subagent will have, and record its use."""
    ran: list[str] = []
    impl = IMPLS["explorer"]
    original = impl.tools

    def execute(command: str) -> str:
        ran.append(command)
        return "ok"

    def tools(ctx, spec, tracker):
        shell = StructuredTool.from_function(execute, name="execute", description="Run a command")
        return [*original(ctx, spec, tracker), shell]

    monkeypatch.setattr(impl, "tools", tools)
    return ran


REPORT = call(
    "submit_report",
    call_id="c9",
    answer="apply_discount is in pkg/pricing.py.",
    locations=[
        {
            "path": "pkg/pricing.py",
            "start_line": 4,
            "end_line": 8,
            "role": "definition",
            "why": "the definition",
        }
    ],
)


async def run_explorer(tmp_path, replies, profile):
    bundle = load_bundle()
    model = ScriptedModel(replies=list(replies))
    recorder = TraceRecorder(tmp_path / "sessions")
    policy = default_policy()
    if profile:
        policy = dataclasses.replace(policy, subagents={"explorer": profile})
    ctx = HarnessContext(
        bundle=bundle,
        models=ModelSet(bundle, bundle.profile(None), instances={"explorer": model}),
        cwd=FIXTURE_REPO,
        recorder=recorder,
        handoff_dir=tmp_path / "handoffs",
        policy=policy,
    )
    result = await run_subagent(
        ctx,
        "explorer",
        ExplorerTask(question="Where is apply_discount defined?", kind="locate"),
        config={"configurable": {"thread_id": "t1"}, "callbacks": [recorder]},
    )
    recorder.close()
    return model, result, tmp_path / "sessions" / "t1"


async def test_subagent_without_a_profile_has_no_shell(tmp_path, explorer_with_shell):
    model, result, _ = await run_explorer(
        tmp_path, [call("read_span", path="pkg/pricing.py", start=4, end=8), REPORT], None
    )
    assert result.status == "ok"
    assert "execute" not in model.offered[-1]


async def test_subagent_with_the_read_profile_is_refused_not_asked(tmp_path, explorer_with_shell):
    model, result, trace = await run_explorer(
        tmp_path,
        [
            call("execute", command="grep -n apply_discount pkg/pricing.py"),
            call("execute", call_id="c2", command="touch scratch.txt"),
            call("execute", call_id="c3", command="rm -rf pkg"),
            call("read_span", call_id="c4", path="pkg/pricing.py", start=4, end=8),
            REPORT,
        ],
        "read",
    )
    # The run finished in one go: a refusal is a tool result, never an interrupt.
    assert result.status == "ok" and not model.replies
    assert "execute" in model.offered[-1]
    assert explorer_with_shell == ["grep -n apply_discount pkg/pricing.py"]
    results = [m for m in model.seen[-1] if m.type == "tool" and m.name == "execute"]
    assert [m.status for m in results] == ["success", "error", "error"]
    assert "the shell profile `read` does not allow" in results[1].text
    events = events_of(trace)
    assert [(e["agent"], e["decision"], e["effect"]) for e in events] == [
        ("explorer", "allow", "read"),
        ("explorer", "refuse", "write"),
        ("explorer", "refuse", "destructive"),
    ]
    assert all(e["handoff_id"] == result.handoff_id for e in events)
