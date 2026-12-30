# Scope and permission rules

## Scope files

The effective scope uses defaults, the user's `scope.yaml` or explicit `--scope FILE`, any matching user `projects` entry, and trusted CLI container settings. A checkout can supply `.agent-harness/scope.yaml` to restrict the result. Governance scope from `/etc/agent-harness/scope.yaml` or `AGENT_HARNESS_GOVERNANCE_SCOPE` applies as a ceiling. Repository settings cannot enable external network access or introduce a container host mount beyond trusted settings. Use `harness scope show` to see the effective result, including filesystem and cache behavior.

| Key | Values and defaults |
| --- | --- |
| `schema` | Scope file schema version `1`. |
| `environment` | `local` by default, or `container`. |
| `filesystem` | Extra `read_roots` and `write_roots`, and `deny_roots` and `read_only_roots` to [close parts](../access/scope.md#close-parts-of-a-project) of them or of the workspace. All are empty by default. `cache_mode` is `session` by default, with `workspace` and `tool_scoped` also accepted. |
| `network` | `mode: closed` by default, or `allowlist`. `hosts` takes exact hostnames. `deny_hosts` takes exact hosts or subdomain patterns such as `*.example.com`. `rules.HOST` can constrain permitted HTTP `methods` and `paths`. |
| `container` | `runtime` defaults to `auto`. Select an `image`, `compose_file`, or `devcontainer`, with optional `service` when applicable. `workdir` defaults to `/workspace`. `limits` defaults to 4 GiB memory, 2 CPUs, 512 processes, and 3,600 seconds. |
| `services.github`, `services.huggingface` | Repository `repos` and booleans `allow_read`, `allow_write`, and `allow_public`. Booleans default to false. |
| `repositories` | GitHub and hosted Git rules, including Forgejo. Each level can set a `default`. The nesting is `hosts.HOST.accounts.ACCOUNT.repos.REPOSITORY`. Values are `closed`, `readonly`, and `durable`. |
| `services.kubernetes` | Lists of `contexts`, `namespaces`, and `verbs`. |
| `services.aws` | Lists of `profiles`, `regions`, and `verbs` for supported AWS CLI actions. The parser also stores `role_arn` in the effective scope. |
| `services.ssh` | `hosts` maps a name, as written in the `ssh` command, to `deny`, `read`, or `write`. See [SSH hosts](../access/scope.md#name-ssh-hosts). |
| `projects` | Project path mappings in the user or governance scope. Each value accepts scope sections for that project. |

Use the [project scope walkthrough](../access/scope.md) for examples. The container guide shows [container egress rules](../access/containers.md#add-external-egress-when-needed).

The most specific repository entry takes precedence. The default is `durable`, which leaves reads and writes subject to the session's usual approval rules and any `services.github` settings. `closed` refuses repository actions and `readonly` refuses actions that may change the remote repository. A project can supply its own complete repository tree. Checkout and governance trees each act as a ceiling. Repository scope checks recognized Git and GitHub CLI operations. When restrictions apply, those operations are refused if their targets cannot be resolved. Other network routes are governed by the session's network and command policies.

## Shell policy

The bundled `policy.yaml` gives the base decision for each command effect. The classifier also checks flags for credential exposure, protected settings, Git configuration, and installed packages. Runtime constraints and explicit scope can affect the final decision.

| Base classification | Ask | Accept edits | Auto | Strict | Liberal |
| --- | --- | --- | --- | --- | --- |
| Read or ephemeral write | Allow | Allow | Allow | Allow | Allow |
| Write | Ask | Allow | Allow | Allow | Allow |
| Unknown | Ask | Ask | Allow | Refuse | Allow |
| Destructive | Ask | Ask | Ask | Refuse | Allow |
| Recognized remote read | Allow | Allow | Allow | Refuse | Refuse |
| Remote write, unknown, or destructive | Ask | Ask | Ask | Refuse | Refuse |
| Credential exposure, protected policy, or Git configuration | Ask | Ask | Ask | Refuse | Refuse |
| Changes to installed packages outside their package manager | Ask | Ask | Ask | Refuse | Allow |

Recognized remote actions also require compatible scope and a supported execution route. Some protective rules refuse an action before an approval can be offered. Workspace file writes use their own checks. The worker shell has a separate file-scoped profile, and the explorer has no shell profile.

Ephemeral locations include the sandbox temporary directory, selected caches with no tracked files, and build directories covered by committed ignore rules. Installed-package directories such as `.venv` and `node_modules` have their own policy. The harness resolves symbolic links when checking what a read or write touches.

An eligible check can first run with writes limited to disposable outputs. This requires support from the local sandbox or container backend. Eligible unknown commands can run a read-only trial where supported. The classifier also inspects visible operations in inline Python, JavaScript, and supported SQL forms. It can act on recognized reads, writes, deletes, and subprocess calls. Hidden behavior and code inside imported libraries depend on runtime confinement.

## Credentials

Recognized provider keys, private keys, and values from discovered credential files are masked before the agent sees tool output and before the harness records it in normal sessions. Credential protections also restrict file reads and classify commands that could reveal values. Broad secret dumps can be refused, and permission to read an individual credential-bearing file does not disable masking. Redaction covers recognized formats and discovered values. See [how to inspect and scrub a trace](../usage/traces.md#prepare-a-trace-for-sharing).
