"""Toolchain discovery, PATH filtering, read-allowlist computation, and escalation.

Supports narrow local sandboxes (macOS Seatbelt and Linux Bubblewrap) by computing an explicit
set of read-only toolchain roots from standard OS/package locations, safe user-home toolchain
directories, shell startup files (read statically, never executed), inherited PATH entries,
declared `scope.filesystem.read_roots`, and resolved executable symlinks—while excluding
installed GUI applications (`/Applications`, `*.app`), other users' home directories, generic
top-level/temp directories, and login/credential paths.

Design: proposals/local_sandbox_allowlist_concept.md.
"""

from __future__ import annotations

import os
import re
import shlex
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

_RC_FILES: tuple[str, ...] = (
    ".zshrc",
    ".zprofile",
    ".zshenv",
    ".bashrc",
    ".bash_profile",
    ".profile",
)

_DARWIN_STANDARD_ROOTS: tuple[str, ...] = (
    "/opt/homebrew",
    "/usr/local",
    "/Library/Developer/CommandLineTools",
    "/Library/Java/JavaVirtualMachines",
    "/Library/Frameworks",
    "/opt/local",
)

_LINUX_STANDARD_ROOTS: tuple[str, ...] = (
    "/opt",
    "/usr/local",
    "/home/linuxbrew/.linuxbrew",
)

# Narrow user-home CLI toolchain paths. Note: `.cargo` and `.gradle` deliberately allow only
# specific subdirectories/config files so `.cargo/credentials*`, `.gradle/gradle.properties`,
# and `.gradle/init.d` are never exposed.
_HOME_TOOLCHAIN_SUBDIRS: tuple[str, ...] = (
    ".cargo/bin",
    ".cargo/registry",
    ".cargo/git",
    ".cargo/config.toml",
    ".cargo/config",
    ".rustup",
    ".local/bin",
    ".local/share/uv",
    ".local/share/mise",
    ".local/share/fnm",
    ".local/share/pnpm",
    ".local/share/volta",
    ".local/share/pypoetry",
    ".nvm",
    ".fnm",
    ".volta",
    ".pyenv",
    ".sdkman",
    ".asdf",
    ".mise",
    "go",
    ".bun",
    ".rbenv",
    ".jenv",
    ".nodenv",
    ".uv",
    ".rye",
    ".nix-profile",
    ".gradle/wrapper/dists",
    ".gradle/jdks",
    ".gradle/caches/modules-2",
    ".cache/huggingface/hub",
    ".cache/node/corepack",
)

# Home container directories whose immediate `/bin` or `/shims` children must NOT be promoted to
# their parent, because sibling files may hold credentials or unrelated user state.
_NON_PROMOTABLE_HOME_SUBDIRS: tuple[str, ...] = (
    ".cargo",
    ".gradle",
    ".docker",
    ".local",
    ".local/share",
    ".config",
    ".cache",
)

_EXCLUDED_EXACT: frozenset[str] = frozenset(
    {
        "/",
        "/Users",
        "/home",
        "/tmp",
        "/private/tmp",
        "/var/tmp",
        "/private/var/tmp",
    }
)

_NON_PROMOTABLE_SYSTEM_DIRS: frozenset[str] = frozenset(
    {
        "/",
        "/usr",
        "/opt",
        "/Users",
        "/home",
        "/Library",
        "/private",
        "/var",
        "/tmp",
        "/private/tmp",
        "/var/tmp",
        "/private/var/tmp",
        "/System",
    }
)

_OS_BASE_DIRS: tuple[str, ...] = (
    "/bin",
    "/sbin",
    "/lib",
    "/lib64",
    "/System",
)

_SYMLINK_SCAN_STANDARD_DIRS: tuple[str, ...] = (
    "/opt/homebrew/bin",
    "/usr/local/bin",
)

_MAX_SYMLINK_SCAN = 500
_MAX_SYMLINK_HOPS = 20

_HOME_VAR_RE = re.compile(r"\$\{HOME\}|\$HOME(?![A-Za-z0-9_])")
_PATH_ASSIGN_RE = re.compile(r"(?:^|[;&|]\s*|\bthen\s+|\bdo\s+|\belse\s+)(?:export\s+)?PATH\+?=")
_ZSH_PATH_ARRAY_RE = re.compile(
    r"(?m)(?:^[ \t]*|[;&|]\s*|\bthen\s+|\bdo\s+|\belse\s+)"
    r"(?:(?:export|typeset(?:\s+-\w+)*)\s+)?path\+?=\("
)

_DENIAL_RE = re.compile(
    r"(?i)(?:operation not permitted|permission denied|no such file or directory|cannot access|:\s*not found\b)"
)
_DENIAL_PATH_RE = re.compile(
    r"(?im)(?:^|:\s+)['\"]?((?:/|~/)[^:\n'\"]+?)['\"]?:\s*"
    r"(?:operation not permitted|permission denied|no such file or directory|cannot access)"
)
_JAVA_RUNTIME_RE = re.compile(
    r"(?i)"
    r"(?:unable to locate a java runtime"
    r"|no java runtime present"
    r"|java_home is not set"
    r"|is not defined correctly[^\n]*java_home"
    r"|java_home[^\n]*is not defined correctly"
    r"|java_home is set to an invalid directory)"
)
_DYLD_LIB_RE = re.compile(r"(?:dyld[^\n]*?)?Library not loaded:\s*([^\s'\"`]+)")
_SO_LIB_RE = re.compile(
    r"error while loading shared libraries:\s*([^:\s]+)"
    r"|([^\s:'\"`]+):\s*cannot open shared object file"
)
_MISSING_TOOL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?m)(?:^|\s)(?:/\S*/)?zsh:\s*(?:\d+:\s*)?command not found:\s*([^\s'\"`]+)"),
    re.compile(
        r"(?m)(?:^|\s)(?:/\S*/)?(?:ba|da|a|k|z)?sh:\s*(?:line\s+\d+:\s*|\d+:\s*)?"
        r"['\"]?([^:\s'\"]+)['\"]?:\s*(?:command\s+)?not found"
    ),
    re.compile(r"(?m)^\s*['\"]?([^:\s'\"]+)['\"]?:\s*command not found\b"),
    re.compile(
        r"(?m)(?:^|\s)(?:/\S*/)?env:\s*['\"]?([^:\s'\"]+)['\"]?:\s*No such file or directory"
    ),
)
_SHELL_NO_SUCH_FILE_RE = re.compile(
    r"(?m)(?:^|\s)(?:/\S*/)?(?:ba|da|a|k|z)?sh:\s*(?:line\s+\d+:\s*|\d+:\s*)?"
    r"['\"]?([^:\s'\"]+)['\"]?:\s*No such file or directory"
)
_QUOTED_PATH_RE = re.compile(r"""(?:"([^"\n]+)"|'([^'\n]+)')""")
_UNQUOTED_PATH_RE = re.compile(r"(?:(?<=^)|(?<=[\s:=({,;]))((?:/|~/)(?:\\.|[^\s:'\"<>|;&()]+)+)")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$")


@dataclass(frozen=True)
class ToolchainInventory:
    """Discovered toolchain roots and filtered PATH entries for a local sandbox."""

    allowed_path: tuple[str, ...]
    dropped_path: tuple[str, ...]
    read_roots: tuple[str, ...]
    explicit_roots: tuple[str, ...]
    rc_path_entries: tuple[str, ...]

    @property
    def filtered_path_str(self) -> str:
        return os.pathsep.join(self.allowed_path)

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed_read_roots": list(self.read_roots),
            "allowed_path": list(self.allowed_path),
            "dropped_path": list(self.dropped_path),
            "rc_path_entries": list(self.rc_path_entries),
        }


@dataclass(frozen=True)
class MissingToolEscalation:
    """Structured escalation when a tool, runtime, library, or host path is unavailable."""

    kind: Literal["missing_tool", "missing_runtime", "missing_library", "excluded_root"]
    target: str
    detail: str
    message: str


# --- path helpers ---------------------------------------------------------------------------


def _expand_home(raw: str, home: Path) -> str:
    home_str = str(home).rstrip("/")
    if raw == "~":
        return home_str or "/"
    if raw.startswith("~/"):
        return f"{home_str}/{raw[2:]}"
    return raw


def _is_within(path: str, root: str) -> bool:
    root_clean = root.rstrip("/")
    if not root_clean:
        return path.startswith("/")
    return path == root_clean or path.startswith(root_clean + "/")


def _is_os_base_dir(path: str) -> bool:
    norm = os.path.normpath(path)
    if _is_within(norm, "/usr"):
        return not _is_within(norm, "/usr/local")
    return any(_is_within(norm, base) for base in _OS_BASE_DIRS)


def _has_app_bundle_component(path: str) -> bool:
    return any(part.lower().endswith(".app") for part in Path(path).parts)


def _is_other_user_home(path: str, home_variants: tuple[str, ...]) -> bool:
    parts = Path(path).parts
    if len(parts) < 3 or parts[0] != "/":
        return False
    top, user = parts[1], parts[2]
    if top.lower() == "users":
        if user.lower() == "shared":
            return True
        return not any(_is_within(path, hv) for hv in home_variants)
    if top == "home":
        if user == "linuxbrew":
            return False
        return not any(_is_within(path, hv) for hv in home_variants)
    return False


def _normalize_explicit_roots(roots: tuple[str, ...], home: Path) -> tuple[str, ...]:
    out: list[str] = []
    for root in roots:
        if not root:
            continue
        expanded = _expand_home(root, home)
        out.append(os.path.normpath(expanded))
        out.append(os.path.realpath(expanded))
    return tuple(dict.fromkeys(out))


def _normalize_logins(logins: tuple[str, ...], home: Path) -> tuple[str, ...]:
    out: list[str] = []
    for entry in logins:
        if not entry:
            continue
        if entry.startswith("~"):
            expanded = _expand_home(entry, home)
        elif os.path.isabs(entry):
            expanded = entry
        else:
            expanded = str(home / entry)
        out.append(os.path.normpath(expanded))
        out.append(os.path.realpath(expanded))
    return tuple(dict.fromkeys(out))


# --- exclusion rules ------------------------------------------------------------------------


def is_excluded_path(
    path: str,
    *,
    home: Path,
    explicit_roots: tuple[str, ...] = (),
    logins: tuple[str, ...] = (),
) -> bool:
    """Return True if `path` (or its realpath) must be excluded from automatic allowlisting."""
    if not path:
        return True

    expanded = _expand_home(path, home)
    norm = os.path.normpath(expanded)
    real = os.path.realpath(expanded)
    candidates = (norm,) if real == norm else (norm, real)

    exp_roots = _normalize_explicit_roots(explicit_roots, home)
    if exp_roots and any(_is_within(c, r) for c in candidates for r in exp_roots):
        return False

    home_norm = os.path.normpath(str(home))
    home_real = os.path.realpath(home)
    home_variants = (home_norm,) if home_real == home_norm else (home_norm, home_real)

    app_roots = (
        "/Applications",
        "/System/Applications",
        *(os.path.normpath(os.path.join(hv, "Applications")) for hv in home_variants),
    )
    login_roots = _normalize_logins(logins, home)

    for c in candidates:
        if c in _EXCLUDED_EXACT or c in home_variants:
            return True
        if any(_is_within(c, app_root) for app_root in app_roots):
            return True
        if _has_app_bundle_component(c):
            return True
        if _is_other_user_home(c, home_variants):
            return True
        if login_roots and any(_is_within(c, lr) for lr in login_roots):
            return True

    return False


# --- shell RC static PATH extraction --------------------------------------------------------


def _strip_shell_comment(line: str) -> str:
    """Strip an unquoted `# ...` comment from a single shell line."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and not in_single:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif (
            ch == "#"
            and not in_single
            and not in_double
            and (idx == 0 or line[idx - 1].isspace() or line[idx - 1] in ";|&(")
        ):
            return line[:idx]
    return line


def _read_shell_word(text: str, start: int) -> tuple[str, int]:
    """Read one shell assignment value starting at `start`, stripping outer quotes."""
    chars: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if escaped:
            chars.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            i += 1
            continue
        if not in_single and not in_double and (ch.isspace() or ch in ";&|#"):
            break
        chars.append(ch)
        i += 1
    return "".join(chars), i


def _split_colon_entries(value: str) -> list[str]:
    """Split a PATH value on `:` outside `$(...)`, `${...}`, and backticks."""
    entries: list[str] = []
    buf: list[str] = []
    brace_depth = 0
    paren_depth = 0
    in_backtick = False
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if ch == "`":
            in_backtick = not in_backtick
            buf.append(ch)
        elif not in_backtick and ch == "$" and i + 1 < n and value[i + 1] == "{":
            brace_depth += 1
            buf.append("${")
            i += 2
            continue
        elif not in_backtick and ch == "$" and i + 1 < n and value[i + 1] == "(":
            paren_depth += 1
            buf.append("$(")
            i += 2
            continue
        elif not in_backtick and ch == "}" and brace_depth > 0:
            brace_depth -= 1
            buf.append(ch)
        elif not in_backtick and ch == ")" and paren_depth > 0:
            paren_depth -= 1
            buf.append(ch)
        elif ch == ":" and brace_depth == 0 and paren_depth == 0 and not in_backtick:
            entries.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    entries.append("".join(buf))
    return entries


def _normalize_rc_candidate(raw: str, home: Path) -> str | None:
    """Expand `$HOME`, `${HOME}`, and `~`; keep only clean absolute paths."""
    item = raw.strip()
    if not item:
        return None
    home_str = str(home).rstrip("/") or "/"
    expanded = _HOME_VAR_RE.sub(lambda _m: home_str, item)
    expanded = _expand_home(expanded, home)
    if "$" in expanded or "`" in expanded:
        return None
    if not expanded.startswith("/"):
        return None
    return os.path.normpath(expanded)


def _extract_zsh_arrays(text: str, home: Path) -> list[str]:
    """Extract directory entries from `path=(...)` and `path+=(...)` expressions."""
    results: list[str] = []
    # Strip comments line-by-line before scanning so `#` inside multi-line arrays is ignored.
    cleaned = "\n".join(_strip_shell_comment(line) for line in text.splitlines())
    pos = 0
    while True:
        match = _ZSH_PATH_ARRAY_RE.search(cleaned, pos)
        if match is None:
            break
        start = match.end()
        # Find the matching unquoted closing `)`.
        in_single = False
        in_double = False
        escaped = False
        depth = 1
        i = start
        n = len(cleaned)
        while i < n and depth > 0:
            ch = cleaned[i]
            if escaped:
                escaped = False
            elif ch == "\\" and not in_single:
                escaped = True
            elif ch == "'" and not in_double:
                in_single = not in_single
            elif ch == '"' and not in_single:
                in_double = not in_double
            elif not in_single and not in_double:
                if ch == "(":
                    depth += 1
                elif ch == ")":
                    depth -= 1
            i += 1
        body = cleaned[start : i - 1] if depth == 0 else cleaned[start:]
        pos = i
        try:
            tokens = shlex.split(body, comments=True)
        except ValueError:
            tokens = body.split()
        for token in tokens:
            normalized = _normalize_rc_candidate(token, home)
            if normalized is not None:
                results.append(normalized)
    return results


def _extract_path_assignments(text: str, home: Path) -> list[str]:
    """Extract directory entries from `export PATH=...` and `PATH=...` lines."""
    results: list[str] = []
    for raw_line in text.splitlines():
        line = _strip_shell_comment(raw_line).strip()
        if not line:
            continue
        pos = 0
        while True:
            match = _PATH_ASSIGN_RE.search(line, pos)
            if match is None:
                break
            value, end = _read_shell_word(line, match.end())
            pos = end
            for entry in _split_colon_entries(value):
                normalized = _normalize_rc_candidate(entry, home)
                if normalized is not None:
                    results.append(normalized)
    return results


def extract_rc_path_entries(home: Path | None = None) -> tuple[str, ...]:
    """Statically extract absolute PATH additions from shell startup files in `home`.

    Never executes shell files. Ignores comments, relative paths, unexpanded variables,
    and command substitutions.
    """
    home_path = Path.home() if home is None else Path(home)
    found: list[str] = []
    for name in _RC_FILES:
        rc_file = home_path / name
        try:
            if not rc_file.is_file():
                continue
            text = rc_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        found.extend(_extract_path_assignments(text, home_path))
        found.extend(_extract_zsh_arrays(text, home_path))
    return tuple(dict.fromkeys(found))


# --- toolchain discovery & symlink resolution -----------------------------------------------


def _is_promotable_prefix(
    parent: str,
    *,
    home: Path,
    workspace_variants: tuple[str, ...],
    explicit_roots: tuple[str, ...],
    logins: tuple[str, ...],
) -> bool:
    norm = os.path.normpath(parent)
    real = os.path.realpath(parent)
    if norm in _NON_PROMOTABLE_SYSTEM_DIRS or real in _NON_PROMOTABLE_SYSTEM_DIRS:
        return False
    if norm in workspace_variants or real in workspace_variants:
        return False
    if any(_is_within(wv, norm) or _is_within(wv, real) for wv in workspace_variants):
        return False
    if _is_os_base_dir(norm) or _is_os_base_dir(real):
        return False
    if is_excluded_path(norm, home=home, explicit_roots=explicit_roots, logins=logins):
        return False

    home_norm = os.path.normpath(str(home))
    home_real = os.path.realpath(home)
    if _is_within(home_norm, norm) or _is_within(home_real, real):
        return False
    for sub in _NON_PROMOTABLE_HOME_SUBDIRS:
        blocked_norm = os.path.normpath(os.path.join(home_norm, sub))
        blocked_real = os.path.normpath(os.path.join(home_real, sub))
        if norm in (blocked_norm, blocked_real) or real in (blocked_norm, blocked_real):
            return False

    return True


def _root_for_path(
    resolved: str,
    *,
    is_file: bool,
    home: Path,
    workspace_variants: tuple[str, ...],
    explicit_roots: tuple[str, ...],
    logins: tuple[str, ...],
) -> str | None:
    """Determine the toolchain read root for a resolved file or directory path."""
    if is_excluded_path(resolved, home=home, explicit_roots=explicit_roots, logins=logins):
        return None
    if _is_os_base_dir(resolved):
        return None

    base_dir = str(Path(resolved).parent) if is_file else resolved
    if is_excluded_path(base_dir, home=home, explicit_roots=explicit_roots, logins=logins):
        return None
    if _is_os_base_dir(base_dir):
        return None

    if Path(base_dir).name in ("bin", "shims", "sbin"):
        parent = str(Path(base_dir).parent)
        if _is_promotable_prefix(
            parent,
            home=home,
            workspace_variants=workspace_variants,
            explicit_roots=explicit_roots,
            logins=logins,
        ):
            return os.path.normpath(parent)
    return os.path.normpath(base_dir)


def _walk_symlink_chain(binary: str) -> list[str]:
    """Return the path itself plus intermediate and final resolved paths along a symlink chain."""
    seen: set[str] = set()
    current = os.path.normpath(binary)
    targets: list[str] = [current]
    for _ in range(_MAX_SYMLINK_HOPS):
        if current in seen:
            break
        seen.add(current)
        if not os.path.islink(current):
            break
        try:
            link_target = os.readlink(current)
        except OSError:
            break
        next_path = (
            link_target
            if os.path.isabs(link_target)
            else os.path.normpath(os.path.join(os.path.dirname(current), link_target))
        )
        targets.append(next_path)
        current = next_path
    real = os.path.realpath(binary)
    if real not in targets:
        targets.append(real)
    return targets


def _scan_dir_symlinks(
    scan_dir: str,
    *,
    home: Path,
    workspace_variants: tuple[str, ...],
    explicit_roots: tuple[str, ...],
    logins: tuple[str, ...],
) -> list[str]:
    """Inspect immediate symlinks in `scan_dir` and return safe resolved toolchain roots."""
    roots: list[str] = []
    try:
        with os.scandir(scan_dir) as entries:
            for idx, entry in enumerate(entries):
                if idx >= _MAX_SYMLINK_SCAN:
                    break
                try:
                    if not entry.is_symlink():
                        continue
                    target = os.path.realpath(entry.path)
                except OSError:
                    continue
                if not os.path.exists(target):
                    continue
                root = _root_for_path(
                    target,
                    is_file=not os.path.isdir(target),
                    home=home,
                    workspace_variants=workspace_variants,
                    explicit_roots=explicit_roots,
                    logins=logins,
                )
                if root is not None:
                    roots.append(root)
    except OSError:
        return []
    return roots


def _minimize_roots(roots: Iterable[str]) -> tuple[str, ...]:
    """Normalize, deduplicate, and drop child roots already covered by an ancestor root."""
    unique = tuple(dict.fromkeys(os.path.normpath(r) for r in roots if r))
    if len(unique) <= 1:
        return unique
    minimal: list[str] = []
    for candidate in unique:
        if any(other != candidate and _is_within(candidate, other) for other in unique):
            continue
        minimal.append(candidate)
    return tuple(minimal)


def discover_toolchains(
    *,
    workspace: str | Path,
    path: str = "",
    scope_read_roots: tuple[str, ...] = (),
    home: Path | None = None,
    logins: tuple[str, ...] = (),
    platform: str = sys.platform,
    extra_binaries: tuple[str, ...] = (),
) -> ToolchainInventory:
    """Compute filtered PATH entries and minimal read-only toolchain roots for a sandbox."""
    home_path = Path.home() if home is None else Path(home)
    home_norm = os.path.normpath(str(home_path))
    home_real = os.path.realpath(home_path)
    home_variants = (home_norm,) if home_real == home_norm else (home_norm, home_real)

    ws_norm = os.path.normpath(str(workspace))
    ws_real = os.path.realpath(workspace)
    workspace_variants = (ws_norm,) if ws_real == ws_norm else (ws_norm, ws_real)

    # 1. Resolve explicit user-declared `scope.filesystem.read_roots` (explicit opt-in wins).
    resolved_explicit: list[str] = []
    for raw_root in scope_read_roots:
        if not raw_root:
            continue
        expanded = _expand_home(raw_root, home_path)
        root_path = Path(expanded)
        if not root_path.is_absolute():
            root_path = Path(workspace) / root_path
        resolved_explicit.append(os.path.realpath(root_path))
    explicit_roots = tuple(dict.fromkeys(resolved_explicit))

    raw_read_roots: list[str] = list(explicit_roots)

    # 2. Standard system/package roots (if present on disk).
    std_roots = _DARWIN_STANDARD_ROOTS if platform == "darwin" else _LINUX_STANDARD_ROOTS
    for std_root in std_roots:
        if os.path.exists(std_root):
            real_std = os.path.realpath(std_root)
            if not is_excluded_path(
                real_std, home=home_path, explicit_roots=explicit_roots, logins=logins
            ):
                raw_read_roots.append(real_std)

    # 3. Common known CLI toolchain directories under `home` (if present, excluding logins).
    symlink_scan_dirs: list[str] = []
    for sub in _HOME_TOOLCHAIN_SUBDIRS:
        candidate = home_path / sub
        if not candidate.exists():
            continue
        real_cand = os.path.realpath(candidate)
        if is_excluded_path(
            real_cand, home=home_path, explicit_roots=explicit_roots, logins=logins
        ):
            continue
        raw_read_roots.append(real_cand)
        if candidate.is_dir():
            if candidate.name in ("bin", "shims"):
                symlink_scan_dirs.append(real_cand)
            else:
                for sub_bin in ("bin", "shims"):
                    child = candidate / sub_bin
                    if child.is_dir():
                        symlink_scan_dirs.append(os.path.realpath(child))

    # 4. Candidate PATH entries from inherited PATH + static shell RC extraction.
    rc_path_entries = extract_rc_path_entries(home_path)
    raw_candidates: list[str] = []
    if path:
        for entry in path.split(os.pathsep):
            if not entry:
                continue
            expanded = _expand_home(entry, home_path)
            if expanded.startswith("/"):
                raw_candidates.append(os.path.normpath(expanded))
    raw_candidates.extend(rc_path_entries)
    unique_candidates = tuple(dict.fromkeys(raw_candidates))

    allowed_path: list[str] = []
    dropped_path: list[str] = []
    for entry in unique_candidates:
        if is_excluded_path(entry, home=home_path, explicit_roots=explicit_roots, logins=logins):
            dropped_path.append(entry)
            continue
        allowed_path.append(entry)
        if not os.path.exists(entry):
            continue
        real_entry = os.path.realpath(entry)
        if _is_os_base_dir(real_entry):
            continue
        if is_excluded_path(
            real_entry, home=home_path, explicit_roots=explicit_roots, logins=logins
        ):
            continue
        raw_read_roots.append(real_entry)
        if Path(real_entry).name in ("bin", "shims"):
            parent = str(Path(real_entry).parent)
            if _is_promotable_prefix(
                parent,
                home=home_path,
                workspace_variants=workspace_variants,
                explicit_roots=explicit_roots,
                logins=logins,
            ):
                raw_read_roots.append(os.path.normpath(parent))
            if any(_is_within(real_entry, hv) for hv in home_variants) and os.path.isdir(
                real_entry
            ):
                symlink_scan_dirs.append(real_entry)

    # 5. Extra binaries (e.g., sys.executable or workspace .venv/bin/python).
    for binary in extra_binaries:
        if not binary:
            continue
        expanded = _expand_home(binary, home_path)
        for target in _walk_symlink_chain(expanded):
            if not os.path.exists(target):
                continue
            if any(_is_within(target, wv) for wv in workspace_variants):
                continue
            root = _root_for_path(
                target,
                is_file=not os.path.isdir(target),
                home=home_path,
                workspace_variants=workspace_variants,
                explicit_roots=explicit_roots,
                logins=logins,
            )
            if root is not None:
                raw_read_roots.append(root)

    # 6. Immediate symlink resolution for explicit roots, home bin/shims dirs, and standard bins.
    for exp_root in explicit_roots:
        if os.path.isdir(exp_root):
            symlink_scan_dirs.append(exp_root)
            exp_bin = os.path.join(exp_root, "bin")
            if os.path.isdir(exp_bin):
                symlink_scan_dirs.append(exp_bin)
    for std_bin in _SYMLINK_SCAN_STANDARD_DIRS:
        if os.path.isdir(std_bin):
            symlink_scan_dirs.append(os.path.realpath(std_bin))

    scanned: set[str] = set()
    for scan_dir in symlink_scan_dirs:
        real_scan = os.path.realpath(scan_dir)
        if real_scan in scanned:
            continue
        scanned.add(real_scan)
        raw_read_roots.extend(
            _scan_dir_symlinks(
                real_scan,
                home=home_path,
                workspace_variants=workspace_variants,
                explicit_roots=explicit_roots,
                logins=logins,
            )
        )

    return ToolchainInventory(
        allowed_path=tuple(allowed_path),
        dropped_path=tuple(dropped_path),
        read_roots=_minimize_roots(raw_read_roots),
        explicit_roots=explicit_roots,
        rc_path_entries=rc_path_entries,
    )


# --- missing-tool and excluded-root escalation ----------------------------------------------


def _first_matching_line(text: str, pattern: re.Pattern[str]) -> str:
    for line in text.splitlines():
        if pattern.search(line):
            return line.strip()[:200]
    return ""


def _extract_path_candidates(text: str) -> list[str]:
    paths: list[str] = []
    for match in _DENIAL_PATH_RE.finditer(text):
        value = match.group(1).strip()
        if value:
            paths.append(value)
    for match in _QUOTED_PATH_RE.finditer(text):
        value = match.group(1) if match.group(1) is not None else match.group(2)
        if value and value.startswith(("/", "~/")):
            paths.append(value)
    for match in _UNQUOTED_PATH_RE.finditer(text):
        raw = match.group(1).replace("\\ ", " ")
        paths.append(raw)
    return list(dict.fromkeys(paths))


def _find_excluded_reference(
    text: str,
    *,
    home: Path,
    dropped_path: tuple[str, ...],
) -> tuple[str, str | None] | None:
    """Return `(blocked_path, matching_dropped_entry)` if `text` references an excluded root."""
    if not text:
        return None
    home_norm = os.path.normpath(str(home))
    home_real = os.path.realpath(home)
    home_variants = (home_norm,) if home_real == home_norm else (home_norm, home_real)
    app_roots = (
        "/Applications",
        "/System/Applications",
        *(os.path.normpath(os.path.join(hv, "Applications")) for hv in home_variants),
    )

    dropped_norm = tuple(os.path.normpath(_expand_home(dp, home)) for dp in dropped_path if dp)

    # Check quoted and unquoted path tokens first.
    for raw_candidate in _extract_path_candidates(text):
        expanded = _expand_home(raw_candidate, home)
        norm = os.path.normpath(expanded)
        for dp in dropped_norm:
            if _is_within(norm, dp):
                return (norm, dp)
        if any(_is_within(norm, ar) for ar in app_roots):
            return (norm, None)
        if _has_app_bundle_component(norm):
            return (norm, None)
        if _is_other_user_home(norm, home_variants):
            return (norm, None)

    # Fallback: check whether any dropped PATH entry appears verbatim in `text` (handles paths
    # with unquoted spaces in error messages such as `sh: /Applications/My App.app/...: ...`).
    for dp in dropped_norm:
        if dp in text:
            return (dp, dp)

    # Fallback for unquoted `/Applications/...` lines with spaces in error messages.
    for ar in app_roots:
        idx = text.find(ar)
        if idx != -1:
            tail = text[idx:].splitlines()[0]
            # Trim trailing error suffix such as `: Operation not permitted`.
            colon_idx = tail.find(": ")
            candidate = tail[:colon_idx].strip() if colon_idx != -1 else tail.strip()
            candidate = candidate.strip("'\"")
            if candidate:
                return (os.path.normpath(candidate), None)

    return None


def _command_executable(command: str) -> str:
    """Best-effort extraction of the executable name from a shell command string."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = command.split()
    skip_wrappers = {"env", "command", "exec", "nohup", "nice", "time"}
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if _ENV_ASSIGN_RE.match(tok):
            idx += 1
            continue
        if tok in skip_wrappers:
            idx += 1
            while idx < len(tokens) and (
                tokens[idx].startswith("-") or _ENV_ASSIGN_RE.match(tokens[idx])
            ):
                idx += 1
            continue
        return tok
    return tokens[0] if tokens else command.strip()


def _find_tool_in_dropped_path(
    target: str,
    dropped_path: tuple[str, ...],
    home: Path,
) -> str | None:
    if not target or not dropped_path:
        return None
    expanded_target = _expand_home(target, home)
    norm_target = os.path.normpath(expanded_target) if expanded_target.startswith("/") else None
    for dp in dropped_path:
        norm_dp = os.path.normpath(_expand_home(dp, home))
        if norm_target is not None and _is_within(norm_target, norm_dp):
            return norm_dp
        if "/" not in target:
            candidate = os.path.join(norm_dp, target)
            if os.path.lexists(candidate):
                return norm_dp
    return None


def _format_escalation_message(
    *,
    kind: Literal["missing_tool", "missing_runtime", "missing_library", "excluded_root"],
    target: str,
    detail: str,
    allowed_roots: tuple[str, ...],
    dropped_path: tuple[str, ...],
    dropped_match: str | None,
) -> str:
    if kind == "excluded_root":
        headline = f"Blocked host path outside sandbox allowlist: {target}"
    elif kind == "missing_runtime":
        headline = f"Missing runtime in allowed sandbox roots: {target}"
    elif kind == "missing_library":
        headline = f"Missing shared library in allowed sandbox roots: {target}"
    else:
        headline = f"Missing executable in allowed sandbox roots: {target}"

    lines = [headline]
    if detail:
        lines.append(f"Detail: {detail}")

    if dropped_match:
        lines.append(
            f"Note: '{target}' matches dropped PATH entry '{dropped_match}', "
            "which is excluded from the sandbox allowlist."
        )
    elif dropped_path:
        shown_dropped = ", ".join(dropped_path[:5])
        extra_dropped = f" (+{len(dropped_path) - 5} more)" if len(dropped_path) > 5 else ""
        lines.append(f"Dropped PATH entries excluded by sandbox: {shown_dropped}{extra_dropped}")

    if allowed_roots:
        shown_roots = ", ".join(allowed_roots[:10])
        extra_roots = f" (+{len(allowed_roots) - 10} more)" if len(allowed_roots) > 10 else ""
        lines.append(f"Active allowed read roots: {shown_roots}{extra_roots}")
    else:
        lines.append(
            "Active allowed read roots: workspace and minimal OS runtime directories only."
        )

    lines.append(
        "Do not probe other host directories (such as /Applications, /Library, or other users' "
        "home directories). Stop and ask the user to either install it in a standard location "
        "(e.g. Homebrew), add its root to scope.yaml (filesystem.read_roots), or switch to a "
        "devcontainer (environment: container)."
    )
    return "\n".join(lines)


def detect_missing_tool(
    command: str,
    output: str,
    exit_code: int | None,
    *,
    allowed_roots: tuple[str, ...] = (),
    dropped_path: tuple[str, ...] = (),
    home: Path | None = None,
    platform: str = sys.platform,
) -> MissingToolEscalation | None:
    """Detect missing tool/runtime/library or excluded-root failures and build an escalation."""
    del platform  # Reserved for platform-specific diagnostics.
    if exit_code == 0:
        return None

    home_path = Path.home() if home is None else Path(home)

    # 1. Excluded-root denial (output shows denial/missing + output or command names excluded root).
    if output and _DENIAL_RE.search(output):
        ref = _find_excluded_reference(output, home=home_path, dropped_path=dropped_path)
        if ref is None:
            ref = _find_excluded_reference(command, home=home_path, dropped_path=dropped_path)
        if ref is not None:
            blocked_path, dropped_match = ref
            detail = _first_matching_line(output, _DENIAL_RE)
            message = _format_escalation_message(
                kind="excluded_root",
                target=blocked_path,
                detail=detail,
                allowed_roots=allowed_roots,
                dropped_path=dropped_path,
                dropped_match=dropped_match,
            )
            return MissingToolEscalation(
                kind="excluded_root",
                target=blocked_path,
                detail=detail,
                message=message,
            )

    # 2. Missing Java runtime.
    if output and _JAVA_RUNTIME_RE.search(output):
        detail = _first_matching_line(output, _JAVA_RUNTIME_RE)
        dropped_match = _find_tool_in_dropped_path("java", dropped_path, home_path)
        message = _format_escalation_message(
            kind="missing_runtime",
            target="java",
            detail=detail,
            allowed_roots=allowed_roots,
            dropped_path=dropped_path,
            dropped_match=dropped_match,
        )
        return MissingToolEscalation(
            kind="missing_runtime",
            target="java",
            detail=detail,
            message=message,
        )

    # 3. Missing shared library.
    if output:
        dyld_match = _DYLD_LIB_RE.search(output)
        if dyld_match:
            lib = dyld_match.group(1)
            detail = _first_matching_line(output, _DYLD_LIB_RE)
            message = _format_escalation_message(
                kind="missing_library",
                target=lib,
                detail=detail,
                allowed_roots=allowed_roots,
                dropped_path=dropped_path,
                dropped_match=None,
            )
            return MissingToolEscalation(
                kind="missing_library",
                target=lib,
                detail=detail,
                message=message,
            )
        so_match = _SO_LIB_RE.search(output)
        if so_match:
            lib = so_match.group(1) or so_match.group(2) or "shared library"
            detail = _first_matching_line(output, _SO_LIB_RE)
            message = _format_escalation_message(
                kind="missing_library",
                target=lib,
                detail=detail,
                allowed_roots=allowed_roots,
                dropped_path=dropped_path,
                dropped_match=None,
            )
            return MissingToolEscalation(
                kind="missing_library",
                target=lib,
                detail=detail,
                message=message,
            )

    # 4. Missing executable.
    if output:
        for pattern in _MISSING_TOOL_PATTERNS:
            match = pattern.search(output)
            if match:
                prog = match.group(1)
                detail = _first_matching_line(output, pattern)
                dropped_match = _find_tool_in_dropped_path(prog, dropped_path, home_path)
                message = _format_escalation_message(
                    kind="missing_tool",
                    target=prog,
                    detail=detail,
                    allowed_roots=allowed_roots,
                    dropped_path=dropped_path,
                    dropped_match=dropped_match,
                )
                return MissingToolEscalation(
                    kind="missing_tool",
                    target=prog,
                    detail=detail,
                    message=message,
                )

    if exit_code == 127:
        prog = ""
        detail = ""
        if output:
            no_file_match = _SHELL_NO_SUCH_FILE_RE.search(output)
            if no_file_match:
                prog = no_file_match.group(1)
                detail = _first_matching_line(output, _SHELL_NO_SUCH_FILE_RE)
            else:
                detail = next((ln.strip()[:200] for ln in output.splitlines() if ln.strip()), "")
        if not prog:
            prog = _command_executable(command) or "unknown"
        if not detail:
            detail = f"Command exited with status 127 ({prog} not found)"
        dropped_match = _find_tool_in_dropped_path(prog, dropped_path, home_path)
        message = _format_escalation_message(
            kind="missing_tool",
            target=prog,
            detail=detail,
            allowed_roots=allowed_roots,
            dropped_path=dropped_path,
            dropped_match=dropped_match,
        )
        return MissingToolEscalation(
            kind="missing_tool",
            target=prog,
            detail=detail,
            message=message,
        )

    return None
