# Agent Harness Settings

A window for the part of `~/.config/agent-harness/scope.yaml` that says what the agent may reach in each project:
off limits (red), read only (blue) or writable (green), for the parts of the project, for folders elsewhere and
for SSH hosts. What the settings mean is described in [Set project scope](../../docs/access/scope.md).

The **Chat** tab (Cmd or Ctrl with 1) has an agent that runs in the project's folder. **Permissions** is Cmd or Ctrl with 2. Chat starts with
`harness acp` by default; if `harness` is not on your `PATH`, give for example
`uv run --project ~/sources/agent_harness harness acp`. The agent reads `scope.yaml` when it starts, so after a save
the tab offers to restart it. Replies, tool calls, the plan and questions are shown; images, tool output diffs and
reopening old sessions are not.

The **Services** tab (Cmd or Ctrl with 3) edits repository scope for GitHub and hosted Git servers such as Forgejo.
**Narrow permissions** stages a closed default with writable exceptions for the project's Git fetch and push remotes.
Select **Save** to apply the draft. The tab also reads service settings and CLI plugins from the Python agent.
Expand a program to see its declared commands and argument rules. **Refresh** picks up external changes.

With the default launcher, a Cargo build uses the Agent Harness checkout it was built from if it contains
`bin/harness-acp` and a Python environment set up with `uv sync`. Otherwise it looks for `harness` on your
PATH. **Choose agent checkout** in Services sets the launcher used by both Services and Chat.

## Run and build

Needs Rust 1.93 or newer and the [system packages of Tauri 2](https://v2.tauri.app/start/prerequisites/)
(on macOS the Xcode command line tools). There is no JavaScript build step.

```sh
cargo run -p agent-harness-settings        # from this directory
cd src-tauri && npx @tauri-apps/cli@2 build    # an app for macOS, a .deb on Linux
```

The app is not signed. The file is `$XDG_CONFIG_HOME/agent-harness/scope.yaml` if that variable is set.

## How it is made

| Path | What it does |
| --- | --- |
| `core/` | Reads and edits `scope.yaml` with the rules of `src/agent_harness/permissions/paths.py`. No window needed. |
| `chat/` | The chat with `harness acp`, through SAME's ACP client. |
| `vendor/same-acp/` | That client, vendored with one change: the agent gets no client file or terminal methods. See `vendor/README.md`. |
| `src-tauri/` | The commands that the page calls, and the folder dialog. |
| `ui/` | The page. `access.js` holds what a light means, `main.js` draws it; `transcript.js` and `chat.js` do the same for the chat. |

- Changes are written on Save. If the file changed since it was read, nothing is written and the page offers to reload.
- Only the lines of the project are edited, so comments and other settings stay. The result is parsed again before
  it replaces the file; if it would not say what the page shows, saving fails and the file stays as it was.
- A project whose sessions run in a container cannot have closed parts yet, because the harness refuses them there.

## Tests

```sh
cargo test                       # the file, the chat (against the harness with scripted models), same-acp
node --test test/*.mjs           # what a click on a light changes
uv run pytest ../../tests/test_settings_app.py ../../tests/test_path_rules.py    # what the harness makes of it
```
