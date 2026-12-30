---
title: A smaller permission policy and classifier
kind: concept
status: draft
created: 2026-12-28
updated: 2026-12-28
related: [workspace_containment_concept.md, closed_world_docker_concept.md, local_sandbox_allowlist_concept.md, registry_toolchain_isolation_concept.md, shell_permissions_concept.md, script_analysis_concept.md]
---
# A smaller permission policy and classifier

Status: Draft. Interactive sessions should run unclassified commands confined by default once the containment changes are verified.

## Define the policy before removing mechanisms

Use classification to identify actions that matter to the user and narrow access where possible. Retain checks for known destructive operations, credential access, protected writes, installations, remote mutations and explicit escalation. Keep the existing ask points for those actions and for known edits in modes that require edit approval. Preserve headless and worker policy differences, including read-only and task-scoped profiles. Keep policy data independent of the optimizer bundle and continue tracing policy versions and access decisions.

In interactive sessions, allow an unclassified command to proceed under the session's default confinement, with sensitive actions and access still subject to policy. Document workspace writes as part of that default where the sandbox permits them. Preserve a clear approved path for anything requiring additional access. Tighten any modes that promise read-only execution by relying on the backend's read-only policy. A writable sandbox cannot guarantee recognition of arbitrary destructive operations inside its writable root. Keep remote actions capability-gated and record what the process was actually granted.

Apply containment first. Then replay representative traces with the existing and proposed policy. Compare prompt counts by mode, denied operations, task completion, latency and the macOS/Linux differences. Use the existing script-analysis trace corpus as a starting point and include inline Python and JavaScript, Git hooks, check runners and unfamiliar commands that need network or write access.

## Retire redundant analysis in stages

- Stop expanding the general Python and JavaScript analyzers. While they remain in use, fix JavaScript environment destructuring coverage and make interpreter dispatch explicit so unsupported languages yield an unknown classification. Verify that retained secret and destructive checks still apply to supported script forms and preserve worker behavior when classification is inconclusive.
- Remove general script proof and automatic macOS denial-log trials after the replay and backend acceptance checks. Decide which narrow checks to keep from measured policy effects. Keep check-specific copy-on-write execution only where it gives a tested workspace-integrity benefit. Compare the Linux overlay check path separately from speculation and include trial subprocess cost and output fidelity in the baseline.
- Reduce shell analysis to the syntax needed for access and policy signals. Keep shell structure for nested commands, redirects and working directories where those checks depend on it. If script analysis remains during the transition, measure the JavaScript AST bridge and load fields on demand where the current eager probing matters. Prefer deleting duplicated language-specific propagation over maintaining a shared proof engine.
- Split policy code along current entry points as responsibilities move. Separate shell effect detection, file path decisions and MCP policy from decision orchestration. Move process and backend-specific behavior out of the gate where it can be expressed as a capability. Refactor the classifier and sandbox around components with independent tests as their scope shrinks.

## Reuse one decision for each stage of a call

Compute a verdict once for preflight in a shared call context and reuse it for the interrupt decision, description and prompt. Key it by session and tool call identity, normalized arguments and applicable mode, policy and workspace state. Revalidate path-sensitive and permission-sensitive inputs at execution and after an interrupt changes them. Discard preflight state after the call. A cached verdict cannot authorize a different command, stale path view or broader access. Measure AST parsing, executable lookup and Git subprocess counts, including the second classification pass for unnamed-file handling, and reuse intermediate analysis where the inputs match.

Report structured backend failures when the backend can determine the cause. Treat heuristic stderr matches for missing network, Git push and package fetch errors as hints for the user or agent. Require structured policy authorization before retrying with greater access, and retry only when the operation is safe to repeat.

## Acceptance

- Trace replay shows where the new default saves prompts, which operations still prompt or refuse and what the platform-specific costs are. Set removal criteria from the baseline before deleting the remaining trial and analyzer code.
- Permission tests cover known sensitive actions, unknown commands under confinement, strict runs, worker scope and mode changes during an interrupt.
- A single unchanged preflight classification serves the ACP prompt and its description. Execution refreshes mutable inputs as required, and traces identify the effective decision and capabilities.
