# Agent Harness — Specification

Status: draft v0.3 (2026-12-25). Research project. A first runnable slice exists; section 13
records where it differs from this design.

A coding agent that talks to editors and GUIs over the Agent Client Protocol (ACP), delegates most
work to specialized subagents running cheaper models, and records everything it does in a form
that lets a stronger model (or the agent itself) analyse runs and improve the harness.

This document is the shared contract for implementation. Sections 1–10 define the design;
section 11 cuts it into work packages that can be handed to separate implementing agents.
Items marked **VERIFY** rest on research that was not checked against primary source and must be
confirmed by whoever implements that part.

---

## 1. Goals and non-goals

**Goals**

1. Usable as a normal coding agent from an ACP client (Zed, Verre, VS Code through an ACP extension).
2. Subagents are first-class: each has a narrow objective, a typed input and output, its own model,
   tools and budget, and can be run and scored on its own.
3. Two ways of dividing work coexist and can be compared on the same traces:
   free delegation by an LLM orchestrator, and fixed MASAI-style pipelines.
4. Subagent activity is visible in the client, not hidden behind one opaque tool call.
5. Every run produces a complete local trace stamped with the exact harness configuration.
6. Everything an optimizer may change lives in one versioned directory of plain files (the *bundle*).

**Non-goals for v1**

- Building the automatic self-improvement loop. v1 makes it possible (section 9) and ships only a
  manual, human-gated version.
- Parallel writers. Only one component writes to the user's workspace at a time.
- Semantic (type-resolved) code navigation. v1 exploration is syntactic; an LSP backend is a later
  drop-in behind the same tool interface.
- A hosted or multi-user service. Everything runs locally over stdio.

## 2. Decisions already taken

| Topic | Decision | Reason |
|---|---|---|
| Base | Python `deepagents` (0.7.x) on LangChain v1 / LangGraph | Its ACP adapter wraps any compiled graph; eval tooling (Harbor, ATIF, Inspect) is Python-native |
| ACP layer | Start from `deepagents-acp` 0.1.1 `server.py` (MIT), vendored into `agent_harness.acp` and restructured | The adapter is one class with a ~200-line `prompt` handler; the changes needed (child sessions, client fs/terminal, usage) cut across it, so subclassing would be fragile. Keep a `UPSTREAM.md` diff log so fixes can be offered upstream |
| ACP SDK | `agent-client-protocol` ≥ 1.1 (ships `subagent_update`, `usage_update`, session list/resume/close, and an experimental v2 module) | Confirmed in the 1.1.0 wheel |
| Protocol target | ACP v1 (stable). v2 is in preview; keep protocol specifics inside one translator module | v2 removes client `fs/*` and `terminal/*` and changes turn signalling |
| Orchestration | Hybrid: LLM orchestrator plus pipelines exposed as composite subagents | Section 5 |
| Models | Each role names a model in config; OpenRouter and Anthropic supported from day one. Default profile: DeepSeek V4.1 Flash orchestrator with GLM 5.3 Flash subagents. Claude Sonnet with Haiku is a comparison profile only | `langchain-openrouter` (0.3.1), `langchain-anthropic`; section 4.1 |
| Benchmarks | SWE-bench Verified subset is primary; Terminal-Bench 2 is secondary | Section 9.2 |
| Benchmark host | End-to-end suites run on a Linux x86-64 server reached over ssh, with Docker as the task sandbox | Section 9.2 |
| Trace | Native append-only event log; ATIF as the primary export | Section 8 |
| Toolchain | Python 3.12, `uv`, `pytest`, `ruff`, `pyright` | |

## 3. Architecture

```
ACP client (Zed / Verre / VS Code ext)
      │  JSON-RPC over stdio
┌─────▼──────────────────────────────────────────────────────────┐
│ acp/        server, session store, translator, permissions      │
├─────────────────────────────────────────────────────────────────┤
│ runtime/    builds the graph from a bundle; middleware           │
│   orchestrator                                                   │
│     ├─ task → explorer | reproducer | fixer | reviewer | runner  │
│     └─ task → workflow:resolve_issue (fixed LangGraph pipeline)  │
├─────────────────────────────────────────────────────────────────┤
│ tools/  backends/   code search, workspace, exec, scratch copies │
├─────────────────────────────────────────────────────────────────┤
│ trace/      recorder → events.jsonl → exporters (ATIF, OTel)     │
└─────────────────────────────────────────────────────────────────┘
eval/  runs the same graph headless (no ACP) against suites and writes experiments/
```

The graph is identical in interactive and headless use. ACP is one front end; `harness run` and
`harness eval` are others.

### 3.1 Repository layout

```
pyproject.toml
SPEC.md
harness/                     default bundle (section 4) — the editable surface
src/agent_harness/
  contracts/                 pydantic models shared by everything (section 5.2)
  bundle/                    bundle schema, loader, hashing
  models/                    role → chat model, capability flags, pricing, usage
  runtime/                   graph builder, subagent factory, middleware
  subagents/                 code-side parts of each subagent (pre-passes, validators)
  workflows/                 resolve_issue pipeline
  tools/                     code search, read, exec, patch
  backends/                  ACP client backend, scratch workspace
  acp/                       server, translator, sessions, permissions
  trace/                     recorder, schema, exporters, replay
  eval/                      suites, runner, metrics, experiment store
  cli.py                     `harness acp | run | eval | trace | improve`
tests/
  fixtures/repo_py/ repo_ts/ small repos with known symbols and a known bug
  fakes/                     scripted chat model, in-process ACP client driver
experiments/                 gitignored
```

## 4. The bundle

Everything an optimizer is allowed to edit without touching Python lives in a bundle directory.
Python code holds mechanisms; the bundle holds policy and text.

```
harness/
  harness.yaml               manifest: bundle schema version, orchestrator, subagent list,
                             workflow list, middleware parameters, global budgets
  models.yaml                role → model string and parameters; price table
  orchestrator/prompt.md
  subagents/<name>/subagent.yaml    description shown to the orchestrator, model role, tool list,
                                    input/output contract names, default strategy, budgets
  subagents/<name>/prompt.md
  subagents/explorer/strategies/<strategy>.md
  tools/<tool>.md            tool descriptions as shown to models
  workflows/resolve_issue.yaml      sample count, temperatures, step caps, fallbacks
```

Requirements:

- **B1** A bundle loads into a validated, immutable `Bundle` object; any unknown key, missing file or
  unknown contract name is a load error naming the file.
- **B2** `bundle_hash` = SHA-256 over sorted relative paths and file bytes. It is stamped on every
  trace, experiment and ACP session.
- **B3** `--bundle <dir>` selects a bundle on every CLI entry point. The default is `./harness`.
- **B4** Contracts are referenced by name and defined in Python. Changing a contract is a code change.
- **B5** Prompts are templates with named slots only (`{{workspace_summary}}`, `{{task}}`); no logic.

### 4.1 Models

`models.yaml` holds named *profiles*. A profile maps roles (`orchestrator`, `explorer`,
`reproducer`, `fixer`, `judge`, `reviewer`, `runner`, `proposer`) to `provider:model` strings —
`openrouter:<vendor>/<model>` or `anthropic:<model-id>` — plus temperature, max tokens and
thinking settings.

| Profile | Orchestrator | All subagent roles |
|---|---|---|
| `default` | `openrouter:deepseek/deepseek-v4.1-flash-1214` (**VERIFY** snapshot, see below) | `openrouter:z-ai/glm-5.3-flash` |
| `claude` (comparison only) | `anthropic:claude-sonnet-5-6` | `anthropic:claude-haiku-5-5` |

The requested DeepSeek snapshot "1207" is not in OpenRouter's model list as of 2026-12-25; the
dated V4.1 Flash snapshots there are `-1017` and `-1214`. The spec uses `-1214` until confirmed.
Model ids are pinned to dated snapshots, never `latest` aliases, so results stay comparable.
Both default models report tool calling, structured output and reasoning support on OpenRouter.

- **M1** A role resolves to a LangChain chat model through one function, `models.resolve(role, bundle, overrides)`.
- **M2** Each model entry carries capability flags: `tool_calling`, `structured_output`, `thinking`,
  `prompt_cache`. Where `structured_output` is false, the runtime obtains the final result through a
  mandatory `submit_result` tool whose schema is the output contract.
- **M3** Usage is normalized to `{input, output, cache_read, cache_write, cost_usd}`. Cost comes from
  the provider's response when it reports one (OpenRouter does), otherwise from the price table.
- **M4** Role-to-model overrides can be set per ACP session (section 6) and per eval run.
- **M5** `--profile NAME` selects a profile on every CLI entry point and is recorded in `meta.json`.
  The bundle hash covers all profiles; the active profile is stamped separately, so two runs of one
  bundle under different profiles are directly comparable.
- **M6** The orchestrator is itself a low-cost model in the default profile. Prompts and middleware
  must not assume a strong orchestrator: task validation (S1), budgets and the loop guard apply to
  it as they do to subagents.
- The `proposer` role (section 9.3) has no default and must be set explicitly.

## 5. Subagents and workflows

### 5.1 Principles

- A subagent sees its typed task and nothing else: no orchestrator history, no other subagent's
  trajectory (deepagents `isolated` mode).
- Read-only subagents may run in parallel. Nothing but the orchestrator's apply step writes to the
  user's workspace.
- What returns to the orchestrator is small and carries evidence pointers (`path:line`), because
  summaries lose information and the orchestrator must be able to check them.
- Budgets (steps, tokens, cost) are enforced by the runtime, and exhausting one returns a `partial`
  result rather than an error.

### 5.2 Contracts

Defined in `agent_harness.contracts` as pydantic models. These are the stable interface between
work packages.

```python
class Evidence:        path, start_line, end_line, symbol: str | None, snippet: str | None, why: str
class Usage:           input, output, cache_read, cache_write, cost_usd, llm_calls, tool_calls, wall_ms
class SubagentResult[P]:
    status: Literal["ok", "partial", "failed"]
    summary: str                    # hard cap from subagent.yaml, default 300 tokens
    evidence: list[Evidence]
    open_questions: list[str]
    payload: P                      # typed per subagent
    usage: Usage                    # filled by the runtime, never by the model
    handoff_id: str                 # filled by the runtime
```

| Subagent | Task (input) | Payload (output) |
|---|---|---|
| `explorer` | `ExplorerTask{question, kind: locate\|explain\|impact\|edit_localization, hints{paths, symbols, stacktrace}, max_locations}` | `ExplorationReport{answer, locations[Evidence + role: definition\|usage\|edit_site\|test\|config, rank], confidence, strategies_used, not_found[]}` |
| `reproducer` | `ReproTask{issue, hints}` | `ReproResult{test_path, test_source, command, fails_before: bool, failure_excerpt, template_notes}` |
| `fixer` | `FixTask{issue, locations with line-numbered code, constraints, n_candidates}` | `PatchCandidates{candidates[{id, edits, rationale}]}` |
| `ranker` | `RankTask{issue, candidates, repro, test_results}` | `Ranking{order, per_candidate{applies, repro_flipped, regressions}, chosen, reason}` |
| `reviewer` | `ReviewTask{diff, intent, evidence}` | `Review{verdict: approve\|revise, issues[{severity, evidence, suggestion}]}` |
| `runner` | `RunTask{command, cwd, goal}` | `RunReport{exit_code, verdict, key_lines[], log_ref}` |

Handoff rules:

- **S1** The orchestrator's `task` tool takes `{subagent, task}` where `task` validates against the
  subagent's input contract. A validation failure is returned to the orchestrator as a tool error
  that lists the expected fields.
- **S2** The orchestrator receives a compact rendering: status, summary, evidence as `path:start-end
  — why`, open questions. The full `SubagentResult` is stored at `/handoffs/<handoff_id>.json` in
  the agent's state filesystem so the orchestrator can read the payload on demand.
- **S3** Output that fails validation gets one repair attempt with the validation errors; a second
  failure yields `status: failed` with the raw text preserved in the trace.
- **S4** Each subagent is built as a deepagents `CompiledSubAgent`, so any LangGraph graph can stand
  in for one as long as it honours the contract.

### 5.3 Explorer

The explorer answers questions about a codebase with a cheap model. Its quality comes from the
tools and built-in strategies rather than from model strength.

**Tools** (a purpose-built interface over `ast-grep-py`, the `ast-grep` CLI and ripgrep; the model
does not get a raw shell):

| Tool | Does |
|---|---|
| `outline(path, depth)` | Symbol skeleton of a file or directory (classes, functions, signatures, line ranges) |
| `find_symbol(name, kind?)` | Definitions matching a name |
| `find_references(name, within?)` | Call and usage sites, found syntactically; output is labelled as such |
| `search_pattern(pattern, lang, paths?)` | ast-grep pattern with metavariables |
| `search_rule(yaml)` | Full ast-grep rule (relational and composite) for cases patterns cannot express |
| `search_text(regex, globs?)` | ripgrep, for strings, comments, config |
| `read_span(path, start, end)` | Line-numbered window with a size cap |
| `list_dir(path, depth)` | Directory tree respecting ignore files |

- **E1** Every tool returns bounded output with an explicit truncation notice that says how to narrow
  the query. Results are deterministic and ordered.
- **E2** `find_symbol`, `find_references` and `outline` have tested per-language rule sets for Python
  and TypeScript/JavaScript in v1. Other ast-grep languages work through `search_pattern`,
  `search_rule` and `search_text`.
- **E3** An invalid pattern returns the parser's message plus one corrected example, not an empty result.

**Strategies** are named playbooks in the bundle, each optionally paired with a deterministic
pre-pass in code that runs before the model's first step and seeds its context:

| Strategy | Pre-pass | Use |
|---|---|---|
| `symbol_first` | Extract identifiers and paths from the question; `find_symbol` and `outline` on hits | Question names code entities |
| `lexical_then_structural` | ripgrep for quoted strings and error messages | Question quotes messages or config keys |
| `hierarchical` | Directory tree → candidate files → outlines → spans (Agentless-style narrowing) | Vague or conceptual questions; `edit_localization` |
| `from_failure` | Parse stack trace or test id; outline frames | Stack trace or failing test supplied |
| `impact` | `find_references` fan-out from a symbol, two hops | "What breaks if I change X" |

- **E4** `ExplorerTask.kind` and the presence of hints select a default strategy by a table in
  `subagent.yaml`. The model may switch; `strategies_used` records what ran.
- **E5** The final report must cite every location with a span the explorer actually read. The
  runtime drops locations whose span was never returned by a tool and records the drop.
- **E6** If the budget runs out, the report is built from locations read so far (`status: partial`).

### 5.4 Other subagents

- **reproducer** — ReAct loop over read tools, `write_scratch_file` and `run_command` in a scratch
  copy. First establishes how tests are written and run in this repository (MASAI's test template
  step), then writes a test that fails for the reported reason. `fails_before` is set by the
  runtime from an actual run.
- **fixer** — no tools. One call per candidate, temperature from `resolve_issue.yaml`. Edits are
  search/replace blocks anchored by line number with fuzzy fallback; the runtime rejects edits that
  do not apply or leave a file unparseable, and computes the diff itself.
- **ranker** — the runtime applies each candidate in its own scratch copy, runs the reproduction
  test and any nominated regression tests, and gives the outcomes to the model, which orders the
  candidates. Without a reproduction test it ranks from the issue and diffs alone.
- **reviewer** — read tools only; checks a diff against stated intent.
- **runner** — runs one command and condenses long output to a verdict and the lines that matter.

### 5.5 Workflow: `resolve_issue`

A LangGraph `StateGraph`, exposed to the orchestrator as a composite subagent and to `harness run`
as a headless entry point.

```
          ┌─ reproducer ─┐
issue ────┤              ├─→ fixer ×n ─→ evaluate candidates ─→ ranker ─→ ResolveResult
          └─ explorer ───┘      (scratch copies, runtime code)
            (edit_localization)
```

- **W1** Reproducer and explorer run in parallel. Each step receives only the previous steps'
  outputs it needs: the fixer gets the issue and marked code, not the reproduction test or the
  explorer's trajectory.
- **W2** Fallbacks: no marked locations → use the spans the explorer read; no reproduction test →
  rank without it.
- **W3** `ResolveResult{chosen_diff, ranking, repro, locations, status}` is returned. The workflow
  never writes to the user's workspace; the orchestrator applies the chosen diff.
- **W4** Step parameters (candidate count, temperatures, step caps) come from the bundle. Defaults
  follow MASAI: 5 candidates at temperature 0.5, 25-step cap on ReAct steps.

### 5.6 Middleware

Implemented with LangChain v1 middleware hooks; parameters live in `harness.yaml`.

| Middleware | Applies to | Behaviour |
|---|---|---|
| Budget | all agents | Caps steps, tokens and cost; on exhaustion forces a final answer, then `partial` |
| Loop guard | all agents | Detects repeated identical tool calls or alternating pairs; injects one warning, then stops |
| Contract | subagents | Output validation and repair (S3), evidence check (E5) |
| Handoff | orchestrator | Task validation (S1), compact rendering and storage (S2) |
| Truncation | all agents | Bounds tool results; stores the full result in the trace |
| Trace | all agents | Emits events (section 8) |

deepagents' own summarization, todo-list, filesystem and human-in-the-loop middleware are kept for
the orchestrator.

### 5.7 Workspaces and execution

- **X1** `WorkspaceBackend` implements deepagents' `SandboxBackendProtocol`. Reads and writes go to
  the ACP client (`fs/read_text_file`, `fs/write_text_file`) when the client advertises them, so
  unsaved editor buffers are seen; listing, glob and search always run locally.
- **X2** Commands the user should see run in a client terminal (`terminal/*`) when available,
  otherwise locally.
- **X3** `ScratchWorkspace` gives the reproducer and ranker an isolated copy: a `git worktree` at the
  current commit plus the uncommitted diff, or a filtered copy when the directory is not a git
  repository. Scratch commands always run locally, with a timeout and an output cap.
- **X4** Headless runs use a local backend and end-to-end eval runs a container backend (R3), both
  with the same interface.

## 6. ACP front end

Launched as `harness acp [--bundle DIR] [--profile NAME]` over stdio. Clients are configured
with the launcher `bin/harness-acp` as the command and no arguments: GUI clients start agents
with a minimal `PATH`, so the launcher calls the project's virtualenv directly and adds the usual
tool locations for ripgrep.

- **A0** API keys are read from the environment, then from `$XDG_CONFIG_HOME/agent-harness/env`.
  If the active profile's key is missing, the agent still starts and answers each prompt with a
  message naming the missing variable.

| Priority | Feature | Requirement |
|---|---|---|
| P0 | `initialize` | Record client capabilities (fs, terminal, subagents); advertise only what is implemented |
| P0 | `session/new`, `session/load` | Per-session working directory; durable SQLite checkpointer; `load` replays history |
| P0 | `session/prompt` | Token-level message and thought chunks; text, image and resource content |
| P0 | Tool calls | Correct kind, `locations`, `diff` content for every edit, `failed` status when the tool failed |
| P0 | Permissions | Via LangGraph interrupts; subagent-originated requests are routed on the child session; allow-always keyed by tool and normalized argument, never by tool name alone |
| P0 | Plan | Orchestrator todo list as plan updates |
| P0 | `session/cancel` | Cancels the running graph task promptly, including during a long tool or model call; cancelled subagents return `partial` |
| P0 | Subagent display | Section 6.1 |
| P0 | Usage | `usage_update` with tokens and cost; a parent's totals include its children |
| P0 | Config options | Mode select and one model select per role (M4) |
| P1 | Client fs and terminal | X1, X2 |
| P1 | Slash commands | `/explore`, `/resolve`, `/review`, `/cost`, `/trace` (path of the current trace), `/bundle` |
| P1 | `session/list`, `resume`, `close` | Backed by the session store |
| P1 | Client MCP servers | Tools from `mcpServers` in `session/new` are loaded for the orchestrator |
| P1 | Trace context | Honour and propagate `_meta.traceparent` |
| P2 | Elicitation, `session/fork`, titles, compaction updates, ACP v2 dual serving | |

Modes: `agent` (default), `plan` (read-only subagents only; the orchestrator proposes a plan and
waits), `ask` (explorer only, no edits). Modes change which subagents and tools the orchestrator
gets; they are defined in `harness.yaml`.

### 6.1 Showing subagents

ACP v1 has a standard representation, stabilized 2026-11-20: a subagent is a child session.
**VERIFY** field names against the schema in the installed SDK before implementing.

- **A1** When the client advertises `clientCapabilities.subagents`, each `task` invocation gets a
  child `sessionId`. The parent emits `subagent_update` (title, description, state) and a tool call
  whose content links to the child session. The delegation prompt and the final result are sent as
  session messages on the child. The child's message chunks, tool calls, plans, permission requests
  and usage are ordinary updates carrying the child's `sessionId`.
- **A2** Nesting follows the graph: `resolve_issue` is a child of the orchestrator's session and its
  steps are children of it. The LangGraph stream namespace (`subgraphs=True`) is the source of the
  parent/child relation.
- **A3** `session/cancel` on a child cancels only that subagent; the parent receives a `partial` result.
- **A4** Fallback for clients without the capability: one parent tool call per subagent, updated
  with a rolling digest of the subagent's recent actions and its final summary. Subagent tool calls
  are never emitted as unlinked top-level tool calls.
- **A5** The translator is one module, `acp/translate.py`, mapping runtime events to ACP updates. No
  other module imports ACP schema types, so a v2 translator can be added beside it.

## 7. CLI

```
harness acp   [--bundle DIR]                         ACP agent on stdio
harness run   --task FILE|TEXT [--workflow NAME]      headless single run; prints result and trace path
harness eval  SUITE [--split dev|holdout] [--repeats N] [--limit N] [--parallel N]
              [--profile NAME] [--role-model ROLE=MODEL] [--remote HOST]
harness trace show|export --format atif|otel SESSION
harness trace replay HANDOFF_ID [--live]             re-run one subagent from a recorded handoff
harness improve --experiment ID                      section 9.3
```

## 8. Tracing

- **T1** Every session writes a directory: `events.jsonl` (canonical), `acp.jsonl` (raw JSON-RPC in
  both directions, ACP sessions only) and `meta.json` (`bundle_hash`, harness code commit, resolved
  models, client name and capabilities, workspace commit). Default location is
  `$XDG_STATE_HOME/agent-harness/sessions/<id>/`; eval runs write under `experiments/`.
- **T2** Event envelope: `{seq, ts, session_id, run_id, parent_run_id, agent{name, role, model},
  type, payload, usage?, latency_ms?}`. Types: `user_message`, `llm_call` (full request messages or
  a reference to an earlier identical prefix, plus the full response), `tool_call` (arguments, full
  untruncated result, error), `handoff_in`, `handoff_out` (the full task and `SubagentResult`),
  `permission`, `budget`, `loop_guard`, `contract_repair`, `cancel`, `error`.
- **T3** `parent_run_id` reproduces the agent tree, so a subagent's trajectory can be extracted
  alone and per-subagent cost is a sum over its subtree.
- **T4** Recording is a LangChain callback handler plus the Trace middleware; it must not depend on
  LangSmith. LangSmith tracing still works through its environment variables.
- **T5** Exporters: ATIF with embedded subagent trajectories (primary; **VERIFY** whether to target
  v1.8, current in Harbor, or v2.0, published 2026-12-18), and OpenTelemetry GenAI spans as an
  optional adapter with the convention version pinned.
- **T6** Replay: `trace replay <handoff_id>` rebuilds a subagent from the recorded `handoff_in` and
  either re-runs it live (to test a changed bundle on a real past input) or replays recorded model
  and tool responses (deterministic regression test).
- **T7** Traces stay local. A redaction hook runs before any export; the default redacts values of
  environment variables whose names look like secrets.

## 9. Evaluation and improvement

### 9.1 Component suites (built first)

| Suite | Scores | Needs |
|---|---|---|
| `loc` | Explorer in `edit_localization` mode against the files and functions touched by the gold patch: file recall@k, function recall@k, cost and steps per task | Repository checkout only; seconds per task; no Docker |
| `repro` | Reproducer: test fails before and passes after the gold patch | Task container |
| `handoff` | Fraction of evidence spans that exist and were actually read; summary length; repair rate | Traces only |

### 9.2 End-to-end suites

- **Primary: `swe`.** Runs `resolve_issue` on a fixed 50-task subset of SWE-bench Verified and
  scores with the SWE-bench harness. This is the suite the improvement loop optimizes against.
- **Secondary: `tb2`.** Runs the full agent (orchestrator with free delegation) on Terminal-Bench 2
  through Harbor. It is run at milestones and on accepted candidates, as a check that gains on
  `swe` are not specific to issue resolution.

Both sit behind one `Suite` interface (`tasks()`, `run(task, bundle, profile)`, `score(result)`).

**Where they run.** End-to-end suites run on the Linux x86-64 server, not on the development Mac.

- **R1** `harness eval SUITE --remote HOST` copies the working tree and bundle to the host with
  rsync over ssh, runs the same `harness eval` there, and copies the experiment directory back.
  `HOST` is an ssh config alias; the harness stores no credentials and API keys are read from the
  remote environment.
- **R2** A long run survives a dropped connection (started detached on the host) and can be
  re-attached or resumed; finished tasks are not rerun.
- **R3** Task isolation is Docker: SWE-bench's published images for `swe`, Harbor's Docker
  environment for `tb2`. A `ContainerBackend` implements `SandboxBackendProtocol` over
  `docker exec`, so agent tools and `ScratchWorkspace` operate inside the task container.
- **R4** `--parallel N` bounds concurrent task containers. Bubblewrap and Firecracker are available
  on the host but not needed in v1; the backend interface is where they would plug in.

- **V1** Each suite has a fixed `dev` and `holdout` split, stored as task-id lists in the repository.
- **V2** `--repeats` reruns each task; reports give mean and spread, not a single number.
- **V3** Experiment store, designed to be read with grep by an optimizer:
  ```
  experiments/<bundle_hash>/
    bundle/                    copy of the bundle
    CHANGE.md                  what changed from the parent, why, predicted effect (if a candidate)
    <suite>-<split>-<run>/
      scores.json              per-task and aggregate score, cost, tokens, wall time, per-subagent cost
      summary.md               generated digest: failures grouped by first failing component
      tasks/<task_id>/         events.jsonl, result.json
  ```

### 9.3 Improvement loop (v1: manual and gated)

`harness improve --experiment ID` starts a proposer agent (the `proposer` role, a stronger model
than the defaults) with read access to
`experiments/` and write access to a copy of the bundle. It must write `CHANGE.md` with one delta,
its rationale and a predicted effect on named metrics. The candidate is evaluated on `dev`; it is
kept if it improves the score-versus-cost trade-off on `dev` and does not regress on `holdout`.
The next round checks the earlier prediction against what happened. Changes outside the bundle are
emitted as a patch for human review and never applied automatically.

## 10. Quality bar and risks

**Testing**

- A scripted fake chat model and an in-process ACP client driver (the SDK's client side) are part of
  the scaffold; ACP behaviour is tested against recorded transcripts of updates.
- Unit tests run without network or API keys. Tests that call real models are marked `live` and
  excluded by default.
- Fixture repositories in Python and TypeScript with known symbols, references and one seeded bug.

**Risks**

| Risk | Mitigation |
|---|---|
| deepagents changes several times a week | Pin exact versions; one adapter module per upstream surface |
| ACP v2 removes client fs and terminal | A5 and X1/X2 isolate them; local fallback always exists |
| Child-session support varies by client (Zed and Verre claim it; VS Code extensions unchecked) | A4 fallback; test against at least two clients |
| Cheap models produce invalid structured output | M2 `submit_result` path, S3 repair, measured by the `handoff` suite |
| Results depend on OpenRouter's choice of upstream provider for a model | Pin provider order in the profile where OpenRouter allows it; record the serving provider per call in the trace |
| A low-cost orchestrator delegates badly or loops | M6; measured on `tb2`; the `claude` profile shows how much is model and how much is harness |
| Subagent summaries drop what the orchestrator needs | S2 full payload on demand; evidence pointers mandatory |

## 11. Work packages

Each package owns the listed paths and must not edit others'. Shared types change only through
WP0's owner. "Done" means the acceptance checks pass in CI without network access unless stated.

| WP | Scope | Owns | Depends on | Acceptance |
|---|---|---|---|---|
| **0 Scaffold** | `pyproject.toml`, tooling, all of `contracts/`, test fakes, fixture repos, CLI skeleton | `contracts/`, `tests/fakes`, `tests/fixtures`, `cli.py` | — | `uv run pytest` green; contracts round-trip JSON; fake model can script a tool-calling exchange |
| **1 Bundle and models** | Section 4 | `bundle/`, `models/`, `harness/` skeleton | 0 | B1–B5, M1–M6 tests; hash stable across platforms; both profiles resolve and complete a tool call (live test) |
| **2 Trace** | Section 8 except exporters' VERIFY item | `trace/` | 0 | T1–T4, T6, T7; an agent tree run with the fake model yields a trace whose subtree costs sum to the root |
| **3 Code tools** | 5.3 tools | `tools/` | 0 | E1–E3 on both fixture repos; known symbols and references found; bounded output |
| **4 ACP core** | Vendor and restructure the adapter; all P0 rows except subagent display | `acp/` | 0 | Transcript tests for streaming, tool-call status, permission, cancel during a slow tool, load after restart |
| **5 Runtime** | Graph builder, subagent factory, middleware (5.2, 5.6) | `runtime/` | 1, 2 | S1–S4; budget and loop guard tests; orchestrator plus a stub subagent runs headless |
| **6 Explorer** | Strategies, pre-passes, prompts, evidence check | `subagents/explorer`, `harness/subagents/explorer` | 3, 5 | E4–E6; on the fixture repos a live cheap model locates the seeded bug's function |
| **7 ACP subagents** | 6.1 | `acp/translate.py` and child-session parts | 4, 5 | A1–A5 transcript tests for both capability settings, including a nested workflow and child cancel |
| **8 Workflow** | Reproducer, fixer, ranker, reviewer, runner, `resolve_issue`, `ScratchWorkspace` | `workflows/`, other `subagents/`, `backends/scratch.py` | 5, 6 | W1–W4, X3; fixes the seeded bug in the fixture repo end to end (live) |
| **9 Eval: components** | Runner, experiment store, `loc` and `handoff` suites | `eval/` | 2, 6 | V1–V3; `harness eval loc --limit 5` produces scores and a summary |
| **10 ACP extras** | P1 rows; `WorkspaceBackend` | `backends/acp_client.py`, parts of `acp/` | 4 | X1, X2 against the client driver; slash commands listed; client MCP tool callable |
| **11 Eval: end to end** | `swe` first, then `tb2`; `repro`; remote runner and `ContainerBackend` (R1–R4); ATIF export | `eval/suites/`, `eval/remote.py`, `backends/container.py`, `trace/export_atif.py` | 8, 9 | `harness eval swe --limit 3 --remote HOST` returns scores for both profiles; an interrupted run resumes; one `tb2` task scored; ATIF file validates |
| **12 Improve** | 9.3 | `eval/improve.py` | 9, 11 | A proposer run yields a candidate bundle with `CHANGE.md` and a dev/holdout comparison |

**Order.** WP0 first and alone. Then WP1–WP4 in parallel. Then WP5, followed by WP6, WP7 and WP10
in parallel, then WP8 and WP9, then WP11 and WP12.

**Milestones**

1. *Walking skeleton* (WP0–7): open a session from Zed or Verre, ask a question about a repository,
   watch the explorer work in a child session, find the trace on disk.
2. *Measured explorer* (WP9): localization recall and cost per bundle, per model.
3. *Issue resolution* (WP8, WP11): `resolve_issue` scored end to end on the server under both
   profiles, then Terminal-Bench 2.
4. *Full client integration* (WP10).
5. *Improvement loop* (WP12).

## 12. References

- deepagents and its ACP adapter: https://github.com/langchain-ai/deepagents (`libs/acp`, `libs/evals`, `examples/better-harness`)
- ACP: https://agentclientprotocol.com — subagents: `/protocol/v1/subagents.md`; schema: `/protocol/v1/schema.md`; v2 migration: `/protocol/v2/migration.md`
- MASAI: https://arxiv.org/abs/2406.11638
- ast-grep: https://ast-grep.github.io — Python API `ast-grep-py`
- Agentless (hierarchical localization): https://arxiv.org/abs/2407.01489
- Meta-Harness: https://arxiv.org/abs/2603.28052 — Agentic Harness Engineering: https://arxiv.org/abs/2604.25850
- ATIF: https://docs.harborframework.com/agents/atif
- LangChain on harness engineering: https://blog.langchain.com/improving-deep-agents-with-harness-engineering

## 13. Implementation status

What exists as of 2026-12-25 is a slice of milestone 1: an orchestrator and a read-only explorer,
served over ACP, with local traces and reloadable sessions. It was built for a first run in a
client, ahead of the work-package order in section 11, and takes shortcuts. Each row is either
work still owed or a change to the design.

**Verified:** 12 tests with scripted models (delegation, tool restriction, trace contents, session
reload from a fresh server, missing-key message) and a raw ACP exchange with the launched process.
A session was opened from Verre. **Not verified:** any run against the real default models' output
quality, and any client other than Verre.

| Area | Spec | Current state | Disposition |
|---|---|---|---|
| ACP layer (section 2) | Vendored and restructured `deepagents-acp` server | `HarnessServer` subclasses the stock `AgentServerACP` and overrides only `prompt` | Owed. Subclassing holds until child sessions (WP7) need the stream handler changed |
| Subagent display (6.1) | Child sessions, or one linked parent tool call | Stock adapter behaviour: explorer tool calls appear as flat top-level tool calls; explorer text is not shown | Owed (WP7) |
| Sessions (6) | `new`, `load`, later `list`/`resume`/`close` | `new` and `load`, backed by SQLite at `$XDG_STATE_HOME/agent-harness/sessions.db`. A session loads only from the working directory it was created in (adapter rule) | `load` done; the rest owed (WP10) |
| Modes (6) | `agent`, `plan`, `ask` changing available subagents | `ask` (approve edits and shell), `accept_edits`, `auto`: approval levels only | Design change: keep approval levels as the mode selector; add plan/read-only as a separate option later |
| Model selection (6, M4) | One model select per role | One select that switches profile, changing orchestrator and explorer together | Design change for now; per-role overrides stay owed for eval (`--role-model`) |
| Code layout (3.1) | Packages per concern, shared `contracts/` | Flat modules: `bundle.py`, `agent.py`, `acp_server.py`, `trace.py`, `tools/code_search.py`, `cli.py` | Owed; split when WP0 contracts land |
| Bundle (4) | `harness.yaml`, tool description files, strategy files | `models.yaml`, `orchestrator/prompt.md`, `subagents/explorer/{subagent.yaml,prompt.md}`. Tool descriptions are docstrings in code; strategies are a section of the explorer prompt; the only slot is `{{cwd}}` | Owed. B1 partly met (missing files and bad model strings are errors; unknown keys are not) |
| Bundle hash (B2) | SHA-256 | First 16 hex characters of it | Design change: 16 characters is the stamped form |
| Models (4.1) | Roles for every subagent, capability flags, normalized usage and cost | Roles `orchestrator` and `explorer` only; no capability flags, no cost accounting | Owed (WP1) |
| Subagents (5.2–5.4) | Six subagents with typed tasks and results | Explorer only. Task is free text; result is a fixed-format text report (`ANSWER` / `EVIDENCE` / `NOT FOUND`), not validated | Owed (WP5, WP6, WP8) |
| Explorer tools (5.3) | Eight tools | `outline`, `find_symbol`, `search_pattern`, `search_text`, `read_span`, plus the built-in `ls`, `glob`, `grep`, `read_file`. No `find_references`, `search_rule` or `list_dir`. Definition kinds exist for Python, JS/TS, Go, Rust and Java; only Python and TypeScript are tested | Owed (WP3). E1 and E3 met; E2 partly |
| Explorer strategies (E4–E6) | Named playbooks with deterministic pre-passes, evidence check | Prompt guidance only | Owed (WP6) |
| Middleware (5.6) | Budget, loop guard, contract, handoff, truncation | None beyond deepagents' defaults | Owed (WP5) |
| Workspace (X1, X2) | File access and commands through the client when offered | Local filesystem and local shell (`LocalShellBackend`); unsaved editor buffers are not seen | Owed (WP10) |
| Workflow (5.5), eval (9), improve (9.3) | — | Not started | Owed |
| Trace (T1, T2) | One directory per session; `acp.jsonl`; handoff, permission and budget events; cost | One directory per agent process, events carry `thread_id` (the ACP session id). Event types: `llm_start`, `llm_end`, `llm_error`, `tool_start`, `tool_end`, `tool_error`. `meta.json` has bundle path and hash and the profiles, not the code commit or client | Owed (WP2). T3 and T4 met |
| CLI (7) | `acp`, `run`, `eval`, `trace`, `improve` | `acp` only | Owed |
| Model snapshot (4.1) | DeepSeek V4.1 Flash "1207" as requested | `deepseek/deepseek-v4.1-flash-1214`, the nearest snapshot OpenRouter lists | Awaiting confirmation |
