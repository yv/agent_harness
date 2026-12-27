"""Skills and MCP servers: finding them, the opt-outs, and what an agent may do with them."""

import asyncio
import dataclasses
import json
import shutil
import socket
import sys
from pathlib import Path

import pytest
from acp.schema import TextContentBlock
from fakes import FakeClient, ScriptedModel, call
from langchain_core.messages import AIMessage
from langchain_core.tools import ToolException

from agent_harness.acp.server import HarnessServer
from agent_harness.bundle import DEFAULT_BUNDLE, BundleError, Uses, load_bundle
from agent_harness.capabilities import Capabilities, McpConnections, find_skills, load_capabilities
from agent_harness.capabilities.mcp import (
    McpConfigError,
    add_server,
    load_servers,
    parse_server,
    remove_server,
    tool_name,
)
from agent_harness.cli import main
from agent_harness.contracts import ExplorerTask
from agent_harness.models import ModelSet
from agent_harness.permissions import Effect, default_policy, mcp_servers_file
from agent_harness.runtime import HarnessContext, run_subagent

SERVER = {"command": sys.executable, "args": [str(Path(__file__).with_name("mcp_server.py"))]}


def write_skill(root, name, description="Use it.", body="Do this.", extra=""):
    directory = root / ".agents" / "skills" / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: {description}\n{extra}---\n{body}\n"
    )
    return directory


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".git").mkdir(parents=True)
    (root / "sub").mkdir()
    return root


@pytest.fixture
async def connections():
    opened = McpConnections()
    yield opened
    await opened.close()


# --- skills ------------------------------------------------------------------------------


def test_skills_come_from_the_workspace_up_to_the_repository_and_from_home(
    repo, no_user_capabilities
):
    write_skill(repo.parent, "outside")
    write_skill(repo, "both", "from the repository")
    write_skill(repo / "sub", "near")
    write_skill(no_user_capabilities, "both", "from home")
    write_skill(no_user_capabilities, "own")
    skills, problems = find_skills(repo / "sub")
    assert [s.name for s in skills] == ["near", "both", "own"]
    assert skills[1].description == "from the repository"
    assert not problems


def test_without_a_repository_only_the_workspace_counts(tmp_path):
    write_skill(tmp_path, "above")
    (tmp_path / "ws").mkdir()
    write_skill(tmp_path / "ws", "here")
    assert [s.name for s in find_skills(tmp_path / "ws")[0]] == ["here"]


def test_a_broken_skill_is_reported_and_one_for_users_only_left_out(repo):
    write_skill(repo, "good")
    write_skill(repo, "manual", extra="disable-model-invocation: true\n")
    (write_skill(repo, "broken") / "SKILL.md").write_text("no front matter")
    skills, problems = find_skills(repo)
    assert [s.name for s in skills] == ["good"]
    assert len(problems) == 1 and "broken" in problems[0]


def test_a_linked_skill_is_found(repo, tmp_path):
    target = write_skill(tmp_path / "elsewhere", "linked")
    (repo / ".agents" / "skills").mkdir(parents=True)
    (repo / ".agents" / "skills" / "linked").symlink_to(target)
    assert [s.name for s in find_skills(repo)[0]] == ["linked"]


def test_read_skill_pages_and_stays_in_the_directory(repo):
    directory = write_skill(repo, "long", body="\n".join(f"line {i}" for i in range(3000)))
    (directory / ".env").write_text("KEY=1")
    (repo / "secret.txt").write_text("no")
    capabilities = Capabilities(skills=find_skills(repo)[0])
    [tool] = capabilities.tools(
        Uses(),
        load_bundle().tool_descriptions,
        hidden=default_policy().tables.credentials.is_file,
    )
    assert "- long: Use it." in tool.description and "{{" not in tool.description
    first = tool.invoke({"name": "long"})
    assert str(directory) in first and "line 0" in first
    following = int(first.rsplit("start_line=", 1)[1].rstrip("]"))
    second = tool.invoke({"name": "long", "start_line": following})
    # The body starts on line 5 of the file.
    assert f"line {following - 6}\n" in first and f"line {following - 5}\n" not in first
    assert f"line {following - 5}\n" in second
    for file in ("../../../secret.txt", ".env", "missing.md"):
        with pytest.raises(ToolException):
            tool.func(name="long", file=file)


# --- opt-outs ----------------------------------------------------------------------------


@pytest.fixture
def copy(tmp_path):
    target = tmp_path / "harness"
    shutil.copytree(DEFAULT_BUNDLE, target)
    return target


def replace(file, old, new):
    text = file.read_text()
    assert old in text
    file.write_text(text.replace(old, new, 1))


def test_the_explorer_has_no_mcp_tools_by_default():
    bundle = load_bundle()
    assert bundle.orchestrator_uses == Uses(True, True)
    assert bundle.subagents["explorer"].uses == Uses(skills=True, mcp=False)


def test_opt_outs_for_orchestrator_all_subagents_and_one(copy):
    replace(copy / "subagents" / "explorer" / "subagent.yaml", "mcp: false\n", "")
    bundle = load_bundle(copy)
    assert bundle.orchestrator_uses == bundle.subagents["explorer"].uses == Uses(True, True)

    replace(copy / "harness.yaml", "  skills: true\n  mcp: true", "  mcp: false")
    bundle = load_bundle(copy)
    assert bundle.orchestrator_uses == Uses(skills=True, mcp=False)
    assert bundle.subagents["explorer"].uses == Uses(True, True)

    replace(copy / "harness.yaml", "  skills: true\n  mcp: true", "  skills: false\n  mcp: false")
    assert load_bundle(copy).subagents["explorer"].uses == Uses(False, False)

    with (copy / "subagents" / "explorer" / "subagent.yaml").open("a") as file:
        file.write("\nskills: true\n")
    assert load_bundle(copy).subagents["explorer"].uses == Uses(skills=True, mcp=False)


def test_opt_outs_are_checked(copy):
    replace(copy / "harness.yaml", "skills: true", "skills: maybe")
    with pytest.raises(BundleError, match="'skills' has the wrong type"):
        load_bundle(copy)


async def test_nothing_is_loaded_that_no_agent_uses(repo, connections):
    write_skill(repo, "one")
    add_server("notes", SERVER)
    bundle = load_bundle()
    off = Uses(False, False)
    explorer = dataclasses.replace(bundle.subagents["explorer"], uses=off)
    bundle = dataclasses.replace(bundle, orchestrator_uses=off, subagents={"explorer": explorer})
    assert await load_capabilities(bundle, connections, repo) == Capabilities()
    assert not connections._open


# --- the configuration of MCP servers ----------------------------------------------------


@pytest.mark.parametrize(
    "entry",
    [
        {},
        {"command": "a", "url": "http://b"},
        {"command": ["npx"]},
        {"command": "a", "args": "b"},
        {"command": "a", "env": {"A": 1}},
        {"url": "http://b", "type": "sse"},
        {"command": "a", "timeout": "1"},
        "npx",
    ],
)
def test_invalid_entries(entry):
    with pytest.raises(McpConfigError):
        parse_server("x", entry)


def test_add_and_remove_keep_the_rest_of_the_file(no_user_capabilities):
    file = no_user_capabilities / "mcp.json"
    file.write_text(json.dumps({"other": 1, "mcpServers": {"bad name": {}, "a": SERVER}}))
    assert (
        main(["mcp", "add", "docs", "--url", "https://x/mcp", "--bearer-token-env-var", "T"]) == 0
    )
    assert main(["mcp", "add", "fs", "--env", "K=${V}", "--", "npx", "-y", "--", "fs"]) == 0
    data = json.loads(file.read_text())
    assert data["other"] == 1
    assert data["mcpServers"]["docs"] == {
        "url": "https://x/mcp",
        "headers": {"Authorization": "Bearer ${T}"},
    }
    assert data["mcpServers"]["fs"] == {
        "command": "npx",
        "args": ["-y", "--", "fs"],
        "env": {"K": "${V}"},
    }
    assert file.stat().st_mode & 0o077 == 0
    servers, problems = load_servers()
    assert [s.name for s in servers] == ["a", "docs", "fs"] and "bad name" in problems[0]
    assert remove_server("fs") and not remove_server("fs")
    assert main(["mcp", "add", "x"]) == 2
    assert main(["mcp", "remove", "x"]) == 1


def test_a_broken_file_is_not_overwritten(no_user_capabilities):
    file = no_user_capabilities / "mcp.json"
    file.write_text("{oops")
    assert main(["mcp", "add", "a", "--url", "https://x"]) == 2
    assert file.read_text() == "{oops"
    assert "not used" in load_servers()[1][0]


def test_tool_names_fit_the_providers():
    assert tool_name("a-b", "do.it") == "mcp__a-b__do_it"
    long = tool_name("server", "x" * 80)
    assert len(long) == 64 and long != tool_name("server", "x" * 81)


# --- connections -------------------------------------------------------------------------


async def test_tools_keep_their_server_and_carry_their_class(repo, connections, monkeypatch):
    monkeypatch.setenv("NOTES_KEY", "k1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "private")
    add_server("notes", {**SERVER, "env": {"KEY": "${NOTES_KEY}"}})
    found, problems = await connections.tools(repo)
    assert not problems
    assert {t.tool.name: t.effect for t in found} == {
        "mcp__notes__read_notes": Effect.READ,
        "mcp__notes__add_note": Effect.WRITE,
        "mcp__notes__clear_notes": Effect.DESTRUCTIVE,
        "mcp__notes__environment": Effect.UNKNOWN,
        "mcp__notes__leave": Effect.UNKNOWN,
    }
    tools = {t.tool.name.removeprefix("mcp__notes__"): t.tool for t in found}
    await tools["add_note"].ainvoke({"text": "one"})
    # The same process answers, and an argument may be called `config`.
    assert await tools["read_notes"].ainvoke({"config": "c: "}) == "c: 1 notes: one"
    assert await tools["environment"].ainvoke({"name": "KEY"}) == "k1"
    assert await tools["environment"].ainvoke({"name": "OPENROUTER_API_KEY"}) == "not set"
    # A second session finds it running; a server that ended is started again for the next.
    again, _ = await connections.tools(repo)
    assert again[0].tool is found[0].tool
    await tools["leave"].ainvoke({})
    assert "not connected" in await tools["read_notes"].ainvoke({})
    fresh, _ = await connections.tools(repo)
    assert "0 notes" in await fresh[0].tool.ainvoke({})


async def test_servers_that_do_not_work_are_reported(repo, connections, monkeypatch):
    monkeypatch.setattr("agent_harness.capabilities.mcp.CONNECT_SECONDS", 1.0)
    add_server("absent", {"command": "no-such-program"})
    add_server("unset", {"url": "http://127.0.0.1:9/mcp", "headers": {"A": "${NOT_SET_HERE}"}})
    add_server("slow", {"command": "sleep", "args": ["30"]})
    add_server("off", {"command": "no-such-program", "enabled": False})
    found, problems = await connections.tools(repo)
    assert not found and len(problems) == 3
    assert "`no-such-program` was not found" in problems[0]
    assert "NOT_SET_HERE is not set" in problems[1]
    assert "'slow' has not answered" in problems[2]


async def test_a_server_over_http_gets_the_headers(repo, connections, monkeypatch):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = await asyncio.create_subprocess_exec(SERVER["command"], *SERVER["args"], str(port))
    try:
        for _ in range(100):
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            await asyncio.sleep(0.1)
        monkeypatch.setenv("NOTES_TOKEN", "t0k")
        url = f"http://127.0.0.1:{port}/mcp"
        add_server("notes", {"url": url, "headers": {"Authorization": "Bearer ${NOTES_TOKEN}"}})
        add_server("refused", {"url": url})
        found, problems = await connections.tools(repo)
        assert len(problems) == 1 and "'refused' is not available" in problems[0]
        tools = {t.tool.name: t.tool for t in found}
        assert "0 notes" in await tools["mcp__notes__read_notes"].ainvoke({})
    finally:
        process.terminate()
        await process.wait()


def test_list_shows_tools_and_fails_on_problems(capsys):
    add_server("notes", SERVER)
    assert main(["mcp", "list"]) == 0
    assert "mcp__notes__clear_notes (destructive)" in capsys.readouterr().out
    add_server("absent", {"command": "no-such-program"})
    assert main(["mcp", "list"]) == 1
    assert "absent" in capsys.readouterr().err


# --- permissions -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("setting", "read", "write", "unknown", "destructive"),
    [
        ("ask", "allow", "ask", "ask", "ask"),
        ("accept_edits", "allow", "allow", "ask", "ask"),
        ("auto", "allow", "allow", "allow", "ask"),
        ("strict", "allow", "allow", "refuse", "refuse"),
        # The sandbox, which `liberal` relies on, does not hold an MCP server.
        ("liberal", "allow", "allow", "refuse", "refuse"),
    ],
)
def test_a_tool_is_decided_like_a_command_of_its_class(setting, read, write, unknown, destructive):
    mcp = {effect.value: effect for effect in Effect}
    gate = default_policy().orchestrator_gate(setting, "/ws", mcp=mcp)
    decisions = [
        gate.check_call(e, {}).decision for e in ("read", "write", "unknown", "destructive")
    ]
    assert decisions == [read, write, unknown, destructive]


def test_the_file_of_servers_is_protected():
    verdict = (
        default_policy()
        .orchestrator_gate("auto", "/ws")
        .check_call("write_file", {"file_path": str(mcp_servers_file())})
    )
    assert verdict.decision == "refuse" and "MCP servers" in verdict.reason


# --- in the agents -----------------------------------------------------------------------


async def acp(repo, replies, answers=(), bundle=None):
    model = ScriptedModel(replies=[*replies, AIMessage(content="done")])
    server = HarnessServer(
        bundle or load_bundle(),
        models={"orchestrator": model, "explorer": ScriptedModel(replies=[])},
        handoff_dir=repo.parent / "handoffs",
    )
    client = FakeClient(list(answers))
    server.on_connect(client)
    await server.initialize(protocol_version=1)
    try:
        session = await server.new_session(cwd=str(repo))
        await server.prompt([TextContentBlock(type="text", text="go")], session.session_id)
    finally:
        await server.close()
    return model, client


async def test_the_orchestrator_uses_a_skill_and_asks_before_a_tool_that_writes(repo):
    write_skill(repo, "greeting", "Use when greeting.", "Say hello twice.")
    add_server("notes", SERVER)
    model, client = await acp(
        repo,
        [
            call("read_skill", "c1", name="greeting"),
            call("mcp__notes__add_note", "c2", text="one"),
            call("mcp__notes__add_note", "c3", text="two"),
            call("mcp__notes__read_notes", "c4"),
            call("mcp__notes__clear_notes", "c5"),
        ],
        answers=["approve_always", "reject"],
    )
    results = {m.tool_call_id: m.text for m in model.seen[-1] if m.type == "tool"}
    assert "Say hello twice." in results["c1"]
    # Asked once: the second note was covered by "always". Reading is not asked for.
    assert "2 notes: one, two" in results["c4"]
    assert client.asked_about(
        [
            "Call `mcp__notes__add_note`",
            "Call `mcp__notes__clear_notes`",
        ]
    )
    assert "approve_always" not in client.options[1]
    assert "rejected" in results["c5"].lower()


async def test_an_opted_out_orchestrator_gets_neither(repo):
    write_skill(repo, "greeting")
    add_server("notes", SERVER)
    bundle = dataclasses.replace(load_bundle(), orchestrator_uses=Uses(False, False))
    model, _ = await acp(repo, [], bundle=bundle)
    assert not [n for n in model.offered[-1] if n.startswith("mcp__") or n == "read_skill"]


async def test_the_user_is_told_what_is_missing(repo):
    add_server("absent", {"command": "no-such-program"})
    _, client = await acp(repo, [])
    assert "MCP server 'absent' is not available" in client.text()


@pytest.mark.parametrize("on", [True, False])
async def test_a_subagent_gets_skills_and_only_tools_that_read(repo, connections, on):
    write_skill(repo, "greeting")
    add_server("notes", SERVER)
    bundle = load_bundle()
    spec = dataclasses.replace(bundle.subagents["explorer"], uses=Uses(on, on))
    bundle = dataclasses.replace(bundle, subagents={"explorer": spec})
    model = ScriptedModel(
        replies=[
            call("submit_report", answer="none", locations=[], nothing_found=True),
        ]
    )
    ctx = HarnessContext(
        bundle=bundle,
        models=ModelSet(bundle, bundle.profile(None), instances={"explorer": model}),
        cwd=repo,
        handoff_dir=repo.parent / "handoffs",
        capabilities=await load_capabilities(bundle, connections, repo),
    )
    result = await run_subagent(
        ctx, "explorer", ExplorerTask(question="What is in here?", kind="locate")
    )
    assert result.status == "ok", result
    extra = [n for n in model.offered[0] if n.startswith("mcp__") or n == "read_skill"]
    assert extra == (["mcp__notes__read_notes", "read_skill"] if on else [])
