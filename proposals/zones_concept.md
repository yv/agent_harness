---
title: Zones for permission decisions
kind: concept
status: active
created: 2026-12-27
updated: 2026-12-28
related: [shell_permissions_concept.md, infrastructure_plugins_concept.md, local_sandbox_allowlist_concept.md, worker_subagent_concept.md, archive/workaround_classifier_concept.md]
---
# Zones for permission decisions

Status: written on 2026-12-27. The installed-directory protection shipped in PR #32. Phase 1 (built-in local ephemeral zones without configuration) and Phase 2 (checks in `ask`) are merged (PR #27) and await hands-on use on MacOS. **Deprecated on 2026-12-28:** `zones.yaml` as a separate configuration file (Q3 and Phase 3) is dropped and superseded by declarative `scope.yaml` (PR #41, with `harness scope show | check`) and [local_sandbox_allowlist_concept.md](local_sandbox_allowlist_concept.md). Phase 4 (Kubernetes remote zones) stays parked and its configuration belongs in `scope.yaml`.

## Problem

A decision today depends on what a command does, and hardly on what it does it to. `rm -rf build` and `rm -rf src` are the same to the policy. The user's idea:

- Writing a local cache (`__pycache__`) is fine even in `ask`, and so is removing `build/` or `dist/`, if they hold nothing that has to outlive the session.
  Such files are usually not in git and are named in `.gitignore`.
- The same idea could hold elsewhere: files on a server, AWS resources, Kubernetes. One namespace is read only, another is there for temporary pods, `/tmp` in a
  pod may be written, a mounted persistent volume may not.

The code has the idea in three places already, each on its own: `temp_dirs` (`/tmp`) in `commands.yaml`, the caches and build directories that a worker may write
(`by_products` in `runtime/sandbox.py`), and the levels `look`, `work` and `throwaway` planned for clusters.

## Proposal in short

1. **A zone is a set of things with one status:** `closed`, `readonly`, `durable` or `ephemeral`. The class says what a command does, the zone says what is at stake, and
   the policy decides from both.
2. **Locally most zones need no configuration.** A known name, together with what git says, is enough for caches and build output.
3. **The user declares the rest** in one file, in the same form for a directory, a namespace, a volume or a bucket.
4. **Where two things meet, the stricter counts.** A path in a pod that lies on a mounted volume belongs to the pod and to the volume.
5. **Where something can enforce a zone, it does:** the sandbox locally, a login with fewer rights elsewhere. The classification alone is a guess.

## The four statuses

| Status | Meaning | Change it | Delete it | Level in the infrastructure proposal |
|---|---|---|---|---|
| `closed` | not to be looked at either | refused | refused | `closed` |
| `readonly` | to be looked at | refused, in every mode | refused | `look` |
| `durable` | has to outlive the session | as the mode says | asked | `work` |
| `ephemeral` | nothing is lost with it | runs | runs | `throwaway` |

For remote things "runs" has a limit, see "What a status allows at a service".

What nobody has declared is `durable` in the workspace. Elsewhere it keeps the rules it has: a write outside the workspace is asked for, and so is every change at a service
(the level `ask`).

**Ephemeral means two things at once:** it can be made again, and nobody relies on it right now. The first is not enough. The file system of a container is gone after a
restart, but overwriting `/etc/nginx/nginx.conf` in it hits a running service.

## Local files

### What counts as ephemeral without being told

`.gitignore` alone does not show it: it also names `.env`, `.venv`, databases and data. So the name must be a known one, and git is the second witness.

| | Names | Also required |
|---|---|---|
| Caches | `__pycache__`, `.pytest_cache`, `.mypy_cache`, `.ruff_cache`, `.hypothesis` | nothing in it is tracked |
| Build output | `build`, `dist`, `target`, `coverage`, `htmlcov`, `.next`, `.nuxt`, `.svelte-kit`, `.turbo`, `.gradle`, `node_modules/.cache`, `node_modules/.vite` | git ignores it, and every file in it |
| Temporary | below `/tmp`, as today | |

These are the lists of the worker's sandbox. For all but `/tmp`:

- The path is literal, and what counts is where it leads through symbolic links: `rm /tmp/link/config` deletes in the directory that `link` names. That is so for every change, also below `/tmp`,
  and for links that the same line makes. Removing or moving a link itself (`rm link`, not `rm -rf link/`) loses nothing, so it is an ordinary write, or free in an ephemeral directory.
- `git ls-files --cached --others --exclude-standard -- DIR` prints nothing. That covers tracked files as well as new ones that git does not ignore.
- The file with the ignoring rule (`git check-ignore -v` names it) is committed as it is. Otherwise the agent could add a line and then delete. `.git/info/exclude` does not count.
- The directory holds no credential file, and no `.git` in itself or one level below.
- Without a git repository only the caches count.

If one of these fails, the command is decided as today. The check runs directly before the command, not once per session.

### What changes

| Command | Class today | `ask` today | `accept_edits`, `auto` today | With zones |
|---|---|---|---|---|
| `rm -rf build dist`, `rm -rf src/__pycache__`, the `delete` tool on them | `destructive` | ask | ask | runs in every mode |
| `find . -name __pycache__ -exec rm -rf {} +` | `destructive` | ask | ask | runs, if the name is literally one of the caches |
| `mkdir -p build`, `rm /tmp/check.ts` | `write` | ask | run | runs in every mode |
| `pytest`, `ruff check .`, `npx tsc --noEmit` | `write` | ask | run | in `ask`: runs where only ephemeral zones can be written (Q1) |
| `echo x > src/__pycache__/a.pyc`, `cp x build/` | `write` | ask | run | as today |
| `mv data/orders.json /tmp/x` | `write` | ask | run | asked: it takes something durable away |
| `mv .env notes.txt`, `cp .env build/`, `cat .env > notes.txt` | `write` | ask | run | asked: the copy is no longer protected |
| `rm -rf data` (ignored by git), `git clean -fdX` | `destructive` | ask | ask | as today |

The harness has no plan mode; `ask` is the mode meant here, and a plan mode would use the same column. `strict` also runs what is ephemeral; today it refuses `rm -rf build`.
A worker may remove its own build output through the shell. On Linux the directory itself stays, because it is a mount point.

Four rows need a reason:

- **Own content in a cache stays a `write`.** A `.pyc` file or `dist/cli.js` is code that the user will start later, outside the sandbox. That a tool fills a
  cache is harmless; that the agent writes a line into one is not what caches are for.
- **Moving something durable into an ephemeral zone counts as deleting it.** Otherwise two harmless steps make a deletion: `mv data /tmp/x`, then `rm -rf /tmp/x`. Both run
  in `auto` without a question today. More ephemeral zones would mean more such ways.
- **A credential has to stay recognizable.** It is protected by its name: the questions and the sandbox know `.env`, not `notes.txt`. So a move, copy, link or redirect is asked for if the new name is
  not that of a credential file, or if it lies in an ephemeral zone. `mv .env .env.bak` stays an ordinary write. `strict` and subagents refuse.
- **Checks in `ask`.** What `pytest` does is not in its text, so the class cannot say that it only writes caches. The sandbox can: the workspace is read only
  except for the ephemeral zones. If the command wants more, the user is asked, as with the read-only trials of phase 8 in `shell_permissions_concept.md`.

### Declared by the user

```yaml
# ~/.config/agent-harness/zones.yaml
zones:
  - scope: [path=~/src/shop/generated/**]
    status: ephemeral
  - scope: [path=~/src/shop/data/raw/**]
    status: readonly
    notes: Original exports. Work on a copy in data/work.
  - scope: [path=~/src/engine/target]
    status: durable                       # takes an hour to build
```

`readonly` holds for the shell (read only in the sandbox) and for the file tools. The notes go to the agent with a refusal, so that it learns the accepted way.

## Remote things

The syntax is the one the user proposed: a scope is a list of `key=value`, all of which have to match. As strings in a list, a value may start with `*`, which YAML does
not accept in `{ns: *}` (tried).

```yaml
zones:
  - name: production
    scope: [context=prod-eu]
    status: readonly
    read_as: {context: prod-eu-viewer}      # optional: another login for reads
    notes: Payments run in namespace `pay`. Deployments go through Argo, never `kubectl apply`.
  - name: production                        # the same environment, seen by another tool
    scope: [profile=shop-prod]
    status: readonly
  - name: staging
    scope: [context=staging]
    status: durable
    zones:
      - scope: [ns=test-*]
        status: ephemeral
      - scope: [ns=shop, volume=data-mysql-*]
        status: readonly
  - scope: [host=web-1.example.com, path=/srv/releases/**]
    status: readonly
```

### One file, and environments as named zones

The planned `environments.yaml` was a flat list: a name, the targets, a level. It already needed a hierarchy, since its `scratch` was a namespace inside the cluster of `staging`, and could only
express it by repeating the context. Zones have that hierarchy. So there is one file, and the two proposals divide the work:

| | Says | Where |
|---|---|---|
| Plugin | which argument names the context, namespace, profile; how the current target is found and pinned; how to look up mounts | `infrastructure_plugins_concept.md` |
| Zone | what a target is worth, its notes, its login for reads | here, `zones.yaml` |
| Policy | what a mode does with status and class | `policy.yaml` |

- **An environment is a zone with a `name`.** Entries with the same name belong together, which is how one environment covers several tools. Questions and the trace use the name.
- **`zones:` inside a zone inherits the scope** of the one around it, and its name, notes and `read_as` unless it has its own. It is only a shorter way to write the full scope; the rules below
  work on the full ones. Two levels are enough for all examples so far, but nothing limits the depth.
- **A child may be looser than its parent** (an `ephemeral` namespace in a `readonly` cluster). The user wrote both.

### What a status allows at a service

| Status | Reads | Writes | Unknown programs in a pod or on a server | Deletes |
|---|---|---|---|---|
| `closed` | refused | refused | refused | refused |
| `readonly` | run | refused, with the reason and the notes | refused | refused |
| not declared | run, after one question per target and session | asked | asked | asked |
| `durable` | run | like local writes: asked in `ask`, run in `accept_edits` and `auto` | asked | asked |
| `ephemeral` | run | like local writes | like local writes | like local writes |

This is the table decided on 2026-12-25, with the new names. `readonly` and `closed` hold in every mode, and a question cannot override them. `ephemeral` does not cover the flag `secret`,
or an argument that is unlisted or names another server or login.

| Where | Keys | What is ephemeral without being told | What can enforce it |
|---|---|---|---|
| Kubernetes | `context`, `ns`, `pod` and other kinds, `volume`, `path` | `/tmp` in a pod, if no lasting volume is mounted there | a login that may only read (`read_as`) |
| Server over ssh | `host`, `path` | `/tmp` | another user on the server |
| AWS | `profile` and more, in the separate proposal | | |

### Which declaration counts

1. **The narrowest declaration wins** along what contains what: context, namespace, pod, path. So a `readonly` namespace can have one `ephemeral` pod.
2. **A built-in rule never opens what the user closed.** `/tmp` in a pod of a `readonly` namespace is read only, unless the user declares that path.
3. **Where one thing uses another, the stricter of the two counts.** A volume is not part of a pod: it outlives the pod, and other pods can mount it.
4. **What opens has to say where.** `ephemeral` and `durable` need the context, host or profile. `readonly` and `closed` may leave it out: `[ns=payments]` then means that
   namespace in every cluster. A scope that is too wide then errs on the safe side.
5. **A command belongs to a zone only if everything it names lives there.** `kubectl delete ns`, `-A`, and `apply -f` belong to the cluster, as already agreed.

### The user's example, step by step

| Declared | Command | Result |
|---|---|---|
| namespace `readonly` | `kubectl logs mysql-0` | runs |
| | `kubectl delete pod mysql-0`, `kubectl exec mysql-0 -- rm /x` | refused in every mode, naming the zone |
| | `kubectl exec mysql-0 -- touch /tmp/x` | refused (rule 2) |
| namespace `ephemeral` | `kubectl run`, `kubectl delete pod` | run in `accept_edits` and `auto`, asked in `ask` (Q4) |
| namespace `ephemeral`, volume `readonly` | `kubectl exec mysql-0 -- rm /var/lib/mysql/x`, `kubectl delete pvc data-mysql-0` | refused (rule 3) |
| | `kubectl delete pod mysql-0` | runs: the volume stays |
| nothing | `kubectl exec web-1 -- touch /tmp/x` | like a local write, after the one question whether to look at this cluster at all (Q5) |
| | `kubectl exec web-1 -- touch /var/lib/data/x` | asked |

### What the harness has to look up

- **Kubernetes:** the pod's `volumes` and `volumeMounts` say what lies behind a path. `persistentVolumeClaim`, `hostPath`, `nfs` and `csi` count as durable, `configMap` and `secret`
  as read only, `emptyDir` like the pod. One `kubectl get pod -o json` per pod, a read, kept until the pod is replaced.
- **ssh:** `findmnt -T PATH` says whether a path is on a network file system.

If a lookup fails, the thing counts as undeclared, never as ephemeral.

### `/tmp` on somebody else's machine

It is not quite the `/tmp` at home. Databases keep sockets there, other users and programs share it, and a pod that writes more than its limit of ephemeral
storage is evicted. So creating a file there is free, and removing is free only for what the agent created in this session (Q5).

## One function

Everything goes through `zone_of(thing) -> status, and who says so` in `permissions/zones.py`. It is used by the path rule of the classifier, the `delete` tool and the file
tools, the sandbox (what is read only, what a worker or a check in `ask` may write), and later the plugins. Phase 1 has the part for ephemeral files. `policy.yaml` has a row `ephemeral` and later gets
`remote_ephemeral`; `readonly` and `closed` need none, since no mode changes them.

- **Trace:** the `permission` event names the zone and its source (built in, git, declaration), so that a wrong guess can be found.
- **Explain:** `harness zones explain PATH` prints the status and the reason, to try a declaration without an agent.
- **Protected:** `zones.yaml` is a policy file. The configuration of the harness is out of scope for the agent unless a global setting allows it
  ([data_classes_concept.md](data_classes_concept.md)), and a repository cannot bring one, as with plugins.

## What was tried

- **Decisions:** the columns for today in "What changes" are from the policy itself, 29 commands in four settings, in a small repository with `build/`, `dist/` and `data/` ignored.
- **`git check-ignore` is not enough, and the worker's sandbox had this gap** (closed in phase 1). With `keep/*` and `!keep/k.txt` in `.gitignore`, git reports `keep/` as ignored, although `k.txt`
  is a new file it does not ignore. `by_products` asked only this and for tracked files, so it opened such a `build/`. `git ls-files --others --exclude-standard` shows the file.
- **`CACHEDIR.TAG` is no proof.** pytest and ruff put this standard mark into their caches, but uv also puts it into `.venv`. Its specification calls the mark a hint.
- **Tests with a read-only workspace:** in `bwrap`, 30 tests of this repository passed with nothing in the workspace writable. pytest gave a warning about its cache and ended with 0. A test
  that wrote a file failed with "Read-only file system".
- **On Linux a swallowed error stays unnoticed,** as already known for trials. An overlay would show what a command wanted to write: with a kernel overlay the
  workspace stayed unchanged and the changed files lay in a directory of their own. The `bwrap` of Ubuntu 24.04 (0.9.0) has no option for it. Deletions were not tried.
- **Not tried:** anything on macOS, in a cluster, on a server or in AWS. How many questions this saves is not known, since the recorded sessions are on the user's
  machine (phase 0).

**What others do.** Codex gives paths `read`, `write` or `deny`, and the narrower entry wins, as here. Neither its documentation nor that of Claude Code's sandbox, as far as read,
distinguishes files that may be deleted from files that may be changed.

## Limits

- A build can take an hour, and a model checkpoint can lie in `build/`. The rule cannot see that; the user can declare it `durable`.
- Removing `.next` under a running development server breaks that server until it is restarted.
- Remote zones rest on the classification of the command. A program in a pod can write where its text does not say, and a link in `/tmp` can lead elsewhere. That is why unknown programs in a
  pod are free only in an `ephemeral` namespace, and why a login with fewer rights is better than a declaration.
- Ephemeral things cost money too: a forgotten instance in a scratch account. The zone says that it may be deleted, not that it will be.

## Questions

### Q1: May `ask` run tests and linters without a question? [done]

Decided 2026-12-27: yes, where the sandbox lets them write only ephemeral zones. The code they run is the project's, and every edit to it was approved.

### Q2: Do `node_modules` and `.venv` count as ephemeral? [done]

**Decided by the user on 2026-12-27: no.** Every change there is asked for that does not go through a regular package manager (option a).

As built: the flag `installed`, which `policy.yaml` answers with `ask` in `ask`, `accept_edits` and `auto`, with `refuse` in `strict`, and with `allow` in `liberal`, as for `rm`. Before, only deleting
was asked for; `sed -i`, `cp`, a redirect and the file tools wrote there unasked in `accept_edits` and `auto`. The question names `npm ci` and `uv sync`, a refusal too, and the orchestrator's prompt says to use them.

- **Which directories:** those in `not_below` of `commands.yaml` except `.git`: `node_modules`, `.venv`, `venv`, `site-packages`. Caches in them (`node_modules/.cache`) are left out.
- **Limit:** only a file that the text of the command names is seen. `patch -d`, `tar -C`, `git apply --directory`, `shutil.copy` and a script of the project are `unknown` or a runner, and run in `auto` as before.

The reasons, from when the question was open. The user had pointed out that a stuck agent has to be able to start over.

**Why they often cannot be made again:**

- **What made them is not always written down.** Without a committed lockfile the next install picks other versions. A `pip install x` by hand, `npm link`, a sibling project installed as editable, a patch
  made in place: nothing records these, and nobody notices until something fails.
- **The way back is narrower than the way in.** The sandbox lets installers reach package registries. A package that downloads a program from another host while it installs, or comes from a git repository,
  needs a question; a private registry needs a login, which may have expired.
- **It fails at the worst moment.** The old state is gone before the new one is known to work. An agent that was stuck with a broken package is then stuck without any, and offline there is no way back.

**Why they often can:** with a committed lockfile, public packages and a network, a new install gives practically the same. That is the normal case in a maintained project, so "in most cases it cannot be
recreated" would claim too much. The point is that the harness cannot see which case it has.

**A stuck agent has a better way.** `npm ci` and `uv sync` run in `accept_edits` and `auto` without a question today (tried), and `npm ci` empties `node_modules` itself. They name the lockfile as the source, which a
bare `rm -rf` does not.

| Option | Stuck agent | Risk |
|---|---|---|
| a. asked for, and the question and the refusal name `npm ci` or `uv sync` (chosen) | one question, or none if it reinstalls | none new |
| b. free in `accept_edits` and `auto` if a lockfile is committed and unchanged | no question | things installed by hand, and a failing install |
| c. ephemeral like `build/` | no question, also in `ask` | all of the above |

### Q3: One file for zones and environments? [dropped]

*Superseded on 2026-12-28 by PR #41 (`scope.yaml`):* filesystem roots, network allowlists/denylists, and remote service scopes (`github`, `huggingface`, `kubernetes`, `aws`) are unified in `~/.config/agent-harness/scope.yaml` (with optional governance ceiling and workspace narrowing `.agent-harness/scope.yaml`) rather than introducing a separate `zones.yaml` file.

### Q4: Does `ask` also ask in an ephemeral namespace? [done]

Decided 2026-12-27: yes. Temporary resources can be created freely in `accept_edits` and `auto`; `ask`, or a plan mode, asks.

### Q5: `/tmp` in a pod or on a server that nobody declared? [done]

Decided 2026-12-27: creating is like a local write, removing is free only for what the agent created in this session, and everything under a `readonly` declaration is refused.

## Phases

### Phase 0: is it worth it? [todo]

- [ ] count in the recorded sessions how many questions were about caches, build output and `/tmp`, and how many about checks in `ask`

### Phase 1: local zones without configuration [review]

- [x] `permissions/zones.py` with the rules above, used by the classifier, the `delete` tool and the worker's sandbox; names in `commands.yaml`, row `ephemeral` in `policy.yaml`, zone in the trace
- [x] moving something durable into an ephemeral zone is `destructive`
- [x] a credential that is moved or copied to where it is not protected is asked for (`secret`)
- [x] a build directory for a worker has to be ignored with everything in it; the prompts of the orchestrator and the worker say so
- [ ] test on macOS, by the user

As built (2026-12-27):

- **Prompt and check, both.** The user suggested to have the prompt require that build directories are in `.gitignore` before a worker uses them. It now tells the orchestrator, because a worker cannot change
  `.gitignore`. The sandbox checks it all the same, since a prompt can be ignored. A rule that is not committed yet is enough for a worker to write there, but not for deleting without a question.
- **What stays an ordinary write:** `tee`, `cp` and redirects into a cache. Only `mkdir`, `touch`, `rmdir`, `rm`, the `delete` tool and the `find ... -exec rm` form above are free.
- **`git mv` into an ignored directory** is not treated as a move away: git still tracks the files there, so the directory does not count as ephemeral.
- **Moves inside a script** (`shutil.move`) are not recognized.
- **Found on the way:** `rm -rf` on a directory below `/tmp` that contains the workspace counted as removing temporary files, and ran in `accept_edits` and `auto`. Fixed.
- **Asked for that was not before:** `cat .env > copy.txt`, which phase 3 of `shell_permissions_concept.md` let pass as a copy inside the workspace.

### Phase 2: checks in `ask` [review]

- [x] Linux: on an overlay, where `bwrap` offers it (0.11 or later), otherwise the question as today
- [x] macOS: on the read-only trial of phase 8, with ephemeral zones writable. The tests pass on macOS (2026-12-27); not yet used in a session
- [ ] test on macOS, by the user

As built (2026-12-27), `runtime/checks.py`:

- **What counts as a check:** a line in which every part is a read, an ephemeral change, a redirect to `/tmp`, or a runner on the list of commands that can run twice (`access.repeatable`: `pytest`, `ruff`,
  `tsc`, `npm run test`, `make build`, ...). `python3 main.py`, `npm run dev` and installers are asked for as before.
- **Linux:** the command sees its changes, the workspace does not. Afterwards the harness looks at what is in the overlay. If all of it belongs to ephemeral zones it is taken over, deletions included, and the
  output is the result. Otherwise everything is dropped, and the user is asked with the name of a file that changed. A file that was only opened or touched does not count.
- **macOS:** the command is stopped at the first denied write, as in a trial. What it wrote to caches, ignored build directories and `/tmp` before that stays, since there is no overlay to drop (decided by the user on 2026-12-27: it can be made again). `/tmp` and servers on this machine are allowed.
- **No result either** if the output shows that the network, a credential file or a server outside the sandbox was missing. A failed test is a result.
- **After a yes the command starts again,** in the sandbox, where it may write to the workspace (phase 2 of [java_projects_concept.md](java_projects_concept.md)). A long test run that writes a file at its end therefore runs twice.
- **The time limit** is that of the command, not the 30 seconds of a trial.
- **`.coverage`, `.eslintcache` and `tsconfig.tsbuildinfo`** joined the build output: single files, for which git has to agree in the same way.
- **The machine decides once:** a probe writes a cache and another directory, and checks are only used if the first stays and the second does not. Ubuntu 24.04 has `bwrap` 0.9, so there the question stays.
- **Limit:** on an overlay an existing directory cannot be renamed, only copied. A tool that reports this costs a question.

Tried with `bwrap` 0.11.0 on this repository: `uv run pytest`, `uv run ruff check`, `uv run ruff format` with nothing to change, and `compileall` ran without a question; `uv build` was stopped, since this repository
does not ignore `dist/`.

### Phase 3: `zones.yaml` for local paths [dropped]

*Superseded on 2026-12-28 by PR #41 (`scope.yaml` + `harness scope show | check`) and [local_sandbox_allowlist_concept.md](local_sandbox_allowlist_concept.md).* Local read/write roots and CLI inspection live in `scope.yaml` rather than a separate `zones.yaml` file.

- [ ] [dropped] declarations, validation, `readonly` in the sandbox and the file tools, notes in refusals
- [ ] [dropped] `harness zones explain PATH`

### Phase 4: Kubernetes [parked]

Put off on 2026-12-27: it needs a temporary cluster (k3s) to try it on. Goes together with phase 2 of `infrastructure_plugins_concept.md`.

- [ ] [parked] scopes, nested zones, the five rules, lookup of mounts, `read_as`
- [ ] [parked] tried against a local cluster with a persistent volume shared by two pods

### Later [parked]

- [ ] [parked] a record of what the agent created, so that it counts as ephemeral, with a list of what is left at the end; needed for removing files in a remote `/tmp`
- [ ] [parked] ssh, once it has a plugin
- [ ] [parked] a repository may bring zones that only tighten (`readonly`, `closed`)
- [ ] [parked] an answer "treat this directory as ephemeral" in the question itself

## Sources

- Cache directory tags: <https://bford.info/cachedir/>
- Codex permissions: <https://learn.chatgpt.com/docs/permissions.md>
- Claude Code sandboxing: <https://code.claude.com/docs/en/sandboxing>
- Kubernetes volumes and their lifetime: <https://kubernetes.io/docs/concepts/storage/volumes/>
- Limits of ephemeral storage and eviction: <https://kubernetes.io/docs/concepts/storage/ephemeral-storage/>
