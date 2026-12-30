# Other ACP clients and the terminal

Agent Harness speaks ACP over stdio. In an ACP client, register the absolute path to `bin/harness-acp` in the harness checkout. The client supplies the project's working directory. The launcher starts `harness acp` and adds common tool directories to the GUI app's `PATH`. Use `--profile NAME`, `--bundle DIR`, or [container options](../access/containers.md) as launcher arguments when needed.

An ACP client can expose the agent’s mode and model selectors, session plan, context use, and cost. Clients that support ACP subagent sessions can display the explorer and worker as linked child sessions. Other clients can display their summaries in the tool call.

Use `harness run` for a single task without a client. Run it from the harness checkout and pass `--cwd` to select the project. `--json` returns the structured result, and a task argument of `@FILE` reads the prompt from a file.

To ask the explorer directly for locations:

```sh
uv run harness run --subagent explorer --cwd /path/to/project \
  "Where does this project parse command-line arguments?"
```

The [CLI reference](../reference/cli.md) lists the available entry points. See [headless permissions](../access/modes.md#headless-runs) for the differences in approvals and sandbox behavior.
