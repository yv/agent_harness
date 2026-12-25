"""`harness mcp add | remove | list | login | logout`."""

from __future__ import annotations

import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from mcp.client.oauth import (
    AuthorizationRequiredError,
    Challenge,
    OAuthError,
    PreRegistrationRequiredError,
    authorize_in_browser,
)

from agent_harness.capabilities.mcp import (
    McpConfigError,
    McpConnections,
    Server,
    add_server,
    list_tools,
    load_servers,
    open_client,
    remove_server,
    user_auth,
)
from agent_harness.capabilities.oauth import find_error, registration_hint
from agent_harness.permissions import mcp_servers_file


def _pairs(values: list[str] | None, option: str) -> dict[str, str]:
    out = {}
    for value in values or []:
        name, sep, content = value.partition("=")
        if not sep or not name:
            raise McpConfigError(f"{option} takes NAME=VALUE")
        out[name] = content
    return out


def _entry(args: Any, program: list[str]) -> dict[str, Any]:
    """The `mcpServers` entry for the options of `mcp add`."""
    if bool(args.url) == bool(program):
        raise McpConfigError("give either --url URL or, after `--`, the command of the server")
    env = _pairs(args.env, "--env")
    headers = _pairs(args.header, "--header")
    options = {
        "clientId": args.oauth_client_id,
        "clientSecret": args.oauth_client_secret,
        "issuer": args.oauth_issuer,
        "callbackPort": args.oauth_callback_port,
        "scope": args.oauth_scope,
    }
    oauth = {key: value for key, value in options.items() if value is not None}
    if args.url:
        if env:
            raise McpConfigError("--env is for a server that is started by a command")
        if args.bearer_token_env_var:
            headers["Authorization"] = f"Bearer ${{{args.bearer_token_env_var}}}"
        return {
            "url": args.url,
            **({"headers": headers} if headers else {}),
            **({"oauth": oauth} if oauth else {}),
        }
    if headers or oauth or args.bearer_token_env_var:
        raise McpConfigError("headers, tokens and --oauth options are for a server with --url")
    return {"command": program[0], "args": program[1:], **({"env": env} if env else {})}


async def _list(cwd: Path) -> int:
    servers, _ = load_servers()
    connections = McpConnections()
    try:
        opened, problems = await connections.connect(cwd)
        for connection in opened:
            if not connection.connected:
                continue
            print(f"{connection.server.name}: {len(connection.tools)} tools")
            for tool in connection.tools:
                print(f"  {tool.tool.name} ({tool.effect.value})")
    finally:
        await connections.close()
    for server in servers:
        if not server.enabled:
            print(f"{server.name}: disabled")
    if not servers and not problems:
        print(f"No MCP servers in {mcp_servers_file()}. Add one with `harness mcp add`.")
    for problem in problems:
        print(f"harness: {problem}", file=sys.stderr)
    return 1 if problems else 0


def _server(name: str) -> Server:
    servers, problems = load_servers()
    server = next((s for s in servers if s.name == name), None)
    if server is None:
        raise McpConfigError("\n".join([f"no usable MCP server '{name}'", *problems]))
    return server


async def login(
    server: Server,
    scope: str | None = None,
    open_url: Callable[[str], Awaitable[Any]] | None = None,
) -> int:
    """Sign in to a server in the browser. `open_url` replaces the browser in tests."""
    auth = user_auth(server)
    if auth is None:
        raise McpConfigError(
            f"'{server.name}' is a program or has its own Authorization header; there is no sign-in"
        )
    try:
        if scope:
            params = {"error": "insufficient_scope", "scope": scope}
            challenge = Challenge(server_url=auth.server_url, params=params)
        else:
            # The server's refusal says where to sign in.
            try:
                async with open_client(server, ".") as client:
                    await list_tools(client)
                challenge = None
            except Exception as exc:
                required = find_error(exc, AuthorizationRequiredError)
                if required is None:
                    raise
                challenge = required.challenge
            else:
                if (await auth.status()).state == "authorized":
                    print(f"Already signed in to '{server.name}'. `harness mcp logout` ends that.")
                    return 0
        await authorize_in_browser(auth, challenge, open_url=open_url)
        async with open_client(server, ".") as client:
            tools = await list_tools(client)
    except Exception as exc:  # noqa: BLE001 - whatever a remote server does is only reported
        unregistered = find_error(exc, PreRegistrationRequiredError)
        cause = find_error(exc, OAuthError) or exc
        text = registration_hint(server.name, unregistered) if unregistered else str(cause)
        print(f"harness: {text or type(cause).__name__}", file=sys.stderr)
        return 1
    print(f"Signed in to '{server.name}': {len(tools)} tools")
    return 0


async def logout(server: Server) -> int:
    auth = user_auth(server)
    if auth is None or await auth.get_tokens() is None:
        print(f"Not signed in to '{server.name}'")
        return 0
    revoked = await auth.delete_tokens()
    note = "" if revoked else " The server was not told, so the old token works until it expires."
    print(f"Signed out of '{server.name}'.{note}")
    return 0


async def mcp_command(args: Any, program: list[str]) -> int:
    try:
        if args.mcp_command == "add":
            replaced = add_server(args.name, _entry(args, program))
            print(f"{'Replaced' if replaced else 'Added'} '{args.name}' in {mcp_servers_file()}")
            if args.url and not args.bearer_token_env_var:
                print(f"If it needs a sign-in: harness mcp login {args.name}")
            return 0
        if args.mcp_command == "remove":
            # Its tokens cannot be found without the entry, so they go first.
            known = next((s for s in load_servers()[0] if s.name == args.name and s.url), None)
            if known is not None:
                try:
                    await logout(known)
                except (McpConfigError, OAuthError) as exc:
                    print(f"harness: not signed out: {exc}", file=sys.stderr)
            if not remove_server(args.name):
                print(f"harness: no MCP server '{args.name}'", file=sys.stderr)
                return 1
            print(f"Removed '{args.name}'")
            return 0
        if args.mcp_command == "login":
            return await login(_server(args.name), args.scope)
        if args.mcp_command == "logout":
            return await logout(_server(args.name))
        return await _list(Path(args.cwd).expanduser().resolve())
    except (McpConfigError, OAuthError) as exc:
        print(f"harness: {exc}", file=sys.stderr)
        return 2
