# Run your first task

Use a checkout of Agent Harness and a project you can inspect. The harness requires [uv](https://docs.astral.sh/uv/), [ripgrep](https://github.com/BurntSushi/ripgrep), and Python 3.12 or 3.13. uv can install Python for you. Local shell isolation uses Seatbelt on MacOS and Bubblewrap on Linux. See [troubleshooting](troubleshooting.md) for Linux setup.

From the Agent Harness checkout, install the project and create a private directory for its settings.

```sh
uv sync
mkdir -p ~/.config/agent-harness
chmod 700 ~/.config/agent-harness
```

Create or edit `~/.config/agent-harness/env` with your own [OpenRouter](https://openrouter.ai/) key. Keep the file readable only by you. You can also set `OPENROUTER_API_KEY` in the launch environment. An existing environment variable takes precedence over the file.

```sh
OPENROUTER_API_KEY=your-key-here
```

## In Verre

1. Install [Verre](https://github.com/EveningStudy/verre/releases).
2. In Verre, open **Settings → Agents → Custom ACP agents → Add agent**.
3. Enter **Agent Harness** as the name and the absolute path printed by `printf '%s\n' "$PWD/bin/harness-acp"` as the command. Clear the extra arguments field. The launcher supplies the `acp` subcommand.
4. Save the agent. Use **Add project** to select a checkout, then start a **New thread** with Agent Harness.
5. Select **Ask** and enter “Where are the command-line arguments parsed? Cite the relevant files.”

If you choose the Agent Harness checkout as the project, look for a reply pointing to `src/agent_harness/cli.py`. Verre shows the agent’s activity during the turn. If the agent fails to start, open the thread’s **Raw log** and see [troubleshooting](troubleshooting.md).

## In the terminal

From the Agent Harness checkout, run the same question and point `--cwd` at the project. Set `--cwd .` to try it on Agent Harness itself.

```sh
uv run harness run --permissions strict --cwd /path/to/project \
  "Where are the command-line arguments parsed? Cite the relevant files."
```

The result appears in the terminal. Use [the trace commands](../usage/traces.md) to inspect the run. The terminal runs without interactive approvals, so check the [headless permission settings](../access/modes.md#headless-runs) before using it for unattended work.
