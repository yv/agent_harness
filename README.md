# Agent Harness

Agent Harness is a research coding agent that speaks the Agent Client Protocol (ACP). Its orchestrator delegates code search to a read-only explorer and focused edits to a worker with a fixed set of writable files. The harness records local traces and costs, and uses an operating-system sandbox or a container to confine shell commands.

## Set up

From this checkout, with [uv](https://docs.astral.sh/uv/) and [ripgrep](https://github.com/BurntSushi/ripgrep) installed:

```sh
uv sync
mkdir -p ~/.config/agent-harness
chmod 700 ~/.config/agent-harness
```

Save your OpenRouter key as `OPENROUTER_API_KEY=...` in `~/.config/agent-harness/env` and keep that file private. You can also set the variable in the launch environment.

## First run in Verre

1. Install [Verre](https://github.com/EveningStudy/verre/releases).
2. In **Settings → Agents → Custom ACP agents**, choose **Add agent**. Name it **Agent Harness**, set the command to the absolute path printed by `printf '%s\n' "$PWD/bin/harness-acp"`, and clear the extra arguments.
3. Save, add a project, and start a **New thread** with Agent Harness in **Ask** mode.
4. Try “Where are the command-line arguments parsed? Cite the relevant files.” On this checkout the reply should point to `src/agent_harness/cli.py`.

If the agent fails to start, open the thread's **Raw log** and check the [startup guide](docs/start/troubleshooting.md).

## First run in the terminal

From this checkout, set `--cwd` to the project you want to inspect. Use `--cwd .` to try it here.

```sh
uv run harness run --permissions strict --cwd /path/to/project \
  "Where are the command-line arguments parsed? Cite the relevant files."
```

The response prints in the terminal. Local shell isolation uses Seatbelt on MacOS or Bubblewrap on Linux. See [local sandbox setup](docs/start/troubleshooting.md#local-sandbox-setup) if the run reports that it cannot start a sandbox.

## Documentation

- [Choose a permission mode](docs/access/modes.md) and [set project scope](docs/access/scope.md), also with a [settings window](apps/settings/README.md)
- [Run in a container](docs/access/containers.md)
- [Documentation index](docs/index.md) and [development guide](docs/contribute/development.md)
- [Design specification](SPEC.md) and [MIT license](LICENSE)
