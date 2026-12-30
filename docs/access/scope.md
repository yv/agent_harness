# Set project scope

Use scope to describe which files and services the agent may use for a workspace. Start by inspecting the scope with the same project directory you use in Verre or with `harness run`.

```sh
uv run harness scope show --cwd /path/to/project
uv run harness scope check --cwd /path/to/project --mode ask "git status"
```

`show` prints the merged configuration and its sources. `check` evaluates a command without executing it. Use the same `--mode` as your session and pass `--scope FILE` if you launch with an explicit user scope file. Check both the command you intend to allow and a target outside that boundary.

## Allow a local dependency

Add an explicit read root in your user scope, usually `~/.config/agent-harness/scope.yaml`. Place a root under `projects` when only one checkout needs it. Replace the example paths with your own.

```yaml
schema: 1
projects:
  /path/to/project:
    filesystem:
      read_roots:
        - /path/to/shared-schemas
```

Restart or open a session and check the effective scope. Try asking the agent to read a non-sensitive file in the shared directory. A read root gives the agent access to the directory tree, subject to credential protection. For a single local file outside scope, an interactive native read may offer a one-time approval.

## Close parts of a project

The workspace is writable unless you say otherwise. `deny_roots` closes a file or directory entirely, and `read_only_roots` lets the agent read it without changing it. The closest entry to a path decides, so a writable directory can sit inside a closed one.

```yaml
schema: 1
projects:
  /path/to/project:
    filesystem:
      deny_roots: [/path/to/project/private]
      write_roots: [/path/to/project/private/notes]
      read_only_roots: [/path/to/project/vendor]
```

- If the same path is in several lists, `deny_roots` wins, then `read_only_roots`, then `write_roots`.
- `read_only_roots` gives no access of its own. Outside the workspace, use `read_roots`.
- In a `projects` entry, `read_roots` and `write_roots` replace the general lists. The two closing lists add to the general ones, except for a path that the entry itself names.
- A checkout or governance scope file can close more, but cannot open what your file closes.

The file tools and the local sandbox enforce these entries. A command that you approve to run outside the sandbox is not held by them. Without a working sandbox, shell commands are refused while a part is closed. Container sessions do not support closed parts yet and refuse to start with them.

## Name SSH hosts

By default the agent asks before every `ssh` command. Name a host to decide in advance:

```yaml
schema: 1
projects:
  /path/to/project:
    services:
      ssh:
        hosts:
          build-box: read
          prod-db: deny
```

With `read`, remote commands that only read run without a question, and known changes are refused. With `write`, simple changes also run if the permission mode allows edits. With `deny`, the host is refused, also for `scp`, `sftp`, and `rsync`. The agent asks about anything else, including hosts that are not listed. The name has to match the command: `deploy@web` and `web` are separate entries, though `deny` for `web` also covers `deploy@web`.

This classification reads the remote command and nothing enforces it on the server. Use an account with limited rights where a mistake would matter.

## Use the settings window

`apps/settings` is a small desktop app that edits these settings in your user scope file. Add a project folder, then set each part in the tree to off limits (red), read only (blue), or writable (green). You can add folders elsewhere and SSH hosts below the tree. It writes the file when you choose **Save** and keeps your comments and other settings. With a Rust toolchain:

```sh
cd apps/settings
cargo run -p agent-harness-settings
```

New sessions use the saved file. The **Chat** tab has an agent that runs in the selected project, so you can try the settings directly. After a save, restart that agent to use them.

## Narrow repository access

In the settings window, open **Services** and choose **Narrow permissions**. The app reads the checkout's Git fetch and push remotes, marks those repositories **Durable**, and makes all other repositories **Off limits**. Select **Save** to apply the draft to new sessions. Expand the scope by adding an account default or a named repository. Hosted Forgejo repositories appear under their Git hostname.

This example puts the `repositories` section directly under a project in the user scope file.

```yaml
repositories:
  default: closed
  hosts:
    github.com:
      accounts:
        example-org:
          repos:
            app: durable
    forge.example:
      accounts:
        example-team:
          default: readonly
          repos:
            app: durable
```

In this example, the two named repositories are writable when the session's other permission rules allow. Unnamed repositories in the Forgejo account are read only. The project default closes every other repository. With no repository tree configured, the default is durable.

## Scope a service and narrow it in a checkout

For example, configure GitHub reads for two repositories in the user scope. The repository names below are placeholders.

```yaml
schema: 1
services:
  github:
    repos: [example-org/app, example-org/library]
    allow_read: true
    allow_write: false
    allow_public: false
```

In a checkout that needs only the app repository, add `.agent-harness/scope.yaml`:

```yaml
schema: 1
services:
  github:
    repos: [example-org/app]
```

Compare an eligible plugin read for each repository. The command must also match a shipped plugin declaration and the operating environment's constraints.

```sh
uv run harness scope check --cwd /path/to/project 'gh pr list --repo example-org/app'
uv run harness scope check --cwd /path/to/project 'gh pr list --repo example-org/library'
```

An interactive session can ask about a local host action outside declared scope. Governance and container host boundaries can instead cause a refusal. See the [scope reference](../reference/permissions.md#scope-files) for layering, supported fields, and defaults.
