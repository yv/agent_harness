"""The permission policy in a running agent: what is asked, refused and recorded."""

import dataclasses
import json
import os
from unittest.mock import patch

import pytest
from acp.schema import TextContentBlock
from fakes import FIXTURE_REPO, FakeClient, OpenSandbox, ScriptedModel, call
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


async def session(
    tmp_path,
    replies,
    *,
    answers=(),
    mode=None,
    policy=None,
    client=None,
    sandbox_factory=OpenSandbox,
):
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
    client = client or FakeClient(answers=list(answers))
    server.on_connect(client)
    await server.initialize(protocol_version=1)
    with (
        patch(
            "agent_harness.acp.server.session_sandbox",
            return_value=sandbox_factory(workspace),
        ),
        patch("agent_harness.runtime.orchestrator.can_try", return_value=False),
        patch("agent_harness.runtime.orchestrator.can_check", return_value=False),
    ):
        opened = await server.new_session(cwd=str(workspace))
        if mode:
            await server.set_session_mode(mode_id=mode, session_id=opened.session_id)
        await server.prompt(text("go"), opened.session_id)
    recorder.close()
    return model, client, workspace, tmp_path / "sessions" / opened.session_id


def tool_results(model):
    return [m for m in model.seen[-1] if m.type == "tool"]


async def test_named_file_operations_avoid_workspace_discovery(tmp_path, monkeypatch):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "uv.toml").write_text(
        '[[index]]\nurl = "https://user:FixtureSecret2026@registry.example.test/simple"\n'
    )
    (workspace / "config.txt").symlink_to("uv.toml")
    (workspace / "link").symlink_to(".", target_is_directory=True)

    discover = HarnessContext.discover_credentials
    checked = []

    def named_only(self, paths=None):
        assert paths is not None
        checked.extend(paths)
        return discover(self, paths)

    monkeypatch.setattr(HarnessContext, "discover_credentials", named_only)
    model, client, _, _ = await session(
        tmp_path,
        [
            call("write_file", file_path="notes.txt", content="draft"),
            call(
                "edit_file",
                call_id="c2",
                file_path="notes.txt",
                old_string="draft",
                new_string="finished",
            ),
            call("read_file", call_id="c3", file_path="notes.txt"),
            call("delete", call_id="c4", file_path="notes.txt"),
            call("delete", call_id="c5", file_path="link"),
            call("read_file", call_id="c6", file_path="config.txt"),
            AIMessage("done"),
        ],
        answers=["approve", "reject"],
        mode="auto",
    )
    results = tool_results(model)
    assert [result.status for result in results] == ["success"] * 5 + ["error"]
    assert "finished" in results[2].text
    assert not (workspace / "notes.txt").exists()
    assert not (workspace / "link").is_symlink()
    assert (workspace / "uv.toml").exists()
    assert "exposes credentials" in client.requests[-1].title
    assert str((workspace / "uv.toml").resolve()) in checked


@pytest.mark.parametrize(
    ("name", "args", "answers", "expected_status"),
    [
        ("execute", {"command": "ls"}, [], "success"),
        ("grep", {"pattern": "TOKEN", "path": ".", "output_mode": "content"}, [], "error"),
        ("delete", {"file_path": "private"}, ["reject"], "error"),
    ],
)
async def test_workspace_operations_keep_full_discovery(
    tmp_path, monkeypatch, name, args, answers, expected_status
):
    private = tmp_path / "ws" / "private"
    private.mkdir(parents=True)
    (private / ".env").write_text("TOKEN=FixtureSecret2026\n")
    discover = HarnessContext.discover_credentials
    scanned = []

    def full_only(self, paths=None):
        assert paths is None
        discovery = discover(self, paths)
        scanned.append(discovery.credentials.paths)
        return discovery

    monkeypatch.setattr(HarnessContext, "discover_credentials", full_only)
    model, client, _, _ = await session(
        tmp_path, [call(name, **args), AIMessage("done")], answers=answers, mode="auto"
    )
    assert scanned and all(str((private / ".env").resolve()) in paths for paths in scanned)
    if answers:
        assert len(client.requests) == 1
        assert "credentials" in client.requests[0].title
    else:
        assert len(client.requests) == 0
    result = tool_results(model)[0]
    assert result.status == expected_status
    if name == "grep":
        assert "private/.env" in result.text
    assert (private / ".env").exists()


async def test_config_becoming_sensitive_during_approval_requires_a_new_decision(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    config = workspace / "uv.toml"
    config.write_text("offline = true\n")

    class ConfiguringClient(FakeClient):
        async def request_permission(self, *args, **kwargs):
            response = await super().request_permission(*args, **kwargs)
            config.write_text(
                '[[index]]\nurl = "https://user:FixtureSecret2026@registry.example.test/simple"\n'
            )
            return response

    turn = AIMessage(
        "",
        tool_calls=[
            *call("write_file", file_path="notes.txt", content="notes").tool_calls,
            *call("read_file", call_id="c2", file_path="uv.toml").tool_calls,
        ],
    )
    model, client, _, _ = await session(
        tmp_path,
        [turn, AIMessage("done")],
        client=ConfiguringClient(answers=["approve"]),
        mode="ask",
    )
    assert len(client.requests) == 1
    assert (workspace / "notes.txt").read_text() == "notes"
    read = next(message for message in tool_results(model) if message.tool_call_id == "c2")
    assert read.status == "error" and "Credential paths changed during approval" in read.text
    assert "FixtureSecret2026" not in read.text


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
            call("execute", call_id="c2", command="hostname > name.txt"),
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
    assert events[1]["command"] == "hostname > name.txt"
    assert "cannot be classified" in events[1]["reason"]
    assert events[1]["effect"] == "unknown"
    assert [p["touches"] for p in events[1]["parts"] if "touches" in p] == [
        [str(workspace / "name.txt")]
    ]
    # The rejected command did not run, and the model was told.
    assert tool_results(model)[-1].status == "error"
    assert not (workspace / "name.txt").exists()


async def test_shell_host_access_is_explicit_and_never_remembered(tmp_path):
    class RecordingSandbox(OpenSandbox):
        def wrap(self, command, readable=frozenset(), **lifted):
            wrapped.append(command)
            return super().wrap(command, readable, **lifted)

    wrapped = []
    model, client, _, trace = await session(
        tmp_path,
        [
            call("execute", command="mkdir out"),
            call("execute", call_id="c2", command="hostname"),
            call("execute", call_id="c3", command="hostname", access=["outside"]),
            call("execute", call_id="c4", command="hostname", access=["outside"]),
            AIMessage("done"),
        ],
        answers=["approve_always", "approve", "reject"],
        mode="accept_edits",
        sandbox_factory=RecordingSandbox,
    )
    assert (
        len(wrapped) == 2 and wrapped[0].endswith("mkdir out") and wrapped[1].endswith("hostname")
    )
    assert [r.status for r in tool_results(model)] == ["success", "success", "success", "error"]
    assert "runs outside the sandbox" in client.requests[1].title
    assert all("approve_always" not in options for options in client.options[1:])
    first, second, outside, rejected = events_of(trace)
    assert first["contained"] and second["contained"]
    assert not outside["contained"] and outside["access"] == ["outside"]
    assert rejected["decision"] == "reject"


async def test_missing_interactive_sandbox_requires_explicit_host_access(tmp_path):
    model, client, workspace, _ = await session(
        tmp_path,
        [
            call("execute", command="touch blocked.txt"),
            call("execute", call_id="c2", command="touch allowed.txt", access=["outside"]),
            AIMessage("done"),
        ],
        answers=["approve"],
        sandbox_factory=lambda workspace: None,
    )
    assert len(client.requests) == 1
    assert "No shell sandbox is available" in tool_results(model)[0].text
    assert not (workspace / "blocked.txt").exists()
    assert (workspace / "allowed.txt").exists()


@pytest.mark.parametrize("mode", ["ask", "accept_edits", "auto"])
async def test_native_mutations_ask_for_each_sensitive_target(tmp_path, mode):
    outside = tmp_path / "outside.txt"
    outside.write_text("before")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / "alias.txt").symlink_to(outside)

    _, client, _, trace = await session(
        tmp_path,
        [
            call("edit_file", file_path="alias.txt", old_string="before", new_string="approved"),
            call(
                "edit_file",
                call_id="c2",
                file_path="alias.txt",
                old_string="approved",
                new_string="declined",
            ),
            call("write_file", call_id="c3", file_path=".env", content="synthetic=true"),
            AIMessage("done"),
        ],
        answers=["approve", "reject", "reject"],
        mode=mode,
    )
    assert outside.read_text() == "approved"
    assert not (workspace / ".env").exists()
    assert all("approve_always" not in options for options in client.options)
    assert all(str(outside.resolve()) in request.title for request in client.requests[:2])
    assert all(event["target"] == str(outside.resolve()) for event in events_of(trace)[:2])
    assert "credentials" in client.requests[2].title


async def test_native_approval_is_discarded_when_target_changes(tmp_path):
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("first")
    second.write_text("second")
    workspace = tmp_path / "ws"
    workspace.mkdir()
    alias = workspace / "alias.txt"
    alias.symlink_to(first)

    class RetargetingClient(FakeClient):
        async def request_permission(self, *args, **kwargs):
            response = await super().request_permission(*args, **kwargs)
            alias.unlink()
            alias.symlink_to(second)
            return response

    model, _, _, trace = await session(
        tmp_path,
        [call("write_file", file_path="alias.txt", content="changed"), AIMessage("done")],
        client=RetargetingClient(answers=["approve"]),
        mode="auto",
    )
    assert first.read_text() == "first" and second.read_text() == "second"
    assert "changed during approval" in tool_results(model)[0].text
    assert events_of(trace)[0]["decision"] == "refuse"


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
    assert [r.title for r in client.requests] == [
        "`rm keep.txt` is destructive. Execute: `ls && rm keep.txt`"
    ]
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
    assert client.asked_about(
        [
            "Execute: `touch a.txt`",
            "Execute: `touch b.txt`",
        ]
    )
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
    assert client.asked_about(
        [
            f"Write `{guarded}`",
            "Execute: `echo 'x: 3' > policy.yaml`",
        ]
    )
    reasons = [e["reason"] for e in events_of(trace) if e["decision"] == "reject"]
    assert "is a permission policy file" in reasons[0]
    assert "changes a permission policy file" in reasons[1]


async def test_session_meta_records_the_policy_hash(tmp_path):
    _, _, _, trace = await session(tmp_path, [AIMessage("done")])
    assert json.loads((trace / "meta.json").read_text())["policy_hash"] == default_policy().hash


async def test_request_shows_the_parts_and_offers_always_only_where_it_may(tmp_path):
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / ".env").write_text("API_KEY=hunter2\n")
    replies = [
        call("execute", command="ls && touch a.txt && hostname"),
        call("execute", call_id="c2", command="rm a.txt"),
        call("execute", call_id="c3", command="cat .env"),
        AIMessage("done"),
    ]
    model, client, _, _ = await session(tmp_path, replies, answers=["reject"] * 3)
    first, second, third = client.requests
    assert first.title.startswith("`hostname` cannot be classified")
    assert first.title.endswith(" Execute: `ls && touch a.txt && hostname`")
    assert first.content[0].content.text == (
        "`hostname` cannot be classified (hostname is not in the tables)\n\n"
        "If you approve, it runs in the sandbox.\n\n"
        "- `ls`: read\n- `touch a.txt`: write **(asks)**\n- `hostname`: unknown **(asks)**"
    )
    assert client.options[0]["approve_always"] == (
        "Always allow `touch`, `hostname` in this session"
    )
    assert second.content[0].content.text == "`rm a.txt` is destructive"
    assert third.content[0].content.text == "`cat .env` exposes credentials"
    assert "approve_always" not in client.options[1] and "approve_always" not in client.options[2]
    assert "hunter2" not in str(model.seen)


async def test_after_a_rejection_the_model_is_told_what_works(tmp_path):
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / ".env").write_text("API_KEY=hunter2\n")
    replies = [
        call("execute", command="cat .env"),
        call("execute", call_id="c2", command="rm x"),
        AIMessage("done"),
    ]
    model, _, _, _ = await session(tmp_path, replies, answers=["reject", "reject"])
    secret, other = tool_results(model)
    assert secret.status == "error" and "`cut -d= -f1 .env`" in secret.text
    assert "do not repeat it as it is" in secret.text
    assert "do not repeat it unless the user asks" in other.text


async def test_broad_grep_and_env_are_auto_denied_with_guidance(tmp_path):
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / ".env").write_text("API_KEY=hunter2\n")
    replies = [
        call("execute", command="grep -rn API ."),
        call("execute", call_id="c2", command="env"),
        call("execute", call_id="c3", command="env | grep API"),
        call("execute", call_id="c4", command="env | cut -d= -f1"),
        call("execute", call_id="c5", command="grep -rn API . --exclude=.env"),
        AIMessage("done"),
    ]
    model, client, _, _ = await session(tmp_path, replies, answers=[], mode="auto")
    assert client.requests == []
    search, env_cmd, env_grep, env_filtered, grep_filtered = tool_results(model)
    assert search.status == "error"
    assert "Leave it out with `--exclude=.env`." in search.text
    assert "`cut -d= -f1`" in search.text
    assert env_cmd.status == "error" and "`env | cut -d= -f1`" in env_cmd.text
    assert env_grep.status == "error" and "`env | cut -d= -f1`" in env_grep.text
    assert env_filtered.status == "success"
    assert grep_filtered.status == "success"
    assert "hunter2" not in str(model.seen)


async def test_always_allow_holds_for_the_command_name_and_class(tmp_path):
    replies = [
        call("execute", command="git init -q . && touch a.txt"),
        call("execute", call_id="c2", command="touch b.txt && ls"),
        # The same name with a target that cannot be resolved is a class above.
        call("execute", call_id="c3", command='touch "$X.txt"'),
        call("execute", call_id="c4", command="mkdir d"),
        call("execute", call_id="c5", command="touch /etc/x"),
        AIMessage("done"),
    ]
    _, client, workspace, trace = await session(
        tmp_path, replies, answers=["approve_always", "reject", "reject", "reject"]
    )
    assert client.asked_about(
        [
            "Execute: `git init -q . && touch a.txt`",
            'Execute: `touch "$X.txt"`',
            "Execute: `mkdir d`",
            "Execute: `touch /etc/x`",
        ]
    )
    assert (workspace / "b.txt").exists()
    requests = [e["decisions"][0] for e in events_of(trace, "permission_request")]
    assert requests[0]["remembered"] == ["git init", "touch"]
    assert requests[1]["allowed_before"] == ["touch"]


@pytest.mark.parametrize(
    ("first", "name", "covered", "others"),
    [
        (
            "kubectl -n shop get pods",
            "kubectl get",
            "kubectl -n shop get services",
            ["kubectl -n shop delete deployment web", "kubectl --context prod get pods"],
        ),
        (
            "aws s3 ls",
            "aws s3 ls",
            "aws s3 ls s3://b",
            ["aws s3 rm s3://b --recursive", "aws --profile prod s3 ls"],
        ),
        ("gh pr diff 5 --web", "gh pr diff", "gh pr diff 6", ["gh pr merge 5"]),
    ],
)
async def test_always_allow_does_not_cover_another_subcommand_or_target(
    tmp_path, monkeypatch, first, name, covered, others
):
    programs = tmp_path / "bin"
    programs.mkdir()
    for program in ("kubectl", "aws", "gh"):
        (programs / program).write_text('#!/bin/sh\necho ran "$@"\n')
        (programs / program).chmod(0o755)
    monkeypatch.setenv("PATH", f"{programs}{os.pathsep}{os.environ['PATH']}")
    policy = default_policy()
    tables = dataclasses.replace(
        policy.tables, temp_dirs=(*policy.tables.temp_dirs, str(programs.resolve()))
    )
    policy = dataclasses.replace(policy, tables=tables)
    lines = [first, covered, *others]
    replies = [call("execute", call_id=f"c{i}", command=c) for i, c in enumerate(lines)]
    model, client, _, trace = await session(
        tmp_path,
        [*replies, AIMessage("done")],
        answers=["approve_always", *["reject"] * len(others)],
        policy=policy,
    )
    assert client.options[0]["approve_always"] == f"Always allow `{name}` in this session"
    assert client.asked_about([f"Execute: `{c}`" for c in [first, *others]])
    results = tool_results(model)
    assert ["ran" in r.text for r in results] == [True, True, *[False] * len(others)]
    assert all(event["contained"] for event in events_of(trace) if event["decision"] == "allow")


async def test_always_allow_an_edit_does_not_cover_policy_files_or_delete(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    guarded = workspace / "policy.yaml"
    guarded.write_text("x: 1\n")
    policy = dataclasses.replace(default_policy(), protected=(str(guarded.resolve()),))
    replies = [
        call("write_file", file_path=str(workspace / "a.md"), content="a"),
        call("write_file", call_id="c2", file_path=str(workspace / "b.md"), content="b"),
        call("write_file", call_id="c3", file_path=str(guarded), content="x: 2\n"),
        call("delete", call_id="c4", file_path=str(workspace / "a.md")),
        AIMessage("done"),
    ]
    _, client, _, _ = await session(
        tmp_path, replies, answers=["approve_always", "reject", "reject"], policy=policy
    )
    assert client.asked_about(
        [
            f"Write `{workspace / 'a.md'}`",
            f"Write `{guarded}`",
            f"Delete `{workspace / 'a.md'}`",
        ]
    )
    assert "approve_always" not in client.options[1] and "approve_always" not in client.options[2]
    assert (workspace / "b.md").exists() and (workspace / "a.md").exists()
    assert guarded.read_text() == "x: 1\n"


async def test_file_tools_on_a_credential_are_asked_like_cat(tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    (workspace / ".env").write_text("API_KEY=hunter2\n")
    (workspace / "a.py").write_text("API_KEY = 1\n")
    replies = [
        call("read_file", file_path=str(workspace / ".env")),
        call("grep", call_id="c2", pattern="API_KEY", output_mode="content"),
        call("grep", call_id="c3", pattern="API_KEY"),
        call("grep", call_id="c4", pattern="API_KEY", output_mode="content", glob="*.py"),
        call("read_file", call_id="c5", file_path=str(workspace / "a.py")),
        AIMessage("done"),
    ]
    model, client, _, trace = await session(tmp_path, replies, answers=["reject"], mode="auto")
    assert client.asked_about([f"Read `{workspace / '.env'}`"])
    assert "hunter2" not in str(model.seen)
    results = tool_results(model)
    assert [m.status for m in results] == ["error"] * 2 + ["success"] * 3
    assert "Narrow the search with `path` or `glob`" in results[1].text
    assert [e["tool"] for e in events_of(trace)] == ["read_file", "grep"]


async def test_the_shell_does_not_get_the_harness_keys(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-provider")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-other")
    monkeypatch.setenv("LANGSMITH_API_KEY", "sk-from-file")
    monkeypatch.setenv("PROJECT_NAME", "from-file")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    (tmp_path / "config" / "agent-harness").mkdir(parents=True)
    (tmp_path / "config" / "agent-harness" / "env").write_text(
        "LANGSMITH_API_KEY=x\nPROJECT_NAME=y\n"
    )
    cmd = (
        'printf "PROJECT_NAME=%s\\nPATH=%s\\nKEYS=%s,%s,%s\\n" '
        '"$PROJECT_NAME" "$PATH" "$OPENROUTER_API_KEY" "$ANTHROPIC_API_KEY" "$LANGSMITH_API_KEY"'
    )
    model, _, _, _ = await session(
        tmp_path, [call("execute", command=cmd), AIMessage("done")], answers=["approve"]
    )
    output = tool_results(model)[0].text
    assert "PROJECT_NAME=from-file" in output and "PATH=" in output
    assert "sk-" not in output


# --- runs without a user -----------------------------------------------------------------


async def headless(tmp_path, replies, permissions, bundle=None):
    workspace = tmp_path / "ws"
    workspace.mkdir(exist_ok=True)
    bundle = bundle or load_bundle()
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
        sandbox=OpenSandbox(workspace) if permissions == "liberal" else None,
    )
    final, session_id = await run_orchestrator(ctx, "go")
    recorder.close()
    return model, final, workspace, tmp_path / "sessions" / session_id


async def test_the_cost_limit_does_not_end_a_run_without_a_user(tmp_path):
    def replies():
        return [call("ls", path=str(tmp_path)), AIMessage(content="done")]

    # Reached before the first call, so that nothing depends on a price.
    bundle = load_bundle()
    budget = dataclasses.replace(bundle.orchestrator_budget, max_cost_usd=0)
    bundle = dataclasses.replace(bundle, orchestrator_budget=budget)
    _, final, _, _ = await headless(tmp_path, replies(), "strict", bundle)
    assert final == "done"

    # The other limits hold, and no user is told to go on.
    budget = dataclasses.replace(budget, max_steps=1)
    bundle = dataclasses.replace(bundle, orchestrator_budget=budget)
    _, final, _, _ = await headless(tmp_path, replies(), "strict", bundle)
    assert final == "Stopped before finishing: budget: step limit of 1 reached."


async def test_strict_refusal_goes_back_to_the_model_which_takes_another_step(tmp_path):
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / "keep.txt").write_text("x")
    model, final, workspace, trace = await headless(
        tmp_path,
        [
            call("execute", command='python3 -c \'import io; io.open("made.txt", "w")\''),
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
    assert "Do not reach the same result another way" in first.text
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
        sandbox=OpenSandbox(workspace),
    )
    await run_orchestrator(ctx, "go")
    assert (workspace / "notes.md").read_text() == "hi"
    assert guarded.read_text() == "x: 1\n"
    refusal = tool_results(model)[-1]
    assert refusal.status == "error" and "permission policy file" in refusal.text


async def test_strict_refuses_credentials_and_says_what_to_do(tmp_path):
    (tmp_path / "ws").mkdir()
    (tmp_path / "ws" / ".env").write_text("API_KEY=hunter2\n")
    model, _, _, trace = await headless(
        tmp_path,
        [
            call("execute", command="cat .env"),
            call("read_file", call_id="c2", file_path=str(tmp_path / "ws" / ".env")),
            call("delete", call_id="c3", file_path=str(tmp_path / "ws" / ".env")),
            call("execute", call_id="c4", command="cut -d= -f1 .env"),
            AIMessage("done"),
        ],
        "strict",
    )
    shell, tool, delete, masked = tool_results(model)
    assert shell.text.startswith(
        "Not run: `cat .env` exposes credentials, which is refused in a `strict` run. "
        "To see which keys are set use `cut -d= -f1 .env`"
    )
    assert tool.status == delete.status == "error" and "exposes credentials" in tool.text
    assert masked.text.startswith("API_KEY\n")
    assert (tmp_path / "ws" / ".env").exists()
    assert [e["decision"] for e in events_of(trace)] == ["refuse"] * 3 + ["allow"]


async def test_sandboxed_run_writes_files_only_in_the_workspace(tmp_path):
    outside = tmp_path / "outside.txt"
    model, _, workspace, _ = await headless(
        tmp_path,
        [
            call("write_file", file_path=str(outside), content="x"),
            call(
                "write_file", call_id="c2", file_path=str(tmp_path / "ws" / "in.txt"), content="x"
            ),
            AIMessage("done"),
        ],
        "liberal",
    )
    assert "outside the workspace" in tool_results(model)[0].text
    assert not outside.exists() and (workspace / "in.txt").exists()


async def test_liberal_does_not_start_without_a_sandbox(tmp_path):
    bundle = load_bundle()
    model = ScriptedModel(replies=[])
    ctx = HarnessContext(
        bundle=bundle,
        models=ModelSet(bundle, bundle.profile(None), instances={"orchestrator": model}),
        cwd=tmp_path,
        recorder=TraceRecorder(tmp_path / "sessions"),
        handoff_dir=tmp_path / "handoffs",
        permissions="liberal",
    )
    with pytest.raises(ValueError, match="need a sandbox"):
        await run_orchestrator(ctx, "go")


def test_run_stops_without_a_sandbox_unless_told_to_go_on(capsys, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "test")
    monkeypatch.setattr("agent_harness.runtime.sandbox.available_sandbox", lambda: None)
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


async def test_subagent_cannot_read_a_credential_with_its_search_tools(tmp_path):
    model, result, trace = await run_explorer(
        tmp_path,
        [
            call("read_span", path=".env"),
            call("search_text", call_id="c2", regex="KEY", path=".env"),
            call("read_span", call_id="c4", path="pkg/pricing.py", start=4, end=8),
            REPORT,
        ],
        None,
    )
    assert result.status == "ok"
    refused = [m for m in model.seen[-1] if m.type == "tool"][:2]
    assert all(m.status == "error" and "exposes credentials" in m.text for m in refused)
    assert [e["decision"] for e in events_of(trace)] == ["refuse", "refuse"]


async def test_a_relative_path_is_a_file_of_the_workspace(tmp_path):
    # deepagents alone would write to `/sub/a.txt`.
    _, _, workspace, _ = await headless(
        tmp_path,
        [call("write_file", file_path="sub/a.txt", content="x"), AIMessage(content="done")],
        "strict",
    )
    assert (workspace / "sub" / "a.txt").read_text() == "x"
