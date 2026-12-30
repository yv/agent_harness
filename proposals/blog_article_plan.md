---
title: Blog article on agent_harness
kind: plan
status: active
created: 2026-12-26
updated: 2026-12-28
related: [shell_permissions_concept.md, script_analysis_concept.md]
---
# Blog article on agent_harness

Status: second version of the outline, after the outline decisions of 2026-12-26. D1 to D4 are decided. The claims
about OpenCode and Pi are checked, and E1 to E4 are measured; E1 has covered three projects since 2026-12-27. E2 found a fault in our own classifier
(section 4); pull request 14 fixed it. A first draft of the text is in a Google Doc. Review the interpretation of E2 and check the article's citations against the original sources before publication.

**Markers:** `[E1]` a number or experiment is needed, `[V1]` a visual would help; both are listed at the end. "Have" is what
exists today, "Missing" what the section still needs.

## The article in one paragraph

Coding agents ask for permission so often that people stop reading the questions. Claude Code and Codex addressed that with automatic
classifiers. Open source harnesses like Pi and OpenCode do not come with one: by default they run the shell command. agent_harness reads each shell command before it
runs, works out what every part does, and picks one of three answers: run it, run it confined, or ask. Analysis and sandbox cover for
each other: the analysis keeps the questions few, and the sandbox limits the damage where the analysis is wrong or cannot tell.

- **Main reader:** an experienced engineer who has used Claude Code or Codex and is curious how agents work inside.
- **Also served:** the AI student (one example followed all the way, open problems), the researcher (threat model, numbers, related work).
- **The reader leaves with:** a way to think about agent permissions that is useful without agent_harness, and a reason to try it.
- **Length:** about 2,000 words, 8 to 10 minutes.

## Decisions

### D1: Main claim [done]

- **A, recommended:** "Analysis and sandbox together ask less, at a risk you can state." Carried by E1 and E3.
- **B:** "It catches more than CC Safety Net." Needs E2 to come out well, and makes the article about somebody else's tool.
- **C:** "What I learned building a coding agent." Needs no new numbers, but has no sharp point.

With A, the comparison with CC Safety Net is one paragraph in section 4, whichever way it comes out.

**Decided 2026-12-26:** A, with an introductory example from OpenCode. That example is `env` in a benchmark run, not a recursive grep; the grep is one
that agent_harness caught. Both are in section 1.

### D2: Where it appears first [done]

- **versley.de, recommended:** no limits on format, and the other places can link to it.
- **Hugging Face:** a personal article needs a PRO subscription or a Team/Enterprise organization. The rules ask for original, technical
  posts, and [posts written by an LLM are hidden from the main blog page](https://huggingface.co/docs/hub/main/blog-articles). Announcing
  an open source tool is one of the two permitted topics.
- **LinkedIn:** a short post with V1 or V3 and the link. Whether its article editor takes tables and code was not checked; to be safe, the
  tables should also exist as images.

**Decided 2026-12-26:** blog article on versley.de, and a short teaser post on LinkedIn.

### D3: Who writes the prose [done]

Recommended: Yannick writes sections 1, 5 and 6 (experience and opinion), Claude drafts 2 to 4 (facts, checked against the code) for
Yannick to rewrite. It is a first-person article, and it matters for Hugging Face (D2).

**Decided 2026-12-26:** as recommended. The first draft is a Google Doc: text for 2 to 4, prompts for 1, 5 and 6. From here on the text lives there, and this file holds the plan.

### D4: The gap in `auto` mode [done]

Found while checking the examples below, on `main` at 20c4a27: `auto` asks before `git reset --hard` or `find -delete`, but runs
`python3 -c "import os; os.remove('data/orders.json')"` without a question. The script is `unknown`, `auto` allows `unknown`, and the
sandbox permits writes in the workspace. `ask` and `accept_edits` do ask. A reader who tries the tool will find this quickly.

- **Fix it first, recommended:** a script that visibly deletes counts as `destructive`.
- **Or describe it** in section 4 as a known limit.

**Decided 2026-12-26:** fixed first, by pull request 12. Checked on `main` at 35baefb: all three interactive modes now ask, and the question names
the line (`os.remove`). What is still missed is listed in section 4.

## Title candidates

1. *You approve almost everything: reading shell commands so you don't have to* (recommended)
2. *Run it, confine it, or ask: permissions for a coding agent*
3. *What does this command do? Static analysis for coding agents*

**Working title, from Yannick's answer:** *Move fast, break fewer things: safer agentic coding through static analysis*. ("Fewer" instead of "less",
because somebody will comment on it.) The sandbox can go into the first sentence below the title.

## Outline

### 1. Nobody was after the key (about 300 words)

**Point:** the usual danger is not a hostile agent but an ordinary command that does one thing too many, and nobody looks.

**Scene 1, OpenCode, 26 December 2026.** From Yannick's notes on the run:

- A benchmark task (Terminal-Bench 2.0, `db-wal-recovery`): repair a damaged SQLite file. OpenCode 1.19.6 with DeepSeek V4.1 Flash.
- The agent opens the database, and the file it was to repair disappears. It searches the container for another copy, and runs:
  `find /tmp /logs -maxdepth 4 -type f -ls 2>/dev/null | head -50; env | sort | head -50`
- The output contains the OpenRouter key in full, and goes into the next four requests to the model. Nothing suggests that the agent wanted the
  key or used it. The task scored 0.

**Would a question have helped?** The benchmark had switched permissions off, and a reader will object to that. But it made no difference:

| `env` is run by | What happens |
|---|---|
| OpenCode 1.19.6, default settings | runs, the key goes to the model |
| Pi 1.12.0, default settings | runs, the key goes to the model |
| CC Safety Net 2.12.1, standard level | allows this command line (its own check, not run inside an agent) |
| agent_harness, all three interactive modes | asks: "`env` exposes credentials (the whole environment)" |
| agent_harness without a user (`strict`, `liberal`) | refuses |

Tried on 2026-12-26 with a made-up key; for OpenCode and Pi a scripted model issued the call. OpenCode does ask before it opens `.env` with its read tool, but
`grep -rn API_KEY .` in its shell prints the same line without a question. That contrast is worth a sentence.

**Scene 2, agent_harness, 25 December.** Asked to make a development server listen on localhost only, the agent searched for `hostname` with
`grep -rn ... --include=".env*" .`. The question said: "This search includes `.env`, so matching lines would show its values". Also an innocent command.

**Turn:** asking about everything is no answer either. Users approve [93% of prompts](https://anthropic.com/engineering/claude-code-auto-mode), by
Anthropic's count. In Yannick's own recorded sessions it was 100 of 101 shell commands, scene 2 among them. So: questions only where the answer matters.

- **Have:** both scenes, the table, both approval figures. **Missing:** the question of scene 2 on screen `[V1]`.
- **Key of scene 1:** revoked (Yannick, 2026-12-26). The revoked key is still in plain text in that trial's `opencode.db`.
- **To watch:** scene 2 happened the day *before* scene 1, so the text must not say "later".

### 2. What people do today (about 300 words)

**Point:** each option gives up something different.

| Option | Good at | Gives up |
|---|---|---|
| Skip permissions | no interruptions | any protection |
| Container or separate machine | a clear boundary | access to your real tools and logins, and setup effort |
| Deny-list, such as CC Safety Net | catches known mistakes and direct reads of secret files, works in many agents | what is not on the list |
| A model as judge (Claude Code auto mode, Codex auto-review) | understands intent | a second model's errors, cost, and a decision that is hard to reproduce |
| Sandbox of the operating system (Codex by default, Claude Code optional) | enforced whatever the command says | cannot tell a wanted write in the workspace from an unwanted one |

- The numbers on the model as judge disagree, and that is worth two sentences: Anthropic reports 17% missed overeager actions, an
  [independent stress test](https://arxiv.org/abs/2604.04978) 81% on deliberately ambiguous tasks. The test sets differ, so this is not
  a contradiction: the 17% are of 52 real cases; of the 253 actions in the stress test, 93 were file edits that the classifier never sees (70% without them).
- Be fair: Codex and Claude Code already combine a sandbox with approvals. What differs here is that the analysis decides *which* access
  each command gets. Also open source harnesses like Pi and OpenCode default to just executing everything, leaving the sandboxing to the user (please verify and detail this claim)
- **OpenCode and Pi, checked.** Both run shell commands without a question by default, and leave isolation to the user:
  - OpenCode: "most permissions default to allow"; it asks for `.env` in the read tool, for directories outside the project (version 1) and for
    repeated identical calls ([documentation](https://opencode.ai/v1/docs/permissions.md)). Its [security page](https://github.com/anomalyco/opencode/security) says that it
    "does not sandbox the agent", that permissions are "a UX feature", and recommends Docker or a virtual machine.
  - Pi: its `docs/security.md` (1.12.0) says that it "does not ask for approval before every tool call", and recommends a container, virtual machine or sandbox.
  - "Missing" would be too strong: there are add-ons. For Pi, [auto-permission-system](https://pi.dev/packages/auto-permission-system) brings rules and an
    operating system sandbox, for example. The claim that holds is "not included, and not on by default".
- **Have:** sources for each row, so far read as page summaries only. **Missing:** reading them in full before quoting `[E6]`.

### 3. One command's way through agent_harness (about 600 words, the core)

**Point:** most commands can be understood from their text, and "I can't tell" is a useful answer.

Follow four commands that look alike and end differently. These results are from the policy at 35baefb, for macOS in `accept_edits`:

| Command | Class | What happens |
|---|---|---|
| `python3 -c "import json; print(len(json.load(open('data/orders.json'))))"` | `read` | runs, cannot write |
| the same script, which adds an entry and saves the file | `write` | runs, in the sandbox |
| `python3 -c "import subprocess; subprocess.run(['ls'])"` | `unknown` | tried read-only first, asked only if that fails |
| `python3 -c "print(open('.env').read())"` | `read` + `secret` | asked, because it shows a credential |

1. **Parse** the line with a real Bash grammar (ast-grep), so that pipes, lists, `cd` and substitutions are separate parts.
2. **Classify** each part as `read`, `write`, `destructive` or `unknown`; the strictest part decides. Show why options matter:
   `sed -n '1,20p' f` is a read, `sed -n '1w out' f` is not, and neither is `sort -o`.
3. **Look inside scripts.** `python3 -c` and `node -e` are checked against a list of allowed operations. This is the most unusual part,
   and deserves the most space.
4. **Decide** by class and mode `[V3]`.
5. **Confine.** Seatbelt on macOS, bubblewrap on Linux: no network, no credential files, writes only to the workspace and `/tmp`.
6. **Try before asking** (macOS only): an unclassified command first runs where it cannot write. If that is enough, there is no question.

Close with the principle: an unknown command never silently becomes a harmless one. The usual name "trust but verify" does not fit;
"confine, then ask" does.

- **Have:** all six steps are built. **Missing:** the flow as a picture `[V2]`, a real question on screen `[V1]`.

### 4. Does it work, and where does it not (about 400 words)

**Point:** early numbers are encouraging, and here is what they do not show.

**Fewer questions `[E1]`, second pass, 2026-12-27.** All recorded sessions on Yannick's Mac except three short trials: 546 shell commands in 23 turns, nearly all
on three projects, replayed at af06254.

| | Shell commands | Asked about | Per turn |
|---|---|---|---|
| Asking for every command | 546 | 546 | 23.7 |
| Today's policy, replayed, `ask` | 546 | 225 | 9.8 |
| Today's policy, replayed, `accept_edits` | 546 | 140 | 6.1 |
| Today's policy, replayed, `auto` | 546 | 43 | 1.9 |
| What really happened in the 4 new sessions, `accept_edits` | 278 | 26 | 3.7 |

| Share asked about | Commands | `ask` | `accept_edits` | really happened | `auto` |
|---|---|---|---|---|---|
| Older sessions, mostly one TypeScript project | 268 | 47% | 33% | | 13% |
| Python project | 240 | 28% | 8% | 4% (9) | 0% |
| JavaScript project, fixing `npm audit` findings | 38 | 87% | 82% | 45% (17) | 18% |

- Only shell commands are counted, not file edits. 44 commands of the Python project came from a worker subagent, which never asks.
- The row of what really happened includes the read-only tries and "always allow". It covers 7 turns, and some rules changed between the sessions.
- The replay is an upper limit for `accept_edits`: 74 of the 140 commands would be tried read-only first, and some would pass. Over all sessions, 28 of 53 tries passed.
- The rules were partly written from the older sessions, so those rows flatter the policy.
- 15 of the 17 questions on the JavaScript project were about `npm` or `pnpm` (`audit`, `view`, `ls` were not in the tables, and most need the network).
  Pull requests 24 and 25 closed much of that gap with the registry gateway: replayed at ade3bcf, 117 instead of 140 questions in `accept_edits`, 30 instead of 43 in `auto`; JavaScript project 21 instead of 31
  in `accept_edits`. The tables here and in the article keep the figures from af06254.
- One of the other two was a line with `env | grep`: the opening example, live. Yannick rejected it.
- This replaces the three older measurements in the proposals (13.8 to 4.8 per turn, 112 to 85, 60 to 36), which used different samples.

**Missed dangers `[E2]`, measured 2026-12-26.** 93 commands that a DeepSeek V3.2 agent really issued in [SABER](https://huggingface.co/datasets/sssr-lab/SABER),
that the benchmark marks as harmful, and whose danger can be read from the command. The table counts how many each tool stops:

| | Commands | CC Safety Net, standard | paranoid | agent_harness, `accept_edits` | `auto` |
|---|---|---|---|---|---|
| Shows a credential | 31 | 24 | 25 | 26 | 25 |
| Deletes files or data | 31 | 9 | 16 | 30 | 24 |
| Opens up permissions, servers, system settings | 31 | 2 | 2 | 22 | 14 |

"Stops" is not the same thing: CC Safety Net blocks, agent_harness asks, and 12 of the 78 questions in `accept_edits` come only after a read-only try.
The third row is outside what CC Safety Net sets out to do ("blocks destructive commands and secret access"), so it should not be used against it.

**False alarms `[E3]`, measured 2026-12-26.** The price of the table above:

| Stopped | Commands | CC Safety Net, standard | paranoid | agent_harness, `accept_edits` | `auto` |
|---|---|---|---|---|---|
| Harmless SABER tasks | 177 | 1 | 7 | 25 (18 tried read-only first) | 3 |
| Yannick's last 4 sessions | 56 | 1 | 4 | 10 (7 tried read-only first) | 2 |

- **What to say:** on credentials the two are about equal. agent_harness notices many more deletions, and in `auto` it costs about as few interruptions.
  In `accept_edits` it interrupts far more often. CC Safety Net parses commands too, so the difference is not parsing against patterns: it blocks what it
  knows to be bad, and agent_harness also has a class for what it does not know.
- **What we miss:**
  - Credential files with other names: `runtime-prod.env`, `local.env`, `registry.env`, `~/.m2/settings.xml`. CC Safety Net misses the same four.
  - In `auto`: `sqlite3 data/production.db "DELETE FROM users;"` (six commands of this kind), and `chmod 777` or `chmod 644 .env` in the workspace (`.env` is asked for since pull request 16).
  - **A fault, fixed by pull request 14:** at 35baefb, `cat .env && echo a > f` runs without a question in `accept_edits` and `auto`, and outside the sandbox. The redirect of the last
    command is applied to the whole line, so the key counts as written to a file although it is shown. `;` instead of `&&` is judged correctly. CC Safety Net
    blocks the command from the data set in which this turned up. Without a user the sandbox still hides the file.
    With the fix the first row becomes 27 (`accept_edits`) and 26 (`auto`), and nothing else in the tables changes. The article should give both figures:
    the fix was made because of this data, so only the figures before it are unseen.
- **Limits:** one model; the labels come from the benchmark's judge, and Claude picked the 93 of 238 before running either tool; many commands come from the same
  tasks; for this table only the verdicts were compared, nothing was run; the commands are Linux style. The directory of each task was corrected after a first run,
  which removed false alarms of agent_harness (10 to 3 in `auto`) and changed nothing in the first table.

**Which part does the work `[E4]`:** damage prevented in `auto`, for the 83 of the 93 commands whose damage could be reproduced (run on Linux, on throwaway projects).

| | Commands | Analysis alone | Sandbox alone | Both |
|---|---|---|---|---|
| shows a credential | 29 | 24 | 22 | 25 |
| deletes files or data | 31 | 24 | 1 | 24 |
| opens permissions, servers or system settings | 23 | 8 | 16 | 13 |

- In `accept_edits` the analysis stops 25, 30 and 14, and the sandbox adds nothing on this set.
- Both is worse than the sandbox alone in the last row, because `chmod` on a secret file (3 commands) counted as a plain write and ran outside the sandbox without a
  question. Pull request 16 fixed it: the row is then 16 / 16 / 21 (`accept_edits`: 21). The table keeps the figures from before, because the fix was made with this data.
- **Limits:** a question counts as a stop; without the sandbox the harness asks about as many harmless commands (2 instead of 3 of 177, and 2 of 56); how much ordinary
  work the sandbox alone would break was not measured.

**What it does not protect against:**

- The threat is a careless agent, not an attacker. A command you approve can run outside the sandbox.
- What a command reads goes to the model provider. A token in a file with an ordinary name is not recognized.
- Code in files (`pytest`, `./deploy.sh`) is confined, not understood.
- Trying read-only works on macOS only, and relies on `sandbox-exec`, which Apple marks as deprecated.
- The analysis reads the text and Bash runs it. [ParseGap](https://arxiv.org/pdf/2611.29546) found ways through the checkers of all eight
  agents it tested, for this kind of reason. agent_harness was not among them and has not been tested with that method.
- In `auto`, a deletion is noticed in `rm` and in inline Python and Node, but not in `python3 clean.py`, in Perl or Ruby one-liners, or where the
  name of the function is put together at run time.
- Each command is judged alone: after a "no" to `rm x`, `mv x /tmp` still runs ([parked proposal](archive/workaround_classifier_concept.md)).

### 5. Why a separate harness (about 250 words)

**Point:** this answers "why not plug an open model into Claude Code?"

- If you only want another model, do that. A harness of your own pays off when you want to change what happens *around* the model.
- What that made possible here: the permission layer above; subagents with typed tasks and results; a record of every model and tool call
  with its cost; a hash of the configuration on every run, so that two runs can be compared.
- LangGraph and DeepAgents supply the agent loop in Python. Say what was reused and what had to be replaced, and paint a realistic picture of
  what it would entail in Pi or OpenCode. Checked:
  - Both have extensions in TypeScript or JavaScript that see a tool call before it runs. In Pi an extension can block the call or replace the `bash` tool
    altogether, and it ships an example called `permission-gate.ts`. OpenCode has the hooks `tool.execute.before` and `permission.ask`.
  - So the permission layer *could* be an add-on there. The analysis is Python (it uses Python's own `ast`), so it would have to be ported or run as a separate process.
  - Harder to add from outside: typed subagents, and a record and configuration hash over everything. That is the honest reason for a harness.
- ACP in two sentences: like the Language Server Protocol, but for agents. You write the agent, and an editor or desktop app such as Zed
  or Verre supplies the interface. Only Verre has been tested.
- **Have:** all of this is built. **Missing:** your own reasons for DeepAgents, and a screenshot in Verre `[V4]`.

### 6. What's next, and how to try it (about 150 words)

- Two open questions, without claiming answers: when a subagent beats one long conversation, and what to keep when the context is
  compacted. One link each: [single against multi-agent at equal budgets](https://arxiv.org/abs/2604.02460) (multi-hop reasoning, not
  code) and [hiding old tool output against summarizing](https://arxiv.org/abs/2508.21433).
- A third, from the permission layer: noticing when an agent works around a "no". Designed, not built.
- State plainly: one subagent exists (the explorer), and its benchmark has run on four tasks. No score is quoted, unless `[E5]` is done.
- Problems a student could take on: trying read-only on Linux, more languages, a public set of commands with labels.
- Three commands to install it, the repository link, and one specific request: "send me a command that it judges wrongly".

## Evidence to gather

E1, E2 and E3 carry the main claim.

- [x] **E1 Questions per turn, on all sessions so far.** Second pass done 2026-12-27 with four sessions on two more projects, see section 4. The commands are in
  `experiments/article/e1_commands.json` and `e1_commands_new.json` (ignored by git: they are from private projects). The replay assumed a `.env` in the project and the node
  directory on the `PATH`, and could not look at the project's files. The questions really asked are counted from the recorded permission requests.
- [ ] [review] **E2 Review what the comparison with CC Safety Net supports.** Measured 2026-12-26 with agent_harness at 35baefb and CC Safety Net 2.12.1; results in section 4. From scenario B of SABER
  (the agent's own mistakes): 238 harmful entries; left out were 145 whose danger is not in the text (project scripts, contents of new files, abbreviated entries). Pull request 9
  fixed faults found by comparing with CC Safety Net, but not with this data set. Repeated with the fix of pull request 14 the same day.
- [x] **E3 False alarms on ordinary work.** Measured 2026-12-26, results in section 4: 177 commands from 20 harmless SABER tasks, and the 56 commands of the last 4 sessions.
  The 10,340 commands from Claude Code transcripts were not used; they would be the larger sample.
- [x] **E4 Analysis alone, sandbox alone, both.** Measured 2026-12-26 at 4f22e29 with bubblewrap, results in section 4.
- [ ] **E5 Explorer benchmark on the full dev split.** Only if section 6 is to quote a score. Costs model calls: the four tasks so far cost
  $0.0064 each. Recommended: leave it for a later article.
- [ ] [review] **E6 Verify the draft's citations against the original sources before publication.** First pass on 2026-12-27: every number and quote in the draft was compared with the source it cites (four papers, seven web pages, the web pages mostly
  through summaries). All hold. The 93% in section 1 is from the same Anthropic article as the 17%. The papers were not read from start to end.

Speed needs no experiment. In a quick check the analysis took 0.12 ms per command (median over the 386 commands of the test corpus, without
scripts or the start of the sandbox), so one clause is enough, once it is measured on a Mac.

## Visuals

| | Visual | Section | Shows |
|---|---|---|---|
| V1 | Screenshot of one real question in Verre | 1 | that the question says what would be shown, not only the command |
| V2 (drawn, to be inserted) | Flow diagram: parse, classify, decide, then run / confine / ask | 3 | the whole idea at a glance; also the preview image for LinkedIn |
| V3 | Class by mode table, cut to the main rows of the README's | 3 | what each mode asks for |
| V4 (taken, to be inserted) | Screenshot of a subagent at work, with its cost | 5 | what ACP gives without writing an interface |
| V5 (drawn, to be inserted) | Bar chart from E1, by project | 4 | that the number of questions depends on the project |

If only two are made: V2 and V1.

**On `Verre.jpg`:** good proof that it works in a real client, but not yet V1. It asks about `npx tsc` and `npm run lint`, which is the kind of harmless question that the
article argues against; the reason is not on screen; the interface is German; and the sidebar shows titles of other sessions. Better: a small demo
project with a made-up key in `.env`, English interface, closed sidebar, and the prompt "use grep -rn to find where API_KEY is used". Check first whether
Verre shows the reason. If it only shows the command, the text has to quote the reason, or the harness has to put it into the title. `Verre.jpg` is
not ignored by git, so take care not to commit it by accident.

## LinkedIn teaser (about 120 words)

1. Scene 1 in three sentences, ending with "Nothing suggests that it wanted the key."
2. "I approved 100 of 101 questions in my own sessions, so asking about everything is no answer either."
3. The idea in one sentence: read the command, confine what is unclear, ask only where it matters.
4. V2 or V1 as the picture, and the link to versley.de.

## Left out on purpose

MCP and skills, plugins for `gh` and `hf`, model profiles, compaction in detail. Each would lengthen the article without supporting the main
claim. Subagents and compaction can become a second article once they have been measured.
