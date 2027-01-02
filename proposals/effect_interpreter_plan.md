---
title: effect_interpreter for the analysis of inline scripts
kind: plan
status: active
created: 2027-01-02
updated: 2027-01-02
related: [script_analysis_concept.md, permission_policy_simplification_concept.md, shell_permissions_concept.md, zones_concept.md]
---
# effect_interpreter for the analysis of inline scripts

Status: Active since 2027-01-02. The user chose to replace only the analysis of inline Python and Node.js scripts, and to run
effect_interpreter in shadow mode first. Phase 0 is merged in effect_interpreter, with column taints for SQLite that the
user asked for, and released as 0.1.0, whose wheels the harness uses. Phase 1 (adapter and shadow mode) is built and waits for review. Nothing
decides by the new analysis.

## Problem

`scripts.py`, `script_python.py`, `script_javascript.py` and the script part of `classifier.py` are about 2,500 lines that
follow values through two languages with allowlists. [effect_interpreter](https://github.com/yv/effect_interpreter) is an
abstract interpreter for bash, Python and Node.js by the same author (MIT): it follows functions, classes, closures,
promises, `subprocess` and `child_process`, and reports every effect with its place, operation and the taints of the data.
If it gives the same or better answers, our own analysis can go.

## Feasibility, in short

Measured on Linux with effect_interpreter at 4c44e6c, over the 90 shell lines of its trace examples (which were picked from
harness traces, and which it was written against):

| | Lines |
|---|---|
| both give a known class | 28 |
| ours `unknown`, effect_interpreter known | 21 |
| ours known, effect_interpreter `unknown` | 7 |
| both `unknown` | 34 |

Both take 1 to 2 ms per line. effect_interpreter settles what our lists reject (`sys.path`, `zipfile`, aliases of `require`,
`process.env` taken apart) and follows project files when the workspace is given as a root.

What it does not do, and where the shell classifier stays in charge:

- names-only reads of a credential file (`cut -d= -f1 .env`) count as a leak; our masks stay in the shell classifier;
- `kill`, git hooks, `node_modules` and `.venv`, the harness's own configuration have no meaning of their own there;
- registries, repositories, plugins, the gateway and containers are harness concepts.

So the shell classifier is kept, and only the verdict on inline scripts is in question.

## Mapping

| effect_interpreter | Classifier |
|---|---|
| an `unknown_effect` finding | `unknown`, with its message |
| a `readonly_write` finding (zones for git hooks, git config, harness configuration) | `destructive`, flag `protected` |
| a host in `hosts` | `unknown` (the script uses the network) |
| a delete that is not in an ephemeral place | `destructive` |
| a create, overwrite or append outside the workspace and the temporary directories | `destructive`, as the classifier treats such a target |
| a create, overwrite or append that is not in an ephemeral place | `write`; a `destructive` finding for an overwrite is not used, since an edit is a `write` here (script analysis Q6) |
| the create of a database file that exists | nothing |
| a credential that may reach standard output or a host | flag `secret`; standard error is not counted |
| a read with the note `sql: TEXT` | the text goes through the SQLite column check of `lookups.py` |

Zones given to it: the workspace (durable), the temporary directories (ephemeral), credential files that exist and the
patterns of `credentials.files` (holding `credentials`), `credentials.not_files` (holding nothing), protected paths
(readonly), and the columns of `databases.sensitive_columns` in any SQLite file (holding `credentials`, with
`databases.not_sensitive` as exceptions). Credential variables that are set are inputs with the label `credentials`. A script is handed over as the
command line that runs it (`python3 -c CODE ARGS`, `node -e CODE ARGS`), so that `sys.argv` and `process.argv` are right.

## Phase 0: changes in effect_interpreter [review]

- [x] a `LICENSE` file (MIT)
- [x] the text of each query on a database as a read with the note `sql: TEXT` (`sql starts: TEXT` where only the start is
  known), so that the harness can check the columns
- [x] a workflow that builds abi3 wheels for macOS and Linux and attaches them to a release; the Linux wheel is 3.8 MB
- [x] a first release, 0.1.0, with wheels for macOS arm64 and Linux x86_64 and aarch64; the harness depends on them, and
  builds the sdist elsewhere (Intel Macs: the cross-built wheel failed at times and was dropped)
- [x] a summary for `sqlite3` in Python, which was the worst case there
- [x] columns with their own taints: a zone with the scope `[path=<db glob>, column=<table>.<column>]` (globs, or
  `column=re:<regex>`); the columns a statement reads and writes come from its text, without a schema, as an upper bound.
  Asked for by the user so that the SQL goes through the taint analysis

2027-01-02: built and tested on Linux, merged as effect_interpreter PRs 1 to 4 and released as 0.1.0.

## Phase 1: adapter and shadow mode [review]

- [x] `permissions/effect_shadow.py`: zones, inputs, the command line, and the report as a class with flags
- [x] `AGENT_HARNESS_EFFECTS=shadow` and the package installed: each script part carries the second opinion; the trace
  event of a permission has it under `shadow`
- [x] `harness trace permissions --effects`: how many scripts get the same class, the differences by kind, and those where
  effect_interpreter would be less strict
- [x] optional dependency `effects` (`uv sync --extra effects`): the wheels of effect_interpreter 0.1.0
- [x] the sensitive columns go to effect_interpreter as column zones, so the shadow no longer runs our own column check on
  the queries it finds

2027-01-02, first run on Linux over the 36 inline scripts in effect_interpreter's trace examples: 22 get the same class, 12
that we leave `unknown` get a known one (8 `read`, 3 `write`, 1 `destructive`: a create at an unknown path, which may be a
protected place), 1 `destructive` of ours is `unknown` there (an import of a project package it does not know), and 1 is
`read` there and `write` here, because our part counts the `uv run` around the script.

## Phase 2: replay [todo]

- [ ] [todo] `harness trace permissions --effects` over the recorded sessions, on macOS and Linux
- [ ] [todo] every hostile case of `tests/test_scripts.py` through both; a case that effect_interpreter lets through and
  we do not is a fault there, fixed before phase 3
- [ ] [todo] shadow mode on in the user's own sessions for some days

Criterion to go on: no script that effect_interpreter would let run where ours asks, and fewer questions in `auto` and
`accept_edits`.

## Phase 3: switch [todo]

- [ ] [todo] the script verdict comes from the adapter; `script_python.py`, `script_javascript.py` and most of `scripts.py`
  and `scripts.yaml` are deleted; the credential path rules stay, and the SQLite column check stays only if the replay shows
  that its answer from the real schema is needed
- [ ] [todo] decide what happens where the package cannot be installed: the script is then `unknown`

## Later [parked]

- [ ] [parked] ask effect_interpreter about shell lines that the classifier leaves `unknown` (loops, functions, `bash -c`,
  `xargs`), so that it can only settle an `unknown`, never loosen a class

## Questions

### Q1: Does this replace the retirement of the script analysers? [open]

[permission_policy_simplification_concept.md](permission_policy_simplification_concept.md) (draft) says to stop extending
the analysers and to prefer deleting propagation code over a shared proof engine. effect_interpreter is such an engine,
kept outside this repository. Phase 3 would delete our analysers either way; the question is whether a precise analysis
is kept at all.
