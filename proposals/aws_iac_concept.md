---
title: AWS, Terraform and CDK
kind: concept
status: active
created: 2026-12-27
updated: 2026-12-27
related: [infrastructure_plugins_concept.md, shell_permissions_concept.md]
---
# AWS, Terraform and CDK

Status: written on 2026-12-27, the design is still a draft. Only phase 0, faults in today's code, is built and waits for review. The findings under "What was tried" were made that day with Terraform 1.17.3, CDK 2.1152.0 and the policy on `main`, against a simulated AWS (moto), not
a real account. Four questions wait for a decision. Builds on the statuses and scopes of `zones_concept.md` (pull request 27, not merged yet) and on "Large tools" and phase 4 of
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
5. **"Update" is not a safe word.** Shortening the retention of a log group is an update and deletes logs. Changes that can lose data are listed by hand; what is not listed is not called safe.

## Zones in AWS

Same file and same four statuses as in `zones_concept.md`. The keys for AWS:

```yaml
zones:
  - name: production
    scope: [account=111111111111]
    status: readonly
    read_as: {aws: {profile: shop-prod-read}}
    notes: Changes go through the pipeline in `infra/`, never from here.
  - name: staging
    scope: [account=222222222222, region=eu-central-1]
    status: durable
    read_as: {aws: {profile: shop-staging-read}}
    apply_as: {aws: {profile: shop-staging-deploy}}
    zones:
      - scope: [stack=preview-*]
        status: ephemeral
      - scope: [bucket=shop-uploads-staging]
        status: readonly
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
| `bucket`, `arn` | one resource, or several with `*` | the line or the plan |
| `tag` | resources with a tag | only from the plan or a lookup; see below |

**A resource can lie in two zones at once:** in its stack, and in one that names it directly. The bucket above may belong to the stack `preview-7`. Neither contains the other, so the stricter counts, as for a pod and a volume.

**Tags are the weakest scope.** The agent could set the tag itself. So a change to a tag that a zone uses is always asked for, and a tag set by the same plan does not count for that plan.

**Ephemeral covers data too, but not everything.** In an `ephemeral` account a database may be deleted without a question. Still asked for: changes of who may do what (IAM), since they can reach beyond the
account, and what is shown as `secret`.

**Deletes that take more with them.** An instance takes the volumes marked `DeleteOnTermination`, a database its automatic backups. If the thing itself is in a `durable` zone the delete is
asked for anyway; the plugin adds the hint to the question.

## Reads: a login that can only read

A table of 20,954 operations will have mistakes. AWS's own MCP server had one of this kind in 2026: if its list of read-only operations did not load, the check was skipped without a word
(CVE-2026-16584). What still held was the login. So:

- **Every command judged as a read runs with `read_as`,** every other with `apply_as` or the normal login. A wrong guess then ends in `AccessDenied` instead of a change.
- **Short-lived.** The harness calls `sts assume-role` itself and passes on the temporary keys, valid for at most one hour if the user's own login is already a role. The user's login never enters the sandbox.
- **Narrowed further by a session policy** on the call. It can only take rights away. Its text is limited to 2,048 characters, enough to deny a short list.
- **The session name** says `agent-harness` and the session. It appears in CloudTrail, so the account's owner can see what the agent did.
- **The user makes the role once.** The plugin's guide prints it; the harness does not create it. Without one, reads run with the normal login after the usual question per target, and `terraform plan` and
  `cdk diff` are asked for each time.

**Which rights** (Q2). AWS offers two ready-made policies:

| | Shows configuration | Shows data | Enough for `terraform plan` |
|---|---|---|---|
| `ReadOnlyAccess` | yes | yes: objects in S3, rows in DynamoDB, logs; not the values in Secrets Manager | expected |
| `ViewOnlyAccess` | names and some settings | no: neither objects nor rows nor log lines | no: it lacks, for example, `lambda:GetFunction` |

What the agent reads goes to the model provider, so this is about customer data, not only about damage.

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
| `update` | remote write; destructive if the attribute is on the list of losing ones | the resource's |
| `delete`, `delete` + `create` in either order | destructive | the resource's |
| `forget` | destructive, like `state rm` | |
| any change to IAM, or to a policy on a resource | destructive ("who may do what") | |
| a provisioner (`local-exec`, `remote-exec`) on a resource that is created or deleted | `unknown`: it starts a program here | |
| a provider other than AWS, unless a plugin knows it | `unknown` | |
| an action or format version that is not known | `unknown` | |

**The list of losing updates** starts with: a shorter retention (log groups, backups, Kinesis), a lifecycle rule that expires objects, versioning or deletion protection switched off, `force_destroy` switched on, a smaller
number of days before a KMS key is deleted, `skip_final_snapshot`. It will never be complete, which is the reason for Q1.

**Kinds that hold data** (buckets, tables, databases, volumes, file systems, log groups, user pools, keys, secrets, image repositories) are named first in the question. Terraform does not say
whether they are empty: in the trial a bucket with `force_destroy` and an object in it appeared as an ordinary deletion, and was gone afterwards. A count from a read (`KeyCount`, `ItemCount`) can be added.

```
Apply to staging (account 222222222222, eu-central-1)?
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
| `Add`, `Modify` with `Replacement: False` | as `create` and `update` above, with the same list of losing updates |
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
- An update can interrupt a service without losing data. The harness does not know which ones do, and says only "changes".
- Costs are not judged. A new cluster of GPU machines is a `create`. A budget with an alarm on the account is the better tool; the guide says so.
- A provider can do something else than its plan says.
- The code that a plan deploys (a Lambda function, a start script) is not read. It runs later with rights of its own.
- Whoever may change the pipeline's repository can deploy through it. That is a `git push`, judged as such.

## Questions

### Q1: May an apply run without a question in a `durable` zone? [open]

The decision of 2026-12-25 says that staging may be changed in `accept_edits` and `auto`. Taken literally, a plan with only creates and updates would run there.

Recommended: at first only plans that create and nothing else. A plan with an update is asked for, because an update can lose data and the list of those that do starts out short. The harness records what it would have
decided, and after some real plans the updates can be freed. In `ephemeral`, everything but IAM runs. The alternatives are to follow the decision literally, or to ask for every apply.

### Q2: May the reading login see data? [open]

Recommended: `ReadOnlyAccess`, with a session policy that denies the contents of S3 objects (except the state), DynamoDB rows and parameter values. Logs stay readable, since diagnosing without them is hardly possible. A
zone can open the rest for a scratch account. The alternative is plain `ReadOnlyAccess`, which is simpler, and sends whatever the agent looks at to the model provider.

### Q3: Terraform or CDK first? [open]

Recommended: Terraform. Its plan is a file on this machine, and nearly everything can be tested without an account. CDK needs a real account to see a change set. If your own projects use CDK, the order should be the other way round; both share
the judgement and the question.

### Q4: Is there an account to test with? [open]

The simulation does not check rights, and the reading login is the most important protection here. Recommended: an account of its own with nothing in it and a budget alarm, from phase 2 on. Phases 0 and 1 do not need one.

## Phases

### Phase 0: faults that exist today [review]

Built on 2026-12-27 in pull request 29, apart from this proposal.

- [ ] [review] commands of `terraform`, `tofu`, `cdk`, `sam` and `pulumi` that apply or delete are `destructive`, also behind `npx` and the like: asked for in `auto`, with and without a sandbox. `terraform plan` and
  `cdk diff` are asked for with a sandbox, because they need the network; without one they run in `auto`, like every unknown command
- [ ] [review] "always allow" keeps the subcommand behind `npx`, and is not offered for what applies or deletes
- [ ] [review] state files and `*.tfvars` are credential files

### Phase 1: judging a Terraform plan [todo]

Tested against the simulation; needs no zones.

- [ ] reader for `show -json`, table above, list of losing updates; examples as fixtures
- [ ] copy, hash, changed files; `apply` without a file refused with a hint
- [ ] question with the summary; class and counts in the trace
- [ ] hostile tests: file exchanged after the plan, `TF_CLI_ARGS`, unknown actions, a provisioner, a second provider

### Phase 2: accounts and the reading login [todo]

Together with phase 4 of `infrastructure_plugins_concept.md`, after zones for remote things exist.

- [ ] keys `account`, `region`, `stack`, `bucket`, `arn`; the account behind a profile
- [ ] `read_as` and `apply_as` with temporary keys and a session policy; the role as a text to copy
- [ ] plans in the sandbox, with the gateway open to AWS only
- [ ] tried in a real account: a delete judged as a read ends in `AccessDenied`; `terraform plan` works with the reading login

### Phase 3: CDK [todo]

- [ ] frozen `cdk.out`, change set by ARN, same judgement and question
- [ ] tried in a real account: `Retain`, `Snapshot`, `Conditional`, an outdated change set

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
