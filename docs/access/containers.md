# Run in a container

Use a container when you already have a project image or need the shell and file tools to see an isolated filesystem. The harness supports local Docker and local rootless Podman for image sessions. Compose and devcontainer sessions use Docker. Start the runtime and have the image available locally before starting the harness.

## Try a disposable checkout

The image must provide `/bin/sh` and `sleep`. External egress through the broker also needs `python3` in the image. From the Agent Harness checkout, point the harness at a project directory:

```sh
uv run harness run --container-image python:3.12-slim --copy-workspace \
  --cwd /path/to/project "Inspect this project's test setup."
```

Add `--container-runtime podman` to select an installed rootless Podman explicitly. The harness reports that it is using a disposable checkout copy. The agent sees the project at `/workspace`. The copy omits Git metadata, recognized credential files, and links that escape the checkout. The harness removes it when the run ends.

## Start a live session

Omit `--copy-workspace` to let the agent work on the live checkout. In Verre or another ACP client, set the launcher arguments to `--container-image python:3.12-slim`. Use the same client project directory you would use for local work. The shell and native file tools use container paths. The client can still open checkout paths on the host. The explorer’s code search covers the checkout, and the harness serves subagent handoffs and compacted history through virtual file paths.

To make this a persistent choice, set the user scope below. Put it under a matching [project entry](scope.md#allow-a-local-dependency) to apply it to one checkout.

```yaml
schema: 1
environment: container
container:
  runtime: auto
  image: python:3.12-slim
  workdir: /workspace
  limits:
    memory: 4g
    cpus: 2
    pids: 512
    wall_seconds: 3600
```

## Use Compose or a devcontainer

Select an app service with `--compose-file compose.yml --container-service app`, or select a devcontainer with `--devcontainer .devcontainer/devcontainer.json`. These paths are relative to the project. The harness validates the app image and network, then starts its own execution container so it can enforce limits and remove the command process tree on cancellation.

For managed Compose startup, use local images, literal configuration values, and a single internal bridge shared by all services. An optional app bind must map the checkout to the configured work directory. For a devcontainer setup that requires builds, features, or custom mounts, prebuild and start it in your usual workflow so the harness can reuse the validated environment. Reading a devcontainer configuration for managed startup requires the devcontainer CLI.

An isolated Compose file with a top-level `name` can share companion services between sessions. Choose a distinct name if an editor already uses the checkout's regular Compose project. Named companions stay up between sessions. After closing those sessions, stop the stack with `docker compose -f compose.yml down` when needed.

## Add external egress when needed

A standalone container starts with no external route. On an approved internal network, companion services are reachable by service name. These services can accept writes, so use a disposable database for a task that runs queries or tests.

For external requests, grant only the hosts the task needs in trusted user scope. Add method and path restrictions where useful. For example, to fetch public Python packages, add the index and artifact hosts:

```yaml
network:
  mode: allowlist
  hosts: [pypi.org, files.pythonhosted.org]
  rules:
    pypi.org:
      methods: [GET, HEAD]
      paths: [/simple]
```

The broker checks eligible HTTPS requests and their redirects. Registry logins stay on the host. An artifact or redirect host needs its own entry. Workspace scope can narrow egress. `--network` and `--no-sandbox` are options for local execution. See [registries and remote tools](services.md) for tool-specific behavior.
