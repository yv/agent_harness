---
title: Settings window for project scope
kind: concept
status: active
created: 2026-12-30
updated: 2026-12-30
related: [zones_concept.md, shell_permissions_concept.md]
---
# Settings window for project scope

Status: written and built on 2026-12-30. The window and the harness changes are merged (#47). A chat through
SAME's ACP client was added the same day (#48), and moved into a tab next to the permissions, which waits for review; it was used end to end on Linux with scripted models. On macOS
the sandbox rules pass their tests and the app builds and starts, but nobody has used the window there yet. Closed parts are not enforced in container sessions; those refuse to start with them.

## Problem

What the agent may reach is written by hand in `~/.config/agent-harness/scope.yaml`. The user asked for a Tauri app only for this:

- Add a project by choosing a folder.
- In a tree, mark parts off limits (red), read only (blue) or writable (green). Blue and green parts can be expanded and added to, such as other projects or SSH
  hosts. Red parts stay collapsed until they are expanded.
- Write the result to `scope.yaml` in the home directory.

`scope.yaml` could not say most of this: it had extra readable and writable roots outside the workspace, but no way to close a part of a project, and nothing for SSH.

## Closed parts and SSH hosts in the harness [done]

`filesystem.deny_roots` and `filesystem.read_only_roots`: the closest entry to a path decides, and on the same path the stricter one. `services.ssh.hosts` maps a host to
`deny`, `read` or `write`. The full rules are in `docs/access/scope.md`. Enforced by the file tools, the search tools, the sandbox (Seatbelt and Bubblewrap) and the
subagents, which get the same rules.

- Only the user's own file can open something. A checkout or governance file can only close more.
- Where the rules cannot be enforced, the work is refused and not run without them: shell commands without a sandbox, and container sessions.
- A command that the user approves to run outside the sandbox is not held by the rules. For `ssh` the remote command is classified, and nothing enforces it on the
  server.

Tests: `tests/test_path_rules.py`.

## The window [done]

`apps/settings`: Tauri 2, a page without a build step, and a Rust crate that reads and edits the file and can be tested without a window.

- The file is the one the harness reads, `~/.config/agent-harness/scope.yaml` with a hyphen, or the one under `XDG_CONFIG_HOME`. The request named `agent_harness`.
- Changes are collected and written on Save, so that a half-made choice never applies.
- Lines are edited in place to keep comments. The result is parsed again before it replaces the file, and a file changed by something else is not overwritten.
- A light without a ring is inherited from the folder above. A click on the inherited colour removes the entry.

Checked on Linux: the window through a WebDriver (add a project with the real folder dialog, set lights, add a folder and hosts, save, conflict, reload, remove), and
random files and saves compared with what the harness reads from them. About 1.5 % of the random saves, on contradictory files made for this purpose, are refused with a
message; none was written wrongly.

## Chat [review]

The user asked on 2026-12-30 for a chat pane in the window, built on `same-acp`, the ACP client of [SAME](https://github.com/xsota/same),
talking to `harness acp`. Limits are acceptable as long as nothing important is blocked.

- **Permissions** and **Chat** are tabs of a project (Cmd or Ctrl with 1 and 2); the user asked for tabs in place of a pane beside
  the settings. The Chat tab shows a dot while the agent works and a question mark while it asks. Per project, one agent is started with a command (`harness acp` by default, kept
  in the window) in the project's folder. It reads the saved `scope.yaml`; after a save, the tab offers to restart it.
- Shown: the reply as it streams, thoughts, tool calls with status and arguments, the plan, context use and cost, and the agent's
  stderr as a log. Questions get their options as buttons. Mode and model profile can be changed; a turn can be stopped.
- `apps/settings/chat` turns SAME's events into what the page shows. Its test drives the real ACP server with scripted models
  (`chat/tests/scripted_agent.py`): a question approved and rejected, `auto`, a profile change.

`same-acp` is not on crates.io, and it offered the agent the client's file writes and terminal, which would run outside the harness's
sandbox; the harness never calls them, but nothing enforced that. So it is vendored (`apps/settings/vendor/same-acp`, MIT OR Apache-2.0)
with one change, decided by the user: `spawn_permissions_only` offers no `fs/*` or `terminal/*` methods and refuses them.

Limits that stay:

- [ ] [open] `same-acp` keeps a tool call's title, status and arguments, not its text or diff content: diffs show only in questions.
- [ ] [open] Prompts are text only; no images or attached files.
- [ ] [open] Subagents show as tool calls in the main chat, not as their own threads (the harness's `subagents` capability is not offered).
- [ ] [open] Sessions are not reopened after the window closes, though the harness can load them.

## Run it on macOS [doing]

- [x] Path rule, sandbox and scope tests. The first run found that Seatbelt keeps a deny of a named operation (`file-read-data`) against a later `file-read*`, so an open
  part inside a closed one could not be read by commands. Fixed.
- [x] Build and start the app, with Rust 1.93.
- [ ] Use the window: choose a folder, set lights, save.
- [ ] Close a part of a real project in a session.

## Closed parts in containers [open]

A container mounts the whole workspace. Closed parts would need an empty mount over each, and read-only parts a read-only one, as Bubblewrap does it. Until then the
window does not save closed parts for a project whose sessions run in a container. To decide: whether this is needed.

## One file with zones [open]

`zones_concept.md` plans a file that gives places a status: `closed`, `readonly`, `durable`, `ephemeral`. Red and blue are the first two. To decide when phase 3 of that
proposal starts: whether zones take over these lists, and the window then writes `zones.yaml`.
