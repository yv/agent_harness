"""Find credentials in any text and put placeholders in their place.

The rest of the permissions guards files and commands that are known to hold credentials. This
looks at content: a key in a log, a notebook or a message of the user. It knows the formats in
`commands.yaml` (`credentials.formats`), private keys, and the values of the credentials that this
machine has. It does not guess by randomness, since hashes look the same.

A placeholder names the kind and has a keyed hash, so that a model can tell whether two of them
are the same value while nobody can test a guess. Nothing ever puts the value back.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from threading import Lock
from typing import Any

from agent_harness.permissions.credentials import CredentialRules, read_credential_file

PRIVATE_KEY = "private key"
KNOWN = "known value"

PLACEHOLDER = re.compile(r"\[credential: [a-z][a-z ]* #[0-9a-f]{4}\]")

_MARK = re.compile(r"-----(BEGIN|END) (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
# Real line ends and those written out in JSON or in code.
_LINE_END = re.compile(r"\r?\n|(?:\\r)?\\n")
# What tools put before a line (`    12<tab>`, `   12  `, `path:12:`), and quotes and indentation in code.
_BEFORE = re.compile(r"""\s*(?:[^\s:]+:)?(?:\d+(?:[:\t|-]|\s+))?[\s>"'#*|+]*""")
_AFTER = " \t\"',;+)\\"
_KEY_LINE = re.compile(r"[A-Za-z0-9+/=]+")
_KEY_HEADER = re.compile(r"[A-Z][A-Za-z-]+: |$")
_FULL_LINE = 40
_WORD = re.compile(r"[A-Za-z]?[a-z]*")

_ASSIGNMENT = re.compile(r"\s*(?:export\s+)?([^\s=#;][^\s=]*)\s*=\s*(.*?)\s*$")
_MIN_KNOWN = 12
_MAX_FILE = 1_000_000
# Values that are no secrets: words, paths, addresses, references to something else.
_NOT_SECRET = re.compile(
    r"[a-z]+(?:[-_. ][a-z]+)*|[~./].*|[a-z][a-z0-9+.-]*://.*|.*[\s${}<>].*", re.DOTALL
)
# Examples in documentation and tests.
_EXAMPLE = re.compile(r"EXAMPLE|(.)\1{7}")
_EXAMPLE_PASSWORDS = frozenset(
    {"password", "passwd", "secret", "hidden", "changeme", "example", "postgres"}
)


def known_values(
    variables: Mapping[str, str], files: Iterable[str | Path], rules: CredentialRules
) -> set[str]:
    """The credentials in the environment and in `NAME=value` files, as far as they are
    distinctive enough to be looked for in other texts."""
    pairs = list(variables.items())
    for file in files:
        if not rules.is_keyed(str(file)):
            continue
        try:
            lines = read_credential_file(file, errors="replace", max_bytes=_MAX_FILE).splitlines()
        except OSError:
            continue
        pairs += [m.groups() for line in lines if (m := _ASSIGNMENT.match(line))]
    found = set()
    for name, value in pairs:
        if value[:1] in ("'", '"'):
            value = value[1:].partition(value[0])[0]
        else:
            value = re.split(r"\s#", value, maxsplit=1)[0].strip()
        distinctive = len(value) >= _MIN_KNOWN and not _NOT_SECRET.fullmatch(value)
        if distinctive and rules.is_variable(name.upper()):
            found.add(value)
    return found


class CredentialFilter:
    """Replaces credentials in texts. One serves a whole process: its sessions and its trace."""

    def __init__(self, rules: CredentialRules, known: Iterable[str] = ()) -> None:
        self._formats = [(name, re.compile(pattern)) for name, pattern in rules.formats]
        self._key = secrets.token_bytes(16)
        self._known: frozenset[str] = frozenset()
        self._known_pattern: re.Pattern[str] | None = None
        self._learning = Lock()
        # The same messages are sent with every request of a session.
        self._cached = lru_cache(maxsize=1024)(self._clean)
        self.learn(known)

    def learn(self, values: Iterable[str]) -> None:
        """Also look for these values from now on."""
        with self._learning:
            known = self._known | {value for value in values if value}
            if known == self._known:
                return
            longest_first = sorted(known, key=lambda value: (-len(value), value))
            self._known_pattern = re.compile("|".join(map(re.escape, longest_first)))
            self._known = known
            self._cached.cache_clear()

    def clean(self, text: str) -> str:
        return self._cached(text, self._known_pattern)[0]

    def kinds(self, text: str) -> tuple[str, ...]:
        """What kinds of credentials the text holds."""
        return self._cached(text, self._known_pattern)[1]

    def clean_tree(self, value: Any) -> Any:
        """`value`, made of dicts, lists and strings, without credentials."""
        if isinstance(value, str):
            return self.clean(value)
        if isinstance(value, dict):
            return {
                self.clean(k) if isinstance(k, str) else k: self._entry(k, v)
                for k, v in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [self.clean_tree(item) for item in value]
        return value

    def _entry(self, name: Any, value: Any) -> Any:
        """A value whose format is only known by the name before it, such as an AWS secret key."""
        if not isinstance(name, str) or not isinstance(value, str):
            return self.clean_tree(value)
        cleaned = self.clean(value)
        prefix = f"{name}="
        if cleaned != value or len(value) > 5000:
            return cleaned
        named = self._clean(prefix + value, self._known_pattern)[0]
        return named[len(prefix) :] if named.startswith(prefix) else cleaned

    def _placeholder(self, kind: str, value: str) -> str:
        digest = hashlib.blake2b(value.encode("utf-8", "replace"), key=self._key, digest_size=2)
        return f"[credential: {kind} #{digest.hexdigest()}]"

    def _clean(self, text: str, known: re.Pattern[str] | None) -> tuple[str, tuple[str, ...]]:
        kinds: dict[str, None] = {}

        def put(kind: str, value: str) -> str:
            kinds[kind] = None
            return self._placeholder(kind, value)

        text = self._without_private_keys(text, put)
        for kind, pattern in self._formats:

            def replaced(match: re.Match[str], kind: str = kind) -> str:
                group = 1 if match.re.groups else 0
                value = match[group]
                if _EXAMPLE.search(value) or value.lower() in _EXAMPLE_PASSWORDS:
                    return match[0]
                start, end = match.start(group) - match.start(), match.end(group) - match.start()
                return match[0][:start] + put(kind, value) + match[0][end:]

            text = pattern.sub(replaced, text)
        if known is not None:
            text = known.sub(lambda m: put(KNOWN, m[0]), text)
        return text, tuple(kinds)

    @staticmethod
    def _without_private_keys(text: str, put: Any) -> str:
        """Replace each block, also one whose beginning or end was cut off."""
        marks = list(_MARK.finditer(text))
        if not marks:
            return text
        out: list[str] = []
        done = 0
        for index, mark in enumerate(marks):
            if mark.start() < done:
                continue
            if mark[1] == "BEGIN":
                following = marks[index + 1] if index + 1 < len(marks) else None
                limit = following.start() if following else len(text)
                start, body = mark.start(), _key_lines(text[mark.end() : limit])
                end = mark.end() + body
                closed = following and following[1] == "END"
                if closed and not _rest(text[end : following.start()]):
                    end = following.end()
            else:
                body = _key_lines(text[done : mark.start()], backwards=True)
                start, end = mark.start() - body, mark.end()
            if not body:
                continue
            out += [text[done:start], put(PRIVATE_KEY, "".join(text[start:end].split()))]
            done = end
        return "".join([*out, text[done:]])


def _content(line: str) -> str:
    """A line without what a tool or a programming language put around it."""
    # The first match may take the start of the key for the name of a file only before a colon.
    match = _BEFORE.match(line)
    return line[match.end() if match else 0 :].rstrip(_AFTER)


def _rest(between: str) -> str:
    """What stands between the last line of a key and its end mark, apart from decoration."""
    return "".join(_content(line) for line in _LINE_END.split(between))


def _key_lines(text: str, *, backwards: bool = False) -> int:
    """How many characters at the start (or end) of `text` are the lines of a key."""
    spans, position = [], 0
    for match in _LINE_END.finditer(text):
        spans.append((position, match.end(), text[position : match.start()]))
        position = match.end()
    spans.append((position, len(text), text[position:]))
    if backwards:
        spans.reverse()
    taken = full = 0
    for start, end, line in spans:
        content = _content(line)
        is_key = bool(_KEY_LINE.fullmatch(content))
        if is_key and len(content) >= _FULL_LINE:
            full += 1
        elif is_key and (full or backwards):
            # The last line of a key is a short one. Backwards it comes first.
            if full:
                taken = taken if backwards or _WORD.fullmatch(content) else end
                break
        elif not _KEY_HEADER.match(content) or (full and content):
            break
        taken = len(text) - start if backwards else end
    return taken if full else 0
