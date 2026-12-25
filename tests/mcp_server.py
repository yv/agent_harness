"""A small MCP server for the tests: over stdio, or with a port as argument over HTTP."""

import os
import sys

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

server = MCPServer("notes")
notes: list[str] = []


@server.tool(annotations=ToolAnnotations(read_only_hint=True))
def read_notes(config: str = "") -> str:
    """Show the notes. `config` is named like a parameter of LangChain's tools."""
    return f"{config}{len(notes)} notes: {', '.join(notes)}"


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False))
def add_note(text: str) -> str:
    """Add a note."""
    notes.append(text)
    return "added"


@server.tool(annotations=ToolAnnotations(read_only_hint=False, destructive_hint=True))
def clear_notes() -> str:
    """Delete all notes."""
    notes.clear()
    return "cleared"


@server.tool()
def environment(name: str) -> str:
    """The value of an environment variable of the server."""
    return os.environ.get(name, "not set")


@server.tool()
def leave() -> str:
    """End the server."""
    os._exit(1)


def with_token(app):
    """Answers only requests that carry the token."""

    async def checked(scope, receive, send):
        if scope["type"] == "http" and (b"authorization", b"Bearer t0k") not in scope["headers"]:
            await send({"type": "http.response.start", "status": 403, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return
        await app(scope, receive, send)

    return checked


if __name__ == "__main__":
    if len(sys.argv) > 1:
        app = with_token(server.streamable_http_app())
        uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="error")
    else:
        server.run("stdio")
