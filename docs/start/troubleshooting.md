# Troubleshoot startup and access

| What you see | What to check |
| --- | --- |
| The client cannot launch Agent Harness | Open the client's raw log. Use the absolute path to `bin/harness-acp` without an extra `acp` argument. Run `uv sync` from the Agent Harness checkout to create `.venv`. |
| The model rejects the request | Check the selected model profile and its provider key. A variable set in the process environment takes precedence over the value in the harness env file. |
| A tool is missing in an ACP session | Check that it is installed and visible on the client's `PATH`. The launcher adds common locations. For a tool that exists but is outside the sandbox’s readable roots, see [project scope](../access/scope.md). |
| The headless run says that no sandbox works | Check the host setup below or run inside a [container](../access/containers.md). |
| A command cannot reach a host or read a file | Read the boundary named in the approval or refusal. Check the [effective scope](../access/scope.md) for this checkout, then compare it with the requested action. |
| A container fails before the task starts | Verify the selected runtime, the local image, and its executable prerequisites. The [container walkthrough](../access/containers.md) covers image, Compose, and egress setup. |

## Local sandbox setup

On MacOS, the harness tests whether the built-in `sandbox-exec` is usable. On Linux, install Bubblewrap (`bwrap`) and make sure unprivileged user namespaces are available. Some Ubuntu installations, including Ubuntu 24.04, restrict them with AppArmor. If your distribution ships a Bubblewrap profile separately, install and activate that profile using the distribution's package instructions. You can check whether Bubblewrap itself starts with a read-only mount:

```sh
bwrap --ro-bind / / -- /bin/true
```

Read [the mode guide](../access/modes.md) before choosing a fallback for a machine without a working sandbox.
