---
title: Compaction strategy
kind: concept
status: active
created: 2026-12-26
updated: 2026-12-28
related: [implementation_stages.md, skills_mcp_concept.md]
---
# Compaction strategy

Status: Phases 1 and 2 are complete. The Phase 3 explorer report policy shipped and its localization comparison is pending.
The policies were tried with DeepSeek on Terminal-Bench at 30K and 90K tokens and with Claude at 30K (phase 5). They hold up, but show no gain in tasks solved or in cost,
and four faults were found and fixed, two of them in PR 17. `summarize` for subagents and the rest of the evaluation are open. Asked for on 2026-12-26: a
trigger around 400K tokens for a model with a 1M window, set per model; a strategy that can be changed per subagent and by default keeps
all user turns, gives a reminder 20K tokens before the trigger, and stores what was removed where the agent can search it, disclosed only
after a compaction; other defaults for the explorer. The three questions were decided the same day.

The research behind this, with sources: [Compaction for coding agents](https://claude.ai/artifact/KxoX5qiJVgJCNyjCGmDfKz).

## Proposal in short

1. **When** belongs to the model and is set in `models.yaml`: 400K tokens, or 80% of the window if that is less.
2. **What happens** belongs to the agent and is set in `harness.yaml`, with overrides in `subagent.yaml`. There are three strategies:
   `summarize` (default), `report` (stop and hand in the result; the explorer's default) and `off`.
3. **`summarize` relies on the summary only for what exists nowhere else.** User turns are copied word for word. The todo list, the files
   changed and the skills loaded come from recorded state. The model writes only the rest.
4. **Nothing is lost.** What is removed goes to a log that the agent can search. The agent first hears of the log after a compaction.
5. **One reminder, then at least one step.** The agent always gets a model call between the reminder and the compaction.

## Where things stood

The orchestrator compacted through the defaults of `deepagents` 0.7.56, the explorer not at all.

| | Before phase 1 | Problem |
|---|---|---|
| Trigger | 85% of the window that the provider package reports: 891K for DeepSeek V4.1 Flash. 170K for Sonnet 5.6 through OpenRouter, whose window the package does not know | too late, and dependent on package metadata |
| Kept | the last 10% of the window, or the last 6 messages | older user turns survive only if the summary mentions them |
| Stored log | `/conversation_history/` in the root of the file system | a normal user cannot write there: the log is dropped, with a warning in the program's log only |
| Log format | XML with escaped text | `a < b` is stored as `a &lt; b`, so searching for code fails |
| Reminder | none | |
| Turn budget | 4M tokens, cached input counted in full on every call | about 10 calls per turn at 400K (Q1) |

## Settings

### Per model: `models.yaml`

```yaml
# When the conversation is compacted, in tokens of the whole request.
context:
  default: {compact_at: 400000, max_fill: 0.8}     # whichever is less
  # Not known to the provider package, so it is stated here.
  openrouter:anthropic/claude-sonnet-5.6: {window: 1000000}
  # Prices rise for the whole request above these sizes (Q2).
  openrouter:openai/gpt-6.2-sol: {compact_at: 250000}       # above 272K
  openrouter:openai/gpt-6-luna: {compact_at: 250000}        # above 272K
  openrouter:anthropic/claude-haiku-5.5: {compact_at: 90000}  # above 100K
```

- With the default, a 1M model compacts at 400K, a 272K model at 218K and a 128K model at 102K.
- `window` overrides what the provider package reports. If neither knows it, the harness assumes 200K and warns once.
- Entries are keyed by `provider:model`, like `prices`, so every set of models and every role that uses the model gets them.
- The size is what the provider reported for the last call plus an estimate for the messages since. The estimate alone is used only before the first call.

### Per agent: `harness.yaml` and `subagent.yaml`

```yaml
# harness.yaml: for every agent, unless it says otherwise
compaction:
  strategy: summarize      # summarize | report | off
  remind_before: 20000     # tokens before the trigger; 0 for no reminder
  keep_user_turns: all     # all | a number of tokens, newest first
  max_user_turn: 10000     # a longer one keeps its start and end (Q3)
  keep_recent: 0.1         # latest messages kept as they are: a share of the limit, or a number of tokens
  keep_recent_min: 20000   # at least this much, for a share
  history: true            # store what is removed, and say where after compacting
```

```yaml
# subagents/explorer/subagent.yaml
compaction:
  strategy: report
  remind_steps: 4          # also remind this many steps before the step limit
```

- The orchestrator takes a `compaction:` block of its own under `orchestrator:`. A key that is not set comes from the level above.
- An agent can set `compact_at` to compact earlier than its model does, never later.
- As everywhere in the bundle, an unknown key or a value that cannot work (`remind_before` + a number of tokens in `keep_recent` ≥ `compact_at`) is an error on load.
- `keep_recent` is a tenth of the limit, but at least 20K. A tenth alone would be 9K at 90K, a few tool results. Neither it nor `remind_before` is more than
  a quarter of what is left after 15K for prompt, tools and summary (prompt and tools alone are about 5K); more than that, and the next compaction follows within a few calls.

  | Limit | 400K | 250K | 160K | 90K | 60K | 30K |
  |---|---|---|---|---|---|---|
  | Kept | 40K | 25K | 20K | 18.8K | 11.3K | 3.8K |
  | Reminder before | 20K | 20K | 20K | 18.8K | 11.3K | 3.8K |

- Sizes include the reasoning that is sent back with the replies: as the provider counted it, else estimated.

The texts are files, so that they are part of the bundle hash and can be compared in evals: `policy.md`, `reminder.md`, `summary.md`,
`resume.md`, `history.md` and, for `report`, `report.md`, all in `harness/compaction/`. A subagent directory may hold its own version of each.

## The default: `summarize`

| Step | What the agent sees |
|---|---|
| From the start | `policy.md` in the system prompt: long conversations are summarized and go on afterwards, so do not stop early; keep the todo list current. It does not mention the log |
| 20K before the trigger | `reminder.md`, once: update the todo list, write down decisions, constraints and results that are in no file yet, then carry on |
| At the trigger | one call to the same model, on the same prefix, so that the history is read from the cache |
| Afterwards | system prompt, one message built as below, the latest messages unchanged |

The message after a compaction has five parts. Only the last is written by a model:

1. What happened: earlier messages were replaced; statements in the summary are notes to verify.
2. **All user turns that were removed**, numbered, word for word. They are taken from the stored session each time, not from the
   previous summary, so a tenth compaction still has the first turn intact.
3. State the harness knows: the todo list, files written or edited, skills loaded (to be read again if needed), subagent reports by path.
4. Where the log is, and that `grep` and `read_file` work on it. (In the message this comes first.)
5. The summary: decisions and reasons, findings, failed attempts, current state, next step. `summary.md` tells the model that parts 2 and 3 are kept anyway.

Rules for the edges:

- **The reminder is never skipped.** If one large tool result jumps over the reminder and the trigger together, the reminder is given first and
  compaction waits for one call, unless the request would no longer fit the window.
- **The reminder keeps its place** in the conversation until it is compacted away. Moving or removing it would invalidate the cache behind it.
- **Tool calls and their results stay together** at the cut.
- **Claude's reasoning is kept only for an unchanged prefix.** It is valid only after exactly the conversation it was written in. The prefix that a compaction leaves
  unchanged is the system prompt and the tools, so all reasoning from before it is left out, that in the latest messages included, and does not count for `keep_recent`.
  Reasoning written afterwards stays. A longer prefix, such as the first steps, would keep the oldest reasoning, which helps least, and take its room for good.
  The summary is written while all reasoning is still valid and readable, so `summary.md` asks for the conclusions that are found only there.
- **Other models get the reasoning in the latest messages back.** Leaving it out everywhere would make room, but is not known to be accepted by every provider.
- **A context overflow reported by the provider** compacts at once, without a reminder.
- **If the summary call fails** or comes back empty, the turn goes on uncompacted and it is tried again ten messages later, as long as the window allows.
- **User turns take at most a third of `compact_at`** together. Beyond that the first and the latest stay and the others are in the log;
  otherwise a compaction could free nothing.

## The stored log

A file, not a new tool, for the orchestrator: it already has `grep` and `read_file`, and a file adds nothing to the prompt before it is needed.

- One log per session in `~/.local/state/agent-harness/history/`. The agent gets the real path; reading it is not asked for. A mount like
  `/handoffs/` was tried and dropped: `deepagents` lists every mount in the system prompt, which would disclose the log from the start.
- Plain text, not escaped. Each message starts with a line such as `### 0412 tool read_file src/app.py`, so that a hit can be placed and
  the lines around it read. The path of the call is on that line because `grep` shows single lines.
- It is appended to at each compaction and holds what the agent saw: tool results as they were cut for it. The trace has them whole.
- Only the message after a compaction names the path. `policy.md` and the tool descriptions do not.
- It holds the same material as the session store and the trace, so it is no new kind of exposure. It is written readable for the user only.

**Subagents that summarize** have no general file tools. They get `search_history(pattern, around)` instead, offered from the
first compaction on. Adding a tool changes the start of the prompt and so costs its cache once, but at that moment the rest of the cache is lost anyway.

## The explorer: `report`

The explorer answers one question and returns citations; what it read can be read again. Summarizing would cost a call and blur the
line numbers that it has to report. So it never compacts:

- **4 steps before its step limit** it is told once to finish the check it is on and submit, with what is missing under `open_questions`.
- **At the limit**, or when its context reaches the model's `compact_at`, only `submit_report` is offered, as today when the budget runs out. The result is `partial`.
- 20K tokens before `compact_at` the same reminder is given. With 25 steps and 600K tokens in total this will rarely happen.
- User turns do not arise: the task is its first message and stays.

Suggested settings for later subagents:

| Kind | Strategy | Why |
|---|---|---|
| Search, review, anything read-only that returns findings | `report` | can be run again with a narrower question |
| Implementing over many steps | `summarize` | its state is in the files, its reasons are not |
| Running and debugging in a terminal | `summarize`, larger `keep_recent` | output often cannot be produced again |

## What was tried

A prototype of about 60 lines, a subclass of `deepagents`' own middleware, on the ACP server with a scripted model, in `ask` mode, as a user without rights to `/`:

- A middleware named `SummarizationMiddleware` replaces the default one in its place in the stack; no fork is needed.
- The reminder appeared once, kept its place in the following calls, and was still there after the session was loaded by a second server.
- After compaction the removed user turns were there word for word, and turns still in the kept part were not repeated.
- The first compaction wrote the log, `grep` found `if a < b && c` in it after the reload, and nobody was asked for permission.
- When one result jumped over both thresholds, the reminder came first and compaction followed on the next call.

Not tried: real models, cache hits at a provider, images in user turns, several compactions in one session, the todo list and file list, `report`.
The prototype overrides private methods (`_offload_to_backend`, `_build_new_messages_with_path`). `deepagents` is pinned below 0.8, and a test per method should
fail when an update changes them.

## Questions

### Q1: What should the token limit of a turn count? [done]

Decided 2026-12-26: input read from the cache does not count.

At 400K, the limit of 4M tokens is used up after 10 calls, although nearly all of that is cached input. Recommended: count only output and
input that was not read from the cache; steps and cost stay as limits. The alternative is to raise the number, which also raises it for uncached runs.
Without a change here, a later trigger is of little use.

### Q2: Compact earlier where the price rises? [done]

Decided 2026-12-26: yes, with the limits in `models.yaml`. GPT-6 Luna has the same step as Sol and got the same limit.

GPT-6.2 Sol costs [double for the whole request above 272K](https://developers.openai.com/api/docs/models/gpt-6.2-sol) input tokens, Haiku 5.5
[five times as much above 100K](https://platform.claude.com/docs/en/about-claude/pricing). A cached call to Sol costs about $0.08 at 400K against $0.025 at 250K, before output.
Recommended: 250K and 90K for these two, 400K for the others. The alternative is 400K everywhere, which is simpler and compacts less often.

### Q3: Very long user turns? [done]

Decided 2026-12-26: shorten above 10K tokens (`max_user_turn`).

"All user turns" includes a pasted log of 100K tokens, which would then stay for good and could make every compaction pointless. Recommended: every turn
is kept, but one above 10K tokens is shortened to its start and end, with its place in the log. The alternative is no exception, and an error when the turns alone fill
half of `compact_at`.

## Phase 1: settings and trigger [done]

- [x] `context` in `models.yaml` and `compaction` in `harness.yaml` and `subagent.yaml`, with the checks on load
- [x] trigger from these settings; the ACP usage display takes `window` from there too
- [x] turn budget as decided in Q1
- [x] plain-text log

## Phase 2: `summarize` for the orchestrator [done]

- [x] policy, reminder, summary and resume texts
- [x] user turns, todo list, changed files, skills and reports in the message after compaction
- [x] a `compaction` event in the trace: size before and after, time, cost, path of the log; `harness trace show` lists it
- [x] a line in the ACP client when a compaction happens

## Phase 3: `report` for the explorer [doing]

- [x] reminder by steps and by tokens, forced report at `compact_at`
- [ ] [todo] compare on the `loc` suite with and without the reminder: score, and how many runs end `partial`

## Phase 4: `summarize` for subagents [todo]

- [ ] `search_history`, offered after the first compaction; built with the first subagent that needs it

## Phase 5: does it hold? [doing]

The benchmarks we have will rarely reach a compaction, so the trigger is set very low for these runs (30K to 50K).

- [ ] rules given in the first turn ("do not touch the tests", "ask before adding a dependency") are still followed at the end
- [ ] facts that are only in the log are found: how often is it searched, how often should it have been
- [x] compare tasks solved, tokens and cost against no compaction at 90K
- [ ] compare tasks solved, tokens and cost against no compaction at 400K
- [ ] the reminder does not make a model stop early; Opus 5.5 mostly wrapped up after a context warning in one study

**First run, 2026-12-26.** Eight Terminal-Bench 2.0 tasks, DeepSeek V4.1 Flash, one run per task, compaction at 30K tokens for everyone.
"Old" is `deepagents`' default at the same trigger. The two last rows ran only the six longer tasks.

| | Passed | Compactions | Cost, six longer tasks |
|---|---|---|---|
| Phases 1 to 3 as first built, keeps 25% | 8 of 8 | 74 | $0.49 |
| Old, keeps 10% | 8 of 8 | 59 | $0.45 |
| OpenCode 1.19.6, keeps 25% | 5 of 8 | not compared | $0.24 |
| Reasoning counted, keeps 25% | 4 of 6 | 92 | $0.68 |
| Reasoning counted, keeps 10%, reminder 5% before | 6 of 6 | 49 | $0.35 |

- Reasoning was not counted in what is kept. After a compaction the request had 32K tokens on average where the trace said 18K, and 42 of 74 were
  still at or above the trigger, so that the next compaction often followed three calls later. Now counted. The runs above estimated it from the length of
  the text, which was still too low; the number of the provider is used since, and has not been run.
- With a tight limit an agent can go round in circles: it checks its notes, is compacted, and checks again before it writes anything. One run did so for 53
  compactions, and OpenCode in two tasks. Whether "Check a statement about the code before you rely on it" in `resume.md` adds to this is not tested.
- The log was never searched, in 215 compactions.
- What the code does now has not been run as a whole: the last row kept 10%, with a reminder 5% before, the code has 12.5% for
  both at 30K, and the run estimated the reasoning.
- One run per task does not show small differences, and 30K says little about 400K. The old version could write its log here because the containers run as root.

**Claude, found while reviewing this run, 2026-12-26.** Claude signs its reasoning together with the conversation before it, and
[refuses a request](https://platform.claude.com/docs/en/build-with-claude/compaction-thinking-blocks#own-summary) where a summary has replaced that
conversation. `deepagents` removes such reasoning from the messages that are kept, but not where OpenRouter's package puts it. The `anthropic` set would
probably have failed at its first compaction. It is removed now, for Claude only.

**Claude after a compaction, 2026-12-26: works.** Commit `1deb3d4`, Claude Sonnet 5.6 through OpenRouter (`--profile anthropic`), `context.default.compact_at: 30000`,
otherwise the packaged bundle. The task was to review 14 source files one at a time, with the rule that every finding ends with the word BASALT. One run, 37 calls, 5 compactions, $2.05.

- Replies before the first compaction carried `reasoning_details`, so the test does test something.
- No request failed.
- Every reply kept from before a compaction was sent without its reasoning (12 replies that had some), and all later ones with it.
- The rule was still followed after the fifth compaction.
- The run ended at the bundle's limit of $2 with 5 of the 14 files done, so it says nothing about finishing a long task.

**Compaction at 90K against none and against the old strategy, 2026-12-26.** Terminal-Bench 2.0, DeepSeek V4.1 Flash (`deepseek-v4.1-flash-1214`), 3 runs per task and variant, $2.70 in all.

- **A**: commit `1deb3d4`, `context.default.compact_at: 90000`. That gives a reminder 18,750 tokens before and 18,750 tokens kept.
- **B**: the same with 400000. No run reached it, so this is the control without compaction.
- **C**: the old strategy, commit `20c4a27`, `deepagents`' default with its trigger set to 90K; it keeps 10%.
- For all: 200 steps, 60M tokens, $1 per run, the time limits of the tasks, up to six runs at once on eight cores, no sandbox besides the task's container. A and C alternated.
- Tasks: those where at least 2 of 3 runs of B had 5 or more requests above 90K. That was fixed before any run of A or C. Of the six longer tasks of the first
  run three qualified, of seven more (hard, one CPU, at least 30 minutes) one. The other nine never or hardly reach 90K with this model.

| Task | | Passed | Compactions | Calls | Cost | Fresh | Cached | Output | Minutes | How a failed run ended |
|---|---|---|---|---|---|---|---|---|---|---|
| make-mips-interpreter | A | 2 of 3 | 2, 1, 1 | 54, 30, 28 | $0.13 | 0.47M | 4.6M | 0.24M | 7, 8, 5 | image error (below), before it could clean up |
|  | B | 3 of 3 | 0, 0, 0 | 55, 50, 37 | $0.20 | 0.80M | 8.5M | 0.22M | 5, 8, 6 |  |
|  | C | 3 of 3 | 3, 2, 2 | 69, 41, 75 | $0.20 | 0.82M | 9.2M | 0.31M | 10, 6, 9 |  |
| path-tracing-reverse | A | 3 of 3 | 2, 2, 0 | 51, 34, 35 | $0.11 | 0.52M | 5.3M | 0.21M | 5, 5, 5 |  |
|  | B | 3 of 3 | 0, 0, 0 | 118, 23, 25 | $0.26 | 0.55M | 27.5M | 0.41M | 21, 4, 5 |  |
|  | C | 3 of 3 | 3, 3, 1 | 49, 51, 31 | $0.17 | 0.94M | 6.9M | 0.29M | 10, 11, 6 |  |
| regex-chess | A | 3 of 3 | 5, 2, 2 | 51, 37, 25 | $0.24 | 1.07M | 5.7M | 0.40M | 15, 20, 15 |  |
|  | B | 2 of 3 | 0, 0, 0 | 7, 26, 44 | $0.15 | 0.35M | 6.9M | 0.35M | 6, 13, 21 | announced its plan without a tool call |
|  | C | 2 of 3 | 5, 1, 0 | 52, 40, 2 | $0.17 | 0.66M | 6.1M | 0.30M | 12, 8, 2 | empty reply after two calls |
| schemelike-metacircular-eval | A | 2 of 3 | 3, 3, 3 | 127, 113, 140 | $0.38 | 0.83M | 19.7M | 0.52M | 40, 37, 26 | time limit, while changing a version that worked |
|  | B | 3 of 3 | 0, 0, 0 | 56, 46, 63 | $0.15 | 0.58M | 13.4M | 0.30M | 17, 9, 23 |  |
|  | C | 2 of 3 | 3, 1, 2 | 90, 57, 101 | $0.19 | 0.89M | 13.8M | 0.36M | 40, 5, 24 | time limit |
| **All** | A | 10 of 12 | 26 | 725 | $0.87 | 2.89M | 35.3M | 1.36M | 188 |  |
|  | B | 11 of 12 | 0 | 550 | $0.76 | 2.28M | 56.3M | 1.28M | 138 |  |
|  | C | 10 of 12 | 26 | 658 | $0.73 | 3.30M | 36.0M | 1.26M | 142 |  |

Minutes and calls are per run, the other numbers are sums. Calls include those that write a summary.

What the compactions of A did:

- 26 compactions, none failed, 11 s on average and 26 s at most. In the median 18 calls lay between two.
- Before 94K on average. After: 40K by our count, 44K by the provider's for the next call (1.0 to 1.4 times ours, 1.1 on average). In the first run it was 1.7 times.
  C went from 102K to 61K.
- The log was never searched.
- Little work was repeated: 8 times in 12 runs a file was read again within 8 calls after a compaction although it had not changed, 5 of them in one run. In C it was 8 as well.
- No run stopped early after the reminder. In five runs no compaction followed it: three had finished and passed, one hit the time limit, one the image error.

The two failed runs of A were not caused by compaction:

- `schemelike-metacircular-eval`: all 32 programs passed after 18 minutes, and the summaries say so correctly, with the path of a working copy. The agent then handled more and more unusual
  input, which made its program slower, and the time ran out during an edit. One of the final tests took too long. C ran out of time in the same task.
- `make-mips-interpreter`: the program worked in the agent's own run. The image error ended the run before it could clean up. Most likely the test then took the old
  `/tmp/frame.bmp` for a new one and stopped the program after a second, before the expected line.

What this does not show:

- **Which variant solves more.** 10, 11 and 10 of 12 is no difference. Both failures without any compaction, one in B and one in C, were replies without a tool call.
- **That compaction saves money.** A cost $0.87, B $0.76. Cached input is so cheap with this model that a long conversation costs little. One run of B alone cost $0.18. With another price list this can turn around.
- **Whether A makes a run longer.** In `schemelike-metacircular-eval` all three runs of A took more calls (113 to 140) than any of B (46 to 63) or C (57 to 101). The ranges do not
  overlap, but it is one task and three runs; in the other tasks they do. This is the first thing to look at with more runs.
- **400K**, the packaged setting: the largest request was 375K. Nor other models, or sessions with several user turns.

Changed after this run, not measured: the reminder, `summary.md` and `resume.md` now say to finish when the request is met. A run of `schemelike-metacircular-eval` went on improving
a solution that worked, and the texts pushed that way: "Do not wrap up early", and always asking for a next action. The policy in the system prompt is not a likely cause,
because B had it too. The extra time and cost of A come from this one task: without it A cost $0.49 and took 85 minutes, B $0.61 and 89.

Found on the way. The first and the last are fixed since; the other two are not specific to compaction and are fixed in PR 17.
With both PRs merged, the review task was repeated with Claude at 30K: 80 calls (the step limit), 13 compactions, no refused request, the rule still followed
after the twelfth, $1.75. A compaction of a step with very much reasoning has only been tested with scripted models:

- **Compactions that free almost nothing.** 5 of 26 left more than 50K, three of them more than 90K, and the next one followed after 2 to 18 calls. When the cut falls on a tool result,
  langchain moves it back to the call that belongs to it, whatever its size. In `regex-chess` that call had 60K tokens of reasoning and stayed through three
  compactions. C has the same fault. Fixed in `_determine_cutoff_index`: if what is kept is more than 1.5 times `keep_recent` after that step, the cut
  goes behind the results of that call instead. The latest call and its results always stay.
- **An image ends the run.** `read_file` on an image returns a block that OpenRouter's client refuses, and the turn fails. It ended 7 of the 9 runs of `make-mips-interpreter`, in all variants.
  Fixed: images and PDFs reach the model, and what it cannot read becomes a line of text.
- **Claude is not cached through OpenRouter.** All 37 calls report 0 cached tokens, so each paid for its whole input. Claude caches only on
  request. Fixed: in a short run the second call read 11,350 of 11,463 tokens from the cache.
- **`keep_recent: 1.0` passes the check and means one token**, although the message asks for a share below 1. Fixed: it is refused.

Known gaps: when the summary on the agent's own prompt fails, `deepagents` asks once more in a separate call, whose cost is in the trace but not in the
turn's budget. If the model call right after a compaction fails, the compaction is done again and its messages are in the log twice.

## Later

- [ ] [parked] Compact before the cache expires: when a tool runs longer than the provider keeps the cache, the whole conversation is paid in full
  afterwards, so summarizing just before can be cheaper. Needs the cache duration per model, next to `context` in `models.yaml`.

- [ ] [parked] Compact at the end of a step or a turn once 60% of the trigger is reached. Promising, but it needs a measure of what a "step" is.
- [ ] [parked] Write the summary in the background ahead of the trigger. Better results in one benchmark; worth it once compaction pauses are felt.
- [ ] [parked] Let the model compact on its own (`compact_conversation` exists in `deepagents`). Models differ widely in how well they use it.
