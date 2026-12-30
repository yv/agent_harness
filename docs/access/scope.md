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
