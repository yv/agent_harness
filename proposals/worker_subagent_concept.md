---
title: A subagent that edits
kind: concept
status: active
created: 2026-12-27
updated: 2026-12-28
related: [implementation_stages.md, shell_permissions_concept.md, compaction_concept.md]
---
# A subagent that edits

Status: phase 1 is merged (PR 20) and was used in a first real run on macOS, which showed that the worker could write and read too little for its checks; that
is fixed (PR 21). A second real run should verify that the original check is kept and that the orchestrator runs it when the worker cannot. Asked for on
2026-12-27, after a refactoring run spent most of its calls on reading single spans and making single edits: is a subagent missing that takes over
self-contained portions, and can the orchestrator run general subagents? Decided the same day: build it, and ask once per worker in the mode `ask`.

## Where things stood

- The orchestrator can delegate only to `explorer`, which reads and answers a question.
- It cannot start a general subagent. `deepagents` brings a tool `task` for that; it is hidden and refused, because it goes past our typed tasks, budgets and results.
- `SPEC.md` 5.1 says that only the orchestrator writes to the workspace. The subagents planned there (5.4) are steps of `resolve_issue`: the fixer has no tools and proposes a patch for one bug.

So nothing that exists or is planned takes over a portion of a refactoring.

## What the run did

One session of 2026-12-26 with DeepSeek V4.1 Flash. The request named four areas of business logic to move out of one file, `graphql_schema.py`: search, similar papers, citations, and sync with export.

| Calls | Spent on | Context at the end |
|---|---|---|
| 1 to 29 | Reading, much of it `graphql_schema.py` in pieces, and the plan | 98K |
| 30 to 43 | New modules, one after the other, with corrections | 111K |
| 44 to 66 | Resolvers changed to use them, one by one, with a read before most edits | 125K |
| 67 to 80 | Import check and tests, then new test files; ended by the step limit | 152K |

- 80 calls, 103 tool calls, $0.04. The cost was no problem; the number of calls and a context that everything stays in were.
- The explorer was not called once, although the prompt asks for it "whenever you need to understand code you have not read yet".
- The four areas hardly depend on each other. Each is: read a resolver and what it uses, write a module, write its tests. Only the change in `graphql_schema.py` is shared.

It is one run. It shows where a subagent fits, not how much it would save.

## Options

| | What | For | Against |
|---|---|---|---|
| A | Better prompts only (check-in after 80 calls, calls combined; in PR 20) | built | the run ignored the prompt's advice on the explorer |
| B | Offer `task` of `deepagents` | flexible, little work | free text in and out; its edits, budget, trace and permissions are not ours |
| C | `worker`: free purpose, fixed frame | flexible where it matters, checked where it matters | needs a rule for writing and for permissions |

Recommended: **C**. The purpose is free text, so it is the general subagent; what it may write, how it proves that it is done and what it returns are fixed.

## The worker

Task:

| Field | Meaning |
|---|---|
| `goal` | what to achieve, self-contained, any kind of change |
| `context` | decisions, names and signatures that others rely on, spans to start from |
| `files` | the files or directories it may write; everything else is read-only to it |
| `check` | the command that must pass, if there is one |

Result: status, summary, files changed (from the runtime, not from the model), outcome of `check` as the runtime ran it, new or changed signatures, open questions.

- **Tools**: the explorer's read tools, `write_file`, `edit_file`, `execute`. No delegation of its own.
- **Limits**: 40 calls, with a reminder six before the end. A run that does not finish returns `partial` with what is left, and its edits stay.
- **Same file**: one worker at a time in phase 1. Later two run side by side if their `files` do not overlap.
- **The orchestrator** decides the interfaces first, delegates the portions, makes the changes in shared files itself, reads the diff and runs the whole test suite.

The run above would have become: the orchestrator looks over the file and fixes four signatures; four workers each write a module and its tests; the orchestrator
changes the resolvers and runs everything.

What has to change in the code: the rule in `SPEC.md` 5.1; a shell profile between `read` and `scratch`; the loop guard and the list of changed files after a compaction must
count what a worker wrote; `summarize` for subagents (phase 4 of `compaction_concept.md`) only if 40 calls turn out to be too few.

## Questions

### Q1: Build the worker? [done]

Decided 2026-12-27: yes, as option C.

### Q2: What about permissions in the mode `ask`? [done]

Decided 2026-12-27: ask once per worker, as recommended.

A subagent never asks the user, so its edits would pass unseen in the mode where every edit is asked for. Recommended: in `ask` the call to the worker is asked for once, with its goal and
`files`, and holds for those. In `accept_edits` and `auto` it is not asked for. In its shell it may read, and run what the sandbox contains; anything the user would be asked about is refused and
comes back as an open question. Without a sandbox it only reads there. The alternative is to offer no worker in `ask`.

### Q3: Which model? [open]

Built with `strong`, as recommended; `model` in `harness/subagents/worker/subagent.yaml` changes it.

Recommended: `strong`, since it writes code. In the default set all tags are the same model. The alternative is `weak`, with the orchestrator checking more.

## Phase 1: worker, one at a time [done]

- [x] contracts, tools, write limits, permissions as decided in Q2
- [x] prompt of the orchestrator: when to delegate a portion, and that shared files stay with it
- [x] files that a worker changed are in the message after a compaction

As built, where it differs from the text above or was not settled there:

- The check runs in the worker's sandbox. What else it may write is in the next section.
- `rm` and the like are refused, so a worker cannot delete a file. It says so, and the orchestrator does it.
- On Linux the sandbox cannot make a new file that is named singly in `files`; `write_file` can, and so can the shell inside a directory that is named.
- The worker gets the project's `AGENTS.md`; the explorer still does not.
- A user can allow the worker for the whole session with the usual "always allow", which then covers any files.
- A stored run of a worker cannot be replayed with `harness replay`, because it would edit the files again.
- Found on the way and fixed for all agents: `deepagents` took a relative path in a file tool as one from the root of the file system (`src/a.py` as `/src/a.py`),
  while the policy had checked the file in the workspace.

## What checks need [done]

First real run, 2026-12-27, same refactoring, on macOS. Of the first three workers two came back `partial`, for no fault in their code:

- `py_compile` could not write `__pycache__` beside the worker's own file.
- `pytest` stopped in `conftest.py`, because the project calls `load_dotenv()` and `.env` cannot be read. All three met this; they copied the project
  to `$TMPDIR`, replaced the configuration by a stub, or replaced `load_dotenv`. The orchestrator then ran each test file again itself.

Changed:

- [x] The shell of a worker can write caches in the directories above its files, and the usual build directories there if git ignores them and has no
  file in them. Not everything that git ignores: that includes `.env`, `.venv` and data.
- [x] `PYTHON_DOTENV_DISABLED=1` in its shell, so that `load_dotenv()` does nothing (`python-dotenv` 1.2 or later). The worker still sees no value of `.env`.
- [x] The note after a failed command no longer tells a worker that the user will be asked.

Not changed: tests that need values from `.env` fail for a worker, and the orchestrator runs them.

## Checks that got weaker [review]

In the same run the orchestrator gave the first worker `pytest` as its check, the second `py_compile`, and the last two only a parse of the files, because the
stronger ones could not run in a worker's sandbox. "Passed" then said little. It did run each worker's tests itself, and the whole suite at the end.

- [x] The orchestrator's prompt asks for a check that runs the code, and to keep it if a worker cannot run it.

## Phase 2: does it help? [todo]

- [ ] run the sandbox tests on macOS (a real run there kept the workers to their files)

- [ ] repeat the refactoring of 2026-12-26 from the same commit with and without the worker, three runs each: finished or not, tests, calls, time, cost
- [ ] is the worker used at all, given that the explorer was not

## Phase 3: side by side [todo]

- [ ] workers with separate `files` at the same time
