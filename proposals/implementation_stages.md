---
title: Implementation stages for SPEC.md
kind: plan
status: active
created: 2026-12-25
updated: 2026-12-28
---
# Implementation stages for SPEC.md

Status: active. Stages 1 to 4 and the work on daily-use blockers are complete. Measuring explorer effectiveness is still planned. Stage 5 is partly built. Stages 6 to 9 are
not started and their order is not fixed beyond what "Needs" says. `SPEC.md` section 13 lists, area by area,
what differs from the design.

## Why stages

`SPEC.md` section 11 cuts the work into packages by ownership, for handing to separate agents. The stages
regroup those packages so that each one ends in something that can be run or seen. Stages 5 and 8 are the
client-experience track and can move anywhere after stage 1 without blocking the research track (2, 3, 4, 6,
7, 9). Stage 3 comes before stage 4 so that explorer changes are measured.

## Stage 1: typed handoffs and guard rails [done]

Subagents take typed tasks and return validated results with evidence. Budgets, loop guard and one repair
retry are enforced for the orchestrator and for subagents. Code split into packages.

As built (2026-12-25):

- Delegation is one tool per subagent whose arguments are the task's fields, in place of a generic `task`
  tool taking `{subagent, task}`. deepagents' own `task` tool is hidden and refused.
- A subagent's result always comes through a `submit_report` tool. Model capability flags were dropped.
- `ExplorerTask` has flat `paths`, `symbols` and `stacktrace` fields, not a nested `hints` object.
- After a second invalid report the result is `partial` with the spans read, if any, and `failed` otherwise.
- A report with no locations is sent back once unless it sets `nothing_found`. This was added after a live
  run in which the model named the locations only in its answer text.
- The orchestrator's file tools now use real paths. With the virtual root used before, the live orchestrator
  called `read_file` with absolute paths, found nothing and fell back to the shell.

## Stage 2: complete traces and cost [done]

One trace directory per session with handoff, permission, budget and loop-guard events; tokens and cost per
call and per subagent; raw ACP messages; `harness trace list`, `show` and `replay`.

As built (2026-12-25):

- Cost uses the provider's reported figure when there is one, then the `prices` table in `models.yaml`. A
  call with neither is counted as unpriced and adds nothing.
- `trace replay` reruns a subagent live on a recorded task. Replay from recorded responses is not built.
- No export to ATIF or OpenTelemetry (moved to stage 7) and no redaction hook.

## Stage 3: headless runs and the localization benchmark [done]

`harness run` without a client; `harness eval loc` scoring the explorer against SWE-bench Verified gold
patches; the experiment store.

As built (2026-12-25):

- Dev and holdout splits of 100 tasks each, drawn with a recorded seed.
- Metrics: file recall at 1, 3 and 5, all files found, function recall, line recall, cited lines, cost and
  steps. Repairs, loop-guard events and dropped locations are reported with them; there is no separate
  `handoff` suite.
- Run live on four dev tasks only (all four correct, $0.0064 per task). The full split has not been run.
- `--remote` is not built (stage 7).

## Stage 4: explorer depth [done]

`find_references`, `search_rule` and `list_dir` tools; five named strategies with deterministic pre-passes,
chosen by ordered rules in the bundle; a check that cited locations were shown by a tool; strategies and tool
descriptions in the bundle.

As built (2026-12-25):

- An outline counts only its signature lines as seen, so citing a function body requires reading it.
- Definition rules exist for Python, JavaScript/TypeScript, Go, Rust and Java; only Python and TypeScript
  are tested.
- Not yet measured: whether any strategy or the evidence check helps. That needs the dev split.

## Measure explorer effectiveness on the localization suite [todo]

Run the full dev split and compare explorer strategies and the evidence check using the metrics in Stage 3.

## Stage 5: subagents visible in the client [doing]

Restructure the ACP server so that each subagent appears as a linked child session, with a fallback for
clients without the capability. Live cost display, prompt cancellation, correct failed-tool status.
Needs stage 1.

As built (2026-12-25):

- A subagent is a child session if the client advertises `subagents`. Otherwise the call that started it shows its
  latest steps. Its own calls are no longer mixed with the orchestrator's.
- `usage_update` carries the orchestrator's context and the cumulative cost, everything delegated included. The
  cost goes on after a session is reopened.
- Cancelling a prompt stops the running model call or subagent at once.
- The stock server is still subclassed, not restructured: subagents report through an `Observer` in the runtime.
- Tested with scripted models and the protocol's schema, not yet in a real client.
- Still to do: cancelling one child session alone, and the `failed` status for the orchestrator's own tool calls.

## Outside the stages: blockers for daily use [done]

What someone who comes from another agent misses first.

As built (2026-12-25):

- The orchestrator gets the repository's `AGENTS.md` files, and `CLAUDE.md` where a directory has no `AGENTS.md`. Subagents do not, so the prompt tells it to pass on
  what matters for a question.
- The todo list is back. deepagents had stopped adding it while the prompt still asked for it.
- `web_search` and `web_fetch` use the Exa API and are offered to every agent, only if `EXA_API_KEY` is configured.
  The benchmark never offers them. Tested against a scripted service, not yet with a real key.
- A turn no longer ends after 80 model calls (2026-12-26): every 80 calls the orchestrator is told to update its plan, delegate reading
  and combine calls, and goes on. It ends at 400 calls, 4M tokens or, in an interactive session, $2, and `continue` starts the count anew. Tested with scripted models only.

## Stage 6: issue-resolution workflow [todo]

Reproducer, fixer, ranker, reviewer and runner subagents; isolated scratch copies; the `resolve_issue`
pipeline. Needs stages 1 and 4. `shell_permissions_concept.md` bears on what the reproducer and runner may
execute.

## Stage 7: end-to-end benchmarks on the server [todo]

Docker task backend; `--remote` runner with resume; the 50-task SWE-bench subset under both profiles, then
Terminal-Bench 2; ATIF export. Needs stages 3 and 6, the ssh host alias and API keys on the server.

## Stage 8: deeper client integration [todo]

File access and commands through the client; slash commands; session list, resume and close; client-supplied
MCP servers; per-role model selection. Stage 5 helps.

## Stage 9: improvement loop [todo]

`harness improve`: a proposer reads the experiment store, edits a copy of the bundle, and the candidate is
accepted or rejected on the dev and holdout splits. Needs stages 3 and 7.
