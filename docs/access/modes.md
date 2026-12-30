# Choose a mode and environment

Start in **Ask** to see how the harness handles edits and shell commands on your checkout. Choose **Accept edits** when you want ordinary edits and writes to proceed without a prompt. **Auto** also runs commands the classifier cannot resolve, within the session's execution boundaries. All three modes still have approval rules for destructive actions and credentials.

| Routine action | Ask | Accept edits | Auto |
| --- | --- | --- | --- |
| Read project files or run `git status` in scope | Run | Run | Run |
| Edit a project file | Ask | Run | Run |
| Make a regular shell write, such as `mkdir notes` | Ask | Run | Run |
| Run a test or build covered by the check rules | Try with restricted writes when supported | Run | Run |
| Run an unclassified command | May try read-only before asking | May try read-only before asking | Run within the sandbox |
| Delete a project source file or change Git configuration | Ask | Ask | Ask |

The table shows the usual decision before scope and other safeguards. A command line can contain several actions. The harness considers each action and applies the stricter decision where appropriate. See the [permission rules](../reference/permissions.md) for exceptions and flags.

## Choose where shell commands run

- **Local development** uses the tools you already installed. Seatbelt on MacOS or Bubblewrap on Linux confines reads, writes, and network access. The sandbox exposes the checkout, selected system and toolchain paths, and its own temporary directory. Add a specific [read root](scope.md) for a dependency elsewhere.
- **Container development** uses a local image with the project’s runtime and dependencies. A Compose setup can reach companion services on an internal network. [Run in a container](containers.md) shows how to start with a disposable copy and add explicit egress.
- **Networked development** adds narrow access to a service, registry, or host that the task needs. [Set project scope](scope.md) and check it before relying on automatic access. The model provider and optional Exa requests use their own harness tools and settings.

## Read an approval prompt

Read the action and the boundary that triggered the prompt. A retry in the sandbox can grant an additional capability, such as network access. A request to run on the host can leave the sandbox for that invocation. A refusal can indicate a protected boundary, such as a container's host isolation or a governance restriction. Use `harness scope check` to compare a proposed command with the session's policy.

When the client offers **Always allow**, it remembers the named command or subcommand for the session. Some names include a service target, such as a Kubernetes context. Destructive and credential-related actions do not get that choice. A changed mode applies to new tool calls. An existing approval request keeps the mode in effect when it was made.

## Headless runs

`harness run` has no interactive approvals. The orchestrator can run ordinary writes under either setting. Use `--permissions strict` to refuse unclassified and destructive commands. The sandboxed default is `liberal`, which allows and records those commands within the sandbox. Both settings refuse classified credential exposure and apply the effective scope.

If a local sandbox cannot start, a headless orchestrator exits by default. `--no-sandbox` explicitly starts a local run under `strict`, without operating-system shell confinement. To run with isolation, fix the [local sandbox](../start/troubleshooting.md#local-sandbox-setup) or select a [container](containers.md).
