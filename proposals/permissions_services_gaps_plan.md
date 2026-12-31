---
title: Permissions and Services tabs vs actual enforcement
kind: plan
status: active
created: 2026-12-31
updated: 2026-12-31
related: [settings_app_concept.md, local_sandbox_allowlist_concept.md, permission_policy_simplification_concept.md, closed_world_docker_concept.md]
---
# Permissions and Services tabs vs actual enforcement

Status: Active on 2026-12-31. Phases 1, 2, and 3 are built and waiting for review.

## Problem

The settings window (`apps/settings`) has two tabs that describe what an agent may reach:

- **Permissions**: the project filesystem tree (`Off limits`, `Read only`, `Writable`), **Elsewhere on this computer** (`read_roots` / `write_roots`), and **SSH hosts** (`services.ssh.hosts`).
- **Services**: effective session environment, **Repository permissions** (`repositories` + ceilings), **GitHub** and **Hugging Face** service scopes, and **CLI plugins** (including protected login paths and per-command effects).

An audit comparing both tabs against the actual enforcement in sandboxing (`src/agent_harness/runtime/sandbox.py`, `container.py`, `context.py`, `toolchain.py`) and static checks (`src/agent_harness/permissions/policy.py`, `classifier.py`, `scope.py`, `repositories.py`, `plugins.py`, `credentials.py`) found 11 concrete gaps, grouped into three categories:

1. **Enforcement bypasses**: places where the agent can exceed a limit displayed as enforced.
2. **Static-check contradictions**: places where static checks disagree with both the UI and the sandbox.
3. **Visibility and UI-vs-reality gaps**: active limits, ceilings, or platform/mode differences that the tabs hide or misstate.

## Audit findings

### 1. Enforcement bypasses

1. **Scoped `gh` and `hf` commands can read and upload `deny_roots` and arbitrary host files outside the sandbox.**
   In `src/agent_harness/permissions/policy.py` (`_scope_decision`), auto-allowed scoped service commands run with `outside=True` (outside Seatbelt/Bubblewrap). When `path_rules` is active, `_scope_decision` only checks `not any(p.remote and p.remote.paths for p in result.parts)`. However, `RemoteUse.paths` (`src/agent_harness/permissions/remote.py`) only collects `kind == "path"` (local *write* targets). It omits `kind == "sends"` (`gh ... --body-file`, `gh release upload`, `gh gist create`, `hf upload`), `kind == "body"` (`gh api --input`), and `kind == "field"` `@FILE` values (`gh api -F body=@...`). With `allow_write: true`, `gh issue create --title x --body-file private/secret.txt` or `hf upload org/repo private/secret.txt --private` is auto-approved outside the sandbox and uploads an off-limits file or any file outside `read_roots`. The same check also ignores `writes_here: true` commands with no explicit `path` argument (e.g. `hf download` or `gh repo clone` writing into a `read_only_roots` workspace).

2. **Bubblewrap skips non-existent `deny_roots` and `read_only_roots` paths.**
   The Permissions tab displays rules on missing paths (`(not there now)`) as **Off limits** or **Read only**. On macOS, Seatbelt denies creating or writing them via `(deny file-write* (subpath ...))`. On Linux, `Bubblewrap._path_mounts` (`src/agent_harness/runtime/sandbox.py`) skips any path where `not os.path.exists(path)`, allowing a shell command inside Bubblewrap to create and write files at a path marked **Off limits** or **Read only**.

3. **`services.ssh.hosts` checks can be bypassed via paths, wrappers, file-transfer tools, and host spelling.**
   The Permissions tab states: *"Read only: commands that only read run without a question, and changes are refused. Off limits: refused."* In `src/agent_harness/permissions/scope.py` (`evaluate_ssh`):
   - `words[0]` is matched literally against `("ssh", "scp", "sftp", "rsync")`. Invoking `/usr/bin/ssh`, `command ssh`, or `env ssh` bypasses `evaluate_ssh` and falls through to `ASK` even for an **Off limits** host.
   - `scp`, `sftp`, and `rsync` return `None` after the `deny` check, so writing to a **Read only** host (`scp local readonly-host:/tmp/`, `rsync -a . readonly-host:/app/`) is not refused; it falls through to `ASK`.
   - `deny` normalizes hosts via `_ssh_name()` (stripping `user@` and lowercasing), whereas `read` and `write` check exact string membership (`host not in hosts`). If `web` is **Read only**, `ssh deploy@web rm -rf /` or `ssh WEB rm -rf /` is not refused. Conversely, marking `deploy@web` **Off limits** also blocks `admin@web` and `web`, which is broader than *"Named as in the ssh command"*.
   - `git clone ssh://denied-host/repo` (`words[0] == "git"`), `ssh -Jdenied-host ...`, and `ssh -o ProxyJump=denied-host ...` are not matched by `evaluate_ssh`.
   - On a **Read only** host, remote commands where `_judge_remote` returns `None` (e.g. `FOO=1 rm -rf /`, `python3 -c ...`) return `ASK` instead of `REFUSE`.

4. **`repositories:` scope only covers `git` and `gh`, with no sandbox enforcement.**
   In `src/agent_harness/permissions/classifier.py`, `part.repository_uses` is only populated for `git` and plugins mapped to `"github"` (`gh`).
   - Other clients (`curl`/`wget` to GitHub/Forgejo/GitLab APIs, `hf`, `glab`, `tea`, `ssh git@...`, or Python/Node scripts) never populate `repository_uses` and are not refused by `repositories:`.
   - Even if a user adds `huggingface.co` in the Services tab's Repository permissions tree, `hf` commands ignore `repositories:` and only consult `services.huggingface`.
   - Neither Seatbelt nor Bubblewrap enforces repository boundaries once a command runs with network or `outside=True`.

5. **Plugin `login_files` with absolute `/` paths are not hidden in the sandbox.**
   The Services tab displays `Protected login paths` as the union of `plugin.login_files` and `plugin.login_places`. `login_places` is added to `limits.logins` (hidden in Seatbelt and Bubblewrap), whereas `login_files` is added to `credentials.files`. `discover_workspace` (`src/agent_harness/permissions/credentials.py`) only scans the workspace and `~/...` patterns under `$HOME`; absolute `/...` paths in `login_files` (permitted by `parse_plugin`) are never added to `limits.unreadable`.

### 2. Static-check contradictions

6. **Writable outside folders (`write_roots`) cannot be read by native file tools without asking or failing.**
   In the Permissions tab, setting a folder under **Elsewhere on this computer** to **Writable** (*"it can read and change"*) writes it only to `filesystem.write_roots` (`apps/settings/core/src/model.rs`). Both sandboxes allow reading and writing `write_roots`. However, `Gate._check_read_boundary` (`src/agent_harness/permissions/policy.py`) checks only `[self.workspace, *self.scope.filesystem.read_roots]`, omitting `write_roots`. Native `read_file`, `ls`, `glob`, and `grep` therefore prompt (or refuse in headless/subagent runs) on a folder the user explicitly marked **Writable**.

7. **The shell classifier (`classifier.py`) is unaware of `write_roots`, `read_roots`, `read_only_roots`, and `deny_roots`.**
   `_locate()` only classifies paths as `"inside"` (workspace), `"temp"`, or `"outside"`.
   - Shell writes to a folder marked **Writable** in `write_roots` are classified as targeting `"outside"` (`confined=False` / `ASK` / `DESTRUCTIVE`), contradicting both the Permissions tab and the sandbox.
   - Shell commands explicitly targeting `deny_roots` or `read_only_roots` are not caught statically, leaving enforcement entirely to the sandbox (which fails for Bubblewrap non-existent paths and `outside=True` commands).

### 3. Visibility and UI-vs-reality gaps

8. **The Permissions tab ignores workspace (`.agent-harness/scope.yaml`) and governance (`/etc/agent-harness/scope.yaml`) ceilings.**
   Unlike the Services tab (which calls `inspect_permissions` and displays `repository_ceilings` and governance flags), the Permissions tab reads only the user's `scope.yaml` (`apps/settings/core/src/store.rs`). Workspace or governance `deny_roots`, `read_only_roots`, narrowed `read_roots`/`write_roots`, and narrowed/denied `services.ssh.hosts` are invisible. If workspace or governance sets `environment: container`, the Permissions tab does not know, permits saving `deny_roots`/`read_only_roots`, and causes the next session to refuse to start.

9. **Container mode limits are incomplete in both tabs.**
   - The Permissions tab warns about `deny_roots`/`read_only_roots` in container mode, but still lets the user add and edit **Elsewhere on this computer** (`read_roots`/`write_roots`) and **SSH hosts** with no notice—even though container sessions never mount extra host roots (`src/agent_harness/runtime/context.py`) and always refuse `outside=True` commands like `ssh` (`src/agent_harness/permissions/policy.py`).
   - The Services tab displays `GitHub service settings: Scoped reads Enabled` (and Hugging Face scoped writes) even when `Environment for a new session · Container` prevents host-side `outside=True` commands from running (only anonymous `hf download` via container egress works).

10. **Implicit sandbox and policy boundaries contradict the Permissions tab copy.**
    - **More open than shown (shell sandbox)**: **Elsewhere on this computer** states *"The rest of the disk stays closed; the agent has to ask."* In reality, `src/agent_harness/runtime/toolchain.py` automatically opens read access in the shell sandbox to OS runtime directories, `/opt/homebrew`, `/usr/local`, ~30 `$HOME` toolchain subdirectories (such as `~/go`, `~/.local/bin`, `~/.nvm`, `~/.pyenv`, `~/.cache/huggingface/hub`), `PATH` and shell RC directories (plus promoted parents and symlink targets), and `CARGO_HOME`/`GRADLE_USER_HOME`/`XDG_CACHE_HOME`/`COREPACK_HOME` subpaths. Native file tools do not include these roots, creating a shell-vs-native discrepancy.
    - **More closed than shown**: Inside a green **Writable** workspace, credential files (`.env`, `*.pem`, etc.), `.git/hooks`, `.git/config`, `.agent-harness/scope.yaml`, and installed packages remain restricted. Adding a protected login path (e.g. `~/.ssh`, `~/.aws`) under **Elsewhere on this computer** shows green/blue in the UI, but `sandbox.py` still hides `limits.logins` after `_read_allow_rules`/`_path_rules`.

11. **Several active `scope.yaml` sections are absent from both tabs.**
    Neither tab displays `network` (`mode`, `hosts`, `deny_hosts`, `governance_deny_hosts`, container `rules`), `services.kubernetes`, `services.aws`, `container` settings (`runtime`, image/compose/devcontainer, resource limits), `filesystem.cache_mode`, or effective narrowed `services.ssh.hosts`.

## Plan

### Phase 1: Close high-severity static-check and sandbox bypasses [review]

Fix the cases where an agent can bypass a limit that the UI displays as enforced.

- [x] **Check remote plugin input/output files against `path_rules` and read boundaries**: extend `RemoteUse` (`src/agent_harness/permissions/remote.py`) to expose `reads: tuple[str, ...]` from `sends`, `body`, and `@FILE` `field` arguments. In `Gate._scope_decision` (`src/agent_harness/permissions/policy.py`), refuse any scoped remote command whose `reads` hit `path_rules.closes(...)` or fall outside `[workspace, *read_roots, *write_roots]`, and block `outside=True` auto-allow when `path_rules` is active and a command has `writes_here: true` targeting a read-only or closed directory.
- [x] **Harden `evaluate_ssh` (`src/agent_harness/permissions/scope.py`)**:
  - Normalize command names (`os.path.basename(words[0])`, and unwrap `command` / `env` prefixes or inspect `Part` after wrapper stripping in `classifier.py`) so `/usr/bin/ssh` and `command ssh` cannot bypass `services.ssh.hosts`.
  - Match `read` hosts case-insensitively and consistently with `user@host` (a bare host rule `web: read` covers `user@web` for refusing writes, while keeping `deny` exact or explicitly documented when `user@host` is specified).
  - Refuse any non-`READ` remote command on a `read` host (including unclassified commands where `_judge_remote` returns `None`, not only known `WRITE`/`DESTRUCTIVE` commands), and update the Permissions tab hint to match.
  - Refuse `scp`, `sftp`, and `rsync` when writing to a `read` host (or any non-read transfer targeting a `read` host).
  - Detect denied hosts in `-J`/`--ProxyJump`/`-o ProxyJump=...` and in `git` SSH URLs (`ssh://denied-host/...`, `user@denied-host:...`).
- [x] **Enforce non-existent `deny_roots` and `read_only_roots` in Bubblewrap (`src/agent_harness/runtime/sandbox.py`)**: when a `deny_roots` or `read_only_roots` path does not exist yet on Linux, either bind-mount its nearest existing ancestor read-only (when that does not break sibling writes) or enforce static refusal in `Gate.check()` for shell commands targeting non-existent closed/read-only paths, and document the residual limit for dynamically constructed paths.
- [x] **Hide absolute `/` plugin `login_files` in the sandbox**: include non-glob absolute `login_files` in `limits.unreadable` (or `limits.logins`) in `src/agent_harness/permissions/credentials.py` / `runtime/sandbox.py` so every path listed under **Protected login paths** in the Services tab is enforced in the sandbox.

As built (2026-12-31): `Gate._decide` statically refuses shell writes whose `part.touches` target a `deny_roots` or `read_only_roots` path (including non-existent paths on Linux without mutating the host workspace); `plugins.merge` adds `login_files` into `credentials.logins` and `discover_workspace` also collects existing non-glob absolute `rules.files`.

### Phase 2: Align static checks with `write_roots`, `read_roots`, and `path_rules` [review]

Remove contradictions between the Permissions tab, native file tools, the shell classifier, and the sandbox.

- [x] **Align native read checks with `write_roots` and discovered toolchain roots**: update `Gate._check_read_boundary` (`src/agent_harness/permissions/policy.py`) to include both `self.scope.filesystem.write_roots` and the session's discovered toolchain `read_roots` alongside `workspace` and `read_roots`, so native file tools and the shell sandbox enforce the exact same read boundary.
- [x] **Make `classifier.py` scope-aware**: pass `write_roots` (and `path_rules`) into `ClassifierConfig` so `_locate()` recognizes `write_roots` as writable-in-scope rather than `"outside"`, and static checks refuse shell commands whose resolved targets directly read `deny_roots` or write `deny_roots`/`read_only_roots`.
- [x] **Cover `hf` and API URLs under `repositories:`**: extend `classifier.py` to populate `repository_uses` for `hf` (`huggingface.co/<owner>/<repo>`) and for `curl` requests targeting recognized repository API endpoints (`/repos/<owner>/<repo>` on `api.github.com`, `huggingface.co/api/...`, or configured hosts). Show `huggingface.co` ("Hugging Face") alongside GitHub in the Services tab's Repository permissions tree, and keep service-specific flags (`allow_public`, auto-allow toggles) under `services.*`.

### Phase 3: Surface effective ceilings, implicit limits, and missing sections in the settings app [review]

Make the Permissions and Services tabs reflect what the harness actually enforces.

- [x] **Extend `inspect_permissions` (`src/agent_harness/permissions/scope_command.py`)**: include effective `filesystem` rules + workspace/governance ceilings, effective `services.ssh.hosts` + ceilings, `network` (`mode`, `hosts`, `deny_hosts`, `governance_deny_hosts`, `rules`), `services.kubernetes`, `services.aws`, `container`, `filesystem.cache_mode`, discovered toolchain `read_roots`, and protected login paths.
- [x] **Show ceilings and implicit protections in the Permissions tab (`apps/settings/ui/main.js`)**:
  - Overlay workspace and governance ceilings on the filesystem tree and SSH hosts (using the same "Limited to …" pattern as `repositories.js`), and use effective `environment` so workspace/governance container mode is detected before save.
  - Warn when a user adds a protected login path (e.g. `~/.ssh`, `~/.aws`) under **Elsewhere on this computer** that the sandbox keeps hidden regardless of scope.
  - Clarify the **Elsewhere on this computer** hint to note that discovered CLI toolchains are readable (in both shell and native file tools, with a collapsible list from `inspect_permissions`), and note inside the tree that credential files and `.git` hooks/config stay protected.
  - In container mode, clearly mark **Elsewhere on this computer** and **SSH hosts** as inactive/unsupported in container sessions (not just `deny_roots`/`read_only_roots`).
- [x] **Complete the Services tab (`apps/settings/ui/services.js`)**:
  - Display `network`, `services.kubernetes`, `services.aws`, `container`, and `filesystem.cache_mode` (read-only, matching the existing GitHub/Hugging Face sections).
  - In container mode, annotate host-side `services.github` / `services.huggingface` rules as unavailable in container sessions (except anonymous `hf download` when `huggingface.co` is in `network.hosts`).
  - Show **Hugging Face** (`huggingface.co`) alongside **GitHub** (`github.com`) in **Repository permissions** (`apps/settings/ui/repositories.js`), and clarify which clients are statically enforced (`git`, `gh`, `hf`, and recognized API `curl` calls) and that repository scope is a static check rather than a network-level sandbox filter.

## Decisions

### Q1: Should `read` SSH hosts refuse unclassified remote commands? [done]

Today `evaluate_ssh` refuses known `WRITE`/`DESTRUCTIVE` remote commands on a `read` host, but returns `ASK` when `_judge_remote` returns `None` (e.g. `ssh readonly-host 'python3 -c ...'` or `ssh readonly-host 'FOO=1 rm -rf /'`). Options:
- **a.** Keep `ASK` for unclassified remote commands and update the Permissions tab hint to say *"known changes are refused; anything else asks"*.
- **b.** Refuse all non-`READ` remote commands on a `read` host (strict read-only).

Decision (2026-12-31): **b.** A `read` SSH host must refuse anything that is not provably read-only.

### Q2: How should `repositories:` and `services.github` / `services.huggingface` relate long-term? [done]

Right now the Services tab shows both editable `repositories` (a ceiling for `git` + `gh`) and read-only `services.github` / `services.huggingface` (auto-allow + `allow_public` + governance patterns). Options:
- **a.** Keep both, extend `repositories:` to `hf`, and explain the distinction (ceiling vs auto-allow) in the Services tab.
- **b.** Converge `services.github` and `services.huggingface` repository patterns onto the `repositories:` tree so there is a single place to configure repository access, keeping only service-specific flags (`allow_public`, auto-allow toggles) under `services.*`.

Decision (2026-12-31): Show **Hugging Face** (`huggingface.co`) repositories alongside **GitHub** in the Repository permissions tree in the UI, enforce `repositories:` on `hf` as well as `git`/`gh`, and keep service-specific flags (`allow_public`, auto-allow toggles) under `services.*`.

### Q3: Should native file tools allow discovered toolchain roots, or stay narrower than the shell sandbox? [done]

`runtime/toolchain.py` opens discovered toolchain roots read-only in the shell sandbox, while `Gate._check_read_boundary` restricts native `read_file`/`ls`/`grep`/`glob` to `workspace`, `read_roots` (and `write_roots` after Phase 2), and `private_tmp`. Options:
- **a.** Keep native file tools narrower (requiring an explicit `read_roots` entry or one-time approval to read toolchain files directly) and document the difference in the Permissions tab.
- **b.** Pass the discovered toolchain `read_roots` to native read checks as well so shell and native reads have the exact same boundary.

Decision (2026-12-31): **b.** The shell-vs-native discrepancy was unintentional; all tools should share the same read boundary.
