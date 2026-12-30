# Agent Harness Settings

A window for the part of `~/.config/agent-harness/scope.yaml` that says what the agent may reach in each project:
off limits (red), read only (blue) or writable (green), for the parts of the project, for folders elsewhere and
for SSH hosts. What the settings mean is described in [Set project scope](../../docs/access/scope.md).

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
| `src-tauri/` | The commands that the page calls, and the folder dialog. |
| `ui/` | The page. `access.js` holds what a light means, `main.js` draws it. |

- Changes are written on Save. If the file changed since it was read, nothing is written and the page offers to reload.
- Only the lines of the project are edited, so comments and other settings stay. The result is parsed again before
  it replaces the file; if it would not say what the page shows, saving fails and the file stays as it was.
- A project whose sessions run in a container cannot have closed parts yet, because the harness refuses them there.

## Tests

```sh
cargo test                       # reading and writing the file
node --test test/*.mjs           # what a click on a light changes
uv run pytest ../../tests/test_settings_app.py ../../tests/test_path_rules.py    # what the harness makes of it
```
