# Use skills, MCP, and web tools

## Skills

Place skills in `~/.agents/skills` or the project’s `.agents/skills`. The agent sees a skill’s name and description and can load its instructions when relevant. Reopen the session after adding or editing a skill.

## MCP servers

Use `harness mcp add` for a stdio command or an HTTP endpoint. The harness stores server settings in `~/.config/agent-harness/mcp.json` with an `mcpServers` mapping. A value such as `${DOCS_TOKEN}` can refer to an environment variable or a variable in the harness env file.

```sh
uv run harness mcp add files -- npx -y @modelcontextprotocol/server-filesystem ~/notes
uv run harness mcp add docs --url https://example.com/mcp --bearer-token-env-var DOCS_TOKEN
uv run harness mcp list
```

`mcp list` connects to configured servers and shows their tools. For an OAuth server, run `uv run harness mcp login docs` to sign in through your browser. `mcp logout docs` removes local tokens and requests server-side revocation where supported. For manually registered clients, see `harness mcp add --help` for the issuer, client ID, secret, and callback options. OAuth tokens are stored unencrypted in the user-only harness OAuth directory.

Servers run outside the shell sandbox. Check the server's own access and the tool's annotations when registering it. Read-only MCP tools can run without an approval. Tools declared as writing, destructive, or unknown follow the applicable permission setting. Subagents only get read-only tools, and the bundled explorer disables MCP. Use `skills: false` or `mcp: false` on the orchestrator, subagent defaults, or an individual subagent to opt out. The benchmark runner disables both.

## Web search and page reading

Add an [Exa](https://exa.ai/) key as `EXA_API_KEY` in the user's env file to enable `web_search` and `web_fetch`. Exa fetches the pages remotely, and the requests count toward the trace and applicable budgets. The local shell’s `--network` setting applies to shell commands. The benchmark runner excludes web tools.
