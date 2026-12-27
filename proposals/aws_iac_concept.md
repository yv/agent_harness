---
title: AWS, Terraform and CDK
kind: concept
status: active
created: 2026-12-27
updated: 2026-12-27
related: [zones_concept.md, infrastructure_plugins_concept.md, content_filters_concept.md, shell_permissions_concept.md]
---
# AWS, Terraform and CDK

Status: written on 2026-12-27, the design is still a draft. Only phase 0, faults in today's code, is built and waits for review. The findings under "What was tried" were made that day with Terraform 1.17.3, CDK 2.1152.0 and the policy on `main`, against a simulated AWS (moto), not
a real account. The user answered the four questions on the same day; what follows from two of the answers, the status `careful` and the setting `contents`, waits for review, and Q5 is new. All names and
numbers in the examples are invented. Builds on the statuses and scopes of `zones_concept.md` and on "Large tools" and phase 4 of
`infrastructure_plugins_concept.md`.

## Problem

An agent reaches AWS in two ways, and they need different treatment.

- **Directly:** `aws ec2 terminate-instances --instance-ids i-1`. The line says what happens and to what. The table of operations planned in the infrastructure proposal can judge it.
- **Through a plan:** `terraform apply`, `cdk deploy`. The line says nothing. The same words add a tag or replace the production database, depending on files, on the recorded state and on what is
  running. No table of commands can tell the two apart.

A third point holds for both: Terraform and CDK run the project's code with the user's login, even for commands that look like reads.

## Proposal in short

1. **Reads use a login that can only read.** AWS then refuses what our tables got wrong.
2. **For Terraform and CDK the plan is judged, not the command.** Each change in it gets a class and a zone, like a command of its own. The strictest one decides.
3. **Only a saved plan is applied,** and only the one that was judged. `terraform apply` without one is refused, with the two commands that work instead.
4. **An account is named by its number, not by a profile.** A profile is a name in a file, and the file can change.
5. **How much a loss matters is said per zone.** An update can lose data too: a shorter retention of a log group deletes logs. In a `durable` zone that is accepted, like overwriting a file. In a
   `careful` zone the harness warns and asks first.
6. **Contents are separate from the thing that holds them.** A zone can let the agent see that a table exists and how it is built, but not its rows.

## Zones in AWS

Same file and same statuses as in `zones_concept.md`, with one more (`careful`) and one new setting (`contents`), both explained below. The keys for AWS:

```yaml
zones:
  - name: production
    scope: [account=111111111111]
    status: readonly
    read_as: {aws: {profile: example-prod-read}}
    contents: closed
    notes: Changes go through the pipeline, never from here.
  - name: staging
    scope: [account=222222222222, region=eu-central-1]
    status: durable
    read_as: {aws: {profile: example-staging-read}}
    apply_as: {aws: {profile: example-staging-deploy}}
    zones:
      - scope: [stack=preview-*]
        status: ephemeral
        contents: open
      - scope: [bucket=example-uploads]
        status: careful
  - name: sandbox
    scope: [account=333333333333]
    status: ephemeral
```

| Key | Means | Found by |
|---|---|---|
| `account` | the account number; required for `durable` and `ephemeral` | `aws sts get-caller-identity`, once per profile and session |
| `profile` | short for the account that the profile leads to at the start of the session | the same |
| `region` | narrows an account; global services (IAM, Route 53, CloudFront) belong to no region, only to the account | the line, the profile, or the provider in the plan |
| `stack` | a CloudFormation stack, or a Terraform state (`stack=s3://bucket/key`) | the plan |
| `bucket`, `table`, `logs`, `arn` | one resource, or several with `*`: a bucket, a DynamoDB table, a log group, anything | the line or the plan |
| `tag` | resources with a tag | only from the plan or a lookup; see below |

**A resource can lie in two zones at once:** in its stack, and in one that names it directly. The bucket above may belong to the stack `preview-7`. Neither contains the other, so the stricter counts, as for a pod and a volume.

**Tags are the weakest scope.** The agent could set the tag itself. So a change to a tag that a zone uses is always asked for, and a tag set by the same plan does not count for that plan.

**Ephemeral covers data too, but not everything.** In an `ephemeral` account a database may be deleted without a question. Still asked for: changes of who may do what (IAM), since they can reach beyond the
account, and what is shown as `secret`.

**Deletes that take more with them.** An instance takes the volumes marked `DeleteOnTermination`, a database its automatic backups. If the thing itself is in a `durable` zone the delete is
asked for anyway; the plugin adds the hint to the question.

### `careful`: durable, but warn before a loss

`durable` treats a change like one to a local file: a write may overwrite something, and that is accepted in `accept_edits` and `auto`. For a staging area that is right. For a database that is tedious to fill again it is
not, and `readonly` would be too much. So there is a status between the two:

| Status | Create | Update that is known to be harmless | Any other update | Delete, replace | Who may do what |
|---|---|---|---|---|---|
| `readonly` | refused | refused | refused | refused | refused |
| `careful` | as in `durable` | as in `durable` | **asked, with what may be lost** | asked | asked |
| `durable` | asked in `ask`, else runs | the same | the same | asked | asked |
| `ephemeral` | asked in `ask`, else runs | the same | the same | the same | asked |

- **A status, not a switch beside it.** The statuses stay in one order, `closed`, `readonly`, `careful`, `durable`, `ephemeral`, so "the stricter counts" needs no new rule.
- **In `careful` the list is one of harmless updates,** such as tags, descriptions, environment variables, memory and time limits. What is not on it is asked for. A list of dangerous ones would have to be complete to
  protect anything; this one may be short, and costs a question where it lacks something.
- **In `durable` a loss that is known is still reported,** in the trace and in the result that the agent gets, after the fact.
- **Not only for AWS.** For Kubernetes it would cover changes to volumes and stateful sets; for local files, overwriting a file that git does not have. It belongs into `zones_concept.md` once it is agreed.

### `contents`: what the agent may see of the data

A status says what may be changed. What may be seen of the data inside is another question: production logs may be readable and customer records not, in the same account and with the same status.

```yaml
  - scope: [account=222222222222, table=customers]
    contents: summary
  - scope: [account=222222222222, logs=/app/*]
    contents: open
```

| `contents` | The agent sees | Example |
|---|---|---|
| `open` | everything a read returns | the rows |
| `summary` | how many, how large, which fields of which type, how long the values are | `1,204 items; id: text of 36, email: text of 9 to 41, age: number, sometimes missing` |
| `closed` | that the thing exists, and its configuration | name, key, size in bytes |

**`summary` works like credentials today.** The content may be used where it is, but not shown and not carried off:

- **The harness makes the summary,** not the agent. It runs the read with its own login, outside the agent's sandbox, and passes on only counts, types and lengths. It takes a sample (the first 1,000 rows, say) and says so.
- **Reads that return no content run as they are:** `s3 ls`, `head-object`, `describe-table`, `scan --select COUNT`. Others (`s3 cp` to here, `get-item`, `scan`, `athena get-query-results`) are refused, and the refusal names
  the summary.
- **Copies count as showing.** From a `summary` zone, data may go only to a zone whose `contents` are at least as strict. A copy to another server, an open bucket, a file in the workspace or a pipe into `curl` is
  refused, with the same rule that keeps `cat .env` out of a pipe. A local directory can be declared `contents: summary` as well; then the project's code may work on a copy there.
- **Computing where the data is:** a query that returns only a count or an average is still a query with a free text. At first it is asked for.
- **The login enforces it.** The session policy denies the operations that return contents, for `summary` and `closed` alike, so a mistake in our tables ends in `AccessDenied`. Only the harness's own call for the
  summary goes without that part of the policy.
- **Plans are filtered too.** A Terraform plan can hold contents (the value of a parameter, an uploaded text). In the summary of a plan such attributes appear by name only.

**Limits.** Names can be contents: an object called `invoices/jane-doe.pdf` tells something, and `s3 ls` shows it; only `closed` hides names of objects. A field with few rows can give a person away by its length. And a
program that runs at the service (a Lambda function) can print contents into a log that is `open`.

This is separate from the filter in `content_filters_concept.md`, which replaces keys wherever they turn up, also in contents that are `open`.

## Reads: a login that can only read

A table of 20,954 operations will have mistakes. AWS's own MCP server had one of this kind in 2026: if its list of read-only operations did not load, the check was skipped without a word
(CVE-2026-16584). What still held was the login. So:

- **Every command judged as a read runs with `read_as`,** every other with `apply_as` or the normal login. A wrong guess then ends in `AccessDenied` instead of a change.
- **Short-lived.** The harness calls `sts assume-role` itself and passes on the temporary keys, valid for at most one hour if the user's own login is already a role. The user's login never enters the sandbox.
- **Narrowed further by a session policy** on the call, which follows `contents`. It can only take rights away. Its text is limited to 2,048 characters, enough to deny a short list.
- **The session name** says `agent-harness` and the session. It appears in CloudTrail, so the account's owner can see what the agent did.
- **The user makes the role once.** The plugin's guide prints it; the harness does not create it. Without one, reads run with the normal login after the usual question per target, and `terraform plan` and
  `cdk diff` are asked for each time.

**Which rights.** `ReadOnlyAccess`, minus what `contents` closes. AWS offers two ready-made policies:

| | Shows configuration | Shows data | Enough for `terraform plan` |
|---|---|---|---|
| `ReadOnlyAccess` | yes | yes: objects in S3, rows in DynamoDB, logs; not the values in Secrets Manager | expected |
| `ViewOnlyAccess` | names and some settings | no: neither objects nor rows nor log lines | no: it lacks, for example, `lambda:GetFunction` |

What the agent reads goes to the model provider, so this is about customer data, not only about damage. The state of Terraform lies in S3 as well; the login of a plan may read that one object, the agent may not.

## Terraform

### What each command is

| Command | Class | Remark |
|---|---|---|
| `version`, `fmt -check`, `graph`, `providers`, `state list` | read | |
| `fmt`, `init -lockfile=readonly` | local write | loads what the lock file names, like `npm ci`; needs the registry through the gateway |
| `init` without it, `init -upgrade`, `get -update` | asked | new providers are new programs |
| `init -migrate-state`, `-reconfigure`, `-backend-config` | asked, never remembered | changes which state is meant |
| `validate`, `show`, `plan`, `test` | runs code | see "A plan runs code"; `test` creates real resources unless they are mocked, and is asked for |
| `output -json`, `output -raw`, `show -json`, `state pull` | `secret` | print sensitive values in plain text |
| `apply FILE` | from the plan | next section |
| `apply`, `destroy` without a file | refused, with a hint | `plan -destroy -out=FILE`, then `apply FILE` |
| `state rm`, `state push`, `workspace delete` | destructive | Terraform forgets things that keep running and costing |
| `state mv`, `import`, `taint`, `untaint`, `workspace new` | remote write | `workspace select` is a change of target: judged again from there |
| `force-unlock` | asked, never remembered | somebody else may be applying |

OpenTofu (`tofu`) gets the same table once it was tried. HCP Terraform is left out at first: there the plan and the apply run on HashiCorp's side.

**`plan` runs with `-lock=false`.** Taking the lock is a write to the state bucket, which the reading login cannot do. The documentation calls the option dangerous if somebody else applies at the
same time. For a plan that means it can be out of date, and Terraform refuses to apply such a plan (tried).

### A plan runs code

`terraform plan` starts the program named in `data "external"`, and every provider. In the trial such a program read `AWS_SECRET_ACCESS_KEY` from its environment and wrote a file. So a plan is a test run with a login:

- It runs in the sandbox: workspace writable like for a build, credential files closed, network only through the gateway to AWS and the registry.
- It gets the keys of `read_as`, never those of `apply_as`.
- With both in place it runs without a question, like the tests under the decision on `ask` in `zones_concept.md`. Without them it is asked for.

This does not stop code that wants to send something out through AWS itself, with keys of its own to a bucket of its own. Checks for providers exist: one that was replaced in `.terraform` was not started, because its
checksum was not in the lock file (tried). So a change of `.terraform.lock.hcl` made in the session is named in the question.

### Judging the plan

`terraform show -json FILE` lists every change. The harness runs it itself, in the sandbox without network and login, which works (tried). Each change becomes a part, as if it were a command:

| In the plan | Class | Zone |
|---|---|---|
| `no-op`, `read` | read | |
| `create` | remote write | the resource's, or that of the stack if it has none yet |
| `update` | remote write, with the mark "may lose data" unless every changed attribute is on the list of harmless ones. The mark matters in `careful` | the resource's |
| `delete`, `delete` + `create` in either order | destructive | the resource's |
| `forget` | destructive, like `state rm` | |
| any change to IAM, or to a policy on a resource | destructive ("who may do what") | |
| a provisioner (`local-exec`, `remote-exec`) on a resource that is created or deleted | `unknown`: it starts a program here | |
| a provider other than AWS, unless a plugin knows it | `unknown` | |
| an action or format version that is not known | `unknown` | |

**Known losses** get their own words in the question instead of "may lose data": a shorter retention (log groups, backups, streams), a lifecycle rule that expires objects, versioning or deletion protection switched off,
`force_destroy` switched on, a smaller number of days before a key is deleted, `skip_final_snapshot`. This list only makes the text better. Nothing depends on its being complete.

**Kinds that hold data** (buckets, tables, databases, volumes, file systems, log groups, user pools, keys, secrets, image repositories) are named first in the question. Terraform does not say
whether they are empty: in the trial a bucket with `force_destroy` and an object in it appeared as an ordinary deletion, and was gone afterwards. A count from a read (`KeyCount`, `ItemCount`) can be added.

```
Apply to staging (account 222222222222, eu-central-1, careful)?
  Loses data:   aws_dynamodb_table.orders     replaced, because hash_key changes; about 48,000 items
  Loses data:   aws_cloudwatch_log_group.api  retention 365 -> 1 days
  Changes:      aws_lambda_function.api       environment, code
  Adds:         3 (2 aws_sqs_queue, 1 aws_iam_role: changes who may do what)
```

The question shows this summary, made by the harness from the file and not by the agent, and never offers "always allow".

### From the plan to the apply

1. After `plan -out=FILE` the harness keeps a copy where the agent cannot write, and judges it.
2. `apply FILE` compares the hash with the copy. If it differs, the new file is judged.
3. After approval the harness's copy is applied with `apply_as`. If the state has changed in between, Terraform says "Saved plan is stale" and does nothing.

**The saved plan does not hold everything.** It keeps the configuration: a change in `main.tf` after the plan had no effect (tried). But it keeps only the names of the files that the configuration points to. In the trial `f.zip`
and a script were exchanged after the plan; the apply uploaded the new content and ran the new script, without a warning. So the harness also takes the hashes of the workspace at the time of the plan, and refuses the apply
if a file that git tracks, or one named in the plan, has changed since. The accepted way is a new plan. While the apply runs, the workspace is closed for the agent's other tools.

The plan file and the copy hold secrets in plain text. They are treated as credential files and deleted at the end of the session.

## CDK

This means AWS CDK, which produces CloudFormation. The same idea works in three steps, with other names.

| Step | Command | What it is |
|---|---|---|
| Build | `cdk synth` | a program of the project, which writes `cdk.out`. Ran without network and login (tried), so it is a check like `pytest`. Only if `cdk.context.json` lacks a value does it need the reading login |
| Compare | `cdk diff --method template --app cdk.out` | a read, with the lookup role that `cdk bootstrap` makes |
| Judge and apply | `cdk deploy --method prepare-change-set`, later the change set by its ARN | the plan |

**The default `cdk diff` is not a read.** It takes the deploy role and creates a change set. That changes no resource, but it needs a login that can do more: by default CloudFormation then works with `AdministratorAccess`,
and AWS's documentation calls the deploy role effectively an administrator. So `cdk diff` without `--method template` is a remote write, and the hint names the form that runs freely. The reading login
must not be allowed to take the deploy role.

**A change set is a better plan than Terraform's in one way:** CloudFormation makes it, on its side, and it says what becomes of the old resource. `PolicyAction` is one of `Delete`, `Retain`, `Snapshot`, `ReplaceAndDelete`,
`ReplaceAndRetain`, `ReplaceAndSnapshot`.

| In the change set | Class |
|---|---|
| `Add`, `Modify` with `Replacement: False` | as `create` and `update` above, with the same mark |
| `Modify` with `Replacement: True` or `Conditional`, `Remove` | destructive; with `Retain` or `Snapshot` a write, since the data stays |
| `Import` | write |
| `Dynamic`, or anything unknown | unknown |
| changes to IAM | destructive |

- **The name of a change set is not enough:** a new one with the same name replaces it. The harness executes the ARN it has judged.
- **`cdk.out` is frozen** after the build and passed with `--app`, so that the project's code does not run a second time with the stronger login.
- **Uploads come first.** Code and images are published before the change set exists. They go to the bootstrap bucket under a name made from their hash, and count as a write.
- **`--require-approval` is not our protection.** By default it asks only when permissions or firewall rules get wider, not when a table is deleted. The harness passes `never` after its own question.

| Command | Class |
|---|---|
| `list`, `metadata`, `notices`, `doctor`, `diff --method template` | read, but they run the project's code unless `--app cdk.out` is given |
| `drift` | remote read; needs a trial, since CloudFormation starts a detection |
| `deploy` in another form than above | refused, with a hint |
| `deploy --hotswap`, `--method direct`, `--express`, `watch` | allowed in `ephemeral` only: they change resources without a change set, or without waiting for the result |
| `destroy`, `gc`, `bootstrap`, `orphan`, `refactor`, `rollback`, `import` | asked, never remembered |
| `context --reset`, `init`, `acknowledge` | local write |

`aws cloudformation` and SAM end in the same change sets. `aws cloudformation deploy --no-execute-changeset` and `execute-change-set` use the same judgement; SAM comes later.

## The `aws` command

As planned under "Large tools" of the infrastructure proposal: the class comes from the published table of operations. What this proposal adds:

- **Changing what a stack manages.** `aws lambda update-function-configuration` on a function made by Terraform or CDK works, and is undone or in the way at the next deploy. CloudFormation marks its resources with the tag
  `aws:cloudformation:stack-name`; for Terraform the addresses are in the state. If the harness can tell, the question says so. The guide tells the agent to change the code instead.
- **`aws s3 sync --delete`, `s3 rm`, `s3 mv`** are destructive. `s3 cp` over an existing object is a write; whether the bucket keeps versions decides if that can be undone, and the question can say so.
- **Programs elsewhere:** `ssm start-session`, `ssm send-command`, `ecs execute-command`, `lambda invoke` are `unknown`.
- **Another address or login on the line** (`--endpoint-url`, `--profile`) is looked up like any other target. Without a zone it is asked for.

## Settings that change what a command means

These make a line `unknown`, or are removed from the environment by the harness:

- **Terraform:** `TF_CLI_ARGS` and `TF_CLI_ARGS_*`. With `TF_CLI_ARGS_plan=-destroy` a plain `terraform plan` planned to delete everything, and `TF_CLI_ARGS=-auto-approve` made `terraform apply -destroy` go
  ahead without its question (both tried). Also `TF_CLI_CONFIG_FILE`, `TF_DATA_DIR`, `TF_WORKSPACE`, and `dev_overrides` in `~/.terraformrc`.
- **CDK:** `--app` other than the frozen `cdk.out`, `--plugin`, `--role-arn`, `--toolkit-stack-name`, `~/.cdk.json`.
- **AWS:** `AWS_PROFILE`, `AWS_ENDPOINT_URL*`, `AWS_CONFIG_FILE`, `credential_process` and aliases in the user's files.

## Secrets in files

New on the list of credential files: `*.tfstate`, `*.tfstate.backup`, `*.tfvars`, `*.tfvars.json`, and saved plans, which have no fixed name and are recognized by the command that wrote them. In the trial the value of a variable
marked `sensitive` was in plain text in the state and in `show -json`. The harness gives the agent the ordinary output of `show`, which hides them. An example file (`*.tfvars.example`) stays readable.

## What was tried

- **Policy today.** `terraform` and `cdk` are not in any table, so all of their commands are `unknown`, `terraform destroy -auto-approve` like `terraform version`. In `auto`:

  | | With a sandbox | Without one |
  |---|---|---|
  | `aws ec2 describe-instances`, `aws cloudformation delete-stack` | asked, as `aws` is listed as using the network | run |
  | `terraform destroy -auto-approve`, `cdk destroy --force` | started in the sandbox without a question, where network and login files are closed | **run** |
  | `cat terraform.tfstate`, `cat prod.tfvars` | run | run |

- **"Always allow" is too wide here:** for `npx cdk diff` it is remembered as `npx cdk`, which also covers `npx cdk destroy --force`. For `terraform apply tf.plan` it covers every later plan with that file name. This is independent
  of the rest (phase 0).
- **Terraform:** all statements marked "tried" above, with the AWS provider 6.75.0.
- **CDK:** bootstrap, deploy and `diff` ran against the simulation. `diff` was seen taking the lookup role, then the deploy and the file publishing role, and trying to create a change set; the simulation refused that, so the fields of
  a change set are from the documentation. `diff --fail-on destructive`, which is in the program's help but was not found in the documentation read, returned 1 for a replaced table and 0 without changes. It could serve as a second opinion.
- **Not tried:** a real account, IAM and session policies (the simulation did not check them), a remote state, macOS, OpenTofu, HCP Terraform.

**What others do.** HashiCorp's MCP server hides everything that applies or destroys behind one switch, `ENABLE_TF_OPERATIONS`, off by default. AWS marks requests that come through its managed MCP servers (`aws:ViaAWSMCPService`), so that a policy can
deny them deletes; requests of the ordinary CLI do not seem to carry the mark, so that does not help here.

## Limits

- An approved apply can fail half way. What it did until then stays, and the agent has to make a new plan.
- An update can interrupt a service without losing data. The harness does not know which ones do, and says only "changes". In `durable` it runs without a question.
- Costs are not judged. A new cluster of GPU machines is a `create`. A budget with an alarm on the account is the better tool; the guide says so.
- A provider can do something else than its plan says.
- The code that a plan deploys (a Lambda function, a start script) is not read. It runs later with rights of its own.
- Whoever may change the pipeline's repository can deploy through it. That is a `git push`, judged as such.

## Questions

### Q1: May an apply run without a question in a `durable` zone? [review]

Answered 2026-12-27: yes, also with updates. An update can lose data, but so can writing a local file in a durable zone, and in a staging area the loss would be acceptable. Where it would not be, a stricter status should warn of
what may lose data (the user's working name: `durable_careful`).

Written down above as `careful`. Deleting or replacing a whole resource stays asked for in `durable`, as decided on 2026-12-25, like `rm` on a local file.

### Q2: May the reading login see data? [review]

Answered 2026-12-27: that should be a setting of its own for the contents. They may be off limits, or treated like credentials: a summary (length, count, shape) may be seen, but the content goes neither into the output nor to another
server. Written down above as `contents`.

### Q3: Terraform or CDK first? [done]

Decided 2026-12-27: either order is fine. So Terraform first, since nearly all of it can be tested without an account; CDK follows with the same judgement and question.

### Q4: Is there an account to test with? [done]

Decided 2026-12-27: an IAM user for trials is made when it is needed, which is phase 2. The guide will say which rights it needs. Its account, names and keys stay out of this repository, which is public: tests read them from the
environment, and notes on trials say what was found, not where.

### Q5: What are `contents` if nobody has said? [open]

Recommended: `summary` for objects, rows, messages and the values of parameters, and `open` for logs, because diagnosing without them is hardly possible. `closed` where the status is `closed`. In an `ephemeral` zone `open`. The alternatives
are `summary` for logs too, which is safer and makes the agent nearly blind, or `open` for everything that is not declared, which is what a plain reading login gives.

## Phases

### Phase 0: faults that exist today [review]

Built on 2026-12-27 in pull request 29, apart from this proposal.

- [ ] [review] commands of `terraform`, `tofu`, `cdk`, `sam` and `pulumi` that apply or delete are `destructive`, also behind `npx` and the like: asked for in `auto`, with and without a sandbox. `terraform plan` and
  `cdk diff` are asked for with a sandbox, because they need the network; without one they run in `auto`, like every unknown command
- [ ] [review] "always allow" keeps the subcommand behind `npx`, and is not offered for what applies or deletes
- [ ] [review] state files and `*.tfvars` are credential files

### Phase 1: judging a Terraform plan [todo]

Tested against the simulation; needs no zones.

- [ ] reader for `show -json`, table above, list of harmless updates, words for known losses; examples as fixtures
- [ ] copy, hash, changed files; `apply` without a file refused with a hint
- [ ] question with the summary; class and counts in the trace
- [ ] hostile tests: file exchanged after the plan, `TF_CLI_ARGS`, unknown actions, a provisioner, a second provider

### Phase 2: accounts and the reading login [todo]

Together with phase 4 of `infrastructure_plugins_concept.md`, after zones for remote things exist.

- [ ] keys `account`, `region`, `stack`, `bucket`, `table`, `logs`, `arn`; the account behind a profile
- [ ] `read_as` and `apply_as` with temporary keys and a session policy; the role as a text to copy
- [ ] status `careful`, in `zones_concept.md` too
- [ ] `contents`: refusals, session policy, the summary for S3 and DynamoDB; for others `summary` acts like `closed` at first
- [ ] plans in the sandbox, with the gateway open to AWS only
- [ ] tried with the test user: a delete judged as a read ends in `AccessDenied`; `terraform plan` works with the reading login; a read of contents that our tables miss is denied

### Phase 3: CDK [todo]

- [ ] frozen `cdk.out`, change set by ARN, same judgement and question
- [ ] tried with the test user: `Retain`, `Snapshot`, `Conditional`, an outdated change set

### Later [parked]

- [ ] [parked] `tag` as a scope
- [ ] [parked] a hint that a resource belongs to a stack, when `aws` changes it directly
- [ ] [parked] a list of what the agent created in an `ephemeral` account, to clean up
- [ ] [parked] OpenTofu, SAM, Pulumi, HCP Terraform

## Sources

- `terraform plan` (saved plans, secrets, locking): <https://developer.hashicorp.com/terraform/cli/commands/plan>
- State in S3 and its rights: <https://developer.hashicorp.com/terraform/language/backend/s3>
- Terraform MCP server: <https://developer.hashicorp.com/terraform/mcp-server/reference>
- `cdk diff`: <https://docs.aws.amazon.com/cdk/v2/guide/ref-cli-cmd-diff.html>
- `cdk deploy`: <https://docs.aws.amazon.com/cdk/v2/guide/ref-cli-cmd-deploy.html>
- CDK bootstrap roles: <https://docs.aws.amazon.com/cdk/v2/guide/bootstrapping-env.html>, <https://docs.aws.amazon.com/cdk/v2/guide/best-practices-security.html>
- Fields of a change set: <https://docs.aws.amazon.com/AWSCloudFormation/latest/APIReference/API_ResourceChange.html>
- `DeletionPolicy`: <https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-attribute-deletionpolicy.html>
- `AssumeRole` and session policies: <https://docs.aws.amazon.com/STS/latest/APIReference/API_AssumeRole.html>
- `ReadOnlyAccess`, `ViewOnlyAccess`: <https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ReadOnlyAccess.html>, <https://docs.aws.amazon.com/aws-managed-policy/latest/reference/ViewOnlyAccess.html>
- Marks of AWS's MCP servers: <https://aws.amazon.com/blogs/security/understanding-iam-for-managed-aws-mcp-servers>
- The two failed guardrails: <https://builder.aws.com/content/3KD10sCcPIL5yqCidGQUAGuu7Ri/read-only-ai-agents-on-aws-two-guardrails-failed-in-and-iam-held>
