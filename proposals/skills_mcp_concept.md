---
title: Skills and MCP servers from a common place
kind: concept
status: done
created: 2026-12-25
updated: 2026-12-25
related: [implementation_stages.md, shell_permissions_concept.md]
---
# Skills and MCP servers from a common place

Status: done; built and merged into `main` on 2026-12-25 (pull request #2). Tested with scripted models, a local MCP server over stdio and HTTP, and a local
authorization server; signed in to a public OAuth server (2026-12-25); not yet run with a live model.

## What was asked for

The agents should use the skills and MCP servers the user has installed, from the place that Codex or Pi reads if that is
portable between agents, and otherwise with a command to add an MCP server. The bundle's YAML can opt out for the
orchestrator, for all subagents, and for specific subagents.

## What is portable

Checked against Codex 0.179 and Pi 1.5:

| | Codex | Pi | Common |
|---|---|---|---|
| Skills of the user | `~/.agents/skills` | `~/.agents/skills` | yes |
| Skills of a project | `.agents/skills`, from the working directory up to the repository root | the same | yes |
| MCP servers | `[mcp_servers.*]` in `~/.codex/config.toml` | `mcpServers` in `~/.pi/agent/mcp.json` | no: other file, other format |

So skills are read from the common directories, and MCP servers from a file of our own, `~/.config/agent-harness/mcp.json`,
which `harness mcp add | remove | list` manages. Its format is that of Pi, Claude and Cursor, so entries can be copied.

## Skills [done]

- The nearest skill of a name counts: working directory, then up to the repository root, then home. Skills with
  `disable-model-invocation` are left out, as there is no command to call them by.
- Agents load them with a `read_skill` tool, whose description lists names and descriptions. deepagents has a skills
  middleware, but it needs a general `read_file` tool, which the explorer does not have.
- `read_skill` stays in the directory of the skill, and does not show credential files.

## MCP servers [done]

- Tools are called `mcp__<server>__<tool>`. A server runs once per workspace for as long as the harness process, so it
  can keep state (a browser, a database connection).
- A session waits up to 15 seconds for its servers. What does not work is told to the user at the first prompt, and the
  session goes on without it.
- **Permissions.** What a server declares about a tool (`readOnlyHint`, `destructiveHint`) gives it a class, and the
  policy table for shell commands decides: `read`, `write`, `destructive`, or `unknown` without a declaration. The
  declarations are taken on trust, as the user chose the server. A server runs outside the sandbox, so `liberal`
  decides like `strict`.
- **Subagents** only get tools that are declared read-only, because nobody can be asked about their calls.
- **Projects** cannot bring servers: an entry is a program that would be started on opening a repository. The file is
  protected like the policy files, so an agent cannot add a server without a question.
- Servers do not see the harness's API keys, only a basic environment and what their entry sets. `${VARIABLE}` in an entry
  is filled in from the environment or `~/.config/agent-harness/env`.

## Opt-outs [done]

`skills` and `mcp`, both `true` unless set, in three places: `orchestrator` and `subagent_defaults` in `harness.yaml`, and
each `subagent.yaml`, which takes precedence over the defaults. A server that no agent uses is not started. Eval runs
have neither, whatever the bundle says: results would depend on the machine.

The explorer has `mcp: false` (decided by the user on 2026-12-25): the tools would be in the prompt of each of its calls and
do not help with exploring code.

## OAuth for remote servers [done]

Asked for by the user on 2026-12-25. As built:

- `harness mcp login NAME` signs in with the browser and a callback on this machine; `logout` deletes and revokes the
  tokens, and `remove` does so too. The MCP SDK does the protocol: discovery, PKCE, registration of the client, refresh.
- A session never opens a browser. It reports a server without a valid sign-in, and tells the model the same if a sign-in
  ends during the session. Processes share the tokens, so a new sign-in reaches a server that a session had connected.
- Tokens are in `~/.config/agent-harness/oauth/oauth.sqlite3`, unencrypted and readable by the user only, as a key would have
  to lie next to them. The file is on the list of credential files.
- Two entries for one URL sign in separately, for two accounts.
- A client that was registered by hand needs its `issuer` in the entry. Pi does without; the SDK asks for it so that a
  server cannot send the client's secret to an authorization server of its choice.
- Not built: signing in from a machine without a browser, by pasting the redirected URL.
