# Benchmark the explorer

The localization suite measures whether the explorer can identify where a fix belongs. It poses SWE-bench Verified issues to the explorer and scores its cited files, functions, and lines against the reference patch. The suite searches code without running the projects' tests.

Start with a small development run. Use the holdout split to compare selected configurations after developing them on the dev split.

```sh
uv run harness eval loc --limit 10
uv run harness eval loc --split holdout --repeats 3 --parallel 8
uv run harness eval loc --profile anthropic --limit 10
```

On the first run the harness downloads its dataset and clones repositories into its cache. A model provider key is needed for model calls. The benchmark disables web tools, skills, and MCP, and runs without the interactive credential filter. Use the suite's prepared inputs.

To run each task against a private, read-only checkout copy in a closed container, specify a local image:

```sh
uv run harness eval loc --limit 10 --container-image python:3.12-slim
```

Use `--container-runtime podman` for rootless Podman explicitly. Local execution is the default. See [container setup](../access/containers.md) for runtime and image requirements.

## Compare and resume

The experiment directory defaults to `experiments/<bundle-hash>/<run>/`. `run.json` records settings, `scores.json` contains aggregated and per-task results, and `summary.md` groups failures. The `tasks/` directory holds results and traces. The bundle snapshot is stored beside the run directories.

```sh
uv run harness eval loc --resume experiments/BUNDLE_HASH/RUN_DIR
```

Compare runs using the same task selection, model profile, and repeat count. Use `harness eval loc --help` for explicit task IDs, model overrides, and an alternative output directory.
