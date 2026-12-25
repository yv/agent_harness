# Agent Harness

A research coding agent that speaks the Agent Client Protocol (ACP). An orchestrator model
delegates code exploration to a read-only `explorer` subagent on a cheaper model, which works
with ast-grep and ripgrep tools and returns a typed, evidence-backed result. Every model and
tool call is recorded locally with its cost, and the explorer can be benchmarked on its own.

The full design is in [SPEC.md](SPEC.md); its last section says what is built and what is not.

## Setup

Requires [uv](https://docs.astral.sh/uv/) and [ripgrep](https://github.com/BurntSushi/ripgrep).

```sh
uv sync
mkdir -p ~/.config/agent-harness
echo 'OPENROUTER_API_KEY=...' > ~/.config/agent-harness/env   # ANTHROPIC_API_KEY for the claude profile
```

A key already set in the environment takes precedence over that file.

## Use from an ACP client

The agent is a stdio ACP server. In the client, add a custom agent with:

- command: `/absolute/path/to/agent_harness/bin/harness-acp`
- arguments: none

The launcher exists because GUI apps start agents with a minimal `PATH`, where `uv` and `rg`
are often not found. Optional arguments: `--profile claude`, `--bundle DIR`.

In the client you get a **mode** selector (`Ask`, `Accept edits`, `Auto`) and a **model**
selector that switches profile, changing the orchestrator and subagent models together.

Shell commands are classified before they run (`read`, `write`, `destructive`, or `unknown`
when the tables cannot tell), and the mode decides what is asked:

| | `Ask` | `Accept edits` | `Auto` |
|---|---|---|---|
| file edits | ask | run | run |
| `read` commands (`grep`, `ls`, `git status`) | run | run | run |
| `write` commands (`mkdir`, `git commit`, `pytest`) | ask | run | run |
| `unknown` commands (`python -c`, `curl`) | ask | ask | run |
| `destructive` commands (`rm`, `git reset --hard`, a write outside the workspace and `/tmp`) | ask | ask | ask |

The tables are `src/agent_harness/permissions/commands.yaml` and `policy.yaml`. Your own
additions go in `~/.config/agent-harness/permissions.yaml` (`commands`, `runners`, and the
`orchestrator` columns `ask`, `accept_edits`, `auto`); they apply to interactive sessions
only. A change to one of these files by the agent is always asked for.
 Sessions are stored, so a chat can be reopened after a restart from
the folder it was started in.

## Use from the command line

```sh
uv run harness run "Why does the total go up with SAVE10?" --cwd path/to/repo --no-sandbox
uv run harness run --subagent explorer --kind edit_localization "..." --cwd path/to/repo
uv run harness trace list
uv run harness trace show <session-id-prefix> --events
uv run harness trace replay <handoff-id>        # rerun a subagent on a recorded task
```

`harness run` without `--subagent` runs the orchestrator. Nobody can be asked, so a
permissions setting takes the place of the mode: `strict` refuses `unknown` and `destructive`
commands and tells the model why; `liberal` runs and records them, and is offered only
inside a sandbox. The sandbox is not built yet, so for now the run stops unless you pass
`--no-sandbox`, which runs on your files under `strict`. File edits are not asked for.

## Benchmark the explorer

```sh
uv run harness eval loc --limit 10            # first 10 tasks of the dev split
uv run harness eval loc --split holdout --repeats 3 --parallel 8
uv run harness eval loc --profile claude --limit 10
uv run harness eval loc --resume experiments/<hash>/<run>
```

Each task is a SWE-bench Verified issue. The explorer is asked where the fix should go, and its
cited locations are scored against the files, functions and lines the reference patch changes.
No tests run, so there is no Docker. The first run downloads the dataset and clones the
repositories it needs into `~/.cache/agent-harness/`.

Results go to `experiments/<bundle-hash>/<run>/`: `scores.json`, `summary.md` with failures
grouped by cause, and each task's full trace.

## What is where

| Path | Content |
|---|---|
| `harness/` | The bundle: model profiles and prices, prompts, subagent settings, explorer strategies, tool descriptions. Edit these to change behaviour; every run is stamped with the bundle's hash |
| `src/agent_harness/contracts/` | Typed tasks and results |
| `src/agent_harness/runtime/` | Orchestrator, subagent runner, budget and loop guard |
| `src/agent_harness/subagents/explorer/` | Explorer: strategy selection, pre-passes, evidence check |
| `src/agent_harness/tools/code_search.py` | The eight search tools |
| `src/agent_harness/acp/` | ACP server, on top of `deepagents-acp` |
| `src/agent_harness/trace/` | Trace recorder and `trace` commands |
| `src/agent_harness/permissions/` | Permission policy for shell commands: classifier, command tables (`commands.yaml`), decisions per mode and subagent profiles (`policy.yaml`) |
| `src/agent_harness/eval/` | Benchmark runner, localization suite, experiment store |
| `proposals/` | One file per proposal, holding the reasoning and the state of the work; convention in [proposals/README.md](proposals/README.md) |
| `scripts/proposals_board.py` | Board over the proposals: `--check` lints them, `--serve` shows them on 127.0.0.1:8765, `--html PATH` writes one read-only page |

Traces are written to `~/.local/state/agent-harness/sessions/<session-id>/`: `meta.json`,
`events.jsonl` and, for ACP sessions, `acp.jsonl` with the raw protocol messages.

## Tests

```sh
uv run pytest
```

Tests use scripted models and need no API key or network.

## License

MIT, see `LICENSE`. The dependencies are installed, not copied into this repository, and keep their own licenses: MIT for
DeepAgents, LangChain and LangGraph, Apache 2.0 for the Agent Client Protocol SDK. Two indirect ones (`certifi`, `meteorjson`)
are under the MPL 2.0, which matters to whoever ships them along, for example in a container image.
