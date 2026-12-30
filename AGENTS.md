# Agent Harness

Design: `SPEC.md`. Setup, layout and tests: `README.md`.

## Before pushing

- Install the hook runner with `uv tool install pre-commit`, then run `pre-commit install` once per checkout.
  Review the staged diff with `git diff --cached --check` and re-stage any fixes made by the hooks.
- For Python or harness changes, run `uv run --locked ruff check`,
  `uv run --locked ruff format --check src tests` and `uv run --locked pytest -ra`.
- For permission or sandbox changes, exercise the affected boundary. For settings app changes, run the relevant
  tests in `apps/settings/README.md`. For proposal edits, run `uv run python scripts/proposals_board.py --check`.
- In the PR, list the checks you ran, where they ran, and any relevant skips.

## Public repository content

Omit infrastructure details from proposals, commits, pull requests, and other public repository content. Leave out
specific host names, IP addresses, and user names, including when they appear in paths, command examples, or test
logs. Describe where verification ran as “on MacOS” or “on Linux.” Generic loopback addresses such as
`127.0.0.1` are fine in examples and local instructions.

## Proposals (`proposals/`)
Each `proposals/*.md` is one proposal that holds both the reasoning and the state of the work; the convention is
`proposals/README.md` (read it before writing or changing a proposal).

- Front matter on every proposal: `title`, `kind` (concept|plan|questions|experiment|audit), `status`
  (draft|agreed|active|done|parked|dropped), `created`, `updated`, optional `related`. The first paragraph stays a
  prose `Status: ...` line with the detail.
- Work items are headings that end in a state tag, `## Phase 2: subagents [doing]`: `open` (waits for the user's
  decision), `todo`, `doing`, `review` (built; waits for review, a commit or a deploy), `done`, `parked`, `dropped`.
  Checkboxes and table rows whose first cell is `ID state` are items too. Untagged headings are prose.
- When work changes an item, change its tag, the `Status:` line if it now says otherwise, the proposal's `status`
  and `updated`, in the same change. Work that is built but not yet reviewed by the user is `review`, not `done`.
- `uv run python scripts/proposals_board.py --check` after editing a proposal (no errors, no warnings);
  `--serve` shows the board (Proposals / Sections / All items, reader) on 127.0.0.1:8765, `--html PATH` writes
  it as one read-only file. Subdirectories and non-markdown files in `proposals/` are attachments.
- The served board writes two things: a state the user picks (that tag or the front-matter `status`, plus
  `updated`), and notes, appended to `proposals/INBOX.md` as unchecked boxes naming the proposal and item. Before
  working on a proposal, read `INBOX.md` for unchecked entries about it; act on them only as far as the user's
  request covers, record the outcome in the proposal and tick the entry. A state in a file may have been changed
  by the user on the board: do not set it back without a reason.
