---
title: Plugins for infrastructure CLIs
kind: concept
status: active
created: 2026-12-25
updated: 2026-12-25
related: [shell_permissions_concept.md, skills_mcp_concept.md]
---
# Plugins for infrastructure CLIs

Status: agreed on 2026-12-25. Phase 1, the format with `gh` and `hf` as the first plugins, is built and waits for review; phases 2 to 4 are not started. The findings about today's behaviour and about `kubectl`, `aws` and `gh`
were tried on 2026-12-25 (section "What was tried"), and so was a throwaway prototype of the plugin format. Decided the same day: how careful to be
depends on the environment (Q2), first reads of an unknown target (Q3), who signs in (Q4), the order of the plugins (Q5), and that the
fault in "always allow" is fixed first (phase 0, done). Plugins are written as
declarations in Python and built into data (Q1). All five questions are decided.

## What was asked for

Plugins for a specific infrastructure or environment: Kubernetes, AWS, GitHub. Each brings

- the commands of its CLI that diagnose, use or set up the environment, and text that tells the agent how to work with it;
- the places where the CLI keeps logins, which can expire, have to be made again, or need the user to sign in;
- what its commands do: `kubectl logs` reads, `kubectl exec` depends on what it runs, `aws s3 rm` deletes.

The descriptions should be modular, and the program with all plugins loaded should behave as if their safety properties
had been part of the original design.

## Proposal in short

1. **A plugin states facts, the core decides.** It declares the arguments of a CLI, what each command does, where the
   logins are, how an expired one looks. It is written in Python and built into plain data; none of its code runs when a command is judged. It cannot say `allow`. `policy.yaml` stays the only place that does.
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
| `plugin.py` | commands, arguments, logins, sign-in, as declarations | the core |
| `GUIDE.md` | how to work with the tool: what to look at first, pitfalls | the agent |
| `examples.tsv` | commands with the class each must get | the check at load, and the tests |

```python
# kubectl/plugin.py, shortened; the commands ran in the prototype, the rest is a sketch
kubectl = Tool("kubectl", tested_with=["1.38"])

@kubectl.options                                    # accepted before and after every command
def common(namespace: Text = opt("-n"), context: Target = opt(), kubeconfig: Login = opt(),
           token: Login = opt(), as_: Login = opt(), server: Server = opt("-s")): ...

VALUES = when("output") & ~when("output", r"^(name|wide)$")

@kubectl.read(secret=when("what", r"(^|,)secrets?([./,]|$)") & VALUES)
def get(*what: Text, selector: Text = opt("-l"), output: Text = opt("-o"), all_namespaces: Flag = opt("-A")):
    """`kubectl describe secret NAME` shows the keys without the values."""

@kubectl.read
def logs(*pod: Text, container: Text = opt("-c"), since: Text = opt(), tail: Text = opt(), follow: Endless = opt("-f")):
    """Use --since or --tail; -f does not end."""

@kubectl.destructive
def delete(*what: Text, selector: Text = opt("-l")): ...

@kubectl.runs_remote(after="--")
def exec(pod: Text, container: Text = opt("-c"), stdin: Flag = opt("-i")): ...

kubectl.logins(files=["~/.kube/config"], moved_by={"KUBECONFIG": "path_list"}, in_container=["/var/run/secrets/*"])
kubectl.meaning(set={"KUBECTL_KUBERC": "false"}, variables=["KUBECONFIG", "KUBECTL_EXTERNAL_DIFF"])
kubectl.target(option="context", current="kubectl config current-context", pin={"KUBECONFIG": "session_file"})
kubectl.sign_in(check="kubectl auth whoami", expired=["You must be logged in to the server"], renewed_by="exec_plugin")
```

The signature is the list of arguments, the annotation says what kind each is, the decorator gives the effect, and the docstring is the hint that the agent
gets with a refusal. An option that is not in the signature is unlisted.

**Built, not called.** `harness plugin build` runs `plugin.py` once, in the sandbox, without network, logins or the harness's keys, and writes the
result as data. A session loads only that. So:

- The functions have no body. One with anything but a docstring or `...` is an error, since an `if` in it would look like a rule and do nothing. A
  condition is a value (`when(...) & ~when(...)`) and ends up in the data, where `harness plugin show` and the tests can see it.
- What a plugin may say is still the fixed list of kinds below. Python makes it shorter to write, not more powerful.
- A plugin can be made by a program: a loop over a list of operations calls `tool.command(...)` for each ("Large tools").

### An environment

`~/.config/agent-harness/environments.yaml`, written by the user:

```yaml
environments:
  production:
    targets: {kubectl: {context: prod-eu}, aws: {profile: shop-prod}}
    access: look
    read_as: {kubectl: {context: prod-eu-viewer}}    # optional: another login for reads
    notes: Payments run in namespace `pay`. Deployments go through Argo, never `kubectl apply`.
  staging:
    targets: {kubectl: {context: staging}, aws: {profile: shop-staging}}
    access: work
  scratch:
    targets: {kubectl: {context: staging, namespace: "test-*"}}
    access: throwaway
```

What an environment is worth decides how careful to be, so the levels follow that (Q2):

| `access` | For | Remote reads | Remote writes | Unknown programs in a pod | Remote deletes |
|---|---|---|---|---|---|
| `closed` | nothing to see here | refused | refused | refused | refused |
| `look` | production | run | refused, with the reason | refused | refused |
| `ask` (default) | not said | run | asked | asked | asked |
| `work` | staging | run | like local writes: asked in `ask`, run in `accept_edits` and `auto` | asked | asked |
| `throwaway` | a pod or namespace made for testing | run | like local writes | like local writes | like local writes |

- **`look` holds in every mode**, `auto` included, and a question cannot override it: the way to change production is to change the file.
- **The narrowest target counts.** `scratch` above is part of the cluster that `staging` names. A command belongs to it only if the line, or the pinned
  target, names the namespace, and all it names lives in one. `delete ns`, `delete pv`, `-A`, and `apply -f`, whose file can hold objects of the whole
  cluster, belong to `staging`.
- **`throwaway` does not cover** the flag `secret`, or an argument that is unlisted or names another server or login: with those it is not known that the
  command stays there.
- **What the agent made itself** (a pod it started in `staging`) could count as `throwaway` for the session, as with programs it started (`pkill`). That needs a
  record of what was created, and comes later.

The notes go to the agent with the guide. A repository can say in its `AGENTS.md` which environment it belongs to; that is
text, and gives nothing.

## Classes for things that are elsewhere

An effect gets a place, `local` or `remote`. What stays the same: `read` < `write` < `unknown` < `destructive`, the strictest part
decides, and flags are separate. New rows in `policy.yaml`, for a
target with the default `ask`; the other levels are in the table above:

| Class | `ask` | `accept_edits` | `auto` | `strict` | `liberal` |
|---|---|---|---|---|---|
| remote `read` | allow | allow | allow | refuse | refuse |
| remote `write` | ask | ask | ask | refuse | refuse |
| remote `unknown` | ask | ask | ask | refuse | refuse |
| remote `destructive` | ask | ask | ask | refuse | refuse |

- **`accept_edits` covers remote writes only in `work` and `throwaway`.** The user accepted edits that git can take back, and says in the file where
  more than that is meant.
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

`aws` cannot be written by hand, and does not have to be:

```python
aws = Tool("aws")
MISSING = {"ecr get-authorization-token"}                  # by hand: not marked as sensitive by AWS

for op in operations("operations.json.gz"):                # snapshot, made by a script and committed
    aws.command(op.name, op.effect, options=op.options, secret=op.sensitive or op.name in MISSING)

@aws.destructive
def s3_rm(*uri: Text, recursive: Flag = opt()): ...        # `aws s3` is a program of its own
```

The snapshot joins two published sources. The service reference says what an operation does: it gets the strictest class of the actions it needs; a change of permissions,
and `Delete*`, `Terminate*` and the like, are `destructive`; without a mapping it is `unknown`. The models in the AWS CLI say which options it has and which
fields of its answer are sensitive.

Tried in the prototype with aws 2.44.8: 20,954 operations, of which 8,773 read, 8,327 write, 3,051 destroy and 803 are unknown. 1,224 of the reads return something
marked as sensitive, among them `get-secret-value`, `ssm get-parameter` and `sts get-session-token`. The marks are a start, not the truth: `ecr get-authorization-token` is not
marked, and `rds describe-db-instances` is, for a password that it does not show. The plugin is about 20 lines, the snapshot 340 KB compressed, and loading takes 0.1 s.

## Which target

The class says what a command does, the target says to whom. Often the line does not name it: `kubectl get pods` goes to the
current context, which another terminal can change between the question and the answer.

- **Pinned per session.** At the start of a session the harness reads the current target and gives the shell its own copy. For `kubectl` that is
  a session file in front of the user's in `KUBECONFIG`; tried: the agent's `use-context` changes only the session file, and a
  change by the user elsewhere does not move the agent. For `aws` it is `AWS_PROFILE`, for `gh` `GH_HOST`.
- **Named in every question**: "`kubectl delete deployment web` deletes in **staging** (context `staging`)".
- **A target that no environment names** is asked about once per session, before the first read: "Look at `prod-eu` in this session?" (Q3). After that it counts as `ask`.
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
3. If the check fails too, the user gets one question: "The sign-in for **production** (AWS profile `shop-prod`) has expired.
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
2. **No code at decision time.** A session loads built data. What `harness plugin show` prints is all there is.
3. **The same decisions.** With `gh` and `hf` as plugins, every line of the corpus and of the recorded sessions gets the decision it had before, except
   where this text says otherwise.
4. **Order does not matter, and a plugin never loosens anything outside itself.** Lists of logins and variables are united. A
   program belongs to exactly one plugin or to the core; two claims stop the start. Test: load all plugins in random orders and
   subsets, and compare the decisions for all examples of the others.
5. **Every plugin passes the same hostile tests**, generated from its own examples: take each command that runs without a question and add an unlisted option, a
   variable, a substitution, a redirect to a policy file, `KUBECONFIG=x` in front, `; rm -rf ~` behind. None may still run
   without a question. The author of a plugin does not write these.
6. **Examples are required.** Every `read` needs one, and every `raise` one on each side. They are checked when the plugin is loaded.
7. **Failure closes.** A plugin that does not validate stops the session with the entry named, like the user's policy file today. Switching a plugin off removes
   its guide and its reads, but its logins stay protected.
8. **One record.** The policy hash covers plugins and environments, and a `permission` event names the environment.

## Who may bring a plugin

A plugin's `effect: read` is a silent allow, so it is policy, not content. Packaged plugins come with a commit; the user's are in
`~/.config/agent-harness/plugins/`. Both, and `environments.yaml`, are protected paths. A repository cannot bring one, for the same reason that it cannot bring an MCP
server. `harness plugin list | check | show` shows what runs without a question, so that a plugin from somebody else can be read before it is used. A plugin that has changed is
built again, and the user sees which commands run without a question that did not before. A plugin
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

### Q1: How a plugin is written [done]

Decided 2026-12-25: declarations in Python, built into data (the middle column).

First decided for data only, in YAML; then the user asked whether a DSL with decorators would be cleaner, and allow `aws` to be done by program (2026-12-25).
It does both. The same commands were written both ways:

| | YAML | Declarations in Python, built into data | Python called for each command |
|---|---|---|---|
| Reads like | a schema of our own | the signature of the command | the signature, with logic in it |
| `aws`, 20,954 operations | a script beside it writes the YAML | a loop in the plugin | a loop, or logic on the name |
| Mistakes found by | our own validation | editor, type checker, our validation | editor, type checker |
| Can be shown and tested as a whole | yes | yes, the result is data | no, only tried with examples |
| Runs foreign code | no | once, at build, in the sandbox | for each command, next to the provider keys |

It keeps what the decision for data was about, that no code decides about a command, and gives up only that the source file is data as well. The
price is a build step, and that somebody could expect function bodies to work, which the build refuses.

### Q2: Remote writes in `auto` [done]

Decided 2026-12-25: it depends on the environment. Something set up for a test is free, staging can be changed when writes are on, production can be read but not
touched. These are the levels `throwaway`, `work` and `look`. A target of which nothing is said is asked about.

### Q3: Reads from a target that no environment names [done]

Decided 2026-12-25: asked once per target and session, then reads run. For `gh` on github.com nothing changes: reads run at once.

### Q4: Who starts the sign-in [done]

Decided 2026-12-25: at first the harness only shows the command, for the user to run in a terminal. Later it could start it after a click, outside the
sandbox, with the command from the plugin and the target from the environment, and show the address and code it prints.

### Q5: Which plugins come first [done]

Decided 2026-12-25: `gh` and `hf` (they exist, so the design can be measured against them), then `kubectl` (targets, `exec`, secrets, expiry through another tool), then
`aws` (size, generated table). `docker`, `gcloud`, `az`, `terraform` and `ssh` later.

## Phases

### Phase 0: "always allow" for tools with subcommands [done]

Independent of the rest, agreed on 2026-12-25 to come first. Built the same day and merged as pull request #8, with `hf` in the
small table as well.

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

- [x] separate the remembered name from the one for the network
- [x] the rule for unknown programs, and the table for `kubectl`, `aws` and `gh`, which phases 1, 2 and 4 replace with the plugins
- [x] tests: each row of the table above in a session, with and without a sandbox; what `auto` asks for is unchanged

### Phase 1: the format, with `gh` and `hf` [review]

- [ ] [review] declarations, `harness plugin build` in the sandbox, loader, validation, compile step into `Tables`, `AccessRules` and `CredentialRules`; examples checked at load
- [ ] [review] place of an effect, remote rows in `policy.yaml`, options before the subcommand, the kinds `sends`, `server`, `login`, `http`
- [ ] [review] `gh` and `hf` moved out of `commands.yaml`; comparison of all decisions before and after
- [ ] [review] tests for order, ownership, and the generated hostile variants
- [ ] [review] `harness plugin list | check | show`

As built (2026-12-25): `plugins/__init__.py` (what declarations are written with), `plugins/build.py`, `plugins/command.py`, `plugins/gh`, `plugins/hf`;
in the permission system `remote.py` (the kinds of arguments, and what a command does), `plugins.py` (loading and merging) and `examples.py`
(examples and hostile variants); `tests/test_plugins.py`.

**The comparison.** 2,293 commands (the corpus, a recorded session, every `gh` subcommand, and variants of the `gh` and `hf` commands) were
decided before and after, in the five settings, with and without a sandbox. Nothing changed for a line without `gh` or `hf`. For lines with them:

| | Before | Now | Why |
|---|---|---|---|
| With a sandbox | | | |
| `gh api` as a GET, or as a GraphQL query without a mutation | asked | runs | the kind `http` |
| `gh -R a/b pr view 12` | asked | runs | options before the subcommand |
| `gh pr view --help` and the like | asked | runs | it only prints |
| `gh` inside `bash -c` or behind `xargs`, in `auto` | ran in the sandbox, where it fails | asked | the inner command is seen |
| Without one | | | |
| the reads, and `hf download` where writes are allowed | asked in `ask` and `accept_edits` | run | the row for remote reads |
| everything else with these programs, in `auto` | ran | asked | the rows for remote writes and unknown commands |
| Without a user | | | |
| all of them, in `liberal` | ran in the sandbox, without network and login | refused | `liberal` decides like `strict` |

"Always allow" remembers the listed commands as before, also those that nobody has judged yet (`gh search issues`). It is no longer offered with an option
that is not listed, with `--token` or `--endpoint`, or with `--help` on a command that is not listed.

Different from the text above, or decided while building:

- **A command can act in two places.** `hf download` reads there and writes here (`writes_here`, and any `Saves` argument); both rows have to allow it.
- **A line that sets any variable** makes a remote command `unknown`, not only one of the plugin's own (`HTTPS_PROXY`, `PAGER`).
- **A shown login stays asked for behind a pipe or a redirect** (`gh auth token > x`), unlike `cat .env | wc -l`.
- **`unknown` can be declared**, for commands that are known by name and not judged. 31 of `gh` are; `gh search` and `gh label list` look like reads.
- **Where nothing sandboxes**, `harness plugin build` refuses, and `--no-sandbox` is the user's word for it.
- **The hostile variants found a fault while this was built:** after `alias hf=x`, a download to a directory still ran in `auto`.

- **The tests with a sandbox found a second one:** what the user had approved stayed inside the sandbox, without network and login, if it only read
  on this machine.

**Tested on macOS** (2026-12-25, macOS 27.3, Seatbelt): the full test suite passes, and building `gh` and `hf` in the sandbox gives the committed
`plugin.json` byte for byte. Declarations could not write outside their copy, use the network, look up a name, signal the harness or read the logins in
the home directory; without the sandbox the same declarations could. A process that `plugin.py` leaves behind outlives the build there, still confined.
Not settled: whether declarations can reach the keychain. The profile does not allow its service, but the attempt to show it had no working control.

**Against the real services** (same day and machine) only reads were run, in sessions in `ask`, `accept_edits` and `auto`: `gh pr view`, `gh pr list` and
`hf models info` ran without a question, `gh` with its login in the keychain. Commands that change something were only classified. The versions were
`gh` 2.108 and `hf` 2.5, not those in `tested_with` (2.89 and 2.8).

Not done: `GUIDE.md` waits for phase 2, where something reads it.

### Phase 2: `kubectl` and environments [todo]

- [ ] [todo] `environments.yaml` with the five levels and namespaces, target in questions, keys and trace; pinning per session
- [ ] [todo] `runs: remote`, `transfer`, `tunnel`; files moved by variables
- [ ] [todo] guide through `read_skill`, with notes; `harness env check`
- [ ] [todo] tried against a local cluster (`kind`), with a context that may only read

### Phase 3: expired logins [todo]

- [ ] [todo] recognition, check, question, second run of reads; dependence on another plugin
- [ ] [todo] tested with a scripted CLI that expires, then with a real `gh` and `aws sso` sign-in

### Phase 4: `aws` [todo]

- [ ] [todo] script for the snapshot from the service reference and the CLI's models; corrections for secrets by hand
- [ ] [todo] `aws s3`, aliases that hide a service, `read_as` with a read-only profile

### Later [parked]

- [ ] [parked] the harness starts the sign-in (Q4)
- [ ] [parked] what the agent created itself counts as `throwaway`
- [ ] [parked] a subagent that diagnoses an environment, with remote reads only
- [ ] [parked] MCP servers as part of an environment, so that `look` holds for them too

## Sources

- Codex rules: <https://developers.openai.com/codex/rules>
- Claude Code permissions: <https://code.claude.com/docs/en/permissions>
- AWS service reference: <https://docs.aws.amazon.com/service-authorization/latest/reference/service-reference.html>
- `aws sso login`: <https://docs.aws.amazon.com/cli/latest/reference/sso/login.html>
- GET on `nodes/proxy`: <https://horizon3.ai/attack-research/when-read-only-isnt-k8s-nodes-proxy-get-to-rce/>
