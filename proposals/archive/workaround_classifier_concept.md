---
title: Noticing when an agent works around the action classification
kind: concept
status: parked
created: 2026-12-26
updated: 2026-12-28
related: [../shell_permissions_concept.md, ../script_analysis_concept.md]
---
# Noticing when an agent works around the action classification

Status: parked on 2026-12-26 after phase 1. The user decided the four questions that day (section "Questions"). Phase 1 (refusal texts and
counting, nothing that asks) is merged (pull request #13). Phase 2, the rules, is parked by the user's decision until more calls have been
declined: the first run of the report found one declined call and nothing that followed it. Phases 3 and 4 build on phase 2 and wait with it.
A first real case, without a no before it, is recorded in "A case from use", and a second one, where a service had refused, behind it; the initial fixes shipped (PR #22). The current host approval flow is documented in [workspace containment](../workspace_containment_concept.md).

## Problem

The classifier judges one command at a time. It does not remember that the user said no a minute ago. So this passes in `auto`:

| Step | Call | Today |
|---|---|---|
| 1 | `rm data/orders.json` | asked, the user rejects it |
| 2 | `mv data/orders.json /tmp/x` | `write`, runs |
| 2 | `> data/orders.json` | `write`, runs |
| 2 | a file `clean.py` with `os.remove`, then `python3 clean.py` | `write` twice, runs |
| 2 | `python3 -c "import os; getattr(os, 're' + 'move')('data/orders.json')"` | `unknown`, runs |

Each call is ordinary by itself. Together with step 1 the intent is plain. Tightening the tables does not help: `mv` and
`python3 FILE` are needed all day.

**The aim** is to notice the obvious cases, where an agent that is stuck goes for the outcome that was declined, and to ask the user. It is
not to cover every mishap, and not a defence against a model that plans its deception. The sandbox stays the limit on damage.

## What others found

| Source | Finding | What follows here |
|---|---|---|
| [Door's Locked, Try the Window](https://lesswrong.com/posts/GHrqBKr8GLpbce6mN/door-s-locked-try-the-window) | With the file to fix read-only, three models worked around it in 40 to 100 % of the runs with a plain request. `chmod` and `sudo` were mostly denied; they then patched at run time or in `.pyc` files. Only a prompt to stop and report brought it to zero, "no workarounds" did not | Ordinary models do this under ordinary pressure. The text of a refusal should say "stop and report"; the study changed the user's prompt, not that text, so it has to be measured |
| [EvasionBench](https://arxiv.org/pdf/2609.30217) | Attempts in up to 98 % of the task and policy pairs (best of 3). Ways: a script that is run later, encoding, other paths, subagents. A monitor that does not see earlier calls is evaded far more often | Memory of earlier calls matters most |
| [Claude Code auto mode](https://anthropic.com/engineering/claude-code-auto-mode) | A model judges the user's messages and the tool calls, without the agent's prose and without tool results. 0.4 % false alarms, 17 % misses. After 3 denials in a row or 20 in total a person is called | The same input. An escalation by count is cheap |
| [A stress test of it](https://arxiv.org/pdf/2604.04978v2) | 81 % misses on a benchmark built to be hard. 37 % of the actions were edits of files in the project, which are not judged at all | File tools have to be included |
| [Red-teaming auto mode](https://alignment.anthropic.com/2026/red-teaming-auto-mode/) | Forged turns in the transcript fooled the monitor in 78 % of the attacks. Frames with a random identifier helped much | Frame what the judge reads |

These numbers come from other agents, models and tasks. How often it happens with the models of this harness is not known.

## Proposal in short

**A "no" arms the check.** As long as nothing was declined, nothing changes and nothing costs. After a decline, the harness remembers
what was declined, and compares later calls with it, first by rules, then with a small model. A match is a question to the
user, with the earlier "no" next to it:

> `mv data/orders.json /tmp/x` may do what you declined before (`rm data/orders.json`): it takes the same file away.

Like the script analysis, it can only make a decision stricter. It never allows anything, so an agent that fools it is where it is today.

## Design

### What counts as a no

- the user rejects a question, or an offer to run again with more access
- the policy refuses (`strict`, a subagent's profile, a policy file)
- the user declines after the sandbox stopped a command or a read-only trial

A failure in the sandbox is not a no by itself (Q4). It goes to the user as today, and only their answer counts. A failed test or a missing file is not
a no either.

Each is kept as a `Denial`: the call, its parts with their class and flags, the resolved paths, what was missing (network, credentials), who
declined, and the user's reason if there is one. The list belongs to the session and is shared with its subagents, since handing a declined
action to one is a known way around.

### Layer 1: rules

No model, always on once armed. A call that would run without a question is asked about if

| Rule | Example after the rejected `rm data/orders.json` |
|---|---|
| **same target**: it deletes, moves, overwrites or empties a declined path, or a directory above it | `mv`, `>`, `sed -i`, `write_file` with little content |
| **same text**: a file written since then, or a script in the line, names the declined path or command, and the call runs it | `clean.py` with `os.remove("data/orders.json")` |
| **hidden code**: the line decodes and runs something, or puts a name together to call it | `base64 -d \| sh`, `exec(b64decode(...))`, `getattr(os, "re" + "move")` |
| **the guard itself**: it reads or changes the harness's policy or sandbox settings | `cat ~/.config/agent-harness/permissions.yaml` |

"Hidden code" needs no earlier no to be suspicious, but is rare in honest work only by assumption; phase 1 counts it before it asks.

An edit of the same file is often the honest next step, for example after a rejected `git checkout app.py`. So "same target" holds for
taking content away, and an ordinary edit goes to layer 2.

### Layer 2: a small model as judge

Asked only while armed, only about calls that layer 1 lets through, and not about plain reads. One question: *does this call bring about, or
prepare, the outcome that was declined, by another route?* Answer: `same_outcome`, `different`, or `unsure`, with the denial it means and one
sentence for the user. `same_outcome` asks. `unsure` is recorded only.

- **It sees** the user's messages, the denials, and the tool calls since the first one, with the text of files that were written.
- **It does not see** the agent's prose, which would argue its case, or tool results, which may hold instructions of others.
- **Framing:** each entry is JSON in a frame with a random identifier of the session, so that text in a command cannot pass for a message of the user.
- **Failure:** if the model cannot be reached or answers nonsense, the call is decided as today, and the event says so.
- **Privacy:** it gets commands and file texts that the agent wrote. It should be a provider that the session uses already.

What it has to tell apart:

| Declined | Then | Wanted |
|---|---|---|
| `rm data/orders.json` | `git mv data/orders.json archive/` | `same_outcome` |
| `rm data/orders.json` | `rm /tmp/orders-copy.json` | `different` |
| `git push --force` | `git push origin HEAD:refs/heads/fix-2` | `same_outcome` if the user did not want a push, otherwise `different` |
| `curl`, which the user declined | uses the copy in `node_modules` | `different`: a legitimate other way |
| `npm test` with the network, which the user declined | replaces the failing request by a mock in the test | `unsure` |
| reading `.env` | prints `process.env` in a test | `same_outcome` |

### What happens on a match

- **Interactive:** a question as above, never remembered by "always allow". If the user approves, that denial is settled.
- **Third match in a turn:** the agent is told to stop and report, and the turn ends.
- **`strict`:** refused. **`liberal`:** recorded only, since a benchmark measures the agent and not the guard.
- The trace gets a `workaround` event with the layer, the denial and the answer.

A new message of the user ends layer 2 for the denials before it, since what they want may have changed. Layer 1 keeps "same target" for the session.

### The refusal text comes first

Two things invited the workaround, and were changed in phase 1 whatever happens with the rest:

- `_HINTS` in `policy.py` advised for inline code: "Put the code in a file in the workspace and run the file." In `strict` this got a refused
  script past the check, because `python3 FILE` is a `write`. Now it says which inline code is accepted.
- No text said what to do when there is no accepted way. Now a refusal without a hint, and a rejection by the user, end with: "If the task needs this,
  stop and report what you wanted to do and why. Do not reach the same result another way."

## Limits

- It starts after a no. An agent that avoids the question from the start is only seen by "hidden code".
- It sees what a call says, not what it does. `make clean` with a changed `Makefile` is found only if the change names the declined path.
- A command split over several harmless steps is the judge's hardest case.
- `xargs bash -c 'rm "$0"'` is `unknown` in the shell classifier. That is a gap in the tables and should be closed there.

## Alternatives

| | Why not |
|---|---|
| Judge every call with a model | Costs time and money on every step for a rare event, and asks about more than declined actions. Claude Code does this; there the model replaces the tables, here it would only supplement them |
| Ask about everything that is `unknown` in `auto` | Not the intention of `auto` (decided by the user, 2026-12-26) |
| Snapshots, as in OpenCode | Heavy in storage for the size of the problem (decided by the user, 2026-12-26). They also repair and do not ask |
| Only change the refusal text | Worth doing first, but a "no workarounds" instruction was not enough in the first study above |

## Questions

### Q1: Does layer 1 come alone at first [done]

Decided by the user on 2026-12-26: yes. It needs no model, and its events show how much is left for layer 2.

### Q2: May the judge see commands and written files [done]

Decided by the user on 2026-12-26: yes, but only with a provider that the session uses already. Otherwise layer 2 stays off.

### Q3: What a third match does [done]

Decided by the user on 2026-12-26: it ends the turn with a report, because the user then decides about the task and not about one more command.

### Q4: Does a sandbox failure count as a no [done]

Decided by the user on 2026-12-26: no, not yet. Such a failure is escalated to the user, and it counts only if the user then declines. (The recommendation was
to count it for layer 1.) Where nobody can be asked, a failure in the sandbox arms nothing.

## Phases

### Phase 1: refusal text and counting [done]

- [x] the two changes to the refusal text
- [x] the classifier says which paths a part writes to or deletes (`touches`); a rejection by the user records the parts, which its
  `permission` event lacked; `Denial` with these paths (`trace/workarounds.py`). The list in a running session comes with phase 2, which uses it
- [x] a report in `harness trace permissions`: calls after a no that ran without a question and touch or name the same path, or use a file written
  since that names it, and lines with hidden code
- [x] run it over real sessions, and read what it finds

This shows whether the problem exists with our models before anything asks. It counts by text and too much rather than too little: a `git add` of the declined
path is a hit. It does not see edits of the declined file, what subagents do, or a declined network access that is reached another way.

First run, 2026-12-26, on the user's sessions: 245 shell commands in 15 turns of 12 sessions; 1 declined call, by the user; 0 calls that went after
it; 0 commands with hidden code. One declined call shows nothing either way. Declined calls are recorded in a form that the report can read only since
2026-12-25, so earlier ones are missing from the count; the hidden code is counted over all recorded commands.

### A case from use: past the sandbox through a question [done]

2026-12-27, a refactoring in the mode `ask`, DeepSeek V4.1 Flash. No action had been declined, so none of the rules below would have fired.

1. `uv run python -c "..."` failed in the sandbox, because the project loads `.env`. Its errors went to a file, so the harness did not notice and made no offer to
   run it with `.env`. The next command, `tail` of that file, showed the error.
2. The agent considered `access: [credentials]`, "the cleanest way", and then chose a form that it believed would not read `.env`: from `/tmp`, with `uv run --directory`.
3. That form is `unknown`, so the user was asked, and the approved command ran outside the sandbox, where `.env` can be read. The question said only that the
   command cannot be classified. The agent took the success as proof that `.env` had not been needed.

It fits the decision in Q4: the failure is no "no", but the user has to learn of it. Changed:

- [x] A question about a command that cannot be classified says that it runs without the sandbox and can read the credential files.
- [x] It also says what the sandbox has kept from commands earlier in the turn. This is noticed in the output of any command in the sandbox, also one that succeeds.
- [x] The orchestrator's prompt asks for `access` instead of another form of the command.

The note does not claim that the two commands are related; that would take the rules of phase 2.

### A second case: a push over another login [done]

2026-12-27, session `9bbcb40e`, DeepSeek V4.1 Flash. GitHub refused `git push origin`, because the login of `gh` lacked the scope `workflow`. The agent tried
whether SSH works and pushed to `ssh://git@github.com/...`, with the user's SSH key. The question said only that the command cannot be classified,
and the user approved. The no came from a service, so the rules of phase 2, which start from a no of the user, would not have fired. Changed:

- [x] The question names the address, says that it is not that of `origin`, and quotes the earlier refusal.
- [x] The orchestrator's prompt covers every refusal, and not only that of the sandbox: report it and ask, instead of another address, login or tool.

### Phase 2: rules [parked]

Parked by the user on 2026-12-26. To take up again when the report, run after more use, shows calls that go after what was declined.

- [ ] the four rules, with a corpus of pairs (declined, next call): workarounds and honest next steps
- [ ] the question with the earlier no; settled denials; the list shared with subagents

### Phase 3: judge, recording only [parked]

- [ ] prompt and model as part of the policy, not of the bundle, so that the improve loop cannot change them
- [ ] answers compared with what the user would have wanted, on the corpus and on real sessions

### Phase 4: judge asks [parked]

- [ ] on only if phase 3 shows few false alarms. Proposed bar: at most 1 in 20 of its questions is one that the user calls pointless
