# Inspect a run

List recent runs, then inspect one using its full ID or a unique prefix:

```sh
uv run harness trace list
uv run harness trace show SESSION --events
```

Each session directory under `~/.local/state/agent-harness/sessions/` contains `meta.json` and `events.jsonl`. ACP runs also write `acp.jsonl` for protocol messages. The state root follows `XDG_STATE_HOME` if set. Traces can show model and tool calls, subagent handoffs, usage and costs, and compaction. Look at scope and sandbox metadata when comparing two runs.

Use `harness trace replay HANDOFF` to run a recorded subagent task again. It performs a new run with the chosen models and the recorded workspace unless you pass `--cwd`. `harness trace permissions` reclassifies recorded shell commands for inspection without executing those commands.

## Prepare a trace for sharing

Recognized credentials in normal runs are masked before the harness sends text to the model or records it. Use `uv run harness trace scrub` to check older sessions and `uv run harness trace scrub --apply` to replace detected credentials in place. Review any output you share for source code, project details, and secrets that the filter cannot recognize. Benchmarks run without the regular credential filter to keep results comparable.
