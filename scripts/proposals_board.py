#!/usr/bin/env python3
"""Board over proposals/*.md (convention: proposals/README.md).

    uv run python scripts/proposals_board.py --check [--strict]
    uv run python scripts/proposals_board.py --serve [--port 8765]
    uv run python scripts/proposals_board.py --html PATH
    uv run python scripts/proposals_board.py --json

The proposal files are the only place where state is stored. --serve can change a state in a file and
append notes to proposals/INBOX.md; everything else only reads.
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DIR = ROOT / "proposals"
INBOX = "INBOX.md"  # notes captured on the board
SKIP = {"readme.md", INBOX.lower()}  # files of the directory that are not proposals

DOC_STATES = ["draft", "agreed", "active", "done", "parked", "dropped"]
ITEM_STATES = ["open", "todo", "doing", "review", "done", "parked", "dropped"]
KINDS = ["concept", "plan", "questions", "experiment", "audit"]
REQUIRED = ["title", "kind", "status", "created", "updated"]
CLOSED = {"done", "parked", "dropped"}
# a proposal without items is shown among the items with this state
DOC_AS_ITEM = {"draft": "open", "agreed": "todo", "active": "doing", "done": "done",
               "parked": "parked", "dropped": "dropped"}

STATE_ALT = "|".join(ITEM_STATES)
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
TAG_RE = re.compile(r"\s*\[([A-Za-z]+)\]$")
CHECK_RE = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s+(.*)$")
ROW_RE = re.compile(r"^\s*\|\s*((?:[A-Z]{1,6}-?)?\d+[a-z]?)(?:\s+([A-Za-z]+))?\s*\|(.*)$")
BOX_TAG_RE = re.compile(rf"\[({STATE_ALT})\]\s+")
FENCE_RE = re.compile(r"^\s*(```|~~~)")


def plain(text: str, limit: int = 120) -> str:
    """Markdown inline text without markup, cut at a word."""
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[`*]", "", text).strip()
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(",;:(") + " …"
    return text


def split_front_matter(text: str):
    """-> (meta dict or None, error or None, body, number of lines removed)."""
    if not text.startswith("---\n"):
        return None, None, text, 0
    end = text.find("\n---\n", 3)
    if end < 0:
        return None, "front matter is not closed", text, 0
    raw = text[4:end + 1]
    offset = raw.count("\n") + 2
    try:
        meta = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        return None, f"front matter is not valid YAML: {exc}", text[end + 5:], offset
    if not isinstance(meta, dict):
        return None, "front matter is not a mapping", text[end + 5:], offset
    return meta, None, text[end + 5:], offset


def derived_state(states: list[str]) -> str:
    remaining = [s for s in states if s not in CLOSED]
    if not remaining:
        if "done" in states or not states:
            return "done"
        return "parked" if "parked" in states else "dropped"
    if all(s == "review" for s in remaining):
        return "review"
    started = any(s in ("doing", "review", "done") for s in states)
    if not started:
        return "open" if all(s == "open" for s in remaining) else "todo"
    return "doing"


def parse_doc(path: Path, key: str | None = None) -> dict:
    text = path.read_text(encoding="utf-8")
    meta, fm_error, body, offset = split_front_matter(text)
    doc = {
        "file": key or path.name, "meta": meta or {}, "title": None, "statusNote": None,
        "items": [], "problems": [], "body": body, "offset": offset,
    }
    problems = doc["problems"]
    if fm_error:
        problems.append(("error", 1, fm_error))
    elif meta is None:
        problems.append(("error", 1, "no front matter"))

    items: list[dict] = []
    by_id: dict[str, dict] = {}
    stack: list[dict] = []  # headings above the current line: {level, title, line, item}
    in_fence = False
    table: dict | None = None  # the table being read: {"stated": bool, "bare": [(line, id)]}

    def close_table():
        nonlocal table
        if table and table["stated"]:
            for line_no, row_id in table["bare"]:
                problems.append(("warning", line_no, f"table row {row_id} has no state"))
            for line_no, row_id, word in table["odd"]:
                problems.append(("error", line_no, f"table row {row_id}: '{word}' is not a state"))
        table = None

    def add(kind, title, state, line_no, parent, level=None, explicit=True):
        item = {
            "id": f"{path.name}:{line_no}", "doc": path.name, "kind": kind, "title": title,
            "state": state, "line": line_no, "parent": parent["id"] if parent else None,
            "level": level, "children": [], "explicit": explicit,
            "section": next((h["title"] for h in reversed(stack) if h["line"] != line_no), None),
        }
        items.append(item)
        by_id[item["id"]] = item
        if parent:
            parent["children"].append(item["id"])
        return item

    def tagged_ancestor():
        return next((h["item"] for h in reversed(stack) if h["item"]), None)

    def leaf_parent():
        """The item a checkbox or row belongs to; an untagged heading becomes a group."""
        if not stack:
            return None
        head = stack[-1]
        if head["item"] is None:
            above = next((h["item"] for h in reversed(stack[:-1]) if h["item"]), None)
            head["item"] = add("group", head["title"], "todo", head["line"], above,
                               level=head["level"], explicit=False)
        return head["item"]

    lines = body.split("\n")
    for index, line in enumerate(lines):
        line_no = index + 1 + offset
        if FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not line.lstrip().startswith("|"):
            close_table()

        heading = HEADING_RE.match(line)
        if heading:
            level, title = len(heading.group(1)), heading.group(2)
            if level == 1 and doc["title"] is None:
                doc["title"] = plain(title, 200)
                continue
            state = None
            tag = TAG_RE.search(title)
            if tag:
                word = tag.group(1)
                if word in ITEM_STATES:
                    state, title = word, title[:tag.start()]
                elif word.lower() in ITEM_STATES:
                    problems.append(("error", line_no, f"state tag [{word}] must be lower case"))
                elif word.islower():
                    problems.append(("warning", line_no, f"[{word}] at the end of a heading is not a state"))
            while stack and stack[-1]["level"] >= level:
                stack.pop()
            entry = {"level": level, "title": plain(title, 200), "line": line_no, "item": None}
            if state:
                parent = tagged_ancestor()
                stack.append(entry)
                entry["item"] = add("heading", entry["title"], state, line_no, parent, level=level)
            else:
                stack.append(entry)
            continue

        check = CHECK_RE.match(line)
        if check:
            title, state = check.group(2), "done" if check.group(1) in "xX" else "todo"
            tag = BOX_TAG_RE.match(title)  # "- [ ] [parked] text": the tag follows the box
            if tag:
                state, title = tag.group(1), title[tag.end():]
            add("check", plain(title), state, line_no, leaf_parent())
            continue

        row = ROW_RE.match(line)
        if row:
            table = table or {"stated": False, "bare": [], "odd": []}
            row_id, word, rest = row.group(1), row.group(2), row.group(3)
            if word is None:
                table["bare"].append((line_no, row_id))
            elif word in ITEM_STATES:
                table["stated"] = True
                cell = rest.split("|")[0]
                add("row", f"{row_id} · {plain(cell)}", word, line_no, leaf_parent())
            else:  # "Q4 identity" is a label, unless other rows of the table carry states
                table["odd"].append((line_no, row_id, word))
            continue

        if doc["statusNote"] is None and line.startswith("Status:"):
            note = [line]
            for more in lines[index + 1:]:
                if not more.strip():
                    break
                note.append(more)
            doc["statusNote"] = plain(" ".join(note)[len("Status:"):], 400)
    close_table()

    # states of groups and progress, children before parents
    for item in reversed(items):
        if not item["children"]:
            continue
        leaves = []
        for child_id in item["children"]:
            child = by_id[child_id]
            leaves.extend(child.get("leafStates") or [child["state"]])
        item["leafStates"] = leaves
        counted = [s for s in leaves if s not in ("parked", "dropped")]
        item["progress"] = [sum(s == "done" for s in counted), len(counted)]
        if item["kind"] == "group":
            item["state"] = derived_state(leaves)
        elif item["state"] == "done" and any(s not in CLOSED for s in leaves):
            problems.append(("warning", item["line"],
                             f"'{item['title']}' is [done] but has unfinished items below it"))
    for item in items:
        item.pop("leafStates", None)
    doc["items"] = items
    return doc


def git_date(path: Path) -> dt.date | None:
    try:
        out = subprocess.run(["git", "log", "-1", "--format=%as", "--", str(path)], cwd=path.parent, check=False,
                             capture_output=True, text=True, timeout=10).stdout.strip()
        return dt.date.fromisoformat(out) if out else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def check_doc(doc: dict, directory: Path) -> list[tuple[str, int, str]]:
    problems = list(doc["problems"])
    meta = doc["meta"]
    if not meta:
        return problems
    for key in REQUIRED:
        if meta.get(key) in (None, ""):
            problems.append(("error", 1, f"front matter: '{key}' is missing"))
    if meta.get("kind") and meta["kind"] not in KINDS:
        problems.append(("error", 1, f"front matter: kind '{meta['kind']}' is not one of {', '.join(KINDS)}"))
    if meta.get("status") and meta["status"] not in DOC_STATES:
        problems.append(("error", 1, f"front matter: status '{meta['status']}' is not one of {', '.join(DOC_STATES)}"))
    dates = {}
    for key in ("created", "updated"):
        value = meta.get(key)
        if value is None:
            continue
        if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
            dates[key] = value
        else:
            problems.append(("error", 1, f"front matter: '{key}' is not a date (YYYY-MM-DD)"))
    if len(dates) == 2 and dates["created"] > dates["updated"]:
        problems.append(("error", 1, "front matter: 'created' is after 'updated'"))
    related = meta.get("related") or []
    if not isinstance(related, list):
        problems.append(("error", 1, "front matter: 'related' is not a list"))
        related = []
    for name in related:
        if not (directory / str(name)).is_file():
            problems.append(("error", 1, f"front matter: related file '{name}' does not exist"))
    if "updated" in dates:
        path = directory / doc["file"]
        changed = max(filter(None, [git_date(path), dt.date.fromtimestamp(path.stat().st_mtime)]))
        if changed > dates["updated"]:
            problems.append(("warning", 1, f"file changed on {changed}, 'updated' says {dates['updated']}"))
    states = [i["state"] for i in doc["items"] if not i["children"]]
    if meta.get("status") == "done" and any(s not in CLOSED for s in states):
        problems.append(("warning", 1, "status is done but some items are not finished"))
    if meta.get("status") in ("draft", "agreed") and any(s in ("doing", "review") for s in states):
        problems.append(("warning", 1, f"status is {meta['status']} but some items are in progress"))
    return sorted(problems, key=lambda p: p[1])


def load(directory: Path) -> list[dict]:
    return [parse_doc(p) for p in sorted(directory.glob("*.md")) if p.name.lower() not in SKIP]


# ----------------------------------------------------------------------------- page

def reference_names(directory: Path) -> dict[str, str]:
    """Ways a text names a file in the directory -> its key (file name, or sub/dir.md for attachments)."""
    names: dict[str, str] = {}
    for path in sorted(directory.glob("*.md")):
        if path.name.lower() not in SKIP:
            names[path.name] = names[f"{directory.name}/{path.name}"] = path.name
    for path in sorted(directory.glob("*/*.md")):
        key = path.relative_to(directory).as_posix()
        names[key] = names[f"{directory.name}/{key}"] = key
        names.setdefault(path.name, key)
    return names


def link_docs(out: str, names: dict[str, str]) -> str:
    """`other.md` and [text](other.md) become links that open the file in the reader."""
    def target(name):
        key = names.get(name)
        return key and f'data-open="{html.escape(key)}" href="#view=reader&amp;doc={html.escape(key)}"'

    def code(match):
        attrs = target(match.group(1))
        return f"<a {attrs}>{match.group(0)}</a>" if attrs else match.group(0)

    def anchor(match):
        attrs = target(match.group(1))
        return f"<a {attrs}>" if attrs else match.group(0)

    out = re.sub(r'<a href="([\w./-]+\.md)(?:#[^"]*)?">', anchor, out)
    return re.sub(r"<code>([\w./-]+\.md)</code>", code, out)


def render_body(doc: dict, names: dict[str, str] | None = None) -> str:
    """The proposal as HTML; items get the id L<line> and their tags become chips."""
    try:
        from markdown_it import MarkdownIt
    except ImportError:
        return f"<pre>{html.escape(doc['body'])}</pre>"
    md = MarkdownIt("commonmark", {"html": False}).enable("table")
    tokens = md.parse(doc["body"])
    for token in tokens:
        if token.map and token.type in ("heading_open", "tr_open", "list_item_open"):
            token.attrSet("id", f"L{token.map[0] + 1 + doc['offset']}")
    out = md.renderer.render(tokens, md.options, {})
    chip = r'<span class="chip s-\1">\1</span>'
    out = re.sub(rf"\s*\[({STATE_ALT})\](?=</h[1-6]>)", " " + chip, out)
    out = re.sub(rf"(<td[^>]*>(?:[A-Z]{{1,6}}-?)?\d+[a-z]?) ({STATE_ALT})(?=</td>)",
                 r'\1 <span class="chip s-\2">\2</span>', out)
    out = re.sub(r"(<li[^>]*>\s*(?:<p>)?)\[[xX]\]", r'\1<span class="box on">✓</span>', out)
    out = re.sub(r"(<li[^>]*>\s*(?:<p>)?)\[ \]", r'\1<span class="box"></span>', out)
    out = re.sub(rf'(<span class="box[^>]*>[^<]*</span>)\s*\[({STATE_ALT})\]', r'\1<span class="chip s-\2">\2</span>', out)
    return link_docs(out, names or {})


def model(directory: Path) -> dict:
    names = reference_names(directory)
    docs = []
    for doc in load(directory):
        meta = doc["meta"]
        leaves = [i["state"] for i in doc["items"] if not i["children"]]
        counted = [s for s in leaves if s not in ("parked", "dropped")]
        status = meta.get("status") if meta.get("status") in DOC_STATES else "draft"
        docs.append({
            "file": doc["file"], "title": meta.get("title") or doc["title"] or doc["file"],
            "kind": meta.get("kind"), "status": status,
            "created": str(meta.get("created") or ""), "updated": str(meta.get("updated") or ""),
            "related": [str(r) for r in (meta.get("related") or [])] if isinstance(meta.get("related"), list) else [],
            "statusNote": doc["statusNote"], "asItem": DOC_AS_ITEM[status],
            "progress": [sum(s == "done" for s in counted), len(counted)],
            "open": sum(s == "open" for s in leaves), "review": sum(s == "review" for s in leaves),
            "problems": len(check_doc(doc, directory)),
            "items": [{k: i[k] for k in ("id", "kind", "title", "state", "line", "parent", "section", "explicit")}
                      | {"children": len(i["children"]), "progress": i.get("progress")} for i in doc["items"]],
            "html": render_body(doc, names),
        })
    attachments = []
    for path in sorted(directory.glob("*/*.md")):
        doc = parse_doc(path, key=path.relative_to(directory).as_posix())
        attachments.append({"file": doc["file"], "title": doc["title"] or doc["file"], "attachment": True,
                            "items": [], "html": render_body(doc, names)})
    inbox = {"file": INBOX, "open": 0, "html": ""}
    inbox_path = directory / INBOX
    if inbox_path.is_file():
        text = inbox_path.read_text(encoding="utf-8")
        inbox["open"] = len(re.findall(r"^- \[ \]", text, flags=re.MULTILINE))
        inbox["html"] = render_body({"body": text, "offset": 0}, names)
    return {"generated": dt.datetime.now().strftime("%Y-%m-%d %H:%M"), "docStates": DOC_STATES,
            "itemStates": ITEM_STATES, "docs": docs, "attachments": attachments, "inbox": inbox,
            "dir": directory.name}


def page(directory: Path, live: bool = False) -> str:
    data = json.dumps(model(directory), ensure_ascii=False).replace("</", "<\\/")
    return PAGE.replace("/*DATA*/null", data).replace("/*LIVE*/false", "true" if live else "false")


# ----------------------------------------------------------------------------- edits from the page (--serve)

class EditError(Exception):
    """A change the page asked for cannot be made; the message is shown to the user."""


def known_files(directory: Path) -> set[str]:
    return set(reference_names(directory).values())


def set_state(directory: Path, file: str, line: int | None, old: str, new: str) -> None:
    """Rewrite one state in a proposal (an item's tag, or the front-matter status) and bump `updated`."""
    if file not in known_files(directory) or "/" in file:
        raise EditError("Unknown proposal.")
    path = directory / file
    text = path.read_text(encoding="utf-8")
    lines = text.split("\n")
    end = lines.index("---", 1) if lines and lines[0] == "---" and "---" in lines[1:] else 0
    stale = "The file changed since the page was loaded. Reload and try again."
    if line is None:
        if new not in DOC_STATES:
            raise EditError(f"'{new}' is not a proposal status.")
        at = next((k for k in range(1, end) if re.match(r"status:\s*\S+\s*$", lines[k])), None)
        if at is None:
            raise EditError("This proposal has no status in its front matter.")
        if lines[at].split(":", 1)[1].strip() != old:
            raise EditError(stale)
        lines[at] = f"status: {new}"
    else:
        if new not in ITEM_STATES:
            raise EditError(f"'{new}' is not an item state.")
        item = next((i for i in parse_doc(path)["items"] if i["line"] == line), None)
        if item is None or item["state"] != old or not item["explicit"]:
            raise EditError(stale)
        raw = lines[line - 1]
        if item["kind"] == "heading":
            changed = re.sub(rf"\[{old}\](\s*#*\s*)$", rf"[{new}]\1", raw)
        elif item["kind"] == "row":
            changed = re.sub(rf"^(\s*\|\s*(?:[A-Z]{{1,6}}-?)?\d+[a-z]?)\s+{old}(\s*\|)", rf"\1 {new}\2", raw)
        else:
            box = re.match(rf"^(\s*[-*]\s+)\[[ xX]\]\s+(?:\[(?:{STATE_ALT})\]\s+)?(.*)$", raw)
            if not box:
                raise EditError(stale)
            tag = "" if new in ("todo", "done") else f"[{new}] "
            changed = f"{box.group(1)}[{'x' if new == 'done' else ' '}] {tag}{box.group(2)}"
        if changed == raw:
            raise EditError(stale)
        lines[line - 1] = changed
    today = dt.date.today().isoformat()
    for k in range(1, end):
        if lines[k].startswith("updated:"):
            lines[k] = f"updated: {today}"
    path.write_text("\n".join(lines), encoding="utf-8")


INBOX_HEAD = """# Inbox

Notes captured on the proposals board (`scripts/proposals_board.py --serve`). Each entry names the proposal,
and the item in it, that the note is about. Whoever acts on an entry records the outcome in that proposal
and ticks the entry here; ticked entries can be deleted.
"""


def add_note(directory: Path, file: str, line: int | None, text: str) -> None:
    """Append a note about a proposal (or one item of it) to INBOX.md."""
    text = text.strip()
    if not text:
        raise EditError("The note is empty.")
    if file not in known_files(directory):
        raise EditError("Unknown proposal.")
    where = f"`{file}`"
    if line is not None:
        item = next((i for i in parse_doc(directory / file)["items"] if i["line"] == line), None)
        if item is None:
            raise EditError("The file changed since the page was loaded. Reload and try again.")
        title = item["title"].replace('"', "'")
        where += f' line {line}, "{title}" [{item["state"]}]'
    stamp = dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    body = "\n".join(f"  > {part}".rstrip() for part in text.split("\n"))
    path = directory / INBOX
    current = path.read_text(encoding="utf-8") if path.is_file() else INBOX_HEAD
    path.write_text(f"{current.rstrip()}\n\n- [ ] {stamp} · {where}\n{body}\n", encoding="utf-8")


PAGE = r"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Proposals</title>
<style>
:root { color-scheme: light dark; --bg:#f3f4f6; --card:#fff; --text:#1c2026; --muted:#667085; --line:#dfe3e8;
  --accent:#2f6fde; --open:#b45309; --todo:#667085; --doing:#2f6fde; --review:#7c3aed; --done:#15803d;
  --parked:#8a8f98; --dropped:#8a8f98; --draft:#b45309; --agreed:#667085; --active:#2f6fde; }
@media (prefers-color-scheme: dark) { :root { --bg:#14171c; --card:#1e2229; --text:#e6e8eb; --muted:#98a2b3;
  --line:#2e343d; --accent:#6ea0ff; --open:#f0a34a; --todo:#98a2b3; --doing:#6ea0ff; --review:#b494ff;
  --done:#4cc27a; --draft:#f0a34a; --agreed:#98a2b3; --active:#6ea0ff; } }
* { box-sizing: border-box; }
body { margin:0; font:14px/1.45 Inter, system-ui, sans-serif; background:var(--bg); color:var(--text); }
button { font:inherit; color:inherit; }
header { display:flex; flex-wrap:wrap; gap:10px 16px; align-items:center; padding:10px 20px; background:var(--card);
  border-bottom:1px solid var(--line); position:sticky; top:0; z-index:2; }
header h1 { font-size:16px; margin:0 8px 0 0; }
.seg { display:inline-flex; border:1px solid var(--line); border-radius:7px; overflow:hidden; }
.seg button { border:0; background:none; padding:5px 11px; cursor:pointer; }
.seg button + button { border-left:1px solid var(--line); }
.seg button.on { background:var(--accent); color:#fff; }
select, label.opt { font:inherit; color:var(--text); }
select { background:var(--card); border:1px solid var(--line); border-radius:7px; padding:5px 8px; max-width:320px; }
.stamp { margin-left:auto; color:var(--muted); font-size:12px; }
main { padding:16px 20px 40px; }
.pills { display:flex; flex-wrap:wrap; gap:6px; margin-bottom:12px; }
.pill { border:1px solid var(--line); background:var(--card); border-radius:14px; padding:3px 12px; cursor:pointer; }
.pill span { color:var(--muted); margin-left:3px; }
.pill.on { background:var(--accent); border-color:var(--accent); color:#fff; } .pill.on span { color:#fff; }
.spill { border:1px solid currentColor; background:none; border-radius:14px; padding:3px 12px; cursor:pointer; font-weight:500; }
.spill.on { box-shadow:inset 0 0 0 2px currentColor; font-weight:700; cursor:default; }
.docbar { background:var(--card); border:1px solid var(--line); border-radius:9px; padding:12px 14px; margin-bottom:14px; }
.docbar h2 { margin:0 0 4px; font-size:16px; } .docbar p { margin:6px 0 0; color:var(--muted); max-width:110ch; }
.meta { color:var(--muted); font-size:12px; }
a { color:var(--accent); }
.board { display:grid; grid-auto-flow:column; grid-auto-columns:minmax(230px, 1fr); gap:12px; align-items:start; overflow-x:auto; }
.col h3 { margin:0 0 8px; font-size:12px; text-transform:uppercase; letter-spacing:.05em; display:flex; gap:6px; align-items:center; }
.col h3 i { width:8px; height:8px; border-radius:50%; display:inline-block; }
.col h3 span { color:var(--muted); font-weight:400; }
.card { position:relative; background:var(--card); border:1px solid var(--line); border-left:4px solid var(--hue);
  border-radius:8px; padding:8px 30px 8px 10px; margin-bottom:8px; cursor:pointer; }
.card:hover { border-color:var(--accent); border-left-color:var(--hue); }
.card .t { font-weight:500; } .card .sub { color:var(--muted); font-size:12px; margin-top:3px; }
.card .derived { font-style:italic; }
.edit { position:absolute; top:4px; right:4px; border:0; background:none; color:var(--muted); cursor:pointer; padding:2px 5px; border-radius:5px; }
.edit:hover { background:var(--bg); color:var(--text); }
.chipbtn { border:0; background:none; padding:0; cursor:pointer; }
.static .edit, .static .noteless { display:none; } .static .chipbtn { cursor:default; }
.bar { height:4px; background:var(--line); border-radius:2px; margin-top:6px; overflow:hidden; }
.bar b { display:block; height:100%; background:var(--done); }
.chip { display:inline-block; font-size:11px; font-weight:600; padding:0 7px; border-radius:9px; border:1px solid currentColor;
  vertical-align:middle; white-space:nowrap; }
.empty { color:var(--muted); font-size:12px; padding:4px 2px; }
table.docs { width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--line); border-radius:9px; }
table.docs th, table.docs td { text-align:left; padding:8px 10px; border-bottom:1px solid var(--line); vertical-align:top; }
table.docs th { font-size:12px; color:var(--muted); cursor:pointer; white-space:nowrap; }
table.docs a { cursor:pointer; font-weight:500; }
.reader { display:grid; grid-template-columns:260px minmax(0, 1fr); gap:20px; align-items:start; }
.outline { position:sticky; top:64px; max-height:calc(100vh - 80px); overflow:auto; font-size:13px; }
.outline a { display:block; padding:3px 0; color:var(--text); text-decoration:none; cursor:pointer; }
.outline a.l1 { padding-left:14px; color:var(--muted); }
.doc { background:var(--card); border:1px solid var(--line); border-radius:9px; padding:8px 28px 28px; max-width:100ch; overflow-x:auto; }
.doc h1 { font-size:22px; } .doc h2 { font-size:18px; margin-top:28px; } .doc h3 { font-size:15px; }
.doc table { border-collapse:collapse; font-size:13px; } .doc th, .doc td { border:1px solid var(--line); padding:4px 8px; vertical-align:top; }
.doc code { font-size:12.5px; background:var(--bg); padding:1px 4px; border-radius:4px; }
.doc pre { background:var(--bg); padding:10px; border-radius:6px; overflow:auto; } .doc pre code { padding:0; }
.doc blockquote { margin:4px 0 4px 0; padding-left:12px; border-left:3px solid var(--line); white-space:pre-wrap; }
.doc .hit { outline:2px solid var(--accent); outline-offset:3px; border-radius:3px; }
body:not(.static) .doc.live .chip, body:not(.static) .doc.live .box { cursor:pointer; }
.box { display:inline-block; width:14px; height:14px; border:1.5px solid var(--muted); border-radius:3px; margin-right:6px;
  vertical-align:-2px; font-size:11px; line-height:11px; text-align:center; }
.box.on { background:var(--done); border-color:var(--done); color:#fff; }
dialog { border:1px solid var(--line); border-radius:10px; background:var(--card); color:var(--text); padding:18px 20px; width:min(560px, 92vw); }
dialog::backdrop { background:rgba(0,0,0,.35); }
dialog h3 { margin:0 0 2px; font-size:16px; } dialog .pills { margin:14px 0 4px; }
dialog textarea { width:100%; min-height:110px; margin-top:12px; font:inherit; color:inherit; background:var(--bg);
  border:1px solid var(--line); border-radius:7px; padding:8px; resize:vertical; }
dialog .row { display:flex; gap:8px; align-items:center; margin-top:10px; flex-wrap:wrap; }
.btn { border:1px solid var(--line); background:var(--card); border-radius:7px; padding:5px 12px; cursor:pointer; }
.btn.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
#dlgMsg { color:var(--open); font-size:12px; }
@media (max-width: 800px) { .reader { grid-template-columns:1fr; } .outline { position:static; max-height:none; } }
</style>
<style id="states"></style></head>
<body>
<header>
  <h1>Proposals</h1>
  <div class="seg" id="view"></div>
  <div class="seg" id="level"></div>
  <select id="doc"></select>
  <label class="opt"><input type="checkbox" id="closed"> parked / dropped</label>
  <span class="stamp" id="stamp"></span>
</header>
<main id="main"></main>
<dialog id="dlg">
  <h3 id="dlgTitle"></h3><div class="meta" id="dlgMeta"></div>
  <div class="pills" id="dlgStates"></div>
  <textarea id="dlgNote" placeholder="Note for the agent. It is saved to INBOX.md with a reference to this proposal or item."></textarea>
  <div class="row"><button class="btn primary" id="dlgSave">Save note</button><button class="btn" id="dlgRead">Open in reader</button>
    <button class="btn" id="dlgClose">Close</button><span id="dlgMsg"></span></div>
</dialog>
<script>
const DATA = /*DATA*/null, LIVE = /*LIVE*/false;
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const docs = DATA.docs, extras = DATA.attachments;
const byFile = Object.fromEntries([...docs, ...extras].map((d) => [d.file, d]));
docs.forEach((d, i) => { d.hue = `hsl(${Math.round(i * 360 / docs.length)} 55% 55%)`; });
$('states').textContent = [...DATA.itemStates, ...DATA.docStates].map((s) => `.s-${s}{color:var(--${s})}`).join('');
if (!LIVE) document.body.classList.add('static');

const state = { view: 'board', level: 'sections', doc: '', closed: false, line: '', sort: 'updated', status: '' };
function readHash() {
  for (const [k, v] of new URLSearchParams(location.hash.slice(1))) if (k in state) state[k] = k === 'closed' ? v === '1' : v;
  if (state.doc && !byFile[state.doc]) state.doc = '';
}
function go(patch) {
  Object.assign(state, patch);
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(state)) if (v) p.set(k, v === true ? '1' : v);
  history.pushState(null, '', '#' + p);
  render();
}
const chip = (s) => `<span class="chip s-${s}">${s}</span>`;
const progress = (p) => (p && p[1] ? `<div class="bar"><b style="width:${Math.round(100 * p[0] / p[1])}%"></b></div>` : '');
const counts = (p) => (p && p[1] ? `${p[0]}/${p[1]} done` : '');
const editKey = (file, line) => esc(file) + '|' + (line || '');
const editButton = (file, line) => `<button class="edit" data-edit="${editKey(file, line)}" title="Change the state or leave a note">✎</button>`;

function seg(id, options, key) {
  $(id).innerHTML = options.map(([v, label]) => `<button data-v="${v}" class="${state[key] === v ? 'on' : ''}">${label}</button>`).join('');
  $(id).onclick = (e) => { const v = e.target.dataset.v; if (v) go({ [key]: v, line: '' }); };
}

// proposals after the status pill bar
const shownDocs = () => (state.status ? docs.filter((d) => d.status === state.status) : docs);
function statusPills() {
  const count = (s) => docs.filter((d) => d.status === s).length;
  const pills = [['', 'All', docs.length]].concat(DATA.docStates.filter(count).map((s) => [s, s, count(s)]));
  return `<div class="pills">${pills.map(([v, label, n]) =>
    `<button class="pill ${state.status === v ? 'on' : ''}" data-status="${v}">${label} <span>${n}</span></button>`).join('')}</div>`;
}

function cards() {
  // -> {states, cards: [{state, html}]} for the current level and proposal
  const card = (d, line, read, inner) => `<div class="card" style="--hue:${d.hue}" data-doc="${esc(d.file)}"${line ? ` data-line="${line}"` : ''}${read ? ' data-read="1"' : ''}>
    ${inner}${editButton(d.file, line)}</div>`;
  if (state.level === 'proposals' && !state.doc) {
    return { states: DATA.docStates, cards: shownDocs().map((d) => ({ state: d.status, html: card(d, '', false,
      `<div class="t">${esc(d.title)}</div>
       <div class="sub">${esc(d.kind || '')} · updated ${esc(d.updated || '?')}${d.open ? ` · ${d.open} open` : ''}${d.review ? ` · ${d.review} to review` : ''}
       ${d.progress[1] ? ' · ' + counts(d.progress) : ''}</div>${progress(d.progress)}`) })) };
  }
  const out = [];
  for (const d of state.doc ? [byFile[state.doc]] : shownDocs()) {
    const items = state.level === 'all' ? d.items.filter((i) => !i.children) : d.items.filter((i) => !i.parent);
    if (!items.length) {
      out.push({ state: d.asItem, html: card(d, '', true,
        `<div class="t">${esc(d.title)}</div><div class="sub">whole proposal · ${esc(d.status)}</div>`) });
    }
    for (const i of items) {
      const where = [state.doc ? '' : d.title, state.level === 'all' && i.section && i.section !== i.title ? i.section : ''].filter(Boolean).join(' › ');
      out.push({ state: i.state, html: card(d, i.line, false, `<div class="t">${esc(i.title)}</div>
        <div class="sub">${esc(where)}${i.children ? `${where ? ' · ' : ''}<span class="${i.explicit ? '' : 'derived'}">${counts(i.progress)}</span>` : ''}</div>
        ${i.children ? progress(i.progress) : ''}`) });
    }
  }
  return { states: DATA.itemStates, cards: out };
}

function renderBoard() {
  const { states, cards: list } = cards();
  const cols = states.filter((s) => state.closed || (s !== 'parked' && s !== 'dropped') || s === state.status);
  const hidden = list.filter((c) => !cols.includes(c.state)).length;
  let head = statusPills();
  if (state.doc) {
    const d = byFile[state.doc];
    head = `<div class="docbar"><h2>${esc(d.title)} <button class="chipbtn" data-edit="${editKey(d.file)}">${chip(d.status)}</button></h2>
      <div class="meta"><a href="#" data-open="${esc(d.file)}">${esc(d.file)}</a> · ${esc(d.kind || '')} · created ${esc(d.created || '?')} · updated ${esc(d.updated || '?')}
      ${d.related.length ? ' · related: ' + d.related.map((r) => byFile[r] ? `<a href="#" data-doc="${esc(r)}">${esc(byFile[r].title)}</a>` : esc(r)).join(', ') : ''}
      <span class="noteless"> · <a href="#" data-edit="${editKey(d.file)}">status / note</a></span></div>
      ${d.statusNote ? `<p>${esc(d.statusNote)}</p>` : ''}</div>`;
  }
  $('main').innerHTML = head + `<div class="board">${cols.map((s) => {
    const mine = list.filter((c) => c.state === s);
    return `<div class="col"><h3><i style="background:var(--${s})"></i>${s} <span>${mine.length}</span></h3>
      ${mine.map((c) => c.html).join('') || '<div class="empty">nothing</div>'}</div>`;
  }).join('')}</div>${hidden ? `<p class="meta">${hidden} parked or dropped not shown.</p>` : ''}`;
}

function renderTable() {
  const key = state.sort;
  const rows = [...shownDocs()].sort((a, b) => (key === 'title' || key === 'kind' ? String(a[key]).localeCompare(String(b[key]))
    : key === 'status' ? DATA.docStates.indexOf(a.status) - DATA.docStates.indexOf(b.status)
    : String(b[key]).localeCompare(String(a[key]))));
  const th = (k, label) => `<th data-sort="${k}">${label}${key === k ? ' ↓' : ''}</th>`;
  $('main').innerHTML = statusPills() + `<table class="docs"><thead><tr>${th('title', 'Proposal')}${th('kind', 'Kind')}${th('status', 'Status')}
    ${th('created', 'Created')}${th('updated', 'Updated')}<th>Items</th><th>Open</th><th>Review</th><th>Check</th></tr></thead><tbody>
    ${rows.map((d) => `<tr><td><a data-doc="${esc(d.file)}">${esc(d.title)}</a><div class="meta"><a data-open="${esc(d.file)}">${esc(d.file)}</a></div></td>
      <td>${esc(d.kind || '')}</td><td><button class="chipbtn" data-edit="${editKey(d.file)}">${chip(d.status)}</button></td>
      <td>${esc(d.created)}</td><td>${esc(d.updated)}</td>
      <td style="min-width:90px">${counts(d.progress)}${progress(d.progress)}</td><td>${d.open || ''}</td><td>${d.review || ''}</td>
      <td>${d.problems ? d.problems + ' ⚠' : ''}</td></tr>`).join('')}</tbody></table>`;
}

function renderReader() {
  const d = byFile[state.doc] || docs[0];
  if (!d) { $('main').innerHTML = '<p class="empty">No proposals.</p>'; return; }
  const depth = (i) => (i.parent ? 1 : 0);
  const head = d.attachment ? `<div class="meta">attachment · ${esc(d.file)}</div>`
    : `<div class="meta"><button class="chipbtn" data-edit="${editKey(d.file)}">${chip(d.status)}</button> ${esc(d.kind || '')} · updated ${esc(d.updated || '?')}
       <span class="noteless"> · <a href="#" data-edit="${editKey(d.file)}">note</a></span></div>`;
  $('main').innerHTML = `<div class="reader"><nav class="outline">${head}
    ${d.items.filter((i) => i.kind !== 'row' && i.kind !== 'check').map((i) => `<a class="l${depth(i)}" data-line="${i.line}">${chip(i.state)} ${esc(i.title)}</a>`).join('')
      || (d.attachment ? '' : '<p class="empty">No items.</p>')}</nav><article class="doc live" data-file="${esc(d.file)}">${d.html}</article></div>`;
  if (state.line) {
    const el = document.getElementById('L' + state.line);
    if (el) { el.classList.add('hit'); el.scrollIntoView({ block: 'center' }); }
  } else window.scrollTo(0, 0);
}

function renderInbox() {
  $('main').innerHTML = `<article class="doc">${DATA.inbox.html
    || `<h1>Inbox</h1><p class="empty">No notes yet. Use ✎ on a card, or a state chip in the reader, to leave one; it is written to ${esc(DATA.dir)}/${esc(DATA.inbox.file)}.</p>`}</article>`;
}

function render() {
  if (state.doc && state.level === 'proposals') state.level = 'all';
  if (state.doc && state.view !== 'reader' && byFile[state.doc].attachment) state.doc = '';
  seg('view', [['board', 'Board'], ['table', 'Proposals'], ['reader', 'Reader'], ['inbox', `Inbox${DATA.inbox.open ? ` (${DATA.inbox.open})` : ''}`]], 'view');
  seg('level', (state.doc ? [] : [['proposals', 'Proposals']]).concat([['sections', 'Sections'], ['all', 'All items']]), 'level');
  $('level').style.display = state.view === 'board' ? '' : 'none';
  $('closed').parentElement.style.display = state.view === 'board' ? '' : 'none';
  const option = (d) => `<option value="${esc(d.file)}"${d.file === state.doc ? ' selected' : ''}>${esc(d.title)}</option>`;
  $('doc').innerHTML = (state.view === 'reader' ? '' : '<option value="">All proposals</option>') + docs.map(option).join('')
    + (state.view === 'reader' && extras.length ? `<optgroup label="Attachments">${extras.map(option).join('')}</optgroup>` : '');
  $('doc').style.display = state.view === 'board' || state.view === 'reader' ? '' : 'none';
  $('closed').checked = state.closed;
  $('stamp').textContent = (LIVE ? 'read ' : 'snapshot, read-only · ') + DATA.generated;
  ({ board: renderBoard, table: renderTable, reader: renderReader, inbox: renderInbox })[state.view]();
}

// ---- state changes and notes (only when served by --serve)
let editing = null;
function openEdit(file, line) {
  const d = byFile[file];
  if (!LIVE || !d) return;
  const item = line ? d.items.find((i) => String(i.line) === String(line)) : null;
  if (line && !item) return;
  editing = { file, line: item ? item.line : null, from: item ? item.state : d.status };
  $('dlgTitle').textContent = item ? item.title : d.title;
  $('dlgMeta').textContent = item ? `${d.title} · ${file} line ${item.line}` : file;
  $('dlgStates').innerHTML = d.attachment ? ''
    : item && !item.explicit ? `<span class="meta">State “${item.state}” is derived from the items under this heading.</span>`
    : (item ? DATA.itemStates : DATA.docStates).map((s) =>
        `<button class="spill s-${s} ${s === editing.from ? 'on' : ''}" data-to="${s}">${s}</button>`).join('');
  $('dlgNote').value = '';
  $('dlgMsg').textContent = '';
  $('dlg').showModal();
}
async function post(path, body) {
  const r = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const answer = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(answer.error || `The server answered ${r.status}.`);
}
async function saveNote() {
  const text = $('dlgNote').value.trim();
  if (text) await post('/api/note', { file: editing.file, line: editing.line, text });
  return !!text;
}
const failed = (err) => { $('dlgMsg').textContent = err.message; };
$('dlgStates').onclick = (e) => {
  const to = e.target.dataset.to;
  if (!to || to === editing.from) return;
  saveNote().then(() => post('/api/state', { ...editing, to })).then(() => location.reload()).catch(failed);
};
$('dlgSave').onclick = () => saveNote().then((saved) => (saved ? location.reload() : failed(new Error('Write a note first.')))).catch(failed);
$('dlgRead').onclick = () => { $('dlg').close(); go({ view: 'reader', doc: editing.file, line: editing.line ? String(editing.line) : '' }); };
$('dlgClose').onclick = () => $('dlg').close();

$('doc').onchange = (e) => go({ doc: e.target.value, line: '', level: e.target.value && state.level === 'proposals' ? 'all' : state.level });
$('closed').onchange = (e) => go({ closed: e.target.checked });
$('main').onclick = (e) => {
  const edit = e.target.closest('[data-edit]');
  if (edit) { e.preventDefault(); const [file, line] = edit.dataset.edit.split('|'); return openEdit(file, line); }
  const open = e.target.closest('[data-open]');
  if (open) { e.preventDefault(); return go({ view: 'reader', doc: open.dataset.open, line: '' }); }
  const pill = e.target.closest('[data-status]');
  if (pill) return go({ status: pill.dataset.status });
  const sort = e.target.closest('[data-sort]');
  if (sort) return go({ sort: sort.dataset.sort });
  const mark = e.target.closest('.doc.live .chip, .doc.live .box');
  if (mark) { const at = mark.closest('[id^="L"]'); if (at) return openEdit(mark.closest('.doc').dataset.file, at.id.slice(1)); }
  const el = e.target.closest('[data-doc], [data-line]');
  if (!el) return;
  e.preventDefault();
  const { doc, line, read } = el.dataset;
  if (line) return go({ view: 'reader', doc: doc || state.doc, line });      // an item: read it in place
  if (read) return go({ view: 'reader', doc, line: '' });
  go({ view: 'board', doc, level: 'all', line: '' });                          // a proposal: its items
};
window.onpopstate = () => { readHash(); render(); };
readHash(); render();
</script></body></html>
"""


# ----------------------------------------------------------------------------- commands

def run_check(directory: Path, strict: bool) -> int:
    errors = warnings = 0
    docs = load(directory)
    for doc in docs:
        for severity, line_no, message in check_doc(doc, directory):
            print(f"{doc['file']}:{line_no}: {severity}: {message}")
            errors += severity == "error"
            warnings += severity == "warning"
    print(f"{len(docs)} proposals, {errors} errors, {warnings} warnings")
    return 1 if errors or (strict and warnings) else 0


def serve(directory: Path, port: int) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
    write_lock = threading.Lock()

    class Handler(BaseHTTPRequestHandler):
        def answer(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def answer_json(self, status: int, data: dict) -> None:
            self.answer(status, json.dumps(data).encode("utf-8"), "application/json")

        def do_GET(self):
            if self.path.split("?")[0] != "/":
                self.send_error(404)
                return
            self.answer(200, page(directory, live=True).encode("utf-8"), "text/html; charset=utf-8")

        def do_POST(self):
            # only this page may write: same host, same origin, JSON (which a foreign page cannot send unasked)
            origin = self.headers.get("Origin")
            if (self.headers.get("Host") not in hosts or (origin and origin.split("://")[-1] not in hosts)
                    or not (self.headers.get("Content-Type") or "").startswith("application/json")):
                return self.answer_json(403, {"error": "Refused."})
            try:
                size = int(self.headers.get("Content-Length") or 0)
                if not 0 < size <= 100_000:
                    raise ValueError
                data = json.loads(self.rfile.read(size))
                file, line = str(data["file"]), data.get("line")
                line = None if line in (None, "") else int(line)
            except (ValueError, KeyError, TypeError):
                return self.answer_json(400, {"error": "Bad request."})
            try:
                with write_lock:
                    if self.path == "/api/state":
                        set_state(directory, file, line, str(data.get("from")), str(data.get("to")))
                    elif self.path == "/api/note":
                        add_note(directory, file, line, str(data.get("text") or ""))
                    else:
                        return self.answer_json(404, {"error": "Not found."})
            except EditError as exc:
                return self.answer_json(409, {"error": str(exc)})
            self.answer_json(200, {"ok": True})

        def log_message(self, *args):
            pass

    print(f"http://127.0.0.1:{port}  (reads {directory} on every load; state changes and notes are written "
          f"to the files; Ctrl-C stops)")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--dir", type=Path, default=DEFAULT_DIR, help="proposals directory")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="lint the convention")
    mode.add_argument("--serve", action="store_true", help="serve the board on 127.0.0.1 (can change states, take notes)")
    mode.add_argument("--html", type=Path, metavar="PATH", help="write the board as one read-only HTML file")
    mode.add_argument("--json", action="store_true", help="print the parsed model")
    parser.add_argument("--strict", action="store_true", help="--check: warnings fail too")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    directory = args.dir.resolve()
    if args.check:
        return run_check(directory, args.strict)
    if args.serve:
        try:
            serve(directory, args.port)
        except KeyboardInterrupt:
            pass
        return 0
    if args.html:
        args.html.write_text(page(directory), encoding="utf-8")
        print(f"wrote {args.html}")
        return 0
    data = model(directory)
    for doc in data["docs"] + data["attachments"]:
        doc.pop("html")
    data["inbox"].pop("html")
    json.dump(data, sys.stdout, indent=1, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
