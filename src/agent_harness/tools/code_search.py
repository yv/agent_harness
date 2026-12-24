"""Code search tools for the explorer: ast-grep for structure, ripgrep for text.

Every tool is confined to the workspace root, returns bounded and ordered output, and says
how to narrow the query when it truncates.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from ast_grep_py import SgRoot
from langchain_core.tools import BaseTool, tool

MAX_RESULTS = 40
MAX_SPAN_LINES = 200
MAX_FILE_BYTES = 1_000_000
MAX_CANDIDATE_FILES = 200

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

# Node kinds that define a named symbol, per language. Languages not listed here still work
# with search_pattern and search_text.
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


class ToolInputError(ValueError):
    """The model passed an argument the tool cannot use; the message is shown to it."""


def _resolve(root: Path, path: str) -> Path:
    candidate = (root / path.lstrip("/")).resolve()
    if candidate != root and root not in candidate.parents:
        raise ToolInputError(f"'{path}' is outside the workspace")
    return candidate


def _rel(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _source(path: Path) -> str:
    if not path.is_file():
        raise ToolInputError(f"no such file: {path.name}")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise ToolInputError(f"{path.name} is too large to parse; use search_text or read_span")
    return path.read_text(encoding="utf-8", errors="replace")


def _lang(path: Path) -> str | None:
    return LANG_BY_SUFFIX.get(path.suffix.lower())


def _definitions(source: str, lang: str) -> list[dict]:
    """Named definitions in a file, in source order, with their nesting depth."""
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
    out = []
    for node, label, name in found:
        depth = sum(1 for a in node.ancestors() if a.kind() in definition_kinds)
        rng = node.range()
        out.append(
            {
                "name": name,
                "label": label,
                "start": rng.start.line + 1,
                "end": rng.end.line + 1,
                "depth": depth,
                "signature": node.text().splitlines()[0].strip()[:160],
            }
        )
    out.sort(key=lambda d: (d["start"], d["depth"]))
    return out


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
    return [line.removeprefix("./") for line in proc.stdout.splitlines() if line]


def _files_for_lang(root: Path, base: Path, lang: str) -> list[Path]:
    globs = [f"*{suffix}" for suffix, name in LANG_BY_SUFFIX.items() if name == lang]
    args = ["--files", *(arg for g in globs for arg in ("-g", g)), _rel(root, base) or "."]
    return [root / line for line in sorted(_rg(root, args))]


def _capped(lines: list[str], hint: str) -> str:
    if not lines:
        return "No matches."
    if len(lines) <= MAX_RESULTS:
        return "\n".join(lines)
    shown = "\n".join(lines[:MAX_RESULTS])
    return f"{shown}\n... {len(lines) - MAX_RESULTS} more not shown. {hint}"


def outline(root: Path, path: str) -> str:
    target = _resolve(root, path)
    lang = _lang(target)
    if lang not in DEFINITION_KINDS:
        raise ToolInputError(
            f"outline supports {', '.join(sorted(DEFINITION_KINDS))}; "
            f"use read_span or search_text for {target.name}"
        )
    source = _source(target)
    defs = _definitions(source, lang)
    total = source.count("\n") + 1
    header = f"{_rel(root, target)} ({total} lines, {lang})"
    if not defs:
        return f"{header}\nNo classes or functions found."
    lines = [f"{'  ' * d['depth']}{d['start']}-{d['end']}  {d['signature']}" for d in defs]
    return header + "\n" + _capped(lines, "Use read_span for a specific range.")


def find_symbol(root: Path, name: str, path: str = "") -> str:
    name = name.strip().split(".")[-1]
    if not name.isidentifier():
        raise ToolInputError("name must be a single identifier, for example 'apply_discount'")
    base = _resolve(root, path)
    candidates = sorted(_rg(root, ["-l", "-w", "-F", "--", name, _rel(root, base) or "."]))
    hits, skipped = [], 0
    for rel in candidates[:MAX_CANDIDATE_FILES]:
        file = root / rel
        lang = _lang(file)
        if lang not in DEFINITION_KINDS:
            skipped += 1
            continue
        try:
            defs = _definitions(_source(file), lang)
        except ToolInputError:
            continue
        hits += [
            f"{rel}:{d['start']}-{d['end']}  [{d['label']}] {d['signature']}"
            for d in defs
            if d["name"] == name
        ]
    if not hits:
        note = f" The name appears in {len(candidates)} file(s)" if candidates else ""
        return (
            f"No definition of '{name}' found.{note}"
            f"{'; try search_text to see the occurrences.' if candidates else ''}"
        )
    result = _capped(hits, "Pass `path` to restrict the search to a directory.")
    if skipped:
        result += f"\n({skipped} file(s) in unsupported languages mention it; use search_text.)"
    return result


def search_pattern(root: Path, pattern: str, lang: str, path: str = "") -> str:
    lang = lang.strip().lower()
    if lang not in set(LANG_BY_SUFFIX.values()):
        raise ToolInputError(
            f"unknown lang '{lang}'; one of {sorted(set(LANG_BY_SUFFIX.values()))}"
        )
    base = _resolve(root, path)
    files = [base] if base.is_file() else _files_for_lang(root, base, lang)
    lines: list[str] = []
    for file in files:
        try:
            source = _source(file)
            matches = SgRoot(source, lang).root().find_all(pattern=pattern)
        except ToolInputError:
            continue
        except Exception as exc:
            raise ToolInputError(
                f"invalid pattern: {exc}. The pattern must be valid {lang} code; "
                "use $NAME for one node and $$$ARGS for several, e.g. `$F($$$ARGS)`."
            ) from exc
        for match in matches:
            rng = match.range()
            first = match.text().splitlines()[0].strip()[:160]
            lines.append(f"{_rel(root, file)}:{rng.start.line + 1}-{rng.end.line + 1}  {first}")
    if not lines:
        return (
            f"No matches in {len(files)} {lang} file(s). Patterns match syntax, not text: "
            "check that the pattern is a complete expression or statement, or try search_text."
        )
    return _capped(lines, "Narrow the pattern or pass `path`.")


def search_text(root: Path, regex: str, glob: str = "", path: str = "") -> str:
    base = _resolve(root, path)
    args = ["-n", "--no-heading", "-S", "--max-columns", "200", "--max-columns-preview"]
    if glob:
        args += ["-g", glob]
    lines = _rg(root, [*args, "-e", regex, _rel(root, base) or "."])
    return _capped(sorted(lines), "Narrow the regex, or pass `glob` or `path`.")


def read_span(root: Path, path: str, start: int = 1, end: int = 0) -> str:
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
    return f"{_rel(root, target)}:{start}-{end}\n{body}{tail}"


def make_code_tools(workspace: str | Path) -> list[BaseTool]:
    """Bind the search functions to one workspace and expose them as model tools."""
    root = Path(workspace).resolve()

    def guarded(fn, *args, **kwargs) -> str:
        try:
            return fn(root, *args, **kwargs)
        except ToolInputError as exc:
            return f"Error: {exc}"
        except subprocess.TimeoutExpired:
            return "Error: search timed out; narrow it with `path` or `glob`."

    @tool("outline")
    def outline_tool(path: str) -> str:
        """List the classes and functions in one source file with their line ranges.

        Use it before reading a file, to pick the spans worth reading.
        `path` is relative to the workspace root, for example `src/app/cart.py`.
        """
        return guarded(outline, path)

    @tool("find_symbol")
    def find_symbol_tool(name: str, path: str = "") -> str:
        """Find where a class, function or method named `name` is defined.

        `name` is a bare identifier. `path` optionally restricts the search to a directory.
        Returns `file:start-end` and the signature line of each definition.
        """
        return guarded(find_symbol, name, path)

    @tool("search_pattern")
    def search_pattern_tool(pattern: str, lang: str, path: str = "") -> str:
        """Structural code search with ast-grep.

        `pattern` is code in language `lang` with metavariables: `$NAME` matches one node,
        `$$$ARGS` matches zero or more. Examples: `$OBJ.connect($$$A)`, `raise $E($$$A)`,
        `import $M`. `lang` is e.g. python, typescript, javascript, go, rust, java.
        `path` optionally restricts the search to a file or directory.
        """
        return guarded(search_pattern, pattern, lang, path)

    @tool("search_text")
    def search_text_tool(regex: str, glob: str = "", path: str = "") -> str:
        """Regex text search with ripgrep, for strings, error messages, comments and config.

        `glob` optionally filters files (for example `*.py`); `path` restricts the directory.
        Returns `file:line:text`.
        """
        return guarded(search_text, regex, glob, path)

    @tool("read_span")
    def read_span_tool(path: str, start: int = 1, end: int = 0) -> str:
        """Read lines `start` to `end` of a file with line numbers (at most 200 per call).

        `end=0` reads to the end of the file.
        """
        return guarded(read_span, path, start, end)

    return [outline_tool, find_symbol_tool, search_pattern_tool, search_text_tool, read_span_tool]
