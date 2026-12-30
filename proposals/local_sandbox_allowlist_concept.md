---
title: Narrow local sandbox read allowlist and missing-tool escalation
kind: concept
status: active
created: 2026-12-28
updated: 2026-12-28
related: [workspace_containment_concept.md, shell_permissions_concept.md, java_projects_concept.md]
---
# Narrow local sandbox read allowlist and missing-tool escalation

Status: Phases 1–4 shipped in PR #42. Hands-on review should cover a real project on each OS, including a user-installed toolchain and the experience of approving an out-of-scope read or resolving a missing tool. Replaces the planned "Narrow the host filesystem view" item in `workspace_containment_concept.md` and supersedes the allow-read-all host sandbox assumption in `shell_permissions_concept.md`. Verified on MacOS with live Seatbelt `(deny default)` (2,899 passed, 11 skipped) and on Linux with live Bubblewrap 0.11.1 (2,872 passed, 31 skipped; all 257 sandbox, access, cargo, checks, gradle, registries, toolchain, and native-read tests passed; the only 7 failures are pre-existing baseline issues in `test_local.py` and `test_scope.py` on Linux).

## Problem

For local development outside Docker, `docs/permissions.md` calls for giving the agent the value of Homebrew-installed, system, and user-configured toolchains in common locations while **escalating cleanly when a program, runtime, or library is unavailable**—rather than letting the agent probe arbitrary host directories (such as a JVM bundled inside an installed macOS `.app` or another user's unsecured SSH keys).

Today both OS sandboxes implement the opposite model:

1. **Allow-read-all + narrow denylist:** macOS Seatbelt starts with `(allow default)` (`runtime/sandbox.py`), and Linux Bubblewrap mounts `--ro-bind / /`. Both only mask discovered workspace credential files and 9 login paths under the *current* user's `~`. Everything else on disk is readable: `/Applications/*.app` (bundled app JVMs/Python runtimes), `/Users/<other>/.ssh` (other users' unsecured keys), unrelated repositories in `$HOME`, browser profiles, and personal files.
2. **Unsandboxed native reads:** `read_file`, `grep`, `ls`, `glob`, and code search run in-process outside the OS sandbox and only check credential patterns (unless `scope.filesystem.read_roots` is manually configured).
3. **Shared host `/tmp`:** interactive `verdict.code` commands mount host `/tmp` (`/private/tmp`) writable, mixing agent temporary files with host process temp files.
4. **Probing instead of escalating:** when a toolchain is missing (for example, no JDK in `PATH`), the agent either hunts across `/Applications` and `/Library`, or triggers opaque macOS Seatbelt trial failures (`coreservicesd`, `sysctl-write`) instead of surfacing a clear, actionable escalation to the user.

## Goal

1. **Explicit read allowlist on both Linux and MacOS** so only the workspace, minimal OS runtime libraries, declared/standard toolchain roots, and private temp/home directories are visible.
2. **Same read boundary for native file tools and shell commands** so `read_file` and `grep` cannot read host locations hidden from the shell.
3. **Private `/tmp` and private `$HOME` by default** with no accidental exposure of unrelated host files or other users' directories.
4. **Clear missing-tool / missing-library escalation** that stops probing immediately and tells the user (and agent) which tool or runtime is unavailable in the allowed roots and how to provide it.

## Design

### 1. Explicit read allowlist on Linux (`bwrap`)

Replace `--ro-bind / /` with an explicit read-only mount list:

- **Workspace:** `--bind <workspace> <workspace>` (or `--ro-bind` in read-only profiles), plus declared `scope.filesystem.write_roots`, keeping existing `.git` metadata, `.agent-harness/scope.yaml`, and credential masks intact.
- **Private `$HOME` and `/tmp`:** empty `--tmpfs` at `$HOME` (with only explicitly needed read-only toolchain shims or sanitized tool configs mounted in) and private `--bind <session_tmp> /tmp` (removing host `/tmp` sharing by default).
- **Minimal OS runtime:** `--ro-bind` for `/usr`, `/bin`, `/sbin`, `/lib`, `/lib64` (where present), `/dev`, `/proc`, and a minimal `/etc` subset (`/etc/ld.so.cache`, `/etc/ld.so.conf*`, `/etc/ssl`, `/etc/ca-certificates`, `/etc/localtime`, `/etc/nsswitch.conf`, `/etc/hosts`, `/etc/resolv.conf` only when network is on; never `/etc/shadow`, host keys, or arbitrary host configs).
- **Approved toolchain roots:** standard system/package locations (`/opt`, `/usr/local`, `/home/linuxbrew/.linuxbrew` if present) plus user-declared `scope.filesystem.read_roots` (and `scope.filesystem.toolchains` if split out). Everything under `/home/*` outside the workspace and declared roots—including other users' homes and unrelated repos—is completely absent from the mount namespace.

### 2. Explicit read allowlist on MacOS (`Seatbelt`)

Replace `(allow default)` in `Seatbelt.profile` with **`(deny default)`** and explicit read allowlists:

- **Allowed read roots:**
  - Workspace, declared `scope.filesystem.write_roots`, declared `scope.filesystem.read_roots`, and private session `$TMPDIR` (plus symlink-resolved targets of allowed toolchain binaries).
  - Standard macOS runtime & developer roots: `/System`, `/usr/lib`, `/usr/bin`, `/bin`, `/sbin`, `/usr/share`, `/usr/include`, `/Library/Developer/CommandLineTools`, `/Library/Java/JavaVirtualMachines`, `/opt/homebrew`, `/usr/local`, `/private/etc/ssl`, `/private/etc/hosts`, `/private/etc/resolv.conf` (when network is on), `/private/var/db/dyld`, `/dev`.
  - Minimal metadata (`file-read-metadata`) on ancestor directories needed for `realpath`/`stat` traversal without granting `file-read-data` or directory listing on `/Users` or `/Applications`.
- **Explicitly excluded by default:**
  - `/Applications` and `~/Applications` (blocks discovering or executing a JVM, Python, or helper embedded inside an installed macOS `.app` bundle).
  - `/Users/*` outside the workspace and explicitly declared `scope.filesystem.read_roots` (blocks other users' homes/unsecured SSH keys, unrelated checkouts, `~/Documents`, `~/Desktop`, browser profiles, and unenumerated credential files).
  - Host `/private/tmp` (commands use the session's private `TMPDIR` instead of host `/tmp`).
- **Symlinked toolchains:** when the user configures a toolchain root (e.g., Homebrew Cellar or `mise`/`pyenv`/`nvm`/`rustup` directory in `scope.filesystem.read_roots`), resolve its symlinks at sandbox setup so allowed executables can load their own libraries without opening the rest of `$HOME`.

### 3. Align native file and search tools

Apply the same effective read boundary `(workspace, *scope.filesystem.read_roots, private_tmp)` to `read_file`, `grep`, `ls`, `glob`, and subagent code-search tools—even when `scope.filesystem.read_roots` is empty (defaulting to workspace + standard read-only toolchain docs only when explicitly configured, and asking once for any outside native read in interactive mode / refusing in headless mode).

### 4. Clean missing-tool and missing-library escalation

Instead of letting the agent probe host directories or relying on fragile macOS log-scraping trials:

- **Toolchain inventory at startup:** inspect the allowed `PATH` entries (filtered strictly to allowed read roots—dropping any `PATH` entries under `/Applications` or undeclared `$HOME` subdirectories unless listed in `scope.yaml`).
- **Structured missing-tool detection:** when a confined command fails because an executable, runtime, or shared library is unavailable inside the allowed roots (e.g., exit 127 / `command not found`, `Unable to locate a Java Runtime`, `No such file or directory` on a binary outside allowed roots, or read denial on an excluded root like `/Applications` or another home directory):
  - Return a structured refusal/escalation notice naming the missing program or runtime and the active allowed roots.
  - Instruct the agent **not to probe other locations** and instead stop and ask the user to either install the tool in a standard location (e.g., Homebrew), declare its root in `scope.yaml` (`filesystem.read_roots`), or switch to a devcontainer (`environment: container`).
  - Surface a concise, actionable escalation message in ACP (never blaming internal macOS daemons like `coreservicesd`).
- **Prompt guidance:** add one line to the orchestrator and worker prompts reinforcing that missing tools/runtimes should be escalated to the user rather than hunted across the host filesystem.

## Open questions

### Q1: Which user-home toolchain directories should be allowed by default vs. opt-in in `scope.yaml`? [done]

Many developers install runtimes under `$HOME` (`~/.cargo/bin`, `~/.rustup`, `~/.local/bin`, `~/.local/share/mise`, `~/.nvm`, `~/.pyenv`, `~/.sdkman`, `~/.asdf`, `~/go/bin`). Options:
- **a.** Allowlist only system + Homebrew (`/opt/homebrew`, `/usr/local`, `/Library/Java/JavaVirtualMachines`, `/Library/Developer/CommandLineTools`) by default, plus auto-detected **read-only** `$PATH` toolchain directories explicitly confirmed in `scope.yaml` (or prompted once on first session).
- **b.** Curate a narrow built-in list of known toolchain installation directories under `$HOME` (read-only, excluding config/credentials files) while blocking all other `$HOME` paths and all of `/Applications`.

Decision: detect any PATH additions from ~/.bashrc or ~/.zshrc plus common known locations for commandline tools (read-only, resolving toolchain prefixes and symlink targets while keeping `/Applications`, `~/Applications`, other users' homes, and login/credential directories blocked unless explicitly declared in `scope.yaml` `filesystem.read_roots`).

### Q2: How should interactive commands that write to `/tmp` behave once host `/tmp` is privatized? [done]

Today `TMPDIR` already points to the session's private temp directory, and `commands.yaml` treats `/tmp` as ephemeral. On Linux `bwrap` can bind `<session_tmp>` directly onto `/tmp` so literal `/tmp/foo` works seamlessly without touching host `/tmp`. On MacOS Seatbelt cannot remount `/private/tmp`, so literal `/tmp/foo` either:
- **a.** Requires commands to use `$TMPDIR` (closing host `/private/tmp` completely), or
- **b.** Allows a per-session subdirectory `/private/tmp/harness-<id>/` while denying the rest of `/private/tmp`.

Decision: Create a per-session subdirectory `/private/tmp/harness-<id>/` and set it as TMPDIR. Close host `/private/tmp` everywhere on MacOS (including interactive and check profiles), and guide the agent to write temporary files to `$TMPDIR`.

## Phases

### Phase 1: Explicit `bwrap` read allowlist and private `$HOME` / `/tmp` on Linux [review]

- [x] Inventory minimal `/etc` and runtime library mounts required by Python, Node, uv, npm, pnpm, bun, Cargo, Go, Java/Gradle, git, and ripgrep on Linux
- [x] Replace `--ro-bind / /` in `Bubblewrap.arguments` with explicit read-only allowlist mounts, private `$HOME` tmpfs, and private `/tmp` bind mount
- [x] Filter `PATH` to allowed roots and verify that other users' `/home/*`, unrelated repos, and unenumerated host secrets are invisible inside `bwrap`

### Phase 2: Explicit Seatbelt `(deny default)` read allowlist on MacOS [review]

- [x] Replace `(allow default)` in `Seatbelt.profile` with `(deny default)` and explicit read allowlists covering system frameworks, CommandLineTools, Homebrew, workspace, declared `scope.filesystem.read_roots`, and resolved toolchain symlinks
- [x] Block `/Applications`, `~/Applications`, and `/Users/*` outside the workspace and declared roots; verify bundled macOS app JVMs and other users' directories/SSH keys are unreadable
- [x] Remove host `/private/tmp` write sharing in favor of private `$TMPDIR` (per Q2) and run the full live sandbox suite on MacOS

### Phase 3: Align native file and search tools with the read allowlist [review]

- [x] Enforce the workspace + `scope.filesystem.read_roots` + private temp read boundary in `Gate._check_read` and `Gate._check_search` by default (not only when `read_roots` is explicitly non-empty), plus `ls` and `glob` (keeping `/handoffs/` and harness history readable)
- [x] Require one-time approval for out-of-scope native reads in interactive mode (and refuse in headless/subagent runs)

### Phase 4: Missing-tool escalation and diagnostics [review]

- [x] Filter inherited `PATH` to allowed roots at session start and record available/dropped roots in `harness scope show`
- [x] Detect missing-tool / missing-runtime / excluded-root failures and return a structured escalation telling the agent to stop probing and naming how the user can provide the tool (`scope.yaml` `filesystem.read_roots`, Homebrew, or `environment: container`)
- [x] Add regression tests covering blocked `/Applications/*.app` JVM probing, blocked sibling-user `.ssh` reads, allowed Homebrew/declared toolchain execution, and missing-tool escalation

## Acceptance

- On both MacOS and Linux, sandboxed shell commands and native read tools cannot read `/Applications/*.app` (or other installed GUI apps), another user's home or `.ssh` directory, or unrelated repositories in `$HOME`.
- Standard Homebrew/system toolchains and user-declared `scope.filesystem.read_roots` work cleanly for Python, Node, Rust, Go, and Java/Gradle without disabling the sandbox.
- When a required program or runtime is missing from the allowed roots, the harness escalates clearly with actionable options instead of letting the agent probe arbitrary disk locations.
- Full test suite passes on both MacOS and Linux with live Seatbelt and Bubblewrap enabled.
