"""MCP servers: the user's configuration of them, their connections and their tools.

`~/.config/agent-harness/mcp.json` has the `mcpServers` format of Pi, Claude and Cursor, so an
entry can be copied from there. `harness mcp add` and `remove` edit it. Only this file of the
user is read, never one in a repository, because an entry is a program that gets started.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import httpx2
from langchain_core.tools import BaseTool, ToolException
from mcp import Client, StdioServerParameters, types
from mcp.client.oauth import UserAuth
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import ConnectionClosedError

from agent_harness.capabilities.oauth import server_auth, sign_in_hint
from agent_harness.permissions import Effect, mcp_servers_file

log = logging.getLogger(__name__)

# How long a session waits for its servers to connect.
CONNECT_SECONDS = 15.0
_CLOSE_SECONDS = 5.0
_CALL_SECONDS = 60.0
# The longest tool name that model providers take.
_MAX_NAME = 64
_NAME = re.compile(r"[A-Za-z0-9_-]+")
_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_TYPES = {"stdio": "command", "http": "url", "streamable-http": "url"}


class McpConfigError(ValueError):
    """The file of MCP servers, or an entry in it, is not valid."""


# --- configuration -----------------------------------------------------------------------


@dataclass(frozen=True)
class Server:
    """One entry of `mcpServers`. Values may still contain `${VARIABLE}`."""

    name: str
    command: str = ""
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    cwd: str = ""
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    oauth: dict[str, str] = field(default_factory=dict)
    timeout: float = _CALL_SECONDS
    enabled: bool = True


def _strings(entry: dict[str, Any], key: str) -> dict[str, str]:
    value = entry.get(key) or {}
    if not isinstance(value, dict) or not all(isinstance(v, str) for v in value.values()):
        raise McpConfigError(f"'{key}' must map names to strings")
    return dict(value)


def _oauth(entry: dict[str, Any]) -> dict[str, str]:
    """The `oauth` object: `scope`, `callbackPort`, `clientName`, and for a client that was
    registered by hand `clientId`, `issuer`, `clientSecret` and `callbackUrl`."""
    value = entry.get("oauth") or {}
    if isinstance(value, dict) and type(value.get("callbackPort")) is int:
        value = {**value, "callbackPort": str(value["callbackPort"])}
    options = _strings({"oauth": value}, "oauth")
    if options and not entry.get("url"):
        raise McpConfigError("'oauth' is for a server with a 'url'")
    if options.get("clientId") and not options.get("issuer"):
        raise McpConfigError(
            "'oauth' with a 'clientId' needs the 'issuer', the address of the authorization "
            "server that the client is registered with"
        )
    for key in ("issuer", "clientSecret", "callbackUrl"):
        if options.get(key) and not options.get("clientId"):
            raise McpConfigError(f"'{key}' in 'oauth' needs a 'clientId'")
    return options


def parse_server(name: str, entry: Any) -> Server:
    """Check one entry. Keys that only other clients know are ignored."""
    if not _NAME.fullmatch(name):
        raise McpConfigError("a name has only letters, digits, '_' and '-'")
    if not isinstance(entry, dict):
        raise McpConfigError("must be an object")
    command, url, cwd = (entry.get(key) or "" for key in ("command", "url", "cwd"))
    if not all(isinstance(value, str) for value in (command, url, cwd)):
        raise McpConfigError("'command', 'url' and 'cwd' must be strings")
    if bool(command) == bool(url):
        raise McpConfigError("needs either 'command' or 'url'")
    kind = entry.get("type")
    if kind is not None and _TYPES.get(kind) != ("command" if command else "url"):
        raise McpConfigError(f"type '{kind}' is not supported, or does not fit the entry")
    args = entry.get("args") or []
    if not isinstance(args, list) or not all(isinstance(arg, str) for arg in args):
        raise McpConfigError("'args' must be a list of strings")
    timeout = entry.get("timeout", _CALL_SECONDS)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        raise McpConfigError("'timeout' must be a number of seconds")
    return Server(
        name=name,
        command=command,
        args=tuple(args),
        env=_strings(entry, "env"),
        cwd=cwd,
        url=url,
        headers=_strings(entry, "headers"),
        oauth=_oauth(entry),
        timeout=float(timeout),
        enabled=entry.get("enabled", True) is not False,
    )


def _read(file: Path) -> dict[str, Any]:
    if not file.exists():
        return {}
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise McpConfigError(f"{file}: {exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("mcpServers", {}), dict):
        raise McpConfigError(f"{file}: must be an object with an object 'mcpServers'")
    return data


def _write(file: Path, data: dict[str, Any]) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    # The file behind a link, as in a directory of dotfiles.
    file = Path(os.path.realpath(file))
    # Not readable for others: entries may hold keys.
    temporary = file.with_name(f".{file.name}.{os.getpid()}")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as out:
        out.write(json.dumps(data, indent=2) + "\n")
    os.replace(temporary, file)


def load_servers() -> tuple[list[Server], list[str]]:
    """The configured servers, and what is wrong with entries that cannot be used."""
    file = mcp_servers_file()
    try:
        entries = _read(file).get("mcpServers", {})
    except McpConfigError as exc:
        return [], [f"MCP servers are not used: {exc}"]
    servers, problems = [], []
    for name, entry in entries.items():
        try:
            servers.append(parse_server(name, entry))
        except McpConfigError as exc:
            problems.append(f"MCP server '{name}' in {file} is not used: {exc}")
    return servers, problems


def add_server(name: str, entry: dict[str, Any]) -> bool:
    """Write an entry to the user's file. True if it replaced one of that name."""
    parse_server(name, entry)
    data = _read(mcp_servers_file())
    servers = data.setdefault("mcpServers", {})
    replaced = name in servers
    servers[name] = entry
    _write(mcp_servers_file(), data)
    return replaced


def remove_server(name: str) -> bool:
    """Delete an entry. False if there is none."""
    data = _read(mcp_servers_file())
    if name not in data.get("mcpServers", {}):
        return False
    del data["mcpServers"][name]
    _write(mcp_servers_file(), data)
    return True


def _expand(value: str) -> str:
    def variable(match: re.Match[str]) -> str:
        if match[1] not in os.environ:
            raise McpConfigError(f"the environment variable {match[1]} is not set")
        return os.environ[match[1]]

    return _VARIABLE.sub(variable, value)


def _home(value: str) -> str:
    return str(Path(value).expanduser()) if value.startswith("~/") else value


# --- connections -------------------------------------------------------------------------


@dataclass(frozen=True)
class McpTool:
    """A server's tool as the agents get it, with its class for the permission policy."""

    tool: BaseTool
    effect: Effect
    server: str


def tool_effect(annotations: types.ToolAnnotations | None) -> Effect:
    """The class of a tool by what its server declares; `unknown` if it does not say."""
    if annotations is None:
        return Effect.UNKNOWN
    if annotations.read_only_hint:
        return Effect.READ
    if annotations.destructive_hint is None:
        return Effect.UNKNOWN
    return Effect.DESTRUCTIVE if annotations.destructive_hint else Effect.WRITE


def tool_name(server: str, tool: str) -> str:
    name = re.sub(r"[^A-Za-z0-9_-]", "_", f"mcp__{server}__{tool}")
    if len(name) <= _MAX_NAME:
        return name
    digest = hashlib.sha256(f"{server} {tool}".encode()).hexdigest()[:8]
    return f"{name[: _MAX_NAME - 9]}_{digest}"


def _text(result: types.CallToolResult) -> str:
    """A result as text, which is what every model takes."""
    parts = []
    for block in result.content:
        if isinstance(block, types.TextContent):
            parts.append(block.text)
        elif isinstance(block, types.EmbeddedResource) and isinstance(
            block.resource, types.TextResourceContents
        ):
            parts.append(block.resource.text)
        elif isinstance(block, types.ResourceLink):
            parts.append(f"[resource {block.uri}]")
        else:
            parts.append(f"[{block.type} content is not shown]")
    if not parts and result.structured_content is not None:
        parts.append(json.dumps(result.structured_content, ensure_ascii=False))
    return "\n".join(parts) or "[no output]"


def _reason(exc: BaseException) -> str:
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return " ".join(f"{type(exc).__name__}: {exc}".split())[:300]


@asynccontextmanager
async def open_client(server: Server, cwd: str, path: str = "") -> AsyncIterator[Client]:
    """Connect to a server. `path` is the `PATH` that a program is started with."""
    if server.url:
        headers = {name: _expand(value) for name, value in server.headers.items()}
        async with (
            httpx2.AsyncClient(
                headers=headers,
                auth=user_auth(server),
                timeout=httpx2.Timeout(30.0, read=300.0),
            ) as http,
            Client(
                streamable_http_client(
                    _expand(server.url), http_client=http, keep_open_on_network_error=True
                ),
                read_timeout_seconds=server.timeout,
            ) as client,
        ):
            yield client
        return
    env = {name: _expand(value) for name, value in server.env.items()}
    if path:
        env.setdefault("PATH", path)
    command = _home(server.command)
    program = shutil.which(command, path=env.get("PATH"))
    if program is None:
        raise McpConfigError(f"the program `{command}` was not found")
    parameters = StdioServerParameters(
        command=program,
        args=[_home(arg) for arg in server.args],
        env=env,
        cwd=Path(cwd) / _home(server.cwd),
    )
    async with Client(parameters, read_timeout_seconds=server.timeout) as client:
        yield client


def user_auth(server: Server) -> UserAuth | None:
    """The user's sign-in to a server. None for a program, and where the entry has its own
    `Authorization` header."""
    if not server.url or any(name.lower() == "authorization" for name in server.headers):
        return None
    options = {name: _expand(value) for name, value in server.oauth.items()}
    try:
        return server_auth(server.name, _expand(server.url), options)
    except ValueError as exc:
        raise McpConfigError(f"'oauth': {exc}") from exc


async def list_tools(client: Client) -> list[types.Tool]:
    tools: list[types.Tool] = []
    cursor = None
    while True:
        page = await client.list_tools(cursor=cursor)
        tools += page.tools
        cursor = page.next_cursor
        if cursor is None:
            return tools


class _RemoteTool(BaseTool):
    """Passes a call on. Not a `StructuredTool`, which fails on arguments named like its own
    parameters (`config`)."""

    call: Callable[[dict[str, Any]], Awaitable[str]]

    def _run(self, /, **arguments: Any) -> str:
        raise NotImplementedError("MCP tools are asynchronous")

    async def _arun(self, /, **arguments: Any) -> str:
        return await self.call(arguments)


class Connection:
    """A server that runs for as long as the harness does.

    One task opens and closes the client, as the SDK requires; calls come from any task.
    """

    def __init__(self, server: Server, cwd: str, path: str) -> None:
        self.server = server
        self.error: str | None = None
        self.tools: tuple[McpTool, ...] = ()
        self._cwd = cwd
        self._path = path
        self._client: Client | None = None
        self._stop = asyncio.Event()
        self._ready = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name=f"mcp:{server.name}")

    @property
    def usable(self) -> bool:
        """Connected, or still trying."""
        return self.error is None

    @property
    def connected(self) -> bool:
        return self._client is not None

    async def wait(self, seconds: float) -> bool:
        """Whether the server answered in that time, with its tools or with an error."""
        try:
            await asyncio.wait_for(self._ready.wait(), seconds)
        except TimeoutError:
            return False
        return True

    async def _run(self) -> None:
        try:
            async with open_client(self.server, self._cwd, self._path) as client:
                self.tools = await self._list(client)
                self._client = client
                self._ready.set()
                await self._stop.wait()
        except Exception as exc:  # noqa: BLE001 - a broken server must not stop the session
            self.error = sign_in_hint(self.server.name, exc) or _reason(exc)
            log.warning("MCP server %s: %s", self.server.name, self.error)
        finally:
            self._client = None
            self.error = self.error or "closed"
            self._ready.set()

    async def _list(self, client: Client) -> tuple[McpTool, ...]:
        found: dict[str, McpTool] = {}
        for tool in await list_tools(client):
            wrapped = self._wrap(tool)
            if wrapped.tool.name in found:
                log.warning("MCP server %s: two tools %s", self.server.name, wrapped.tool.name)
                continue
            found[wrapped.tool.name] = wrapped
        return tuple(found.values())

    def _wrap(self, tool: types.Tool) -> McpTool:
        wrapped = _RemoteTool(
            name=tool_name(self.server.name, tool.name),
            description=tool.description or tool.title or tool.name,
            args_schema={"properties": {}, **tool.input_schema},
            call=partial(self._call, tool.name),
            handle_tool_error=True,
        )
        return McpTool(wrapped, tool_effect(tool.annotations), self.server.name)

    async def _call(self, name: str, arguments: dict[str, Any]) -> str:
        if self._client is None:
            raise ToolException(f"The MCP server '{self.server.name}' is not connected.")
        try:
            result = await self._client.call_tool(name, arguments)
        except Exception as exc:
            if isinstance(exc, ConnectionClosedError) and not self.server.url:
                # The program has ended. The next session starts it again.
                self.error = "the connection was lost"
                self._client = None
                self._stop.set()
            hint = sign_in_hint(self.server.name, exc)
            reason = f"Not run by the MCP server: {hint}." if hint else _reason(exc)
            raise ToolException(reason) from exc
        if result.is_error:
            raise ToolException(_text(result))
        return _text(result)

    async def close(self) -> None:
        self._stop.set()
        if not self._ready.is_set():
            self._task.cancel()
        _, pending = await asyncio.wait({self._task}, timeout=_CLOSE_SECONDS)
        for task in pending:
            task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)


class McpConnections:
    """The servers that this process runs, each once per workspace."""

    def __init__(self) -> None:
        # A changed entry gets a new connection. The old one stays: a session may still use it.
        self._open: dict[tuple[str, str, str], Connection] = {}

    def _connection(self, server: Server, cwd: str, path: str) -> Connection:
        key = (cwd, path, repr(server))
        known = self._open.get(key)
        if known is None or not known.usable:
            known = self._open[key] = Connection(server, cwd, path)
        return known

    async def connect(
        self, cwd: Path | str, *, path: str = ""
    ) -> tuple[list[Connection], list[str]]:
        """Start the enabled servers, or find them running, and wait for them for a while."""
        servers, problems = load_servers()
        connections = [self._connection(s, str(cwd), path) for s in servers if s.enabled]
        answered = await asyncio.gather(*(c.wait(CONNECT_SECONDS) for c in connections))
        for connection, done in zip(connections, answered, strict=True):
            name = connection.server.name
            if not done:
                problems.append(
                    f"MCP server '{name}' has not answered after {CONNECT_SECONDS:.0f} s. It goes "
                    "on starting; a session that is opened later gets its tools."
                )
            elif connection.error:
                problems.append(f"MCP server '{name}' is not available: {connection.error}")
        return connections, problems

    async def tools(
        self, cwd: Path | str, *, path: str = ""
    ) -> tuple[tuple[McpTool, ...], list[str]]:
        """The tools of all enabled servers, and what the user should know about the others."""
        connections, problems = await self.connect(cwd, path=path)
        tools: dict[str, McpTool] = {}
        for connection in connections:
            for tool in connection.tools if connection.usable else ():
                if tools.setdefault(tool.tool.name, tool) is not tool:
                    problems.append(
                        f"The tool '{tool.tool.name}' of MCP server '{tool.server}' is not used: "
                        "another server has one of that name."
                    )
        return tuple(tools.values()), problems

    async def close(self) -> None:
        connections, self._open = list(self._open.values()), {}
        await asyncio.gather(*(c.close() for c in connections))
