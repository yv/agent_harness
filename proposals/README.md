# Proposals: convention

Each `proposals/*.md` file is one proposal: the reasoning and the state of the work live in the same text.
`scripts/proposals_board.py` reads the files and shows them as a board; nothing else stores state.
Reports, references and archived proposals in subdirectories are reader attachments and stay off the board.
Put fully superseded or parked proposals in `archive/`. Use relative paths such as `archive/old_proposal.md`
when linking to them. This README is not a proposal.

## Front matter

Every proposal starts with:

```yaml
---
title: Trace viewer
kind: concept        # concept | plan | questions | experiment | audit
status: active       # draft | agreed | active | done | parked | dropped
created: 2026-12-25
updated: 2026-12-25
related: [subagents_plan.md]      # optional, paths relative to this proposal
---
```

- `status` is the state of the proposal as a whole: `draft` (still being discussed), `agreed` (decided, work
  not started), `active` (work under way, or partly done with the rest still planned), `done`, `parked`
  (kept, not pursued now), `dropped`. A finished experiment or audit report is `done`.
- `created` is the day the proposal was first written; `updated` the day its content or any state in it last
  changed. Set `updated` in the same edit.
- The first paragraph after the title stays a prose line `Status: ...` with the detail the one word cannot
  carry (what is built, what is not deployed, deviations).

## Item states

A work item is a heading that ends in a state tag:

```markdown
## Phase 2: reviewer subagent [review]
```

| State | Meaning |
|---|---|
| `open` | a question or decision that waits for the user |
| `todo` | agreed, not started |
| `doing` | in progress |
| `review` | built; waits for the user's review, a commit or a deploy |
| `done` | finished |
| `parked` | not pursued now |
| `dropped` | will not be done |

Two more forms count as items, for lists of small things:

- a checkbox: `- [ ] text` is `todo`, `- [x] text` is `done`; a tag directly after the box overrides that
  (`- [ ] [parked] text`, for a point that is deferred or out of scope, or `[doing]`, `[open]`, `[dropped]`);
- a table row whose first cell is an id and a state: `| A3 done | ... |`. In such a table every row with an id
  carries a state.

Rules:

- Tags are lower case, in square brackets: the last thing on a heading line, after the box of a checkbox.
- A heading without a tag is prose and never an item. Tag a heading only if it is something to do or decide
  (a phase, an iteration, an option, an open question), not background or design sections.
- An untagged heading that directly contains checkboxes or table rows is shown as a group; its state is
  derived from them.
- Items nest: a tagged heading is the parent of tagged headings, checkboxes and rows below it. Keep the
  parent's tag true (`done` only when everything under it is done, parked or dropped).
- A proposal without any item is shown as one card with its `status`.
- When work changes an item, change its tag, the `Status:` line if it says otherwise, and `updated`, in the
  same change. Notes on what was built go under the item ("As built", or a dated note), not into the tag.
- Built differently from what the item says: the state says whether the work is finished, a dated note under
  the item (or at the end of a table row's text) says how it deviates.

## Board

```bash
uv run python scripts/proposals_board.py --check          # lint the convention (exit 1 on errors)
uv run python scripts/proposals_board.py --serve          # http://127.0.0.1:8765, re-reads on reload
uv run python scripts/proposals_board.py --html PATH      # one self-contained, read-only page
```

Views: Board (levels Proposals, columns by `status`; Sections, top-level items and groups; All items, every
leaf; choosing a proposal narrows the board to it), Proposals (table), Reader (the text with its state tags;
names of other proposals and of attachments are links), Inbox. The pill bar filters by proposal status.

With `--serve` the page can write, and only these two things:

- **Change a state**: the pencil on a card, or a state chip in the reader or the table, opens a dialog; picking
  a state rewrites that one tag (or the front-matter `status`) and sets `updated` to today. Nothing else is
  kept consistent for you: `--check` warns when a parent or the `status` no longer fits.
- **Leave a note**: the same dialog appends the text to `INBOX.md` in this directory.

## Inbox

`INBOX.md` holds notes captured on the board, one unchecked box each, with the proposal and, for an item, its
line, title and state at the time:

```markdown
- [ ] 2026-12-25 23:27 · `subagents_plan.md` line 116, "Phase 2: reviewer subagent" [doing]
  > Should the reviewer see the trace?
```

A note is a request or a remark for whoever works on that proposal next. Acting on one means: do or answer
it, record the outcome in the proposal itself (the inbox is not a place for results), tick the entry. Find the
item by its title; the line number is only where it was when the note was written. Ticked entries can be
deleted. `INBOX.md` and this README are not proposals.
