---
title: Compaction strategy
kind: concept
status: active
created: 2026-12-26
updated: 2026-12-26
related: [implementation_stages.md, skills_mcp_concept.md]
---
# Compaction strategy

Status: phases 1 to 3 (settings and trigger, `summarize` for the orchestrator, `report` for the explorer) are built and wait for review;
a first run on eight Terminal-Bench tasks with a real model found that reasoning was not counted, which is fixed (phase 5).
`summarize` for subagents and the rest of the evaluation are open. Asked for on 2026-12-26: a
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

## Phase 1: settings and trigger [review]

- [x] `context` in `models.yaml` and `compaction` in `harness.yaml` and `subagent.yaml`, with the checks on load
- [x] trigger from these settings; the ACP usage display takes `window` from there too
- [x] turn budget as decided in Q1
- [x] plain-text log

## Phase 2: `summarize` for the orchestrator [review]

- [x] policy, reminder, summary and resume texts
- [x] user turns, todo list, changed files, skills and reports in the message after compaction
- [x] a `compaction` event in the trace: size before and after, time, cost, path of the log; `harness trace show` lists it
- [x] a line in the ACP client when a compaction happens

## Phase 3: `report` for the explorer [review]

- [x] reminder by steps and by tokens, forced report at `compact_at`
- [ ] [todo] compare on the `loc` suite with and without the reminder: score, and how many runs end `partial`

## Phase 4: `summarize` for subagents [todo]

- [ ] `search_history`, offered after the first compaction; built with the first subagent that needs it

## Phase 5: does it hold? [doing]

The benchmarks we have will rarely reach a compaction, so the trigger is set very low for these runs (30K to 50K).

- [ ] rules given in the first turn ("do not touch the tests", "ask before adding a dependency") are still followed at the end
- [ ] facts that are only in the log are found: how often is it searched, how often should it have been
- [ ] tasks solved, tokens and cost against no compaction
- [ ] the reminder does not make a model stop early; Opus 5.5 mostly wrapped up after a context warning in one study

**First run, 2026-12-26.** Eight Terminal-Bench 2.0 tasks, DeepSeek V4.1 Flash, one run per task, compaction at 30K tokens for everyone.
"Old" is `deepagents`' default at the same trigger. The two last rows ran only the six longer tasks.

| | Passed | Compactions | Cost, six longer tasks |
|---|---|---|---|
| Phases 1 to 3 as first built, keeps 25% | 8 of 8 | 74 | $0.49 |
| Old, keeps 10% | 8 of 8 | at least 44 | $0.45 |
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
probably have failed at its first compaction. It is removed now, for Claude only; tested with a scripted model, not with Claude.

Known gaps: when the summary on the agent's own prompt fails, `deepagents` asks once more in a separate call, whose cost is in the trace but not in the
turn's budget. If the model call right after a compaction fails, the compaction is done again and its messages are in the log twice.

## Later

- [ ] [parked] Compact before the cache expires: when a tool runs longer than the provider keeps the cache, the whole conversation is paid in full
  afterwards, so summarizing just before can be cheaper. Needs the cache duration per model, next to `context` in `models.yaml`.

- [ ] [parked] Compact at the end of a step or a turn once 60% of the trigger is reached. Promising, but it needs a measure of what a "step" is.
- [ ] [parked] Write the summary in the background ahead of the trigger. Better results in one benchmark; worth it once compaction pauses are felt.
- [ ] [parked] Let the model compact on its own (`compact_conversation` exists in `deepagents`). Models differ widely in how well they use it.
