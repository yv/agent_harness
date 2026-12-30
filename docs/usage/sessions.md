# Work in a session

The orchestrator can ask the **explorer** where behavior lives in the code, how a call flows, or which files an issue is likely to touch. The explorer uses text and structural search and returns evidence from the checkout. It is read-only. Ask for the relevant files and symbols when you want a result you can verify.

The **worker** handles a focused edit with a goal, writable paths, and an optional verification command. In **Ask**, approve the worker's assignment and file list once. Worker edits stay within that assignment and the worker reports actual changed files and the check result. The shell can write eligible caches and ignored build outputs needed for the task. The worker may need a narrower check if tests need network or credentials. If there is no shell sandbox, the worker's shell is restricted to reads and the orchestrator can run the check.

Project rules come from `AGENTS.md` files from the repository root to the working directory. Where a directory lacks `AGENTS.md`, the harness can use `CLAUDE.md` instead. Reopen the session or change its mode or model to reload those rules. ACP sessions can be reopened from the checkout where they started.

## Long tasks

The orchestrator periodically updates the plan and checks its remaining budget. The bundled turn budget is 400 model calls and four million uncached input and output tokens. Interactive sessions also have a two-dollar turn budget. The agent can end early when it repeats the same tool action. If a budget ends the turn, use a new message such as `continue` to resume with a fresh turn budget. Bundle settings can change these limits.

## Long conversations

The orchestrator compacts old messages when the configured token threshold or context-window fraction is reached. The default configuration uses the earlier of 400,000 tokens and 80% of the model window. Some model entries set a lower threshold. Compaction retains recent messages and carries forward user instructions, the plan, changed files, and a summary. Removed history is stored under the harness state directory and can be retrieved by the agent. Explorer and worker sessions default to returning their report as they approach a limit.

Use the client’s context indicator and [session trace](traces.md) to understand compaction, delegation, and cost. See [configuration](../reference/configuration.md) to change behavior in a bundle.
