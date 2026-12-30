---
title: Java projects in the sandbox
kind: concept
status: done
created: 2026-12-27
updated: 2026-12-28
related: [shell_permissions_concept.md, registry_logins_concept.md, local_sandbox_allowlist_concept.md, closed_world_docker_concept.md]
---
# Java projects in the sandbox

Status: all five original phases shipped in PR #26. Compatibility under the narrower read allowlist is tracked in the local sandbox proposal. Maven and logins for private repositories are not covered. Tried on MacOS with JDK 25 and Gradle 9.7.1, and on Linux with JDK 25, 21, 17 (Gradle 9.7.1) and 8 (Gradle 8.14); Maven was not tried. **Deprecated parts (2026-12-28):** (1) Phase 1's macOS Seatbelt trial hacks (`coreservicesd`/`diskarbitrationd` suppression and `sysctl-write`) and relying on allow-read-all JVM discovery are deprecated by [local_sandbox_allowlist_concept.md](local_sandbox_allowlist_concept.md) (which blocks `/Applications/*.app` JVMs and escalates cleanly when no JDK is in allowed roots) and [permission_policy_simplification_concept.md](permission_policy_simplification_concept.md); (2) Phase 2's assumption that approved unclassified commands leave the sandbox was invalidated by PR #38 and PR #41; (3) containerized Java projects should use [closed_world_docker_concept.md](closed_world_docker_concept.md).

## The problem

Two recorded sessions in a Gradle project from 2017 (2026-12-27, "Make this compatible with newer Java versions"):

| | `f86b4103` | `9c8fa461` |
|---|---|---|
| Outcome | cancelled by the user after 105 s; no JDK was found | done after 17.6 min, 6 tests pass on JDK 25 |
| Questions to the user | 3 | 25 |
| Time until they were answered | about 74 s | about 10 min |
| Trials that were stopped | 3 of 3 | 13 of 20, 12 of them at a start of Java |

The sandbox had no part in the result: every working `java`, `javac` and Gradle command ran outside it, after an approval. `commands.yaml`
has no entry for Java, Gradle or Maven, so each is `unknown`; the trial could not start Java; and an approved command leaves the
sandbox, where it can read the credential files.

## What Java and Gradle need

Found with the profiles of `sandbox.py` on a copy of the project:

| Need | What happens without it |
|---|---|
| `sysctl-write kern.grade_cputype`, for the launcher in `/usr/bin` | "Unable to locate a Java Runtime". Only the trial denied it. `$JAVA_HOME/bin/java` does not need it |
| nothing from `coreservicesd` and `diskarbitrationd` | the launcher asks for both and works without; the question to the user named the first, which was not the cause |
| a temporary directory that can be written | Java on macOS ignores `TMPDIR` and uses `/var/folders/.../T`. Two of the project's six tests failed on it |
| no file with performance data | written to the same directory whatever `java.io.tmpdir` says; enough to stop a trial |
| a `GRADLE_USER_HOME` that can be written | the wrapper opens a lock file in `~/.gradle/wrapper/dists`, Gradle one in `~/.gradle/native` |
| servers on this machine | Gradle does not start without a socket for its file locks |

With all of these, the network off, a copy of the Gradle distribution in the private home and
`GRADLE_RO_DEP_CACHE=~/.gradle/caches`, `./gradlew cleanTest test --offline --no-daemon` passes in a profile like that of the sandbox.

## Phase 1: Java in a trial, and its temporary directory [done]

*Deprecation note (2026-12-28):* The Seatbelt trial-specific workarounds (`sysctl-write` and ignoring `coreservicesd`/`diskarbitrationd` in log-scraped trials) are scheduled for retirement alongside macOS trials ([permission_policy_simplification_concept.md](permission_policy_simplification_concept.md), [local_sandbox_allowlist_concept.md](local_sandbox_allowlist_concept.md)). Under the narrow local allowlist, missing JDKs escalate cleanly instead of probing `/Applications/*.app` or hitting trial denials.

- The trial allows the one `sysctl-write`. It is a question in the form of a write and changes nothing.
- `coreservicesd` and `diskarbitrationd` stay closed in every sandbox, but asking for them no longer stops a trial.
- On macOS `JAVA_TOOL_OPTIONS` gets `-Djava.io.tmpdir=$TMPDIR -XX:-UsePerfData`, after what the user has in it. It also reaches the JVMs that a build
  tool starts.

As built (2026-12-27): `_java_options` and `Seatbelt.trial_profile` in `runtime/sandbox.py`, tests in `tests/test_trial.py` and
`tests/test_sandbox.py`. Tried with the real trial on the copy: `java -version`, `java_home -V` and a class of the project give their
result without a question. `gradle --version` and `./gradlew --version` are still stopped, at the lock files (phase 2).

Limits:

- Each JVM prints `Picked up JAVA_TOOL_OPTIONS: ...` on stderr. A test that compares the stderr of a Java program can fail on that.
- A program for which one of the two services matters could give another result in a trial than outside, unnoticed. None is known.
- `javac` that writes class files into the workspace is still asked for: a trial writes nothing there.

## Phase 2: build and test in the sandbox [done]

- [x] `java`, `javac` and the build and test tasks of Gradle are runners, as `cargo test` is: where the mode allows writing (`accept_edits`,
  `auto`), they run in the ordinary sandbox, and the user is asked only if that is not enough
- [x] a home directory for Gradle in the sandbox, kept for the session (decided by the user on 2026-12-27)
- [x] in `ask` mode an approved build stays in the sandbox

As built (2026-12-27): entries `java`, `javac`, `gradle`, `gradlew` in `commands.yaml`, `_tasks` in `permissions/classifier.py`,
`runtime/gradle.py`, tests in `tests/test_gradle.py`.

- **Tasks.** Every word has to be a task from a list (`build`, `check`, `test`, `assemble`, `clean`, `compileJava`, `installDist` and the like, also
  `:app:test`) and every option a listed one. Anything else is `unknown`, since a build script can give a name any meaning: `publishToMavenLocal`,
  `-p`, `--init-script`, `--scan`, a variable.
- **Home.** `GRADLE_USER_HOME` is in the temporary directory of the session. Installed distributions and JDKs are links, so nothing is copied and it
  works the same on Linux. The directory next to a distribution is a real one, for the lock of the wrapper.
- **Dependencies.** The documentation of Gradle says not to use a live cache for `GRADLE_RO_DEP_CACHE`, because of its locks. So the session has
  one of its own: the files are a link, the index is copied without locks, and a new copy is made when the index has changed.
- **No daemon**, through `gradle.properties` in that home.
- **Settings of the user** in `~/.gradle/gradle.properties` and `init.d` are not seen, since they often hold logins. A build that needs others from
  there fails. The first now also counts as a credential file: showing it is asked for.
- `java` is still tried read-only first where the mode asks (`tried` in `commands.yaml`).

Tried on the copy of the project with the real sandbox: `./gradlew clean build` (7 s, the first of the session), `cleanTest test` (3 s), `javac` and `java`.
With a dependency that was not downloaded, the build fails, the network is recognized as what it lacks, and with it the build passes. Nothing in
`~/.gradle` was touched, and no daemon was left.

The 81 commands of the long session, by what the policy now says:

| Mode | | Allowed | Tried first, then asked if stopped | Asked |
|---|---|---|---|---|
| `accept_edits` | before | 30 | 35 | 16 |
| | now | 58 | 15 | 8 |
| `ask` | before | 30 | 35 | 16 |
| | now | 31 | 17 | 33 |

Nearly all trials of Gradle were stopped, so "tried" meant a question there. **The session itself was in `ask` mode**, where every known write is asked
for, so the number of questions stays about the same. What changed there is what a yes means.

**A yes in `ask` mode** (decided by the user on 2026-12-27: the step after reading is writing, not access to credentials). If the mode asks about a line only
because it may write, an approval gives it what `accept_edits` would: the sandbox, with writing to the workspace. The question says "it runs in the sandbox".
The network, credential files or running outside are a second question, after a failure or when the agent asks. This holds for all runners (`npm test`,
`make test`) and for installers, not only for Java. As before, an approved line runs outside if something else in it is asked about: a command
that cannot be classified, a delete, a push. So do plain writes without code (`mkdir`, `git commit`). Built in `Gate._only_writes`
(`permissions/policy.py`).

A command that cannot be classified is not part of this (decided by the user on 2026-12-27). Without a notion of what it does, two questions in a row would
confuse more than they protect, so there is one, and it offers to run the command outside the sandbox right away and says so. On macOS the
read-only attempt still comes first, since it asks nothing.

*Invalidation note (2026-12-28):* Approved unclassified commands no longer leave the sandbox ([workspace_containment_concept.md](workspace_containment_concept.md) Phase 1, PR #38). Host execution is only for explicitly scoped or explicitly approved `outside` commands (PR #41).

Not tried: Android and Kotlin builds (Kotlin has a daemon of its own), and Maven, which stays `unknown`.

## Phase 3: what "always allow" covers [done]

- "Always allow `./gradlew`" was given for a build and then covered `publishToMavenLocal`, which wrote to `~/.m2` without a question.
- `javac` was never offered it, because words follow its options.

As built with phase 2 (2026-12-27): the name has all tasks (`gradlew clean test`), so another combination is asked for again, and there is none if
an option is not listed. `java` and `javac` are remembered by the program alone.

## Phase 4: Maven Central and Gradle through the gateway [done]

New versions of dependencies, plugins and Gradle itself come through the gateway of [registry_logins_concept.md](registry_logins_concept.md).

**Tried first** (2026-12-27, macOS, JDK 25, Gradle 9.7.1, with an empty cache): a dependency from Maven Central, a plugin, and the wrapper that fetches
another version of Gradle all work through the gateway, and a repository that is not on the list is refused by name.

- **Settings.** Gradle does not read `HTTPS_PROXY`. It and its wrapper take the proxy and the trust store from `gradle.properties`
  (`systemProp.https.proxyHost`, `systemProp.javax.net.ssl.trustStore`). So neither the command line nor `JAVA_TOOL_OPTIONS`, which every JVM prints,
  has the password of the route.
- **Certificate.** A PKCS #12 store with the certificate of the gateway alone, in the old algorithms that Java 8 reads too.
- **One home for each command with a route**, since a route is for one command. Its directories are links to those of the session, so
  downloads stay for later commands. The file with the password stays in the directory that only this command can read.
- **Hosts:** `repo.maven.apache.org`, `repo1.maven.org`, `plugins.gradle.org`, `services.gradle.org`, and `plugins-artifacts.gradle.org`, to which the plugin
  portal redirects. They are download hosts and never get a login. Any other (`jitpack.io`, Google's repository for Android) is asked for by name.

**When a build gets it.** Not by itself, unlike `npm ci`: a build also runs the code and the tests of the project. If it fails for lack of the network, the
user is asked for the package registries and not for the whole network, and "always allow" remembers that for these tasks. The agent gets the same if it
asks for `network`. Whoever says no to a host is not asked for the whole network next; this now holds for all tools.

As built (2026-12-27): `write_route` and `routed_home` in `runtime/gradle.py`, `AccessRules.asks_registries`, tests in `tests/test_gradle.py` and
`tests/test_access_runtime.py`.

**On Linux** (2026-12-27, Ubuntu 26.04, `bwrap`, Temurin JDKs): with each of the four JDKs the wrapper, a plugin and dependencies came through the gateway, and
the build and its tests passed, also without the network afterwards, in interactive and in headless sessions. With JDK 25 also from a Gradle home that was
filled outside the sandbox, which stayed unchanged. When several sandboxed commands of JDK 17 or later run at once and share `/tmp`, Java can print
`Cannot use file /tmp/hsperfdata_...`; it is harmless, but goes to stdout.

Not done: logins for private repositories (`~/.m2/settings.xml`, `~/.gradle/gradle.properties`), Maven itself, and other Java programs that load something.
A test that calls a server elsewhere is first offered the registries, and the network after that.

## Phase 5: a failed build behind a pipe [done]

`./gradlew build 2>&1 | tail -60` was reported as "Command succeeded with exit code 0" after `BUILD FAILED`. The model saw it in the text
here. This is not special to Java: in the recorded sessions (705 commands) 122 lines with a build or a test in front of a pipe reported 0, and the
output of up to 32 of them looks like a failure (a rough search for words such as `FAILED`).

As built (2026-12-27): if the exit code is 0 and a command that runs code is the first of a pipe, the result ends with "Exit code 0 does not say whether
`./gradlew build` succeeded: a pipe has the exit code of its last command. Look at the output." The command runs unchanged. There is no note for
plain reads (`grep x | head`), nor if the line has `pipefail` or `PIPESTATUS`. On the recorded commands it would have come 180 times, mostly for `pytest`,
Gradle, linters and `tsc`. `hidden_exits` in `permissions/access.py`, `_with_hidden_exits` in `runtime/permissions.py`.

Not covered: `npm test; echo done`, where the last command hides the exit code without a pipe, and a program in the middle of a pipe.
