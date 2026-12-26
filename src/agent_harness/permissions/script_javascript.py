"""Analyse an ad-hoc Node script (see `scripts.py`).

The grammar gives syntax only, so names are resolved here, by scope. Modules, `process`,
`require`, a database and the like can only stand where they are used on the spot: they are
never passed on or taken apart in ways that a rule does not see. So no value that the script
can reach by a computed key (`x[k]`) is one of them. What such a key does reach is `Function`,
by `constructor`, and that is turned off when the script runs (`HARDENED_NODE`).
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

from ast_grep_py import SgNode, SgRoot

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

_KINDS = frozenset(
    """program comment string string_fragment escape_sequence template_string template_substitution
    regex regex_pattern regex_flags number null true false undefined identifier property_identifier
    shorthand_property_identifier shorthand_property_identifier_pattern statement_identifier
    lexical_declaration variable_declaration variable_declarator object_pattern array_pattern
    pair_pattern rest_pattern assignment_pattern object_assignment_pattern object array pair
    computed_property_name spread_element method_definition function_declaration function_expression
    arrow_function formal_parameters statement_block return_statement expression_statement
    empty_statement if_statement else_clause for_statement for_in_statement while_statement
    do_statement switch_statement switch_body switch_case switch_default break_statement
    continue_statement labeled_statement throw_statement try_statement catch_clause finally_clause
    call_expression new_expression member_expression subscript_expression optional_chain arguments
    binary_expression unary_expression update_expression assignment_expression
    augmented_assignment_expression ternary_expression parenthesized_expression sequence_expression
    await_expression import_statement import_clause named_imports import_specifier
    namespace_import""".split()  # noqa: SIM905
)
_FUNCTIONS = frozenset({"function_declaration", "function_expression", "arrow_function"})
_SCOPES = _FUNCTIONS | {
    "program", "statement_block", "for_statement", "for_in_statement", "catch_clause",
    "switch_body", "method_definition",
}  # fmt: skip
_FIELDS = (
    "name", "value", "left", "right", "kind", "object", "property", "index", "function",
    "arguments", "constructor", "parameter", "parameters", "body", "operator", "key", "source",
    "argument", "alias", "condition", "consequence", "alternative",
)  # fmt: skip
_ESCAPES = {"n": "\n", "t": "\t", "r": "\r", "0": "\0"}
_FILE_READS = frozenset({"readFileSync"})
_FILE_WRITES = frozenset({"writeFileSync", "appendFileSync", "mkdirSync"})
_ITERATING = frozenset({"forEach", "map", "flatMap", "filter", "some", "every", "find"})
_DATABASE_OPTIONS = frozenset({"readOnly", "open", "timeout", "enableForeignKeyConstraints"})
_CALLABLE_GLOBALS = frozenset({"Array", "Date"})
ENVIRONMENT = "process.env"
_NAMING = frozenset(
    {"identifier", "shorthand_property_identifier", "member_expression", "subscript_expression"}
)
MAX_DEPTH = 12


class _Node:
    """A named node with its parent and fields, which the grammar's own nodes do not keep."""

    __slots__ = ("children", "end", "fields", "kind", "line", "names", "parent", "start", "text")

    def __init__(self, node: SgNode, parent: _Node | None) -> None:
        self.kind = node.kind()
        self.text = node.text()
        span = node.range()
        self.start, self.end, self.line = span.start.index, span.end.index, span.start.line + 1
        self.parent = parent
        self.names: dict[str, _Binding] = {}
        self.children = [_Node(c, self) for c in node.children() if c.is_named()]
        self.fields: dict[str, Any] = {}
        for name in _FIELDS:
            field = node.field(name)
            if field is None:
                continue
            span = field.range()
            place = (span.start.index, span.end.index, field.kind())
            same = (c for c in self.children if (c.start, c.end, c.kind) == place)
            # An operator or a keyword is not a named node: its text.
            self.fields[name] = next(same, field.text())

    def field(self, name: str) -> Any:
        return self.fields.get(name)

    def walk(self) -> Iterator[_Node]:
        yield self
        for child in self.children:
            yield from child.walk()


@dataclass(eq=False)
class _Binding:
    # The initial value; None if it is not known.
    value: _Node | None = None
    # `for (const x of VALUE)`.
    iterated: _Node | None = None
    parameter: _Node | None = None
    function: _Node | None = None
    reassigned: bool = False
    # A module, or one function of a module.
    module: str | None = None
    member: str | None = None
    database: bool = False
    # Something from the project's own code.
    foreign: bool = False
    # Where something from a module that is not listed comes from (`child_process.exec`).
    origin: str | None = None


def analyse_javascript(code: str, argv: tuple[str | None, ...], rules: ScriptRules) -> Script:
    try:
        root = SgRoot(code, "javascript").root()
        broken = root.find(kind="ERROR")
        if broken is not None:
            return Script((Reason(broken.range().start.line + 1, "it cannot be parsed"),))
        return _JavaScript(_Node(root, None), argv, rules.javascript, code).run()
    except RecursionError:
        return Script((Reason(1, "it is nested too deeply"),))


def _bare(node: _Node | None) -> _Node | None:
    while node is not None and node.kind == "parenthesized_expression" and len(node.children) == 1:
        node = node.children[0]
    return node


class _JavaScript:
    def __init__(
        self, root: _Node, argv: tuple[str | None, ...], rules: dict[str, Any], code: str
    ) -> None:
        self.root = root
        self.nodes = list(root.walk())
        self.argv = argv
        self.rules = rules
        self.code = code
        self.reasons: list[Reason] = []
        self.reads: list[Text] = []
        self.writes: list[Text] = []
        self.databases: list[Text] = []
        self.queries: list[Text] = []
        self.imports: list[Text] = []
        self.deletions: list[Deletion] = []
        self.commands: list[Command] = []
        self.moves = False
        self.variables: list[str] = []
        self.environment = False
        # It goes through the names in the environment, and shows a variable by an unknown name.
        self.lists_names = self.shows_unknown = False
        self.project = False
        # Values that have been followed, by expression.
        self.followed: dict[_Node, list[Text]] = {}
        # Identifiers that declare a name, and do not use it.
        self.declaring: set[int] = set()
        self.uses: dict[int, list[_Node]] = {}

    def _reject(self, node: _Node, text: str, member: bool = False) -> None:
        self.reasons.append(Reason(node.line, text, member))

    # --- names ---------------------------------------------------------------------------

    @staticmethod
    def _scope(node: _Node | None, function: bool = False) -> _Node:
        assert node is not None
        while node.parent is not None:
            if node.kind in (_FUNCTIONS | {"method_definition"} if function else _SCOPES):
                return node
            node = node.parent
        return node

    def _declare(self, scope: _Node, name: _Node, binding: _Binding) -> None:
        self.declaring.add(id(name))
        existing = scope.names.get(name.text)
        if existing is None:
            scope.names[name.text] = binding
            return
        existing.reassigned = True
        if existing.module or binding.module or existing.database or binding.database:
            self._reject(name, f"it declares `{name.text}` twice")

    def _pattern(self, scope: _Node, node: _Node, binding: _Binding) -> None:
        """Declare the names in a pattern. Only a plain name has the value."""
        if node.kind in ("identifier", "undefined"):
            self._declare(scope, node, binding)
            return
        for name in self._pattern_names(node):
            self._declare(scope, name, _Binding(foreign=binding.foreign))

    def _pattern_names(self, node: _Node) -> Iterator[_Node]:
        if node.kind in ("identifier", "shorthand_property_identifier_pattern"):
            yield node
        elif node.kind == "pair_pattern":
            yield from self._pattern_names(node.field("value"))
        elif node.kind in ("assignment_pattern", "object_assignment_pattern"):
            yield from self._pattern_names(node.children[0])
        elif node.kind in ("object_pattern", "array_pattern", "rest_pattern"):
            for child in node.children:
                yield from self._pattern_names(child)

    def _collect(self) -> None:
        for node in self.nodes:
            if node.kind == "variable_declarator":
                self._declarator(node)
            elif node.kind == "for_in_statement" and node.field("kind") is not None:
                scope = self._scope(node, function=True) if node.field("kind") == "var" else node
                operator = node.field("operator")
                right = node.field("right") if operator == "of" else None
                self._pattern(scope, node.field("left"), _Binding(iterated=right))
            elif node.kind in _FUNCTIONS or node.kind == "method_definition":
                self._function(node)
            elif node.kind == "catch_clause" and isinstance(node.field("parameter"), _Node):
                self._pattern(node, node.field("parameter"), _Binding())
            elif node.kind == "import_statement":
                self._import(node)
        for node in self.nodes:
            self._assigned(node)
        for node in self.nodes:
            if node.kind in ("identifier", "shorthand_property_identifier"):
                binding = self._resolve(node)
                if binding is not None and id(node) not in self.declaring:
                    self.uses.setdefault(id(binding), []).append(node)

    def _function(self, node: _Node) -> None:
        name = node.field("name")
        if isinstance(name, _Node) and node.kind in _FUNCTIONS:
            outer = node if node.kind == "function_expression" else self._scope(node.parent)
            self._declare(outer, name, _Binding(function=node))
        parameters = node.field("parameters")
        single = node.field("parameter")
        listed = parameters.children if isinstance(parameters, _Node) else [single]
        for parameter in listed:
            if isinstance(parameter, _Node) and parameter.kind != "comment":
                self._pattern(node, parameter, _Binding(parameter=parameter, function=node))

    def _declarator(self, node: _Node) -> None:
        name, value = node.field("name"), _bare(node.field("value"))
        parent = node.parent
        var = parent is not None and parent.kind == "variable_declaration"
        scope = self._scope(node, function=var)
        required = self._required(value) if value is not None else None
        if required is None:
            binding = _Binding(value=value)
            if value is not None and self._database_class(value):
                binding.database = True
            self._pattern(scope, name, binding)
            source = self._dotted(value)
            if source in ("process", ENVIRONMENT):
                if name.kind == "identifier" and scope.names[name.text] is binding:
                    binding.origin = source
                self._note_origins(scope, name, source)
            return
        if required in self.rules["modules"]:
            self._take_module(scope, name, required)
        else:
            self._pattern(scope, name, _Binding(foreign=True, origin=required))
            self._note_origins(scope, name, required)

    @staticmethod
    def _note_origins(scope: _Node, pattern: _Node, module: str) -> None:
        """`const {exec, spawn: s} = require("child_process")`."""
        for part in pattern.children if pattern.kind == "object_pattern" else ():
            pair = part.kind == "pair_pattern"
            key, local = (part.field("key"), part.field("value")) if pair else (part, part)
            if local.text in scope.names:
                scope.names[local.text].origin = f"{module}.{key.text}"

    def _take_module(self, scope: _Node, name: _Node, module: str) -> None:
        if name.kind == "identifier":
            self._declare(scope, name, _Binding(module=module))
            return
        if name.kind != "object_pattern":
            self._reject(name, f"it takes `{module}` apart in an unusual way")
            return
        for part in name.children:
            if part.kind == "shorthand_property_identifier_pattern":
                key, local = part, part
            elif part.kind == "pair_pattern" and part.field("value").kind == "identifier":
                key, local = part.field("key"), part.field("value")
            elif part.kind == "comment":
                continue
            else:
                self._reject(name, f"it takes `{module}` apart in an unusual way")
                return
            self._module_member(scope, key, local, module)

    def _module_member(self, scope: _Node, key: _Node, local: _Node, module: str) -> None:
        if key.text not in self.rules["modules"][module]:
            self._reject(key, f"it uses `{module}.{key.text}`")
        self._declare(scope, local, _Binding(module=module, member=key.text))

    def _import(self, node: _Node) -> None:
        source = node.field("source")
        name = source.text[1:-1].removeprefix("node:") if isinstance(source, _Node) else ""
        clause = next((c for c in node.children if c.kind == "import_clause"), None)
        if name == "process" and clause is not None and clause.text == "process":
            self.declaring.update(id(c) for c in clause.children)
            return  # the name means what it means without the import
        listed = name in self.rules["modules"]
        if not listed:
            self._foreign(node, known(name))
        for part in clause.children if clause is not None else ():
            if part.kind == "identifier":
                binding = _Binding(module=name) if listed else _Binding(foreign=True, origin=name)
                self._declare(self.root, part, binding)
            elif part.kind == "namespace_import":
                binding = _Binding(module=name) if listed else _Binding(foreign=True, origin=name)
                self._declare(self.root, part.children[0], binding)
            else:
                for item in part.children:
                    if item.kind != "import_specifier":
                        continue
                    local = item.children[-1]
                    self.declaring.add(id(item.children[0]))
                    if listed:
                        self._module_member(self.root, item.children[0], local, name)
                    else:
                        origin = f"{name}.{item.children[0].text}"
                        self._declare(self.root, local, _Binding(foreign=True, origin=origin))

    def _foreign(self, node: _Node, name: Text) -> None:
        """Code that is not on the list: the project's own, by a path, or anything else."""
        value = name.value
        if value is not None and re.match(r"\.{0,2}/", value):
            self.project = True
            self.imports.append(name)
        else:
            self._reject(node, f"it imports `{value if value is not None else '...'}`")

    def _assigned(self, node: _Node) -> None:
        """Note which names get another value, and which are only made by giving them one."""
        if node.kind in ("assignment_expression", "augmented_assignment_expression"):
            target = node.field("left")
        elif node.kind == "update_expression":
            target = _bare(node.children[0])
        elif node.kind == "for_in_statement" and node.field("kind") is None:
            target = node.field("left")
        elif node.kind == "unary_expression" and node.field("operator") == "delete":
            target = _bare(node.field("argument"))
        else:
            return
        self._target(node, target)

    def _target(self, node: _Node, target: _Node) -> None:
        if target.kind in ("member_expression", "subscript_expression"):
            root = target
            while root.kind in ("member_expression", "subscript_expression"):
                root = _bare(root.field("object"))
            exit_code = target.text == "process.exitCode" and self._lookup(node, "process") is None
            if root.kind != "identifier" or exit_code:
                # A value on the spot, `f().x = 1`; what `f` can give is a plain value.
                return
            binding = self._lookup(root, root.text)
            if binding is None or binding.module or binding.database:
                self._reject(node, f"it sets `{target.text[:60]}`")
            return
        names = list(self._pattern_names(target))
        if target.kind != "identifier" and any(
            n.kind in ("member_expression", "subscript_expression") for n in target.walk()
        ):
            self._reject(node, "it assigns in an unusual way")
        for name in names:
            binding = self._lookup(name, name.text)
            if binding is not None:
                binding.reassigned = True
                self.declaring.add(id(name))
                if binding.module or binding.database:
                    self._reject(node, f"it gives `{name.text}` another meaning")
            elif name.text in NODE_GLOBALS:
                self._reject(node, f"it gives `{name.text}` another meaning")
            else:
                # Without a declaration it is a global variable.
                self._declare(self.root, name, _Binding(reassigned=True))

    @staticmethod
    def _lookup(node: _Node | None, name: str) -> _Binding | None:
        while node is not None:
            if name in node.names:
                return node.names[name]
            node = node.parent
        return None

    def _resolve(self, node: _Node) -> _Binding | None:
        return self._lookup(node, node.text)

    # --- modules -------------------------------------------------------------------------

    def _required(self, node: _Node) -> str | None:
        """The module of a `require("...")`, without JSON files."""
        function = node.field("function") if node.kind == "call_expression" else None
        if not isinstance(function, _Node) or function.text != "require":
            return None
        if self._resolve(function) is not None:
            return None
        values = self._values(self._argument_nodes(node)[0]) if self._argument_nodes(node) else []
        if len(values) != 1 or values[0].ending == ".json" or values[0].value is None:
            return None
        name = values[0].value
        return None if name.endswith(".json") else name.removeprefix("node:")

    def _module_of(self, node: _Node | None) -> str | None:
        """The listed module that an expression stands for."""
        node = _bare(node)
        if node is None:
            return None
        if node.kind == "identifier":
            binding = self._resolve(node)
            if binding is not None:
                return binding.module if binding.member is None else None
            # `node -e` has the modules as global names.
            return node.text if node.text in self.rules["modules"] else None
        required = self._required(node)
        return required if required in self.rules["modules"] else None

    def _function_of(self, node: _Node | None) -> tuple[str, str] | None:
        """The (module, member) that an expression stands for."""
        node = _bare(node)
        if node is None:
            return None
        if node.kind == "identifier":
            binding = self._resolve(node)
            if binding is not None and binding.module and binding.member:
                return binding.module, binding.member
        elif node.kind == "member_expression":
            module = self._module_of(node.field("object"))
            if module is not None:
                return module, node.field("property").text
        return None

    def _dotted(self, node: _Node | None) -> str | None:
        """The full name of something from a module, listed or not (`fs.unlinkSync`)."""
        node = _bare(node)
        if node is None:
            return None
        name = None
        if node.kind in ("identifier", "shorthand_property_identifier"):
            binding = self._resolve(node)
            if binding is None:
                name = node.text if node.text in NODE_GLOBALS else None
            elif binding.module:
                name = f"{binding.module}.{binding.member}" if binding.member else binding.module
            else:
                name = binding.origin
        elif node.kind == "member_expression":
            outer = self._dotted(node.field("object"))
            name = outer and f"{outer}.{node.field('property').text}"
        elif node.kind == "call_expression":
            name = self._required(node)
        return name and re.sub(r"^fs[./]promises\b", "fs", name)

    def _database_class(self, node: _Node | None) -> bool:
        """`new DatabaseSync(...)`."""
        node = _bare(node)
        if node is None or node.kind != "new_expression":
            return False
        return self._function_of(node.field("constructor")) == ("sqlite", "DatabaseSync")

    @staticmethod
    def _argument_nodes(node: _Node) -> list[_Node]:
        arguments = node.field("arguments")
        if not isinstance(arguments, _Node):
            return []
        return [a for a in arguments.children if a.kind != "comment"]

    # --- values --------------------------------------------------------------------------

    def _values(self, node: _Node | None, depth: int = 0) -> list[Text]:
        node = _bare(node)
        if node is None:
            return [UNKNOWN]
        if node not in self.followed:
            # An expression that is made from itself is unknown.
            self.followed[node] = [UNKNOWN]
            found = self._try_values(node, depth) if depth <= MAX_DEPTH else None
            if found and len(found) <= MAX_VALUES:
                self.followed[node] = found
        return self.followed[node]

    @staticmethod
    def _unescape(text: str) -> Text:
        out = []
        for match in re.finditer(r"\\(.)|([^\\]+)", text, re.DOTALL):
            escaped, plain = match.groups()
            if plain is not None:
                out.append(plain)
            elif escaped in _ESCAPES:
                out.append(_ESCAPES[escaped])
            elif escaped.isalnum() or escaped in "\r\n\u2028\u2029":
                return UNKNOWN
            else:
                out.append(escaped)
        return known("".join(out))

    def _try_values(self, node: _Node, depth: int) -> list[Text] | None:
        if node.kind == "string":
            return [self._unescape(node.text[1:-1])]
        if node.kind == "template_string":
            pieces, position = [], node.start + 1
            for child in node.children:
                if child.kind != "template_substitution":
                    continue
                pieces.append([self._unescape(self.code[position : child.start])])
                pieces.append(self._values(child.children[0], depth + 1))
                position = child.end
            pieces.append([self._unescape(self.code[position : node.end - 1])])
            return combine(pieces)
        if node.kind == "binary_expression" and node.field("operator") == "+":
            sides = [self._values(node.field(f), depth + 1) for f in ("left", "right")]
            return combine(sides)
        if node.kind == "ternary_expression":
            return self._values(node.field("consequence"), depth + 1) + self._values(
                node.field("alternative"), depth + 1
            )
        if node.kind == "subscript_expression" and self._is_argv(node.field("object")):
            index = node.field("index")
            if not re.fullmatch(r"[1-9]\d?", index.text) or int(index.text) > len(self.argv):
                return None
            value = self.argv[int(index.text) - 1]
            return None if value is None else [known(value)]
        if node.kind == "call_expression":
            # Neither is listed, so these only matter for what the script deletes.
            made = self._dotted(node.field("function"))
            if made == "os.tmpdir":
                return [known("/tmp")]
            if made in ("fs.mkdtempSync", "fs.mkdtemp") and self._argument_nodes(node):
                given = self._values(self._argument_nodes(node)[0], depth + 1)
                return [v + known("XXXXXX") for v in given]
            if self._function_of(node.field("function")) not in (
                ("path", "join"),
                ("path", "resolve"),
            ):
                return None
            return self._joined([self._values(a, depth + 1) for a in self._argument_nodes(node)])
        if node.kind == "identifier":
            binding = self._resolve(node)
            return self._bound_values(binding, depth) if binding is not None else None
        return None

    @staticmethod
    def _joined(parts: list[list[Text]]) -> list[Text] | None:
        out = parts[0] if parts else None
        for part in parts[1:]:
            if out is None or len(out) * len(part) > MAX_VALUES:
                return None
            # Not `below`: `path.join("a", "/b")` is `a/b`, but `path.resolve` gives `/b`.
            if any((p.value or "/").startswith("/") for p in part):
                return None
            out = [a.below(b) for a in out for b in part]
        return out

    def _is_argv(self, node: _Node | None) -> bool:
        node = _bare(node)
        if node is None or node.kind != "member_expression" or node.text != "process.argv":
            return False
        return self._lookup(node, "process") is None

    def _bound_values(self, binding: _Binding, depth: int) -> list[Text] | None:
        if binding.reassigned:
            return None
        if binding.value is not None:
            return self._values(binding.value, depth + 1)
        if binding.iterated is not None:
            return self._element_values(binding.iterated, depth)
        if binding.parameter is not None:
            return self._parameter(binding, depth)
        return None

    def _element_values(self, node: _Node, depth: int) -> list[Text] | None:
        elements = self._elements(node, depth + 1)
        if elements is None:
            return None
        return [v for e in elements for v in self._values(e, depth + 1)]

    def _elements(self, node: _Node | None, depth: int) -> list[_Node] | None:
        node = _bare(node)
        if node is None or depth > MAX_DEPTH:
            return None
        if node.kind == "array":
            plain = all(c.kind not in ("spread_element", "comment") for c in node.children)
            return node.children if plain else None
        if node.kind == "identifier":
            binding = self._resolve(node)
            if binding is None or binding.reassigned or binding.value is None:
                return None
            if not all(self._only_looks(use) for use in self.uses.get(id(binding), [])):
                return None
            return self._elements(binding.value, depth + 1)
        return None

    def _only_looks(self, use: _Node) -> bool:
        """Whether this use of an array leaves it as it is, and gives it no second name."""
        parent = use.parent
        if parent is None:
            return False
        if parent.kind == "for_in_statement":
            return parent.field("right") is use
        if parent.kind != "member_expression" or parent.field("object") is not use:
            return False
        name, call = parent.field("property").text, parent.parent
        if name == "length":
            return call is not None and call.kind not in (
                "assignment_expression", "augmented_assignment_expression", "update_expression",
            )  # fmt: skip
        if name in ("includes", "indexOf", "join"):
            return True
        if name not in _ITERATING or call is None or call.field("function") is not parent:
            return False
        # The third parameter of the callback is the array itself.
        callback = _bare((self._argument_nodes(call) or [None])[0])
        return callback is not None and len(self._parameters(callback) or [0] * 3) < 3

    @staticmethod
    def _parameters(function: _Node) -> list[_Node] | None:
        if function.kind not in _FUNCTIONS:
            return None
        if isinstance(function.field("parameter"), _Node):
            return [function.field("parameter")]
        return [c for c in function.field("parameters").children if c.kind != "comment"]

    def _parameter(self, binding: _Binding, depth: int) -> list[Text] | None:
        """What a function gets for one of its parameters, from all of its calls."""
        function, parameter = binding.function, binding.parameter
        parameters = self._parameters(function) if function is not None else None
        if parameters is None or parameter not in parameters:
            return None
        index = parameters.index(parameter)
        outer = function.parent
        while outer is not None and outer.kind == "parenthesized_expression":
            outer = outer.parent
        if outer is not None and outer.kind == "arguments":
            # `["a", "b"].forEach(p => ...)`
            method = outer.parent.field("function")
            first = _bare(self._argument_nodes(outer.parent)[0]) is function
            if index or not first or not isinstance(method, _Node):
                return None
            if method.kind != "member_expression":
                return None
            if method.field("property").text not in _ITERATING:
                return None
            return self._element_values(method.field("object"), depth)
        named = None
        if function.kind == "function_declaration":
            named = self._lookup(function.parent, function.field("name").text)
        elif outer is not None and outer.kind == "variable_declarator":
            name = outer.field("name")
            named = self._resolve(name) if name.kind == "identifier" else None
        if named is None or named.reassigned:
            return None
        out: list[Text] = []
        for use in self.uses.get(id(named), []):
            call = use.parent
            if call is None or call.kind != "call_expression" or call.field("function") is not use:
                return None
            arguments = self._argument_nodes(call)
            if index >= len(arguments) or any(a.kind == "spread_element" for a in arguments):
                return None
            out += self._values(arguments[index], depth + 1)
        return out or None

    # --- checks --------------------------------------------------------------------------

    def run(self) -> Script:
        self._collect()
        for node in self.nodes:
            if node.kind not in _KINDS:
                self._reject(node, f"it uses `{node.text.split(chr(10))[0][:40]}`")
            elif node.kind in ("identifier", "shorthand_property_identifier"):
                if id(node) not in self.declaring:
                    self._check_name(node)
            elif node.kind == "member_expression":
                self._check_member(node)
            elif node.kind == "call_expression":
                self._check_call(node)
            elif node.kind == "new_expression":
                self._check_new(node)
            elif node.kind in ("shorthand_property_identifier_pattern", "pair_pattern"):
                key = node.field("key") if node.kind == "pair_pattern" else node
                if key.text.strip("'\"") in self.rules["hidden"]:
                    self._reject(node, f"it uses `.{key.text}`")
            if node.kind in ("identifier", "member_expression") and id(node) not in self.declaring:
                self._look_for_harm(node)
            if node.kind in _NAMING and id(node) not in self.declaring:
                self._look_for_variables(node)
        reasons = [r for r in self.reasons if not (self.project and r.member)]
        return Script(
            reasons=tuple(sorted(dict.fromkeys(reasons), key=lambda r: r.line)),
            reads=tuple(dict.fromkeys(self.reads)),
            writes=tuple(dict.fromkeys(self.writes)),
            databases=tuple(dict.fromkeys(self.databases)),
            queries=tuple(dict.fromkeys(self.queries)),
            project=self.project,
            imports=tuple(dict.fromkeys(self.imports)),
            deletions=tuple(dict.fromkeys(self.deletions)),
            commands=tuple(dict.fromkeys(self.commands)),
            moves=self.moves,
            variables=tuple(dict.fromkeys(self.variables)),
            environment=self.environment or (self.lists_names and self.shows_unknown),
        )

    # --- the environment ---------------------------------------------------------------------

    def _look_for_variables(self, node: _Node) -> None:
        """Note the variables of `process.env` whose values may be shown."""
        if node.kind == "subscript_expression":
            if self._dotted(node.field("object")) == ENVIRONMENT and self._shows(node, set()):
                for text in self._values(node.field("index")):
                    if text.value is None:
                        self.shows_unknown = True
                    else:
                        self.variables.append(text.value)
            return
        name = self._dotted(node) or ""
        if name == ENVIRONMENT:
            self._look_at_environment(node, set())
        elif (
            name.startswith(f"{ENVIRONMENT}.") and name.count(".") == 2 and self._shows(node, set())
        ):
            self.variables.append(name.rpartition(".")[2])

    def _outer(self, node: _Node) -> tuple[_Node, _Node | None]:
        """An expression with the parentheses around it, and what it is part of."""
        while node.parent is not None and node.parent.kind == "parenthesized_expression":
            node = node.parent
        return node, node.parent

    def _look_at_environment(self, node: _Node, seen: set[_Node]) -> None:
        """Follow `process.env`, or a copy of it, to where all of it may be shown."""
        if node in seen:
            return
        seen.add(node)
        node, parent = self._outer(node)
        kind = parent.kind if parent is not None else ""
        if kind in ("member_expression", "subscript_expression", "expression_statement"):
            return  # one variable; `_look_for_variables` sees it
        if kind == "for_in_statement" and parent.field("operator") == "in":
            self.lists_names = True
        elif kind == "binary_expression" and parent.field("operator") == "in":
            return
        elif node.kind == "shorthand_property_identifier" and node.text == "env":
            return  # `{env}` gives a program what it has anyway
        elif kind == "pair" and parent.field("key").text == "env":
            return
        elif kind == "spread_element" and parent.parent.kind == "object":
            self._look_at_environment(parent.parent, seen)
        elif kind == "arguments":
            function = _bare(parent.parent.field("function"))
            name = function.text if function is not None else ""
            if name == "Object.keys":
                self.lists_names = True
            elif name == "Object.assign":
                self._look_at_environment(parent.parent, seen)
            else:
                self.environment = True
        elif kind == "variable_declarator":
            for use in self._uses_of(parent.field("name")):
                self._look_at_environment(use, seen)
        else:
            self.environment = True

    def _uses_of(self, name: _Node) -> list[_Node]:
        binding = self._resolve(name) if name.kind == "identifier" else None
        return self.uses.get(id(binding), []) if binding is not None else []

    def _shows(self, node: _Node, seen: set[_Node]) -> bool:
        """Whether a value may be printed or sent, as in `script_python.py`."""
        if node in seen:
            return False
        seen.add(node)
        node, parent = self._outer(node)
        if parent is None or parent.kind == "expression_statement":
            return False
        operator = parent.field("operator")
        if parent.kind == "unary_expression":
            return operator not in ("!", "typeof", "void", "delete")
        if parent.kind == "binary_expression":
            if operator in ("===", "!==", "==", "!=", "in", "instanceof"):
                return False
            if operator == "&&" and parent.field("left") is node:
                return False
            return operator not in ("&&", "||", "??") or self._shows(parent, seen)
        if parent.field("condition") is node:
            return False
        if parent.kind == "ternary_expression":
            return self._shows(parent, seen)
        if parent.kind == "member_expression":
            return parent.field("property").text != "length"
        if parent.kind == "arguments":
            function = _bare(parent.parent.field("function"))
            return function is None or function.text != "Boolean"
        if parent.kind == "assignment_expression":
            target = parent.field("left")
            if target is node:
                return False
            if target.kind == "identifier":
                return any(self._shows(use, seen) for use in self._uses_of(target))
            return not (self._dotted(target) or "").startswith(f"{ENVIRONMENT}.")
        if parent.kind == "variable_declarator" and parent.field("name").kind == "identifier":
            return any(self._shows(use, seen) for use in self._uses_of(parent.field("name")))
        return True

    def _look_for_harm(self, node: _Node) -> None:
        """Note a function that deletes or runs a command, called or not (`x.forEach(unlinkSync)`)."""
        name = self._dotted(node)
        if name is None:
            return
        called = self._place(node) == "called"
        parent = node.parent
        while called and parent.kind == "parenthesized_expression":
            parent = parent.parent
        arguments = self._argument_nodes(parent) if called else []
        recursive = any("recursive" in a.text for a in arguments[1:])
        if name in self.rules["deletes"] or (
            name in self.rules["deletes_if_recursive"] and recursive
        ):
            paths = self._values(arguments[0]) if arguments else [UNKNOWN]
            self.deletions += [Deletion(node.line, name, p) for p in paths]
        elif name in self.rules["runs"] and arguments:
            self._run_command(name, arguments)
        elif name == "process.chdir":
            self.moves = True

    def _run_command(self, name: str, arguments: list[_Node]) -> None:
        lines = self._values(arguments[0])
        if name.removesuffix("Sync") != "child_process.exec":
            given = _bare(arguments[1]) if len(arguments) > 1 else None
            if given is not None and given.kind == "identifier":
                binding = self._resolve(given)
                given = _bare(binding.value) if binding is not None else None
            if given is not None and given.kind == "array":
                rest = [self._values(c) for c in given.children if c.kind != "comment"]
                lines = shell_words([lines, *rest])
            elif given is not None and given.kind != "object":
                lines = shell_words([lines, [UNKNOWN]])
        options = _bare(arguments[-1])
        where = next(
            (
                c.field("value")
                for c in (options.children if options.kind == "object" else ())
                if c.kind == "pair" and c.field("key").text == "cwd"
            ),
            None,
        )
        directories = None if where is None else self._values(where)
        self.commands += shell_lines(arguments[0].line, lines, directories)

    @staticmethod
    def _place(node: _Node) -> str:
        """How an expression is used: `called`, `object` of a member, `new`, or as a `value`."""
        parent = node.parent
        while parent is not None and parent.kind == "parenthesized_expression":
            node, parent = parent, parent.parent
        if parent is None:
            return "value"
        if parent.kind == "call_expression" and parent.field("function") is node:
            return "called"
        if parent.kind == "member_expression" and parent.field("object") is node:
            return "object"
        if parent.kind == "new_expression" and parent.field("constructor") is node:
            return "new"
        return "value"

    def _check_name(self, node: _Node) -> None:
        place, name = self._place(node), node.text
        binding = self._resolve(node)
        if binding is not None:
            if binding.member is not None:
                wanted = "new" if binding.member == "DatabaseSync" else "called"
                if place != wanted:
                    self._reject(node, f"it uses `{name}` as a value")
            elif (binding.module is not None or binding.database) and place != "object":
                self._reject(node, f"it uses `{name}` as a value")
            return
        listed = self.rules["globals"].get(name)
        if listed is True:
            return
        if name == "require":
            fine = place == "called"
        elif name == "process" or name in self.rules["modules"]:
            fine = place == "object"
        elif listed is None:
            self._reject(node, f"it uses `{name}`")
            return
        else:
            parent = node.parent
            tested = (
                parent is not None
                and parent.kind == "binary_expression"
                and parent.field("operator") == "instanceof"
            )
            fine = place in ("object", "new") or tested
            fine = fine or (place == "called" and name in _CALLABLE_GLOBALS)
        if not fine:
            self._reject(node, f"it uses `{name}` as a value")

    def _check_member(self, node: _Node) -> None:
        name, place = node.field("property").text, self._place(node)
        target = _bare(node.field("object"))
        module = self._module_of(target)
        if module is not None:
            if name not in self.rules["modules"][module]:
                self._reject(node, f"it uses `{module}.{name}`")
            elif place != ("new" if name == "DatabaseSync" else "called"):
                self._reject(node, f"it uses `{module}.{name}` as a value")
            return
        if target.kind == "identifier" and self._resolve(target) is None:
            if target.text == "process":
                self._check_process(node, name, place)
                return
            listed = self.rules["globals"].get(target.text)
            if listed is not None and listed is not True:
                if name not in listed:
                    self._reject(node, f"it uses `{target.text}.{name}`")
                return
        if self._is_database(target):
            if name not in ("prepare", "close") or place != "called":
                self._reject(node, f"it uses `.{name}` of a database")
            return
        if name in self.rules["hidden"]:
            outer = node.parent
            named = outer is not None and outer.kind == "member_expression"
            if not (name == "constructor" and named and outer.field("property").text == "name"):
                self._reject(node, f"it uses `.{name}`")
        elif place == "called" and name not in self.rules["methods"]:
            self._reject(node, f"it calls `.{name}`", member=True)

    def _is_database(self, node: _Node) -> bool:
        if node.kind == "identifier":
            binding = self._resolve(node)
            return binding is not None and binding.database
        return self._database_class(node)

    def _check_process(self, node: _Node, name: str, place: str) -> None:
        if name not in self.rules["process"]:
            self._reject(node, f"it uses `process.{name}`")
            return
        parent = node.parent
        if name == "stdout":
            write = (
                place == "object"
                and parent.field("property").text == "write"
                and (self._place(parent) == "called")
            )
            if not write:
                self._reject(node, "it uses `process.stdout` other than to write")
        elif name == "stdin":
            read = parent.kind == "for_in_statement" and parent.field("right") is node
            if not read and not (place == "object" and self._place(parent) == "called"):
                self._reject(node, "it uses `process.stdin` as a value")

    def _check_call(self, node: _Node) -> None:
        function = _bare(node.field("function"))
        arguments = self._argument_nodes(node)
        if not isinstance(node.field("arguments"), _Node) or (
            node.field("arguments").kind != "arguments"
        ):
            self._reject(node, "it calls a function with a template")
            return
        if function is None or function.kind not in (
            "identifier",
            "member_expression",
            *_FUNCTIONS,
        ):
            self._reject(node, "it calls a function that its text does not name", member=True)
            return
        if function.kind == "identifier" and function.text == "require":
            if self._resolve(function) is None:
                self._check_require(node, arguments)
            return
        member = self._function_of(function)
        if member is not None:
            self._check_module_call(node, member, arguments)
            return
        if function.kind != "member_expression":
            return
        name, target = function.field("property").text, _bare(function.field("object"))
        if name == "prepare" and self._is_database(target):
            self.queries += self._values(arguments[0]) if len(arguments) == 1 else [UNKNOWN]
        elif name == "write" and target.text != "process.stdout":
            self._reject(node, "it calls `.write`", member=True)

    def _check_require(self, node: _Node, arguments: list[_Node]) -> None:
        values = self._values(arguments[0]) if len(arguments) == 1 else [UNKNOWN]
        if all((v.value or v.ending or "").endswith(".json") for v in values):
            for text in values:
                first = text.pieces[0] or ""
                if re.match(r"\.{0,2}/", first):
                    self.reads.append(text)
                elif re.match(r"@?\w", first):
                    self.reads.append(known("node_modules/") + text)  # a file of a package
                else:
                    self._reject(node, "it loads a file that is not known")
            return
        name = self._required(node)
        if name not in self.rules["modules"]:
            self._foreign(node, values[0] if len(values) == 1 else UNKNOWN)
            return
        parent, value = node.parent, node
        while parent is not None and parent.kind == "parenthesized_expression":
            value, parent = parent, parent.parent
        declared = (
            parent is not None
            and parent.kind == "variable_declarator"
            and (parent.field("value") is value)
        )
        if not declared and self._place(node) != "object":
            self._reject(node, f"it uses the module `{name}` as a value")

    def _check_module_call(
        self, node: _Node, member: tuple[str, str], arguments: list[_Node]
    ) -> None:
        module, name = member
        if module != "fs" or name not in _FILE_READS | _FILE_WRITES:
            return
        if not arguments or any(a.kind == "spread_element" for a in arguments):
            self._reject(node, f"it calls `{name}` with arguments that are not known")
            return
        if name in _FILE_READS and arguments[0].text in ("0", "'/dev/stdin'", '"/dev/stdin"'):
            return
        # An option `flag` can turn a read into a write.
        options = arguments[1:] if name in _FILE_READS else arguments[2:]
        if name == "mkdirSync":
            options = []
        if not all(self._harmless_options(option) for option in options):
            self._reject(node, f"it calls `{name}` with options that are not known")
        paths = self._values(arguments[0])
        if name in _FILE_READS:
            self.reads += paths
        else:
            self.writes += paths

    @staticmethod
    def _harmless_options(node: _Node) -> bool:
        if node.kind == "string":
            return True
        return node.kind == "object" and all(
            c.kind == "pair" and c.field("key").text == "encoding" for c in node.children
        )

    def _check_new(self, node: _Node) -> None:
        constructor = _bare(node.field("constructor"))
        if self._database_class(node):
            self._check_database(node)
            return
        plain = constructor.kind in ("identifier", "member_expression")
        root = constructor.text.split(".")[0]
        if (
            not plain
            or constructor.text not in self.rules["constructors"]
            or self._lookup(constructor, root) is not None
        ):
            self._reject(node, f"it makes a `{constructor.text[:40]}`", member=plain)

    def _check_database(self, node: _Node) -> None:
        arguments = self._argument_nodes(node)
        options = arguments[1] if len(arguments) == 2 else None
        plain = len(arguments) in (1, 2) and arguments[0].kind != "spread_element"
        if options is not None:
            plain = (
                plain
                and options.kind == "object"
                and all(
                    c.kind == "pair" and c.field("key").text in _DATABASE_OPTIONS
                    for c in options.children
                )
            )
        if not plain:
            self._reject(node, "it opens a database with options that are not known")
            return
        self.databases += self._values(arguments[0])
        # Kept in a variable of its own, or used on the spot.
        parent = node.parent
        kept = (
            parent.kind == "variable_declarator"
            and parent.field("name").kind == "identifier"
            and self._resolve(parent.field("name")).database
        )
        if not kept and self._place(node) != "object":
            self._reject(node, "it uses a database as a value")


# The global names of Node 22 that are not JavaScript's own, and the modules, which are global in
# `node -e`. A name that is in neither list here nor in `scripts.yaml` is unknown when it is read,
# so a gap here only lets a script assign to it.
NODE_GLOBALS = frozenset(
    """Object Function Array Number parseFloat parseInt Infinity NaN undefined Boolean String Symbol
    Date Promise RegExp Error AggregateError EvalError RangeError ReferenceError SyntaxError
    TypeError URIError globalThis JSON Math Intl ArrayBuffer Atomics DataView Map BigInt Set WeakMap
    WeakSet Proxy Reflect FinalizationRegistry WeakRef decodeURI decodeURIComponent encodeURI
    encodeURIComponent escape unescape eval isFinite isNaN console process global Buffer
    clearImmediate setImmediate URL URLSearchParams AbortController AbortSignal Event EventTarget
    TextEncoder TextDecoder clearInterval clearTimeout setInterval setTimeout queueMicrotask
    structuredClone atob btoa performance fetch Headers Request Response WebSocket SharedArrayBuffer
    WebAssembly navigator crypto assert async_hooks buffer child_process cluster constants dgram
    diagnostics_channel dns domain events fs http http2 https inspector net os path perf_hooks
    punycode querystring readline repl stream string_decoder sys timers tls trace_events tty url
    util v8 vm wasi worker_threads zlib sqlite module exports require arguments __filename
    __dirname""".split()  # noqa: SIM905
)
