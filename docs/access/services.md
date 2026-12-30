# Use package registries and remote tools

## Package dependencies

When possible, prepare project dependencies before a local run. Supported package manager operations can reach registries through the harness gateway. In interactive local sessions this covers operations such as `npm ci`, `pnpm install`, `bun install`, `uv sync`, and supported package lookups. The gateway keeps logins outside the command environment and restricts registry requests to reads. The install itself can still write to the checkout according to the policy.

The gateway recognizes common registries and selected registry settings, such as user npm, Bun, and uv configuration. A private registry can use a login from those settings. Interactive sessions can ask about an additional host or whether to use a login referenced by a project setting. Decisions about project-referenced registry logins are stored in the user's harness configuration. Put container artifact and redirect hosts in the [egress allowlist](containers.md#add-external-egress-when-needed).

### Cargo and Gradle

For Cargo, the harness first tries supported build and check operations with cached dependencies. When dependencies are missing, it can fetch them through the registry gateway separately from the build. The build cannot write to the user's Cargo home. Private Cargo registry logins are outside the supported gateway flow.

For local Gradle builds, the sandbox can use an installed JDK and a session Gradle home. Installed distributions and downloaded dependencies can be reused. User Gradle scripts and settings are kept outside the command's view. If the build needs a plugin or dependency beyond its current access, inspect the approval prompt or use a prepared container image. See [troubleshooting](../start/troubleshooting.md) for missing toolchains.

## Remote services

The packaged `gh` and `hf` [plugins](../usage/plugins.md) classify supported operations and arguments. Declaring a service and repository in [scope](scope.md) can allow a recognized operation. Unrecognized or out-of-scope actions still go through their own permission checks. Public exposure is controlled separately from writing.

Kubernetes and AWS have scope evaluators for recognized CLI actions. The scope can name Kubernetes contexts, namespaces, and verbs, or AWS profiles, regions, and verbs. Access depends on the action and available runtime. Treat the installed CLI's login and service permissions as separate requirements. Scope does not provision infrastructure, create a narrower AWS role, or approve arbitrary infrastructure changes.

Credentials for remote services, package registries, and the harness itself are treated as sensitive. The [permission reference](../reference/permissions.md#credentials) explains what appears in tool output and traces.
