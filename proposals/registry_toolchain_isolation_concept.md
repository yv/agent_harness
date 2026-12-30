---
title: Registry gateway and toolchain lifecycle
kind: concept
status: draft
created: 2026-12-28
updated: 2026-12-28
related: [registry_logins_concept.md, java_projects_concept.md, workspace_containment_concept.md, closed_world_docker_concept.md, local_sandbox_allowlist_concept.md, permission_policy_simplification_concept.md]
---
# Registry gateway and toolchain lifecycle

Status: Draft. Preserve gateway-based private registry access and move toolchain preparation out of the sandbox core.

## Gateway correctness

Preserve host-matched upstream authorization, credential stripping, redirect boundaries and the gateway's restricted method policy. Keep credential scrubbing for tool output and model inputs as a separate defense. Treat the gateway as trusted infrastructure outside the sandbox or container, with upstream trust and route-specific credentials held there.

- Test `Gateway.connect()` with a local plain HTTP CONNECT proxy, a TLS proxy where supported, a direct route and `NO_PROXY`. Check authenticated CONNECT and TLS certificate verification for the origin, including what happens if CONNECT is refused. The project's Python 3.13 client sends CONNECT before wrapping the tunnel in TLS. The review's explanation for plain HTTP proxy failure therefore needs verification. Make the supported scheme behavior explicit and fix the failures the tests establish.
- Build upstream trust from system roots and CAs configured by the user or administrator. Avoid mutating a gateway-wide SSL context during a command. Key trust contexts by the applicable configuration and scope them to its routes. Keep project-provided CAs out of upstream trust, and keep the ephemeral gateway CA separate from upstream verification.
- Track environment references in npm usernames as well as password and token fields. Refresh credential and project-config discovery with the same per-operation view described in the containment proposal. Share workspace traversal and reuse parsed configs when identity and contents remain valid. Verify a newly discovered sensitive config is masked and its sanitized replacement is usable. Treat route and credential refresh as one preparation operation.

## Prepare only the toolchain the command needs

Use command intent and resolved tool entry points to select the adapter. A Gradle wrapper in the checkout is project context. It should trigger Gradle setup only for commands that invoke Gradle or explicitly request its environment. Defer Gradle cache metadata discovery and CA keystore generation to selected Gradle operations with the corresponding need. Review whether Cargo can keep stable source paths within its isolated cache to avoid rebuilding unchanged dependencies. Reuse prepared artifacts only under matching toolchain, route and trust inputs.

Move npm-family and Python registry setup, Cargo, Gradle/Java, corepack and model-cache handling behind a small environment preparation interface. Each adapter supplies environment changes, prepared files, permitted mounts and cleanup to the backend under an explicit command scope. Handle Linux loopback forwarding as backend transport with an explicit caller and lifecycle. Keep tool-specific support and version checks in the adapter or capability that needs them. On the container backend, start with ordinary container-local homes, and reuse only the registry or trust setup needed there. Retire Linux curl-only bridging from container paths once equivalent supported access is verified. For the host path, make supported localhost reachability explicit and test direct and proxied paths independently.

## Own shared resources explicitly

Give the harness a clear owner for the gateway, listener, CA, temporary directories and route registrations. Close per-command state in success, failure and cancellation paths. Release shared state when its owning session or workspace shuts down and in-flight work is drained. Make Cargo/Gradle preparation safe under concurrent requests through isolated staging and atomic publication where the data is reusable. Avoid shallow copies of the sandbox for fetch orchestration. Pass per-command limits and ownership explicitly, so one fetch cannot change another command's view or remove its files.

## Acceptance

- Package retrieval works with supported clients and with a local upstream proxy fixture. Verify credential scoping and redirect behavior using synthetic tokens and ensure concurrent routes cannot change each other's trust.
- An unrelated command in a Gradle checkout and a routed npm or uv command perform no Gradle keystore generation or metadata walk. Measure startup walks, per-command config reads and route preparation costs against a baseline.
- Concurrent Cargo and Gradle preparation, cancellation and repeated session cleanup leave no dangling routes or in-use files removed. Exercise Linux localhost and container network paths with their actual supported clients.
