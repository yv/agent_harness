---
title: Plugins for infrastructure CLIs
kind: concept
status: draft
created: 2026-12-25
updated: 2026-12-25
related: [shell_permissions_concept.md, skills_mcp_concept.md]
---
# Plugins for infrastructure CLIs

Status: draft, for discussion; nothing is built. The findings about today's behaviour and about `kubectl`, `aws` and `gh`
were tried on 2026-12-25 (section "What was tried"). Decided the same day: plugins
without code (Q1), the order of the first plugins (Q5), and that the fault in "always allow" is fixed first (phase 0, described below, not
built). Q2 to Q4 wait for a decision, and phases 1 to 4 are `open` until then.

## What was asked for

Plugins for a specific infrastructure or environment: Kubernetes, AWS, GitHub. Each brings

- the commands of its CLI that diagnose, use or set up the environment, and text that tells the agent how to work with it;
- the places where the CLI keeps logins, which can expire, have to be made again, or need the user to sign in;
- what its commands do: `kubectl logs` reads, `kubectl exec` depends on what it runs, `aws s3 rm` deletes.

The descriptions should be modular, and the program with all plugins loaded should behave as if their safety properties
had been part of the original design.

## Proposal in short

1. **A plugin states facts, the core decides.** A plugin is data: the arguments of a CLI, what each command does, where the
   logins are, how an expired one looks. It cannot say `allow`. `policy.yaml` stays the only place that does.
2. **One compile step.** All plugins are merged at start into the tables that the classifier, the credential rules and the
   sandbox already use. After that no code knows what a plugin is. `gh` and `hf`, built in today, become the first two
   plugins, and must come out with the same decisions as before.
3. **The class gets a second half: where.** `write` was defined as a change in the workspace, comparable to an edit. A change
   to a cluster is not that. Every effect is therefore either local or remote, and remote has its own rows in the policy.
4. **A plugin knows the tool, an environment names the target.** `kubectl` is the same everywhere; "context `prod-eu`, look but do
   not touch" is the user's. The first can be shipped and shared, the second is a file of the user.
5. **Signing in is the user's act.** The harness recognizes an expired login, says which command renews it, and
   runs the failed read again afterwards. The agent never signs in.

## Where things stand

| | Today | Missing |
|---|---|---|
| Classes | `kubectl` and `aws` are not in the tables, so everything is `unknown`: `kubectl logs` is asked for like `kubectl delete ns` | what the commands do |
| Own login | 20 forms of `gh` and `hf`, listed argument by argument under `own_login` in `commands.yaml` | the same for others, without editing the core |
| Credentials | `~/.kube/config`, `~/.aws/*`, `~/.config/gh/hosts.yml` are on the list | files moved by `KUBECONFIG`, `GH_CONFIG_DIR`, `HF_HOME`; commands that print a login |
| Expired login | the agent sees an error and guesses | recognition, one question, a second try |
| Knowledge | whatever the model remembers | a guide, the user's names for things |

`own_login` left out `kubectl`, `aws`, `gcloud` and `az` for a reason: they can reach other servers, start programs and
print secrets. These three are the test for the design, not details of it.

### What was tried

With the policy on `main` (kubectl 1.38.0, aws 2.44.8 and 1.46.3, gh 2.89.0):

- **"Always allow" is too wide for these tools today.** The name that is remembered is the command and the next word, and a
  global option in front hides that word. After "always allow" for `kubectl -n shop get pods` (offered as `kubectl`),
  `kubectl -n shop delete deployment web` is not asked for. The same for `aws s3 ls` and `aws s3 rm s3://b --recursive` (both
  `aws s3`), and for `gh pr diff 5 --web` and `gh pr merge 5` (both `gh pr`). This is a fault now, whatever becomes of plugins (phase 0).
- **Without a sandbox, `auto` runs `kubectl delete ns shop`** without a question, since `unknown` is allowed there. With one it
  is asked for, because `kubectl` is listed as using the network.
- **`cat $KUBECONFIG` is an ordinary read.** Only the default path is known.
- **`curl localhost:8001/api/v1/secrets` is a read of this machine.** With `kubectl proxy` running it reads the cluster with the user's
  login. What one tool does changes what is true for another.
- **A kubeconfig is a program.** `users[].user.exec` in it starts any command, even for `kubectl get`.
- **The user's configuration can change what a command means.** An alias in `~/.aws/cli/alias` replaces a built-in
  service: with `sts = !echo x`, `aws sts get-caller-identity` runs the shell command, in both versions. A `~/.kube/kuberc`
  can set default options: with `raw=true`, `kubectl config view` prints the token that it otherwise hides; `KUBECTL_KUBERC=false`
  turns that off. `kubectl-get` in the `PATH` and a `gh` alias do not replace a built-in command, but `kubectl-create-foo` adds one.
- **`gh api` is a GET until a field is given** (`-f`), then a POST.
- **AWS publishes what its operations do**, machine-readable: 477 services, about 20,500 operations and 24,000 actions,
  each action marked as writing or not. "Get, List and Describe read" would be wrong for 78 of them. The marks do not cover
  secrets: `GetSecretValue` counts as a read.

Others solve only part of this. Codex rules are prefixes of the command, checked against examples at load
(`match`, `not_match`), a good idea taken over below; but `["gh", "pr", "view"]` does not match `gh pr --repo x view 7`. Claude Code's
rules are patterns on the text; its documentation calls those that constrain arguments fragile, and warns that a rule for `devbox run *`
covers `devbox run rm -rf .`. Neither knows where a command acts.

## Two kinds of files

### A plugin

A directory with three files:

| File | Content | For |
|---|---|---|
| `plugin.yaml` | commands, arguments, logins, sign-in | the core |
| `GUIDE.md` | how to work with the tool: what to look at first, pitfalls | the agent |
| `examples.tsv` | commands with the class each must get | the check at load, and the tests |

```yaml
# kubectl/plugin.yaml, shortened; the notation is a sketch
plugin: kubectl
programs: [kubectl]
tested_with: ["1.38"]

global_options:
  {-n: text, --namespace: text, --context: target, --request-timeout: text,
   --kubeconfig: login, --token: login, --server: server, -s: server, --as: login}

commands:
  logs:     {effect: read, words: text, options: {-c: text, --since: text, --tail: text, -p: flag, -f: endless}}
  get:
    effect: read
    words: text
    options: {-l: text, -A: flag, -o: text, -f: sends, --raw: unknown}
    raise:
      - {if: {word: '(^|,)secrets?([./,]|$)', option: -o, except: [name, wide]}, flag: secret,
         hint: "`kubectl describe secret NAME` shows the keys without the values."}
  apply:    {effect: write, options: {-f: sends, --dry-run: text, --prune: destructive}}
  delete:   {effect: destructive}
  exec:     {runs: remote, after: "--", options: {-c: text, -i: flag}}
  cp:       {transfer: {remote: '^[\w./-]+:'}}
  proxy:    {effect: write, tunnel: true}
  config view: {effect: read, options: {--raw: secret, --minify: flag}}

logins:
  files: ["~/.kube/config"]
  moved_by: {KUBECONFIG: path_list}
  directories: ["~/.kube"]
  in_container: ["/var/run/secrets/*"]

meaning:                       # the user's settings that could change what a command does
  set: {KUBECTL_KUBERC: "false"}
  variables: [KUBECONFIG, KUBECTL_EXTERNAL_DIFF, KUBE_EDITOR]

target:
  option: --context
  current: [kubectl, config, current-context]
  pin: {KUBECONFIG: session_file}

sign_in:
  check: [kubectl, auth, whoami]
  expired: ["You must be logged in to the server", "Unauthorized"]
  renewed_by: {target: exec_plugin}     # the `aws` plugin, for a cluster on EKS
```

### An environment

`~/.config/agent-harness/environments.yaml`, written by the user:

```yaml
environments:
  shop-prod:
    targets: {kubectl: prod-eu, aws: shop-prod}      # a context, a profile
    access: look
    read_as: {kubectl: prod-eu-viewer}               # optional: another login for reads
    notes: Payments run in namespace `pay`. Deployments go through Argo, never `kubectl apply`.
  local:
    targets: {kubectl: "kind-*"}
    access: work
```

| `access` | Remote reads | Remote writes | Remote deletes |
|---|---|---|---|
| `closed` | refused | refused | refused |
| `look` | run | refused, with the reason | refused |
| `ask` (default) | run | asked | asked |
| `work` | run | like local writes in this mode | asked |

The notes go to the agent with the guide. A repository can say in its `AGENTS.md` which environment it belongs to; that is
text, and gives nothing.

## Classes for things that are elsewhere

An effect gets a place, `local` or `remote`. What stays the same: `read` < `write` < `unknown` < `destructive`, the strictest part
decides, and flags are separate. New rows in `policy.yaml`, before the environment's `access` is applied:

| Class | `ask` | `accept_edits` | `auto` | `strict` | `liberal` |
|---|---|---|---|---|---|
| remote `read` | allow | allow | allow | refuse | refuse |
| remote `write` | ask | ask | ask (Q2) | refuse | refuse |
| remote `unknown` | ask | ask | ask | refuse | refuse |
| remote `destructive` | ask | ask | ask | refuse | refuse |

- **`accept_edits` does not cover remote writes.** The user accepted edits that git can take back.
- **`liberal` decides like `strict`**, as for MCP servers: it relies on the sandbox to bound the loss, and the sandbox does not hold
  a cluster. A headless run also has no logins today, and that stays.
- **`destructive` remotely** is what loses data or takes something away that others use: delete, drain, `--force`, `--prune`, and changes of
  who may do what. A rollout or a new scale is a `write`.
- **Unlisted is `unknown`**: a command, an option, and a word that does not have the listed form. That is the rule of `own_login`
  today, stricter than that of `commands` (which lists the options that raise a class), because a wrong read cannot be held by a sandbox here.
- **"Always allow"** remembers the whole path of the command *and* the environment: `kubectl rollout restart` in `local`.

### Kinds of arguments

What a plugin can say about an argument is a fixed list. Each kind is implemented once, in the core, with everything the core
knows about it; this is where the safety properties live. `flag`, `text`, `repo`, `path` and `jq` exist already.

| Kind | Meaning | What the core does with it |
|---|---|---|
| `flag`, `text`, `repo`, `jq` | as in `own_login` | nothing, or a check of the form |
| `path` | written to on this machine | workspace, `/tmp`, policy files and git hooks, as for `cp` |
| `sends` | a local file that goes to the service | the credential rule, as for `curl -d @FILE`; an address instead of a file is `unknown` |
| `target` | which environment | looks it up in `environments.yaml` |
| `server`, `login` | another server, or another identity | `unknown`: it is not the environment that was judged |
| `code` | a program started on this machine | `unknown` |
| `runs: remote` | the rest is a command line that runs elsewhere | next section |
| `transfer` | source and destination, one of them remote | up: `sends` and a remote write; down: a remote read and `path`; between two remotes: a remote write |
| `http` | a method and fields, as in `gh api` | GET reads, DELETE is destructive, others write; a field without a method is a POST; GraphQL reads only as a literal query without a mutation |
| `endless` | does not end by itself (`logs -f`) | told to the agent, with the form that ends |
| `tunnel` | opens a way from this machine to the service | from then on `curl localhost` is no longer a local read in this session |

A command that does not fit stays out of the plugin and is asked for. If that happens often, the core gets a new kind, with
its tests, and every plugin can use it. `gh api` and `glab api`, or `aws s3 cp`, `kubectl cp` and `scp`, share theirs.

### Commands that run elsewhere

`kubectl exec web-1 -- cat /etc/nginx/nginx.conf` is a read, `-- rm -rf /data` is not. The classifier already takes command
lines apart that are inside others (`bash -c`, `find -exec`). Here it does so with another idea of where it is:

- The tables for standard tools hold. The workspace, `/tmp` and the project's runners do not: no path there is "inside", and `pytest` is
  `unknown`, because its code is not what the agent may edit.
- The result is remote: `ls` a remote read, `touch x` a remote write, `sh -c 'a && b'` the strictest of its parts. No command, or a
  shell with `-i`, is `unknown`.
- `env` and `cat /var/run/secrets/...` set `secret`, as at home.
- What the local shell does stays local: in `kubectl exec p -- cat x > y` the redirect writes to the workspace.

`docker exec`, `ssh HOST CMD` and `aws ssm start-session` are the same kind.

### Large tools

`aws` cannot be written by hand. A script (`scripts/`, run by a person, result committed) makes the table from the published
service reference: an operation gets the strictest class of the actions it needs; a change of permissions, and `Delete*`,
`Terminate*` and the like, are `destructive`; an operation without a mapping (795 now) is `unknown`. What the reference cannot say is by hand: operations that
return secrets (`get-secret-value`, `get-parameter --with-decryption`, `get-session-token`, `ecr get-login-password`), `--endpoint-url` as `server`,
`file://` as `sends`, and `aws s3`, which is not an operation but a program of its own.

## Which target

The class says what a command does, the target says to whom. Often the line does not name it: `kubectl get pods` goes to the
current context, which another terminal can change between the question and the answer.

- **Pinned per session.** At the start of a session the harness reads the current target and gives the shell its own copy. For `kubectl` that is
  a session file in front of the user's in `KUBECONFIG`; tried: the agent's `use-context` changes only the session file, and a
  change by the user elsewhere does not move the agent. For `aws` it is `AWS_PROFILE`, for `gh` `GH_HOST`.
- **Named in every question**: "`kubectl delete deployment web` deletes in **shop-prod** (context `prod-eu`)".
- **A target that no environment names** is asked about once per session, before the first read: "Look at `prod-eu` in this session?" (Q3).
- **`read_as`** is the second line. A table can be wrong; a login that may only read cannot. If an environment has one, reads use it, and a wrong
  guess ends in "Forbidden". That is the role the sandbox has for local commands. The guide of each plugin says how to make such a login.

## Logins

**Protected.** The `logins` of all plugins are added to the list that the permission questions and the sandbox share. New: the files are
looked up where the variables in `moved_by` point when the session starts. The variables also count as ones that change what
a command means, so `KUBECONFIG=./k kubectl get pods` is `unknown`; that also covers a kubeconfig in the workspace that starts a program.

**Commands that print a login** (`gh auth token`, `kubectl config view --raw`, `aws configure export-credentials`) have the flag `secret`
like `cat` on the file.

**Settings that change what commands mean** are under `meaning`: a variable that turns them off, or a file in which the core
looks for a name that hides a built-in command. Such a command is then `unknown`.

**Who gets the login.** As now: a line whose only remote parts are listed runs outside the sandbox, with the program from outside the
workspace. Everything else runs without logins.

### When a login has expired

1. A command fails (exit status not 0) and its output has a text from `expired`.
2. The harness runs the plugin's `check`. This settles it: the text alone could come from a log that the command printed.
3. If the check fails too, the user gets one question: "The sign-in for **shop-prod** (AWS profile `shop-prod`) has expired.
   Run `aws sso login --profile shop-prod`", with "Done, go on" and "Go on without it". The words come from the plugin and the environment, never from the
   output.
4. After "Done" the check runs again. A line that only reads is repeated. For any other, the agent is told that the login works
   again and that the command may have had an effect.
5. After "Go on without it" the environment counts as closed for the session, so the agent does not try ten more times.

Logins depend on each other: a cluster on EKS asks `aws` for its token. `renewed_by` names the other plugin, and the question is
then about that one. Commands that sign in or out (`gh auth login`, `aws configure`) are always asked for and never remembered. A headless
run stops using the environment and says why, as with MCP servers.

## Knowledge for the agent

`GUIDE.md` is offered through `read_skill`, like a skill, if the program is installed. Its description is one line in the prompt; the rest is
read when needed, with the environment's notes and the current target on top. A guide holds what the model does not know by itself: which reads run
without a question and in which form (`--since`, not `-f`), which order to look in, how to set something up and what needs the user. Setting up has no rules
of its own: its commands are classified like all others.

`harness env check [NAME]` runs each plugin's read-only checks for the user: program found, version among the tested ones, login valid, target reached.

## As if it had been designed in

What this means, as rules that a test can hold:

1. **No names in the core.** After phase 1 no code of the permission system mentions `gh`, `hf` or another plugin's program.
2. **The same decisions.** With `gh` and `hf` as plugins, every line of the corpus and of the recorded sessions gets the decision it had before, except
   where this text says otherwise.
3. **Order does not matter, and a plugin never loosens anything outside itself.** Lists of logins and variables are united. A
   program belongs to exactly one plugin or to the core; two claims stop the start. Test: load all plugins in random orders and
   subsets, and compare the decisions for all examples of the others.
4. **Every plugin passes the same hostile tests**, generated from its own examples: take each command that runs without a question and add an unlisted option, a
   variable, a substitution, a redirect to a policy file, `KUBECONFIG=x` in front, `; rm -rf ~` behind. None may still run
   without a question. The author of a plugin does not write these.
5. **Examples are required.** Every `read` needs one, and every `raise` one on each side. They are checked when the plugin is loaded.
6. **Failure closes.** A plugin that does not validate stops the session with the entry named, like the user's policy file today. Switching a plugin off removes
   its guide and its reads, but its logins stay protected.
7. **One record.** The policy hash covers plugins and environments, and a `permission` event names the environment.

## Who may bring a plugin

A plugin's `effect: read` is a silent allow, so it is policy, not content. Packaged plugins come with a commit; the user's are in
`~/.config/agent-harness/plugins/`. Both, and `environments.yaml`, are protected paths. A repository cannot bring one, for the same reason that it cannot bring an MCP
server. `harness plugin list | check | show` shows what runs without a question, so that a plugin from somebody else can be read before it is used. A plugin
may replace a packaged one only if the user names it in the configuration.

## Limits

- The tables describe versions. A new release can add an option (then `unknown`) or change what an old one does (not noticed). `tested_with`
  gives a warning, not protection.
- `kubectl exec POD -- ls` trusts the `ls` in that image.
- A read can have an effect: a GET on `nodes/proxy` can run commands in a pod, which is why `--raw` is not a read. A webhook or an API gateway can
  do the same out of sight.
- Secrets in places that do not say so are shown: a password in a ConfigMap, in a pod's `env`, in a log.
- What the agent reads goes to the model provider, customer data in production logs included. `closed` is the answer to that, not a filter.
- Logs and issues are written by others and reach the model, as with web fetch. Remote writes are asked for partly for that reason.
- A script in the workspace that calls `kubectl` is not taken apart. It runs in the sandbox without logins, or outside after a question.

## Questions

### Q1: Data only, or also Python in plugins [done]

Decided 2026-12-25: try to do without code. `gh api`, `kubectl exec` and `aws s3 cp` are what will show whether that holds; if one of them
cannot be described, that comes back as a question, not as a hook for code.

The reasons: A plugin in Python could express anything, but nobody could check what it does, the tests under "As if it had been designed in" would
not hold for it, and it would run inside the harness, next to the provider keys. The price: a new kind of argument needs a change to the core.

### Q2: Remote writes in `auto` [open]

Recommended: ask, unless the environment is `work`. `auto` already asks for `git push` and `gh pr merge` where there is a sandbox. The other way, `auto`
runs them and `look` is what protects production, needs fewer settings but depends on the user having written the file.

### Q3: Reads from a target that no environment names [open]

Recommended: ask once per target and session, then reads run. For `gh` on github.com nothing changes: reads run at once, as today. The alternatives are to
let all reads run, or to ask for each.

### Q4: Who starts the sign-in [open]

Recommended: first only show the command, for the user to run in a terminal. Later the harness could start it after a click, outside the
sandbox, with the command from the plugin and the target from the environment, and show the address and code it prints. That is more comfortable, and it is one more thing
that runs with all rights.

### Q5: Which plugins come first [done]

Decided 2026-12-25: `gh` and `hf` (they exist, so the design can be measured against them), then `kubectl` (targets, `exec`, secrets, expiry through another tool), then
`aws` (size, generated table). `docker`, `gcloud`, `az`, `terraform` and `ssh` later.

## Phases

### Phase 0: "always allow" for tools with subcommands [todo]

Independent of the rest, agreed on 2026-12-25 to come first. Not built yet.

**The cause.** An answer is remembered under a name made by `_command_key`: for a program that is not in the tables, the program and the next
word, or the program alone if the next word is an option. So the name says less than the user saw, and later lines match it that they did not see.

**The rule.** "Always allow" covers a later line only if its name is the same, and there is a name only where it holds everything that decides what the
command does. Otherwise the option is not offered, and "allow once" is what remains.

- **Without knowledge of the program:** the name is all plain words up to the first option. If a plain word follows an option, there is no
  name, since it could be the option's value or the real subcommand. `fly machine list` is remembered as that, and does not cover `fly machine destroy`.
- **For `kubectl`, `aws` and `gh`, a small table** says how many words the subcommand has, which options take a value, which options choose the target
  or the login (they become part of the name), and which commands are never remembered: those that delete, and those that can do
  anything (`kubectl exec`, `gh api`).

| Allowed with "always" | Remembered today | Remembered after the fix | Asked again |
|---|---|---|---|
| `kubectl -n shop get pods` | `kubectl` | `kubectl get` | `kubectl -n shop delete deployment web`; `kubectl --context prod get pods` |
| `kubectl --context dev get pods` | `kubectl` | `kubectl --context dev get` | `kubectl get pods`, the same with another context |
| `aws s3 ls` | `aws s3` | `aws s3 ls` | `aws s3 rm s3://b --recursive`, `aws --profile prod s3 ls` |
| `gh pr diff 5 --web` | `gh pr` | `gh pr diff` | `gh pr merge 5` |
| `kubectl delete pod x`, `kubectl exec ...`, `gh api ...`, `aws s3 rm ...` | `kubectl delete`, `kubectl exec`, `gh api`, `aws s3` | not offered | every time |

**Two uses of the name are separated.** The same name also tells that a command uses the network, which is why `auto` asks for `kubectl` where there is a sandbox. That
use keeps the wide name: a line without a name to remember must not count as one without network.

**What it does not do.** Classes stay as they are, so without a sandbox `auto` still runs `kubectl delete` unasked, until phase 2. `kubectl get` once allowed covers
`kubectl get secret -o yaml` in the same context; the `secret` flag for that comes with the plugin. The price is more questions, for
tools that are not in the small table and take options before their words.

- [ ] [todo] separate the remembered name from the one for the network
- [ ] [todo] the rule for unknown programs, and the table for `kubectl`, `aws` and `gh`, which phases 1, 2 and 4 replace with the plugins
- [ ] [todo] tests: each row of the table above in a session, with and without a sandbox; what `auto` asks for is unchanged

### Phase 1: the format, with `gh` and `hf` [open]

- [ ] [open] loader, validation, compile step into `Tables`, `AccessRules` and `CredentialRules`; examples checked at load
- [ ] [open] place of an effect, remote rows in `policy.yaml`, options before the subcommand, the kinds `sends`, `server`, `login`, `http`
- [ ] [open] `gh` and `hf` moved out of `commands.yaml`; comparison of all decisions before and after
- [ ] [open] tests for order, ownership, and the generated hostile variants
- [ ] [open] `harness plugin list | check | show`

### Phase 2: `kubectl` and environments [open]

- [ ] [open] `environments.yaml`, `access`, target in questions, keys and trace; pinning per session
- [ ] [open] `runs: remote`, `transfer`, `tunnel`; files moved by variables
- [ ] [open] guide through `read_skill`, with notes; `harness env check`
- [ ] [open] tried against a local cluster (`kind`), with a context that may only read

### Phase 3: expired logins [open]

- [ ] [open] recognition, check, question, second run of reads; dependence on another plugin
- [ ] [open] tested with a scripted CLI that expires, then with a real `gh` and `aws sso` sign-in

### Phase 4: `aws` [open]

- [ ] [open] script for the table from the service reference; list of operations that return secrets, by hand
- [ ] [open] `aws s3`, aliases that hide a service, `read_as` with a read-only profile

### Later [open]

- [ ] [open] the harness starts the sign-in (Q4)
- [ ] [open] a subagent that diagnoses an environment, with remote reads only
- [ ] [open] MCP servers as part of an environment, so that `look` holds for them too

## Sources

- Codex rules: <https://developers.openai.com/codex/rules>
- Claude Code permissions: <https://code.claude.com/docs/en/permissions>
- AWS service reference: <https://docs.aws.amazon.com/service-authorization/latest/reference/service-reference.html>
- `aws sso login`: <https://docs.aws.amazon.com/cli/latest/reference/sso/login.html>
- GET on `nodes/proxy`: <https://horizon3.ai/attack-research/when-read-only-isnt-k8s-nodes-proxy-get-to-rce/>
