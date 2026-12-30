"""What the analysis of a script has to find out on disk (`scripts.Look`).

Nothing here runs a script or a statement, or changes a file: databases are opened read-only,
and a statement is only compiled.
"""

from __future__ import annotations

import fnmatch
import os
import re
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from urllib.parse import quote

from agent_harness.permissions.scripts import DatabaseRules, Push, QueryResult, Text

_WAL = b"\x02"
_HEADER = b"SQLite format 3\0"
MAX_TABLES = 200
# SQLite tells an authorizer nothing about `vacuum into`, which writes a file.
_READING = re.compile(
    r"(?:\s|--[^\n]*\n|/\*.*?\*/)*(?:select|with|values|pragma)\b", re.IGNORECASE | re.DOTALL
)


class DiskLook:
    def __init__(self, workspace: str) -> None:
        self.workspace = os.path.realpath(workspace)

    def shadowed(self, directory: str, modules: tuple[str, ...]) -> str | None:
        # Listed modules import others, so every name of the standard library counts. Nothing
        # imports `test`, and projects like the name.
        names = (set(sys.stdlib_module_names) | set(modules)) - {"test"}
        try:
            entries = sorted(os.listdir(directory))
        except OSError:
            return None  # Python finds nothing there either
        for entry in entries:
            stem, _, extension = entry.partition(".")
            if stem not in names:
                continue
            if extension:
                if extension in ("py", "pyc") or extension.endswith(("so", "pyd")):
                    return entry
            elif any(e.startswith("__init__.") for e in _entries(os.path.join(directory, entry))):
                return entry
        return None

    def is_project_module(self, directory: str, name: str) -> bool:
        if name in sys.stdlib_module_names or not name.isidentifier():
            return False
        real = os.path.realpath(directory)
        if real != self.workspace and not real.startswith(self.workspace.rstrip("/") + "/"):
            return False
        return any(_has_module(base, name) for base in (real, f"{self.workspace}/src"))

    def is_module(self, directory: str, name: str) -> bool:
        if name in sys.stdlib_module_names or not name.isidentifier():
            return False
        return _has_module(directory, name)

    def push_target(self, directory: str, name: str | None) -> Push:
        origin = _git(directory, "remote", "get-url", "--push", "origin")
        if name is None:
            branch = _git(directory, "symbolic-ref", "--short", "HEAD")
            settings = ["remote.pushDefault"]
            if branch:
                settings = [f"branch.{branch}.pushRemote", *settings, f"branch.{branch}.remote"]
            found = (_git(directory, "config", "--get", setting) for setting in settings)
            name = next(filter(None, found), "origin")
        if name.startswith("-"):
            return Push()
        address = _git(directory, "remote", "get-url", "--push", name)
        if address is None and re.search(r"[/:]", name):
            address = name
        return Push(
            _without_login(name),
            address and _without_login(address),
            origin and _without_login(origin),
        )

    def needs_writing(self, database: str) -> bool:
        try:
            with open(database, "rb") as file:
                header = file.read(20)
        except OSError:
            return False
        return header.startswith(_HEADER) and _WAL in header[18:20]

    def query(self, database: str, sql: Text, rules: DatabaseRules) -> QueryResult:
        if not os.path.isfile(database):
            # Opening it would make an empty file.
            return QueryResult("the database does not exist")
        # Opened read-only, a database in WAL mode still gets its two files if they are missing.
        options = "mode=ro" if os.path.exists(f"{database}-wal") else "mode=ro&immutable=1"
        try:
            with closing(
                sqlite3.connect(f"file:{quote(database)}?{options}", uri=True, timeout=1)
            ) as connection:
                return _query(connection, sql, rules)
        except sqlite3.Error as error:
            return QueryResult(f"the database cannot be read ({error})")


def _git(directory: str, *args: str) -> str | None:
    lines = git_lines(directory, *args)
    return lines[0] if lines else None


def git_lines(directory: str, *args: str) -> tuple[str, ...]:
    """A setting of the repository. `git config` and `git remote get-url` start nothing."""
    try:
        done = subprocess.run(
            ["git", "-C", directory, "-c", "core.fsmonitor=false", *args],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError):
        return ()
    return tuple(done.stdout.splitlines()) if done.returncode == 0 else ()


def _without_login(address: str) -> str:
    """`https://TOKEN@host` without the token. The user of `ssh://git@host` is no secret."""
    address = re.sub(r"^(https?://)[^/]*@", r"\1", address)
    return re.sub(r"^(\w+://[^/:@]*):[^/@]*@", r"\1@", address)


def _has_module(base: str, name: str) -> bool:
    return os.path.isfile(f"{base}/{name}.py") or any(
        e.endswith(".py") for e in _entries(f"{base}/{name}")
    )


def _entries(directory: str) -> list[str]:
    try:
        return os.listdir(directory)
    except OSError:
        return []


def _query(connection: sqlite3.Connection, sql: Text, rules: DatabaseRules) -> QueryResult:
    if sql.value is not None:
        statements = [sql.value]
    else:
        # `f"select count(*) from {table}"`: what it does with each of the tables.
        before, *after = sql.pieces
        gap = (
            len(sql.pieces) in (2, 3)
            and before is not None
            and after[0] is None
            and None not in after[1:]
            and before.rstrip(" \t\n\"'`[").lower().endswith((" from", "\nfrom", " join", "\njoin"))
        )
        if not gap:
            return QueryResult("it runs a query that its text does not show")
        rows = connection.execute("select name from sqlite_master where type in ('table', 'view')")
        tables = [name for (name,) in rows]
        if not tables or len(tables) > MAX_TABLES:
            return QueryResult("it runs a query on a table that its text does not show")
        statements = [before + name + "".join(after[1:]) for name in tables]
    sensitive: list[str] = []
    for statement in statements:
        result = _compile(connection, statement, rules)
        if result.problem:
            return result
        sensitive += result.sensitive
    return QueryResult(sensitive=tuple(dict.fromkeys(sensitive)))


def _compile(connection: sqlite3.Connection, sql: str, rules: DatabaseRules) -> QueryResult:
    """Have SQLite compile a statement, and note which columns it would read."""
    if not _READING.match(sql):
        return QueryResult("it runs a query that is not a plain read")
    columns: set[tuple[str, str]] = set()
    denied: list[str] = []

    def authorize(action: int, first: str | None, second: str | None, *_: str | None) -> int:
        if action == sqlite3.SQLITE_READ:
            columns.add((first or "", second or ""))
        elif action == sqlite3.SQLITE_FUNCTION:
            if (second or "").lower() in rules.denied_functions:
                denied.append(f"it calls `{second}`")
        elif action == sqlite3.SQLITE_PRAGMA:
            if (first or "").lower() not in rules.pragmas:
                denied.append(f"it uses `pragma {first}`")
        elif action not in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            denied.append("it runs a query that changes the database")
        return sqlite3.SQLITE_DENY if denied else sqlite3.SQLITE_OK

    connection.set_authorizer(authorize)
    try:
        connection.execute(f"EXPLAIN {sql}")
    except sqlite3.ProgrammingError as error:
        # Compiled, and then missing the values for its `?`.
        if "binding" not in str(error):
            return QueryResult(f"it runs a query that is not a single statement ({error})")
    except (sqlite3.Error, sqlite3.Warning) as error:
        if not denied:
            return QueryResult(f"it runs a query that does not compile ({error})")
    finally:
        connection.set_authorizer(None)
    if denied:
        return QueryResult(denied[0])
    names = sorted(f"{table}.{column}" for table, column in columns if column)
    return QueryResult(sensitive=tuple(n for n in names if is_sensitive(n, rules)))


def is_sensitive(column: str, rules: DatabaseRules) -> bool:
    """Whether `table.column` is on the list."""

    def matches(patterns: tuple[str, ...]) -> bool:
        return any(fnmatch.fnmatchcase(column.lower(), p.lower()) for p in patterns)

    return matches(rules.sensitive_columns) and not matches(rules.not_sensitive)


def split_statements(text: str) -> list[str]:
    """The statements of a text for the `sqlite3` command."""
    out, start = [], 0
    for i, character in enumerate(text):
        if character == ";" and sqlite3.complete_statement(text[start : i + 1]):
            out.append(text[start : i + 1])
            start = i + 1
    return [s for s in (*out, text[start:]) if s.strip(" \t\n;")]


def disk_look(workspace: str | Path) -> DiskLook:
    return DiskLook(str(workspace))
