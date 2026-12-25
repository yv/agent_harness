---
title: Automatic permission checks for shell commands
kind: concept
status: agreed
created: 2026-12-25
updated: 2026-12-25
---
# Automatic permission checks for shell commands

Status: agreed on 2026-12-25, nothing built. The five questions of the first version are decided (section
"Decisions") and the text below is the design with those decisions in it. Added the same day: a liberal
setting for headless runs; and a local sandbox for it (Seatbelt, bubblewrap); headless runs are sandboxed and `liberal` by default (Q6).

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
| `destructive` | Loses work, or is hard to undo | `rm -r`, `git reset --hard`, `git clean -f`, `git push --force`, `find -delete`, `truncate`, any write outside the workspace |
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
target outside the workspace raises the effect to `destructive`. A target that is not literal (`"$DIR"/build`,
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

## Credential exposure

The `secret` flag is set when a command reads a credential source and the content is not masked before it
reaches standard output, a file outside the workspace, or the network.

- **Sources.** Files matching a list in the bundle (first version: `.env`, `.env.*` except `.env.example`,
  `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `.netrc`, `.npmrc`, `.pypirc`, `~/.aws/credentials`,
  `~/.config/agent-harness/env`); the whole environment (`env`, `printenv`, `set`, `export -p`); a variable
  whose name matches `*KEY*`, `*TOKEN*`, `*SECRET*`, `*PASSWORD*`.
- **Masks.** A pipeline stage after the source clears the flag if it cannot pass a value on: `wc`,
  `grep -c`, `grep -q`, `grep -l`, `cut -d= -f1`, `awk -F= '{print $1}'`, and a `sed` substitution whose
  pattern consumes everything after the `=` (`s/=.*/=xxx/`). The same options given to the command itself
  count (`grep -c TOKEN .env`, `sed 's/=.*/=xxx/' .env`). `grep -v` is not a mask: whether it removes every
  line with a secret depends on the file, not on the command (`grep -v '^#' .env` prints all of them). The
  refusal text names `cut -d= -f1` and the `sed` form.
- **Sinks that do not expose.** `test -f .env`, `ls -l .env`, `[ -s .env ]`, `source .env` and `. .env`
  (the values enter the shell, not the output; what runs next is classified on its own).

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

`liberal` needs a sandbox, and a container is too heavy for `harness run` on a checkout. The operating
system's own process sandbox is enough: it is applied per command, needs no image and no root.

| Platform | Mechanism | State |
|---|---|---|
| macOS | Seatbelt, through `/usr/bin/sandbox-exec` with a generated profile | Tried on macOS 27.3.1 on 2026-12-25: writes limited to one directory, `.env` unreadable, network off, ordinary commands work. Apple marks the tool as deprecated; it is still shipped, and other coding agents and browsers rely on it |
| Linux | bubblewrap (`bwrap`): the file system is rebuilt from bind mounts, read-only except the workspace, with a new network namespace | Not tried. Needs unprivileged user namespaces, which some distributions restrict and which are usually not available inside a Docker container |
| Linux, where `bwrap` cannot run | Landlock for files plus seccomp for the network: a rule set the process puts on itself, the nearest thing to Seatbelt in kind. Needs kernel 5.13 or later, and a small helper, since there is no standard command for it | Not tried; only built if the benchmark host turns out not to allow `bwrap` |
| inside the eval container | none of its own: the container is the sandbox | — |

One description of the limits, translated to each mechanism:

- **write**: the workspace (for a subagent with the `scratch` profile, its scratch copy), a temporary
  directory per run, `/dev/null`. Nothing else. `.git` of the user's workspace is writable in the
  orchestrator's sandbox, not in a subagent's.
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

The stock approval middleware decides per tool name: its per-tool config has `allowed_decisions` and a
description, no condition on the call (checked in langchain 1.7.1). So the check is a middleware of ours on
`wrap_tool_call`, placed on every agent that has `execute`: it classifies, then passes the call on, raises
the interrupt that the ACP layer already turns into a permission request, or returns the refusal. `execute`
then leaves the static `interrupt_on` table; `edit_file` and `write_file` stay there.

The classifier is a pure function `classify(command, cwd, config) -> Classification` with no dependency on
the agent runtime, so it can be tested from a table and run over recorded traces.

## Limits

- It is not a sandbox. A command that runs code (`pytest`, `make`, `python x.py`) can do anything that code
  does; the class says what the command line shows, not what happens. Isolation stays the job of the scratch
  workspace (X3) and the container backend (R3).
- Tables are never complete. The cost of a gap is an `unknown`, that is an extra question or a refusal, not
  a silent allow. The cost of a wrong `read` entry is a silent allow, so entries are added with a test.
- Aliases, shell functions and a changed `PATH` in the user's environment are not seen.
- The credential rule sees file names and variable names, not content. A token in `config.yaml` is not found.

## Decisions

Questions of the first version, decided by the user on 2026-12-25.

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

### Questions from a subagent over ACP child sessions [parked]

`SPEC.md` A1 routes a subagent's permission request on its child session, for clients that advertise
`clientCapabilities.subagents`. If that works in practice, a profile could ask for single cases instead of
refusing. Not pursued now: the aim is fewer questions, and the profiles have to hold without it anyway. To
look at again when child sessions exist (WP7) and the trace shows refusals that a question would have solved.

## Phases

### Phase 1: classifier [todo]

- [ ] `classify()` over the ast-grep bash tree: simple commands, pipelines, lists, subshells, substitutions,
  redirects, wrappers, recursive `-c` strings
- [ ] command tables for coreutils, text tools, `git`, `find`, `xargs`, and the runner table
- [ ] path resolution against the workspace; non-literal targets
- [ ] a corpus of commands with expected class and deciding part, one line each, including the hostile
  cases (quoting tricks, `$(...)` in a command name, `;` inside strings, here-documents)

### Phase 2: policy and middleware [todo]

- [ ] policy files as package data, loaded and validated at start; policy hash in the trace `meta.json`
- [ ] orchestrator lookup (mode, class); subagent profiles `none`, `read`, `scratch`
- [ ] headless setting `--permissions strict|liberal` for `harness run` and eval, recorded in the run's stamp;
  `unclassified` marker on the `permission` event; default `liberal`, stop without a sandbox, `--no-sandbox`
  gives `strict`
- [ ] the user file, for interactive sessions only
- [ ] policy files as protected paths, for the shell and the file tools
- [ ] middleware on `execute`: allow, interrupt, or refusal as a tool result
- [ ] request text with the deciding part; refusal text with the accepted alternative
- [ ] `permission` trace event
- [ ] tests with the scripted model: a refused command comes back to the model and the next step differs; a
  subagent never raises an interrupt

### Phase 3: credentials [todo]

- [ ] source list, masks, sinks; the `secret` flag in the classifier
- [ ] the same rule for `read_file`, `grep`, `read_span`
- [ ] provider keys are not passed to the shell environment

### Phase 4: ACP and "always allow" [todo]

- [ ] permission request shows parts and classes; "always allow" keyed by command and subcommand, stored per
  session
- [ ] mode descriptions in the client say what each mode now asks for

### Phase 5: local sandbox [todo]

- [ ] `SandboxedShellBackend`: one description of the limits; Seatbelt profile on macOS, `bwrap` arguments
  on Linux
- [ ] credential sources and policy files unreadable; network off unless the run asks for it
- [ ] approved commands that must leave the sandbox run outside it
- [ ] tests on both platforms: write outside the workspace, read of `.env`, network, each denied; the test
  suite of a fixture repository still passes inside
- [ ] check `bwrap` on the benchmark host; Landlock helper only if it cannot run there

### Phase 6: measurement [todo]

- [ ] run the classifier over the `execute` calls of recorded traces: share of `unknown`, questions per turn
  before and after, by mode
- [ ] review of every `read` decision in that sample by hand, once
- [ ] list of `unclassified` and refused commands by frequency, as suggestions for table entries
- [ ] replay over `liberal` traces: share of commands and of tasks that `strict` would have refused
- [ ] the same eval tasks under `strict` and `liberal`: difference in solve rate
