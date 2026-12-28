# Agent Harness — Specification

Status: draft v0.4 (2026-12-25). Research project. Stages 1–4 of the implementation plan are
built; section 13 records what exists, what was verified and what is still owed.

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
| Delegation | One typed tool per subagent; final results through a `submit_report` tool | S1, M2: tool schemas are the most reliable structured interface across low-cost models |
| Guard rails | One middleware for budget, loop guard, truncation and result repair, applied to orchestrator and subagents alike | Section 5.6 |
| Models | Each agent names model tags, and config fills the tags; OpenRouter and Anthropic supported from day one. Default profile: DeepSeek V4.1 Flash for all agents. Variants: Claude Sonnet with Haiku (`anthropic`), GPT Sol with Luna (`openai`), Gemini 4 Neon with Hydrogen (`gemini`) | `langchain-openrouter` (0.3.1), `langchain-anthropic`; section 4.1 |
| Benchmarks | SWE-bench Verified subset is primary; Terminal-Bench 2 is secondary | Section 9.2 |
| Benchmark host | End-to-end suites run on a Linux x86-64 server reached over ssh, with rootless Podman behind the `docker` command as the task sandbox | Section 9.2 |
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
  capabilities/              the user's skills and MCP servers (section 4.2)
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
  models.yaml                sets of models by tag; when to compact; price table
  orchestrator/prompt.md
  subagents/<name>/subagent.yaml    description shown to the orchestrator, model tags, tool list,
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

`models.yaml` holds sets of models. A set maps tags (`strong`, `weak`, `explore`, `advisor`) to
`provider:model` strings — `openrouter:<vendor>/<model>` or `anthropic:<model-id>`. The key `models`
is the default set, `models_NAME` a variant; each is a *profile* (`default`, `NAME`). Agents name
tags, not models: `model: [explore, weak]` in `subagent.yaml` (and under `orchestrator` in
`harness.yaml`) takes the first tag that the profile fills.

| Profile | `strong` (orchestrator) | `explore`, else `weak` (explorer) |
|---|---|---|
| `default` | `openrouter:deepseek/deepseek-v4.1-flash-1214` | the same |
| `anthropic` | `openrouter:anthropic/claude-sonnet-5.6` | `openrouter:anthropic/claude-haiku-5.5` |
| `openai` | `openrouter:openai/gpt-6.2-sol` | `openrouter:openai/gpt-6-luna` |
| `gemini` | `openrouter:google/gemini-4-neon` | `openrouter:google/gemini-4-hydrogen` |

A variant never falls back to `models`, so that it cannot use another vendor unnoticed. `models`
declares the tags (an empty value declares without filling); a tag that is not declared there, or an
agent left without a model in any profile, is a load error. `advisor` is declared but not used yet.

Model ids are pinned snapshots where the provider has them, never `latest` aliases, so results stay
comparable.

- **M1** A role resolves to a LangChain chat model through one place, `ModelSet.resolve(role)`, which
  applies the profile, then per-role overrides. A role is the name of an agent.
- **M2** Every model must support tool calling; nothing else is assumed. A subagent's final result
  is always obtained through a mandatory `submit_report` tool whose schema is the output contract,
  so the harness does not depend on provider-specific structured output. Models carry no
  capability flags.
- **M3** Usage is normalized to `{input, output, cache_read, cache_write, cost_usd, unpriced_calls}`.
  Cost comes from the provider's response when it reports one (OpenRouter does), otherwise from the
  `prices` table in `models.yaml` (USD per million tokens, cached input priced separately). A call
  with neither is counted in `unpriced_calls` and adds nothing to `cost_usd`; it is never guessed.
- **M4** Role-to-model overrides can be set per ACP session (section 6) and per eval run.
- **M5** `--profile NAME` selects a profile on every CLI entry point and is recorded in `meta.json`.
  The bundle hash covers all profiles; the active profile is stamped separately, so two runs of one
  bundle under different profiles are directly comparable.
- **M6** The orchestrator is itself a low-cost model in the default profile. Prompts and middleware
  must not assume a strong orchestrator: task validation (S1), budgets and the loop guard apply to
  it as they do to subagents.
- The `proposer` role (section 9.3) has no default and must be set explicitly.

### 4.2 Skills and MCP servers

Design and reasons: `proposals/skills_mcp_concept.md`.

- **K1** Skills come from `.agents/skills` in the workspace and its parents up to the repository root, then
  `~/.agents/skills`. An agent loads one with the `read_skill` tool, whose description lists them.
- **K2** MCP servers come from `$XDG_CONFIG_HOME/agent-harness/mcp.json` only, never from a repository. Their tools
  are named `mcp__<server>__<tool>` and get a class from the server's annotations, which the permission policy decides
  on. Subagents only get tools declared read-only.
- **K3** Remote servers can use OAuth. `harness mcp login` signs in; a session only reports that it is needed.
- **K4** `skills: false` and `mcp: false` opt out, under `orchestrator` or `subagent_defaults` in `harness.yaml`, or in a
  `subagent.yaml`, which takes precedence. Eval runs have neither.

## 5. Subagents and workflows

### 5.1 Principles

- A subagent sees its typed task and nothing else: no orchestrator history, no other subagent's
  trajectory (deepagents `isolated` mode).
- Read-only subagents may run in parallel. Only the orchestrator and the `worker` write to the user's
  workspace, the worker only the files that its task names, and one worker at a time.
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
| `explorer` | `ExplorerTask{question, kind: locate\|explain\|impact\|edit_localization, paths[], symbols[], stacktrace, max_locations}` | `ExplorationReport{answer, locations[Evidence + role: definition\|usage\|edit_site\|test\|config\|other, rank], confidence, strategies_used, not_found[], dropped_locations[]}` |
| `worker` | `WorkerTask{goal, context, files[], check}` | `WorkReport{files_changed, check{command, passed, output}, interfaces[], not_done[]}` |
| `reproducer` | `ReproTask{issue, hints}` | `ReproResult{test_path, test_source, command, fails_before: bool, failure_excerpt, template_notes}` |
| `fixer` | `FixTask{issue, locations with line-numbered code, constraints, n_candidates}` | `PatchCandidates{candidates[{id, edits, rationale}]}` |
| `ranker` | `RankTask{issue, candidates, repro, test_results}` | `Ranking{order, per_candidate{applies, repro_flipped, regressions}, chosen, reason}` |
| `reviewer` | `ReviewTask{diff, intent, evidence}` | `Review{verdict: approve\|revise, issues[{severity, evidence, suggestion}]}` |
| `runner` | `RunTask{command, cwd, goal}` | `RunReport{exit_code, verdict, key_lines[], log_ref}` |

Handoff rules:

- **S1** The orchestrator has one delegation tool per subagent, named after it (`explorer`), whose
  arguments are the fields of the subagent's input contract. Tool schemas are what low-cost models
  handle most reliably, so the task is typed by the schema and not by a JSON string inside a generic
  `task` tool. Arguments that fail validation come back as a tool error naming the fields.
  deepagents' own generic `task` tool is hidden from the model and refused if called.
- **S2** The orchestrator receives a compact rendering: status (with the stop reason when not `ok`),
  summary, evidence as `path:start-end (symbol) — why`, open questions, and the path of the full
  result. The full task and `SubagentResult` are stored as `<handoff_id>.json` in a handoff directory
  outside the workspace, which the orchestrator reads as `/handoffs/<handoff_id>.json`.
- **S3** A submission that fails validation, or that the subagent's own acceptance check sends back
  (for the explorer: no locations and not marked `nothing_found`), gets one repair attempt with the
  reason. After a second failure the run ends: `partial` with the spans read so far if there are
  any, otherwise `failed`. The rejected submissions stay in the trace.
- **S4** A subagent is a bundle `SubagentSpec` plus a code-side `SubagentImpl` (tools, task message
  with pre-pass, acceptance check, result construction). The shared runner supplies the model loop,
  guard rails, usage, storage and trace events, so adding a subagent means writing only those four
  parts. Subagent state is not checkpointed with the session.
- **S5** `SubagentResult` carries `subagent`, `status`, `summary`, `evidence`, `open_questions`,
  `payload` (the output contract as JSON), `stop_reason`, `usage` and `handoff_id`. The model writes
  none of the last three.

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
- **E2** `find_symbol`, `find_references` and `outline` have per-language definition rules for
  Python, JavaScript/TypeScript, Go, Rust and Java; only Python and TypeScript are tested. Other
  ast-grep languages work through `search_pattern`, `search_rule` and `search_text`.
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

- **worker** (built) — carries out a self-contained portion of a change of any kind. File tools, shell, `outline`,
  `find_symbol`, `find_references`. The permission gate holds its file tools to `files`, the sandbox its shell
  (profile `files`), apart from caches and build directories that git ignores. `files_changed` and the outcome of `check` come from the runtime. In `ask` mode the user is
  asked once, for the delegation. Reasons: `proposals/worker_subagent_concept.md`.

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
| Check-in | orchestrator | Every 80 model calls of a turn: a note to update the todo list, delegate and combine calls, then go on |
| Loop guard | all agents | Detects repeated identical tool calls or alternating pairs; injects one warning, then stops |
| Contract | subagents | Output validation and repair (S3), evidence check (E5) |
| Handoff | orchestrator | Task validation (S1), compact rendering and storage (S2) |
| Credentials | all agents, except in `harness eval` | Replaces credentials in tool results and messages by placeholders before truncation; refuses placeholders in files and commands, and credentials in web and MCP arguments |
| Truncation | all agents | Bounds tool results; stores the full result in the trace |
| Trace | all agents | Emits events (section 8) |

These are implemented as one `GuardMiddleware` around a per-run `RunTracker`, plus the subagent
runner for the contract and handoff rows and the trace recorder for the last. The orchestrator's
tracker resets each user turn, and a turn's token and cost budget includes what it delegated.

The token limit leaves out input that the provider read from its cache. The orchestrator's cost
limit holds only in interactive sessions; a headless run is bounded by calls and tokens.

`CompactionMiddleware` replaces deepagents' summarization for the orchestrator, on top of the same
code: the limit per model comes from `context` in `models.yaml`, the strategy from `compaction` in
`harness.yaml`. A subagent with the strategy `report` is reminded and stopped by the guard instead.
Reasoning and open points: `proposals/compaction_concept.md`.

deepagents' own filesystem and human-in-the-loop middleware are kept for the
orchestrator. The todo list is LangChain's `TodoListMiddleware`, which deepagents no longer adds.

### 5.7 Workspaces and execution

- **X1** `WorkspaceBackend` implements deepagents' `SandboxBackendProtocol`. Reads and writes go to
  the ACP client (`fs/read_text_file`, `fs/write_text_file`) when the client advertises them, so
  unsaved editor buffers are seen; listing, glob and search always run locally. Paths are real
  paths, not a virtual root: the client opens files by the paths in tool calls, and relative
  paths, as in subagent evidence, resolve against the workspace.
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
harness acp   [--bundle DIR] [--profile NAME]              ACP agent on stdio
harness run   TEXT|@FILE [--cwd DIR] [--mode auto|accept_edits|ask]
              [--subagent NAME [--kind KIND]] [--json]      headless single run; result on stdout,
                                                            cost and trace path on stderr
harness eval  SUITE [--split dev|holdout] [--limit N] [--tasks ID,ID] [--repeats N]
              [--parallel N] [--resume RUN_DIR] [--remote HOST]
harness mcp   add NAME (--url URL | -- COMMAND ...) | remove NAME | list
              | login NAME [--scope SCOPES] | logout NAME
                                                            the user's MCP servers (section 4.2)
harness trace list                                         recorded sessions, newest first
harness trace show SESSION [--events]                      per-agent cost table, handoffs, guard events
harness trace replay HANDOFF_ID [--cwd DIR]                run a subagent again on a recorded task
harness trace scrub [--apply]                              replace credentials in what earlier sessions stored
harness trace export --format atif|otel SESSION            (owed)
harness improve --experiment ID                            section 9.3 (owed)

run, eval and replay also take --bundle, --profile and --role-model ROLE=MODEL.
```

## 8. Tracing

- **T1** Every session writes a directory: `events.jsonl` (canonical), `acp.jsonl` (raw JSON-RPC in
  both directions, ACP sessions only) and `meta.json` (`bundle_hash`, harness code commit, profile
  and resolved models, client name and capabilities, workspace path and commit). Default location is
  `$XDG_STATE_HOME/agent-harness/sessions/<session_id>/`; eval runs write each task's trace into
  the experiment store. Protocol messages that belong to no session (`initialize`) go to a
  per-process `connection-<pid>.jsonl`.
- **T2** Event envelope: `{seq, ts, type, agent, handoff_id, ...}`, where `agent` is the agent's name
  and `handoff_id` is set for everything inside a subagent run. Types: `user_message`, `llm_call`
  (request, full response, model, usage with cost, latency), `tool_call` (arguments, full
  untruncated result, error, latency), `handoff_in` (the task), `prepared` (strategy and pre-pass
  output), `handoff_out` (the full `SubagentResult`), `permission`, `budget`, `check_in`, `loop_guard`, `compaction`,
  `contract_repair`, `tool_cost` (a paid request of a tool), `cancel`, `turn_end`, `error`. An `llm_call` whose request extends the
  conversation already logged for that agent run records only the new messages plus
  `prefix_of: <seq>` and `prefix_len`, which keeps long loops from growing quadratically on disk.
- **T3** `agent` and `handoff_id` attribute every event to one agent run, so a subagent's trajectory
  can be extracted alone and per-subagent cost is a sum over its events. `run_id` and
  `parent_run_id` from LangChain are kept on model and tool events.
- **T4** Recording is a LangChain callback handler plus events emitted by the runtime; it must not
  depend on LangSmith. LangSmith tracing still works through its environment variables.
- **T5** Exporters: ATIF with embedded subagent trajectories (primary; **VERIFY** whether to target
  v1.8, current in Harbor, or v2.0, published 2026-12-18), and OpenTelemetry GenAI spans as an
  optional adapter with the convention version pinned.
- **T6** Replay: `trace replay <handoff_id>` reruns a subagent live on the recorded task, to try a
  changed bundle or model on a real past input. Deterministic replay from recorded model and tool
  responses, for regression tests, is owed.
- **T7** Traces stay local. Credentials are replaced when an event is written, not only on export: known
  formats, private keys, and the values of environment variables and `.env` entries whose names look like secrets.

## 9. Evaluation and improvement

### 9.1 Component suites (built first)

| Suite | Scores | Needs |
|---|---|---|
| `loc` | Explorer in `edit_localization` mode on SWE-bench Verified issues, against the files, functions and lines the gold patch changes: file recall@1/3/5, all-files-found, function recall, line recall, cited lines, cost and steps per task. Also reports, per run, report repairs, loop-guard events and cited locations dropped as unread | Repository checkout only; no Docker |
| `repro` | Reproducer: test fails before and passes after the gold patch | Task container |
| `handoff` | Folded into the other suites' results (see `loc`), since its measures come from the same traces | — |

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
- **R3** Task isolation is Docker, provided on the server by rootless Podman 5.7 (`podman-docker`,
  `docker-compose-v2`, the user's `podman.socket`; clients of the API need
  `DOCKER_HOST=unix:///run/user/UID/podman/podman.sock`). In `~/.config/containers/containers.conf`
  `default_rootless_network_cmd` must be `slirp4netns`: with the default, `pasta`, Ubuntu 26.04's
  AppArmor profile makes `docker compose up` and `podman rm` fail after a container has succeeded.
  CPU, memory and process limits work; pinning to cores needs `cpuset` delegated by root.
  Images are SWE-bench's published ones for `swe` and Harbor's Docker environment for `tb2`. A `ContainerBackend` implements `SandboxBackendProtocol` over
  `docker exec`, so agent tools and `ScratchWorkspace` operate inside the task container.
- **R4** `--parallel N` bounds concurrent task containers. Bubblewrap and Firecracker are available
  on the host but not needed in v1; the backend interface is where they would plug in.

- **V1** Each suite has a fixed `dev` and `holdout` split, stored as task-id lists in the repository
  with the seed that drew them. `loc` uses 100 tasks each, drawn from the 500 Verified instances.
- **V2** `--repeats` reruns each task; reports give the mean and, across repeats, the range and
  standard deviation of each headline metric.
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
| A low-cost orchestrator delegates badly or loops | M6; measured on `tb2`; the `anthropic` profile shows how much is model and how much is harness |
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

**Stages.** Implementation follows nine stages, each ending in something runnable, in place of
strict work-package order. Stages 5 and 8 are the client-experience track and can move. Their state
is tracked in `proposals/implementation_stages.md`.

| # | Stage | Work packages | Status |
|---|---|---|---|
| 1 | Typed handoffs and guard rails | 0, 5 | Built, awaiting review |
| 2 | Complete traces and cost | 1, 2 | Built, awaiting review; export and deterministic replay owed |
| 3 | Headless runs and the localization benchmark | 9 | Built, awaiting review |
| 4 | Explorer depth | 3, 6 | Built, awaiting review |
| 5 | Subagents visible in the client | 4, 7 | Partly built, awaiting review |
| 6 | Issue-resolution workflow | 8 | Next on the research track |
| 7 | End-to-end benchmarks on the server | 11 | |
| 8 | Deeper client integration | 10 | |
| 9 | Improvement loop | 12 | |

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

State on 2026-12-25, after stages 1–4 of the implementation plan (typed handoffs and guard rails;
traces and cost; headless runs and the localization benchmark; explorer depth).

**Verified**

- 47 tests with scripted models, no network: search tools, bundle validation, cost accounting, the
  subagent runner (validation, repair, budgets, loop guard, failure), ACP sessions (typed
  delegation, trace contents, per-turn budget, reload after restart, missing key), gold-patch
  scoring and the eval runner.
- Live, default profile: the explorer alone and the orchestrator with delegation on the fixture
  repository; one prompt through the launcher over raw stdio; `harness eval loc --limit 4`.
- That four-task run scored 1.00 on file and function recall at $0.0064 per task. Four tasks from
  one repository say the pipeline works; they say nothing yet about localization quality.

**Not verified:** the full dev split, any client other than Verre, and
languages other than Python in the benchmark.

**Built as specified:** sections 4 (bundle, strict loading, profiles, prices), 5.2 (contracts and
handoff rules), 5.3 (all eight tools, strategies with pre-passes, evidence check, partial results),
5.6 (guard rails), the `loc` suite with experiment store, splits, repeats and resume, and tracing
T1–T4.

**Owed or changed**

| Area | Spec | Current state | Disposition |
|---|---|---|---|
| ACP layer (section 2) | Vendored and restructured `deepagents-acp` server | `HarnessServer` subclasses the stock `AgentServerACP`, overriding session setup, `prompt`, `cancel` and interrupt handling to add tracing | Owed (stage 5) |
| Subagent display (6.1) | Child sessions, or one linked parent tool call | Built, awaiting review: child sessions where the client advertises them, otherwise the latest steps in the parent's tool call. A child's replies arrive whole, not token by token | Cancelling one child (A3) owed (stage 5) |
| Usage in the client (6) | `usage_update` with cost | Built, awaiting review: context and cumulative cost after every model call. Not sent for a model whose context size is unknown, as the protocol requires it | — |
| Sessions (6) | `new`, `load`, later `list`/`resume`/`close` | `new` and `load` on SQLite. A session loads only from the working directory it was created in | Rest owed (stage 8) |
| Modes (6) | `agent`, `plan`, `ask` | `ask`, `accept_edits`, `auto`: approval levels only | Design change; a plan or read-only option comes separately |
| Model selection (6, M4) | One select per role in the client | One select switching the whole profile; per-role overrides exist on the command line (`--role-model`) | Client part owed (stage 8) |
| Bundle hash (B2) | SHA-256 | Its first 16 hex characters | Design change |
| Orchestrator stack | — | Built with `create_deep_agent`, so deepagents' default middleware and any per-provider profile it applies are part of behaviour but not of the bundle hash | Known gap; pin `deepagents` exactly, or assemble the stack ourselves |
| Project rules | — | `AGENTS.md` files (`CLAUDE.md` where a directory has none) from the repository's root down to the workspace, in the orchestrator's system prompt; the text around them is in the bundle | Addition, awaiting review |
| Web access | — | `web_search` and `web_fetch` through Exa for every agent, offered only with `EXA_API_KEY`; never in `harness eval` | Addition, awaiting review |
| Subagents (5.4), workflow (5.5) | Reproducer, fixer, ranker, reviewer, runner; `resolve_issue` | Explorer, and `worker`, which was not in the spec | Owed (stage 6) |
| Workspace (X1, X2) | Through the client when offered | Local filesystem and shell; unsaved editor buffers are not seen | Owed (stage 8) |
| Permissions (6) | Allow-always keyed by tool and normalized argument | Built, awaiting review: a policy by class of command, credentials, keys by command and subcommand, a process sandbox (`proposals/shell_permissions_concept.md`) | Subagent requests on child sessions replaced by fixed profiles; sandbox tested on macOS and the benchmark host |
| Trace export (T5) | ATIF and OpenTelemetry exporters | Not started | Owed (stage 7) |
| Redaction (T7) | Before an export | When written, and in what the model gets (`proposals/content_filters_concept.md`, phase 1) | Built, awaiting review |
| Replay (T6) | Live and deterministic | Live only | Deterministic replay owed |
| Suites (9.1, 9.2) | `loc`, `repro`, `swe`, `tb2`; `--remote` | `loc` only, run locally | Owed (stages 6–7) |
| Improvement loop (9.3) | `harness improve` | Not started | Owed (stage 9) |

**Fixed along the way:** since sessions became durable, creating a session without an API key
failed inside the server instead of producing the missing-key message, because the agent is now
assembled at session creation. A placeholder model that fails only when called restores the
message; a test covers it with the SQLite store.
