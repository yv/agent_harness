# Agent Harness

A research coding agent that speaks the Agent Client Protocol (ACP). An orchestrator model
delegates code exploration to a read-only `explorer` subagent on a cheaper model, which works
with ast-grep and ripgrep tools and returns a typed, evidence-backed result, and self-contained portions
of a change to a `worker` that can write only the files it is given. Every model and
tool call is recorded locally with its cost, and the explorer can be benchmarked on its own.

**Shell commands are understood and confined.** The harness parses each command line and works out what every part of
it does. Ordinary reads (`grep`, `ls`, `git status`) run without a question, and deleting files or showing a
credential is asked for. Tests and scripts that a mode runs without asking are held in the operating system's sandbox
(macOS, or Linux with bubblewrap): no network beyond this machine, no credential files such as `.env`, and writes only
to the workspace and `/tmp`. If one fails for lack of access, you are asked whether it may have it. The [permission
table](#use-from-an-acp-client) shows what each mode asks.

The full design is in [SPEC.md](SPEC.md); its last section says what is built and what is not.

## Setup

Requires [uv](https://docs.astral.sh/uv/) and [ripgrep](https://github.com/BurntSushi/ripgrep).

```sh
uv sync
mkdir -p ~/.config/agent-harness
echo 'OPENROUTER_API_KEY=...' > ~/.config/agent-harness/env
```

A key already set in the environment takes precedence over that file.

Web search and page reading are optional. With an [Exa](https://exa.ai) key in the same file, as `EXA_API_KEY=...`, the
orchestrator and every subagent get the tools `web_search` and `web_fetch`; without one, no model hears of them. Their cost
counts for the budgets and is in the trace. They are not asked for in any mode, and `--network` does not affect them: it is
Exa that opens the pages, not this machine. `harness eval` never offers them, because the fix for a benchmark's issue
can be found on the web.

## Quickstart: run in Verre

[Verre](https://github.com/EveningStudy/verre) is a desktop client for coding agents on macOS, Windows and Linux. With the
setup above done:

1. Install Verre from its [releases](https://github.com/EveningStudy/verre/releases). If macOS blocks it as unverified, run
   `xattr -cr /Applications/Verre.app`.
2. In **Settings → Agents**, under **Custom ACP agents**, choose **Add agent** and fill in:
   - **Name**: `Agent Harness`
   - **Command**: the absolute path of the launcher, which `echo "$PWD/bin/harness-acp"` prints in this repository
   - **Extra arguments**: delete the `acp` that is filled in; the launcher adds it itself, and a second one stops the agent
     from starting
3. **Save**, then use **Add project** in the sidebar to add the folder of the repository you want to work on.
4. Start a **New thread** in that project, select `Agent Harness` as the agent, and ask something, for example "Where are the
   command line arguments parsed?".

If the agent does not start, the thread's **Raw log** shows its error output. A missing `.venv` means that `uv sync` has not
been run in this repository.

## Use from the command line

```sh
uv run harness run "Why does the total go up with SAVE10?" --cwd path/to/repo
uv run harness run --subagent explorer --kind edit_localization "..." --cwd path/to/repo
uv run harness trace list
uv run harness trace show <session-id-prefix> --events
uv run harness trace replay <handoff-id>        # rerun a subagent on a recorded task
uv run harness trace permissions                # what the shell policy does with recorded commands, and what followed a declined one
uv run harness trace scrub                      # credentials in what earlier sessions stored; --apply replaces them
```

`harness run` without `--subagent` runs the orchestrator. Nobody can be asked, so a
permissions setting takes the place of the mode: `strict` refuses `unknown` and `destructive`
commands and tells the model why; `liberal` runs and records them, and is offered only
inside a sandbox, where it is the default. Credentials are refused in both.

The sandbox is the operating system's own: `sandbox-exec` on macOS, `bwrap` (bubblewrap) on Linux, from Ubuntu 22.04 on.
Ubuntu 24.04 does not let `bwrap` make its namespaces until its AppArmor profile is active: install `apparmor-profiles`, copy
`/usr/share/apparmor/extra-profiles/bwrap-userns-restrict` to `/etc/apparmor.d/` and reload AppArmor. Later releases have it active.
Commands can write to the workspace and to `$TMPDIR` only, cannot read
credential files, and have no network unless you pass `--network`; install a project's dependencies
before the run. Where no sandbox works, the run stops unless you pass `--no-sandbox`, which runs on
your files under `strict`. File edits are not asked for.

## Choose the models

Which models are used is in [harness/models.yaml](harness/models.yaml), by tag:

```yaml
models:                 # the default set
  strong: openrouter:deepseek/deepseek-v4.1-flash-1214
  weak: openrouter:deepseek/deepseek-v4.1-flash-1214
  explore: openrouter:deepseek/deepseek-v4.1-flash-1214
  advisor: openrouter:deepseek/deepseek-v4.1-flash-1214

models_openai:          # an alternative, called `openai`
  strong: openrouter:openai/gpt-6.2-sol
  weak: openrouter:openai/gpt-6-luna

models_gemini:          # an alternative, called `gemini`
  strong: openrouter:google/gemini-4-neon
  weak: openrouter:google/gemini-4-hydrogen
```

An agent asks for tags in order of preference. The explorer has `model: [explore, weak]`: it gets the `explore` model, or
`weak` in a set that does not fill `explore`, like `openai` here. The orchestrator has `model: [strong]`. No agent asks for
`advisor` yet. The tags of an agent are in `harness/harness.yaml` (orchestrator) and `harness/subagents/<name>/subagent.yaml`.

Each `models_NAME` you add becomes a choice in the client's model selector and for `--profile NAME`. A set stands alone: what
it leaves out is not taken from `models`. A new tag has to be listed under `models` too, if only with an empty value. The sets
that come with the harness use OpenRouter only; for `anthropic:claude-...` models, called directly, add `ANTHROPIC_API_KEY` to the
file with the keys. Restart the agent after a change (in a client, start it again).

## Use from an ACP client

The agent is a stdio ACP server. In the client, add a custom agent with:

- command: `/absolute/path/to/agent_harness/bin/harness-acp`
- arguments: none

The launcher exists because GUI apps start agents with a minimal `PATH`, where `uv` and `rg`
are often not found. Optional arguments: `--profile anthropic`, `--bundle DIR`.

In the client you get a **mode** selector (`Ask`, `Accept edits`, `Auto`) and a **model**
selector with the sets from `models.yaml`; it changes the orchestrator and subagent models together.

While a turn runs, the client shows the todo list as its plan, how full the orchestrator's context is, and what the session
has cost, subagents and web requests included. A subagent appears as a linked child session where the client supports that
(`clientCapabilities.subagents`). Elsewhere its tool call shows its latest steps, then its result, effort and cost.

Rules for agents in an `AGENTS.md` are given to the orchestrator: the files from the repository's root down to the
session's directory, up to 32,000 characters. In a directory without one, `CLAUDE.md` is read instead. They are read when the session is opened or its mode or model changes.

Shell commands are classified before they run (`read`, `write`, `destructive`, or `unknown`
when the tables cannot tell), and the mode decides what is asked:

| | `Ask` | `Accept edits` | `Auto` |
|---|---|---|---|
| file edits | ask | run | run |
| `read` commands (`grep`, `ls`, `git status`) | run | run | run |
| making and deleting files that can be made again (`rm -rf build`, `rm -r __pycache__`, `rm /tmp/x`) | run | run | run |
| tests, linters and builds (`pytest`, `ruff check`, `npm run build`) | try, then ask | run | run |
| other `write` commands (`mkdir`, `git commit`, `python3 main.py`) | ask | run | run |
| `unknown` commands (`python -c` with `subprocess`, `./script.sh`) | try, then ask | try, then ask | run |
| `destructive` commands (`rm`, `mv data /tmp/x`, `git reset --hard`, a script that calls `os.remove`, a write outside the workspace and `/tmp`) | ask | ask | ask |
| changing what is in `node_modules` or `.venv` other than with a package manager (`rm -rf node_modules`, `sed -i ... .venv/lib/x.py`, a file edit) | ask | ask | ask |
| writing `.git/hooks` or `.git/config`, `git config` | ask | ask | ask |
| commands of a plugin that only look something up at the service (`gh pr view`, `hf models info`) | run | run | run |
| those that change something there, or are not listed (`gh pr merge`, `gh pr view --web`) | ask | ask | ask |
| `curl` that sends something to `localhost` | ask | run | run |
| `curl` that only gets something from a package repository (Maven Central, PyPI, npm, crates.io), where there is a sandbox | ask | run | run |
| other commands known to use the network (`curl` to any other host, `git push`), where there is a sandbox | ask | ask | ask |
| anything that shows a credential (`cat .env`, `echo $API_KEY`, `env`, reading `.env` with a file tool, `cat ~/.kube/config`) or lets other users read one (`chmod 644 .env`), or takes one out of protection (`mv .env notes.txt`) | ask | ask | ask |

In `Ask`, tests, linters and builds are tried first where only files that can be made again stay changed. If they change anything else, or
lack the network, that change is not made and you are asked. On Linux nothing of the attempt is kept; on macOS it is stopped at that point, and caches, build output and files below `/tmp` that it wrote before stay. This needs macOS, or Linux with `bwrap` 0.11 or later; elsewhere you are asked at once.

Files that can be made again are caches (`__pycache__`, `.pytest_cache`, ...) without tracked files, build directories (`build`, `dist`, `target`, ...) that git
ignores with everything in them, by a rule that is committed, and files below `/tmp`. `node_modules` and `.venv` are not among them:
any change there is asked for, except through `npm ci`, `uv sync` and the like. This finds commands whose text names the file, not what a script or `patch` changes.
Symbolic links are followed: a change through a link counts as one of the file it leads to, wherever the link is. Removing or moving a link itself is an ordinary change.
The names are in `commands.yaml`, the rules in [the proposal](proposals/zones_concept.md).

You can change the mode while the agent works. The new mode applies from the model's next answer; calls that it has already
made, and requests that are open, stay in the mode in which they were made.

A request says which part of the command it is about. For `git push` it names the address, and says if that is not `origin` or if an earlier push was refused. "Always allow" remembers the command name
and subcommand (`git commit`) for the session; it is not offered for destructive commands and
credentials. For `kubectl`, `aws`, `gh` and `hf` the name includes the context, profile or repository if the
command gives one (`kubectl --context dev get`), and what deletes or can do anything (`kubectl exec`, `gh api -X POST`) is asked for every
time. For a program that the tables do not know the name is every word up to the first option; if a word follows an option, the command can
only be allowed once. Commands that mask the values (`cut -d= -f1 .env`) are ordinary reads. `read` commands
run in a sandbox where the machine has one, so that a wrong table entry cannot write. The API keys of
the harness itself are not in the shell's environment.

Credentials are also kept out of the conversation wherever they turn up: in a log, a test fixture, or a message you
paste. API keys of the common providers, AWS and GitHub keys, private keys and the values of your own `.env` files are
replaced by a placeholder such as `[credential: openrouter #41db]` before the model gets the text and before it is written to the
trace. The same value has the same placeholder until the harness is restarted. This holds after you have allowed `cat .env` too: the model sees the names and that
a value is there. It cannot write a placeholder into a file or a command, and it cannot send a credential to a website or an MCP server.
The formats are in the section `credentials` of `commands.yaml`. A password without a known format that is in none of these files,
or a key that is encoded, is not recognized. `harness eval` runs without the filter, so that results stay comparable.
Traces from before the filter are cleaned by `harness trace scrub`.

Scripts in the command line (`python3 -c`, `python3 - <<'EOF'`, `node -e`) and `sqlite3 FILE "select ..."` are classified by
their text. One that only computes, reads files and prints is a `read`, and one that writes files whose
paths are all known is a `write`. Anything that is not on the lists in `scripts.yaml` makes it `unknown`, and the request
names the line. A script with a call that is known to delete (`os.remove`, `shutil.rmtree`, `Path.unlink`, `fs.rmSync`) is
`destructive` like `rm`, unless it only deletes temporary files, and a command that it runs (`subprocess.run(["git", "reset", "--hard"])`)
is judged like one in the shell. A script that may show a variable like `API_KEY`
(`print(os.environ["API_KEY"])`, `console.log(process.env)`) is asked for like `echo $API_KEY`; checking that it is set, or how long it is, is not.
This finds the plain cases, not a script that hides what it does. Queries that only read a database of the project are reads; those that read a column which may hold a
credential (`users.password_hash`, `sessions.session_id`) are asked for like `cat .env`. These scripts run in the
sandbox without network, and one that only reads normally cannot write to the workspace. If a script reads a file that its
text does not name (`open(sys.argv[1])` with a variable), the credential files and directories such as `~/.ssh` are closed to it.
Without a sandbox accepted scripts run too, but one that reads such a file is asked for, since nothing can be closed.

Tests and scripts that a mode runs without asking (`npm test` in `accept_edits`) also run in the sandbox: no network
except servers on this machine, no credential files, and writing only to the workspace and `/tmp`. If a test run fails for lack of one of these, you
are asked whether it may run again with it, once or for the session. Which commands get what is in the section `access` of `commands.yaml`.
In `ask` mode a yes lets them write, in the same sandbox; anything more is a second question. Tests, linters and builds are tried before you are asked, as described above.
The build and test tasks of Gradle (`./gradlew build`) run there as well, with a Gradle home of their own for the session: it has your installed
distributions and downloaded dependencies, but not your `gradle.properties` or `init.d`. If a dependency, a plugin or a version of Gradle is missing, you are
asked whether the build may reach the package registries, through the gateway described below.
Python code below `/tmp` (`python3 /tmp/x.py`, the Python of an environment there, `PYTHONPATH=/tmp/stub`) counts as code of the project where there is a sandbox,
and is asked for elsewhere. `pip install` into an environment and `uv pip install` ask for the package registries.
Python code finds the models that `hf download` has put in your Hugging Face cache, and cannot change them.

Commands that install or look up packages (`npm ci`, `pnpm install`, `bun install`, `uv sync`, `npm view`, `npm audit`) run without a question and reach
the package registries through a gateway of the harness, which adds your login for a private registry. The command never sees the login. The gateway only
lets it read, so nothing is published, and it refuses hosts that are not a public registry, a registry in your own settings (`~/.npmrc`,
`~/.bunfig.toml`, `uv.toml`), or on a list of download hosts such as `github.com`. You are asked for any other host by name. If a file of the project
names a login of yours (`_authToken=${CORP_TOKEN}`), you are asked once whether to send it to that host; the answer
is kept in `~/.config/agent-harness/registry-logins.json`. A settings file with a login written out in it is hidden from commands, and
they get a copy without the login; your file is not changed.

`cargo build`, `check`, `clippy`, `doc` and `fetch` first run without a network and with the crates in your `~/.cargo`. If one is missing, they run
again with the registries, without a question. `cargo test`, `run` and `bench` ask first, since they also run the project, and so do
`cargo add` and `cargo update`. Packages are downloaded to your `~/.cargo` by a `cargo fetch` of the harness, which ignores the Cargo settings and the
toolchain path of the project, since those can name programs. The build itself cannot write to `~/.cargo`. If that is not enough, for example because the settings of the
project name another source of packages, the session gets a Cargo home of its own, and Cargo compiles all dependencies again. Logins for private Cargo registries are not supported.

What the harness knows about programs that work with a service elsewhere comes from plugins; `gh` and `hf` have one. Commands that
only look something up run without a question and with the login of the tool, outside the sandbox, and `hf download` does where the
mode allows writes. That holds only for the listed arguments, and if the tool is installed outside the workspace. A run without a
user has no logins and refuses all of them. See "Plugins for command line tools" below.

A command that cannot be classified runs without the sandbox once you approve it. The question says so, and also if the sandbox stopped a
command earlier in the turn, and for lack of what: the agent may be trying another form of the same command.

On macOS a command that cannot be classified is first tried read-only: nothing can be written but a temporary
directory, and there is no network, no credential file and no system service such as the keychain. If it gets by with
that, you are not asked. Otherwise it is stopped at the first thing that is denied, and the request says what that was.
This needs an administrator's account, which can follow the system's log; without it, and on Linux, you are asked first.

Commands get the `PATH` that your login shell sets up in the project's directory, so `node` is the version that a new
terminal has there, whichever version manager selects it. The shell is asked once, when the session starts. Setting
`PATH` to directories that it already contains needs no approval.

Looking at this machine is a read: `lsof`, `ps` without the environment of the programs, and `curl` that gets something from
`localhost`. Where the sandbox cannot serve them (`ps` on macOS, `ps` and `lsof` on Linux) a line that only reads runs outside it,
and any other line with them is asked for, unless all it does besides is a plain write that the mode allows. On Linux a command has a
`localhost` of its own; `curl` gets a way to the ports of this machine that the line names, and to nothing else. This needs `curl` 7.84
or later. With an older one such a line runs outside the sandbox, like one with `ps`.

`curl` is judged by its host. "Always allow" remembers that host, and the method if it sends something (`curl example.com`, `curl POST example.com`).
From a package repository it gets its answer through the gateway, which refuses other hosts, also after a redirect. Options that hide where a
request goes (`-K`, `--proxy`, `--unix-socket`), a variable in the address of another host, and output outside `/tmp` are asked for each time.
The repositories are listed in `commands.yaml`; GitHub is not one of them.

Stopping a program that the agent started (`pkill`, `kill`) is asked for only where writes are; one that it did not start is
always asked about, by name. On Linux nothing that a sandboxed command leaves in the background outlives the command.

In the sandbox on macOS the services of the system are closed as well: the keychain, the clipboard, preferences.

The tables are `commands.yaml`, `scripts.yaml` and `policy.yaml` in `src/agent_harness/permissions/`. Your own
additions go in `~/.config/agent-harness/permissions.yaml` (`commands`, `runners`, `sensitive_columns` as a list of `table.column`, `plugins`, and the
`orchestrator` columns `ask`, `accept_edits`, `auto`); they apply to interactive sessions
only. A change to one of the three tables by the agent is always asked for.

Your configuration, everything in `~/.config/agent-harness/`, is out of reach for the agent: a change is refused in every mode, and the agent
is told to say which lines you would have to add. With `agent_configuration: ask` in `permissions.yaml` it may propose changes, and you
are asked about each one. `permissions.yaml` and `scope.yaml` themselves stay closed, since they hold these settings.

### Declarative permission scope (`scope.yaml`)

Rather than relying only on reactive prompts, you can declare the allowed scope explicitly in `~/.config/agent-harness/scope.yaml` (or pass `--scope FILE` to `harness acp` / `harness run`):

```yaml
schema: 1
environment: local          # local | container
filesystem:
  read_roots: []            # optional explicit extra readable roots
  write_roots: []           # optional extra writable roots beyond the workspace
  cache_mode: session       # session | workspace | tool_scoped
network:
  mode: allowlist           # closed (default) | allowlist
  hosts: [api.example.com]  # HTTPS GET/HEAD allowed through the sandbox gateway
  deny_hosts: []            # hard-blocked hosts (exact or *.domain)
services:
  github:
    repos: ["my-org/my-app"]
    allow_read: true
    allow_write: false
    allow_public: false
  kubernetes:
    contexts: ["staging"]
    namespaces: ["payments"]
    verbs: ["logs", "get", "describe"]
  aws:
    profiles: ["dev-ro"]
    regions: ["eu-central-1"]
    verbs: ["read"]
projects:
  ~/sources/my-app:
    services:
      github:
        repos: ["my-org/my-app"]
```

Three layers compose with strictest-ceiling precedence: optional governance (`/etc/agent-harness/scope.yaml` or `$AGENT_HARNESS_GOVERNANCE_SCOPE`), user defaults plus matching `projects:` entries in `~/.config/agent-harness/scope.yaml`, and an optional workspace `.agent-harness/scope.yaml` that may only narrow (never widen) the scope. Commands inside the declared scope run without prompting; out-of-scope or unscoped host commands produce a single direct one-time approval prompt naming the exact boundary (or a refusal under governance). Inspect or test the effective scope with:

```sh
uv run harness scope show --cwd path/to/repo
uv run harness scope check "kubectl --context staging -n payments logs deploy/api"
```

Sessions are stored, so a chat can be reopened after a restart from
the folder it was started in.

### Container sessions

Use a local Docker image or a rootless Podman image to run shell commands in an isolated
container. The image must already be present in the selected runtime and provide `/bin/sh`
and `sleep`. Container egress also requires `python3` in the image.

```sh
uv run harness run --container-image python:3.12-slim "Inspect the test setup"
uv run harness acp --container-image python:3.12-slim
```

In such a session every path is one of the container, in the shell, in the file tools and in their
results: the checkout is `/workspace`, and `ls` of `/opt` lists the container's `/opt`. The file tools
can read what the shell can, and write to the checkout and to the container's `/tmp`. The code search
tools of the subagents only see the checkout. `/handoffs` and `/history` (results of subagents, and what
a compaction removed) are served by the harness to the file tools and do not exist in the shell.
The client still gets the paths of this machine, so that it can open the files.

By default the container uses the live checkout and has no external route. For a disposable
image-based run, pass `--copy-workspace`. The copy omits Git metadata, recognized credential
files and links that escape the checkout. The harness discards it when the run ends.

Choose the container and any permitted egress hosts in your user scope file. The workspace's
scope can narrow those permissions.

```yaml
schema: 1
environment: container
container:
  runtime: auto
  image: python:3.12-slim
  workdir: /workspace
  limits:
    memory: 4g
    cpus: 2
    pids: 512
    wall_seconds: 3600
network:
  mode: allowlist
  hosts: [pypi.org, files.pythonhosted.org]
  rules:
    pypi.org:
      methods: [GET, HEAD]
      paths: [/simple]
```

The broker gives eligible commands HTTPS access to those exact hosts for the session, including
package installs whose workspace changes the current mode permits. Include the package index
and any artifact or redirect hosts. The broker keeps private registry credentials on the host
and checks each redirect. The shell can reach companion services on an approved internal Compose
network. `curl` to localhost or to one of those services by its name runs without a question in
every mode, also when it sends something. `network.hosts` is for hosts beyond that network, and a
service named in `network.deny_hosts` stays refused. Read-only subagents can only get something.
The same holds for `psql` to such a server, and with companion services for inline Python (`python -c`,
here-documents) that uses a library which may connect. They still ask if the line shows that they do
more: `psql` with `\!`, `\o`, `\copy` or `-f`, or Python that writes a file or starts a program. The
container also allows `pkill`, unless its pattern matches the harness's own processes there (`pkill python`
matches the relay to the egress broker); `setsid` for a command that needs no question, or to start code of the
project; `python -m json.tool` that writes no file; and redirects into the container's own `/tmp`. What
an imported library or module of the project does by itself is not checked, and a statement such as
`DROP TABLE` is not asked about.
The `--network` and `--no-sandbox` flags apply to local execution.

To select an app service, use `--compose-file compose.yml --container-service app` or
`--devcontainer .devcontainer/devcontainer.json`. The runtime checks the image, the network,
and companion services before using them. The harness creates its own execution container so
it can enforce resource limits and remove the entire shell process tree on cancellation.

An isolated Compose file with a top-level `name` starts one named Docker Compose project for
its companion services. Sessions share those services and use individual app containers
under the same project name. The companions stay up between sessions. After closing the
sessions, use `docker compose -f PATH down` when you want to stop the stack. Choose a distinct
project name if your editor already uses the checkout's regular Compose project.

## Long conversations

A conversation is compacted when it reaches 400K tokens, or 80% of the model's context window if that is less. `context` in
`harness/models.yaml` sets this per model; the models that cost more above a certain size have a lower limit there, and a model
whose window is not known gets a warning and is taken to have 200K.

What happens then is set under `compaction` in `harness/harness.yaml`, for every agent, and under the same key for the
orchestrator or in a `subagent.yaml`, for one:

- `summarize` (orchestrator): the agent is reminded once, 20K tokens before. Then the older messages are replaced by all user
  messages word for word (one above 10K tokens keeps its start and end), the todo list, the names of the changed files, and a
  summary that the model writes. The latest messages stay as they are: a tenth of the limit, but at least 20K
  tokens where there is room (40K of 400K, 25K of 250K, 19K of 90K).
- `report` (explorer, worker): it is told four steps (worker: six) before its limit, or 20K tokens before the context limit, to hand in its report.
- `off`: nothing, until a request no longer fits the window.

What was removed is stored as text in `~/.local/state/agent-harness/history/`. The agent learns the path of its file after the
compaction and can search it. The client shows a line when a conversation was compacted. The texts are in `harness/compaction/`; a
subagent can have its own version of a file in `harness/subagents/<name>/compaction/`.

The token limit of a turn (`max_tokens` under `budget`) does not count input that the provider read from its cache.

## Long tasks

After every 80 model calls in a turn the orchestrator is told to update its todo list, to give portions to the worker and reading to
the explorer, to combine calls, and then goes on. A turn ends early only at 400 calls, 4M tokens, $2, or when the agent repeats the same call.
It then says which limit it was; send `continue` to go on with the limits counted anew. The cost limit holds only in a session
with a user: `harness run`, and so a benchmark, ends at calls or tokens. The numbers are under `budget` in
`harness/harness.yaml`, the text is `harness/orchestrator/check_in.md`.

## The worker

For a larger change the orchestrator can hand a self-contained portion to the `worker` subagent: a goal in free text, the files it
may write, and a command that checks the result. It gets the project's `AGENTS.md`, up to 40 model calls, and works on your files
directly. Workers run one after the other. The result names the files that changed and the outcome of the check; the harness finds out
both itself.

- In `ask` mode you are asked once per worker, with its files, check and goal. Its edits in these files are then not asked for. In the
  other modes there is no question.
- The file tools and the sandbox refuse to write anything else in the project, `.git` included. Its shell has no network, and a
  command you would be asked about, such as `rm`, is refused. That holds for the check too.
- Its shell and the check can also write caches (`__pycache__`, `.pytest_cache` and the like) and the usual build directories
  (`build`, `dist`, `target`, ...) in the directories above its files, the latter only where git ignores them with everything in them, so
  name them in `.gitignore`. On Linux a build directory
  has to exist already. A tool that writes elsewhere needs that directory among the files.
- It cannot read `.env`. So that tests do not stop there, `load_dotenv()` does nothing in its shell (`python-dotenv` 1.2 or later). A
  test that needs a value from `.env` fails for the worker; the orchestrator can run it.
- Without a sandbox its shell only reads, and the orchestrator runs the check.

The settings are in `harness/subagents/worker/`. To do without it, take it out of `subagents` in `harness/harness.yaml` and out of
`harness/orchestrator/prompt.md`.

## Plugins for command line tools

A plugin says what the commands of a program do at its service, what kind each argument is, and where the logins are. It cannot allow
anything: what happens with a read or a write is decided by `policy.yaml`, in the rows `remote_read`, `remote_write`,
`remote_unknown` and `remote_destructive`. A command, option or word that is not listed is asked for.

```sh
uv run harness plugin list
uv run harness plugin show gh      # what runs without a question, and with which arguments
uv run harness plugin check        # the examples of each plugin, and hostile variants made from them
```

Your own go in `~/.config/agent-harness/plugins/NAME/`, with two files. `plugin.py` declares the commands:

```python
from agent_harness.plugins import Flag, Login, Text, Tool, opt

fly = Tool("fly", variables=["FLY_*"])             # a line that sets one of these is asked for
fly.logins(files=["~/.fly/config.yml"])

@fly.options                                       # for every command, before or after its name
def common(app: Text = opt("-a"), token: Login = opt("-t")): ...

@fly.read
def machine_list(json: Flag = opt("-j")): ...

@fly.destructive
def machine_destroy(machine: Text, force: Flag = opt()): ...
```

`examples.tsv` has a class, a tab and a command per line (`read	fly machine list`). Every read needs an example, and every option that
makes a command worse needs one with it and one without. Then `uv run harness plugin build fly` runs the declarations once, in the sandbox, checks the result,
stores it as `plugin.json` and shows what runs without a question from now on. Sessions read only that file, and one that does not
fit its declarations or examples stops the session. On a machine without a sandbox, `--no-sandbox` builds a plugin that you wrote or have read.
Kinds of arguments: `src/agent_harness/plugins/__init__.py`, with `plugins/gh/plugin.py` as an example.

In `permissions.yaml`, `plugins: {disabled: [hf]}` switches one off (its logins stay protected) and `plugins: {replace: [gh]}` uses
yours in place of the packaged one. `harness run` and `eval` use the packaged ones only.

## Skills and MCP servers

The agents use the skills in `~/.agents/skills` and in `.agents/skills` of the project, the directories that Codex and Pi read
too. They see each skill's name and description and load the rest when a task matches.

MCP servers have no place that these agents share, so add them here:

```sh
uv run harness mcp add files -- npx -y @modelcontextprotocol/server-filesystem ~/notes
uv run harness mcp add docs --url https://example.com/mcp --bearer-token-env-var DOCS_TOKEN
uv run harness mcp list        # connects, and shows each tool with its class
uv run harness mcp remove docs
```

They are kept in `~/.config/agent-harness/mcp.json`, in the `mcpServers` format of Pi, Claude and Cursor. `${VARIABLE}` in a value is
filled in from the environment or from `~/.config/agent-harness/env`. New servers and skills are there in the next session.

A remote server that wants a sign-in (OAuth) is reported at the first prompt of a session. Sign in once, in the browser of this machine:

```sh
uv run harness mcp add tracker --url https://mcp.example.com/mcp
uv run harness mcp login tracker
uv run harness mcp logout tracker     # deletes the tokens, and has the server revoke them
```

Tokens are refreshed when needed. They are kept unencrypted in `~/.config/agent-harness/oauth/`, readable by you only, and count as a
credential for the agents. If the authorization server does not register clients by itself, `login` says so; register one there and pass
`--oauth-client-id`, `--oauth-issuer` and, if needed, `--oauth-client-secret '${VARIABLE}'` and `--oauth-callback-port` to `mcp add`.

A tool that its server declares read-only runs without a question. The others follow the table above: `write`,
`destructive`, or `unknown` if the server does not say. Subagents only get the read-only ones. Servers run outside the sandbox,
so `harness run` refuses `unknown` and `destructive` tools under `liberal` too.

To opt out, set `skills: false` or `mcp: false`:

| For | In |
|---|---|
| the orchestrator | `orchestrator` in `harness/harness.yaml` |
| all subagents | `subagent_defaults` in `harness/harness.yaml` |
| one subagent | its `subagent.yaml`; takes precedence, so `true` there opts it in again |

The explorer comes with `mcp: false`. Benchmarks (`harness eval`) never use either, so that results do not depend on the machine.

## Benchmark the explorer

```sh
uv run harness eval loc --limit 10            # first 10 tasks of the dev split
uv run harness eval loc --split holdout --repeats 3 --parallel 8
uv run harness eval loc --profile anthropic --limit 10
uv run harness eval loc --resume experiments/<hash>/<run>
```

Each task is a SWE-bench Verified issue. The explorer is asked where the fix should go, and its
cited locations are scored against the files, functions and lines the reference patch changes.
The localization suite searches code without running project tests. It uses local execution
by default. Pass `--container-image IMAGE` to give each task a closed container and a private
read-only checkout copy. For rootless Podman, also pass `--container-runtime podman`.
The first run downloads the dataset and clones the
repositories it needs into `~/.cache/agent-harness/`.

Results go to `experiments/<bundle-hash>/<run>/`: `scores.json`, `summary.md` with failures
grouped by cause, and each task's full trace.

## What is where

| Path | Content |
|---|---|
| `harness/` | The bundle: model sets and prices, prompts, subagent settings, explorer strategies, tool descriptions. Edit these to change behaviour; every run is stamped with the bundle's hash |
| `src/agent_harness/contracts/` | Typed tasks and results |
| `src/agent_harness/runtime/` | Orchestrator, subagent runner, budget and loop guard, compaction, sandbox for shell commands |
| `src/agent_harness/capabilities/` | The user's skills and MCP servers |
| `src/agent_harness/subagents/explorer/` | Explorer: strategy selection, pre-passes, evidence check |
| `src/agent_harness/subagents/worker/` | Worker: which files it may write, which ones changed, the check |
| `src/agent_harness/tools/code_search.py` | The eight search tools |
| `src/agent_harness/tools/web.py` | Web search and page reading through Exa |
| `src/agent_harness/acp/` | ACP server, on top of `deepagents-acp` |
| `src/agent_harness/trace/` | Trace recorder and `trace` commands |
| `src/agent_harness/permissions/` | Permission policy for shell commands: classifier, credential rules, analysis of scripts (`scripts.yaml`), command tables (`commands.yaml`), decisions per mode and subagent profiles (`policy.yaml`) |
| `src/agent_harness/plugins/` | What the declarations of a plugin are written with, `harness plugin`, and the packaged plugins (`gh`, `hf`) |
| `src/agent_harness/eval/` | Benchmark runner, localization suite, experiment store |
| `proposals/` | One file per proposal, holding the reasoning and the state of the work; convention in [proposals/README.md](proposals/README.md) |
| `scripts/proposals_board.py` | Board over the proposals: `--check` lints them, `--serve` shows them on 127.0.0.1:8765, `--html PATH` writes one read-only page |

Traces are written to `~/.local/state/agent-harness/sessions/<session-id>/`: `meta.json`,
`events.jsonl` and, for ACP sessions, `acp.jsonl` with the raw protocol messages.

## Tests

```sh
uv run pytest
```

Tests use scripted models and need no API key or network.

## License

MIT, see `LICENSE`. The dependencies are installed, not copied into this repository, and keep their own licenses: MIT for
DeepAgents, LangChain and LangGraph, Apache 2.0 for the Agent Client Protocol SDK. Two indirect ones (`certifi`, `meteorjson`)
are under the MPL 2.0, which matters to whoever ships them along, for example in a container image.
