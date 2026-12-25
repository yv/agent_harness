"""Deterministic searches run before the explorer's model sees the task.

Each strategy has a pre-pass that turns the task into search results the model can start
from. They cost no model calls, so they are where a cheap model gets most of its leverage.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

from agent_harness.contracts import ExplorerTask
from agent_harness.tools import code_search as cs

MAX_SECTION_CHARS = 2500
MAX_TERMS = 10

_STOPWORDS = frozenset(
    [
        "about",
        "above",
        "after",
        "again",
        "also",
        "another",
        "any",
        "are",
        "because",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "can",
        "cannot",
        "could",
        "did",
        "does",
        "doing",
        "done",
        "during",
        "each",
        "else",
        "error",
        "errors",
        "example",
        "expected",
        "false",
        "file",
        "files",
        "following",
        "for",
        "from",
        "function",
        "get",
        "given",
        "has",
        "have",
        "having",
        "here",
        "how",
        "however",
        "into",
        "issue",
        "its",
        "just",
        "like",
        "line",
        "lines",
        "may",
        "might",
        "more",
        "most",
        "must",
        "none",
        "not",
        "now",
        "null",
        "only",
        "other",
        "our",
        "out",
        "over",
        "return",
        "returns",
        "same",
        "should",
        "since",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "true",
        "try",
        "under",
        "until",
        "use",
        "used",
        "using",
        "value",
        "values",
        "was",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "will",
        "with",
        "without",
        "would",
        "you",
        "your",
        "class",
        "def",
        "self",
        "cls",
        "args",
        "kwargs",
        "import",
        "print",
        "test",
        "tests",
        "traceback",
        "true",
        "none",
        "python",
        "code",
        "method",
        "methods",
        "object",
        "objects",
        "type",
        "types",
        "name",
        "names",
        "string",
        "strings",
        "list",
        "dict",
        "set",
        "int",
        "str",
        "bool",
        "data",
        "result",
        "results",
        "output",
        "input",
        "version",
        "versions",
        "call",
        "calls",
        "called",
        "calling",
        "instead",
        "works",
        "work",
        "working",
        "fails",
        "fail",
        "failing",
    ]
)

_BACKTICK = re.compile(r"`([^`\n]{2,80})`")
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]{2,}")
_CAMEL = re.compile(r"\b[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]*)+\b")
_SNAKE = re.compile(r"\b[a-z_][a-z0-9]*_[a-z0-9_]+\b")
_DOTTED = re.compile(r"\b[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)+\b")
_QUOTED = re.compile(r"""(?:"([^"\n]{6,100})"|'([^'\n]{6,100})')""")
_PATHLIKE = re.compile(r"(?:[\w.-]+/)+[\w.-]+\.\w{1,5}|\b[\w-]+\.(?:py|ts|tsx|js|jsx|go|rs|java)\b")
_PY_FRAME = re.compile(r'File "([^"]+)", line (\d+)(?:, in (\S+))?')
_GENERIC_FRAME = re.compile(r"((?:[\w.-]+/)+[\w.-]+\.\w{1,5}):(\d+)")


def _unique(items) -> list[str]:
    seen: dict[str, None] = {}
    for item in items:
        if item and item not in seen:
            seen[item] = None
    return list(seen)


def extract_symbols(task: ExplorerTask) -> list[str]:
    """Identifiers the task names, most specific first."""
    text = task.question + "\n" + (task.stacktrace or "")
    hinted = [s.split(".")[-1] for s in task.symbols]
    ticked = []
    for chunk in _BACKTICK.findall(text):
        ticked += [part.split(".")[-1] for part in _DOTTED.findall(chunk)]
        ticked += _IDENTIFIER.findall(chunk)
    dotted = [part for d in _DOTTED.findall(text) for part in d.split(".")[-2:]]
    found = [*hinted, *ticked, *_CAMEL.findall(text), *_SNAKE.findall(text), *dotted]
    return [
        s
        for s in _unique(found)
        if s.isidentifier() and len(s) >= 3 and s.lower() not in _STOPWORDS
    ][:MAX_TERMS]


def extract_quoted(task: ExplorerTask) -> list[str]:
    text = task.question
    return _unique(a or b for a, b in _QUOTED.findall(text))[:4]


def extract_paths(root: Path, task: ExplorerTask) -> list[str]:
    """Paths the task mentions that exist in the workspace."""
    mentioned = [*task.paths, *_PATHLIKE.findall(task.question)]
    out = []
    for raw in _unique(mentioned):
        resolved = resolve_path(root, raw)
        if resolved:
            out.append(resolved)
    return out[:6]


def resolve_path(root: Path, raw: str) -> str | None:
    """Map a path from a message or trace onto the workspace by dropping leading parts."""
    parts = [p for p in raw.replace("\\", "/").split("/") if p not in ("", ".")]
    for i in range(len(parts)):
        candidate = root.joinpath(*parts[i:])
        if candidate.exists():
            return "/".join(parts[i:])
    if len(parts) == 1:
        hits = cs._rg(root, ["--files", "-g", f"**/{parts[0]}"])
        if len(hits) == 1:
            return hits[0]
    return None


def conditions(root: Path, task: ExplorerTask) -> set[str]:
    """Which strategy-rule conditions hold for this task."""
    held = {f"kind_{task.kind}"}
    if task.stacktrace and (
        _PY_FRAME.search(task.stacktrace) or _GENERIC_FRAME.search(task.stacktrace)
    ):
        held.add("has_stacktrace")
    if extract_symbols(task):
        held.add("has_symbols")
    if extract_quoted(task):
        held.add("has_quoted_text")
    return held


class Collector:
    """Gathers pre-pass output and the spans it showed."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.sections: list[str] = []
        self.spans: list[cs.Span] = []

    def run(self, title: str, fn, *args) -> cs.ToolOutput | None:
        try:
            output = fn(self.root, *args)
        except cs.ToolInputError:
            return None
        self.add(title, output.text, output.spans)
        return output

    def add(self, title: str, text: str, spans: list[cs.Span] | None = None) -> None:
        if len(text) > MAX_SECTION_CHARS:
            text = text[:MAX_SECTION_CHARS] + "\n... (cut; run the search yourself for the rest)"
        self.sections.append(f"### {title}\n{text}")
        self.spans += spans or []


def symbol_first(c: Collector, task: ExplorerTask) -> None:
    for symbol in extract_symbols(task)[:6]:
        c.run(f"find_symbol({symbol!r})", cs.find_symbol, symbol)
    for path in extract_paths(c.root, task)[:3]:
        if (c.root / path).is_file():
            c.run(f"outline({path!r})", cs.outline, path)


def lexical_then_structural(c: Collector, task: ExplorerTask) -> None:
    for text in extract_quoted(task):
        c.run(f"search_text({text!r})", cs.search_text, re.escape(text))


def hierarchical(c: Collector, task: ExplorerTask) -> None:
    c.run("list_dir(depth=2)", cs.list_dir, "", 2)
    mentioned = extract_paths(c.root, task)
    if mentioned:
        c.add("Paths named in the question", "\n".join(mentioned))

    scores: dict[str, float] = {}
    matched: dict[str, list[str]] = {}
    terms = extract_symbols(task)
    for term in terms:
        try:
            files = cs.files_mentioning(c.root, term)
        except cs.ToolInputError:
            continue
        # A term that is everywhere says nothing about where to look.
        if not files or len(files) > 150:
            continue
        weight = 1 / math.log(2 + len(files))
        for file in files:
            scores[file] = scores.get(file, 0.0) + weight
            matched.setdefault(file, []).append(term)
    for file in scores:
        lowered = file.lower()
        if "test" in lowered or lowered.startswith(("docs/", "doc/")) or "/docs/" in lowered:
            scores[file] *= 0.4
        if cs.language_of(file) is None:
            scores[file] *= 0.5
    ranked = sorted(scores, key=lambda f: (-scores[f], f))[:12]
    if ranked:
        lines = [f"{file}  (mentions: {', '.join(matched[file][:6])})" for file in ranked]
        c.add(
            "Candidate files, ranked by how many terms from the question they mention",
            "\n".join(lines),
        )


def from_failure(c: Collector, task: ExplorerTask) -> None:
    trace = task.stacktrace or ""
    frames = [(p, int(n), fn) for p, n, fn in _PY_FRAME.findall(trace)]
    if not frames:
        frames = [(p, int(n), "") for p, n in _GENERIC_FRAME.findall(trace)]
    lines = []
    for raw, line, function in frames[-8:]:
        path = resolve_path(c.root, raw)
        if path is None:
            continue
        lang = cs.language_of(path)
        label = function
        span = (path, line, line)
        if lang in cs.DEFINITION_KINDS:
            try:
                defs = cs.definitions(cs._source(c.root / path), lang)
            except cs.ToolInputError:
                defs = []
            enclosing = cs.enclosing_definition(defs, line, line)
            if enclosing:
                label = f"{enclosing.qualified} ({enclosing.start}-{enclosing.end})"
                span = (path, enclosing.start, enclosing.start)
        lines.append(f"{path}:{line}  in {label or '?'}")
        c.spans.append(span)
    if lines:
        c.add("Stack frames inside the repository, outermost first", "\n".join(lines))
    else:
        c.add("Stack frames", "None of the frames map to a file in this repository.")
    symbol_first(c, task)


def impact(c: Collector, task: ExplorerTask) -> None:
    for symbol in extract_symbols(task)[:3]:
        c.run(f"find_references({symbol!r})", cs.find_references, symbol)


PREPASSES = {
    "symbol_first": symbol_first,
    "lexical_then_structural": lexical_then_structural,
    "hierarchical": hierarchical,
    "from_failure": from_failure,
    "impact": impact,
}
