---
title: Zones for permission decisions
kind: concept
status: draft
created: 2026-12-27
updated: 2026-12-27
related: [shell_permissions_concept.md, infrastructure_plugins_concept.md, worker_subagent_concept.md, workaround_classifier_concept.md]
---
# Zones for permission decisions

Status: draft of 2026-12-27, nothing is built. The findings under "What was tried" were made that day on Linux with the policy on `main`. Five questions wait
for a decision (section "Questions"). If Q3 is decided as recommended, this replaces the file `environments.yaml` from
`infrastructure_plugins_concept.md`, which is agreed but not built.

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

- The path is literal, inside the workspace, and leads through no symbolic link.
- `git ls-files --cached --others --exclude-standard -- DIR` prints nothing. That covers tracked files as well as new ones that git does not ignore.
- The ignoring rule (`git check-ignore -v` names its file) was not changed in this session. Otherwise the agent could add a line and then delete.
- The directory holds no credential file and no `.git` of its own.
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
| `rm -rf data` (ignored by git), `git clean -fdX` | `destructive` | ask | ask | as today |

The harness has no plan mode; `ask` is the mode meant here, and a plan mode would use the same column. `strict` also runs what is ephemeral; today it refuses `rm -rf build`.
A worker can remove its own build output, which it cannot today.

Three rows need a reason:

- **Own content in a cache stays a `write`.** A `.pyc` file or `dist/cli.js` is code that the user will start later, outside the sandbox. That a tool fills a
  cache is harmless; that the agent writes a line into one is not what caches are for.
- **Moving something durable into an ephemeral zone counts as deleting it.** Otherwise two harmless steps make a deletion: `mv data /tmp/x`, then `rm -rf /tmp/x`. Both run
  in `auto` without a question today. More ephemeral zones would mean more such ways.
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
  - scope: [context=prod-eu, ns=shop]
    status: readonly
  - scope: [context=staging, ns=test-*]
    status: ephemeral
  - scope: [context=staging, ns=shop, volume=data-mysql-*]
    status: readonly
  - scope: [host=web-1.example.com, path=/srv/releases/**]
    status: readonly
  - scope: [profile=shop-dev, bucket=shop-scratch]
    status: ephemeral
```

| Where | Keys | What is ephemeral without being told | What can enforce it |
|---|---|---|---|
| Kubernetes | `context`, `ns`, `pod` and other kinds, `volume`, `path` | `/tmp` in a pod, if no lasting volume is mounted there | a login that may only read (`read_as`) |
| Server over ssh | `host`, `path` | `/tmp` | another user on the server |
| AWS | `profile`, `region`, a resource (`bucket`, `arn`), `tag` | nothing | a role with a session policy, which can only take rights away |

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
- **AWS:** little can be looked up in general. An instance can take its volumes with it (`DeleteOnTermination`), a database its automatic backups. So
  only what is declared counts, and a delete stays asked for if the plugin does not know what goes with it.

If a lookup fails, the thing counts as undeclared, never as ephemeral.

### `/tmp` on somebody else's machine

It is not quite the `/tmp` at home. Databases keep sockets there, other users and programs share it, and a pod that writes more than its limit of ephemeral
storage is evicted. So creating a file there is free, and removing is free only for what the agent created in this session (Q5).

### Tags

A tag such as `purpose=scratch` is the handiest scope in AWS, but the agent could set it itself. Setting a tag that a zone uses is therefore always asked for.

## One function

Everything goes through `zone_of(thing) -> status, and who says so` in `permissions/zones.py`. It is used by the path rule of the classifier, the `delete` tool and the file
tools, the sandbox (what is read only, what a worker or a check in `ask` may write), and later the plugins. `by_products` moves there. `policy.yaml` gets the rows `ephemeral` and
`remote_ephemeral`; `readonly` and `closed` need none, since no mode changes them.

- **Trace:** the `permission` event names the zone and its source (built in, git, declaration), so that a wrong guess can be found.
- **Explain:** `harness zones explain PATH` prints the status and the reason, to try a declaration without an agent.
- **Protected:** `zones.yaml` is a policy file. An agent may not change it without a question, and a repository cannot bring one, as with plugins.

## What was tried

- **Decisions:** the columns for today in "What changes" are from the policy itself, 29 commands in four settings, in a small repository with `build/`, `dist/` and `data/` ignored.
- **`git check-ignore` is not enough, and the worker's sandbox has this gap.** With `keep/*` and `!keep/k.txt` in `.gitignore`, git reports `keep/` as ignored, although `k.txt`
  is a new file it does not ignore. `by_products` asks only this and for tracked files, so it would open such a `build/`. `git ls-files --others --exclude-standard` shows the file.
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

### Q1: May `ask` run tests and linters without a question? [open]

Recommended: yes, where the sandbox lets them write only ephemeral zones, first on macOS, where a denied write is noticed. The code they run is the project's, and every edit to
it was approved. The alternative is to free only the deletions, and to keep asking for `pytest` in `ask`.

### Q2: Do `node_modules` and `.venv` count as ephemeral? [open]

Recommended: no, not by default. They can be made again, but only with the network, and they may hold packages installed by hand. A user who wants it declares it.

### Q3: One file for all zones? [open]

Recommended: yes, `zones.yaml` in place of the agreed `environments.yaml`, with the four statuses in place of its five levels; the fifth, `ask`, is what is not declared. `notes` and `read_as`
move along. The decisions behind the levels stay. The alternative is two files with two vocabularies for one idea.

### Q4: Does `ask` also ask in an ephemeral namespace? [open]

Recommended: yes, as decided on 2026-12-25 for `throwaway`: creating a pod is more than a cache, and the mode promises questions. It would differ from local ephemeral files, which
run in `ask`. The alternative is to treat both alike.

### Q5: `/tmp` in a pod or on a server that nobody declared? [open]

Recommended: creating is like a local write, removing is free only for what the agent created in this session, and everything under a `readonly` declaration is refused. The
alternative is to ask for every write to an undeclared target, as agreed for the level `ask`.

## Phases

### Phase 0: is it worth it? [todo]

- [ ] count in the recorded sessions how many questions were about caches, build output and `/tmp`, and how many about checks in `ask`

### Phase 1: local zones without configuration [todo]

- [ ] `zones.py` with the rules above, used by the classifier, the `delete` tool and the worker's sandbox; closes the gap in `by_products`
- [ ] row `ephemeral` in `policy.yaml`; zone in the trace; `harness zones explain`
- [ ] moving something durable into an ephemeral zone is `destructive`
- [ ] tests: every condition once violated, links, `build/../src`, a `.gitignore` changed in the session

### Phase 2: checks in `ask` [todo]

- [ ] runners tried with only ephemeral zones writable (macOS); a longer limit than the 30 seconds of a trial
- [ ] [open] Linux: an overlay where `bwrap` offers it, otherwise the question as today

### Phase 3: `zones.yaml` for local paths [todo]

- [ ] declarations, validation, `readonly` in the sandbox and the file tools, notes in refusals

### Phase 4: Kubernetes [todo]

Together with phase 2 of `infrastructure_plugins_concept.md`.

- [ ] scopes, the five rules, lookup of mounts, `read_as`
- [ ] tried against a local cluster with a persistent volume shared by two pods

### Later [parked]

- [ ] [parked] a record of what the agent created, so that it counts as ephemeral, with a list of what is left at the end; needed for removing files in a remote `/tmp`
- [ ] [parked] ssh and AWS, once they have plugins
- [ ] [parked] a repository may bring zones that only tighten (`readonly`, `closed`)
- [ ] [parked] an answer "treat this directory as ephemeral" in the question itself

## Sources

- Cache directory tags: <https://bford.info/cachedir/>
- Codex permissions: <https://learn.chatgpt.com/docs/permissions.md>
- Claude Code sandboxing: <https://code.claude.com/docs/en/sandboxing>
- Kubernetes volumes and their lifetime: <https://kubernetes.io/docs/concepts/storage/volumes/>
- Limits of ephemeral storage and eviction: <https://kubernetes.io/docs/concepts/storage/ephemeral-storage/>
- AWS session policies: <https://docs.aws.amazon.com/STS/latest/APIReference/API_AssumeRole.html>
