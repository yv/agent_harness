# Agent Harness

A research coding agent that speaks the Agent Client Protocol (ACP). An orchestrator model
delegates code exploration to a read-only `explorer` subagent with ast-grep and ripgrep tools.
Every model and tool call is recorded locally. The full design is in [SPEC.md](SPEC.md); this
is the first runnable slice of it.

## Setup

Requires [uv](https://docs.astral.sh/uv/) and [ripgrep](https://github.com/BurntSushi/ripgrep).

```sh
uv sync
mkdir -p ~/.config/agent-harness
echo 'OPENROUTER_API_KEY=...' > ~/.config/agent-harness/env   # ANTHROPIC_API_KEY for the claude profile
```

A key already set in the environment the client starts the agent with takes precedence over
that file.

## Connecting a client

The agent is a stdio ACP server. In any ACP client, add a custom agent with:

- command: `/absolute/path/to/agent_harness/bin/harness-acp`
- arguments: none

The launcher exists because GUI apps start agents with a minimal `PATH`, where `uv` and `rg`
are often not found. If you start the agent some other way, pass each argument as a separate
entry (`run`, `--project`, `/path`, `harness`, `acp`), not as one string.

Optional arguments: `--profile claude` to start on another model profile, `--bundle DIR` to
use another bundle directory.

In the client you get:

- a **mode** selector: `Ask` (approve edits and shell commands), `Accept edits`, `Auto`;
- a **model** selector that switches profile, which changes the orchestrator and subagent
  models together.

## What is where

| Path | Content |
|---|---|
| `harness/` | The bundle: model profiles and prompts. Edit these to change behaviour |
| `src/agent_harness/agent.py` | Builds the orchestrator and explorer |
| `src/agent_harness/tools/code_search.py` | Explorer tools: `outline`, `find_symbol`, `search_pattern`, `search_text`, `read_span` |
| `src/agent_harness/acp_server.py` | ACP server, on top of `deepagents-acp` |
| `src/agent_harness/trace.py` | Trace recorder |

Traces are written to `~/.local/state/agent-harness/sessions/<start-time>-<pid>/`:
`meta.json` (bundle hash, profiles) and `events.jsonl` (one line per model or tool call
start and end, with `run_id` and `parent_run_id` linking subagent activity to the
orchestrator).

Sessions are stored in `~/.local/state/agent-harness/sessions.db`, so a client can reopen a
past chat after a restart, from the folder it was started in.

## Tests

```sh
uv run pytest
```

Tests use scripted models and need no API key or network.
