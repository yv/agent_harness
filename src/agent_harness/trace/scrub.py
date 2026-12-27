"""Replace credentials in what earlier runs stored: `harness trace scrub`."""

from __future__ import annotations

import json
import os
import time
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

from agent_harness.models import env_file
from agent_harness.permissions import default_policy, find_credentials
from agent_harness.permissions.secrets import CredentialFilter, known_values
from agent_harness.trace.recorder import state_dir

# A file that changed a moment ago may belong to a session that still appends to it.
_IN_USE_SECONDS = 600


def _stored(root: Path) -> Iterator[Path]:
    yield from sorted((root / "sessions").rglob("*.json*"))
    yield from sorted((root / "handoffs").rglob("*.json"))
    yield from sorted(p for p in (root / "history").rglob("*") if p.is_file())


def _workspaces(root: Path) -> set[str]:
    found = set()
    for file in (root / "sessions").glob("*/meta.json"):
        try:
            found.add(json.loads(file.read_text(encoding="utf-8")).get("cwd"))
        except (OSError, ValueError, AttributeError):
            continue
    return {cwd for cwd in found if isinstance(cwd, str) and os.path.isdir(cwd)}


def _filter(root: Path) -> CredentialFilter:
    rules = default_policy().tables.credentials
    files: list[str | Path] = [env_file()]
    files += find_credentials("/nonexistent", rules, Path.home()).paths
    for cwd in _workspaces(root):
        files += Path(cwd).glob(".env*")
    return CredentialFilter(rules, known_values(os.environ, files, rules))


def _count(value: object, filter: CredentialFilter, counts: Counter[str]) -> None:
    """Add the kinds of credentials in a tree, once per text that holds them."""
    if isinstance(value, str):
        counts.update(filter.kinds(value))
    elif isinstance(value, dict):
        for item in value.values():
            _count(item, filter, counts)
    elif isinstance(value, list):
        for item in value:
            _count(item, filter, counts)


def _cleaned(text: str, filter: CredentialFilter, counts: Counter[str]) -> str:
    """One JSON value or a plain text, without credentials; the same text if it has none."""
    try:
        data = json.loads(text)
    except ValueError:
        counts.update(filter.kinds(text))
        return filter.clean(text)
    clean = filter.clean_tree(data)
    if clean == data:
        return text
    before = counts.total()
    _count(data, filter, counts)
    if counts.total() == before:
        counts["by its name"] += 1  # such as an AWS secret key, which has no format
    return json.dumps(clean, ensure_ascii=False)


def scrub_file(file: Path, filter: CredentialFilter, *, apply: bool) -> Counter[str]:
    """What kinds of credentials the file holds; with `apply` they are replaced."""
    counts: Counter[str] = Counter()
    text = file.read_text(encoding="utf-8", errors="surrogateescape")
    if file.suffix == ".jsonl":
        lines = (_cleaned(line, filter, counts) for line in text.split("\n"))
        clean = "\n".join(lines)
    else:
        clean = _cleaned(text, filter, counts)
    if apply and clean != text:
        # Not in place: an interruption must not leave half a trace.
        temporary = file.with_name(file.name + ".scrub")
        temporary.write_text(clean, encoding="utf-8", errors="surrogateescape")
        temporary.chmod(file.stat().st_mode)
        temporary.replace(file)
    return counts


def scrub_command(*, apply: bool = False, root: Path | None = None) -> int:
    root = root or state_dir()
    filter = _filter(root)
    changed = skipped = 0
    for file in _stored(root):
        try:
            if time.time() - file.stat().st_mtime < _IN_USE_SECONDS:
                skipped += 1
                continue
            counts = scrub_file(file, filter, apply=apply)
        except OSError as error:
            print(f"{file}: {error.strerror}")
            continue
        if counts:
            changed += 1
            kinds = ", ".join(f"{kind} ({n})" for kind, n in counts.most_common())
            print(f"{file.relative_to(root)}: {kinds}")
    done = "Changed" if apply else "Would change"
    print(f"{done} {changed} files." + ("" if apply or not changed else " Pass --apply to do it."))
    if skipped:
        print(f"Skipped {skipped} files that changed in the last 10 minutes.")
    if changed:
        print(
            "The credentials in these files may have been sent to a model provider: replace them "
            "where they were issued."
        )
    print(
        f"The conversations in {root / 'sessions.db'} are not changed; the filter cleans them when "
        "they are sent."
    )
    return 0
