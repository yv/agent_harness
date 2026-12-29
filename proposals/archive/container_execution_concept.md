---
title: Container execution for eval and headless runs
kind: concept
status: dropped
created: 2026-12-28
updated: 2026-12-28
related: [../closed_world_docker_concept.md, ../workspace_containment_concept.md, ../permission_policy_simplification_concept.md, ../registry_toolchain_isolation_concept.md, ../worker_subagent_concept.md]
---
# Container execution for eval and headless runs

Status: Dropped / superseded on 2026-12-28 by [closed_world_docker_concept.md](../closed_world_docker_concept.md). This earlier draft put remote eval containers first and deferred devcontainer attachment and general scope-driven host-allowlist egress; `closed_world_docker_concept.md` unifies existing local devcontainers/Docker Compose setups, scope-driven allowlisted egress, headless `harness run`, and `SPEC.md` R3 eval containers under one `ContainerBackend` contract.

## First milestone

Implement the `ContainerBackend` described in SPEC.md X4 and R3 using the benchmark host's rootless Podman-compatible Docker interface. Use one warm container per task. Start with the suite's image and support lifecycle operations for success, failure, cancellation and interrupted runs. Keep image selection explicit for local use until the supported image or devcontainer workflow is established. Use the same backend contract for shell, native file tools, search and scratch workspaces so that each operation sees the same environment and task scope. Keep checkout-only eval suites independent of the container runtime.

Give each task an unprivileged user, a task filesystem and private temporary and cache storage. Mount only explicitly selected inputs and outputs. Exclude host home, host credentials, daemon sockets and unrestricted host mounts. Enforce memory, CPU and PID limits, and bound writable storage with an enforced quota or size-limited workspace where supported. Apply a wall-clock limit, terminate the task's process tree on cancel and report effective isolation and limits. Treat unavailable required controls as configuration errors. Validate the resource controls against the actual rootless benchmark runtime. Define the corresponding limits that can be enforced on each native backend and expose gaps in backend capability reporting.

## Network and toolchain access

Default to no egress. For private registries, reuse the harness gateway outside the task. Give the task a dedicated route to the gateway through an isolated network or an explicitly mounted broker, according to what the supported runtime and package clients can enforce. Verify that only intended endpoints are reachable. A proxy variable alone cannot limit egress. Keep CA private keys and registry tokens outside the task, preserve host matching and method restrictions, and exercise redirects using synthetic credentials. Use container-local homes and caches. Add ecosystem-specific container setup only when an installer requires it.

Retain the permission matrix and credential scrubbing. A task may still destroy files it owns or invoke approved external tools. Run workspace mutation policy and remote/MCP checks independently of container startup. Apply worker scope inside the task and treat artifacts, traces and model inputs as separate output boundaries. Define task-local loopback access for tests, with host service access handled separately and explicitly.

## Local and interactive rollout

Use containers by default for end-to-end eval. After the eval backend works, make the backend opt-in for local `harness run`, with documented image selection and runtime diagnostics. Keep interactive ACP host-native available for macOS tools and existing installations, with containers as an opt-in where the project supports them.

## Workspace writes and artifact export

Bind the live checkout writable for local container tasks and apply the existing workspace mutation policy. Shell and native tools will see uncommitted changes and update the same files. Apply credential and Git metadata protections to the mounted view and make the live-write behavior clear at startup. Commands with write access can change writable checkout files directly. End-to-end eval uses a disposable task workspace and exports results through explicit artifact paths.

## Acceptance

- Run an end-to-end eval on the rootless benchmark host and confirm that traces, patches and resume behavior still work.
- Exercise shell, edits, search and subagent scratch against the same task files. Confirm task inputs, outputs, isolated caches and cleanup across concurrent runs.
- Confirm local opt-in sessions operate on the live checkout and enforce the existing mutation policy, while eval changes stay in the disposable workspace.
- Check effective resource caps, cancellation and missing-runtime behavior. Confirm test tasks cannot read unmounted host data, connect to the engine socket or reach unintended network destinations.
- Test public and private package retrieval with synthetic credentials and confirm task processes, traces and model output never receive those credentials.
