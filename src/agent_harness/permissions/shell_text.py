"""What the shell reads differently from the grammar.

The classifier walks the tree of a grammar, and the grammar does not see everything that the shell
runs: a backtick in `${x:-...}`, a substitution in the body of `<<-`, `$` and `(` with a line
continuation between them. These functions go by the source text and find what the tree lacks, so
that the classifier can read that too. They only ever add something to be judged.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass, field

from ast_grep_py import SgNode, SgRoot

_OPENER = re.compile(r"[$<>](?:\\\n)*\(|`")
_BLANK = " \t\n"
_SUBSTITUTIONS = ("command_substitution", "process_substitution")
# The word behind `<<`. A carriage return is part of it: for the shell it is no blank.
_DELIMITER = re.compile(r"(?:\\.|'[^']*'|\"[^\"]*\"|[^ \t\n;|&<>()'\"\\])+")


# Redirects of the output behind the word of a here-document, up to the end of the command.
_REDIRECTS = re.compile(
    r"(?P<moved>(?:[ \t]+(?:\d?>&\d|(?:&>>?|\d?>>?)[ \t]*[\w./~+:@%=-]+)(?=[ \t\n;|&]))+)"
    r"(?=[ \t]*(?:[|;\n]|&&))"
)


@dataclass
class _Map:
    """Where the grammar sees literal text and substitutions."""

    # Text in which nothing is expanded: '...', $'...', comments, bodies of quoted here-documents.
    literal: list[tuple[int, int]] = field(default_factory=list)
    # Where a double-quoted string or a here-document starts to be expanded, or stops to be one.
    quoted: list[tuple[int, int]] = field(default_factory=list)
    # Starts of the substitutions in the tree.
    seen: set[int] = field(default_factory=set)

    @classmethod
    def of(cls, root: SgNode) -> _Map:
        out = cls()
        out._walk(root, quoted=False)
        return out

    def _walk(self, node: SgNode, *, quoted: bool) -> None:
        kind = node.kind()
        start, end = node.range().start.index, node.range().end.index
        if kind in ("raw_string", "ansi_c_string", "comment") and not quoted:
            self.literal.append((start, end))
            return
        if kind in _SUBSTITUTIONS or kind == "arithmetic_expansion":
            self.seen.add(start)
        if kind in _SUBSTITUTIONS:
            quoted = False
        elif kind in ("string", "heredoc_body"):
            quoted = True
            self.quoted.append((start, end))
        children = node.children()
        if kind == "heredoc_redirect":
            word = next((c.text() for c in children if c.kind() == "heredoc_start"), "")
            if re.search(r"['\"\\]", word):
                bodies = [c.range() for c in children if c.kind() == "heredoc_body"]
                self.literal += [(r.start.index, r.end.index) for r in bodies]
                children = [c for c in children if c.kind() != "heredoc_body"]
        for child in children:
            self._walk(child, quoted=quoted)

    def is_literal(self, index: int) -> bool:
        return any(a <= index < b for a, b in self.literal)

    def is_quoted(self, index: int, opener_starts: list[int]) -> bool:
        """In a string or a here-document, and not in a substitution inside it."""
        inner = [a for a, b in self.quoted if a <= index < b]
        if not inner:
            return False
        # The nearest substitution that starts before `index` and after the string does.
        at = bisect_right(opener_starts, index - 1)
        return not (at and opener_starts[at - 1] > max(inner))


def _escaped(text: str, index: int) -> bool:
    before = index
    while before and text[before - 1] == "\\":
        before -= 1
    return (index - before) % 2 == 1


def without_continuations(command: str, root: SgNode) -> str:
    """The command without the line continuations that stand inside a word (`$\\⏎(ls)`,
    `--ha\\⏎rd`). Between blanks they mean no more than a blank."""
    if "\\\n" not in command:
        return command
    seen = _Map.of(root)
    out: list[str] = []
    i = 0
    while i < len(command):
        if command.startswith("\\\n", i) and not _escaped(command, i) and not seen.is_literal(i):
            end = i
            while command.startswith("\\\n", end):
                end += 2
            before = out[-1] if out else " "
            after = command[end : end + 1] or " "
            if before not in _BLANK and after not in _BLANK:
                i = end
                continue
        out.append(command[i])
        i += 1
    return "".join(out)


def with_separate_lines(command: str, root: SgNode) -> str:
    """The command with its lines kept apart where the shell keeps them apart."""
    if "\n\\" not in command:
        return command
    seen = _Map.of(root)
    openers = sorted(seen.seen)
    out: list[str] = []
    i = 0
    while i < len(command):
        out.append(command[i])
        i += 1
        if out[-1] != "\n" or not command.startswith("\\", i) or _escaped(command, i - 1):
            continue
        if seen.is_literal(i) or seen.is_quoted(i, openers):
            continue
        while command.startswith("\\\n", i):
            i += 2
        out.append(" ")
    return "".join(out)


def with_exact_heredocs(command: str, root: SgNode) -> str:
    """The command with every line changed that the grammar takes for the end of a here-document
    and the shell does not: `EOF` with a blank, a `;` or a carriage return next to it. The tabs
    that `<<-` ignores are left out, since the grammar does not look at what follows them."""
    lines = command.split("\n")
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line) + 1)
    changed = False
    at = 0
    nodes = sorted(root.find_all(kind="heredoc_redirect"), key=lambda n: n.range().start.index)
    for node in nodes:
        begin = node.range().start.index
        operator = re.compile(r"<<(-?)[ \t]*").match(command, begin)
        word = _DELIMITER.match(command, operator.end()) if operator else None
        if operator is None or word is None:
            continue
        end = re.sub(r"\\(.)|['\"]", r"\1", word.group())
        expanded = operator[1] and not re.search(r"['\"\\]", word.group())
        # Several here-documents of one line follow one another.
        at = max(at, bisect_right(starts, begin))
        while at < len(lines):
            line = lines[at].lstrip("\t") if operator[1] else lines[at]
            at += 1
            if expanded and line != lines[at - 1]:
                lines[at - 1] = line
                changed = True
            if line == end:
                break
            if line.strip().startswith(end.strip()):
                lines[at - 1] = f"%{lines[at - 1]}"
                changed = True
    return "\n".join(lines) if changed else command


def with_redirects_first(command: str, root: SgNode) -> tuple[str, SgNode] | None:
    """The command with `cmd <<X 2>&1 | tail` written as `cmd 2>&1 <<X | tail`, and its tree. Both
    mean the same, and the grammar has an error for the first. None if there is nothing to move, or
    if one of the `<<` is no here-document in the new tree: then the text is not what it seemed."""
    out, shift, expected = command, 0, []
    nodes = sorted(root.find_all(kind="heredoc_redirect"), key=lambda n: n.range().start.index)
    for node in nodes:
        begin = node.range().start.index
        operator = re.compile(r"<<-?[ \t]*").match(command, begin)
        word = _DELIMITER.match(command, operator.end()) if operator else None
        redirects = _REDIRECTS.match(command, word.end()) if word else None
        if redirects is None:
            continue
        moved = redirects["moved"].strip(_BLANK) + " "
        out = (
            out[: begin + shift] + moved + command[begin : word.end()] + command[redirects.end() :]
        )
        expected.append(begin + shift + len(moved))
        shift = len(out) - len(command)
    if not expected:
        return None
    tree = SgRoot(out, "bash").root()
    found = {n.range().start.index for n in tree.find_all(kind="heredoc_redirect")}
    return (out, tree) if found.issuperset(expected) else None


def hidden_substitutions(command: str, root: SgNode) -> list[str | None]:
    """The command lines in substitutions that the tree does not show, or not as the shell reads
    them. None for one whose end cannot be told."""
    if not _OPENER.search(command):
        return []
    seen = _Map.of(root)
    order = sorted(seen.seen)
    out: list[str | None] = []
    i = 0
    while match := _OPENER.search(command, i):
        start = match.start()
        i = match.end()
        if _escaped(command, start) or seen.is_literal(start):
            continue
        if match.group() == "`":
            end = i
            while (end := command.find("`", end)) >= 0 and _escaped(command, end):
                end += 1
            if end < 0:
                out.append(None)
                break
            inner = command[i:end]
            i = end + 1
            # In backticks a backslash protects these from the outer line only.
            special = r'\\([\\$`"])' if seen.is_quoted(start, order) else r"\\([\\$`])"
            plain = re.sub(special, r"\1", inner)
            # The grammar takes quotes in `${x:-...}` for something else inside backticks.
            unclear = "'" in inner and _OPENER.search(inner)
            if plain != inner or unclear or start not in seen.seen:
                out.append(plain)
            continue
        if start in seen.seen:
            continue
        if match.group()[0] != "$" and seen.is_quoted(start, order):
            continue  # `<(` is only text there
        tree = SgRoot(command[start:], "bash").root()
        node = next(
            (n for k in _SUBSTITUTIONS for n in tree.find_all(kind=k) if not n.range().start.index),
            None,
        )
        text = node.text() if node is not None else ""
        out.append(text[2:-1] if text.endswith(")") else None)
    return out
