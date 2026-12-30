# Choose models and profiles

Use the ACP model selector to change the profile for the orchestrator and its subagents together. On the command line, choose the same profile explicitly:

```sh
uv run harness run --profile openai --cwd /path/to/project "Explain the test layout."
```

Profiles live in `harness/models.yaml`. The top-level `models` mapping is the default set. Each `models_NAME` mapping defines the profile `NAME`. A profile uses its own values. For example, if it only provides `strong` and `weak`, the explorer's preference list `[explore, weak]` resolves to `weak`. The orchestrator uses `strong`. Declare every tag in `models` even if its value there is empty.

The shipped profiles route model calls through OpenRouter. For a direct `anthropic:MODEL` entry in your own bundle, supply `ANTHROPIC_API_KEY`. Restart the agent after changing the bundle. Use `--bundle DIR` to try a separate bundle and `--role-model ROLE=provider:model` on commands that support per-run role overrides. The bundle hash in a run records the settings and prompts it used.

Use the `context` and `prices` sections of `models.yaml` to set context thresholds and fallback pricing for specific models. The harness uses provider-reported cost when available. See [long conversations](sessions.md#long-conversations) and [traces](traces.md).
