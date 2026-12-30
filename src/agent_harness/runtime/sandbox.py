"""Run the agent's shell commands inside the operating system's process sandbox.

`Limits` is the one description of what a command may do: write to the workspace and a
temporary directory of the run, read everything except credential files (and, in a run
without a user, the policy files), and reach the network only if the run asks for it.
`Seatbelt` (macOS) and `Bubblewrap` (Linux) translate it. `SandboxedShellBackend` applies it
to every command, unless the permission middleware lets one out (`shell_access`).

The classifier decides whether to ask; the sandbox bounds what a command can do, whatever it
is. Design: proposals/shell_permissions_concept.md, section "Sandbox for local runs".
"""

from __future__ import annotations

import copy
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import cache
from pathlib import Path
from typing import Any, Protocol

from deepagents.backends.local_shell import _CommandCancelled
from deepagents.backends.protocol import ExecuteResponse

from agent_harness.permissions import CREDENTIALS, LOCAL_CURL, NETWORK, default_tables
from agent_harness.permissions.access import describe_access
from agent_harness.permissions.credentials import WorkspaceDiscovery
from agent_harness.permissions.paths import NO_PATH_RULES, PathAccess, PathRules, is_below
from agent_harness.permissions.registries import Reach, SettingsError
from agent_harness.permissions.zones import only_ignored
from agent_harness.runtime import forwarder
from agent_harness.runtime.cargo import (
    Project,
    cargo_settings,
    fetch_command,
    has_home,
    index_settings,
    is_closed,
    is_stale,
    lock_command,
    stores,
    uses_cargo,
)
from agent_harness.runtime.checks import changed, fillable, keep, writable_places
from agent_harness.runtime.gateway import FORWARDED_PORT, SOCKET, Route
from agent_harness.runtime.gradle import gradle_settings, routed_home, uses_gradle
from agent_harness.runtime.local import LocalRoute, curl_takes_socket, fits, local_route
from agent_harness.runtime.native_files import NativeFiles
from agent_harness.runtime.registries import Prepared, Registries
from agent_harness.runtime.toolchain import detect_missing_tool, discover_toolchains
from agent_harness.runtime.trial import DenialLog, StopSignal, Trial, describe_denial

SEATBELT = "/usr/bin/sandbox-exec"

# Standard macOS OS runtime and developer directories readable in Seatbelt `(deny default)`.
_MACOS_OS_READ_SUBPATHS = (
    "/System",
    "/usr/lib",
    "/usr/bin",
    "/usr/sbin",
    "/usr/libexec",
    "/usr/share",
    "/usr/include",
    "/bin",
    "/sbin",
    "/Library/Developer/CommandLineTools",
    "/Library/Java/JavaVirtualMachines",
    "/Library/Frameworks",
    "/Library/Apple",
    "/Library/Preferences/Logging",
    "/opt/homebrew",
    "/usr/local",
    "/private/etc/ssl",
    "/private/etc/hosts",
    "/private/etc/services",
    "/private/etc/protocols",
    "/private/etc/localtime",
    "/private/etc/paths",
    "/private/etc/paths.d",
    "/private/etc/shells",
    "/private/var/db/dyld",
    "/private/var/db/timezone",
    "/private/var/select",
    "/dev",
)

# Minimal Linux OS runtime, standard `/opt` software root, and `/etc` subset mounted read-only in Bubblewrap.
_LINUX_OS_PATHS = ("/usr", "/bin", "/sbin", "/lib", "/lib64", "/lib32", "/opt")
_LINUX_ETC_READ_ONLY = (
    "/etc/ld.so.cache",
    "/etc/ld.so.conf",
    "/etc/ld.so.conf.d",
    "/etc/ssl",
    "/etc/ca-certificates",
    "/etc/ca-certificates.conf",
    "/etc/pki",
    "/etc/localtime",
    "/etc/timezone",
    "/etc/nsswitch.conf",
    "/etc/hosts",
    "/etc/protocols",
    "/etc/services",
    "/etc/gai.conf",
    "/etc/passwd",
    "/etc/group",
    "/etc/alternatives",
)

# Sockets through which a command could have another process act for it, outside the sandbox.
_SOCKETS = (
    "/run/docker.sock",
    "/var/run/docker.sock",
    "/run/podman/podman.sock",
    "/run/containerd/containerd.sock",
)
_USER_SOCKETS = (
    ".docker/run/docker.sock",
    ".colima/default/docker.sock",
    ".orbstack/run/docker.sock",
)

# Bash keeps a here-document in a file of its own in /tmp, whatever `TMPDIR` says.
_HERE_DOCUMENTS = (
    r'(allow file-read* file-write* (regex #"^/private/(var/)?tmp/sh-thd-[0-9]+$"))',
    '(allow file-write-data (literal "/private/tmp") (literal "/private/var/tmp"))',
)

# The services of macOS that ordinary programs need: names of users, the log, notifications
# about changed settings. Every other one stays closed, in all sandboxes: the clipboard, the
# keychain, preferences, starting applications.
_SERVICES = (
    "com.apple.logd",
    "com.apple.system.logger",
    "com.apple.system.notification_center",
    "com.apple.system.opendirectoryd.libinfo",
    "com.apple.system.opendirectoryd.membership",
    "com.apple.bsd.dirhelper",
    # The list of running programs, for `pgrep` and `pkill`.
    "com.apple.sysmond",
)
# Outside a trial also watching files, for development servers and test runners.
_WATCHING = ("com.apple.FSEvents",)
# With the network: name servers, proxies and the check of certificates.
_NETWORKING = (
    "com.apple.SystemConfiguration.DNSConfiguration",
    "com.apple.SystemConfiguration.configd",
    "com.apple.dnssd.service",
    "com.apple.networkd",
    "com.apple.trustd",
    "com.apple.trustd.agent",
    # The same for the system's curl.
    "com.apple.TrustEvaluationAgent",
)
# With a route to package registries: uv does not start without the settings of the network.
_ROUTED = ("com.apple.SystemConfiguration.configd",)
# Asked for in passing by Node, Ruby and curl, which do the same without an answer.
_TRIAL_IGNORED = (
    "com.apple.coreservices.launchservicesd",
    "com.apple.analyticsd.messagetracer",
    "com.apple.SystemConfiguration.configd",
    # The name servers. Asking one is use of the network, and that is noticed.
    "com.apple.SystemConfiguration.DNSConfiguration",
    # Every program tries it while somebody follows the system's log, as a trial does.
    "com.apple.diagnosticd",
    # The launcher of Java in /usr/bin, which finds the installed JDK without them.
    "com.apple.CoreServices.coreservicesd",
    "com.apple.DiskArbitration.diskarbitrationd",
)
# Longer than nearly every read; a command that waits for something ends here.
TRIAL_SECONDS = 30


@dataclass(frozen=True)
class Limits:
    """What a command in the sandbox may do. All paths are real paths."""

    workspace: str
    # Temporary directory of the run; also `TMPDIR` of the commands.
    tmp: str
    # Files that cannot be read, moved away or linked to.
    unreadable: tuple[str, ...] = ()
    # Paths supplied independently of the session's discovered credentials.
    fixed_unreadable: tuple[str, ...] | None = None
    # Files and directories inside the workspace that cannot be written.
    read_only: tuple[str, ...] = ()
    # Paths that cannot be moved or removed, though what is in them can be written.
    pinned: tuple[str, ...] = ()
    sockets: tuple[str, ...] = ()
    # Files and directories in the home directory that hold logins of other tools.
    # These are hidden in every sandbox profile.
    logins: tuple[str, ...] = ()
    # Explicit read-only toolchain and scope roots beyond the workspace and OS runtime.
    read_roots: tuple[str, ...] = ()
    # PATH entries dropped by the read allowlist (for missing-tool diagnostics).
    dropped_path: tuple[str, ...] = ()
    # Real path of the user's home directory (for private `$HOME` tmpfs on Linux and diagnostics).
    home: str = ""
    network: bool = False
    # Servers on this machine, with the network off: to listen, and to connect to them. With
    # `bwrap` a command has a loopback of its own and reaches only what it started itself.
    localhost: bool = False
    # Where the files are that the harness makes for single commands (`runtime.registries`), and
    # the one directory in it that this command may read.
    prepared: str = ""
    own_prepared: str = ""
    # Whether the command has a route to package registries: a server on this machine.
    routed: bool = False
    # Whether the workspace cannot be written either.
    read_only_workspace: bool = False
    # The only files and directories of the workspace that can be written, if not all of it.
    only: tuple[str, ...] | None = None
    # Extra writable roots explicitly granted by scope (`filesystem.write_roots`).
    extra_writable: tuple[str, ...] = ()
    # Optional persistent per-workspace cache directory (`filesystem.cache_mode: workspace`).
    cache_dir: str = ""
    # Files and directories outside the workspace that can be written, for a step of the harness.
    stores: tuple[str, ...] = ()
    # What `scope.yaml` closes in the workspace and the roots, or opens again inside of that.
    path_rules: PathRules = NO_PATH_RULES
    # With `bwrap`: a directory that takes the changes to the workspace in place of it.
    overlay: str = ""

    @property
    def writable(self) -> tuple[str, ...]:
        if self.read_only_workspace:
            return (self.tmp,)
        base = self.only if self.only is not None else (self.workspace, *self.extra_writable)
        cache = (self.cache_dir,) if self.cache_dir and self.only is None else ()
        return (*base, *cache, self.tmp)


class Sandbox(Protocol):
    name: str
    # Reads that do not work inside, by the classifier's key.
    unsandboxed: tuple[str, ...]
    # Whether a command inside reaches the gateway on this machine without having the network.
    routes: bool
    # Whether it has a loopback of its own, where only what it started itself is found.
    own_loopback: bool
    limits: Limits

    def wrap(
        self,
        command: str,
        readable: frozenset[str] = frozenset(),
        *,
        network: bool = False,
        interactive: bool = False,
        localhost: bool = False,
        read_only: bool = False,
        only: tuple[str, ...] | None = None,
        own_prepared: str = "",
        routed: bool = False,
    ) -> str:
        """The command line that runs `command` inside. The options lift limits for this one
        command: `readable` for these files, the network, servers on this machine, and with
        `interactive` those and writing to /tmp. Tool logins stay hidden. `read_only` closes
        the workspace for writing, and `only` names its writable paths. `own_prepared` is the
        directory with files for this command, and `routed` says that it uses the gateway."""


def _environment(limits: Limits, tmp: str) -> list[str]:
    cache_dir = limits.cache_dir if (limits.cache_dir and limits.only is None) else f"{tmp}/cache"
    workspace_cache_vars = (
        [
            f"UV_CACHE_DIR={cache_dir}/uv",
            f"PIP_CACHE_DIR={cache_dir}/pip",
            f"GOMODCACHE={cache_dir}/go-mod",
        ]
        if limits.cache_dir and limits.only is None
        else []
    )
    return [
        "/usr/bin/env",
        "-u",
        "SSH_AUTH_SOCK",
        f"TMPDIR={tmp}",
        f"TMP={tmp}",
        f"TEMP={tmp}",
        # The caches and user config in the home directory stay private.
        f"XDG_CACHE_HOME={cache_dir}",
        f"XDG_CONFIG_HOME={tmp}/config",
        f"npm_config_cache={cache_dir}/npm",
        f"GOCACHE={cache_dir}/go-build",
        # Keep git from failing with EPERM on blocked `~/.gitconfig` under Seatbelt `(deny default)`.
        "GIT_CONFIG_GLOBAL=/dev/null",
        *workspace_cache_vars,
        # A subagent cannot read `.env`, and tests that load it by habit would stop there.
        *(["PYTHON_DOTENV_DISABLED=1"] if limits.only is not None else []),
        # Without a network they would otherwise try again, npm for minutes. And npm asks for
        # its own latest version, whatever the command is.
        *(
            []
            if limits.network
            else [
                "npm_config_fetch_retries=0",
                "npm_config_update_notifier=false",
                "UV_HTTP_RETRIES=0",
                "CARGO_NET_RETRY=0",
            ]
        ),
    ]


def _java_options(tmp: str) -> list[str]:
    """On macOS Java takes the temporary directory from the system and not from `TMPDIR`, and that
    one cannot be written. The file with its performance data is there whatever the option says, so
    it is turned off. Every JVM reads this variable, also those that a build tool starts; each says
    so in a line on stderr."""
    directory = f"-Djava.io.tmpdir={tmp}"
    if any(c.isspace() for c in tmp):
        directory = f'"{directory}"'
    options = [os.environ.get("JAVA_TOOL_OPTIONS", ""), directory, "-XX:-UsePerfData"]
    return ["JAVA_TOOL_OPTIONS=" + " ".join(o for o in options if o)]


def _model_cache(limits: Limits) -> list[str]:
    """Without the network, Python finds the models that `hf download` got outside: it would look
    in the empty cache of the sandbox. And it does not try to reach the hub, for up to minutes, for
    what is there. With the network the empty cache stays, since the other cannot be written."""
    if limits.network:
        return []
    out = []
    cache_home = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    hub = f"{cache_home}/huggingface/hub"
    named = ("HF_HOME", "HF_HUB_CACHE", "HUGGINGFACE_HUB_CACHE")
    if not any(name in os.environ for name in named) and os.path.isdir(hub):
        out.append(f"HF_HUB_CACHE={hub}")
    # A hub at another address may be a server on this machine.
    if "HF_ENDPOINT" not in os.environ and "HF_HUB_OFFLINE" not in os.environ:
        out.append("HF_HUB_OFFLINE=1")
    return out


def _lifted(limits: Limits, network: bool, interactive: bool, localhost: bool) -> Limits:
    return replace(
        limits,
        network=limits.network or network,
        localhost=limits.localhost or interactive or localhost,
    )


def by_products(workspace: str, paths: tuple[str, ...]) -> tuple[str, ...]:
    """The directories for caches and build results in the directories above `paths`, whether
    they exist or not. Tools write them when they check the files at `paths`."""
    above: dict[str, None] = {}
    for path in paths:
        directory = path
        while directory != workspace and directory.startswith(workspace + os.sep):
            directory = os.path.dirname(directory)
            above[directory] = None
    names = default_tables().ephemeral
    caches = [f"{d}/{name}" for d in above for name in names.caches]
    outputs = [os.path.relpath(f"{d}/{name}", workspace) for d in above for name in names.outputs]
    # Not through a link, which could lead anywhere. Git gives no answer about one either.
    outputs = [p for p in outputs if os.path.realpath(f"{workspace}/{p}") == f"{workspace}/{p}"]
    caches = [p for p in caches if os.path.realpath(p) == p]
    return (*caches, *(f"{workspace}/{p}" for p in only_ignored(workspace, outputs)))


def _narrowed(limits: Limits, only: tuple[str, ...] | None) -> Limits:
    if only is None:
        return limits
    only = (*only, *by_products(limits.workspace, only))
    git = f"{limits.workspace}/.git"
    others = tuple(p for p in limits.read_only if p != git and not p.startswith(git + "/"))
    return replace(limits, only=only, read_only=(*others, git), pinned=())


def _harness_pth_dirs() -> tuple[str, ...]:
    """Editable-install `.pth` directories of the harness's own venv, if any.

    When running via `uv run`, Python's `site.py` stats these paths at startup. In
    `trial_profile` they stay denied, with `(with no-log)` so startup does not falsely trip
    `DenialLog`.
    """
    out: list[str] = []
    for base in Path(sys.prefix, "lib").glob("python*/site-packages"):
        for pth in base.glob("*.pth"):
            try:
                lines = pth.read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                continue
            for raw in lines:
                entry = raw.strip()
                if not entry or entry.startswith(("#", "import ")):
                    continue
                if os.path.isabs(entry):
                    out.append(os.path.realpath(entry))
    return tuple(dict.fromkeys(out))


def _names(services: tuple[str, ...]) -> str:
    return " ".join(f'(global-name "{s}")' for s in services)


class Seatbelt:
    name = "seatbelt"
    unsandboxed = ("ps",)  # it has special rights, and cannot start
    routes = True
    own_loopback = False

    def __init__(self, limits: Limits, denied_file: str = "") -> None:
        self.limits = limits

    @property
    def tmpdir(self) -> str:
        return self.limits.tmp

    @staticmethod
    def _quoted(path: str) -> str:
        return '"' + path.replace("\\", "\\\\").replace('"', '\\"') + '"'

    def _path_rules(self, limits: Limits, logged: str = "") -> list[str]:
        """The parts with less access, and those open again inside of them, from the outside in:
        the last rule that matches decides."""
        lines = []
        end = f" {logged})" if logged else ")"
        for path, access in limits.path_rules.exceptions:
            place = f"(subpath {self._quoted(path)})"
            if access == PathAccess.NONE:
                # Metadata stays visible. A link would give the file a second name.
                lines.append(f"(deny file-read-data file-read-xattr {place}{end}")
                lines.append(f"(deny file-write* file-link {place}{end}")
                continue
            # A deny of a named operation outlasts a later `file-read*`, so name them here too.
            lines.append(f"(allow file-read* file-read-data file-read-xattr {place})")
            if access == PathAccess.READ:
                lines.append(f"(deny file-write* file-link {place}{end}")
                continue
            for root in limits.writable:
                if is_below(path, root):
                    lines.append(f"(allow file-write* file-link {place})")
                elif is_below(root, path):
                    lines.append(f"(allow file-write* file-link (subpath {self._quoted(root)}))")
        fixed = (*limits.path_rules.parents, *(p for p, _ in limits.path_rules.exceptions))
        if fixed:
            places = " ".join(f"(literal {self._quoted(p)})" for p in dict.fromkeys(fixed))
            lines.append(f"(deny file-write-unlink {places}{end}")
        return lines

    def _prepared(self, limits: Limits) -> list[str]:
        """A route is for one command: another that runs at the same time cannot take it."""
        lines = []
        if limits.prepared:
            lines.append(f"(deny file-read* (subpath {self._quoted(limits.prepared)}))")
        if limits.own_prepared:
            lines.append(f"(allow file-read* (subpath {self._quoted(limits.own_prepared)}))")
        return lines

    @staticmethod
    def _ancestor_metadata(paths: tuple[str, ...]) -> tuple[str, ...]:
        """Strict ancestor directories needed for `stat`/`realpath`/`getcwd` traversal without
        granting directory listing (`file-read-data`) on `/Users`, `$HOME`, or `/private/tmp`."""
        ancestors: dict[str, None] = dict.fromkeys(
            (
                "/",
                "/tmp",
                "/var",
                "/etc",
                "/private",
                "/private/tmp",
                "/private/var",
                "/private/var/tmp",
                "/private/etc",
            )
        )
        for raw in paths:
            if not raw or not raw.startswith("/"):
                continue
            current = os.path.dirname(raw.rstrip("/") or "/")
            while current and current not in ancestors:
                ancestors[current] = None
                parent = os.path.dirname(current)
                if parent == current:
                    break
                current = parent
        return tuple(ancestors)

    def _read_allow_rules(self, limits: Limits) -> list[str]:
        """Explicit Seatbelt read allowlist rules under `(deny default)`."""

        def rule(action: str, matcher: str, paths: tuple[str, ...]) -> list[str]:
            targets = " ".join(f"({matcher} {self._quoted(p)})" for p in paths)
            return [f"({action} {targets})"] if paths else []

        os_roots = _MACOS_OS_READ_SUBPATHS
        if limits.network:
            os_roots = (*os_roots, "/private/etc/resolv.conf", "/private/var/run/resolv.conf")
        dynamic_roots = tuple(
            dict.fromkeys(
                p
                for p in (
                    limits.workspace,
                    *limits.writable,
                    *limits.stores,
                    *limits.read_roots,
                )
                if p
            )
        )
        ancestors = self._ancestor_metadata(
            (
                *os_roots,
                *dynamic_roots,
                *(p for p in (limits.prepared, limits.own_prepared) if p),
            )
        )
        lines = [
            '(allow file-read-data (literal "/"))',
            *rule("allow file-read-metadata", "literal", ancestors),
            *rule("allow file-read*", "subpath", os_roots),
            '(allow file-read* (literal "/Library/Preferences/.GlobalPreferences.plist") (literal "/Library/Preferences/.GlobalPreferences_m.plist"))',
            # Read-only access to macOS `xcrun_db` lookup cache so `/usr/bin/git` and CLT shims
            # do not log cache-creation errors on every invocation.
            r'(allow file-read* (regex #"^/private/var/folders/[^/]+/[^/]+/T/xcrun_db$"))',
            # Never expose macOS GUI apps inside `/System/Applications` unless explicitly allowed.
            '(deny file-read* (subpath "/System/Applications"))',
            *rule("allow file-read*", "subpath", dynamic_roots),
        ]
        return lines

    def profile(self, readable: frozenset[str] = frozenset()) -> str:
        limits = self.limits

        def rule(action: str, matcher: str, paths: tuple[str, ...]) -> list[str]:
            targets = " ".join(f"({matcher} {self._quoted(p)})" for p in paths)
            return [f"({action} {targets})"] if paths else []

        devices = ("/dev/null", "/dev/zero", "/dev/tty", "/dev/dtracehelper")
        hidden = tuple(p for p in limits.unreadable if p not in readable)
        pinned = dict.fromkeys((*limits.pinned, *_credential_ancestors(limits)))
        # The last rule that matches decides.
        lines = [
            "(version 1)",
            "(deny default)",
            "(allow process-fork process-exec* process-info*)",
            "(allow sysctl-read system-info system-fcntl system-socket)",
            '(allow sysctl-write (sysctl-name "vfs.nspace.prevent_materialization"))',
            '(allow sysctl-write (sysctl-name "kern.grade_cputype"))',
            "(allow ipc-posix-sem ipc-posix-shm*)",
            "(allow ipc-sysv-shm ipc-sysv-sem)",
            "(allow pseudo-tty)",
            *self._read_allow_rules(limits),
            *rule("allow file-write*", "subpath", (*limits.writable, *limits.stores)),
            *rule("allow file-write* file-ioctl", "literal", devices),
            '(allow file-write* (regex #"^/dev/(fd/|stdout$|stderr$)"))',
            '(allow file-read* file-write* file-ioctl (literal "/dev/ptmx") (regex #"^/dev/ttys[0-9]+$"))',
            *_HERE_DOCUMENTS,
            *self._path_rules(limits),
            *rule("deny file-write*", "subpath", limits.read_only),
            # Metadata stays visible, so `ls -l` and `test -f` work.
            *rule("deny file-read-data", "literal", hidden),
            # Otherwise `mv .env x && cat x` reads it.
            *rule("deny file-write-unlink file-link", "literal", limits.unreadable),
            *rule("deny file-write-unlink", "literal", tuple(pinned)),
            # Other programs of the user are neither stopped nor asked to act.
            "(allow signal (target same-sandbox))",
            f"(allow mach-lookup {_names(_SERVICES + _WATCHING)})",
        ]
        lines += self._prepared(limits)
        if limits.routed:
            lines.append(f"(allow mach-lookup {_names(_ROUTED)})")
        if limits.network:
            lines.append(f"(allow mach-lookup {_names(_NETWORKING)})")
            lines.append("(allow network*)")
            lines += rule("deny network-outbound", "literal", limits.sockets)
        lines += rule("deny file-read-data", "subpath", limits.logins)
        lines += rule("deny file-write* file-link", "subpath", limits.logins)
        if not limits.network:
            # This includes the system's resolver: a name to look up can carry data out.
            lines.append("(deny network*)")
            if limits.localhost:
                lines += [
                    '(allow network-bind network-inbound (local ip "localhost:*"))',
                    '(allow network-outbound (remote ip "localhost:*"))',
                    # Unix sockets that the command makes itself (test runners do).
                    *rule("allow network*", "subpath", limits.writable),
                ]
        return "\n".join(lines)

    def wrap(
        self,
        command: str,
        readable: frozenset[str] = frozenset(),
        *,
        network: bool = False,
        interactive: bool = False,
        localhost: bool = False,
        read_only: bool = False,
        only: tuple[str, ...] | None = None,
        own_prepared: str = "",
        routed: bool = False,
    ) -> str:
        limits = _lifted(self.limits, network, interactive, localhost)
        limits = replace(limits, read_only_workspace=read_only)
        limits = _narrowed(limits, only)
        limits = replace(limits, own_prepared=own_prepared, routed=routed)
        return shlex.join(
            [
                *_environment(limits, self.tmpdir),
                *_java_options(limits.tmp),
                *_model_cache(limits),
                SEATBELT,
                "-p",
                Seatbelt(limits).profile(readable),
                "/bin/sh",
                "-c",
                command,
            ]
        )

    @staticmethod
    @cache
    def _special_programs() -> tuple[str, ...]:
        out = []
        for directory in ("/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/libexec"):
            with os.scandir(directory) as entries:
                for entry in entries:
                    status = entry.stat(follow_symlinks=False)
                    special = status.st_mode & (stat.S_ISUID | stat.S_ISGID)
                    if special and stat.S_ISREG(status.st_mode):
                        out.append(entry.path)
        return tuple(sorted(out))

    def _check_rules(self) -> list[str]:
        """What a check may do beyond a trial: write what can be made again, and use servers that
        run on this machine."""
        workspace = self.limits.workspace
        outputs, caches = writable_places(workspace, default_tables().ephemeral)
        names = "|".join(re.escape(c) for c in caches)
        places = [f"(subpath {self._quoted(f'{workspace}/{p}')})" for p in outputs]
        # `uv run` locks the environment. The file stays empty.
        places += [f"(literal {self._quoted(f'{workspace}/{d}/.lock')})" for d in (".venv", "venv")]
        if caches:
            # pytest makes its cache under another name and renames it.
            pattern = rf'#"/({names}|pytest-cache-files-[^/]*)(/|$)"'
            within = f"(subpath {self._quoted(workspace)})"
            places.append(f"(require-all {within} (regex {pattern}))")
        return [
            f"(allow file-write* (subpath {self._quoted(self.limits.tmp)}) {' '.join(places)})",
            "(allow ipc-posix-shm*)",
            '(allow network-bind network-inbound (local ip "localhost:*"))',
            '(allow network-outbound (remote ip "localhost:*"))',
            f"(allow network* (subpath {self._quoted(self.limits.tmp)}))",
        ]

    def trial_profile(self, tag: str, *, check: bool = False) -> str:
        """Read allowed files and start programs, and nothing else. Denials are logged with `tag`."""
        limits = self.limits
        logged = f'(with message "{tag}")'

        hidden = " ".join(
            [
                *(f"(literal {self._quoted(p)})" for p in limits.unreadable),
                *(f"(subpath {self._quoted(p)})" for p in limits.logins),
            ]
        )
        pinned = " ".join(
            f"(literal {self._quoted(p)})"
            for p in dict.fromkeys((*limits.unreadable, *_credential_ancestors(limits)))
        )
        special = " ".join(f"(literal {self._quoted(p)})" for p in self._special_programs())
        # Harmless macOS CoreFoundation, `/usr/bin/java` launcher probes, and editable `.pth`
        # dirs of the harness's own venv that remain denied (never allowed) without logging
        # false denials during read-only trials.
        home_library = (
            f"(literal {self._quoted(f'{limits.home}/Library')}) "
            f"(subpath {self._quoted(f'{limits.home}/Library/Java')}) "
            if limits.home
            else ""
        )
        pth_ignored = " ".join(
            f"(subpath {self._quoted(p)})"
            for p in _harness_pth_dirs()
            if p != limits.workspace
            and not p.startswith(limits.workspace.rstrip("/") + "/")
            and p not in limits.read_roots
        )
        trial_ignored_reads = (
            f"(deny file-read* {home_library}"
            f"{pth_ignored + ' ' if pth_ignored else ''}"
            '(literal "/Library/Internet Plug-Ins") '
            '(subpath "/Library/Internet Plug-Ins/JavaAppletPlugin.plugin") '
            r'(regex #"^/Users/[^/]+/Library/Preferences/(ByHost/)?\.GlobalPreferences") '
            "(with no-log))"
        )
        return "\n".join(
            [
                "(version 1)",
                f"(deny default {logged})",
                "(allow process-fork process-exec* process-info*)",
                f"(deny process-exec* {special} {logged})",
                "(allow sysctl-read system-info system-fcntl system-socket)",
                "(allow ipc-posix-sem ipc-posix-shm-read*)",
                # `du` turns off downloads from iCloud for itself.
                '(allow sysctl-write (sysctl-name "vfs.nspace.prevent_materialization"))',
                # A question in the form of a write: whether this machine runs programs for a
                # processor. The launcher of Java finds no JDK without the answer.
                '(allow sysctl-write (sysctl-name "kern.grade_cputype"))',
                "(allow signal (target same-sandbox))",
                f"(allow mach-lookup {_names(_SERVICES)})",
                f"(deny mach-lookup {_names(_TRIAL_IGNORED)} (with no-log))",
                trial_ignored_reads,
                *self._read_allow_rules(limits),
                f"(allow file-write* (subpath {self._quoted(limits.tmp)}))",
                '(allow file-write* file-ioctl (regex #"^/dev/(null|zero|tty|dtracehelper)$"))',
                '(allow file-write* (regex #"^/dev/(fd/|stdout$|stderr$)"))',
                *_HERE_DOCUMENTS,
                *(self._check_rules() if check else []),
                *self._path_rules(replace(limits, read_only_workspace=True), logged),
                *self._prepared(limits),
                *(
                    [f"(deny file-read-data file-write* file-link {hidden} {logged})"]
                    if hidden
                    else []
                ),
                *([f"(deny file-write-unlink {pinned} {logged})"] if pinned else []),
            ]
        )

    def wrap_trial(self, command: str, tag: str, *, check: bool = False) -> str:
        return shlex.join(
            [
                *_environment(self.limits, self.tmpdir),
                *_java_options(self.limits.tmp),
                # Both write only to be faster the next time.
                "GIT_OPTIONAL_LOCKS=0",
                "PYTHONDONTWRITEBYTECODE=1",
                SEATBELT,
                "-p",
                self.trial_profile(tag, check=check),
                "/bin/sh",
                "-c",
                command,
            ]
        )


class Bubblewrap:
    name = "bwrap"
    # With processes and a loopback of its own, a command sees none of the machine's, and
    # `ps` does not even fail.
    unsandboxed: tuple[str, ...] = ("ps", "pgrep", "lsof", LOCAL_CURL)
    routes = True  # through a socket, with `forwarder`
    own_loopback = True
    tmpdir = "/tmp"

    def __init__(self, limits: Limits, denied_file: str = "", *, local_curl: bool = False) -> None:
        self.limits = limits
        if local_curl:  # it can use `runtime.local`
            self.unsandboxed = tuple(k for k in self.unsandboxed if k != LOCAL_CURL)
        # An empty file without any permission, put in place of what cannot be read.
        self.denied_file = denied_file

    def arguments(self, readable: frozenset[str] = frozenset()) -> list[str]:
        limits = self.limits
        out = ["bwrap", "--die-with-parent", "--unshare-pid", "--unshare-ipc", "--cap-drop", "ALL"]
        # Without the terminal of the harness, into which a command could type.
        out.append("--new-session")
        if not limits.network:
            out.append("--unshare-net")
        # Explicit minimal OS runtime mounts (no `--ro-bind / /`).
        mounted_os: list[str] = []
        for path in _LINUX_OS_PATHS:
            if os.path.islink(path):
                out += ["--symlink", os.readlink(path), path]
            elif os.path.exists(path):
                out += ["--ro-bind", path, path]
                mounted_os.append(path)
        out += ["--dev", "/dev", "--proc", "/proc"]
        etc_entries = (
            (*_LINUX_ETC_READ_ONLY, "/etc/resolv.conf") if limits.network else _LINUX_ETC_READ_ONLY
        )
        for path in etc_entries:
            if os.path.exists(path):
                out += ["--ro-bind", path, path]
        if limits.home and limits.home != "/":
            # Private empty `$HOME`; only explicitly allowed toolchain subdirs and the workspace
            # (if inside `$HOME`) are mounted underneath it. Other users' homes do not exist.
            out += ["--tmpfs", limits.home]
        # Private `/tmp`: host `/tmp` is never shared. The workspace may itself live below `/tmp`,
        # so mounting `/tmp` before the workspace keeps the workspace visible on top.
        out += ["--bind", limits.tmp, "/tmp"]
        read_roots = list(limits.read_roots)
        if limits.routed:
            # Ensure the harness's gateway forwarder script and its Python runtime are readable.
            for helper_root in (
                os.path.dirname(os.path.realpath(forwarder.__file__)),
                os.path.realpath(sys.prefix),
                os.path.realpath(sys.base_prefix),
            ):
                if helper_root not in read_roots:
                    read_roots.append(helper_root)
        for root in dict.fromkeys(read_roots):
            if root in ("", "/", "/tmp", limits.workspace):
                continue
            if any(root == m or root.startswith(m + "/") for m in mounted_os):
                continue
            if os.path.exists(root):
                out += ["--ro-bind", root, root]
        closed = limits.read_only_workspace or limits.only is not None
        workspace = "--ro-bind" if closed else "--bind"
        if limits.overlay:
            changes = [f"{limits.overlay}/upper", f"{limits.overlay}/work"]
            out += ["--overlay-src", limits.workspace, "--overlay", *changes, limits.workspace]
        else:
            out += [workspace, limits.workspace, limits.workspace]
        if not closed:
            for extra in limits.extra_writable:
                if extra and os.path.exists(extra):
                    out += ["--bind", extra, extra]
            if limits.cache_dir and os.path.exists(limits.cache_dir):
                out += ["--bind", limits.cache_dir, limits.cache_dir]
        # From here on, what is mounted over a path that `scope.yaml` closes would open it again.
        rules = limits.path_rules
        out += self._path_mounts(closed)
        for path in limits.stores:
            if os.path.exists(path) and not rules.closes(path):
                out += ["--bind", path, path]
        for path in () if limits.read_only_workspace else limits.only or ():
            if rules.at(path) in (PathAccess.NONE, PathAccess.READ):
                continue
            directory, name = os.path.split(path)
            if name == "__pycache__" and any(Path(directory).glob("*.py")):
                # Python makes it anyway, and `py_compile` fails if it cannot.
                os.makedirs(path, exist_ok=True)
            if os.path.exists(path):  # a file that is not there cannot be made in the sandbox
                out += ["--bind", path, path]
        # A pinned path is written in place, and with an overlay nothing is.
        for path in () if limits.read_only_workspace or limits.overlay else limits.pinned:
            if rules.at(path) in (PathAccess.NONE, PathAccess.READ):
                continue
            out += ["--bind", path, path]  # a mount point cannot be moved
        for path in limits.read_only:
            if rules.at(path) in (PathAccess.NONE, PathAccess.READ):
                continue
            if os.path.exists(path):
                out += ["--ro-bind", path, path]
            elif path == f"{limits.workspace}/.git/hooks":
                # Not there yet: an empty directory in its place, so that it cannot be made.
                out += ["--tmpfs", path, "--remount-ro", path]
        hidden = [p for p in limits.unreadable if p not in readable]
        for path in (*hidden, *limits.sockets):
            # A mount point has to exist; what is not there cannot be read either.
            if os.path.exists(path) and not rules.closes(path):
                out += ["--ro-bind", self.denied_file, path]
        if limits.prepared:
            out += ["--tmpfs", limits.prepared]
        if limits.own_prepared:
            out += ["--ro-bind", limits.own_prepared, limits.own_prepared]
        for path in limits.logins:
            if rules.closes(path):
                continue
            if os.path.isdir(path):
                out += ["--tmpfs", path]
            elif os.path.exists(path):
                out += ["--ro-bind", self.denied_file, path]
        return [*out, "--chdir", limits.workspace]

    def _path_mounts(self, closed: bool) -> list[str]:
        """Mounts for the parts with less access, and for those open again inside of them, from the
        outside in. `closed`: nothing in the workspace can be written."""
        limits = self.limits
        writable = not closed and not limits.overlay
        places = dict(limits.path_rules.exceptions)
        if writable:
            for path in limits.path_rules.parents:  # a mount point cannot be moved
                if limits.path_rules.at(path) == PathAccess.WRITE:
                    places.setdefault(path, PathAccess.WRITE)
        out: list[str] = []
        empty = []
        for path, access in sorted(places.items(), key=lambda p: p[0].count("/")):
            if not os.path.exists(path):
                continue
            if access == PathAccess.WRITE:
                out += ["--bind" if writable else "--ro-bind", path, path]
            elif access == PathAccess.READ:
                out += ["--ro-bind", path, path]
            elif os.path.isdir(path):
                out += ["--tmpfs", path]
                empty.append(path)
            else:
                out += ["--ro-bind", self.denied_file, path]
        for path in empty:
            out += ["--remount-ro", path]
        return out

    def wrap(
        self,
        command: str,
        readable: frozenset[str] = frozenset(),
        *,
        network: bool = False,
        interactive: bool = False,
        localhost: bool = False,
        read_only: bool = False,
        only: tuple[str, ...] | None = None,
        own_prepared: str = "",
        routed: bool = False,
    ) -> str:
        limits = _lifted(self.limits, network, interactive, localhost)
        limits = replace(limits, read_only_workspace=read_only)
        limits = _narrowed(limits, only)
        limits = replace(limits, own_prepared=own_prepared, routed=routed)
        forward = [sys.executable, "-I", "-S", forwarder.__file__]
        return shlex.join(
            [
                *_environment(limits, self.tmpdir),
                *_model_cache(limits),
                *Bubblewrap(limits, self.denied_file).arguments(readable),
                *([*forward, f"{own_prepared}/{SOCKET}", str(FORWARDED_PORT)] if routed else []),
                "/bin/sh",
                "-c",
                command,
            ]
        )

    def wrap_check(self, command: str, overlay: str) -> str:
        """The command line for a check: changes to the workspace go to `overlay`."""
        limits = replace(self.limits, overlay=overlay)
        return Bubblewrap(limits, self.denied_file).wrap(command, interactive=True)


def shell_tmpdir(sandbox: Sandbox | None) -> str | None:
    """The TMPDIR that the sandbox passes to commands."""
    return getattr(sandbox, "tmpdir", None)


def companion_services(sandbox: Sandbox | None) -> tuple[str, ...]:
    """The other containers that commands reach on the network of a container session."""
    return getattr(sandbox, "services", ())


def _works(kind: type[Seatbelt | Bubblewrap]) -> bool:
    """Try the sandbox on an empty command: being installed does not mean that it may run
    (nested sandboxes on macOS, restricted user namespaces on Linux)."""
    with tempfile.TemporaryDirectory(prefix="harness-probe-") as directory:
        root = os.path.realpath(directory)
        denied = _denied_file(root)
        os.mkdir(f"{root}/ws")
        os.mkdir(f"{root}/tmp")
        sandbox = kind(Limits(workspace=f"{root}/ws", tmp=f"{root}/tmp"), denied)
        try:
            done = subprocess.run(
                ["/bin/sh", "-c", sandbox.wrap("echo works")],
                cwd=f"{root}/ws",
                capture_output=True,
                stdin=subprocess.DEVNULL,
                text=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return done.returncode == 0 and done.stdout == "works\n"


def _denied_file(directory: str) -> str:
    path = Path(directory) / "denied"
    path.touch()
    path.chmod(0)
    return str(path)


@cache
def available_sandbox() -> type[Seatbelt | Bubblewrap] | None:
    """The sandbox that works on this machine, tried once per process."""
    if sys.platform == "darwin":
        kind: type[Seatbelt | Bubblewrap] = Seatbelt
        installed = os.path.exists(SEATBELT)
    else:
        kind = Bubblewrap
        installed = shutil.which("bwrap") is not None
    return kind if installed and _works(kind) else None


@cache
def can_try() -> bool:
    """Whether commands can be tried read-only here: the sandbox is Seatbelt, and its denials
    can be followed in the system's log, which only an administrator may read."""
    if available_sandbox() is not Seatbelt:
        return False
    with tempfile.TemporaryDirectory(prefix="harness-probe-") as directory:
        sandbox = make_sandbox(directory)
        if sandbox is None:
            return False
        shell = SandboxedShellBackend(root_dir=directory, sandbox=sandbox, inherit_env=True)
        outcomes = []
        for command in ("echo works | cat", "touch made 2>/dev/null | cat"):
            trial = Trial()
            with shell_access(ShellAccess(trial=trial)):
                output = shell.execute(command).output
            outcomes.append((trial.clean, bool(trial.denied), output.strip() == "works"))
        return outcomes == [(True, False, True), (False, True, False)]


@cache
def can_check() -> bool:
    """Whether tests and linters can be run here so that everything they write is known and only
    caches and build output stay: Seatbelt with its log, or a `bwrap` with overlays (0.11)."""
    kind = available_sandbox()
    if kind is None or (kind is Seatbelt and not can_try()):
        return False
    with tempfile.TemporaryDirectory(prefix="harness-probe-") as directory:
        workspace = Path(os.path.realpath(directory)) / "ws"
        workspace.mkdir()
        sandbox = make_sandbox(workspace)
        if sandbox is None:
            return False
        shell = SandboxedShellBackend(root_dir=workspace, sandbox=sandbox, inherit_env=True)
        outcomes = []
        for name in (".ruff_cache", "made"):
            trial = Trial(check=True)
            with shell_access(ShellAccess(trial=trial)):
                output = shell.execute(f"mkdir {name} 2>/dev/null; echo works").output
            made = (workspace / name).exists()
            outcomes.append((trial.clean, made, trial.clean and output.strip() != "works"))
        return outcomes == [(True, True, False), (False, False, False)]


def _credential_ancestors(limits: Limits) -> Iterator[str]:
    workspace = Path(limits.workspace)
    for path in (*limits.unreadable, *limits.logins):
        parents = Path(path).parents
        if workspace in parents:
            for parent in parents:
                yield str(parent)
                if parent == workspace:
                    break


def _git_limits(workspace: str) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """What stays read-only and what cannot be moved in a `.git` that is otherwise writable.

    Hooks, and programs named in the configuration, run the next time the user calls git,
    outside the sandbox. A workspace that is no repository yet has no limits, so that
    `git init` works.
    """
    git = Path(workspace) / ".git"
    if git.is_file():
        return (str(git),), ()  # a worktree: the file says where the repository is
    if not git.is_dir():
        return (), ()
    # `commondir` would have git take both from another directory.
    names = ("hooks", "config", "config.worktree", "commondir")
    paths = [git / name for name in names]
    paths += [p for name in ("hooks", "config") for p in git.glob(f"modules/**/{name}")]
    return tuple(str(p) for p in paths), (str(git),)


def _offer_package_managers(target: str) -> None:
    """Show corepack the versions of pnpm and yarn that it has downloaded. The cache of a sandbox is
    empty, and `pnpm` would fetch its latest version, whatever is installed."""
    source = os.environ.get("COREPACK_HOME") or os.path.join(
        os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "node/corepack"
    )
    try:
        versions = [v for v in Path(source, "v1").glob("*/*") if v.is_dir()]
        for version in versions:
            link = Path(target, "v1", version.parent.name, version.name)
            link.parent.mkdir(parents=True, exist_ok=True)
            link.symlink_to(version.resolve())
        chosen = Path(source, "lastKnownGood.json")
        if versions and chosen.is_file():
            shutil.copyfile(chosen, Path(target, chosen.name))
    except OSError:
        pass  # then it is as in an empty cache


def _env_tool_read_roots() -> tuple[str, ...]:
    """Safe read-only subpaths of env-overridden tool stores (Cargo, Gradle, HF cache, corepack)."""
    roots: list[str] = []
    if cargo_home := os.environ.get("CARGO_HOME"):
        base = Path(os.path.expanduser(cargo_home))
        for sub in ("bin", "registry", "git", "config.toml", "config"):
            candidate = base / sub
            if candidate.exists():
                roots.append(os.path.realpath(candidate))
    if gradle_home := os.environ.get("GRADLE_USER_HOME"):
        base = Path(os.path.expanduser(gradle_home))
        for sub in ("wrapper/dists", "jdks", "caches/modules-2"):
            candidate = base / sub
            if candidate.exists():
                roots.append(os.path.realpath(candidate))
    cache_home = os.environ.get("XDG_CACHE_HOME")
    if cache_home:
        for sub in ("huggingface/hub", "node/corepack"):
            candidate = Path(os.path.expanduser(cache_home)) / sub
            if candidate.exists():
                roots.append(os.path.realpath(candidate))
    if corepack_home := os.environ.get("COREPACK_HOME"):
        candidate = Path(os.path.expanduser(corepack_home))
        if candidate.exists():
            roots.append(os.path.realpath(candidate))
    return tuple(dict.fromkeys(roots))


def make_sandbox(
    workspace: str | Path,
    *,
    unreadable: tuple[str, ...] = (),
    credentials: tuple[str, ...] = (),
    logins: tuple[str, ...] | None = None,
    read_only: tuple[str, ...] = (),
    network: bool = False,
    git_writable: bool = True,
    path: str = "",
    extra_writable: tuple[str, ...] = (),
    cache_dir: str = "",
    scope_read_roots: tuple[str, ...] = (),
    read_roots: tuple[str, ...] | None = None,
    dropped_path: tuple[str, ...] = (),
    path_rules: PathRules = NO_PATH_RULES,
) -> Sandbox | None:
    """A sandbox for commands in `workspace`, or None if this machine has none that works.

    `git_writable` is for the orchestrator, and leaves out the hooks and the configuration;
    a subagent's sandbox cannot write to `.git` at all. `logins` are those of the default
    policy (`credentials` in `commands.yaml`) if not given. `path` is where commands find `curl`,
    if it is not the `PATH` of the harness.
    """
    kind = available_sandbox()
    if kind is None:
        return None
    # Removed when the sandbox object is.
    holder = tempfile.TemporaryDirectory(prefix="harness-", ignore_cleanup_errors=True)
    root = os.path.realpath(holder.name)
    tmp_holder: tempfile.TemporaryDirectory[str] | None = None
    if kind is Seatbelt and os.path.isdir("/private/tmp"):
        try:
            tmp_holder = tempfile.TemporaryDirectory(
                prefix="harness-", dir="/private/tmp", ignore_cleanup_errors=True
            )
            os.chmod(tmp_holder.name, 0o700)
            tmp = os.path.realpath(tmp_holder.name)
        except OSError:
            tmp = f"{root}/tmp"
            os.mkdir(tmp)
    else:
        tmp = f"{root}/tmp"
        os.mkdir(tmp)
    prepared = f"{root}/prepared"
    os.mkdir(prepared)
    _offer_package_managers(f"{tmp}/cache/node/corepack")
    workspace = os.path.realpath(workspace)
    if logins is None:
        logins = default_tables().credentials.logins
    if git_writable:
        git_read_only, pinned = _git_limits(workspace)
        read_only = (*read_only, *git_read_only)
    else:
        read_only, pinned = (*read_only, f"{workspace}/.git"), ()
    sockets = [*_SOCKETS, *(str(Path.home() / s) for s in _USER_SOCKETS)]
    fixed = tuple(dict.fromkeys(os.path.realpath(p) for p in unreadable))
    resolved_extra = tuple(dict.fromkeys(os.path.realpath(p) for p in extra_writable))
    resolved_cache = ""
    if cache_dir:
        os.makedirs(cache_dir, exist_ok=True)
        resolved_cache = os.path.realpath(cache_dir)
    effective_path = path or os.environ.get("PATH", "")
    if read_roots is None:
        extra_bins = [sys.executable]
        for venv_py in (f"{workspace}/.venv/bin/python3", f"{workspace}/.venv/bin/python"):
            if os.path.lexists(venv_py):
                extra_bins.append(venv_py)
        inventory = discover_toolchains(
            workspace=workspace,
            path=effective_path,
            scope_read_roots=scope_read_roots,
            logins=logins,
            extra_binaries=tuple(extra_bins),
        )
        effective_read_roots = tuple(
            dict.fromkeys((*inventory.read_roots, *_env_tool_read_roots()))
        )
        effective_dropped = dropped_path or inventory.dropped_path
    else:
        effective_read_roots = tuple(
            dict.fromkeys((*(os.path.realpath(r) for r in read_roots), *_env_tool_read_roots()))
        )
        effective_dropped = dropped_path
    limits = Limits(
        workspace=workspace,
        tmp=tmp,
        unreadable=tuple(dict.fromkeys((*fixed, *(os.path.realpath(p) for p in credentials)))),
        fixed_unreadable=fixed,
        read_only=tuple(dict.fromkeys(os.path.realpath(p) for p in read_only)),
        pinned=pinned,
        logins=tuple(os.path.realpath(os.path.expanduser(p)) for p in logins),
        read_roots=effective_read_roots,
        dropped_path=effective_dropped,
        home=os.path.realpath(Path.home()),
        sockets=tuple(dict.fromkeys(os.path.realpath(s) for s in sockets)),
        network=network,
        prepared=prepared,
        extra_writable=resolved_extra,
        cache_dir=resolved_cache,
        path_rules=path_rules,
    )
    denied = _denied_file(root)
    if kind is Bubblewrap:
        local = fits(prepared) and curl_takes_socket(effective_path, workspace)
        sandbox: Seatbelt | Bubblewrap = Bubblewrap(limits, denied, local_curl=local)
    else:
        sandbox = kind(limits, denied)
    sandbox.holder = holder  # type: ignore[union-attr]
    sandbox.tmp_holder = tmp_holder  # type: ignore[union-attr]
    return sandbox


# --- the shell -----------------------------------------------------------------------------


@dataclass(frozen=True)
class CargoUse:
    """The projects for which a command starts Cargo."""

    projects: tuple[Project, ...]
    # Whether it can run a second time.
    repeatable: bool = False
    # Whether it says itself which packages the project needs (`cargo add`).
    changes: bool = False


@dataclass(frozen=True)
class ShellAccess:
    """What the permission decision for one command says about the sandbox."""

    # Run outside: the user approved it, or an interactive mode allows it.
    outside: bool = False
    discovery: WorkspaceDiscovery | None = None
    # Credential files the command reads without showing their values.
    readable: frozenset[str] = frozenset()
    # Inside, with the network, or with the credential files of the workspace.
    network: bool = False
    credentials: bool = False
    # Inside, with a route to package registries, and what the user allowed beyond the lists. What
    # the gateway refused is added to `refused`. Without a gateway this is the network.
    registries: bool = False
    reach: frozenset[Reach] = frozenset()
    refused: set[Reach] = field(default_factory=set)
    # Inside, for code of an interactive session: /tmp can be written, servers on this machine
    # can be reached, and the agent can ask for more. What the command seems to have lacked is added to `blocked`.
    interactive: bool = False
    # Inside, for a known read: servers on this machine.
    localhost: bool = False
    # The ports of this machine that `curl` in the line names. Where a command has a loopback of
    # its own, `curl` reaches these through a proxy (`runtime.local`).
    ports: frozenset[int] = frozenset()
    blocked: set[str] | None = None
    # Inside, for scripts whose text was accepted: without what they cannot need (`_HARDENED`),
    # and if they only read, without writing to the workspace.
    hardened: bool = False
    read_only: bool = False
    # Inside, for a subagent: the only paths of the workspace that can be written.
    only: tuple[str, ...] | None = None
    # Read-only, and stopped at the first thing that is denied. The outcome is put here.
    trial: Trial | None = None
    # With `registries`: what to load for Cargo first.
    cargo: CargoUse | None = None


# Python does not look for modules in the current directory (from 3.11 on), and Node makes no code
# from strings: `x[key][key]` can give `Function`, which the analysis of a script does not see.
_HARDENED = (
    "export PYTHONSAFEPATH=1 "
    'NODE_OPTIONS="${NODE_OPTIONS:+$NODE_OPTIONS }--disallow-code-generation-from-strings"\n'
)

_INSIDE = ShellAccess()
_ACCESS: ContextVar[ShellAccess] = ContextVar("shell_access", default=_INSIDE)


@contextmanager
def shell_access(access: ShellAccess) -> Iterator[None]:
    """Set the access of the command that runs in this context."""
    token = _ACCESS.set(access)
    try:
        yield
    finally:
        _ACCESS.reset(token)


def _hardened(command: str) -> str:
    text = isinstance(command, str) and bool(command)
    return _HARDENED + command if text and _ACCESS.get().hardened else command


_DENIED = r"Operation not permitted|Permission denied|\bEPERM\b|\bEACCES\b|PermissionError"
_BLOCKED = re.compile(rf"{_DENIED}|Read-only file system|Directory nonexistent", re.IGNORECASE)
_MISSING_HOST_PATH = re.compile(
    r"(?:No such file or directory|FileNotFoundError)[^\n'\"]*['\"](/[^'\"\n]+)['\"]"
    r"|['\"](/[^'\"\n]+)['\"]:\s*(?:No such file or directory|Directory nonexistent)",
    re.IGNORECASE,
)
# On an overlay a directory of the workspace cannot be renamed, only copied.
_NOT_MOVED = re.compile(r"\bEXDEV\b|cross-device link", re.IGNORECASE)
# `huggingface_hub`, which is told not to try (`_model_cache`).
_HUB_OFFLINE = r"\bOfflineModeIsEnabled\b|outgoing traffic has been disabled"
# How programs report that they have no network. A guess: programs word it as they like.
_NO_NETWORK = re.compile(
    rf"{_HUB_OFFLINE}|"
    r"Could not resolve|Couldn't connect to server|Failed to connect to|name resolution|"
    r"nodename nor servname|Network is unreachable|failed to lookup address|\bdns error|"
    r"\b(ENOTFOUND|EAI_AGAIN|ENETUNREACH)\b|\b(connect|listen|bind) (EPERM|EACCES)\b|"
    r"\bUnknownHostException\b|"
    # Cargo has the package or knows its address, and cannot write to its home.
    r"failed to unpack package `|failed to clone into: |"
    r"Failed to establish a new connection|not permitted \(while attempting to bind|"
    r"error while attempting to bind [^\n]*not permitted|"
    # Python: the call that failed, then an error that names no file.
    r"\.(connect|bind|sendto)\([^\n]*\n(?:[^\n]*\n){0,3}?[^\n]*PermissionError: \[Errno 1\]",
    re.IGNORECASE,
)


# With a loopback of its own, a command finds nobody at the port of a server that runs outside.
_REFUSED = re.compile(r"Connection refused|ECONNREFUSED|ConnectionRefusedError", re.IGNORECASE)


def _blocked_unmounted_host_path(output: str, limits: Limits) -> bool:
    """In Bubblewrap's explicit mount namespace, accessing an unmounted host path fails with
    ENOENT (`No such file or directory`) rather than EPERM/EROFS. Recognize that when the
    referenced path or its parent exists on the host outside the sandbox's allowed roots."""
    allowed = tuple(
        p.rstrip("/")
        for p in (limits.workspace, limits.tmp, "/tmp", *limits.read_roots, *limits.writable)
        if p
    )
    for match in _MISSING_HOST_PATH.finditer(output):
        raw = match.group(1) or match.group(2) or ""
        if not raw.startswith("/"):
            continue
        norm = os.path.normpath(raw)
        if any(norm == r or norm.startswith(r + "/") for r in allowed):
            continue
        parent = os.path.dirname(norm)
        if os.path.exists(norm) or (parent and parent != "/" and os.path.exists(parent)):
            return True
    return False


def lacking(output: str, *, network: bool, unreadable: tuple[str, ...]) -> set[str]:
    """What a command that failed in the sandbox seems to have needed, by its output."""
    out = set()
    if not network and _NO_NETWORK.search(output):
        out.add(NETWORK)
    names = "|".join(re.escape(name) for name in {os.path.basename(p) for p in unreadable})
    if names:
        name = rf"(?<![\w.-])(?:{names})(?![\w.-])"
        pattern = rf"(?:{_DENIED})[^\n]*{name}|{name}[^\n]*(?:{_DENIED})"
        if re.search(pattern, output, re.IGNORECASE):
            out.add(CREDENTIALS)
    return out


_STOP_COMMAND = re.compile(r"\b(?:pkill|killall|kill)\b")
_NOT_STOPPED = re.compile(r"\b(?:pkill|killall|kill)\b[^\n]*(?:not permitted|No such process)")


def _refusals(route: Route) -> str:
    """For the agent: what the command could not reach, which it may not have said."""
    out = ""
    if route.refused:
        names = ", ".join(sorted({r.host for r in route.refused}))
        out += f"\n[The gateway to the package registries did not let this command reach {names}.]"
    if route.denied:
        what = ", ".join(sorted(route.denied))
        out += f"\n[The gateway only lets commands read. It refused: {what}.]"
    return out


def _discard(overlay: str) -> None:
    # The kernel leaves a directory in `work` that nobody may enter.
    for directory, names, _ in os.walk(overlay):
        for name in names:
            path = os.path.join(directory, name)
            if not os.path.islink(path):
                os.chmod(path, 0o700)
    shutil.rmtree(overlay, ignore_errors=True)


class PlainShellBackend(NativeFiles):
    """The local shell without a sandbox. What scripts are run without still applies."""

    def _execute(self, command: str, **kwargs: Any) -> ExecuteResponse:
        return super()._execute(_hardened(command), **kwargs)


class SandboxedShellBackend(NativeFiles):
    """The local shell backend with every command in a sandbox."""

    def __init__(
        self,
        *args: Any,
        sandbox: Sandbox,
        registries: Registries | None = None,
        discover: Callable[[], WorkspaceDiscovery] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.sandbox = sandbox
        self.registries = registries
        self.discover = discover

    @property
    def sandboxed(self) -> bool:
        return True

    def _try(
        self, command: str, trial: Trial, *, timeout: int | None = None, cancellation_event=None
    ) -> ExecuteResponse:
        """Run the command read-only. Its result counts only if `trial.clean` is set, which
        takes proof that the log was followed to the end."""
        no_result = ExecuteResponse(output="", exit_code=1, truncated=False)
        if trial.check:
            # As in the run after a yes. `Prepared()`: a check has no route to the registries.
            with self._homes(command, ShellAccess(interactive=True), Prepared()) as settings:
                command = settings + command
        if trial.check and isinstance(self.sandbox, Bubblewrap):
            return self._check(
                command, trial, timeout=timeout, cancellation_event=cancellation_event
            )
        if not isinstance(self.sandbox, Seatbelt):
            trial.problem = "it cannot be tried on this machine"
            return no_result
        seconds = min(timeout or TRIAL_SECONDS, TRIAL_SECONDS)
        if trial.check:
            seconds = timeout or self._default_timeout
        probe_dir = (
            os.path.dirname(self.sandbox.limits.prepared)
            if self.sandbox.limits.prepared
            else self.sandbox.limits.tmp
        )
        try:
            with DenialLog(probe_dir, seconds) as log:
                if not log.reaches(3):
                    trial.problem = "the system's log could not be followed"
                    return no_result
                stop = StopSignal(cancellation_event, log)
                try:
                    response = super()._execute(
                        self.sandbox.wrap_trial(command, log.tag, check=trial.check),
                        timeout=seconds,
                        cancellation_event=stop,
                    )
                except _CommandCancelled:
                    if stop.cancelled:
                        raise
                    response = no_result
                followed = log.reaches(3)
                trial.denied = list(dict.fromkeys(describe_denial(m) for m in log.denied))
        except (OSError, subprocess.SubprocessError) as error:
            trial.problem = f"it could not be tried ({type(error).__name__})"
            return no_result
        if trial.denied:
            return no_result
        if trial.check:
            trial.problem = self._missed(response.output)
            if not trial.problem and not followed:
                trial.problem = "the system's log could not be followed"
            trial.clean = not trial.problem
        elif response.exit_code == 124:
            trial.problem = f"it did not finish in {seconds} seconds"
        elif _BLOCKED.search(response.output):
            trial.problem = "something in it was not permitted"
        elif not followed:
            trial.problem = "the system's log could not be followed"
        else:
            trial.clean = True
        return response

    def _missed(self, output: str) -> str:
        """What a check lacked, by its output: then its result is not the one it would have."""
        limits = self.sandbox.limits
        needs = lacking(output, network=False, unreadable=limits.unreadable)
        if needs:
            return f"it seems to need {describe_access(needs)}"
        if self.sandbox.own_loopback and _REFUSED.search(output):
            return "it did not reach a server on this machine"
        if _BLOCKED.search(output) or _NOT_MOVED.search(output):
            return "something in it was not permitted"
        return ""

    def _check(
        self, command: str, trial: Trial, *, timeout: int | None, cancellation_event
    ) -> ExecuteResponse:
        """Run the command on an overlay of the workspace, and keep its changes only if all of them
        are to caches and build output."""
        limits = self.sandbox.limits
        no_result = ExecuteResponse(output="", exit_code=1, truncated=False)
        overlay_parent = (
            os.path.dirname(limits.prepared) if limits.prepared else os.path.dirname(limits.tmp)
        )
        overlay = tempfile.mkdtemp(prefix="check-", dir=overlay_parent)
        upper = f"{overlay}/upper"
        try:
            os.mkdir(upper)
            os.mkdir(f"{overlay}/work")
            response = super()._execute(
                self.sandbox.wrap_check(command, overlay),
                timeout=timeout,
                cancellation_event=cancellation_event,
            )
            paths = changed(upper, limits.workspace)
            zones = fillable(limits.workspace, default_tables().ephemeral, paths)
            trial.denied = [f"it changed `{p}`" for p in paths if p not in zones]
            if trial.denied:
                return no_result
            trial.problem = self._missed(response.output)
            if trial.problem:
                return no_result
            keep(upper, limits.workspace, set(zones.values()))
        except (OSError, subprocess.SubprocessError) as error:
            trial.problem = f"it could not be tried ({type(error).__name__})"
            return no_result
        finally:
            _discard(overlay)
        trial.clean = True
        return response

    @staticmethod
    def _stop_note(command: str, response: ExecuteResponse) -> str | None:
        if not _STOP_COMMAND.search(command):
            return None
        if _NOT_STOPPED.search(response.output):
            return (
                "In the sandbox a command can only stop programs that it started itself. To stop "
                "one from an earlier command, call `pkill` or `kill` with nothing else in the "
                "command line."
            )
        if response.exit_code == 143 and "pkill" in command:
            return (
                "Exit code 143: the pattern of `pkill -f` also matched the shell of this command "
                "line, which contains it. What came after `pkill` did not run."
            )
        return None

    # Not `execute`: overriding that turns off the cancellation of a running command.
    def _execute(self, command: str, **kwargs: Any) -> ExecuteResponse:
        access = _ACCESS.get()
        if not isinstance(command, str) or not command or access.outside:
            return super()._execute(_hardened(command), **kwargs)
        discovery = access.discovery or (self.discover() if self.discover is not None else None)
        if discovery is not None and not discovery.complete:
            return ExecuteResponse(
                output="Not run: workspace credential discovery was incomplete.",
                exit_code=1,
                truncated=False,
            )
        # Keep the refreshed limits local to this command, including checks and Cargo fetches.
        backend = copy.copy(self)
        backend.sandbox = copy.copy(self.sandbox)
        if discovery is not None:
            limits = self.sandbox.limits
            fixed = limits.fixed_unreadable
            if fixed is None:
                fixed = limits.unreadable
            backend.sandbox.limits = replace(
                limits,
                unreadable=tuple(
                    dict.fromkeys(
                        (*fixed, *(os.path.realpath(p) for p in discovery.credentials.paths))
                    )
                ),
            )
        return backend._execute_confined(command, replace(access, discovery=discovery), **kwargs)

    def _execute_confined(
        self, command: str, access: ShellAccess, **kwargs: Any
    ) -> ExecuteResponse:
        if access.trial is not None:
            return self._try(command, access.trial, **kwargs)
        if access.registries and (self.registries is None or not self.sandbox.routes):
            access = replace(access, registries=False, network=True)
        try:
            with self._prepare(access) as prepared:
                if prepared.unreadable:
                    limits = self.sandbox.limits
                    self.sandbox.limits = replace(
                        limits,
                        unreadable=tuple(
                            dict.fromkeys((*limits.unreadable, *sorted(prepared.unreadable)))
                        ),
                    )
                loads = prepared.route is not None and access.cargo is not None
                if loads and not has_home(self.sandbox.limits.tmp):
                    return self._run_cargo(command, access, prepared, **kwargs)
                return self._run(command, access, prepared, **kwargs)
        except SettingsError as error:
            return ExecuteResponse(
                output=f"Not run: {error}. Without it the command could ask another registry.",
                exit_code=1,
                truncated=False,
            )

    def _prepare(self, access: ShellAccess):
        if self.registries is None or not self.sandbox.limits.prepared:
            return nullcontext(Prepared())
        return self.registries.prepare(
            self.sandbox.limits.prepared,
            routed=access.registries,
            reach=access.reach,
            own_loopback=self.sandbox.own_loopback,
            project_files=access.discovery.registry_projects if access.discovery else None,
        )

    def _run_cargo(
        self, command: str, access: ShellAccess, prepared: Prepared, **kwargs: Any
    ) -> ExecuteResponse:
        """Load the packages into the user's `~/.cargo` in a step of its own, and run the command
        with that closed. If packages are missing after that, because the command itself changes the
        project or builds for another platform, do it again for all platforms. The last resort is
        a home of the session."""
        assert access.cargo is not None
        for every in (False, True):
            for project in access.cargo.projects:
                self._fetch(project, access, prepared, every=every, **kwargs)
            access.refused.clear()
            prepared.route.refused.clear()
            response = self._run(command, access, prepared, own_cargo=False, **kwargs)
            if access.refused or not is_closed(response.output, self._env):
                return response
            if not access.cargo.repeatable:
                break
            if access.blocked is not None:
                access.blocked.clear()
        limits = self.sandbox.limits
        if access.cargo.repeatable and access.cargo.changes:
            # `cargo add --git` loads the repository to look at it. The next build finds it named.
            manifest = access.cargo.projects[0].manifest
            home = index_settings(limits.tmp, manifest, self._env)
            return self._run(home + command, access, prepared, own_cargo=False, **kwargs)
        if access.cargo.repeatable:
            return self._run(command, access, prepared, **kwargs)
        # For the next command.
        cargo_settings(limits.tmp, limits.tmp, limits.workspace, self._env, make=True)
        return response

    def _fetch(
        self, project: Project, access: ShellAccess, prepared: Prepared, *, every: bool, **kwargs
    ) -> None:
        """Load the packages of a project. What goes wrong here goes wrong in the command as well,
        which says so."""
        limits = self.sandbox.limits
        opened = copy.copy(self.sandbox)
        try:
            opened.limits = replace(limits, stores=stores(self._env))
        except OSError:
            return
        # Whatever a command of the agent can write.
        closed = (limits.workspace, limits.tmp, "/tmp")
        text = fetch_command(project, self._env, closed, every=every)
        wrapped = opened.wrap(
            prepared.prefix + text,
            localhost=True,
            read_only=True,
            own_prepared=prepared.directory,
            routed=True,
        )
        response = super()._execute(wrapped, **kwargs)
        if not response.exit_code or project.locked or not is_stale(response.output):
            return
        update = lock_command(project, limits.tmp, self._env)
        response = super()._execute(
            self.sandbox.wrap(
                prepared.prefix + update,
                interactive=True,
                own_prepared=prepared.directory,
                routed=True,
            ),
            **kwargs,
        )
        if not response.exit_code:
            super()._execute(wrapped, **kwargs)

    @contextmanager
    def _homes(
        self, command: str, access: ShellAccess, prepared: Prepared, own_cargo: bool = True
    ) -> Iterator[str]:
        """The shell text that gives Cargo and Gradle a home they can write, if the command may
        start them."""
        limits = self.sandbox.limits
        own_tmp = self.sandbox.own_loopback
        shown_as = "/tmp" if own_tmp else limits.tmp
        downloads = prepared.route is not None or access.network or limits.network
        settings = cargo_settings(
            limits.tmp,
            shown_as,
            limits.workspace,
            self._env,
            make=own_cargo and downloads and uses_cargo(command, limits.workspace),
        )
        if not uses_gradle(command, limits.workspace):
            yield settings
            return
        settings += gradle_settings(limits.tmp, shown_as)
        if prepared.route is None:
            yield settings
            return
        with routed_home(limits.tmp, shown_as, prepared.directory) as home:
            yield settings + home

    def _run(
        self,
        command: str,
        access: ShellAccess,
        prepared: Prepared,
        *,
        own_cargo: bool = True,
        **kwargs: Any,
    ) -> ExecuteResponse:
        with (
            self._homes(command, access, prepared, own_cargo) as settings,
            self._local(access, prepared) as local,
        ):
            response = self._run_with(settings, command, access, prepared, local, **kwargs)
        if local is None or not local.silent:
            return response
        # `curl` says that a proxy failed, which the agent does not know about.
        ports = ", ".join(str(p) for p in sorted(local.silent))
        note = f"[No server on this machine answered on port {ports}.]"
        return replace(response, output=f"{response.output}\n{note}")

    def _local(self, access: ShellAccess, prepared: Prepared):
        """The way for `curl` to servers on this machine, where the command does not see them."""
        sandbox = self.sandbox
        wanted = access.ports and sandbox.own_loopback and LOCAL_CURL not in sandbox.unsandboxed
        # With the gateway or the network `curl` has another way, and only one can be set.
        other = prepared.route is not None or access.network or sandbox.limits.network
        if not wanted or other:
            return nullcontext()
        return local_route(sandbox.limits.prepared, access.ports, prepared.directory)

    def _run_with(
        self,
        settings: str,
        command: str,
        access: ShellAccess,
        prepared: Prepared,
        local: LocalRoute | None = None,
        **kwargs: Any,
    ) -> ExecuteResponse:
        limits = self.sandbox.limits
        if local is not None:
            settings += local.settings
        # The files in the home directory stay closed.
        own = tuple(p for p in limits.unreadable if p.startswith(limits.workspace + "/"))
        readable = access.readable | frozenset(own if access.credentials else ())
        wrapped = self.sandbox.wrap(
            settings + prepared.prefix + _hardened(command),
            readable,
            network=access.network,
            interactive=access.interactive,
            localhost=access.localhost,
            read_only=access.read_only,
            only=access.only,
            own_prepared=os.path.dirname(local.socket) if local else prepared.directory,
            routed=prepared.route is not None,
        )
        # `bwrap` cannot keep a file from being made. Git does not make this one in a `.git`
        # directory, so one that is new came from the command.
        redirect = f"{limits.workspace}/.git/commondir"
        absent = redirect in limits.read_only and not os.path.lexists(redirect)
        try:
            response = super()._execute(wrapped, **kwargs)
        finally:
            made = absent and os.path.lexists(redirect)
            if made:
                os.unlink(redirect)
        if made:
            note = "[.git/commondir was removed: commands in the sandbox cannot make it.]"
            response = replace(
                response,
                output=f"{response.output}\n{note}",
                exit_code=response.exit_code or 1,
            )
        if access.interactive and (hint := self._stop_note(command, response)):
            response = replace(response, output=f"{response.output}\n[{hint}]")
        if prepared.route is not None:
            access.refused.update(prepared.route.refused)
            response = replace(response, output=response.output + _refusals(prepared.route))
        # In `npm test | tail` the exit code is that of `tail`.
        if not response.exit_code and not (access.interactive and "|" in command):
            return response
        if response.exit_code:
            escalation = detect_missing_tool(
                command,
                response.output,
                response.exit_code,
                allowed_roots=(limits.workspace, *limits.read_roots),
                dropped_path=limits.dropped_path,
                home=Path(limits.home) if limits.home else None,
            )
            if escalation is not None:
                return replace(response, output=f"{response.output}\n[{escalation.message}]")
        network = limits.network or access.network
        needs = lacking(
            response.output,
            network=network,
            unreadable=tuple(p for p in own if p not in readable),
        )
        if access.blocked is not None:
            access.blocked.update(needs)
        waited = response.exit_code == 124 and not network  # maybe for an answer
        blocked = bool(
            response.exit_code
            and (
                _BLOCKED.search(response.output)
                or (
                    self.sandbox.name == Bubblewrap.name
                    and _blocked_unmounted_host_path(response.output, limits)
                )
            )
        )
        # With a way to the servers of this machine, the note about them is another one.
        own_loopback = self.sandbox.own_loopback and access.interactive and not network
        own_loopback = own_loopback and local is None
        refused = own_loopback and _REFUSED.search(response.output)
        # `bwrap` puts an empty directory there, so the file seems to be missing.
        closed = any(p in response.output for p in limits.logins)
        if not needs and not blocked and not waited and not refused and not closed:
            return response
        on_mac = self.sandbox.name == Seatbelt.name
        where = "the workspace and "
        if access.only is not None:
            where = "the files of the task, caches, build directories that git ignores and "
        note = (
            f"This command ran in a sandbox: it can write only to "
            f"{'' if access.read_only else where}$TMPDIR, "
            + ("macOS services such as the keychain are closed, " if on_mac else "")
            + ("" if access.credentials else "credential files cannot be read, ")
            + f"and the network is {'on' if network else 'off'}"
            + (
                "."
                if network or not access.interactive
                else " except for "
                + ("package registries and " if access.registries else "")
                + (
                    "servers that the command itself starts."
                    if own_loopback
                    else "servers on this machine."
                )
            )
        )
        if limits.path_rules.exceptions:
            what = {PathAccess.NONE: "off limits", PathAccess.READ: "read-only"}
            named = [f"`{p}` is {what[a]}" for p, a in limits.path_rules.exceptions if a in what]
            note += f" In the user's scope.yaml {', '.join(named[:12])}; do not work around that."
        if closed:
            note += " Host login directories are hidden."
        if not network and re.search(_HUB_OFFLINE, response.output):
            note += (
                " Python finds a model here after `hf download REPO` in a command of its own, and "
                "a dataset with `load_dataset(snapshot_download(REPO, repo_type='dataset'))`."
            )
        if access.interactive:
            note += (
                " If it needs more, call `execute` with the argument `access`; the user will be "
                "asked. Do not repeat parts of the command that already took effect."
            )
        return replace(response, output=f"{response.output}\n[{note}]")
