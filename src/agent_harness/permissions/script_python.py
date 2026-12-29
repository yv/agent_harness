"""Analyse an ad-hoc Python script (see `scripts.py`).

The script is a closed world: every import, free name, member and kind of syntax is on a list,
so every value in it is one that listed functions made. Names are not resolved by scope. A
variable stands for everything that is ever assigned to that name, which can only add values.
"""

from __future__ import annotations

import ast
import builtins
import re
import sys
import warnings
from collections.abc import Callable
from typing import Any

from agent_harness.permissions.scripts import (
    MAX_VALUES,
    UNKNOWN,
    Command,
    Deletion,
    Reason,
    Script,
    ScriptRules,
    Text,
    combine,
    known,
    shell_lines,
    shell_words,
)

# Kinds of syntax. Not on the list: classes, decorators, `async` and `match`, which binds
# names in a way of its own.
_NODES: tuple[type[ast.AST], ...] = (
    ast.Module, ast.Expr, ast.Assign, ast.AugAssign, ast.AnnAssign, ast.NamedExpr, ast.For,
    ast.While, ast.If, ast.IfExp, ast.With, ast.withitem, ast.Try, ast.ExceptHandler,
    ast.FunctionDef, ast.arguments, ast.arg, ast.Return, ast.Pass, ast.Break, ast.Continue,
    ast.Delete, ast.Assert, ast.Raise, ast.Global, ast.Nonlocal, ast.Import, ast.ImportFrom,
    ast.alias, ast.Lambda, ast.Call, ast.keyword, ast.Name, ast.Attribute, ast.Subscript,
    ast.Slice, ast.Starred, ast.Constant, ast.JoinedStr, ast.FormattedValue, ast.BinOp,
    ast.BoolOp, ast.UnaryOp, ast.Compare, ast.List, ast.Tuple, ast.Set, ast.Dict, ast.ListComp,
    ast.SetComp, ast.DictComp, ast.GeneratorExp, ast.comprehension, ast.Yield, ast.YieldFrom,
    ast.expr_context, ast.operator, ast.unaryop, ast.boolop, ast.cmpop,
)  # fmt: skip

_PATH_READS = frozenset({"read_text", "read_bytes"})
_PATH_WRITES = frozenset({"write_text", "write_bytes", "mkdir"})
# Members that open, write or query something: known where they are called, and never values.
_CALLED_ONLY = _PATH_READS | _PATH_WRITES | {"open", "execute", "replace", "format", "copy"}
# Functions that open, write or list something, as (module, name).
_OPENING = frozenset(
    {("", "open"), ("os", "makedirs"), ("os", "listdir"), ("sqlite3", "connect")}
    | {("glob", "glob"), ("glob", "iglob")}
)
_PATHS = frozenset({("pathlib", "Path"), ("pathlib", "PurePath"), ("pathlib", "PurePosixPath")})
_ALLOWED_ENV_NAMES = frozenset({"__name__"})
# Where a list can appear without being changed, or getting a second name.
_LOOKS_AT_LIST = frozenset({"len", "print", "sorted", "enumerate", "list", "set", "tuple", "zip"})
_LIST_MEMBERS = frozenset({"items", "keys", "values", "index", "count", "get"})
# What stands for a file or directory of `tempfile`, wherever that is.
_TEMPORARY = known("/tmp/tempfile")
_TEMPORARY_PATHS = frozenset({"mkdtemp", "mktemp", "TemporaryDirectory"})
# Functions that give nothing of a value but whether it is there and how long it is, and those that
# give the names of the variables if they get the environment.
_ONLY_TESTS = frozenset({"len", "bool", "isinstance", "type"})
_ONLY_NAMES = frozenset({"len", "bool", "list", "sorted", "set", "tuple", "enumerate"})
MAX_DEPTH = 12
# For `Script.client`. Modules of Python itself that talk to a server,
_CLIENTS = frozenset(
    {"socket", "ssl", "http", "urllib", "xmlrpc", "smtplib", "imaplib", "poplib", "ftplib"}
)
# and those that neither do that nor reach files or programs.
_HARMLESS = frozenset(
    {"asyncio", "collections", "concurrent", "contextlib", "dataclasses", "datetime", "enum"}
    | {"functools", "inspect", "itertools", "logging", "select", "struct", "threading"}
    | {"traceback", "types", "typing", "uuid", "warnings"}
)
_ASYNCHRONOUS = (ast.AsyncFunctionDef, ast.Await, ast.AsyncFor, ast.AsyncWith)
# Libraries whose purpose is to run programs or to change files.
_RUNS_PROGRAMS = frozenset(
    {"sh", "plumbum", "invoke", "fabric", "pexpect", "ptyprocess", "psutil", "git", "docker"}
    | {"pip", "setuptools", "send2trash", "click", "typer"}
)
# Members of any object that write a file or run a program, by their usual names. What a library
# does on its own accord cannot be seen here.
_TOUCHES_FILES = frozenset(
    {"rename", "renames", "rmdir", "rmtree", "touch", "symlink_to", "hardlink_to", "chmod", "chown"}
    | {"link_to", "symlink", "link", "move", "move_into", "copy_into", "copyfile", "copytree"}
    | {"system", "popen", "Popen", "run_command", "create_subprocess_exec"}
    | {"create_subprocess_shell", "subprocess_exec", "subprocess_shell", "subprocess"}
    | {"FileHandler", "basicConfig", "handlers", "os", "sys", "shutil", "pathlib", "builtins"}
    | {"save", "savez", "savetxt", "savefig", "tofile", "to_csv", "to_json", "to_parquet"}
    | {"to_excel", "to_pickle", "to_feather", "to_hdf", "urlretrieve", "download_file"}
    | {"extract", "extractall", "write_table"}
)


def analyse_python(
    code: str, argv: tuple[str | None, ...], rules: ScriptRules, is_project: Callable[[str], bool]
) -> Script:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")  # `"\d"` in the script
            tree = ast.parse(code)
    except SyntaxError as error:
        return Script((Reason(error.lineno or 1, "it cannot be parsed"),))
    except (ValueError, RecursionError, MemoryError):
        return Script((Reason(1, "it cannot be parsed"),))
    try:
        return _Python(tree, argv, rules.python, is_project).run()
    except RecursionError:
        return Script((Reason(1, "it is nested too deeply"),))


class _Python:
    def __init__(
        self,
        tree: ast.Module,
        argv: tuple[str | None, ...],
        rules: dict[str, Any],
        is_project: Callable[[str], bool],
    ) -> None:
        self.nodes = list(ast.walk(tree))
        self.argv = argv
        self.rules = rules
        self.is_project = is_project
        self.parent = {c: n for n in self.nodes for c in ast.iter_child_nodes(n)}
        self.reasons: list[Reason] = []
        self.reads: list[Text] = []
        self.writes: list[Text] = []
        self.databases: list[Text] = []
        self.queries: list[Text] = []
        # Names of imported modules, and of what was imported from one as (module, member).
        self.modules: dict[str, str] = {}
        self.members: dict[str, tuple[str, str]] = {}
        # The nodes that give a name a value. An entry that is not understood stays in the list,
        # so that the value of the name is unknown.
        self.bound: dict[str, list[ast.AST]] = {}
        self.calls: dict[str, list[ast.Call]] = {}
        self.uses: dict[str, list[ast.Name]] = {}
        # Everything imported, listed or not, by its full name (`os.remove`). Only for what makes
        # the class stricter: it does not notice when a name gets another meaning.
        self.imported: dict[str, str] = {}
        self.deletions: list[Deletion] = []
        self.commands: list[Command] = []
        self.moves = False
        self.variables: list[str] = []
        self.environment = False
        # It goes through the names in the environment, and shows a variable by an unknown name.
        self.lists_names = self.shows_unknown = False
        self.project = False
        # It imports something that may talk to a server.
        self.client = False
        # Values that have been followed, by expression.
        self.followed: dict[ast.AST, list[Text]] = {}

    def _reject(
        self, node: ast.AST, text: str, member: bool = False, library: bool = False
    ) -> None:
        self.reasons.append(Reason(getattr(node, "lineno", 1), text, member, library))

    # --- names ---------------------------------------------------------------------------

    def _collect(self) -> None:
        for node in self.nodes:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self._import(node, alias)
            elif isinstance(node, ast.ImportFrom):
                self._import_from(node)
            elif isinstance(node, ast.Name):
                if isinstance(node.ctx, ast.Load):
                    self.uses.setdefault(node.id, []).append(node)
                else:
                    self.bound.setdefault(node.id, []).append(node)
            elif isinstance(node, ast.arg):
                self.bound.setdefault(node.arg, []).append(node)
            elif isinstance(node, (ast.FunctionDef, ast.ExceptHandler)) and node.name:
                self.bound.setdefault(node.name, []).append(node)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                self.calls.setdefault(node.func.id, []).append(node)
        imported = set(self.modules) | set(self.members)
        # `exec` as a parameter would make the name known where the builtin is meant.
        reserved = {n for n in dir(builtins) if n not in self.rules["builtins"]} | {"open", "type"}
        for name, nodes in self.bound.items():
            if name in imported or name in reserved or name.startswith("__"):
                self._reject(nodes[0], f"it gives `{name}` another meaning")

    def _import(self, node: ast.AST, alias: ast.alias) -> None:
        name = alias.name
        first = name.split(".")[0]
        self.imported[alias.asname or first] = name if alias.asname else first
        if name not in self.rules["modules"]:
            self._unlisted_import(node, name, f"it imports `{name}`")
            self.bound.setdefault(alias.asname or name.split(".")[0], []).append(node)
            return
        local, module = (alias.asname, name) if alias.asname else (name.split(".")[0],) * 2
        if self.modules.get(local, module) != module or local in self.members:
            self._reject(node, f"it gives `{local}` another meaning")
        self.modules[local] = module

    def _import_from(self, node: ast.ImportFrom) -> None:
        module = node.module or "."
        for alias in node.names:
            local = alias.asname or alias.name
            listed = alias.name in self.rules["modules"].get(module, ())
            dotted = f"{module}.{alias.name}"
            if alias.name == "*":
                for full in self.rules["deletes"] | self.rules["runs"]:
                    if full.rpartition(".")[0] == module:
                        self.imported[full.rpartition(".")[2]] = full
            elif not node.level:
                self.imported[local] = dotted
            if node.level or not (listed or dotted in self.rules["modules"]):
                text = f"it imports `{alias.name}` from `{'.' * node.level}{node.module or ''}`"
                self._unlisted_import(node, "" if node.level else module, text)
                self.bound.setdefault(local, []).append(node)
                continue
            if local in self.modules or self.members.get(local, (module, alias.name)) != (
                module,
                alias.name,
            ):
                self._reject(node, f"it gives `{local}` another meaning")
            if listed:
                self.members[local] = (module, alias.name)
            else:
                self.modules[local] = dotted  # `from os import path`

    def _unlisted_import(self, node: ast.AST, module: str, text: str) -> None:
        if module and "*" not in text and self.is_project(module.split(".")[0]):
            self.project = self.client = True
        else:
            first = module.split(".")[0]
            standard = first in sys.stdlib_module_names
            library = bool(first) and "*" not in text
            library = library and first not in _RUNS_PROGRAMS
            library = library and (not standard or first in _CLIENTS | _HARMLESS)
            library = library and text.split("`")[1] not in _TOUCHES_FILES
            self.client |= library and first not in _HARMLESS
            self._reject(node, text, library=library)

    def _member(self, node: ast.AST) -> tuple[str, str] | None:
        """The (module, name) that an expression stands for; module "" for a builtin."""
        if isinstance(node, ast.Name):
            if node.id in self.members:
                return self.members[node.id]
            if node.id in self.bound or node.id in self.modules:
                return None
            return "", node.id
        if isinstance(node, ast.Attribute):
            module = self._module(node.value)
            if module is not None:
                return module, node.attr
        return None

    def _module(self, node: ast.AST) -> str | None:
        """The module that an expression stands for."""
        if isinstance(node, ast.Name):
            return self.modules.get(node.id) if node.id not in self.bound else None
        if isinstance(node, ast.Attribute):
            outer = self._module(node.value)
            if outer is not None and f"{outer}.{node.attr}" in self.rules["modules"]:
                return f"{outer}.{node.attr}"
        return None

    def _dotted(self, node: ast.AST) -> str | None:
        """The full name of something imported, listed or not."""
        if isinstance(node, ast.Name):
            return self.imported.get(node.id)
        if isinstance(node, ast.Attribute):
            outer = self._dotted(node.value)
            return outer and f"{outer}.{node.attr}"
        if isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant):
            by_name = isinstance(node.func, ast.Name) and node.func.id == "__import__"
            if by_name or self._dotted(node.func) == "importlib.import_module":
                return str(node.args[0].value)
        return None

    # --- values --------------------------------------------------------------------------

    def _values(self, node: ast.AST, depth: int = 0) -> list[Text]:
        """The strings (or paths) that an expression can be."""
        if node not in self.followed:
            # What an expression is made from itself (`s = s + x`) is unknown. Without this, a
            # name with many values would also take a time that grows with every level.
            self.followed[node] = [UNKNOWN]
            found = self._try_values(node, depth) if depth <= MAX_DEPTH else None
            if found and len(found) <= MAX_VALUES:
                self.followed[node] = found
        return self.followed[node]

    def _try_values(self, node: ast.AST, depth: int) -> list[Text] | None:
        if isinstance(node, ast.Constant):
            return [known(node.value)] if isinstance(node.value, str) else None
        if isinstance(node, ast.Name):
            if node.id in self.modules or node.id in self.members:
                return None
            return self._bound_values(node.id, depth)
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Div)):
            left, right = self._values(node.left, depth + 1), self._values(node.right, depth + 1)
            if len(left) * len(right) > MAX_VALUES:
                return None
            if isinstance(node.op, ast.Div):
                return [a.below(b) for a in left for b in right]
            return [a + b for a in left for b in right]
        if isinstance(node, ast.JoinedStr):
            pieces = []
            for part in node.values:
                plain = isinstance(part, ast.FormattedValue) and (
                    part.conversion == -1 and part.format_spec is None
                )
                if isinstance(part, ast.FormattedValue):
                    pieces.append(self._values(part.value, depth + 1) if plain else [UNKNOWN])
                else:
                    pieces.append(self._values(part, depth + 1))
            return combine(pieces)
        if isinstance(node, ast.IfExp):
            return self._values(node.body, depth + 1) + self._values(node.orelse, depth + 1)
        if isinstance(node, ast.Subscript):
            if self._member(node.value) == ("sys", "argv") and isinstance(node.slice, ast.Constant):
                return self._argument(node.slice.value)
            return None
        if isinstance(node, ast.Call):
            if self._makes_temporary(node, _TEMPORARY_PATHS):
                return [_TEMPORARY]
            return self._call_values(node, depth)
        if isinstance(node, ast.Attribute) and node.attr == "name":
            return [_TEMPORARY] if self._is_temporary_file(node.value) else None
        return None

    def _makes_temporary(self, node: ast.AST | None, functions: frozenset[str] | set[str]) -> bool:
        """`tempfile.mkdtemp()`, unless it says where. A script with it is never accepted, so
        this only matters for what it deletes."""
        if not isinstance(node, ast.Call):
            return False
        module, _, name = (self._dotted(node.func) or "").rpartition(".")
        plain = not node.args and all(k.arg not in ("dir", None) for k in node.keywords)
        return module == "tempfile" and name in functions and plain

    def _is_temporary_file(self, node: ast.AST) -> bool:
        """A name that only ever stands for a `NamedTemporaryFile`."""
        bound = self.bound.get(node.id, []) if isinstance(node, ast.Name) else []
        return bool(bound) and all(
            self._makes_temporary(self._given(b), {"NamedTemporaryFile", "TemporaryDirectory"})
            for b in bound
        )

    def _given(self, node: ast.AST) -> ast.AST | None:
        """The value in `name = VALUE` and `with VALUE as name`."""
        parent = self.parent.get(node)
        if isinstance(parent, ast.Assign):
            return parent.value
        return parent.context_expr if isinstance(parent, ast.withitem) else None

    def _argument(self, index: Any) -> list[Text] | None:
        if not isinstance(index, int) or not 1 <= index <= len(self.argv):
            return None
        value = self.argv[index - 1]
        return None if value is None else [known(value)]

    def _call_values(self, node: ast.Call, depth: int) -> list[Text] | None:
        function = self._member(node.func)
        plain = not node.keywords and not any(isinstance(a, ast.Starred) for a in node.args)
        if not plain:
            return None
        if function in _PATHS or function == ("os.path", "join"):
            if not node.args:
                return [known(".")]
            out = self._values(node.args[0], depth + 1)
            for argument in node.args[1:]:
                more = self._values(argument, depth + 1)
                if len(out) * len(more) > MAX_VALUES:
                    return None
                out = [a.below(b) for a in out for b in more]
            return out
        if function == ("", "str") and len(node.args) == 1:
            return self._values(node.args[0], depth + 1)
        if function == ("os", "getcwd"):
            return [known(".")]
        if isinstance(node.func, ast.Attribute) and node.func.attr == "cwd":
            return [known(".")] if self._member(node.func.value) in _PATHS else None
        if isinstance(node.func, ast.Attribute) and node.func.attr in ("resolve", "absolute"):
            return None if node.args else self._values(node.func.value, depth + 1)
        return None

    def _bound_values(self, name: str, depth: int) -> list[Text] | None:
        out: list[Text] = []
        for node in self.bound.get(name, ()):
            out += self._assigned(name, node, depth)
            if len(out) > MAX_VALUES:
                return None
        return out or None

    def _assigned(self, name: str, node: ast.AST, depth: int) -> list[Text]:
        parent = self.parent.get(node)
        if isinstance(node, ast.arg):
            return self._parameter(node, depth)
        if not isinstance(node, ast.Name):
            return [UNKNOWN]
        if isinstance(parent, ast.Assign) and node in parent.targets:
            return self._values(parent.value, depth + 1)
        if isinstance(parent, (ast.AnnAssign, ast.NamedExpr)) and parent.value is not None:
            return self._values(parent.value, depth + 1)
        if isinstance(parent, (ast.For, ast.comprehension)) and node is parent.target:
            elements = self._elements(parent.iter, depth + 1)
            if elements is None:
                return [UNKNOWN]
            return [v for e in elements for v in (self._element(e, depth))]
        if isinstance(parent, ast.Tuple):
            if self._makes_temporary(self._given(parent), {"mkstemp"}) and node is parent.elts[-1]:
                return [_TEMPORARY]
            return self._unpacked(node, parent, depth)
        if self._makes_temporary(self._given(node), {"TemporaryDirectory"}):
            return [_TEMPORARY]
        return [UNKNOWN]

    def _element(self, element: ast.AST | Text, depth: int) -> list[Text]:
        return [element] if isinstance(element, Text) else self._values(element, depth + 1)

    def _unpacked(self, node: ast.Name, target: ast.Tuple, depth: int) -> list[Text]:
        """`for path, label in [("a", 1), ("b", 2)]`, `a, b = "x", "y"`."""
        if any(isinstance(e, ast.Starred) for e in target.elts):
            return [UNKNOWN]
        index = target.elts.index(node)
        parent = self.parent.get(target)
        if isinstance(parent, ast.Assign):
            elements: list[Any] | None = [parent.value]
        elif isinstance(parent, (ast.For, ast.comprehension)) and target is parent.target:
            elements = self._elements(parent.iter, depth + 1)
        else:
            elements = None
        out: list[Text] = []
        for element in elements or [UNKNOWN]:
            if (
                isinstance(element, (ast.Tuple, ast.List))
                and len(element.elts) == len(target.elts)
                and not any(isinstance(e, ast.Starred) for e in element.elts)
            ):
                out += self._values(element.elts[index], depth + 1)
            else:
                out.append(UNKNOWN)
        return out

    def _parameter(self, node: ast.arg, depth: int) -> list[Text]:
        """What the calls of a function give for one of its parameters."""
        arguments = self.parent.get(node)
        function = self.parent.get(arguments) if arguments is not None else None
        if not isinstance(function, ast.FunctionDef) or not isinstance(arguments, ast.arguments):
            return [UNKNOWN]
        calls = self.calls.get(function.name, [])
        only_called = len(self.uses.get(function.name, [])) == len(calls)
        if self.bound.get(function.name) != [function] or not calls or not only_called:
            return [UNKNOWN]
        positional = [*arguments.posonlyargs, *arguments.args]
        out: list[Text] = []
        for call in calls:
            given: ast.AST | None = None
            if any(isinstance(a, ast.Starred) for a in call.args) or any(
                k.arg is None for k in call.keywords
            ):
                return [UNKNOWN]
            if node in positional and positional.index(node) < len(call.args):
                given = call.args[positional.index(node)]
            else:
                given = next((k.value for k in call.keywords if k.arg == node.arg), None)
            if given is None:
                return [UNKNOWN]  # the default, or a call that fails
            out += self._values(given, depth + 1)
        return out

    def _elements(self, node: ast.AST, depth: int) -> list[Any] | None:
        """What an iterable yields: expressions, or texts for file names from a pattern."""
        if depth > MAX_DEPTH:
            return None
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            return None if any(isinstance(e, ast.Starred) for e in node.elts) else node.elts
        if isinstance(node, ast.Dict):
            return None if None in node.keys else list(node.keys)
        if isinstance(node, ast.Name):
            bound = self.bound.get(node.id, [])
            parent = self.parent.get(bound[0]) if len(bound) == 1 else None
            if not isinstance(parent, ast.Assign) or bound[0] not in parent.targets:
                return None
            if len(parent.targets) != 1 or not all(
                self._only_looks(use) for use in self.uses.get(node.id, [])
            ):
                return None
            return self._elements(parent.value, depth + 1)
        if isinstance(node, ast.Subscript) and self._member(node.value) == ("sys", "argv"):
            part = node.slice
            start = part.lower if isinstance(part, ast.Slice) else None
            whole = isinstance(part, ast.Slice) and part.upper is None and part.step is None
            if whole and isinstance(start, ast.Constant) and start.value == 1:
                return [UNKNOWN if a is None else known(a) for a in self.argv]
            return None
        if isinstance(node, ast.Call):
            return self._call_elements(node, depth)
        return None

    def _only_looks(self, use: ast.Name) -> bool:
        parent = self.parent.get(use)
        if isinstance(parent, (ast.For, ast.comprehension)):
            return parent.iter is use
        if isinstance(parent, ast.Attribute):
            return parent.attr in _LIST_MEMBERS
        if isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name):
            function = self._member(parent.func)
            return function is not None and function[0] == "" and function[1] in _LOOKS_AT_LIST
        if isinstance(parent, ast.Subscript):
            return parent.value is use and isinstance(parent.ctx, ast.Load)
        return False

    def _call_elements(self, node: ast.Call, depth: int) -> list[Any] | None:
        function = self._member(node.func)
        if function in {("", n) for n in ("sorted", "list", "set", "tuple", "reversed")}:
            if len(node.args) != 1 or any(k.arg not in ("key", "reverse") for k in node.keywords):
                return None
            return self._elements(node.args[0], depth + 1)
        if function in (("glob", "glob"), ("glob", "iglob")):
            if len(node.args) != 1 or any(k.arg != "recursive" for k in node.keywords):
                return None
            return self._patterns(self._values(node.args[0], depth + 1), hidden=False)
        if not isinstance(node.func, ast.Attribute):
            return None
        receiver, attribute = node.func.value, node.func.attr
        if attribute in ("glob", "rglob", "iterdir"):
            if node.keywords or len(node.args) != (attribute != "iterdir"):
                return None
            patterns = self._values(node.args[0], depth + 1) if node.args else [known("*")]
            if attribute == "rglob":
                patterns = [known("**").below(p) for p in patterns]
            bases = self._values(receiver, depth + 1)
            return self._patterns([b.below(p) for b in bases for p in patterns], hidden=True)
        if attribute == "keys" and not node.args:
            return self._elements(receiver, depth + 1)
        if attribute in ("items", "values") and not node.args:
            source = receiver
            if isinstance(source, ast.Name) and self._elements(source, depth + 1) is not None:
                source = self.parent[self.bound[source.id][0]].value  # the `Assign`
            if not isinstance(source, ast.Dict) or None in source.keys:
                return None
            if attribute == "values":
                return list(source.values)
            return [
                ast.Tuple(elts=[k, v], ctx=ast.Load())
                for k, v in zip(source.keys, source.values, strict=True)
            ]
        return None

    @staticmethod
    def _patterns(values: list[Text], *, hidden: bool) -> list[Any] | None:
        if any(v.value is None for v in values):
            return None
        return [Text((v.value,), glob=True, hidden=hidden) for v in values]

    # --- checks --------------------------------------------------------------------------

    def run(self) -> Script:
        self._collect()
        for node in self.nodes:
            if not isinstance(node, _NODES):
                asynchronous = isinstance(node, _ASYNCHRONOUS)
                self._reject(node, f"it uses `{type(node).__name__}`", library=asynchronous)
            elif isinstance(node, ast.FunctionDef) and node.decorator_list:
                self._reject(node, "it uses a decorator")
            elif isinstance(node, ast.Name):
                self._check_name(node)
            elif isinstance(node, ast.Attribute):
                self._check_attribute(node)
            elif isinstance(node, ast.Call):
                self._check_call(node)
            if isinstance(node, (ast.Name, ast.Attribute)) and isinstance(node.ctx, ast.Load):
                self._look_for_harm(node)
        if self.queries and not self.databases:
            text = "it runs a query on a database that is not known"
            self._reject(self.nodes[0], text, library=True)
        reasons = [r for r in self.reasons if not (self.project and r.member)]
        modules = {*self.modules.values(), *(module for module, _ in self.members.values())}
        return Script(
            reasons=tuple(sorted(reasons, key=lambda r: r.line)),
            reads=tuple(dict.fromkeys(self.reads)),
            writes=tuple(dict.fromkeys(self.writes)),
            databases=tuple(dict.fromkeys(self.databases)),
            queries=tuple(dict.fromkeys(self.queries)),
            project=self.project,
            modules=tuple(sorted({m.split(".")[0] for m in modules})),
            deletions=tuple(dict.fromkeys(self.deletions)),
            commands=tuple(dict.fromkeys(self.commands)),
            moves=self.moves,
            client=self.client
            and all(r.library for r in self.reasons)
            and not (self.writes or self.deletions or self.commands or self.moves)
            and not self.databases,  # files too
            variables=tuple(dict.fromkeys(self.variables)),
            environment=self.environment or (self.lists_names and self.shows_unknown),
        )

    # --- what makes the script destructive -------------------------------------------------

    def _look_for_harm(self, node: ast.Name | ast.Attribute) -> None:
        """Note a function that deletes or runs a command, called or not (`map(os.remove, x)`)."""
        name = self._dotted(node)
        parent = self.parent.get(node)
        call = parent if isinstance(parent, ast.Call) and parent.func is node else None
        if name in self.rules["deletes"]:
            paths = self._harm_values(self._first_of(call, "path"))
            self.deletions += [Deletion(node.lineno, name, p) for p in paths]
        elif name in self.rules["runs"]:
            if call is not None:
                self._run_command(call)
        elif name in ("os.chdir", "contextlib.chdir"):
            self.moves = True
        elif name in ("os.environ", "os.environb"):
            self._look_at_environment(node, set())
        elif name in ("os.getenv", "os.getenvb"):
            if call is not None:
                self._look_at_variable(call, self._first_of(call, "key"))
        elif isinstance(node, ast.Attribute) and node.attr in self.rules["deleting_methods"]:
            # `Path.unlink(p)` is `p.unlink()`.
            by_class = (name or "").startswith("pathlib.")
            paths = self._harm_values(self._first_of(call, "self") if by_class else node.value)
            self.deletions += [Deletion(node.lineno, f".{node.attr}", p) for p in paths]

    @staticmethod
    def _first_of(call: ast.Call | None, name: str) -> ast.AST | None:
        if call is None:
            return None
        named = next((k.value for k in call.keywords if k.arg == name), None)
        return call.args[0] if call.args else named

    def _harm_values(self, node: ast.AST | None) -> list[Text]:
        return [UNKNOWN] if node is None else self._values(node)

    def _run_command(self, call: ast.Call) -> None:
        given = self._first_of(call, "args") or self._first_of(call, "cmd")
        where = next((k.value for k in call.keywords if k.arg == "cwd"), None)
        if given is None:
            return
        words = self._words(given)
        lines = self._values(given) if words is None else shell_words(words)
        directories = None if where is None else self._values(where)
        self.commands += shell_lines(call.lineno, lines, directories)

    # --- the environment ---------------------------------------------------------------------

    def _look_at_environment(self, node: ast.AST, seen: set[ast.AST]) -> None:
        """Follow `os.environ`, or a copy of it, to what is read from it."""
        if node in seen:
            return
        seen.add(node)
        parent = self.parent.get(node)
        outer = self.parent.get(parent) if parent is not None else None
        if isinstance(parent, ast.Subscript) and parent.value is node:
            if isinstance(parent.ctx, ast.Load):
                self._look_at_variable(parent, parent.slice)
        elif isinstance(parent, ast.Attribute):
            called = isinstance(outer, ast.Call) and outer.func is parent
            if parent.attr in ("get", "pop", "setdefault") and called:
                self._look_at_variable(outer, self._first_of(outer, "key"))
            elif parent.attr == "copy" and called:
                self._look_at_environment(outer, seen)
            elif parent.attr in ("items", "values"):
                self.environment |= self._shows(outer if called else parent, set())
            elif parent.attr == "keys":
                self.lists_names = True
        elif isinstance(parent, (ast.For, ast.comprehension)) or (
            isinstance(parent, ast.Call)
            and isinstance(parent.func, ast.Name)
            and parent.func.id in _ONLY_NAMES
        ):
            self.lists_names = True
        elif isinstance(parent, ast.keyword):
            # `env=os.environ` gives a program what it has anyway. `dict(**os.environ)` is a copy.
            if parent.arg is None:
                self._look_at_environment(outer, seen)
            elif parent.arg != "env":
                self.environment = True
        elif isinstance(parent, (ast.Dict, ast.BinOp)) or (
            isinstance(parent, ast.Call)
            and isinstance(parent.func, ast.Name)
            and parent.func.id == "dict"
        ):
            self._look_at_environment(parent, seen)
        elif isinstance(parent, (ast.Assign, ast.AnnAssign)):
            for use in self._uses_of(parent):
                self._look_at_environment(use, seen)
        elif self._shows(node, set()):
            self.environment = True

    def _look_at_variable(self, node: ast.AST, name: ast.AST | None) -> None:
        """Note the variable that `node` gives the value of, if the value may be shown."""
        if name is None or not self._shows(node, set()):
            return
        for text in self._values(name):
            if text.value is None:
                self.shows_unknown = True
            else:
                self.variables.append(text.value)

    def _uses_of(self, node: ast.Assign | ast.AnnAssign | ast.NamedExpr) -> list[ast.Name]:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        return [u for t in targets if isinstance(t, ast.Name) for u in self.uses.get(t.id, ())]

    def _shows(self, node: ast.AST, seen: set[ast.AST]) -> bool:
        """Whether a value may be printed or sent. No, if it is only counted, compared or tested;
        for everything that is not known to be harmless the answer is yes."""
        if node in seen:
            return False
        seen.add(node)
        parent = self.parent.get(node)
        if isinstance(parent, (ast.Expr, ast.Compare)):
            return False
        if isinstance(parent, ast.UnaryOp):
            return not isinstance(parent.op, ast.Not)
        if isinstance(parent, (ast.If, ast.While, ast.IfExp, ast.Assert)) and parent.test is node:
            return False
        if isinstance(parent, ast.comprehension) and node in parent.ifs:
            return False
        if isinstance(parent, ast.BoolOp):
            # `key and "set"` gives the key only if it is empty.
            if isinstance(parent.op, ast.And) and node is not parent.values[-1]:
                return False
            return self._shows(parent, seen)
        if isinstance(parent, ast.IfExp):
            return self._shows(parent, seen)
        if isinstance(parent, ast.Call) and isinstance(parent.func, ast.Name):
            return parent.func.id not in _ONLY_TESTS
        if isinstance(parent, ast.NamedExpr):
            return any(self._shows(n, seen) for n in (parent, *self._uses_of(parent)))
        if isinstance(parent, (ast.Assign, ast.AnnAssign)):
            targets = parent.targets if isinstance(parent, ast.Assign) else [parent.target]
            for target in targets:
                kept = isinstance(target, ast.Subscript) and self._dotted(target.value)
                if not isinstance(target, ast.Name) and kept != "os.environ":
                    return True
            return any(self._shows(use, seen) for use in self._uses_of(parent))
        return True

    def _words(self, node: ast.AST) -> list[list[Text]] | None:
        """The values of each argument in a list of them; None if it is not a list."""
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            left, right = self._words(node.left), self._words(node.right)
            if left is None and right is None:
                return None
            return [*(left or [[UNKNOWN]]), *(right or [[UNKNOWN]])]
        if isinstance(node, ast.Name):
            bound = self.bound.get(node.id, [])
            value = self._given(bound[0]) if len(bound) == 1 else None
            # `cmd.append(...)` may follow, which leaves the start as it is.
            return self._words(value) if isinstance(value, (ast.List, ast.Tuple)) else None
        if not isinstance(node, (ast.List, ast.Tuple)):
            return None
        return [
            [known("python3")] if self._dotted(e) == "sys.executable" else self._values(e)
            for e in node.elts
        ]

    def _is_called(self, node: ast.AST) -> bool:
        parent = self.parent.get(node)
        return isinstance(parent, ast.Call) and parent.func is node

    def _check_name(self, node: ast.Name) -> None:
        if not isinstance(node.ctx, ast.Load):
            return
        name = node.id
        if name in self.modules:
            if not isinstance(self.parent.get(node), ast.Attribute):
                self._reject(node, f"it uses the module `{name}` as a value")
            return
        if name in self.members:
            self._check_member(node, self.members[name])
        elif name not in self.bound:
            if name in self.rules["builtins"]:
                self._check_member(node, ("", name))
            elif name not in _ALLOWED_ENV_NAMES:
                self._reject(node, f"it uses `{name}`")

    def _check_member(self, node: ast.expr, member: tuple[str, str]) -> None:
        """A builtin, or a member of a module: some may be called but not passed around."""
        if member in _OPENING and not self._is_called(node):
            self._reject(node, f"it uses `{member[1]}` as a value")
        if member == ("", "type") and not self._names_type(node):
            self._reject(node, "it uses `type` other than to look at a type")

    def _names_type(self, node: ast.expr) -> bool:
        """`type(x)` gives a class, and with it a way to make a file without `open`."""
        call = self.parent.get(node)
        if not isinstance(call, ast.Call) or call.func is not node or len(call.args) != 1:
            return False
        user = self.parent.get(call)
        if isinstance(user, ast.Attribute):
            return user.attr == "__name__"
        if isinstance(user, ast.Call) and call in user.args:
            return self._member(user.func) in {("", "print"), ("", "str"), ("", "repr")}
        return isinstance(user, (ast.FormattedValue, ast.Compare))

    def _check_attribute(self, node: ast.Attribute) -> None:
        if self._module(node) is not None:
            if not isinstance(self.parent.get(node), ast.Attribute):
                self._reject(node, f"it uses the module `{node.attr}` as a value")
            return
        module = self._module(node.value)
        if not isinstance(node.ctx, ast.Load):
            row = getattr(self.parent.get(node), "value", None)
            if node.attr != "row_factory" or self._member(row) != ("sqlite3", "Row"):
                plain = module is None and not node.attr.startswith("__")
                text = f"it sets `{ast.unparse(node)}`"
                self._reject(node, text, member=module is None, library=plain)
            return
        if module is not None:
            if node.attr not in self.rules["modules"][module]:
                environment = module == "os" and node.attr in ("environ", "getenv")
                self._reject(node, f"it uses `{module}.{node.attr}`", library=environment)
            else:
                self._check_member(node, (module, node.attr))
        elif node.attr in _CALLED_ONLY:
            if not self._is_called(node):
                self._reject(node, f"it uses `.{node.attr}` as a value", member=True)
        elif node.attr not in self.rules["members"]:
            plain = not node.attr.startswith("__") and node.attr not in _TOUCHES_FILES
            self._reject(node, f"it uses `.{node.attr}`", member=True, library=plain)

    def _check_call(self, node: ast.Call) -> None:
        function = self._member(node.func)
        if function == ("", "open"):
            self._open(node, node.args[0] if node.args else None, node.args[1:])
        elif function == ("os", "makedirs"):
            self.writes += self._first(node)
        elif function == ("sqlite3", "connect"):
            self._connect(node)
        elif function is None and isinstance(node.func, ast.Attribute):
            self._method(node, node.func)

    def _first(self, node: ast.Call) -> list[Text]:
        given = node.args[0] if node.args and not isinstance(node.args[0], ast.Starred) else None
        return self._values(given) if given is not None else [UNKNOWN]

    def _open(self, node: ast.Call, path: ast.expr | None, rest: list[ast.expr]) -> None:
        options = {k.arg: k.value for k in node.keywords}
        # `opener`, `closefd` and `buffering` are left out; so is `**options`.
        plain = set(options) <= {"mode", "encoding", "errors", "newline"} and len(rest) <= 1
        if path is None or not plain or any(isinstance(a, ast.Starred) for a in (path, *rest)):
            self._reject(node, "it calls `open` with options that are not known")
            return
        mode = rest[0] if rest else options.get("mode")
        if mode is None:
            text = "r"
        elif isinstance(mode, ast.Constant) and isinstance(mode.value, str):
            text = mode.value
        else:
            self._reject(node, "it opens a file, and it is not known whether to write it")
            return
        paths = self._values(path)
        if set(text) <= set("rbt"):
            self.reads += paths
        else:
            self.writes += paths
            if "+" in text:
                self.reads += paths

    def _method(self, node: ast.Call, function: ast.Attribute) -> None:
        name, receiver = function.attr, function.value
        if name in _PATH_READS:
            self.reads += self._values(receiver)
        elif name in _PATH_WRITES:
            self.writes += self._values(receiver)
        elif name == "open":
            self._open(node, receiver, node.args)
        elif name == "replace":
            # `Path.replace` moves a file. It takes one argument, and `str.replace` two or more.
            dates = {k.arg for k in node.keywords} <= {
                "year", "month", "day", "hour", "minute", "second", "microsecond", "tzinfo", "fold",
            }  # fmt: skip
            starred = any(isinstance(a, ast.Starred) for a in node.args)
            if starred or not (len(node.args) >= 2 or (not node.args and dates)):
                self._reject(node, "its `.replace` may move a file", member=True)
        elif name == "copy":
            if node.args or node.keywords:  # `Path.copy` of Python 3.14
                self._reject(node, "its `.copy` may write a file", member=True)
        elif name == "format":
            # `"{0.__class__}".format(x)` reads members that no rule sees.
            text = receiver.value if isinstance(receiver, ast.Constant) else None
            fields = re.findall(r"\{([^{}:!]*)", text) if isinstance(text, str) else [None]
            if any(f is None or "." in f or "[" in f for f in fields):
                self._reject(node, "it uses `.format` with a text that is not plain", member=True)
        elif name == "execute":
            sql = node.args[0] if node.args else None
            if sql is None or isinstance(sql, ast.Starred):
                self._reject(node, "it runs a query that is not known", member=True, library=True)
            else:
                self.queries += self._values(sql)

    def _connect(self, node: ast.Call) -> None:
        options = {k.arg: k.value for k in node.keywords}
        if len(node.args) != 1 or not set(options) <= {"uri", "timeout"}:
            self._reject(node, "it calls `connect` with options that are not known")
            return
        for path in self._first(node):
            value = path.value
            if "uri" not in options or value is None or not value.startswith("file:"):
                self.databases.append(path)
                continue
            name, _, query = value.removeprefix("file:").partition("?")
            if query not in ("", "mode=ro", "immutable=1", "mode=ro&immutable=1") or "%" in name:
                self._reject(node, "it calls `connect` with options that are not known")
            self.databases.append(known(re.sub(r"^//(?=/)", "", name)))
