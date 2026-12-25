"""SWE-bench Verified as a source of tasks: instances, repository checkouts, gold locations."""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from agent_harness.tools import code_search as cs

DATASET = "SWE-bench/SWE-bench_Verified"
_ROWS_URL = "https://datasets-server.huggingface.co/rows"
_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def cache_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "agent-harness"


@dataclass(frozen=True)
class Instance:
    instance_id: str
    repo: str
    base_commit: str
    problem_statement: str
    patch: str


def load_instances() -> dict[str, Instance]:
    """All SWE-bench Verified instances, downloaded once and cached as JSON lines."""
    cached = cache_dir() / "swebench_verified.jsonl"
    if not cached.is_file():
        rows: list[dict] = []
        total = None
        while total is None or len(rows) < total:
            query = urllib.parse.urlencode(
                {
                    "dataset": DATASET,
                    "config": "default",
                    "split": "test",
                    "offset": len(rows),
                    "length": 100,
                }
            )
            with urllib.request.urlopen(f"{_ROWS_URL}?{query}", timeout=60) as response:
                page = json.load(response)
            total = page["num_rows_total"]
            if not page["rows"]:
                break
            rows += [item["row"] for item in page["rows"]]
        cached.parent.mkdir(parents=True, exist_ok=True)
        fields = ("instance_id", "repo", "base_commit", "problem_statement", "patch")
        with cached.open("w", encoding="utf-8") as handle:
            for row in rows:
                handle.write(json.dumps({key: row[key] for key in fields}) + "\n")
    instances = {}
    with cached.open(encoding="utf-8") as handle:
        for line in handle:
            instance = Instance(**json.loads(line))
            instances[instance.instance_id] = instance
    return instances


# Checkouts --------------------------------------------------------------------------------

_repo_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _git(args: list[str], cwd: Path | None = None, timeout: int = 1800) -> str:
    proc = subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=timeout, check=False
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:3])} failed: {proc.stderr.strip()[-400:]}")
    return proc.stdout


def checkout(instance: Instance) -> Path:
    """A working tree of the instance's repository at its base commit.

    Repositories are cloned once without file contents; each checkout downloads only what its
    commit needs. Blocking; call it from a thread.
    """
    with _locks_guard:
        lock = _repo_locks.setdefault(instance.repo, threading.Lock())
    mirror = cache_dir() / "repos" / instance.repo.replace("/", "__")
    tree = cache_dir() / "worktrees" / instance.instance_id
    with lock:
        if not (mirror / "HEAD").is_file() and not (mirror / ".git").exists():
            mirror.parent.mkdir(parents=True, exist_ok=True)
            _git(
                [
                    "clone",
                    "--filter=blob:none",
                    "--no-checkout",
                    f"https://github.com/{instance.repo}.git",
                    str(mirror),
                ]
            )
        if tree.exists():
            head = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=tree, capture_output=True, text=True, check=False
            ).stdout.strip()
            if head == instance.base_commit:
                return tree
            release(instance)
        try:
            _git(["cat-file", "-e", f"{instance.base_commit}^{{commit}}"], cwd=mirror)
        except RuntimeError:
            _git(["fetch", "--filter=blob:none", "origin", instance.base_commit], cwd=mirror)
        tree.parent.mkdir(parents=True, exist_ok=True)
        _git(
            ["worktree", "add", "--detach", "--force", str(tree), instance.base_commit], cwd=mirror
        )
    return tree


def release(instance: Instance) -> None:
    """Remove an instance's working tree. The cloned repository stays cached."""
    mirror = cache_dir() / "repos" / instance.repo.replace("/", "__")
    tree = cache_dir() / "worktrees" / instance.instance_id
    if tree.exists() and mirror.exists():
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(tree)],
            cwd=mirror,
            capture_output=True,
            check=False,
        )


# Gold locations ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Gold:
    """Where the reference patch changes existing code, in base-commit line numbers."""

    files: tuple[str, ...]
    lines: dict[str, tuple[int, ...]]
    functions: tuple[tuple[str, str, int, int], ...]  # file, qualified name, start, end


def changed_lines(patch: str) -> dict[str, list[int]]:
    """Old-side line numbers each file's hunks touch. Files the patch creates are left out.

    A removed or replaced line counts as itself. A pure insertion counts as the line it
    follows, which is the place a reader would have to be looking at to make it.
    """
    out: dict[str, list[int]] = {}
    path: str | None = None
    old = 0
    for line in patch.splitlines():
        if line.startswith("--- "):
            target = line[4:].strip()
            path = None if target == "/dev/null" else target.removeprefix("a/")
            continue
        if line.startswith("+++ ") or path is None:
            continue
        match = _HUNK.match(line)
        if match:
            old = int(match.group(1))
            continue
        if line.startswith("-"):
            out.setdefault(path, []).append(old)
            old += 1
        elif line.startswith("+"):
            out.setdefault(path, []).append(max(old - 1, 1))
        elif line.startswith(" ") or line == "":
            old += 1
    return {file: sorted(set(numbers)) for file, numbers in out.items()}


def gold_locations(patch: str, tree: Path) -> Gold:
    lines = {file: tuple(n) for file, n in changed_lines(patch).items() if (tree / file).is_file()}
    functions: dict[tuple[str, str], tuple[int, int]] = {}
    for file, numbers in lines.items():
        lang = cs.language_of(file)
        if lang not in cs.DEFINITION_KINDS:
            continue
        try:
            defs = cs.definitions(cs._source(tree / file), lang)
        except cs.ToolInputError:
            continue
        for number in numbers:
            enclosing = cs.enclosing_definition(defs, number, number)
            if enclosing is not None:
                functions[(file, enclosing.qualified)] = (enclosing.start, enclosing.end)
    return Gold(
        files=tuple(sorted(lines)),
        lines=lines,
        functions=tuple((f, q, s, e) for (f, q), (s, e) in sorted(functions.items())),
    )
