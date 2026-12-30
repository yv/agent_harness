# CLI reference

Run commands as `uv run harness ...` from the Agent Harness checkout. Use `harness --help` for the installed list and `harness COMMAND --help` for its flags. Each individual subcommand also accepts `--help`.

| Command | Purpose and options |
| --- | --- |
| `harness acp` | Serves ACP over stdio. The launcher supplies this command. Supports `--bundle`, `--profile`, `--scope`, and the container selectors. |
| `harness run TASK` | Runs one task. `--cwd` defaults to the current directory. Use `@FILE` for the prompt, `--subagent explorer` for direct exploration, `--kind` for the explorer task kind (default `locate`), or `--json` for structured output. `--permissions strict\|liberal` controls headless approvals. |
| `harness scope show` | Prints effective scope and its sources. Options include `--cwd`, `--scope`, and `--json`. |
| `harness scope check COMMAND` | Evaluates a shell command without running it. Takes the same workspace and output options as `show`, and `--mode` (default `accept_edits`). Pass the whole command as one argument. |
| `harness trace list\|show\|permissions\|scrub\|replay` | Lists sessions, inspects events, re-evaluates permissions, cleans older traces, or runs a recorded handoff again. See [trace examples](../usage/traces.md). |
| `harness mcp add\|list\|login\|logout\|remove` | Configures MCP servers, connects to inspect tools, and manages sign-in. See [MCP configuration](../usage/capabilities.md#mcp-servers). |
| `harness plugin list\|show\|check\|build` | Lists CLI plugins, inspects permissions, checks examples, or compiles a plugin. See [plugin development](../usage/plugins.md). |
| `harness eval loc` | Runs the localization benchmark. See the [benchmark workflow](../contribute/benchmarks.md) for options and artifacts. |

Use `--bundle DIR` and `--profile NAME` with `acp`, `run`, `eval`, or `trace replay` to select the bundle and its model set. The packaged default bundle is the checkout’s `harness/` directory. `run`, `eval`, and `trace replay` take repeated `--role-model ROLE=provider:model` overrides.

## Execution options

- With `acp` or `run`, pass `--container` to select the configured container, or choose one of `--container-image IMAGE`, `--compose-file PATH`, or `--devcontainer PATH`. Use `--container-service NAME` to select the app service and `--container-runtime auto|docker|podman` to select a runtime.
- With an image-based `run`, `--copy-workspace` uses a disposable checkout copy.
- With a local `run`, `--network` enables sandboxed shell network access, and `--no-sandbox` runs under `strict` without operating-system shell confinement. See [headless permissions](../access/modes.md#headless-runs).
- With `eval loc`, `--container-image` creates an isolated read-only checkout copy per task. The benchmark supports `--container-runtime` with an image.

`--scope FILE` with `run`, `acp`, or `scope` selects the user scope input for that command. Workspace and governance layers still apply.
