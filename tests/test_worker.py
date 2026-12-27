"""The worker: what it may write, what it reports, and how the user is asked about it."""

import asyncio
import dataclasses
import json
import os
import subprocess

import pytest
from acp.schema import TextContentBlock
from fakes import FakeClient, ScriptedModel, call
from langchain_core.messages import AIMessage, ToolMessage

from agent_harness.acp.server import HarnessServer
from agent_harness.bundle import Budget, load_bundle
from agent_harness.contracts import WorkerTask
from agent_harness.models import ModelSet
from agent_harness.permissions import default_policy
from agent_harness.runtime import HarnessContext, render_handoff, run_subagent
from agent_harness.runtime.compaction import recorded_state
from agent_harness.runtime.context import session_sandbox, workspace_credentials
from agent_harness.runtime.sandbox import available_sandbox, by_products
from agent_harness.subagents.worker import scope
from agent_harness.trace import TraceRecorder

needs_sandbox = pytest.mark.skipif(available_sandbox() is None, reason="no sandbox works here")
DONE = call("submit_report", call_id="end", summary="Moved it.", interfaces=["new.f(x)"])


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "ws"
    (root / "pkg").mkdir(parents=True)
    (root / ".git").mkdir()
    (root / "pkg" / "old.py").write_text("def f(x):\n    return x\n")
    (root / "main.py").write_text("from pkg.old import f\n")
    return root


def git_init(workspace):
    (workspace / ".git").rmdir()
    subprocess.run(["git", "init", "-q"], cwd=workspace, check=True)


def work(tmp_path, workspace, replies, *, sandbox=True, steps=None, permissions=None, **task):
    bundle = load_bundle()
    if steps:
        spec = dataclasses.replace(bundle.subagents["worker"], budget=Budget(max_steps=steps))
        bundle = dataclasses.replace(bundle, subagents={"worker": spec})
    model = ScriptedModel(replies=list(replies))
    policy = default_policy()
    credentials = workspace_credentials(policy, workspace)
    ctx = HarnessContext(
        bundle=bundle,
        models=ModelSet(bundle, bundle.profile(None), instances={"worker": model}),
        cwd=workspace,
        recorder=TraceRecorder(tmp_path / "sessions"),
        handoff_dir=tmp_path / "handoffs",
        credentials=credentials,
        permissions=permissions,
        sandbox=session_sandbox(policy, workspace, credentials, interactive=True)
        if sandbox
        else None,
    )
    task = WorkerTask(**{"goal": "Move f to pkg/new.py", "files": ["pkg/new.py"]} | task)
    config = {"configurable": {"thread_id": "t"}}

    async def go():
        return await run_subagent(ctx, "worker", task, config=config), model

    return go()


def results(model):
    return {m.tool_call_id: m for m in model.seen[-1] if m.type == "tool"}


async def test_it_edits_its_files_and_no_others(tmp_path, workspace):
    result, model = await work(
        tmp_path,
        workspace,
        [
            call("read_file", call_id="r", file_path=str(workspace / "pkg" / "old.py")),
            call("write_file", call_id="own", file_path="pkg/new.py", content="def f(x): ...\n"),
            call("write_file", call_id="abs", file_path=str(workspace / "x.py"), content="x"),
            call("edit_file", call_id="up", file_path="main.py", old_string="old", new_string="n"),
            call("write_file", call_id="out", file_path=str(tmp_path / "y.py"), content="x"),
            DONE,
        ],
        sandbox=False,
    )
    seen = results(model)
    assert "return x" in seen["r"].text and seen["own"].status == "success"
    for refused in ("abs", "up", "out"):
        assert seen[refused].status == "error"
        assert "not among the files that this task may write" in seen[refused].text
    assert (workspace / "main.py").read_text() == "from pkg.old import f\n"
    assert not (workspace / "x.py").exists() and not (tmp_path / "y.py").exists()
    assert result.status == "ok" and result.payload["files_changed"] == {"pkg/new.py": "new"}
    text = render_handoff(result)
    assert "Files changed:\n- pkg/new.py (new)" in text and "- `new.f(x)`" in text
    assert "delete" not in model.offered[-1] and "worker" not in model.offered[-1]


@needs_sandbox
async def test_its_shell_can_write_only_its_files_and_the_check_is_run(tmp_path, workspace):
    (workspace / "pkg" / "new.py").write_text("")
    result, model = await work(
        tmp_path,
        workspace,
        [
            call(
                "execute", call_id="own", command="python3 -c \"open('pkg/new.py','w').write('X')\""
            ),
            call("execute", call_id="up", command="python3 -c \"open('main.py','w').write('X')\""),
            call("execute", call_id="git", command="python3 -c \"open('.git/x','w').write('X')\""),
            call(
                "execute", call_id="tmp", command='python3 -c "import tempfile as t; t.mkdtemp()"'
            ),
            call("execute", call_id="rm", command="rm -rf pkg"),
            call("execute", call_id="net", command="curl https://example.com"),
            DONE,
        ],
        check="python3 -c \"assert open('pkg/new.py').read() == 'X'\"",
    )
    seen = results(model)
    assert (workspace / "pkg" / "new.py").read_text() == "X"
    assert (workspace / "main.py").read_text() == "from pkg.old import f\n"
    assert not (workspace / ".git" / "x").exists()
    assert "the files of the task" in seen["up"].text
    assert "Error" not in seen["tmp"].text
    # What the user would be asked about is refused, not run.
    assert seen["rm"].status == "error" and "does not allow" in seen["rm"].text
    assert "the network is off" in seen["net"].text
    assert result.status == "ok" and result.payload["check"]["passed"] is True
    assert "passed, run by the harness" in render_handoff(result)


@needs_sandbox
async def test_a_directory_can_be_filled_from_the_shell(tmp_path, workspace):
    command = "python3 -c \"open('pkg/made.py','w').write('X')\""
    result, _ = await work(
        tmp_path, workspace, [call("execute", command=command), DONE], files=["pkg"]
    )
    assert result.payload["files_changed"] == {"pkg/made.py": "new"}


@needs_sandbox
async def test_a_check_can_write_caches_and_ignored_build_directories(tmp_path, workspace):
    git_init(workspace)
    (workspace / ".gitignore").write_text("build/\ndist/\n")
    (workspace / "build").mkdir()
    (workspace / "coverage").mkdir()  # not ignored, so it may be source
    (workspace / ".env").write_text("KEY=value\n")
    write = "python3 -c \"open('{}/x','w').write('X')\""
    result, model = await work(
        tmp_path,
        workspace,
        [
            call("write_file", call_id="own", file_path="pkg/new.py", content="X = 1\n"),
            call("execute", call_id="build", command=write.format("build")),
            call("execute", call_id="source", command=write.format("coverage")),
            call("execute", call_id="env", command="python3 -c \"open('.env').read()\""),
            call(
                "execute",
                call_id="off",
                command="python3 -c \"import os; print(os.environ['PYTHON_DOTENV_DISABLED'])\"",
            ),
            DONE,
        ],
        check="python3 -m py_compile pkg/new.py",
    )
    seen = results(model)
    assert result.status == "ok" and result.payload["check"]["passed"] is True
    assert result.payload["files_changed"] == {"pkg/new.py": "new"}
    assert (workspace / "build" / "x").read_text() == "X"
    assert not (workspace / "coverage" / "x").exists()
    assert "caches" in seen["source"].text and "will be asked" not in seen["source"].text
    assert seen["env"].status == "error" and "KEY=value" not in seen["env"].text
    assert seen["off"].text.startswith("1")


def test_by_products_are_ignored_untracked_and_no_links(workspace, tmp_path):
    git_init(workspace)
    (workspace / ".gitignore").write_text("build/\n/dist/\ntarget\n")
    for name in ("build", "dist"):
        (workspace / name).mkdir()
        (workspace / name / "a").write_text("a")
    subprocess.run(["git", "add", "-f", "build/a"], cwd=workspace, check=True)
    (workspace / "target").symlink_to(tmp_path)
    root = os.path.realpath(workspace)
    found = {os.path.relpath(p, root) for p in by_products(root, (f"{root}/pkg/new.py",))}
    assert {"__pycache__", "pkg/__pycache__", ".pytest_cache"} <= found
    assert {p for p in found if "cache" not in p} == {
        "dist",
        "pkg/build",
        "pkg/target",
        ".hypothesis",
        "pkg/.hypothesis",
    }
    assert by_products(root, (root,)) == ()


@needs_sandbox
async def test_a_failing_check_makes_the_result_partial(tmp_path, workspace):
    write = call("write_file", file_path="pkg/new.py", content="x")
    check = "python3 -c \"raise SystemExit('two tests failed')\""
    result, _ = await work(tmp_path, workspace, [write, DONE], check=check)
    assert result.status == "partial" and result.payload["check"]["passed"] is False
    assert "FAILED" in render_handoff(result) and "two tests failed" in render_handoff(result)


async def test_without_a_sandbox_its_shell_only_reads(tmp_path, workspace):
    result, model = await work(
        tmp_path,
        workspace,
        [
            call("execute", call_id="read", command="cat main.py"),
            call("execute", call_id="code", command="python3 build.py"),
            call("execute", call_id="write", command="touch pkg/new.py"),
            DONE,
        ],
        sandbox=False,
        check="pytest -q",
    )
    seen = results(model)
    assert "from pkg.old" in seen["read"].text
    assert seen["code"].status == seen["write"].status == "error"
    assert result.payload["check"]["passed"] is None
    assert "not run" in render_handoff(result) and "No file was changed" in render_handoff(result)


async def test_a_run_that_is_stopped_keeps_its_edits(tmp_path, workspace):
    write = call("write_file", file_path="pkg/new.py", content="x")
    result, _ = await work(
        tmp_path, workspace, [write, AIMessage(content="hm")], sandbox=False, steps=1
    )
    assert result.status == "partial" and "step limit of 1" in result.stop_reason
    assert "- pkg/new.py (new)" in render_handoff(result)


async def test_the_rules_of_the_project_are_in_its_prompt(tmp_path, workspace):
    (workspace / "AGENTS.md").write_text("Never use tabs.")
    _, model = await work(tmp_path, workspace, [DONE], sandbox=False)
    assert "Never use tabs." in model.seen[0][0].text


def test_scope_stays_in_the_workspace_and_out_of_git(tmp_path, workspace):
    (workspace / "link").symlink_to(tmp_path)
    assert scope(workspace, ["pkg", "./pkg/"]) == (str((workspace / "pkg").resolve()),)
    for bad in ("../x", "/etc/hosts", "link/x", ".git/hooks/pre-commit"):
        with pytest.raises(ValueError):
            scope(workspace, [bad])


async def test_a_bad_scope_fails_without_a_model_call(tmp_path, workspace):
    result, model = await work(tmp_path, workspace, [DONE], files=["../x"], sandbox=False)
    assert result.status == "failed" and "outside the workspace" in result.summary
    assert not model.seen


# In a session --------------------------------------------------------------------------------


def delegate(name, call_id):
    return {
        "name": "worker",
        "id": call_id,
        "args": {"goal": f"Write module {name}", "files": [f"{name}.py"], "check": "true"},
    }


async def session(tmp_path, workspace, worker, calls, *, mode="ask", answers=()):
    orchestrator = ScriptedModel(
        replies=[AIMessage(content="", tool_calls=calls), AIMessage(content="done")]
    )
    server = HarnessServer(
        load_bundle(),
        recorder=TraceRecorder(tmp_path / "sessions"),
        models={"orchestrator": orchestrator, "worker": worker, "explorer": worker},
        handoff_dir=tmp_path / "handoffs",
    )
    client = FakeClient(answers=list(answers))
    server.on_connect(client)
    await server.initialize(protocol_version=1)
    opened = await server.new_session(cwd=str(workspace))
    await server.set_session_mode(mode_id=mode, session_id=opened.session_id)
    await server.prompt([TextContentBlock(type="text", text="go")], opened.session_id)
    return orchestrator, client


def writes(name):
    return [call("write_file", file_path=f"{name}.py", content="x"), DONE]


async def test_ask_mode_asks_once_per_worker_and_not_for_its_edits(tmp_path, workspace):
    worker = ScriptedModel(replies=writes("a"))
    orchestrator, client = await session(
        tmp_path, workspace, worker, [delegate("a", "w1")], answers=["approve"]
    )
    (request,) = client.requests
    assert request.title == "Let `worker` edit `a.py`, check with `true`: Write module a"
    assert (workspace / "a.py").read_text() == "x"
    assert "[worker] status: ok" in results(orchestrator)["w1"].text


async def test_a_rejected_worker_does_not_run(tmp_path, workspace):
    worker = ScriptedModel(replies=writes("a"))
    orchestrator, _ = await session(
        tmp_path, workspace, worker, [delegate("a", "w1")], answers=["reject"]
    )
    assert not worker.seen and not (workspace / "a.py").exists()
    assert results(orchestrator)["w1"].status == "error"


async def test_two_workers_take_turns_and_other_modes_do_not_ask(tmp_path, workspace):
    class Slow(ScriptedModel):
        async def _agenerate(self, messages, stop=None, run_manager=None, **kwargs):
            # Which one comes first is not fixed, so the reply is for whoever asks.
            name = "a" if "module a" in messages[1].text else "b"
            self.replies = [writes(name)[len(messages) > 2]]
            await asyncio.sleep(0.05)
            return self._generate(messages, stop, run_manager, **kwargs)

    worker = Slow(replies=[])
    calls = [delegate("a", "w1"), delegate("b", "w2")]
    orchestrator, client = await session(tmp_path, workspace, worker, calls, mode="accept_edits")
    assert not client.requests
    assert (workspace / "a.py").exists() and (workspace / "b.py").exists()
    goals = ["module a" in m[1].text for m in worker.seen]
    assert goals in ([True, True, False, False], [False, False, True, True])
    for key in ("w1", "w2"):
        assert "status: ok" in results(orchestrator)[key].text


def test_after_a_compaction_the_files_of_a_worker_are_listed():
    ask = AIMessage(content="", tool_calls=[delegate("a", "w1")])
    text = "[worker] status: ok\n\nDid it.\n\nFiles changed:\n- a.py (new)\n- b (c).py (changed)\n"
    answer = ToolMessage(f"{text}\nFull result: /handoffs/h_1.json", tool_call_id="w1")
    state = recorded_state({}, [ask, answer], [ask, answer])
    assert "- a.py\n- b (c).py" in state and "/handoffs/h_1.json: Write module a" in state


def test_a_stored_run_cannot_be_replayed(tmp_path, capsys):
    from argparse import Namespace

    from agent_harness.headless import replay_command

    file = tmp_path / "h.json"
    file.write_text(json.dumps({"subagent": "worker", "cwd": str(tmp_path)}))
    assert asyncio.run(replay_command(load_bundle(), Namespace(handoff=str(file)), {})) == 2
    assert "cannot be replayed" in capsys.readouterr().err
