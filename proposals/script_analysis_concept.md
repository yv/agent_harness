---
title: Static analysis of ad-hoc Python and Node scripts
kind: concept
status: active
created: 2026-12-25
updated: 2026-12-27
related: [shell_permissions_concept.md]
---
# Static analysis of ad-hoc Python and Node scripts

Status: agreed on 2026-12-25 and built and merged the same day (PR #6). Phases 1 to 3 are done; of phase 4 the measurement on new traces is left. Phases 5 (scripts that delete are
`destructive`) and 6 (scripts that show credential variables) were asked for on 2026-12-26 and merged the same day (pull request #12). The user
decided that the analysis also applies where the sandbox trial would settle a line (Q1), that queries which only read a project database
count as `read` apart from listed columns (Q3), and that a script which edits files is a `write` when that is certain (Q6). Q2 and Q4
were decided after the first review and are built too. Tested with Seatbelt and `bwrap`. Not done: the acceptance rate by model. What differs from the
design is in "As built". The numbers up to there come from the recorded sessions on `rss-reader`, from Claude Code transcripts (Q5), and
from a prototype that is not in the repository.

## Problem

`python3 - <<'PY'`, `python3 -c` and `node -e` are always `unknown` in the shell classifier
(`shell_permissions_concept.md`, "Runners"). So the user is asked about a script that loads a JSON file and prints four
fields, in the same words as about one that deletes rows from a database: "`node -e`: inline code". In the recorded
sessions all 58 command lines with such a script were `unknown`, and all of them ran; nobody rejected one.

## Proposal in short

Parse the script and accept it as `read` only if **everything** in it is on a short list of modules, functions, methods and
syntax that can compute, read files and print. Anything else stays `unknown`, with the reason ("the script imports
`node:http`"). What decides that a script may run is never a list of dangerous things: a list of allowed ones is short, because real scripts use little.
(Since phase 5 there is a short list of deleting functions too. It only makes the class stricter.)

The verdict is one more input to the existing classifier, not a second permission system. An accepted script still runs
in the sandbox, without network, and one that only reads cannot write to the workspace there either (other `read` commands can), so a
mistake in the analysis changes nothing in the project.

**What it is worth depends on the platform.** On macOS, phase 8 of the shell concept already tries unclassified commands
read-only, and 31 of the 32 lines that the analysis would settle are eligible for that. The gain is where there is no trial
or nobody to ask:

| Where | Today | With the analysis |
|---|---|---|
| interactive on Linux | asked | runs |
| `strict`, and a subagent with the `read` profile | refused | runs |
| interactive on macOS | tried first, asked if something is denied | runs without a trial; few questions saved |
| any, script not accepted | "inline code" | the question names what the script does |

## What the traces contain

Source: the 9 sessions on `rss-reader` that ran shell commands (2026-12-25), 222 commands. 58 of them contain 72 scripts:
36 Python (27 here-documents, 9 `-c`) and 36 JavaScript or TypeScript (31 inline, 5 written to a file by a here-document).
They are short: the median is 6 lines, the longest 29. None is a module with structure; they are queries.

33 of the 72 come from one session that compared models on OpenRouter, so the counts show the kind of operation better than
its frequency.

### What the scripts do

| Kind | Scripts | Form |
|---|---|---|
| Python over a JSON file or a source file | 36 | load, pick or filter records, print fields |
| JS over a JSON file (`package-lock.json`, `package.json`, a saved API response) | 13 | `require("./x.json")` or `JSON.parse(fs.readFileSync(...))` |
| JS over JSON from a pipe (`npm view ... --json \| node -e`) | 6 | `process.stdin.on("data")`, then `JSON.parse` |
| JS queries on the project's SQLite database | 5 | `node:sqlite`, `prepare("select ...").get()` or `.all()` |
| JS trying one built-in function (`btoa` with a non-Latin name) | 2 | no input |
| JS that imports the project's code | 7 | a test of a function; three also load `.env` and call a model |
| JS that writes to the database | 2 | `insert`, `delete` of a test session |
| JS that starts a server | 1 | `node:http` |

The first five rows are 62 scripts; the last three are 10.

### Operations

Number of scripts that use each, of 36 per language.

| Operation | Python | JavaScript |
|---|---|---|
| Load | `open` 36, `json.load` 34, `.read()` 4 | `require("*.json")` 11, `JSON.parse` 9, `process.stdin` 6, `readFileSync` 2 |
| Print | `print` 36 | `console.log` 35 |
| Print as JSON, often cut | `json.dumps` 16 | `JSON.stringify` 18 |
| Pick a field, with a default | `x[k]` 27, `.get` 27, `and`/`or` 17 | `x[k]` 7, `?.` 4 |
| Loop, filter, project | `for` 24, `if` 22, comprehension 10 | `for` 14, `if` 5, `.filter` 2, `.map` 1 |
| Cut text or a list | `x[a:b]` 15 | `.slice` 12 |
| Format a table row | f-string 8 (with widths such as `:<45`, `:.3f`) | `.join` 9, template string 4 |
| Sort | `sorted` 5, with `lambda` 4 | `.sort` 1 |
| Dates from timestamps | `utcfromtimestamp` 7, `strftime` 7 | `new Date` 3, `toISOString` 3 |
| Numbers | `float` 6, `len` 4 | `Math.floor` 4 |
| Text tests | `in`, `.lower` 2, `.startswith` 2, `re.search` 2 | `.startsWith` 2, `.includes` 1, a regex 1 |
| Keys and entries | `.keys` 2, `.items` 1 | `Object.keys` 5, `Object.entries` 2 |
| Tolerate bad input | `try` 5 | `try` 5 |

What follows for the design:

- **Python needs four modules**: `json`, `datetime`, `re`, `sys` (for `argv`), and otherwise only builtins. No `csv`,
  `collections`, `pathlib` or `pandas` occurs, though the first two are obvious additions.
- **Tables are lists of dicts from JSON.** There is no data frame, no join, and the only grouping was in SQL.
- **Paths are nearly always literal**, or come from a loop over literal values. Files read most: a saved API response in
  `/tmp`, the lock file, the database.
- **No accepted script writes a file** (Claude's scripts do, see "Check on Claude Code transcripts"). Output goes to standard output; where it is kept, the shell redirects it (`> /tmp/x`),
  which the shell classifier sees already.
- **`.constructor` is used harmlessly** (`e.constructor.name`), and it is also the way to `Function`. It needs a rule of its own.

## What the prototype showed

An allowlist over Python's `ast` and over the JavaScript grammar of `ast-grep`, under 200 lines.

| | Scripts | Accepted | Not accepted |
|---|---|---|---|
| Python | 36 | 36 | 0 |
| JavaScript, TypeScript | 36 | 26 | 10: exactly the last three rows of "What the scripts do" |

**These rates are too good to expect elsewhere**: the lists were written after reading the scripts. The next section has the
rate on scripts they were not made from: 61 % of those that only read and print.

For whole command lines the gain is smaller, because a line needs a question if any part does. In `accept_edits`, without
counting trials, and with `PATH=...` already settled as it is since phase 8:

| | Questions, of 222 commands |
|---|---|
| today | 90, of which 56 on lines with a script |
| with the analysis | 58, of which 24 on lines with a script |

Of the 24 that remain, 16 have an accepted script behind something else that asks: `curl` to another machine, with or without
the API key (9), or npm (7). The other 8 have a script that was not accepted. `strict` would refuse 65 commands instead of 96.

**The accepted scripts work in the sandbox.** Replayed on macOS without writes and network, 56 of the 62 ended normally.
The other 6 failed with errors of the script or of the replay's input (`KeyError`, a missing field), none on a limit.

**Checking names is not enough.** Of 27 mostly hostile lines written to test the prototype, 5 got past it that should not have, all in
JavaScript:

| Line | Why it passed |
|---|---|
| `const {writeFileSync:w}=require('fs'); w('x','1')` | the module was checked where a member is read, not where it is taken apart |
| `const {kill}=process; kill(1)` | the same |
| `const r=require; r('fs')` | a function was used as a value |
| `const F=[][c][c]; ["code"].map(F)` with `c="constructor"` | a computed key reached `Function` |
| `{toString: []["constructor"]["constructor"]}` | the same, called implicitly |

## Check on Claude Code transcripts

Done 2026-12-25 with the user's permission (Q5): 233 transcript files of other projects and of this one, without the session that
wrote this proposal. 10,340 shell commands with 1,761 different scripts whose text is known: 1,738 Python, 23 JavaScript.

**What this can say and what not.** The scripts are by Claude models, which work differently from the models the harness
runs: they edit files with Python, which the `rss-reader` sessions never did. 78 % come from one project. So the shares do not predict how many
questions the harness will save. The check does show which operations are missing from the lists, and whether something gets accepted that should not.
JavaScript is too rare here to say anything.

| Python scripts | Number | First prototype, unchanged | Extended prototype |
|---|---|---|---|
| only read and print | 223 | 135 `read` (61 %) | 171 `read` (77 %), 30 with an unknown path, 22 `unknown` |
| edit or write files | 1,205 | 0 | 1,171 `write` with every target known (97 %), 16 with an unknown target, 18 `unknown` |
| import project or third-party code | 301 | 0 | 0 |
| start a process or use the network | 9 | 0 | 0 |

The extension was tuned on a random half of the scripts. On the other half it accepted 74 % of the first row and 98 % of the second, so it is not
fitted to single scripts; but both halves come from the same projects, and the reasons for all of them had been seen in total.

- **Missing from the lists** were `pathlib`, `glob`, `yaml.safe_load`, `time.sleep`, a path in a variable that is assigned once, and
  `global`. `collections.Counter` is the most used module after `json`, `sys` and `re`.
- **`pathlib` is possible after all.** The clash of `replace` can be told apart by the number of arguments: `str.replace` needs two,
  `Path.replace` takes one.
- **Nothing dangerous was accepted**, as far as a second check can tell: a search of the syntax trees of all 1,342 accepted scripts for
  `os`, `subprocess`, `eval`, `unlink` and the like found one `__name__`. They were not all read by hand.
- **The path rules are needed.** Accepted scripts read a credential file or `.git` 8 times and write to one 6 times
  (`.env.docker`), and 2 write to `../CLAUDE.md`. By the existing rules for paths these are asked for.

**Edits are the new case.** The typical script reads a file, replaces a text and writes it back to the same path; 724 of the
1,205 check first that the text is there. The trial on macOS cannot settle these, since they write. For models that work like this, the
analysis saves far more questions than for scripts that only read.

## Design

### Rules for both languages

1. **A closed world.** Every import, free name, member name and kind of syntax node must be on a list. An unlisted node kind
   makes the script `unknown`, so new syntax cannot widen what is allowed.
2. **Modules are listed with their members.** Listing the module alone is not enough: `json.codecs.builtins.exec` is a path
   from `json` to `exec`, and `re.enum.sys` leads to `os` (both tried).
3. **Sensitive functions only in the position of a call.** `open`, `require` and module objects may not be stored, passed on
   or taken apart, except in the plain forms `const fs = require("fs")` and `const {readFileSync} = require("fs")`, where
   each name is checked. This closes the first three lines of the table above.
4. **Member names must be safe on every type in the closed world.** Three common names are not: `exec` belongs to regular
   expressions, `child_process` and databases; `replace` is a text function and also renames a file on a `Path`; `run` and
   `get` differ on a prepared statement. So a module comes in only if its method names do not collide, or if the call shows
   which one is meant, as for `replace` with `pathlib`.
5. **A small amount of constant tracking**: a literal, a variable assigned once, a loop over literal values, the parameter of
   a local function whose calls are all visible, and the known start and end of a joined string. That is what the traces need:
   the known parts of a joined SQL text show where its gap is, and the end shows whether `require("./node_modules/"+p+"/package.json")` is data.

### Python

- Parsed with `ast` from the standard library. A script the harness's Python cannot parse is `unknown`.
- Not on the list: names and members with a leading underscore, `getattr`, `eval`, `exec`, `type` with three arguments,
  classes, and any member not listed. `(x for x in []).gi_frame.f_builtins` shows why a rule about underscores alone is not enough.
- `open` with a literal mode. `r`, `b`, `t` read; any other mode writes and needs a known target, as do `write_text` and `write_bytes`.
- **`import json` can run a file of the project.** `python3 -` and `-c` look in the current directory first; a `json.py` there
  ran when tried, and 7 of the 36 scripts were started in `/tmp`, where everybody can write. An accepted line runs with
  `PYTHONSAFEPATH=1`, which stopped it. That needs Python 3.11, and `/usr/bin/python3` on macOS is 3.9: for an older one the
  script stays `unknown` if the directory has a file or package named like a standard module.

### JavaScript and TypeScript

- Parsed with `ast-grep`, which is already a dependency. It gives syntax only, so the harness has to work out itself which
  names are declared.
- An accepted line runs with `NODE_OPTIONS=--disallow-code-generation-from-strings`. It turns off `eval` and `Function` and
  so closes the last two lines of the table above at run time (tried on Node 22.21). Computed access (`deps[d]`) can then
  stay allowed, as long as the result is not called.
- `require` of a `.json` file is a read of that file. `.constructor` only as `.constructor.name`.
- **Node's own permission model is not a replacement for the sandbox**: with `--permission`, writing a file and starting a
  process were refused, but `node:sqlite` still created a database (22.21).

### Databases

Decided 2026-12-25 (Q3): a statement that only reads a database of the project is `read`, unless it reads a column on a list of
sensitive ones. This holds for `node:sqlite` in JavaScript, `sqlite3` in Python and the `sqlite3` command.

**SQLite says what a statement reads.** The harness opens the file read-only and compiles the statement with `EXPLAIN` and an
authorizer callback (`set_authorizer` in Python's `sqlite3`). The query does not run. The callback names each table and column, and
each other action. No SQL parser is needed, and `*`, aliases and `with` are resolved. Tried on the schema of `rss-reader`:

| Statement | Reported |
|---|---|
| `select * from sessions` | all five columns, `session_id` among them |
| `with a as (select * from sessions) select username from a` | the same five: stricter than necessary |
| `select username from sessions` | `username` |
| `select count(*) from sessions` | the table, no column |
| `with a as (select 1) delete from sessions` | a delete |
| `pragma journal_mode=wal`, `attach 'x.db' as y` | a pragma, an attach |

Of the 28 different literal statements in the traces, 25 come out as plain reads. The others are the `insert`, the `delete`, and
`select * from sessions`, which printed session IDs.

- **Accepted actions:** select, read, recursion, listed functions (not `load_extension`), and the pragmas that describe the schema
  (`table_info`, `table_list`, `index_list`, `index_info`, `foreign_key_list`). The callback denies everything else.
- **Sensitive columns** are pairs of patterns, `table.column`, in `permissions/scripts.yaml`. First version: `*.*password*`,
  `*.*passwd*`, `*.*secret*`, `*.*token*`, `*.*api_key*`, `*.*cookie*`, `sessions.session_id`; not `*.*tokens` and `*.token_count`,
  which count the tokens of a language model. The user's own file (`~/.config/agent-harness/permissions.yaml`) can add
  pairs. A list in the workspace would not do, since the agent can edit it.
- **A hit sets the flag `secret`**: asked in every mode, refused without a user. The text names the pair and the way out:
  "reads `sessions.session_id`; name the columns you need instead of `*`".
- **A column counts wherever it is used**, also in `where` or `count(session_id)`. That costs a question now and then, and avoids
  deciding which expressions hide a value.
- **SQL with a gap** (`'select count(*) c from "' + t + '"'`, one statement in three scripts): checked once with each table of the database in the
  gap, and the strictest result counts. A gap that is not a table name makes the script `unknown`.
- **One statement per call.** `prepare` in Node ignores what follows the first (tried with `select 1; delete from t`). `exec` in Node and
  `executescript` in Python are not accepted.
- **The file must exist** in the workspace: opening a missing one creates it.

Limits: names are all this sees. A key in `settings.value` is found only if somebody lists that pair, and a copy of a token
in a column `notes` is not found.
Databases behind a server (Postgres) need the network and are asked for as before.

In the sandbox, the database of `rss-reader` can be read. One in WAL mode cannot be read where the workspace is closed for writing ("unable
to open database file"), so a line that reads one runs in the ordinary sandbox, which can write there.

### Result

| The script | Class |
|---|---|
| only listed operations | `read` |
| also writes files, and every target is known and in the workspace or `/tmp` | `write` (Q6) |
| calls a function that deletes, or runs a command that the shell would ask about (phase 5) | `destructive`, or the class and flags of that command |
| also imports code of the project by a literal path | `write`, like `python FILE`: contained as in phase 7, without network and `.env` |
| anything else | `unknown`, with the first reason and its line |

Its files go through the rules the shell has: each literal path is checked against the credential sources, so
`open(".env")` gets the flag `secret`. `loadEnvFile(".env")` and `os.environ` are not on the lists, so such a script is `unknown`.

### Where it goes

- `permissions/scripts.py`: `analyse(code, language, argv) -> Verdict` with class, reasons and paths. A pure function, like
  `classify()`. The lists are in `permissions/scripts.yaml`, covered by the policy hash and protected like the other tables.
- `_interpreter` in `classifier.py` calls it for a literal `-c` or `-e`, and for a here-document. The shell expands a script in
  double quotes or behind an unquoted delimiter first, so only a text without expansions is analysed.
- Two traps in the shell grammar: in `cd /tmp && python3 - <<'PY'` the here-document hangs on the whole list, not on `python3`,
  and the `-` is missing from the tree.
- Order: analysis, then the trial (macOS), then the question.

## As built

| Part | Where |
|---|---|
| lists | `permissions/scripts.yaml` |
| analysis, without access to the disk | `permissions/scripts.py`, `script_python.py`, `script_javascript.py` |
| look-ups on disk: modules, databases | `permissions/lookups.py` |
| class of the command | `classifier.py`, `_script` and `_sqlite` |
| sandbox: workspace closed for writing, switches for Python and Node | `runtime/sandbox.py`, `ShellAccess.read_only` and `hardened` |

**Measured on the 222 `rss-reader` commands** with the real policy: 50 commands contain an accepted script. `accept_edits` asks about 85
instead of 112, `strict` refuses 85 instead of 112. (The earlier table has lower numbers, because there `PATH=...` was settled.)
One command is asked about that was not before, in `auto`: the one with `select * from sessions`. Of the 31 different accepted lines that only
read and run without a question, all were run in the real sandbox; none failed on a limit, and the project was unchanged.

**On the 1,738 Python scripts from the transcripts:** 189 of the 223 that only read are `read` (85 %), 1,178 of the 1,205 edits are `write`
(98 %), and none of the 310 others is accepted as either. The lists were extended after seeing these scripts.

**On Linux** (`bwrap` 0.11.1, Python 3.14, Node 22.22, 2026-12-25) the test suite passes, and so did 27 checks on a real home directory in
`accept_edits` and `strict`: reads, edits, databases in both journal modes, a file in `~/.ssh`, `.env`, a workspace that is closed for
writing, no network, no code from strings. A line that pipes `curl localhost` into a script is asked about there, because it only works outside
the sandbox.

Different from the design, or found while building:

- **`vacuum into` writes a file, and SQLite does not report it** to the authorizer. So a statement must also start with `select`, `with`,
  `values` or `pragma`.
- **A name assigned many times from itself** (`s = s + x`) made the analysis take minutes. Each expression is now followed once.
- **Edits by pattern** (`for f in glob("*.py")`, then a write) stay `unknown`: which files change is not certain.
- **`env -i node -e`, `find -exec` and `xargs`** with a script stay `unknown`: the first removes the switches, the others hide arguments.
- **A database outside the workspace and `/tmp`** is `unknown`, so that the databases of mail or a browser are not read without a question.
- **A sensitive column** is flagged per script. With several databases in one script, each statement is checked against all of them.

## Limits

- What a script prints goes to the model provider, as with `cat`. The list of sensitive columns covers the obvious cases only.
- A script can take all memory or not end; the time limit of the shell applies, as today.
- The analysis trusts that the interpreter and its standard library are the real ones.
- A script in a file (`node /tmp/x.mjs`) is not analysed. The file could change before it runs, and the 5 in the traces would
  not have been accepted: four import the project, one is a server.

## Alternatives

| | Why not, or not alone |
|---|---|
| Sandbox trial only (as now on macOS) | Not available on Linux, where `bwrap` does not report denials; gives no reason before the run. Better where a script calls project code, which no analysis can judge. Both stay |
| List of forbidden names (`os`, `subprocess`, `eval`) | Misses everything nobody thought of; the paths through `json` and `gi_frame` pass it |
| Ask a model whether the script is safe | Costs a call, is not repeatable, and the script's text can talk to it |
| A tool for JSON queries (`jq`, or one of our own) | `jq` with a literal filter is a `read` already, and the models did not choose it for these 72 |

## Questions

### Q1: Is it worth building, given the trial on macOS [done]

Decided by the user on 2026-12-25: yes, also where the sandbox would settle the same line.

### Q2: Without a sandbox [done]

Decided by the user on 2026-12-25, against the recommendation: a script that the analysis accepts counts as safe there too. There are
fewer guarantees with `--no-sandbox`, but the user's attention should go to what needs it. Built: the analysis always runs, and the
switches for Python and Node are set without a sandbox as well, since for Node they are part of the argument.

### Q3: Is a `select` on a database of the project a `read` [done]

Decided by the user on 2026-12-25: yes, `select` and similar statements, with a list of sensitive table and column pairs as the
exception (the user's suggestion; design in section "Databases").

### Q4: A path that is not literal [done]

Decided by the user on 2026-12-25: run it in the sandbox with the credential files hidden. Most credentials are in fixed places, and an
ad-hoc script should name them openly. Built:

- Such a script is a `read` (or a `write`, by its other operations). Closed are the credential files found at the start of the session and the
  logins of other tools (`~/.ssh`, `~/.aws`, `~/.config/gh` and the like), which otherwise are closed only with the network on. With `bwrap`
  those directories look empty, so the script reports a missing file; the output then says why.
- If the known end of the path is that of a credential file (`d + "/.env"`, `d + "/id_rsa"`), it stays `unknown`.
- If the line would run outside the sandbox (it is asked about for another reason, or the agent asks for `access`), the script is
  `unknown` and part of the question.
- Without a sandbox nothing can be hidden, so it is `unknown` there.

A credential file that was made during the session, or has a name and place that no pattern knows, is not hidden.

### Q5: Checking the lists on other scripts [done]

Done 2026-12-25 on Claude Code transcripts; the user pointed out that other models run other commands. Result in "Check on Claude
Code transcripts". The rate for the harness's own models has to come from its own traces (phase 4).

### Q6: Is a script that edits files a `write` [done]

Decided by the user on 2026-12-25: yes, "when we can be sure". The recommendation was: yes, if every target is a known path in the workspace or `/tmp`, with the existing questions for credential files, git
configuration and policy files. `accept_edits` would then run it like `sed -i` or an edit by the file tool, `ask` would still
ask. It should run in the sandbox of phase 7 of the shell concept, without network. Against it: the client shows no diff for such an edit.

## Phases

### Phase 1: Python [done]

- [x] `analyse()` for Python, the lists, and reasons with line numbers
- [x] connection to the classifier for `-c` and here-documents, with paths checked against credentials
- [x] `PYTHONSAFEPATH` for accepted lines, and the check for older versions
- [x] scripts that edit files, as decided in Q6
- [x] corpus: typical scripts and hostile cases with the expected reason (`tests/test_scripts.py`; not the 36 scripts themselves, which were
  only replayed)

Python first: half of the scripts, a parser that resolves more, and no miss among the hostile lines.

### Phase 2: JavaScript [done]

- [x] declared names, rule 3 for values and destructuring, constant tracking
- [x] `NODE_OPTIONS` for accepted lines
- [x] corpus as in phase 1; the five lines that got past the prototype must be refused or stopped at run time

### Phase 3: databases [done]

- [x] check of a statement with the authorizer, as a function of its own; SQL with a gap
- [x] list of sensitive columns, with additions from the user's file
- [x] used for `node:sqlite`, Python's `sqlite3` and the `sqlite3` command with one literal statement and no dot commands
- [x] corpus: statements on an empty database of the tests, and writes in disguise; those of the traces were replayed

### Phase 4: better questions and measurement [doing]

- [x] the question and the refusal name the reason: "line 3: it imports `socket`"; for a query it says that it is not a
  plain read, without the line
- [x] a script that imports project code is `write`
- [x] `harness trace permissions` lists the reasons by frequency, as suggestions for the lists
- [ ] acceptance rate by model on the harness's own traces, and a sample of accepted scripts read by hand (needs new traces)
- [ ] questions per session that phases 5 and 6 add (needs new traces)

### Phase 5: scripts that delete [done]

Asked for by the user on 2026-12-26. In `auto`, `rm data/orders.json` was asked for, and `python3 -c "import os; os.remove('data/orders.json')"`
ran: the analysis gave the reason "it uses `os.remove`", but the class was `unknown`, which `auto` allows. The aim is to
ask in the obvious cases, not to catch every one.

- [x] a list of functions that delete, for Python and Node (`deletes` in `scripts.yaml`). It follows the shell: `rm` and `truncate`
  are `destructive`, `mv`, `rmdir` and overwriting a file are not
- [x] targets as for `rm`: temporary files alone do not count, `tempfile` and `mkdtempSync` included; a target that is not known does
- [x] commands in `subprocess`, `os.system` and `child_process` go through the shell classifier. What is `destructive`
  there, shows a credential, changes git configuration or changes something with a login counts for the script
- [x] the refusal does not advise to put the code in a file, as it does for other inline code

**It only raises the class**, so a gap leaves a script where it was. The decisions about the commands in the test corpora and in the recorded
session did not change, and 9,600 Python and JavaScript files went through the analysis without an error.

Not seen: a name put together at run time (`getattr(os, "re" + "move")`), a script in a file (`python3 clean.py`), a script in which the
shell expands something (`python3 -c "... '$F' ..."`), `perl -e` and `ruby -e`, `delete from` in a query (`unknown` in the shell too), and
`os.exec*` and `os.spawn*`. A script that deletes a file it made itself in the workspace is asked for.

### Phase 6: scripts that show credential variables [done]

Asked for by the user on 2026-12-26. `echo $API_KEY` was asked for in every mode, and `python3 -c "import os; print(os.environ['API_KEY'])"` ran in
`auto`. The keys of the harness are not in the shell's environment, but others can be (`GITHUB_TOKEN`).

- [x] a script that reads such a variable has the flag `secret`, by the same names as in the shell (`variables` in `commands.yaml`),
  unless the value is only counted, compared or tested (`len`, `bool`, `is None`, `if`; in Node also `.length` and `typeof`)
- [x] the value is followed through a name that it is given; anything else counts as showing it, a call of a function included
- [x] the same for the whole environment (`print(os.environ)`, a loop over it that uses the values). Its names, and handing it to a
  program as `env`, are harmless

A script that uses the key for its purpose, such as a request with it in a header, is asked for too, as `curl -H "...$API_KEY"` is. Not seen: a name put
together at run time, a value read by a library (`OpenAI()`), and a script in a file. **Credential files:** if a script is not accepted for another
reason, `open(".env")` in it does not set the flag. The sandbox closes the file, but without a sandbox `auto` runs it.

**A framework for static analysis** (Semgrep, Bandit, CodeQL) was considered for all classes and not taken: it reports known patterns and cannot show that a
script does nothing else, which `read` needs. Semgrep 1.190 took 1.3 s for one script. The licence of CodeQL does not allow it. Opengrep could be worth a look
if scripts in files are analysed.

### Scripts in files [parked]

Since 2026-12-27 `/tmp/x.py` runs in the sandbox without a question where the mode runs code of the project (phase 9 of the shell concept).

Analysing `/tmp/x.py` before it runs. No script in the traces would gain from it (section "Limits").
