"""Signing in to MCP servers, against a real authorization server in a process of its own."""

import asyncio
import socket
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import httpx2
import pytest

from agent_harness.capabilities import McpConnections
from agent_harness.capabilities.command import login, logout
from agent_harness.capabilities.mcp import McpConfigError, add_server, load_servers, parse_server
from agent_harness.cli import main
from agent_harness.permissions import default_policy


@asynccontextmanager
async def running(*options):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    program = str(Path(__file__).with_name("oauth_server.py"))
    process = await asyncio.create_subprocess_exec(sys.executable, program, str(port), *options)
    try:
        for _ in range(100):
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    break
            await asyncio.sleep(0.1)
        yield f"http://127.0.0.1:{port}"
    finally:
        process.terminate()
        await process.wait()


@pytest.fixture
async def connections():
    opened = McpConnections()
    yield opened
    await opened.close()


async def browser(url):
    async with httpx2.AsyncClient(follow_redirects=True) as http:
        await http.get(url)


async def no_browser(url):
    raise AssertionError("no sign-in was expected")


async def test_sign_in_use_refresh_and_sign_out(
    tmp_path, connections, no_user_capabilities, capsys
):
    async with running() as url:
        add_server("private", {"url": f"{url}/mcp"})
        [server], _ = load_servers()
        # A session does not open a browser; it says what to do.
        found, problems = await connections.tools(tmp_path)
        assert not found and "`harness mcp login private`" in problems[0]

        assert await login(server, open_url=browser) == 0
        assert "Signed in to 'private': 1 tools" in capsys.readouterr().out
        [store] = (no_user_capabilities / "oauth").iterdir()
        assert store.stat().st_mode & 0o077 == 0

        [tool], problems = await connections.tools(tmp_path)
        assert not problems and await tool.tool.ainvoke({}) == "42"
        await asyncio.sleep(2.1)  # past the end of the access token
        assert await tool.tool.ainvoke({}) == "42"
        assert await login(server, open_url=no_browser) == 0
        assert "Already signed in" in capsys.readouterr().out

        assert await logout(server) == 0
        assert capsys.readouterr().out.strip() == "Signed out of 'private'."
        # The running session notices, and goes on once the user has signed in again.
        assert "`harness mcp login private`" in await tool.tool.ainvoke({})
        assert await login(server, open_url=browser) == 0
        assert await tool.tool.ainvoke({}) == "42"


async def test_a_client_registered_by_hand(tmp_path, connections, capsys):
    async with running("noregister") as url:
        add_server("private", {"url": f"{url}/mcp"})
        assert await login(load_servers()[0][0], open_url=no_browser) == 1
        assert f"--oauth-issuer {url}" in capsys.readouterr().err

        oauth = {"clientId": "by-hand", "issuer": url}
        add_server("private", {"url": f"{url}/mcp", "oauth": oauth})
        assert await login(load_servers()[0][0], open_url=browser) == 0, capsys.readouterr().err
        [tool], _ = await connections.tools(tmp_path)
        assert await tool.tool.ainvoke({}) == "42"


async def test_two_names_for_one_server_sign_in_separately(tmp_path, connections):
    async with running() as url:
        for name in ("work", "home"):
            add_server(name, {"url": f"{url}/mcp"})
        assert await login(load_servers()[0][0], open_url=browser) == 0
        found, problems = await connections.tools(tmp_path)
        assert [t.server for t in found] == ["work"]
        assert len(problems) == 1 and "login home" in problems[0]


@pytest.mark.parametrize(
    "entry",
    [
        {"command": "a", "oauth": {"scope": "x"}},
        {"url": "https://a", "oauth": {"clientId": "x"}},
        {"url": "https://a", "oauth": {"clientSecret": "x"}},
        {"url": "https://a", "oauth": "x"},
    ],
)
def test_invalid_oauth_entries(entry):
    with pytest.raises(McpConfigError):
        parse_server("x", entry)


def test_options_of_add_and_servers_without_a_sign_in():
    options = [
        "--oauth-client-id",
        "c",
        "--oauth-issuer",
        "https://i",
        "--oauth-callback-port",
        "9",
    ]
    assert main(["mcp", "add", "a", "--url", "https://x/mcp", *options]) == 0
    assert load_servers()[0][0].oauth == {
        "clientId": "c",
        "issuer": "https://i",
        "callbackPort": "9",
    }
    assert main(["mcp", "add", "local", "--", "sleep"]) == 0
    assert main(["mcp", "login", "local"]) == 2
    assert main(["mcp", "login", "missing"]) == 2
    assert main(["mcp", "remove", "a"]) == 0


def test_agents_do_not_get_to_see_the_tokens():
    store = str(Path.home() / ".config/agent-harness/oauth/oauth.sqlite3")
    gate = default_policy().orchestrator_gate("auto", "/ws")
    assert gate.check(f"cat {store}").decision == "ask"
    assert gate.check_call("read_file", {"file_path": store}).decision == "ask"
