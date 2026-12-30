---
title: Settings window for project scope
kind: concept
status: active
created: 2026-12-30
updated: 2026-12-30
related: [zones_concept.md, shell_permissions_concept.md]
---
# Settings window for project scope

Status: written and built on 2026-12-30; waits for the user's review. The window was used end to end on Linux. On macOS neither the window nor the sandbox rules
for closed parts have been run yet. Closed parts are not enforced in container sessions; those refuse to start with them.

## Problem

What the agent may reach is written by hand in `~/.config/agent-harness/scope.yaml`. The user asked for a Tauri app only for this:

- Add a project by choosing a folder.
- In a tree, mark parts off limits (red), read only (blue) or writable (green). Blue and green parts can be expanded and added to, such as other projects or SSH
  hosts. Red parts stay collapsed until they are expanded.
- Write the result to `scope.yaml` in the home directory.

`scope.yaml` could not say most of this: it had extra readable and writable roots outside the workspace, but no way to close a part of a project, and nothing for SSH.

## Closed parts and SSH hosts in the harness [review]

`filesystem.deny_roots` and `filesystem.read_only_roots`: the closest entry to a path decides, and on the same path the stricter one. `services.ssh.hosts` maps a host to
`deny`, `read` or `write`. The full rules are in `docs/access/scope.md`. Enforced by the file tools, the search tools, the sandbox (Seatbelt and Bubblewrap) and the
subagents, which get the same rules.

- Only the user's own file can open something. A checkout or governance file can only close more.
- Where the rules cannot be enforced, the work is refused and not run without them: shell commands without a sandbox, and container sessions.
- A command that the user approves to run outside the sandbox is not held by the rules. For `ssh` the remote command is classified, and nothing enforces it on the
  server.

Tests: `tests/test_path_rules.py`.

## The window [review]

`apps/settings`: Tauri 2, a page without a build step, and a Rust crate that reads and edits the file and can be tested without a window.

- The file is the one the harness reads, `~/.config/agent-harness/scope.yaml` with a hyphen, or the one under `XDG_CONFIG_HOME`. The request named `agent_harness`.
- Changes are collected and written on Save, so that a half-made choice never applies.
- Lines are edited in place to keep comments. The result is parsed again before it replaces the file, and a file changed by something else is not overwritten.
- A light without a ring is inherited from the folder above. A click on the inherited colour removes the entry.

Checked on Linux: the window through a WebDriver (add a project with the real folder dialog, set lights, add a folder and hosts, save, conflict, reload, remove), and
random files and saves compared with what the harness reads from them. About 1.5 % of the random saves, on contradictory files made for this purpose, are refused with a
message; none was written wrongly.

## Run it on macOS [todo]

Build the app, run `tests/test_path_rules.py` and the sandbox tests, and close a part of a real project in a session. The Seatbelt profile has only been checked as text.

## Closed parts in containers [open]

A container mounts the whole workspace. Closed parts would need an empty mount over each, and read-only parts a read-only one, as Bubblewrap does it. Until then the
window does not save closed parts for a project whose sessions run in a container. To decide: whether this is needed.

## One file with zones [open]

`zones_concept.md` plans a file that gives places a status: `closed`, `readonly`, `durable`, `ephemeral`. Red and blue are the first two. To decide when phase 3 of that
proposal starts: whether zones take over these lists, and the window then writes `zones.yaml`.
