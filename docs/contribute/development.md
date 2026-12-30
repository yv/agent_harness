# Develop Agent Harness

From the checkout, run `uv sync` and `uv run pytest`. The built-in tests use scripted models and can run without provider keys. Some tests exercise optional platform tools and may skip when those tools are absent.

| Path | Responsibility |
| --- | --- |
| `harness/` | Versioned prompt bundle, agent settings, model profiles, and tool descriptions. |
| `src/agent_harness/acp/` and `cli.py` | Client protocol, launch arguments, and command entry points. |
| `src/agent_harness/contracts/`, `runtime/`, and `subagents/` | Typed handoffs, model and tool orchestration, compaction, shell isolation, and subagent execution. |
| `src/agent_harness/permissions/` and `plugins/` | Scope, classification, permission policy, and CLI plugin declarations. |
| `src/agent_harness/tools/` and `capabilities/` | Code and web search, skills, and MCP integration. |
| `src/agent_harness/trace/` and `eval/` | Session records, trace commands, and benchmark runner. |
| `apps/settings/` | Settings window for `scope.yaml` (Tauri). Its README covers building and tests. |
| `SPEC.md` and `proposals/` | Design specification and proposal decisions. See `proposals/README.md` for conventions. |

To validate proposals, run `uv run python scripts/proposals_board.py --check`. The `--serve` option launches the proposals board on `127.0.0.1:8765`. Use `--html PATH` for a standalone board.

## Build the documentation

From the checkout:

```sh
uv run --locked --only-group docs sphinx-build -b html -n -W docs docs/_build/html
```

Open `docs/_build/html/index.html`. To test search and navigation over HTTP, serve the build and open the local address:

```sh
uv run --no-sync python -m http.server 8000 --bind 127.0.0.1 --directory docs/_build/html
```

Sphinx builds the MyST Markdown in `docs/`. Use relative Markdown links between pages. Check user-facing defaults against the CLI, configuration, and tests. Proposals and local design notes sit outside the site build.

## Publish to GitHub Pages

In the repository's **Settings → Pages**, set the publishing source to **GitHub Actions**. The **Documentation** workflow validates the build on pull requests. Every push to `main` builds and deploys an HTML artifact to the `github-pages` environment. To retry, rerun the workflow or dispatch it manually on `main`. The deployment reports the site URL in the workflow run. Open it to verify the landing page, navigation, and search before adding the hosted link to the README.
