# Use or write a CLI plugin

A CLI plugin describes which commands and arguments read, write, or perform destructive actions on a remote service. It also declares where the service login is stored. The permission policy and [project scope](../access/scope.md) use those descriptions to decide which actions can run.

```sh
uv run harness plugin list
uv run harness plugin show gh
uv run harness plugin check
```

The packaged plugins cover GitHub (`gh`) and Hugging Face (`hf`). Inspect the declaration before relying on an automatic decision for a particular flag. The command must be installed outside the project. Headless runs and benchmarks use the packaged plugin definitions.

To create a plugin for an interactive session, put `plugin.py` and `examples.tsv` in `~/.config/agent-harness/plugins/NAME/`. Declare the effects and argument types, using the packaged GitHub plugin in `src/agent_harness/plugins/gh/` as a working example. In the TSV, add a class and command separated by a tab. Give every read a representative example and demonstrate any flag that raises its effect both with and without that flag. Then run:

```sh
uv run harness plugin build NAME
uv run harness plugin check
```

The build produces `plugin.json`, which sessions load. Rebuild when changing declarations or examples. In `permissions.yaml`, use `plugins: {disabled: [hf]}` to disable a packaged plugin, or `plugins: {replace: [gh]}` to load your own declaration in its place.
