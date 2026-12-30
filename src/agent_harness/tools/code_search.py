"""Code search tools for the explorer: ast-grep for structure, ripgrep for text.

Every tool is confined to the workspace root, returns bounded and ordered output, and says
how to narrow the query when it truncates. Each also reports which line spans its output
showed, so the runtime can check that a cited location was actually seen.
"""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from ast_grep_py import SgRoot
from langchain_core.tools import BaseTool, StructuredTool

from agent_harness.permissions import default_tables
from agent_harness.permissions.paths import (
    NO_PATH_RULES,
    PathAccess,
    PathRules,
    is_below,
    real_path,
)

MAX_RESULTS = 40
MAX_SPAN_LINES = 200
MAX_FILE_BYTES = 1_000_000
MAX_CANDIDATE_FILES = 200
MAX_TREE_ENTRIES = 150

LANG_BY_SUFFIX = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
    ".go": "go",
    ".rs": "rust",
    ".java": "java",
    ".rb": "ruby",
    ".c": "c",
    ".h": "c",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".hpp": "cpp",
    ".cs": "csharp",
    ".kt": "kotlin",
    ".swift": "swift",
    ".php": "php",
}
LANGUAGES = sorted(set(LANG_BY_SUFFIX.values()))

# Node kinds that define a named symbol, per language. Languages not listed here still work
# with search_pattern, search_rule and search_text.
_JS_KINDS = {
    "class_declaration": "class",
    "function_declaration": "function",
    "generator_function_declaration": "function",
    "method_definition": "method",
}
_TS_KINDS = {
    **_JS_KINDS,
    "abstract_class_declaration": "class",
    "interface_declaration": "interface",
    "type_alias_declaration": "type",
    "enum_declaration": "enum",
}
DEFINITION_KINDS: dict[str, dict[str, str]] = {
    "python": {"class_definition": "class", "function_definition": "def"},
    "javascript": _JS_KINDS,
    "typescript": _TS_KINDS,
    "tsx": _TS_KINDS,
    "go": {
        "function_declaration": "func",
        "method_declaration": "method",
        "type_spec": "type",
    },
    "rust": {
        "function_item": "fn",
        "struct_item": "struct",
        "enum_item": "enum",
        "trait_item": "trait",
        "mod_item": "mod",
    },
    "java": {
        "class_declaration": "class",
        "interface_declaration": "interface",
        "method_declaration": "method",
        "enum_declaration": "enum",
    },
}
# `const name = (...) => ...` and `const name = function ...` define functions too.
_JS_FUNCTION_VALUES = {"arrow_function", "function_expression", "function"}
# Node kinds whose text is a bare name, per language, for find_references.
_NAME_KINDS = {
    "python": ("identifier",),
    "javascript": ("identifier", "property_identifier", "shorthand_property_identifier"),
    "typescript": ("identifier", "property_identifier", "type_identifier"),
    "tsx": ("identifier", "property_identifier", "type_identifier"),
    "go": ("identifier", "field_identifier", "type_identifier"),
    "rust": ("identifier", "field_identifier", "type_identifier"),
    "java": ("identifier", "type_identifier"),
}

Span = tuple[str, int, int]


class ToolInputError(ValueError):
    """The model passed an argument the tool cannot use; the message is shown to it."""


@dataclass
class ToolOutput:
    text: str
    spans: list[Span] = field(default_factory=list)


@dataclass(frozen=True)
class Definition:
    name: str
    label: str
    start: int
    end: int
    depth: int
    signature: str
    qualified: str


# What `scope.yaml` closes, for the run of a subagent.
_PATH_RULES: ContextVar[PathRules] = ContextVar("code_search_path_rules", default=NO_PATH_RULES)


@contextmanager
def path_rules(rules: PathRules) -> Iterator[None]:
    token = _PATH_RULES.set(rules)
    try:
        yield
    finally:
        _PATH_RULES.reset(token)


def _is_open(path: Path) -> bool:
    return not _PATH_RULES.get().closes(str(path))


def _open_lines(root: Path, lines: list[str]) -> list[str]:
    """The lines of ripgrep, `path` or `path:number:text`, that are not from closed places."""
    rules = _PATH_RULES.get().rules
    if all(access != PathAccess.NONE for _, access in rules):
        return lines
    top = real_path(str(root))
    # A name may contain a colon, so the line is compared with the rules and not taken apart.
    named = [(f"{path[len(top) :].strip('/')}", a) for path, a in rules if is_below(path, top)]
    out = []
    for line in lines:
        access = None
        for name, found in named:
            if not name or line == name or line.startswith((f"{name}/", f"{name}:")):
                access = found
        if access != PathAccess.NONE:
            out.append(line)
    return out


def _resolve(root: Path, path: str) -> Path:
    candidate = (root / path.lstrip("/")).resolve()
    if candidate != root and root not in candidate.parents:
        raise ToolInputError(f"'{path}' is outside the workspace")
    if _PATH_RULES.get():
        # As the disk spells it, so that what is found below compares with the rules.
        top = Path(real_path(str(root)))
        candidate = root / Path(real_path(str(candidate))).relative_to(top)
    if not _is_open(candidate):
        raise ToolInputError(f"'{path}' is off limits by scope.yaml")
    return candidate


def _rel(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _is_credential(path: Path) -> bool:
    return default_tables().credentials.is_file(str(path))


def _source(path: Path) -> str:
    if _is_credential(path):
        raise ToolInputError(f"{path.name} is a credential file and cannot be read")
    if not _is_open(path):
        raise ToolInputError(f"{path.name} is off limits by scope.yaml")
    if not path.is_file():
        raise ToolInputError(f"no such file: {path.name}")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ToolInputError(f"{path.name} is too large to parse; use search_text or read_span")
    return path.read_text(encoding="utf-8", errors="replace")


def language_of(path: Path | str) -> str | None:
    return LANG_BY_SUFFIX.get(Path(path).suffix.lower())


def definitions(source: str, lang: str) -> list[Definition]:
    """Named definitions in a file, in source order, with nesting depth and qualified name."""
    kinds = DEFINITION_KINDS.get(lang, {})
    root = SgRoot(source, lang).root()
    found = []
    for kind, label in kinds.items():
        for node in root.find_all(kind=kind):
            name = node.field("name")
            if name is not None:
                found.append((node, label, name.text()))
    if lang in ("javascript", "typescript", "tsx"):
        for node in root.find_all(kind="variable_declarator"):
            name, value = node.field("name"), node.field("value")
            if name is not None and value is not None and value.kind() in _JS_FUNCTION_VALUES:
                found.append((node, "function", name.text()))

    definition_kinds = set(kinds) | {"variable_declarator"}
    raw = []
    for node, label, name in found:
        depth = sum(1 for a in node.ancestors() if a.kind() in definition_kinds)
        rng = node.range()
        signature = node.text().splitlines()[0].strip()[:160]
        raw.append((rng.start.line + 1, rng.end.line + 1, depth, name, label, signature))
    raw.sort(key=lambda d: (d[0], d[2]))

    out: list[Definition] = []
    stack: list[Definition] = []
    for start, end, depth, name, label, signature in raw:
        while stack and not (stack[-1].start <= start and end <= stack[-1].end):
            stack.pop()
        qualified = ".".join([*(d.name for d in stack), name])
        definition = Definition(name, label, start, end, depth, signature, qualified)
        out.append(definition)
        stack.append(definition)
    return out


def enclosing_definition(defs: list[Definition], start: int, end: int) -> Definition | None:
    """The innermost definition that overlaps the line range."""
    overlapping = [d for d in defs if d.start <= end and start <= d.end]
    return max(overlapping, key=lambda d: (d.depth, d.start)) if overlapping else None


def _rg(root: Path, args: list[str]) -> list[str]:
    rg = shutil.which("rg")
    if rg is None:
        raise ToolInputError("ripgrep (rg) is not installed on this machine")
    proc = subprocess.run(
        [rg, "--color=never", "--no-messages", *args],
        cwd=root,
        capture_output=True,
        # Without this ripgrep could read the agent's own stdin, which carries the protocol.
        stdin=subprocess.DEVNULL,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode not in (0, 1):
        raise ToolInputError(proc.stderr.strip()[:400] or "ripgrep failed")
    lines = [line.removeprefix("./") for line in proc.stdout.splitlines() if line]
    return _open_lines(root, lines)


def _rg_content(root: Path, base: Path, args: list[str]) -> list[str]:
    """Search file contents below `base`, leaving credential files out."""
    if _is_credential(base):
        raise ToolInputError(f"{base.name} is a credential file and cannot be searched")
    # Behind the caller's globs: the last glob that matches a file decides.
    names = [p for p in default_tables().credentials.files if "/" not in p]
    excludes = [arg for name in names for arg in ("--iglob", f"!{name}")]
    separator = next(i for i, arg in enumerate(args) if arg in ("--", "-e"))
    lines = _rg(
        root,
        [*args[:separator], *excludes, *args[separator:], _rel(root, base) or "."],
    )
    if "-l" in args:
        return [line for line in lines if not _is_credential(root / line)]
    return [line for line in lines if not _is_credential(root / line.partition(":")[0])]


def files_mentioning(root: Path, word: str, path: str = "") -> list[str]:
    """Files containing `word` as a whole word, sorted."""
    base = _resolve(root, path)
    return sorted(_rg_content(root, base, ["-l", "-w", "-F", "--", word]))


def _files_for_lang(root: Path, base: Path, lang: str) -> list[Path]:
    globs = [f"*{suffix}" for suffix, name in LANG_BY_SUFFIX.items() if name == lang]
    args = ["--files", *(arg for g in globs for arg in ("-g", g)), _rel(root, base) or "."]
    return [root / line for line in sorted(_rg(root, args))]


def _capped(lines: list[str], hint: str) -> tuple[str, int]:
    """Join at most MAX_RESULTS lines; return the text and how many lines were shown."""
    if not lines:
        return "No matches.", 0
    if len(lines) <= MAX_RESULTS:
        return "\n".join(lines), len(lines)
    shown = "\n".join(lines[:MAX_RESULTS])
    return f"{shown}\n... {len(lines) - MAX_RESULTS} more not shown. {hint}", MAX_RESULTS


def _check_lang(lang: str) -> str:
    lang = lang.strip().lower()
    if lang not in LANGUAGES:
        raise ToolInputError(f"unknown lang '{lang}'; one of {LANGUAGES}")
    return lang


# Tools ------------------------------------------------------------------------------------


def list_dir(root: Path, path: str = "", depth: int = 2) -> ToolOutput:
    base = _resolve(root, path)
    if not base.is_dir():
        raise ToolInputError(f"not a directory: {path or '.'}")
    depth = max(1, min(depth, 6))
    files = sorted(_rg(root, ["--files", _rel(root, base) or "."]))
    prefix = _rel(root, base)
    prefix = "" if prefix == "." else prefix
    folded: dict[str, int] = {}
    shown: set[str] = set()
    for file in files:
        relative = file[len(prefix) :].lstrip("/") if prefix else file
        parts = relative.split("/")
        if len(parts) <= depth:
            shown.add(relative)
            for i in range(1, len(parts)):
                shown.add("/".join(parts[:i]) + "/")
        else:
            folder = "/".join(parts[:depth]) + "/"
            folded[folder] = folded.get(folder, 0) + 1
            for i in range(1, depth):
                shown.add("/".join(parts[:i]) + "/")
    entries = sorted(shown | set(folded))
    lines = []
    for entry in entries[:MAX_TREE_ENTRIES]:
        level = entry.rstrip("/").count("/")
        name = entry.rstrip("/").split("/")[-1] + ("/" if entry.endswith("/") else "")
        suffix = f"  ({folded[entry]} files)" if entry in folded else ""
        lines.append(f"{'  ' * level}{name}{suffix}")
    header = f"{prefix or '.'}/  ({len(files)} files)"
    if len(entries) > MAX_TREE_ENTRIES:
        lines.append(
            f"... {len(entries) - MAX_TREE_ENTRIES} more entries. Pass a subdirectory as `path`."
        )
    return ToolOutput(header + "\n" + "\n".join(lines))


def outline(root: Path, path: str) -> ToolOutput:
    target = _resolve(root, path)
    lang = language_of(target)
    if lang not in DEFINITION_KINDS:
        raise ToolInputError(
            f"outline supports {', '.join(sorted(DEFINITION_KINDS))}; "
            f"use read_span or search_text for {target.name}"
        )
    source = _source(target)
    defs = definitions(source, lang)
    rel = _rel(root, target)
    header = f"{rel} ({source.count(chr(10)) + 1} lines, {lang})"
    if not defs:
        return ToolOutput(f"{header}\nNo classes or functions found.")
    lines = [f"{'  ' * d.depth}{d.start}-{d.end}  {d.signature}" for d in defs]
    text, shown = _capped(lines, "Use read_span for a specific range.")
    # An outline shows signature lines only, so only those count as seen.
    return ToolOutput(header + "\n" + text, [(rel, d.start, d.start) for d in defs[:shown]])


def find_symbol(root: Path, name: str, path: str = "") -> ToolOutput:
    name = name.strip().split(".")[-1]
    if not name.isidentifier():
        raise ToolInputError("name must be a single identifier, for example 'apply_discount'")
    candidates = files_mentioning(root, name, path)
    hits: list[tuple[str, Span]] = []
    skipped = 0
    for rel in candidates[:MAX_CANDIDATE_FILES]:
        file = root / rel
        lang = language_of(file)
        if lang not in DEFINITION_KINDS:
            skipped += 1
            continue
        try:
            defs = definitions(_source(file), lang)
        except ToolInputError:
            continue
        hits += [
            (f"{rel}:{d.start}-{d.end}  [{d.label}] {d.signature}", (rel, d.start, d.start))
            for d in defs
            if d.name == name
        ]
    if not hits:
        note = f" The name appears in {len(candidates)} file(s)" if candidates else ""
        return ToolOutput(
            f"No definition of '{name}' found.{note}"
            f"{'; try find_references or search_text to see the occurrences.' if candidates else ''}"
        )
    text, shown = _capped([h[0] for h in hits], "Pass `path` to restrict the search.")
    if skipped:
        text += f"\n({skipped} file(s) in unsupported languages mention it; use search_text.)"
    return ToolOutput(text, [h[1] for h in hits[:shown]])


def _reference_kind(node) -> str:
    parent = node.parent()
    kind = parent.kind() if parent is not None else ""
    if "import" in kind or kind in ("dotted_name", "aliased_import"):
        return "import"
    if kind in ("call", "call_expression", "new_expression", "method_invocation"):
        return "call"
    if kind in ("attribute", "member_expression", "field_expression", "selector_expression"):
        grand = parent.parent()
        if grand is not None and grand.kind() in ("call", "call_expression", "method_invocation"):
            return "call"
        return "attribute"
    if kind in ("argument_list", "arguments", "keyword_argument"):
        return "argument"
    if "class" in kind or "heritage" in kind or kind == "superclasses":
        return "inherit"
    return "mention"


def find_references(root: Path, name: str, path: str = "") -> ToolOutput:
    name = name.strip().split(".")[-1]
    if not name.isidentifier():
        raise ToolInputError("name must be a single identifier, for example 'apply_discount'")
    candidates = files_mentioning(root, name, path)
    defined: list[tuple[str, Span]] = []
    used: list[tuple[str, Span]] = []
    textual = 0
    for rel in candidates[:MAX_CANDIDATE_FILES]:
        file = root / rel
        lang = language_of(file)
        if lang not in _NAME_KINDS:
            textual += 1
            continue
        try:
            source = _source(file)
        except ToolInputError:
            continue
        lines = source.splitlines()
        tree = SgRoot(source, lang).root()
        definition_lines = {d.start for d in definitions(source, lang) if d.name == name}
        seen_lines: set[int] = set()
        for kind in _NAME_KINDS[lang]:
            for node in tree.find_all({"rule": {"kind": kind, "regex": f"^{name}$"}}):
                line = node.range().start.line + 1
                if line in seen_lines:
                    continue
                seen_lines.add(line)
                text = lines[line - 1].strip()[:160]
                span = (rel, line, line)
                if line in definition_lines:
                    defined.append((f"{rel}:{line}  {text}", span))
                else:
                    used.append((f"{rel}:{line}  [{_reference_kind(node)}] {text}", span))
    if not defined and not used:
        note = (
            f" It appears as text in {textual} file(s) in other languages; use search_text."
            if textual
            else ""
        )
        return ToolOutput(f"No references to '{name}' found.{note}")
    used.sort(key=lambda item: (item[1][0], item[1][1]))
    text, shown = _capped([u[0] for u in used], "Pass `path` to restrict the search.")
    parts = []
    if defined:
        parts.append("Defined at:\n" + "\n".join(d[0] for d in defined[:10]))
    parts.append(f"References by name ({len(used)}):\n{text}" if used else "No uses found.")
    if textual:
        parts.append(f"({textual} more file(s) mention it in other languages; use search_text.)")
    spans = [d[1] for d in defined[:10]] + [u[1] for u in used[:shown]]
    return ToolOutput("\n\n".join(parts), spans)


def _structural(root: Path, query, lang: str, path: str, what: str) -> ToolOutput:
    lang = _check_lang(lang)
    base = _resolve(root, path)
    files = [base] if base.is_file() else _files_for_lang(root, base, lang)
    hits: list[tuple[str, Span]] = []
    for file in files:
        try:
            source = _source(file)
        except ToolInputError:
            continue
        try:
            matches = query(SgRoot(source, lang).root())
        except Exception as exc:
            raise ToolInputError(
                f"invalid {what}: {exc}. Patterns must be valid {lang} code; use $NAME for one "
                "node and $$$ARGS for several, e.g. `$F($$$ARGS)`."
            ) from exc
        rel = _rel(root, file)
        for match in matches:
            rng = match.range()
            start, end = rng.start.line + 1, rng.end.line + 1
            first = match.text().splitlines()[0].strip()[:160]
            hits.append((f"{rel}:{start}-{end}  {first}", (rel, start, start)))
    if not hits:
        return ToolOutput(
            f"No matches in {len(files)} {lang} file(s). Matching is on syntax, not text: check "
            f"that the {what} is a complete expression or statement, or try search_text."
        )
    text, shown = _capped([h[0] for h in hits], f"Narrow the {what} or pass `path`.")
    return ToolOutput(text, [h[1] for h in hits[:shown]])


def search_pattern(root: Path, pattern: str, lang: str, path: str = "") -> ToolOutput:
    return _structural(root, lambda tree: tree.find_all(pattern=pattern), lang, path, "pattern")


def search_rule(root: Path, rule: str, lang: str, path: str = "") -> ToolOutput:
    try:
        parsed = yaml.safe_load(rule)
    except yaml.YAMLError as exc:
        raise ToolInputError(f"rule is not valid YAML: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ToolInputError("rule must be a YAML mapping, for example `pattern: $F($$$A)`")
    # Accept both the bare rule object and a full rule file with a top-level `rule:` key.
    config = parsed if "rule" in parsed else {"rule": parsed}
    return _structural(root, lambda tree: tree.find_all(config), lang, path, "rule")


def search_text(root: Path, regex: str, glob: str = "", path: str = "") -> ToolOutput:
    base = _resolve(root, path)
    args = ["-n", "--no-heading", "-S", "--max-columns", "200", "--max-columns-preview"]
    if glob:
        args += ["-g", glob]
    lines = sorted(_rg_content(root, base, [*args, "-e", regex]))
    text, shown = _capped(lines, "Narrow the regex, or pass `glob` or `path`.")
    spans = []
    for line in lines[:shown]:
        file, _, rest = line.partition(":")
        number = rest.partition(":")[0]
        if number.isdigit():
            spans.append((file, int(number), int(number)))
    return ToolOutput(text, spans)


def read_span(root: Path, path: str, start: int = 1, end: int = 0) -> ToolOutput:
    target = _resolve(root, path)
    lines = _source(target).splitlines()
    start = max(1, start)
    end = len(lines) if end <= 0 else min(end, len(lines))
    if start > len(lines):
        raise ToolInputError(f"{_rel(root, target)} has only {len(lines)} lines")
    truncated = end - start + 1 > MAX_SPAN_LINES
    if truncated:
        end = start + MAX_SPAN_LINES - 1
    body = "\n".join(f"{n:>5}  {lines[n - 1]}" for n in range(start, end + 1))
    tail = (
        f"\n... stopped at line {end} of {len(lines)}; call read_span again from {end + 1}."
        if truncated
        else ""
    )
    rel = _rel(root, target)
    return ToolOutput(f"{rel}:{start}-{end}\n{body}{tail}", [(rel, start, end)])


# Binding to a workspace -------------------------------------------------------------------

CODE_TOOL_NAMES = (
    "list_dir",
    "outline",
    "find_symbol",
    "find_references",
    "search_pattern",
    "search_rule",
    "search_text",
    "read_span",
)


def make_code_tools(
    workspace: str | Path,
    names: tuple[str, ...] | list[str],
    descriptions: dict[str, str],
    on_spans: Callable[[list[Span]], None] | None = None,
) -> list[BaseTool]:
    """Bind the named search functions to one workspace and expose them as model tools.

    Descriptions come from the bundle. `on_spans` receives the line spans each call showed.
    """
    root = Path(workspace).resolve()
    rules = _PATH_RULES.get()

    def guarded(fn, *args) -> str:
        try:
            with path_rules(rules):
                output = fn(root, *args)
        except ToolInputError as exc:
            return f"Error: {exc}"
        except subprocess.TimeoutExpired:
            return "Error: search timed out; narrow it with `path` or `glob`."
        if on_spans and output.spans:
            on_spans(output.spans)
        return output.text

    def t_list_dir(path: str = "", depth: int = 2) -> str:
        return guarded(list_dir, path, depth)

    def t_outline(path: str) -> str:
        return guarded(outline, path)

    def t_find_symbol(name: str, path: str = "") -> str:
        return guarded(find_symbol, name, path)

    def t_find_references(name: str, path: str = "") -> str:
        return guarded(find_references, name, path)

    def t_search_pattern(pattern: str, lang: str, path: str = "") -> str:
        return guarded(search_pattern, pattern, lang, path)

    def t_search_rule(rule: str, lang: str, path: str = "") -> str:
        return guarded(search_rule, rule, lang, path)

    def t_search_text(regex: str, glob: str = "", path: str = "") -> str:
        return guarded(search_text, regex, glob, path)

    def t_read_span(path: str, start: int = 1, end: int = 0) -> str:
        return guarded(read_span, path, start, end)

    functions = {
        "list_dir": t_list_dir,
        "outline": t_outline,
        "find_symbol": t_find_symbol,
        "find_references": t_find_references,
        "search_pattern": t_search_pattern,
        "search_rule": t_search_rule,
        "search_text": t_search_text,
        "read_span": t_read_span,
    }
    tools = []
    for name in names:
        if name not in functions:
            raise ValueError(f"unknown code tool '{name}' (known: {', '.join(functions)})")
        tools.append(
            StructuredTool.from_function(functions[name], name=name, description=descriptions[name])
        )
    return tools
