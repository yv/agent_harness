---
title: Data classes, what may be seen and where it may go
kind: concept
status: active
created: 2026-12-27
updated: 2026-12-28
related: [zones_concept.md, aws_iac_concept.md, content_filters_concept.md, shell_permissions_concept.md, local_sandbox_allowlist_concept.md]
---
# Data classes: what may be seen and where it may go

Status: written on 2026-12-27; Phase 0 (`agent_configuration`, PR #31) is complete. **Deprecated dependency (2026-12-28):** `zones.yaml` was dropped in favor of `scope.yaml` (PR #41); any future data-class declarations must target `scope.yaml` rather than a separate `zones.yaml` file, and local host-file read restrictions are handled first by [local_sandbox_allowlist_concept.md](local_sandbox_allowlist_concept.md). Phases 1–3 wait until the core scope, container, and narrow-sandbox layers are complete.

## Problem

A zone says what a **place** is worth: may something there be changed, may it be lost. That is not enough once data moves. Two examples:

- **Transactions of a shop.** The agent may see summaries only. The data may be copied to HDFS for an analysis, and the copy may be deleted again. The original may not.
- **Personal data on the PC.** It is as worth keeping as the first, or more. But it must not be copied to that same HDFS directory.

No status of the HDFS directory gives both answers: the same place is fine for one kind of data and forbidden for the other. What differs is the **data**.

## Proposal in short

1. **Two independent descriptions.** A zone describes a place, a data class describes data. Neither repeats what the other says.
2. **A data class says three things:** what the agent may see (`open`, `summary`, `closed`), where the data lives (primary), and where copies and extracts may go (secondary).
3. **The class goes along with a copy, the status does not.** A copy in a scratch directory can be deleted freely, because the directory is `ephemeral`. It is still summary only, because the data is the same.
4. **The harness does not follow the data, it knows the places.** Every place that may hold a class is on its list, so the place tells the class.
5. **Programs are held by where they can write.** What a script does with the data cannot be read from the command line. So a command that can read a class can write only to that class's places.

| | Zone | Data class |
|---|---|---|
| Describes | a place | data, wherever it is |
| Question | may this be changed, may it be lost? | who may see it, where may it go? |
| Values | `closed`, `readonly`, `careful`, `durable`, `ephemeral` | `read`, `primary`, `copies`, `extracts` |
| Decides about | writes and deletes | reads and copies |

`careful` is the status proposed in `aws_iac_concept.md`: durable, with a warning before something may be lost.

## Declaring it

In the same file, `zones.yaml`, with the same scopes:

```yaml
zones:
  - scope: [account=222222222222, table=transactions]
    status: careful
  - scope: [path=~/private/**]
    status: careful
  - name: analysis
    scope: [hdfs=example-cluster, path=/scratch/analysis/**]
    status: ephemeral

data:
  - name: transactions
    read: summary
    primary: [account=222222222222, table=transactions]
    copies:
      - [hdfs=example-cluster, path=/scratch/analysis/transactions/**]
    extracts:
      - to: [path=~/reports/**]
        read: open

  - name: personal
    read: closed
    primary: [path=~/private/**]
    copies: []                     # nowhere
```

| Field | Meaning | If left out |
|---|---|---|
| `read` | `open`: the agent sees everything. `summary`: counts, sizes, field names, types and lengths. `closed`: only that it exists | `summary` |
| `primary` | where the original is; one or several scopes | required |
| `copies` | places that may hold the same data. Same class, same `read` | nowhere |
| `extracts` | places for results made from it, such as totals per month. They may have a looser `read`, see below | as `copies` |

Data that belongs to no class keeps the rules it has. For contents at a service that is what was decided on 2026-12-27: `summary`, logs `open`, all `open` in an `ephemeral` zone.

## The examples, step by step

In `auto`. "As the zone says" means that the class has no objection and the status of the place decides.

| Command | Class | Zone | Result |
|---|---|---|---|
| read rows of `transactions` | summary | | refused, with the way to get a summary |
| copy `transactions` to `/scratch/analysis/transactions/` | allowed place | ephemeral | runs |
| read that copy | still summary | | as for the original |
| delete that copy | no objection | ephemeral | runs |
| delete rows of the original | no objection | careful | asked |
| **move** `transactions` to HDFS | allowed place | takes something durable away | asked, as a deletion (rule in `zones_concept.md`) |
| copy the HDFS copy on to a file share | not on the list | | refused |
| copy `~/private/letter.pdf` to `/scratch/analysis/` | not on the list | | refused, though the directory is `ephemeral` |
| copy `~/private/letter.pdf` to `/tmp` or into the workspace | not on the list | | refused |
| overwrite `~/private/letter.pdf` | no objection | careful | asked |

### When something is refused

The refusal says that the user has forbidden it, names the class and the places that are allowed, and gives the way on:

> The user has forbidden this: data of the class `personal` may not be copied to `/scratch/analysis/`. No other place is allowed for it. Do not try another way. If the work needs this copy, stop and tell the
> user which entry in `zones.yaml` would allow it.

- **The agent stops that work** and does not look for a detour. What does not depend on the copy may go on.
- **It says what would have to change:** the class, the place, and the lines for `zones.yaml`. The user makes the change. A run without a user ends with this in its report.
- **The copy is judged again afterwards,** by the new file. The change of the classification is not a yes to the copy.

### May the agent change the configuration?

`zones.yaml` is configuration, and that is normally out of scope for the agent. One global setting in the user's `permissions.yaml` says so for all of it, instead of a rule per file:

```yaml
agent_configuration: forbid      # forbid | ask
```

| | `forbid` (default) | `ask` |
|---|---|---|
| Changing or deleting a configuration file, with any tool or command | refused in every mode | asked in every mode, for that very edit, never remembered |
| After a refused copy | the agent gives the lines to the user | the agent may propose the edit itself |
| Run without a user | refused | refused |

- **What counts:** the user's directory `~/.config/agent-harness/`: `permissions.yaml`, `zones.yaml` with zones and data classes, plugins, MCP servers, registry logins, the list of trusted repositories.
- **`permissions.yaml` is always refused to the agent,** also with `ask`, since it holds the setting. Otherwise one yes would open everything. The whole file, because a shell command does not show which lines it changes.
- **Reading is not affected.** The agent may see why something was refused. Files with logins stay credential files.
- **Not covered:** the harness's own tables in its source (`commands.yaml`, `policy.yaml`). They are asked for as today, so that the harness can be used to work on itself.
- **What changes against today:** these files are asked for in `ask`, `accept_edits` and `auto` now. With the default they are refused.

## Rules

1. **The place tells the class.** A path below a primary place or a place for copies belongs to that class. No labels are attached to files, and nothing has to be remembered between sessions.
2. **Places on the list, everything else not.** Copies may go to the listed places only, whatever the mode (Q1). The list also covers a copy of a copy, so there are no chains out.
3. **More than one class in one place:** the strictest `read` counts, and a copy from there may go only where all of them may.
4. **A place in the list needs a zone of its own** if it is to be deleted freely. The class does not make it `ephemeral`.
5. **What the agent sees is a copy too:** it goes to the model provider, and into the trace. That is why `read` stands beside the places, and why it cannot be looser for a copy than for the original.
6. **A class only tightens.** It never allows what a zone or the mode refuses.
7. **The user's file.** Whether the agent may propose a change to it is a global setting, by default no. A repository cannot bring one, as for zones.

### Copies and extracts

The difference matters, because an extract is often the point of the work: the monthly totals may be read by all, the transactions by nobody. But the harness cannot see it. A program that promises totals can write out every row.

- **A known copy command** (`cp`, `aws s3 cp`, `hdfs dfs -put`, `rsync`) makes a copy.
- **What a program writes is an extract,** and at worst a full copy.
- **An extract keeps the `read` of its source,** until the user loosens it for a place under `extracts`. Then writing there is a release: it is asked for, with a summary of the result ("12 rows; month: text of 7, total: number") and the file to look
  at (Q2). The program writes to a place for copies first, and the harness moves the approved file.

### Programs

`python3 analyse.py ~/data/orders.csv` runs in `accept_edits` and `auto` today. With a class, the sandbox gets one of two forms:

| The command | Sandbox |
|---|---|
| does not name a place of a class | all places of all classes are closed, like credential files today |
| names a place of class X | the places of X can be read; writing only to the places for copies of X; no network; output held back |

- **Output held back** means the agent gets the exit status, the number of lines and, for `summary`, a summary of the output. An error message can hold a row as well, so of a traceback only the kind of the error and the lines of the agent's own code are shown.
- **Two classes in one command** can write only where both may be. If there is no such place, the command is refused.
- **After such a run the workspace has not changed,** unless the user has listed a directory in it.
- **At a service the sandbox holds nothing.** A Spark job that reads from HDFS runs with the rights of its login. It is asked for, with the classes it names, and a login that may write only to the right places is the better protection.

### Summaries

The harness makes them, not the agent: it reads a sample with a login or a sandbox of its own and passes on counts, sizes, field names, types, lengths and how often a value is missing. Never a value, also not the smallest or most frequent one.
CSV, JSON lines, Parquet, DynamoDB first; for anything else `summary` acts like `closed` and shows the size.

## What this means for files on this computer

Today only credential files are protected from being read. The same machinery (known places, closed in the sandbox, named in a refusal, no way through a pipe) can carry data classes: `closed` is what a credential file has now, with the addition that it
may not be copied within the workspace either.

What a class changes in practice, tried with today's policy in `auto`:

| Command | Today | With a class that lists no copies |
|---|---|---|
| `cat ~/private/letters.txt`, `grep -rn iban ~/private` | run | refused |
| `cp ~/private/a.pdf .`, `cp ~/private/a.pdf /tmp/a.pdf` | run | refused |
| `cp ~/private/a.pdf /Volumes/share/a.pdf` | asked, because the target is outside the workspace | refused |
| `python3 analyse.py data/orders.csv` | runs, output shown | runs, output held back |
| `git add data/orders.csv` | runs | refused: the repository is not on the list |
| `hdfs dfs -put`, `hadoop distcp` | run where nothing knows that they need the network | judged once a plugin describes them |

## What others do

- **Data platforms let tags follow the data.** Snowflake and Databricks pass tags on to tables that are made from tagged ones. Both do so inside their own system, where they see every query. Databricks sets the tag some
  minutes later. A shell sees no queries, which is why the places carry the class here.
- **Research on agents labels values.** Fides (Microsoft) tracks how confidential a value is through an agent's steps and enforces the rules without asking a model. That is finer than this proposal, and needs an agent whose every tool knows the labels.
  Shell commands do not.

## Limits

- **The harness holds the agent, not the user or other programs.** A synchronized folder or a backup copies `~/private` whatever stands here.
- **A place that nobody declared is not protected.** An export that already lies in `~/Downloads` has no class.
- **Names tell something.** `closed` hides the names below a place, `summary` shows field names, and a field can be called after a person.
- **Small numbers identify.** A summary of three rows says a lot. Below a number of rows (20, say) only the count is given.
- **What the agent has seen stays seen.** If a class is declared in the middle of a session, earlier output is still in the conversation.
- **This is protection against accidents and careless steps,** not a proof for an auditor.

## Questions

### Q1: A copy to a place that is not on the list, refused or asked for? [done]

Decided 2026-12-27: refused, and the refusal says that the user has forbidden it. If the copy is needed, the agent stops the work and the classification is changed. That is
up to the user: configuration is out of scope for the agent, unless a global setting allows it to propose changes ("May the agent change the configuration?").

### Q2: Does the release of an extract need a yes each time? [done]

Decided 2026-12-27: yes. A closer look at extracts, such as trusting the same unchanged script for a daily report, is left to a later proposal.

## Phases

### Phase 0: the setting for configuration [done]

Built on 2026-12-27 in pull request 31. Needs none of the rest: it already makes sense for `permissions.yaml`, plugins and MCP servers.

- [x] `agent_configuration: forbid | ask` in `permissions.yaml`, default `forbid`, for the whole directory and for shell, file tools and scripts
- [x] tests: every mode, links, `mv` and `rm` of the directory, `permissions.yaml` with `ask`. `test_the_configuration_is_closed_for_writing` now exercises write protection with a real process sandbox when available

### Phase 1: classes for local files [todo]

*Note (2026-12-28):* `zones.yaml` (Phase 3 of `zones_concept.md`) is dropped; if implemented, `data:` declarations move into `scope.yaml` instead.

- [ ] `data:` in the file, validation, class of a path
- [ ] `read` for the file tools, searches and reading commands; `summary` for CSV and JSON lines
- [ ] copies with known commands, git included; refusals as above, with the lines that would allow the copy
- [ ] hostile tests: links, a copy of a copy, `tar`, a pipe, `mv` of the directory above, two classes in one place

### Phase 2: programs [todo]

- [ ] the two forms of the sandbox, output held back, on Linux and macOS
- [ ] release of extracts, with a yes each time

### Phase 3: services [todo]

- [ ] AWS together with phase 2 of `aws_iac_concept.md`: the reading login denies the contents of classes that are not `open`
- [ ] [parked] HDFS as a plugin, with `hdfs` as a key for scopes

### Later [parked]

- [ ] [parked] a proposal for extracts: when a release needs no question, checks for what a result reveals
- [ ] [parked] another `read` for a model that runs on this computer, since nothing leaves it
- [ ] [parked] a hint when a file without a class looks like personal data
- [ ] [parked] a date until which a copy may exist, and a list of copies that are left

## Sources

- Snowflake, propagation of tags: <https://docs.snowflake.com/user-guide/object-tagging/propagation>
- Databricks, propagation of tags: <https://docs.databricks.com/aws/en/admin/governed-tags/tag-propagation>
- Fides, information-flow control for agents: <https://arxiv.org/abs/2505.23643>
