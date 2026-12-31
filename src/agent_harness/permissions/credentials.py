"""Which commands show the content of a credential, and which mask it.

A *source* is a credential file, a credential variable, or the whole environment. A command
that prints or sends a source has an `Exposure`, unless it masks the values itself or a later
stage of its pipeline does (`cut -d= -f1`, `wc`, `grep -c`). The names and patterns are policy
data (`credentials` in `commands.yaml`). Only `find_credentials` looks at the file system; the
rest is a pure function of the words of a command, like the classifier that uses it.

This is a guard against careless commands. It does not see what a program does with a file.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import posixpath
import re
import stat
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from itertools import pairwise
from pathlib import Path
from typing import TYPE_CHECKING, Any

from agent_harness.permissions.registries import (
    HOME_FILES,
    PROJECT_FILES,
    SettingsError,
    has_secret,
    kind_of,
)

if TYPE_CHECKING:
    from agent_harness.permissions.classifier import Arg

logger = logging.getLogger(__name__)

# What a stage of a pipeline lets through: nothing of any content, or no values of NAME=value
# lines (a key file or a bare value passes, since it has no `=` to cut at).
MASKS_ALL = "all"
MASKS_VALUES = "values"

MAX_SCANNED_ENTRIES = 200_000

_GREPS = {"grep", "egrep", "fgrep", "rg"}
_COPIES = {"cp", "mv", "ln"}
_GIT_SUMMARY = {
    "--stat",
    "--shortstat",
    "--numstat",
    "--name-only",
    "--name-status",
    "--summary",
    "--quiet",
}
_GIT_PATCH = re.compile(r"-p$|-u$|--patch|-L|-U\d|--unified|-c$|--cc$")
_PLURAL_GLOB = re.compile(r"[*?\[]")


@dataclass(frozen=True)
class Exposure:
    """One credential source whose content a command shows."""

    what: str
    # True if the content is NAME=value lines, so that a mask on `=` hides the values.
    keyed: bool
    # What the model could do instead.
    hint: str
    path: str | None = None
    # The content goes further than standard output, so a later mask does not help.
    sent: bool = False
    # The command does not name the file: it reads a directory that contains it.
    included: bool = False
    # The command prints nothing of the file, but lets other users of the machine read it.
    opened: bool = False
    # It prints nothing either, but the copy is not known as a credential.
    unprotected: bool = False
    # The command dumps the whole environment (`env`, `printenv`, `set`, `export -p`, ...).
    environment: bool = False


@dataclass(frozen=True)
class CredentialSources:
    """The credential files that exist, as absolute paths."""

    paths: tuple[str, ...] = ()
    # Those that git ignores: ripgrep and the `grep` tool skip them.
    ignored: frozenset[str] = frozenset()


NO_CREDENTIALS = CredentialSources()


@dataclass(frozen=True)
class WorkspaceDiscovery:
    """Credential paths and registry config paths found in the same workspace walk."""

    credentials: CredentialSources
    registry_projects: tuple[str, ...]
    complete: bool


@dataclass(frozen=True)
class CredentialRules:
    files: tuple[str, ...] = ()
    # Files and directories in the home directory (`~/...`) that hold logins of other tools.
    logins: tuple[str, ...] = ()
    not_files: tuple[str, ...] = ()
    # Files that may hold a login next to settings (`permissions.registries`).
    settings: tuple[str, ...] = ()
    keyed: tuple[str, ...] = ()
    variables: tuple[str, ...] = ()
    # Name and pattern of what a credential looks like in a text (`permissions.secrets`).
    formats: tuple[tuple[str, str], ...] = ()
    skip_dirs: frozenset[str] = frozenset()
    no_content: frozenset[str] = frozenset()
    silent: frozenset[str] = frozenset()
    load_options: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> CredentialRules:
        extra = set(data) - set(cls.__dataclass_fields__)
        if extra:
            raise ValueError(f"credentials: unknown fields {sorted(extra)}")
        return cls(
            files=tuple(data.get("files") or ()),
            logins=tuple(data.get("logins") or ()),
            not_files=tuple(data.get("not_files") or ()),
            settings=tuple(data.get("settings") or ()),
            keyed=tuple(data.get("keyed") or ()),
            variables=tuple(data.get("variables") or ()),
            formats=tuple((data.get("formats") or {}).items()),
            skip_dirs=frozenset(data.get("skip_dirs") or ()),
            no_content=frozenset(data.get("no_content") or ()),
            silent=frozenset(data.get("silent") or ()),
            load_options=tuple(data.get("load_options") or ()),
        )

    def is_file(self, path: str) -> bool:
        """True if `path` (absolute, or as written) names a credential file."""
        return self._matches(path, self.files) and not self._matches(path, self.not_files)

    def is_settings(self, path: str) -> bool:
        return self._matches(path, self.settings)

    def is_keyed(self, path: str) -> bool:
        return self._matches(path, self.keyed)

    def is_variable(self, name: str) -> bool:
        return any(fnmatch.fnmatchcase(name, pattern) for pattern in self.variables)

    @staticmethod
    def _matches(path: str, patterns: tuple[str, ...]) -> bool:
        # File systems may ignore case, so the comparison does.
        path = path.lower()
        name = path.rsplit("/", 1)[-1]
        if not name:
            return False
        for pattern in patterns:
            pattern = pattern.lower()
            if "/" not in pattern:
                if fnmatch.fnmatchcase(name, pattern):
                    return True
            elif pattern.startswith("~/"):
                # Any home directory; `*` also matches what is further down.
                if fnmatch.fnmatchcase("/" + path, "*" + pattern[1:]):
                    return True
            elif fnmatch.fnmatchcase(path, pattern):
                return True
        return False


# --- finding the sources that exist --------------------------------------------------------


def read_credential_file(
    path: str | Path, *, errors: str = "strict", max_bytes: int | None = None
) -> str:
    """Read a regular file. Discovery must not block on a workspace special file."""
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NONBLOCK", 0))
    with os.fdopen(descriptor, encoding="utf-8", errors=errors) as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise OSError("expected a regular file")
        if max_bytes is None:
            return file.read()
        if info.st_size > max_bytes:
            raise OSError("credential file is too large to read")
        text = file.read(max_bytes + 1)
        if len(text) > max_bytes:
            raise OSError("credential file is too large to read")
        return text


def _holds_login(path: str) -> bool:
    """Whether a login is written out in a file of settings. One that cannot be read counts."""
    kind = kind_of(path)
    if kind is None:
        return False
    try:
        return has_secret(kind, read_credential_file(path))
    except FileNotFoundError:
        return False
    except (OSError, UnicodeDecodeError, SettingsError):
        return True


def named_credentials(paths: tuple[str, ...], rules: CredentialRules) -> CredentialSources:
    """Check only the supplied paths, including any settings that hold literal credentials."""
    logins = tuple(
        p
        for name in rules.logins
        for p in (os.path.expanduser(name), os.path.realpath(os.path.expanduser(name)))
    )
    return CredentialSources(
        tuple(
            path
            for path in dict.fromkeys(paths)
            if rules.is_file(path)
            or (rules.is_settings(path) and _holds_login(path))
            or any(path == root or path.startswith(root.rstrip(os.sep) + os.sep) for root in logins)
        )
    )


def find_credentials(
    workspace: str | Path, rules: CredentialRules, home: str | Path | None = None
) -> CredentialSources:
    """The credential files below `workspace`, and the usual ones in the home directory.

    Directories of installed packages are skipped: the certificates in them are not secrets.
    Files of settings are only among them while a login is written out in them.
    """
    return discover_workspace(workspace, rules, home).credentials


def discover_workspace(
    workspace: str | Path, rules: CredentialRules, home: str | Path | None = None
) -> WorkspaceDiscovery:
    """Discover current credential and registry config paths, including ignored files."""

    def counts(path: str) -> bool:
        return _holds_login(path) if rules.is_settings(path) else rules.is_file(path)

    root = os.path.realpath(workspace)
    found: list[str] = []
    projects = [os.path.join(root, name) for name in sorted(PROJECT_FILES, reverse=True)]
    complete = True

    def unreadable_directory(error: OSError) -> None:
        nonlocal complete
        complete = False

    scanned = 0
    for directory, names, files in os.walk(root, onerror=unreadable_directory):
        names[:] = sorted(n for n in names if n not in rules.skip_dirs)
        found += [p for name in files if counts(p := os.path.join(directory, name))]
        projects.extend(
            os.path.join(directory, name)
            for name in sorted(files, reverse=True)
            if name in PROJECT_FILES
        )
        scanned += len(names) + len(files)
        if scanned > MAX_SCANNED_ENTRIES:
            logger.warning(
                "%s has more than %d files; credential files further down are only recognized "
                "when a command names them",
                root,
                MAX_SCANNED_ENTRIES,
            )
            complete = False
            break
    ignored = _git_ignored(root, found)
    if home is not None:
        base = Path(home)
        candidates = [
            c for p in rules.files if p.startswith("~/") for c in _files_matching(base, p[2:])
        ]
        candidates += [
            path
            for names in HOME_FILES.values()
            for n in names
            if counts(str(path := base / n[2:]))
        ]
        for directory in (base, base / ".ssh"):
            try:
                candidates += [e for e in directory.iterdir() if counts(str(e))]
            except OSError:
                continue
        found += [os.path.realpath(c) for c in candidates if c.is_file()]
    absolute_candidates = [
        Path(p) for p in rules.files if p.startswith("/") and not _PLURAL_GLOB.search(p)
    ]
    found += [os.path.realpath(c) for c in absolute_candidates if c.is_file()]
    return WorkspaceDiscovery(
        CredentialSources(tuple(sorted(set(found))), ignored),
        tuple(dict.fromkeys(projects)),
        complete,
    )


def _files_matching(base: Path, pattern: str) -> list[Path]:
    """What a pattern of `files` names below `base`, with everything in directories it matches."""
    if not _PLURAL_GLOB.search(pattern):
        return [base / pattern]
    found: list[Path] = []
    try:
        for entry in base.glob(pattern):
            found += entry.rglob("*") if entry.is_dir() else [entry]
    except OSError as error:
        logger.warning("cannot look for %s in %s: %s", pattern, base, error)
    return found


def _git_ignored(root: str, paths: list[str]) -> frozenset[str]:
    if not paths:
        return frozenset()
    try:
        done = subprocess.run(
            ["git", "check-ignore", "--stdin", "-z"],
            cwd=root,
            input="\0".join(paths) + "\0",
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    return frozenset(p for p in done.stdout.split("\0") if p)


# --- searches ------------------------------------------------------------------------------


def glob_matches(pattern: str, path: str) -> bool:
    """Shell matching by path component: `*` does not match a leading dot; `**` any depth."""

    def match(pats: list[str], comps: list[str]) -> bool:
        if not pats:
            return not comps
        if pats[0] == "**":
            if match(pats[1:], comps):
                return True
            return bool(comps) and not comps[0].startswith(".") and match(pats, comps[1:])
        if not comps:
            return False
        if comps[0].startswith(".") and not pats[0].startswith("."):
            return False
        return fnmatch.fnmatchcase(comps[0], pats[0]) and match(pats[1:], comps[1:])

    return match(pattern.split("/"), path.split("/"))


def _below(base: str, path: str) -> str | None:
    """`path` relative to `base` if it is below it."""
    prefix = base.rstrip("/") + "/"
    return path[len(prefix) :] if path.startswith(prefix) else None


def ripgrep_reaches(
    relative: str,
    *,
    globs: list[str],
    ignored: bool,
    hidden: bool = False,
    no_ignore: bool = False,
) -> bool:
    """Would ripgrep, started above the file, read it? A glob that matches settles it."""
    components = relative.split("/")
    chosen: bool | None = None
    for glob in globs:
        exclude = glob.startswith("!")
        pattern = glob.lstrip("!").removeprefix("./").strip("/")
        if "/" in pattern:
            pattern = pattern.removeprefix("**/")
            hit = fnmatch.fnmatchcase(relative, pattern) or fnmatch.fnmatchcase(
                relative, "*/" + pattern
            )
        else:
            hit = fnmatch.fnmatchcase(components[-1], pattern) or (
                exclude and any(fnmatch.fnmatchcase(c, pattern) for c in components)
            )
        if hit:
            chosen = not exclude
    if chosen is not None:
        return chosen
    if any(not g.startswith("!") for g in globs):
        return False
    if not hidden and any(c.startswith(".") for c in components):
        return False
    return no_ignore or not ignored


# --- words of a command --------------------------------------------------------------------


def _shown(arg: Arg) -> str:
    return arg.value if arg.value is not None else arg.text


def _braces(text: str) -> list[str]:
    match = re.search(r"\{([^{}]*,[^{}]*)\}", text)
    if not match:
        return [text]
    head, tail = text[: match.start()], text[match.end() :]
    return [out for piece in match.group(1).split(",") for out in _braces(head + piece + tail)]


def expand_braces(args: list[Arg]) -> list[Arg]:
    """`--include=*.{ts,tsx}` and `cat {.env,x}`: one word per alternative."""
    out: list[Arg] = []
    for arg in args:
        if arg.value is None and "{" in arg.text and not re.search(r"[$`'\"\\]", arg.text):
            for text in _braces(arg.text):
                out.append(
                    replace(arg, text=text, value=text, glob=bool(_PLURAL_GLOB.search(text)))
                )
        else:
            out.append(arg)
    return out


@dataclass
class _Options:
    """The words of a grep-like command, with option values taken off."""

    short: list[str] = field(default_factory=list)
    long: dict[str, list[str]] = field(default_factory=dict)
    values: dict[str, list[str]] = field(default_factory=dict)
    positionals: list[Arg] = field(default_factory=list)

    def has(self, short: str = "", *long: str) -> bool:
        return any(c in self.short for c in short) or any(name in self.long for name in long)


_VALUE_LETTERS = {"grep": "efmABCdD", "rg": "efmABCgtTjMrdE", "git grep": "efmABCO"}
# grep takes a long option by its first letters, ripgrep does not.
_GREP_WORDS = (
    ["--recursive", "--dereference-recursive", "--regexp", "--file", "--include", "--exclude"]
    + ["--exclude-dir", "--exclude-from", "--count", "--quiet", "--silent", "--only-matching"]
    + ["--files-with-matches", "--files-without-match", "--max-count", "--context", "--color"]
    + ["--after-context", "--before-context", "--directories", "--devices", "--line-number"]
    + ["--ignore-case", "--invert-match", "--word-regexp", "--line-regexp", "--with-filename"]
    + ["--no-filename", "--no-messages", "--no-ignore-case", "--fixed-strings", "--colour"]
    + ["--extended-regexp", "--basic-regexp", "--perl-regexp", "--null", "--null-data"]
    + ["--binary-files", "--byte-offset", "--initial-tab", "--label", "--line-buffered", "--text"]
)
_VALUE_WORDS = {
    "--include",
    "--exclude",
    "--exclude-dir",
    "--regexp",
    "--file",
    "--max-count",
    "--context",
    "--after-context",
    "--before-context",
    "--glob",
    "--iglob",
    "--type",
    "--type-not",
    "--max-depth",
    "--replace",
    "--threads",
    "--max-columns",
    "--sort",
    "--sortr",
    "--encoding",
}


def _parse_grep(kind: str, args: list[Arg]) -> _Options:
    out = _Options()
    letters = _VALUE_LETTERS[kind]
    rest = list(args)
    while rest:
        arg = rest.pop(0)
        text = _shown(arg)
        if text == "--":
            out.positionals += rest
            break
        if text.startswith("--"):
            name, sep, value = text.partition("=")
            if kind == "grep" and name not in _GREP_WORDS:
                meant = [w for w in _GREP_WORDS if w.startswith(name)]
                name = meant[0] if len(meant) == 1 else name
            if not sep and name in _VALUE_WORDS and rest:
                value = _shown(rest.pop(0))
            out.long.setdefault(name, []).append(value)
        elif text.startswith("-") and text != "-":
            for i, letter in enumerate(text[1:], 2):
                out.short.append(letter)
                if letter in letters:
                    value = text[i:] or (_shown(rest.pop(0)) if rest else "")
                    out.values.setdefault(letter, []).append(value)
                    break
        else:
            out.positionals.append(arg)
    return out


def _grep_kind(name: str) -> str:
    return "rg" if name == "rg" else "grep"


def _git_words(args: list[Arg]) -> tuple[str, list[Arg]]:
    """The subcommand of git and the words after it."""
    rest = list(args)
    while rest and _shown(rest[0]).startswith("-"):
        rest.pop(0)
    return (_shown(rest[0]), rest[1:]) if rest else ("", [])


# --- masks ---------------------------------------------------------------------------------


def mask_of(name: str, args: list[Arg]) -> str | None:
    """What of its input the command hides: everything, the values after `=`, or nothing."""
    if name == "wc":
        return None if any(_shown(a).startswith("--f") for a in args) else MASKS_ALL
    if name in _GREPS:
        return _grep_mask(_parse_grep(_grep_kind(name), args), rg=name == "rg")
    if name == "git":
        sub, rest = _git_words(args)
        if sub == "grep":
            return _grep_mask(_parse_grep("git grep", rest), rg=False)
        words = [_shown(a) for a in rest]
        summary = any(w.split("=", 1)[0] in _GIT_SUMMARY for w in words)
        return MASKS_ALL if summary and not any(_GIT_PATCH.match(w) for w in words) else None
    words = [a.value for a in args]
    if any(w is None for w in words):
        return None
    if name == "cut":
        joined = " ".join(words)
        # Any other option (`--complement`, a second `-f`) could change what is printed.
        options = [w for w in words if w.startswith("-") and w != "-"]
        if len(options) != 2:
            return None
        by_equals = re.match(r"(?:-d ?=|--delimiter[= ]=)(?: |$)", joined)
        if by_equals and re.match(r"(?:-f ?1|--fields[= ]1)(?: |$)", joined[by_equals.end() :]):
            return MASKS_VALUES
        first = re.match(r"(?:-f ?1|--fields[= ]1) (?:-d ?=|--delimiter[= ]=)(?: |$)", joined)
        return MASKS_VALUES if first else None
    if name == "awk":
        return MASKS_VALUES if _awk_masks(words) else None
    if name == "sed":
        return MASKS_VALUES if _sed_masks(words) else None
    return None


def _grep_mask(options: _Options, *, rg: bool) -> str | None:
    counts = options.has(
        "cql" if rg else "cqlL",
        "--count",
        "--count-matches",
        "--quiet",
        "--silent",
        "--files-with-matches",
        "--files-without-match",
        "--name-only",
        "--files",
    )
    if counts:
        return MASKS_ALL
    patterns = options.values.get("e", []) + options.long.get("--regexp", [])
    if not patterns and options.positionals:
        patterns = [_shown(options.positionals[0])]
    # `grep -o '^[^=]*'`: the match starts at the line's start and cannot pass the `=`.
    name_only = r"\^\[(?:\^=|[A-Za-z0-9_-]+)\][*+]=?"
    if (
        options.has("o", "--only-matching")
        and not options.has("f", "--file")
        and patterns
        and all(re.fullmatch(name_only, p) for p in patterns)
    ):
        return MASKS_VALUES
    return None


def _awk_masks(words: list[str]) -> bool:
    if words[:1] == ["-F="]:
        program = words[1:2]
    elif words[:2] == ["-F", "="]:
        program = words[2:3]
    else:
        return False
    condition = r"(?:!?\s*/(?:[^/\\]|\\.)*/|NF)?"
    return bool(program) and bool(
        re.fullmatch(
            rf"\s*{condition}\s*\{{\s*print\s*\(?\s*\$1\s*(?:\"[^\"]*\"\s*)?\)?\s*;?\s*\}}\s*",
            program[0],
        )
    )


# A substitution whose pattern takes the whole rest of the line from the `=` on, with a
# replacement that can only bring back what stood before it.
_MASK_PATTERNS = {
    False: re.compile(r"(?:\^?\[\^=\]\*)?=\.\*\$?|(?:\^?\[\^=\]\*)?=\.\.\*\$?"),
    True: re.compile(r"(?:\^?\[\^=\][*+])?=\.[*+]\$?"),
}
_MASK_GROUPS = {
    False: re.compile(r"\^?\\\((?:\[\^=\]\*=?|=)\\\)=?\.\*\$?"),
    True: re.compile(r"\^?\((?:\[\^=\][*+]=?|=)\)=?\.[*+]\$?"),
}


def _sed_masks(words: list[str]) -> bool:
    scripts: list[str] = []
    rest = list(words)
    quiet = extended = False
    files = []
    while rest:
        word = rest.pop(0)
        if word in ("-e", "--expression"):
            scripts += rest[:1]
            rest = rest[1:]
        elif word.startswith("--expression="):
            scripts.append(word.split("=", 1)[1])
        elif word in ("--quiet", "--silent"):
            quiet = True
        elif word == "--regexp-extended":
            extended = True
        elif re.fullmatch(r"-[nEru]+", word):
            quiet = quiet or "n" in word
            extended = extended or "E" in word or "r" in word
        elif word.startswith("-") and word != "-":
            return False
        else:
            files.append(word)
    if not scripts:
        scripts = files[:1]
    for command in (c.strip() for s in scripts for c in re.split(r";|\n", s)):
        if not command:
            continue
        address, substitution = re.match(
            r"((?:/(?:[^/\\]|\\.)*/|\d+|\$)?\s*)(.*)", command, re.DOTALL
        ).groups()
        if substitution[:1] not in ("p", "d", "q", "D", "=", "s"):
            return False
        masks, flags = _masking_substitution(substitution, extended)
        if flags is None:
            return False
        if masks and not address:
            return True  # every line is masked from here on
        prints = substitution[:1] in ("p", "q", "P") or "p" in flags
        if prints and not masks:
            return False
    # With -n only what was printed counts, and nothing unmasked was.
    return quiet and bool(scripts)


def _masking_substitution(command: str, extended: bool) -> tuple[bool, str | None]:
    match = re.fullmatch(r"s([/|#,:@])((?:(?!\1).)*)\1((?:(?!\1).)*)\1([gpI0-9]*)", command)
    if not match:
        # Not a substitution, or one with a flag that writes or runs something.
        return False, None if command.startswith("s") else ""
    _, pattern, replacement, flags = match.groups()
    if re.search(r"\d", flags):
        return False, flags
    plain = "&" not in replacement and not re.search(r"\\\d", replacement)
    if _MASK_PATTERNS[extended].fullmatch(pattern) and plain:
        return True, flags
    only_first = "&" not in replacement and not re.search(r"\\[02-9]", replacement)
    return bool(_MASK_GROUPS[extended].fullmatch(pattern)) and only_first, flags


# --- modes of files ------------------------------------------------------------------------


# What a symbolic mode gives: `go+r`, `a=rX`, `u=rw,go=`, `g=u`.
_CLAUSE = re.compile(r"([ugoa]*)((?:[-+=][rwxXstugo]*)+)")


def lets_others_read(mode: str | None) -> bool:
    """Whether `chmod` with this mode may let anyone but the owner read a file. A mode that the
    line does not show may."""
    if mode is None:
        return True
    if re.fullmatch(r"[-+=]?[0-7]+", mode):
        return not mode.startswith("-") and bool(int(mode.lstrip("+="), 8) & 0o044)
    for clause in mode.split(","):
        match = _CLAUSE.fullmatch(clause)
        if not match:
            return True
        who, actions = match.groups()
        if who and not set(who) & set("goa"):
            continue
        for operator, gives in re.findall(r"([-+=])([rwxXstugo]*)", actions):
            if operator != "-" and set(gives) & set("rugo"):
                return True
    return False


# --- exposures -----------------------------------------------------------------------------


def variable_exposure(name: str) -> Exposure:
    hint = f"To check that it is set use `${{{name}:+set}}`."
    return Exposure(f"${name}", False, hint)


def environment_exposure() -> Exposure:
    return Exposure(
        "the whole environment",
        True,
        "To see which variables are set without their values use `env | cut -d= -f1` or "
        "`env | sed 's/=.*/=<redacted>/'`.",
        environment=True,
    )


def _grep_hint(exclude: str, *, keyed: bool) -> str:
    if keyed:
        return (
            f"Leave it out with `{exclude}`. To filter out secret values, pipe through "
            "`cut -d= -f1` or `sed 's/=.*/=<redacted>/'`, or pass `-l` for file names only."
        )
    return f"Leave it out with `{exclude}`, or pass `-l` for file names only."


@dataclass(frozen=True)
class ExposureRules:
    """The credential rules for one workspace."""

    rules: CredentialRules
    sources: CredentialSources
    home: str | None = None

    def file(self, path: str, shown: str | None = None) -> Exposure:
        name = shown or path
        keyed = self.rules.is_keyed(path)
        if keyed:
            hint = (
                f"To see which keys are set use `cut -d= -f1 {name}` or "
                f"`sed 's/=.*/=<redacted>/' {name}`."
            )
        else:
            hint = f"To check the file without its content use `ls -l {name}`."
        return Exposure(name, keyed, hint, path if path.startswith("/") else None)

    def found(self, path: str, base: str, hint: str) -> Exposure:
        relative = _below(base, path) or path
        return Exposure(relative, self.rules.is_keyed(path), hint, path, included=True)

    def named(self, arg: Arg, resolve: Callable[[Arg], list[str] | None]) -> list[Exposure]:
        """Credential files that a word names: `.env`, `@.env`, `file=@.env`, `HEAD:.env`,
        `"$DIR"/.env`, or a glob that matches one."""
        if arg.glob:
            patterns = resolve(arg) or []
            hits = [p for p in self.sources.paths if any(glob_matches(g, p) for g in patterns)]
            return [self.file(p, posixpath.basename(p)) for p in hits] or self._glob_name(arg)
        text = arg.value
        if text is None:
            text = re.sub(r"\$HOME\b|\$\{HOME\}", self.home or "~", arg.text)
            text = re.sub(r"[\"']", "", text)
            if "$" in text.rsplit("/", 1)[-1] or "`" in text or "(" in text:
                return []
        text = text.removeprefix("file://")
        if "://" in text:
            return []
        candidates = [] if arg.is_option else [text]
        candidates += [text[i + 1 :] for i, c in enumerate(text) if c in "=@:"]
        for candidate in filter(None, candidates):
            if candidate.endswith("/"):
                continue  # a directory: `credentials/`
            # A path pattern (`/proc/*/environ`) needs the directory too.
            full = resolve(replace(arg, value=candidate, text=candidate)) or [candidate]
            if any(self.rules.is_file(p) or p in self.sources.paths for p in (candidate, *full)):
                return [self.file(full[0], candidate)]
        return []

    def _glob_name(self, arg: Arg) -> list[Exposure]:
        """A glob for files the caller did not list, outside the workspace: `~/.ssh/id_*`."""
        value = arg.value or ""
        name = value.rsplit("/", 1)[-1]
        if not (value.startswith("/") and name.strip("*?")):
            return []
        samples = [p.replace("*", "") for p in self.rules.files if "/" not in p]
        if any(glob_matches(name, s) for s in samples if s):
            return [self.file(value)]
        return []

    def below(
        self, bases: list[str], hint: Callable[[str], str], reach: Callable[[str, str], bool]
    ) -> list[Exposure]:
        """Sources that a recursive read of `bases` would open. `reach` gets the path relative
        to the base and the absolute one."""
        out = []
        for path in self.sources.paths:
            for base in bases:
                start = self._start(base, path)
                if start is None:
                    continue
                relative = _below(start, path)
                if relative is not None and reach(relative, path):
                    out.append(self.found(path, start, hint(posixpath.basename(path))))
                    break
        return out

    @staticmethod
    def _start(base: str, path: str) -> str | None:
        if not _PLURAL_GLOB.search(base):
            return base
        # A glob: the directory above the file that it matches.
        parent = posixpath.dirname(path)
        while parent not in ("/", ""):
            if glob_matches(base, parent):
                return parent
            parent = posixpath.dirname(parent)
        return None

    def of_command(
        self,
        name: str,
        args: list[Arg],
        *,
        resolve: Callable[[Arg], list[str] | None],
        outside: Callable[[Arg], bool],
        unprotected: Callable[[Arg], bool] = lambda _: False,
        piped: bool,
        fed: tuple[str, ...] = (),
    ) -> list[Exposure]:
        """What the command shows, before any mask. `resolve` gives the absolute paths of a
        word, `outside` says if it is a target that leaves the workspace, `unprotected` if a
        credential written there is no longer known as one, `piped` that the
        command reads a pipe, and `fed` are files whose names it gets from elsewhere (xargs)."""
        rules = self.rules
        if name == "chmod":
            return self._chmod(expand_braces(args), resolve, fed)
        if name in rules.silent:
            return []
        args = expand_braces(args)
        out = [variable_exposure(v) for arg in args for v in arg.secrets]
        words = [_shown(a) for a in args]
        if name == "printenv":
            names = [w for w in words if not w.startswith("-")]
            out += [variable_exposure(n) for n in names if rules.is_variable(n)]
            return out if names else [environment_exposure()]
        if name == "set" and not args:
            return [environment_exposure()]
        if (name == "awk" and any("ENVIRON" in w for w in words)) or (
            name == "jq" and any(re.search(r"(?<![.\w\"])env\b|\$ENV", w) for w in words)
        ):
            out.append(environment_exposure())

        label = name
        if name == "git":
            sub, args = _git_words(args)
            label = f"git {sub}"
            if sub == "log" and not any(_GIT_PATCH.match(_shown(a)) for a in args):
                return out
        if name in rules.no_content or label in rules.no_content:
            return out
        out += [self.file(path, posixpath.basename(path)) for path in fed]
        if name in _GREPS or label == "git grep":
            kind = label if name == "git" else _grep_kind(name)
            return out + self._grep(kind, args, resolve, piped)
        if name in _COPIES:
            targets = [a for a in args if not a.is_option]
            if len(targets) < 2:
                return out
            if not outside(targets[-1]):
                if not unprotected(targets[-1]):
                    return out  # a copy that is protected like the file itself
                found = [e for a in targets[:-1] for e in self.named(a, resolve)]
                hint = "Keep its name in the copy (`{}`), outside of build directories."
                return out + [
                    replace(e, hint=hint.format(f"{e.what}.bak"), unprotected=True) for e in found
                ]
            args = targets[:-1]
        elif name == "sed":
            if any(re.match(r"-[nEru]*i|--in-place", w) for w in words):
                return out
        elif name in ("awk", "jq"):
            program = next((a for a in args if not a.is_option), None)
            args = [a for a in args if a is not program]
        skip = False
        for arg in args:
            word = _shown(arg)
            if skip or any(word.startswith(o + "=") for o in rules.load_options):
                skip = False  # loaded into a program's environment, like `source`
                continue
            if word in rules.load_options:
                skip = True
                continue
            out += self.named(arg, resolve)
        if name == "diff" and any(re.match(r"-[a-zA-Z]*r|--rec", w) for w in words):
            bases = [p for a in args if not a.is_option for p in resolve(a) or ()]
            out += self.below(
                bases, lambda n: f"Leave it out with `--exclude={n}`.", _not_in(words)
            )
        return out

    def _chmod(
        self,
        args: list[Arg],
        resolve: Callable[[Arg], list[str] | None],
        fed: tuple[str, ...],
    ) -> list[Exposure]:
        """The credential files that a change of mode opens to other users."""
        mode: str | None = None
        given = recursive = False
        files: list[Arg] = []
        ended = False
        for arg in args:
            word = _shown(arg)
            if not ended and word == "--":
                ended = True
            elif not ended and word.startswith("--"):
                # GNU takes a long option by its first letters.
                recursive = recursive or "--recursive".startswith(word)
                if word.startswith("--ref"):
                    given = True  # the mode of another file, which the line does not show
            elif not ended and re.fullmatch(r"-[RcfvhHLP]+", word):
                recursive = recursive or "R" in word
            elif not given:
                mode, given = arg.value, True
            else:
                files.append(arg)
        if not given or not lets_others_read(mode):
            return []
        out = [self.file(path, posixpath.basename(path)) for path in fed]
        out += [e for a in files for e in self.named(a, resolve)]
        if recursive:
            bases = [p for a in files for p in resolve(a) or ()]
            out += self.below(bases, lambda n: "", lambda relative, path: True)
        hint = "To keep it to its owner use `chmod 600 {}`."
        return [
            replace(e, hint=hint.format(e.what), sent=True, included=False, opened=True)
            for e in out
        ]

    def _grep(
        self,
        kind: str,
        args: list[Arg],
        resolve: Callable[[Arg], list[str] | None],
        piped: bool,
    ) -> list[Exposure]:
        options = _parse_grep(kind, args)
        files = options.positionals
        if not options.has("ef", "--regexp", "--file", "--files"):
            files = files[1:]
        globs = options.values.get("g", []) + options.long.get("--glob", [])
        if kind == "git grep":
            # `:!X` is a path to leave out, not one to read.
            excluded = {a: m for a in files if (m := re.match(r":(?:[!^]|\(exclude\))", _shown(a)))}
            globs += ["!" + _shown(a)[m.end() :] for a, m in excluded.items()]
            files = [a for a in files if a not in excluded]
        out = [e for a in files for e in self.named(a, resolve)]
        recursive = kind != "grep" or options.has("rR", "--recursive", "--dereference-recursive")
        if not recursive or (piped and not files and kind == "rg"):
            return out
        if files:
            bases = [p for a in files for p in resolve(a) or ()]
        else:
            here = [replace(a, text=".", value=".", glob=False) for a in args[:1]]
            bases = [p for a in here for p in resolve(a) or ()]

        if kind == "grep":
            includes = options.long.get("--include", [])
            excludes = options.long.get("--exclude", [])
            exclude_dirs = [d.strip("./") or d for d in options.long.get("--exclude-dir", [])]

            def reach(relative: str, path: str) -> bool:
                *directories, name = relative.split("/")
                if includes and not any(fnmatch.fnmatchcase(name, i) for i in includes):
                    return False
                if any(fnmatch.fnmatchcase(name, e) for e in excludes):
                    return False
                return not any(fnmatch.fnmatchcase(d, e) for d in directories for e in exclude_dirs)

            return out + [
                replace(
                    e,
                    hint=_grep_hint(f"--exclude={posixpath.basename(e.what)}", keyed=e.keyed),
                )
                for e in self.below(bases, lambda _: "", reach)
            ]

        types = options.values.get("t", []) + options.long.get("--type", [])
        unrestricted = options.short.count("u") + len(options.long.get("--unrestricted", []))
        git = kind == "git grep"

        def reach_rg(relative: str, path: str) -> bool:
            # Of ripgrep's file types only the shell one lists a credential file (`.env`).
            if types and not {"sh", "all"} & set(types):
                return False
            return ripgrep_reaches(
                relative,
                globs=globs,
                ignored=path in self.sources.ignored,
                hidden=git or options.has(".", "--hidden") or unrestricted >= 2,
                no_ignore=not git
                and (options.has("", "--no-ignore", "--no-ignore-vcs") or unrestricted >= 1),
            )

        return out + [
            replace(
                e,
                hint=_grep_hint(
                    f"-- ':!{posixpath.basename(e.what)}'"
                    if git
                    else f"-g '!{posixpath.basename(e.what)}'",
                    keyed=e.keyed,
                ),
            )
            for e in self.below(bases, lambda _: "", reach_rg)
        ]

    def find_reaches(self, starts: list[tuple[str, str]], tests: list[Arg]) -> tuple[str, ...]:
        """Sources that `find` would list. `starts` are pairs of the word and its path."""
        words = [_shown(a) for a in tests]
        negated_group = any(a in ("!", "-not") and b == "(" for a, b in pairwise(words))
        groups: list[list[tuple[str, str, bool]]] = [[]]
        negate = False
        i = 0
        while i < len(words):
            word = words[i]
            i += 1
            if word in ("!", "-not"):
                negate = True
                continue
            if word in ("-o", "-or"):
                groups.append([])
            elif word in ("-name", "-iname", "-path", "-ipath", "-wholename", "-type"):
                groups[-1].append((word, words[i] if i < len(words) else "", negate))
                i += 1
            elif word == "-prune":
                groups[-1].append((word, "", False))
            elif word in ("-exec", "-execdir", "-ok", "-okdir"):
                while i < len(words) and words[i] not in (";", "+"):
                    i += 1
            negate = False

        def holds(test: str, value: str, name: str, shown: str) -> bool:
            if test == "-type":
                return "f" in value
            if test in ("-name", "-iname"):
                return fnmatch.fnmatch(name.lower(), value.lower())
            return fnmatch.fnmatch(shown.lower(), value.lower())

        out = []
        for path in self.sources.paths:
            name = posixpath.basename(path)
            for word, start in starts:
                relative = _below(start, path) if path != start else ""
                if relative is None:
                    continue
                shown = f"{word.rstrip('/')}/{relative}" if relative else word
                if negated_group:
                    out.append(path)
                    break
                listed = pruned = False
                for group in groups:
                    if any(test == "-prune" for test, _, _ in group):
                        above = shown.split("/")
                        pruned = pruned or any(
                            holds(t, v, above[k], "/".join(above[: k + 1]))
                            for t, v, no in group
                            if t not in ("-prune", "-type") and not no
                            for k in range(len(above))
                        )
                    elif all(holds(t, v, name, shown) != no for t, v, no in group):
                        listed = True
                if listed and not pruned:
                    out.append(path)
                    break
        return tuple(out)


def _not_in(words: list[str]) -> Callable[[str, str], bool]:
    excluded = [w.split("=", 1)[1] for w in words if w.startswith("--exclude=")]

    def reach(relative: str, path: str) -> bool:
        name = posixpath.basename(path)
        return not any(fnmatch.fnmatchcase(name, e) for e in excluded)

    return reach
