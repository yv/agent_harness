---
title: Workspace containment and explicit host access
kind: concept
status: active
created: 2026-12-28
updated: 2026-12-28
related: [shell_permissions_concept.md, zones_concept.md, closed_world_docker_concept.md, local_sandbox_allowlist_concept.md, permission_policy_simplification_concept.md, registry_toolchain_isolation_concept.md]
---
# Workspace containment and explicit host access

Status: Phase 1 merged in PR #38; credential discovery refresh and direct checks are complete (PR #40). The 2-turn `outside` refusal flow from Phase 1 was superseded in PR #41 by declarative `scope.yaml` plus single-turn direct one-time approval for unscoped host commands. Continuous Git metadata protection remains planned here; narrowing the host filesystem view moved to [local_sandbox_allowlist_concept.md](local_sandbox_allowlist_concept.md).

## Phase 1 [done]

### Native write boundaries [done]

Native writes, edits and deletes use the resolved workspace or task scope. Headless runs with a sandbox also use its explicit writable roots, including its private temporary directory. Interactive native file tools treat the workspace as their default writable root. Outside targets and credential mutations require one-time approval. The prompt names the operation and resolved target. Execution checks the target, its parent and the verdict again after approval. The backend opens each component relative to a directory descriptor and rejects replacement symlinks. Delete operates on the final symlink itself.

### Explicit host execution [done]

Ordinary writes and approved unknown shell commands stay confined. `access: ["outside"]` requires one-time interactive approval, including for commands that need host tool logins or process visibility. Session grants cannot confer host execution. ACP returns a refusal when a shell sandbox is unavailable and the call has no explicit host request. Existing headless `--no-sandbox` runs still require the caller's CLI opt-in.

*Supersession note (2026-12-28, PR #41):* The 2-turn refusal dance (returning `Decision.REFUSE` on unscoped host commands and asking the model to retry with `access: ["outside"]`) is replaced by declarative `scope.yaml`: commands explicitly inside the declared scope run without prompting, while unscoped or out-of-scope host commands trigger a single direct one-time `Decision.ASK` (never rememberable, `keys=()`). Missing-sandbox fail-closed refusal remains unchanged.

### Login masking and Seatbelt credential ancestors [done]

Seatbelt and Bubblewrap hide configured tool login paths in offline and networked runs. Seatbelt derives ancestor pins through the workspace root from unreadable paths and login paths, including in its check and trial profiles. The phase uses the current credential path view.

Regression tests cover approval scope, target changes during approval, offline login masking and ancestor protection. The containment and sandbox regression suite passed 1,135 tests with 3 skipped on both macOS and Linux.

## File tools and shell use the same write boundary

Before Phase 1, the interactive gate left `Gate.writable` unset and the path check treated that as unrestricted. Native file operations used the local backend, so accepting ordinary edits could implicitly authorize an out-of-scope write.

- Give native writes an explicit workspace or task scope in every mode. Make `write_file`, `edit_file` and `delete` use the same scope and protected-path rules, with separate treatment for deleting a symlink and writing through one. Document host temporary directories and any other writable roots explicitly. Preserve stricter rules for harness settings, repository configuration and worker scope. Treat credential-file modification as sensitive in every mode, even within the workspace.
- Apply the boundary at the point of mutation. Resolve against the backend's actual root and enforce containment under symlink and directory changes between checking and use. Share path semantics across native tools and shell backends. As a follow-on, evaluate using the confined backend for native reads and searches too, with the same credential visibility rules.
- Keep ordinary writes and approved unknown commands inside the sandbox. Approval answers whether the operation may run under the displayed limits. Host execution requires a separate explicit `outside` grant and an ACP prompt that states the scope. Review known host-only exceptions individually and prefer purpose-built, narrowly scoped operations where available.
- Audit existing login, remote CLI, registry and localhost paths together with `leaves_sandbox()`, gate verdicts and ACP prompts. Preserve the supported access flows through explicit capabilities. Headless runs and workers should refuse host escape. Missing containment should be visible before execution, and a confined request should fail closed if its backend fails to start.

## Host filesystem and credential visibility

Hide tool login directories for offline commands as well as networked commands on both host backends. Keep separately authorized access to workspace credentials scoped to its purpose. In Seatbelt, pin workspace ancestors of masked credential paths against rename and unlink, up to the workspace root. Derive pins from the same path view used by the profile.

## Refresh credential discovery [done]

Shell calls, searches, and recursive mutations discover credential paths and project registry configs in one workspace walk. The permission gate and command sandbox use the refreshed paths. Registry preparation rereads the discovered configs, sanitizes copies and adds any credential-bearing originals it finds to that command’s masks. Credential scrubbing learns newly discovered and rotated values.

The walk includes Git-ignored files and honors the existing directory exclusions. If the walk cannot complete or hits the scan limit, the affected operation is refused. If discovery changes what needs approval while a call is waiting, the call needs a new decision. Refresh covers changes between operations, including branch switches. Files can still change after the scan or during a running command.

Regression tests cover new credential files, credential rotation, new or newly sensitive registry configs, and a config that changes while another tool call is waiting for approval. On MacOS, the full suite with live Seatbelt checks had 2,822 passes and 8 skips. On Linux, all five new cases passed with live Bubblewrap available. The full Linux suite had 2,798 passes, 31 skips, and one older-curl test failure reproduced on the baseline. That test predates the requirement for explicit approval to run outside the sandbox.

### Direct checks for named file operations [done]

Named reads, writes, edits, and single-file deletes check the supplied path and its resolved target. Check registry settings at those paths for literal credentials. Recheck at execution so a newly sensitive file requires approval. A delete checked as a single-file operation cannot recurse if its target becomes a directory. Search tools retain full discovery because their scope can cover a directory.

On MacOS, a warm `read_file` benchmark measured one interactive preflight and its execution check, with a stub model and file handler. The median fell from 26.4 ms to 0.59 ms in this checkout, from 513 ms to 0.67 ms with 10,000 synthetic files, and from 2.45 s to 0.66 ms with 50,000 synthetic files. These measurements exclude model latency and file-tool execution.

The full suite on MacOS passed 2,827 tests with 8 skipped. The new tests cover direct reads and mutations, a credential-bearing config reached through a symlink, full discovery for shell commands, searches and directory deletes, and refusal to recurse after a single-file delete check.

On Linux with live Bubblewrap, all five new direct-check regressions passed. The full suite had 2,803 passes, 31 skips, and the same older-curl failure recorded for the credential refresh baseline.

## Enforce Git metadata protection throughout execution [todo]

Protect Git metadata during execution, including absent entries such as `commondir`. If Bubblewrap cannot enforce this while allowing ordinary Git writes, keep Git metadata read-only and expose narrowly scoped Git operations for supported writes. Apply the same hook and configuration constraints to those operations. Check ordinary commits, worktrees, submodules and concurrent Git commands before retiring post-exit cleanup.

## Narrow the host filesystem view [dropped]

*Superseded on 2026-12-28 by [local_sandbox_allowlist_concept.md](local_sandbox_allowlist_concept.md)*, which specifies the full explicit read allowlist on both Linux (`bwrap`) and MacOS (`Seatbelt`), native read-tool alignment, private `/tmp`, and missing-tool escalation.

## Outside-workspace native edits

Allow an interactive user to approve one native edit or write outside the workspace. Show the resolved target and requested operation in the prompt. Bind approval to the individual call and target, require a new decision if either changes, and exclude this approval from session-wide grants. Keep existing stricter policy for protected paths. Headless runs and workers retain their fixed boundaries.

## Order of work

Start with native write enforcement, explicit host escape, login masking and credential ancestor protection. Then adopt fresh credential views and enforce Git protection throughout execution. Ship the narrower Bubblewrap filesystem in stages with native toolchain checks. The container proposal can proceed in parallel, and the classifier retirement depends on verified containment.

## Acceptance

- Exercise every permission mode with ordinary edits, protected files, credential files, worker scopes, symlink targets and delete semantics. Verify refusal or approval occurs before mutation and produces a permission trace.
- Verify ordinary writes, approved unknown commands and their child processes remain confined. Exercise explicit host access separately and confirm ordinary approvals and session grants cannot silently confer it.
- Use synthetic credential fixtures to verify login hiding, new files between commands, fresh registry configs and ancestor protection. Run the filesystem and Git metadata checks on each supported host backend.
- Verify approved network and localhost use under confinement, native toolchain startup and clear errors for unsupported backends.
