---
title: Closed world in Docker and allowlisted egress
kind: concept
status: active
created: 2026-12-28
updated: 2026-12-29
related: [workspace_containment_concept.md, local_sandbox_allowlist_concept.md, archive/container_execution_concept.md, shell_permissions_concept.md]
---
# Closed world in Docker and allowlisted egress

Status: Active. Local container execution and the session egress broker are ready for review. The localization suite can use a disposable read-only container workspace. Local image sessions, egress and the localization suite were validated under rootless Podman on Linux and Docker on MacOS (see Validation). The three defects found there are fixed and wait for review. Storage quotas for writable evals and the SWE-bench and Terminal-Bench suite integrations remain open.

## Problem

Projects that already maintain a devcontainer or Docker Compose stack have all runtimes, build dependencies, and companion services (databases, caches, queues) packaged inside containers. Running the agent on the host OS sandbox instead throws away that isolation and forces fragile host workarounds for Java, Cargo, Node, Python, and localhost ports.

Before this work, `scope.yaml` (merged in PR #41) let a user declare `environment: container`, `network.mode: closed | allowlist`, `network.hosts`, and `network.deny_hosts`. The runtime rejected container scope until a backend was available. The earlier draft put remote eval containers first and deferred devcontainers and general host allowlisting.

## Goal

Realize the **Closed World in Docker** scenario from `docs/permissions.md`:

1. **Reuse the project's existing container environment.** Attach to or start the user's devcontainer or Docker Compose app service so shell commands, native file tools, code search, and subagent scratch workspaces all see the exact same container filesystem and runtime.
2. **Close networking by default.** Container traffic can reach companion services on the Compose internal network and container-local loopback, with **zero external internet egress** (`--network none` for standalone containers, or an `internal: true` Docker/Podman network for multi-service Compose stacks).
3. **Scope-driven allowlisted egress.** When `scope.yaml` declares `network.mode: allowlist` with finite `network.hosts` (and optional package registries), route egress exclusively through a trusted harness proxy outside the container—so even a command that ignores proxy environment variables has no route out.
4. **One backend contract across interactive ACP, headless `harness run`, and `harness eval`.** Local development bind-mounts the live checkout (with workspace mutation policy, Git metadata protection, and `.agent-harness/scope.yaml` protection intact); end-to-end eval uses a disposable container workspace and exports artifacts explicitly (`SPEC.md` X4, R3).

## Design

### Unified `ContainerBackend`

Implement `ContainerBackend` conforming to `SandboxBackendProtocol` over `docker exec` (compatible with Docker Desktop, Colima, OrbStack on MacOS and Docker or rootless Podman on Linux):

- **Three attachment modes** (selected from `scope.yaml` or CLI flags):
  1. **Existing devcontainer / Compose service (local dev default):** attach to a running app container or start the declared Compose service on an `internal: true` network with no default gateway.
  2. **Explicit image (opt-in local `harness run`):** start one warm unprivileged container per session with the live checkout bind-mounted writable and a private container-local `$HOME`, `/tmp`, and cache volume.
  3. **Disposable eval container (`SPEC.md` R3):** start one warm container per benchmark task from the suite's image with an isolated workspace copy, no live host checkout mount, and explicit artifact export.
- **Unified view across tools:** shell `execute`, native file tools (`read_file`, `write_file`, `edit_file`, `delete`), code search (`rg`/`ast-grep`), and `ScratchWorkspace` operate against the same container workspace and path mapping so edits and builds never diverge.
- **No host leakage:** exclude host `$HOME`, host credential directories (`~/.ssh`, `~/.aws`, `~/.kube`, `~/.config/gh`, etc.), and container daemon sockets (`/var/run/docker.sock`, `podman.sock`). Enforce unprivileged UID, CPU, memory, PID, and wall-clock limits, and terminate the in-container process tree on cancellation. Treat missing or unavailable container controls as explicit startup errors (fail closed).

### Closed network and scope-driven egress broker

- **Default (`network.mode: closed`):** standalone containers run with `--network none`; Compose stacks run on an `internal: true` network so the app can still talk to its database/Redis/companion services without any internet route.
- **Allowlisted egress (`network.mode: allowlist`):** generalize `runtime/gateway.py` from a package-registry-only proxy into an egress broker running outside the container:
  - Reachable through a container-local loopback forwarder. The runtime exec stream relays connections to a private socket on the host. The container has no internet gateway.
  - Enforces exact hostname matching against `scope.network.hosts` (plus package registries when authorized), hard-blocks `scope.network.deny_hosts` (and governance denies), rejects redirects to unlisted hosts, strips container-supplied auth headers, and keeps CA private keys and private-registry credentials strictly outside the container.
  - Wired identically for **both interactive ACP sessions and headless `harness run`** (closing the current gap where `Registries` is unwired in headless runs).

### `scope.yaml` container section

Extend `scope.yaml` (strictly validated; governance ceiling enforced; repo-local `.agent-harness/scope.yaml` may only narrow or select `environment: container`, never widen mounts or hosts):

```yaml
schema: 1
environment: container
container:
  runtime: auto              # auto | docker | podman
  compose_file: compose.yml  # or devcontainer: .devcontainer/devcontainer.json
  service: app               # Compose service name (or image: python:3.12-slim)
  workdir: /workspace
  limits:
    memory: 4g
    cpus: 2
    pids: 512
network:
  mode: closed               # closed | allowlist
  hosts: []                  # exact allowlisted hosts reachable via the egress broker
  deny_hosts: []
```

### Policy and scrubbing retained inside the container

Containerization bounds host impact, not workspace or output boundaries. The permission gate still protects `.git/hooks`, `.git/config`, `.agent-harness/scope.yaml`, policy files, worker file boundaries, remote service scopes, and credential scrubbing across tool output, traces, and model inputs.

## Open questions

### Q1: How much of `devcontainer.json` should the harness interpret directly? [review]

Options:
- **a.** Support a clean, well-defined subset directly (`image`, `build`, `dockerComposeFile`, `service`, `workspaceFolder`, `remoteUser`, `containerEnv`) plus attaching to an already-running devcontainer by container name/label, without requiring the Node-based `@devcontainers/cli`.
- **b.** Shell out to `@devcontainers/cli` when present and fall back to Docker Compose / `image`.

Decision: Use the installed reference CLI to read a devcontainer configuration or reuse the image
of a running devcontainer. Launch the harness's execution container with its own limits. Builds,
features and arbitrary lifecycle commands require an existing prepared image.

### Q2: Which HTTP methods should `network.hosts` allow by default inside a closed-world container? [review]

Package registries only need `GET`/`HEAD` (plus audit/git-upload-pack `POST`). App development against allowlisted APIs (e.g., a sandbox Stripe or staging API) may need `POST`/`PUT`/`DELETE`. Options:
- **a.** Keep `GET`/`HEAD` as the default for bare hostnames in `network.hosts`, with optional per-host method rules (e.g., `{host: api.sandbox.example, methods: [GET, POST]}`).
- **b.** Allow all HTTP methods to explicitly allowlisted hosts while keeping package registries `GET`/`HEAD`-only.

Decision: Allow the broker's supported HTTP methods for general hosts. Registry reads and configured
audit or Git fetch requests keep their existing method rules. A host in `network.rules` can narrow methods
and path prefixes.

### Q3: Should local `harness run` with `environment: container` mount the live checkout or a copy? [review]

Options:
- **a.** Mount the live checkout writable (matching interactive local dev) with explicit startup notice and workspace mutation policy.
- **b.** Default to a disposable copy in `harness run` unless `--live-workspace` is passed.

Decision: Mount the live checkout by default. An explicit image can use `--copy-workspace` to run against a
disposable copy with Git metadata and recognized credentials removed.

## Phases

### Phase 1: `ContainerBackend` and closed-network local devcontainer / Compose execution [review]

- [ ] [review] Implement `ContainerBackend` over `docker`/`podman` exec using the live bind for shell, native file tools, and code search
- [ ] [review] Add `container:` schema validation with governance limits and explicit startup errors
- [ ] [review] Reuse a validated Compose or devcontainer app image and internal network with a session-owned container for resource enforcement, protected checkout mounts, and cancellation
- [ ] [review] Wire `environment: container` in ACP and `harness run`

The harness owns the execution container even when it reuses an existing service's image and
network. It uses the reference devcontainer CLI to read configuration when available. Worker
shell commands get their own constrained container view. On MacOS, live checks reached a Redis
companion, wrote to the live checkout, verified credential masking and protected scope, and
confirmed that a timed-out command's container was removed and could be recreated.
Existing checkout control directories are mounted read-only. A subprocess can create an absent
control directory in the live checkout. Such a repo-local scope can only narrow the next
session's effective policy.

### Phase 2: Scope-driven egress broker for containers [review]

- [ ] [review] Generalize `runtime/gateway.py` into a container-reachable egress broker enforcing `network.hosts`, `network.deny_hosts`, redirect boundaries, host-specific rules, and private registry logins
- [ ] [review] Wire the broker for both interactive ACP and headless `harness run` container sessions
- [ ] [review] Allow `curl` to the container's loopback and to its Compose companions without a question or an allowlist entry
- [ ] [review] Allow `psql` and inline Python to use the companions without a question
- [ ] [review] Allow `setsid`, `pkill` and `python -m json.tool` in the container without a question
- [ ] [review] Verify the proxy boundary and credential stripping using synthetic registry credentials, including redirect and method checks

The in-container relay listens on loopback and carries connections over the runtime's exec
stream to a private socket on the host. Docker Desktop could not forward a bind-mounted Unix
socket in verification. The mounted broker directory holds public client settings and trust
material. The CA private key and registry credentials stay in the host process. The host
allowlist applies for the session. A one-command egress grant requires a separate design.

Decided by the user on 2026-12-29: in an isolated container, connecting to localhost or to the other
services is always allowed. A session trace showed the policy refusing `curl http://opensearch:9200`
as a host outside `network.hosts`, although the network reached it, and asking about each `curl` with a
cookie jar. The backend now gives the policy the names it found when it validated the network. A name in
`network.deny_hosts` stays refused, a file that `curl` writes into the workspace is still asked about, and
read-only subagents still cannot send.

The user extended this to `psql` and inline Python on the same day. It also holds in the mode that asks
before writes, so the rule goes by the text: `psql` with listed options and no command that runs a
program or writes a file (`permissions/psql.py`), and Python that imports something that may connect while
its own text writes no file and runs no program (`Script.client`). Imported code is not analysed, so a
function of the project that writes files is not noticed. Which server Python uses is not known from the text
either; the isolated network and the broker limit that. SQL that changes or drops data is allowed, like a
`curl -X DELETE`.

`setsid`, `pkill` and `json.tool` followed, also on 2026-12-29. `pkill` sees only the container's processes, but
some of them are the harness's: a pattern that matches the relay or the shell that keeps the container running
is still asked about, since the container would be made anew without what the agent started
(`permissions/processes.py`). `setsid` is judged by the command behind it, except that it may start code of the
project in every mode. The same command without `setsid` is still asked about where writes are.
A server needs a log, so a redirect into the container's own `/tmp` is not asked about either. The policy now takes
the configured `workdir` (`/workspace`) as the checkout. Before, `cd /workspace` made every file of the project
one outside the workspace, and the protected files were not recognized by that name.

`harness scope check` starts no container, so it does not know the
service names.

On MacOS, live checks installed public packages with npm, pnpm, Yarn Classic, pip, uv,
Cargo, and Gradle, and completed an anonymous Hugging Face download. The broker refused
an unlisted host. Direct DNS and direct external TCP failed in the standalone container.

### Phase 3: Disposable eval containers and resource limits (`SPEC.md` R3) [doing]

- [ ] [review] Run `harness eval loc` with a disposable read-only checkout, opt-in container selection, and the usual report, trace, and score artifacts
- [ ] Add disposable workspace lifecycle and explicit artifact export for end-to-end eval suites (`swe`, `tb2`) on rootless Podman on Linux
- [ ] Enforce storage quotas for writable evaluations and verify resource caps under rootless Podman on Linux
- [ ] [review] Preserve the recorded container config across `loc` resume and clean up disposable workspaces on cancellation

## Validation on 2026-12-29

Live checks with real containers: rootless Podman 5.7 on Linux, Docker Desktop on MacOS. State tags are unchanged; they
wait for the user's review.

Confirmed on both systems: no capabilities, `no_new_privs`, read-only image root, memory, CPU and PID limits, no direct
TCP or DNS, no host home or daemon socket; shared view of shell, native tools and code search; protected `.git` and
`.agent-harness`, masked credentials (also files created during the session), worker file limits; removal of the
process tree on timeout and on ACP cancel; host, method, path and redirect rules, stripping of login headers, pip
through the broker; `harness eval loc` with four parallel containers, equal scores with and without a container, resume
and cancellation. Only on MacOS, since these require Docker: Compose with companions, a named project shared by two
sessions, and devcontainers through the reference CLI.

Defects found, fixed on the same day with regression tests, and checked again live on both systems:

- **Logins of private registries were not sent (Phase 2).** A private registry of the user's settings that was also in
  `network.hosts` counted as a general host, without its login and open to `PUT`. It now stays a registry: it gets its
  login and can only be read from. The same holds for a local session with an allowlist.
- **A container that had died was not replaced (Phase 1).** The backend now asks the runtime before each command
  whether the container still runs. The `pkill` rule also knows `podman-init`, the name of the init process under Podman.
- **SIGTERM left containers behind (Phase 1).** On SIGTERM and SIGHUP the harness removes its containers, unnamed
  Compose companions and networks, also while a command runs or a container starts, and then ends by the signal.
  SIGKILL still leaves them, and nothing removes what earlier sessions left. Disposable workspace copies in the
  temporary directory also stay after a signal.

Smaller points: `--copy-workspace` can end in a `PermissionError` on MacOS when the copy has an `.agent-harness`
directory, since removing it fails for a moment after the container is gone. Ctrl-C does not end `harness run` while a
command runs, with or without a container. On Linux eight unit tests fail when pytest's directory is below `/tmp`, and one in
`test_local.py` always does. On MacOS another test in `test_local.py` fails now and then. All of these are older, except
`test_the_workdir_of_the_container_is_the_workspace`, one of the eight.

## Acceptance

- A project with a Docker Compose or devcontainer setup runs interactive ACP and headless `harness run` in a harness-owned container based on its app image. Closed networking uses `--network none` or an isolated internal bridge and still permits companion Compose services.
- With `network.mode: allowlist`, requests to hosts in `scope.network.hosts` succeed through the egress broker; direct TCP/DNS bypass attempts and redirects to unlisted or `deny_hosts` destinations fail closed.
- Shell commands, native file tools, code search, and worker subagents operate on the same container workspace and enforce Git metadata, worker file scope, and credential scrubbing.
- Container processes cannot read host `$HOME`, host credentials, or container daemon sockets, and cancellation terminates the full in-container process tree.
- End-to-end eval runs cleanly on rootless Podman on Linux with enforced resource caps and isolated concurrent tasks.
