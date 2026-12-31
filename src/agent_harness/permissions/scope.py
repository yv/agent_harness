"""Declarative, user-authored permission scope for agent sessions.

A scope file (`scope.yaml`) states in plain, readable YAML what an agent is allowed to work
with: execution environment and container configuration, filesystem roots and cache strategy,
network host allowlist/denylist, and remote service boundaries (GitHub, Hugging Face, Kubernetes, AWS).

Layering (strictest ceiling wins):
1. Governance scope (`$AGENT_HARNESS_GOVERNANCE_SCOPE` or `/etc/agent-harness/scope.yaml`):
   optional organization/IT ceiling that neither user nor workspace files may widen.
2. User scope (`$XDG_CONFIG_HOME/agent-harness/scope.yaml` or `--scope FILE`):
   user defaults plus optional per-project overrides under `projects:` matched by workspace path.
3. Workspace scope (`<workspace>/.agent-harness/scope.yaml`):
   optional repository file that may only narrow (intersect) the effective scope, never widen it.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shlex
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, Literal

import yaml

from agent_harness.permissions.access import without_timeout
from agent_harness.permissions.classifier import Part
from agent_harness.permissions.effects import Effect
from agent_harness.permissions.paths import PathRules
from agent_harness.permissions.remote import shell_expands
from agent_harness.permissions.repositories import github_origin, parse_repository_policy

SCHEMA_VERSION = 1
ENVIRONMENTS = ("local", "container")
CACHE_MODES = ("session", "workspace", "tool_scoped")
NETWORK_MODES = ("closed", "allowlist")
CONTAINER_RUNTIMES = ("auto", "docker", "podman")
_CONTAINER_SELECTORS = ("image", "compose_file", "devcontainer")
_CONTAINER_NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
_CONTAINER_IMAGE = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_./:@-]*")
_CONTAINER_MEMORY = re.compile(r"[1-9][0-9]{0,18}[bkmg]?")

_HOST_EXACT = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)+")
_HOST_DENY = re.compile(r"(\*\.)?[a-z0-9-]+(\.[a-z0-9-]+)+")
_HTTP_METHOD = re.compile("[!#$%&'*+.^_`|~0-9A-Z-]+")
_SSH_HOST = re.compile(r"([\w.][\w.-]*@)?[A-Za-z0-9][\w.:-]*", re.ASCII)
_REPO_PATTERN = re.compile(r"[\w.*-]+/[\w.*-]+")

# GitHub command prefixes that default to the current workspace repository when no repo is given.
_GITHUB_REPO_IMPLICIT = frozenset(
    {
        "pr",
        "issue",
        "run",
        "workflow",
        "release",
        "label",
        "cache",
        "variable",
        "secret",
        "ruleset",
        "project",
        "repo",
    }
)

# Kubernetes safe read-only verbs eligible for automatic in-scope execution.
_K8S_READ_VERBS = frozenset(
    {
        "logs",
        "get",
        "describe",
        "events",
        "explain",
        "diff",
        "wait",
        "version",
        "api-resources",
        "api-versions",
        "top",
    }
)
_K8S_FORBIDDEN_OPTIONS = frozenset(
    {
        "--kubeconfig",
        "--server",
        "-s",
        "--token",
        "--as",
        "--as-group",
        "--as-uid",
        "--as-user-extra",
        "--kuberc",
        "--client-certificate",
        "--client-key",
        "--username",
        "--password",
        "--tls-server-name",
        "--certificate-authority",
        "--raw",
        "--force",
        "--prune",
        "--overwrite",
    }
)
_K8S_VALUE_OPTIONS = frozenset(
    {
        "--context",
        "--cluster",
        "-n",
        "--namespace",
        "-o",
        "--output",
        "-l",
        "--selector",
        "-f",
        "--filename",
        "-c",
        "--container",
        "--since",
        "--since-time",
        "--tail",
        "--limit-bytes",
        "--request-timeout",
        "-v",
        "--v",
        "--field-selector",
        "--sort-by",
        "--chunk-size",
    }
)

_AWS_FORBIDDEN_OPTIONS = frozenset(
    {"--endpoint-url", "--cli-input-json", "--cli-input-yaml", "--ca-bundle"}
)
_AWS_VALUE_OPTIONS = frozenset(
    {
        "--profile",
        "--region",
        "--output",
        "--query",
        "--color",
        "--cli-read-timeout",
        "--cli-connect-timeout",
        "--cli-binary-format",
    }
)
_AWS_READ_EXACT = frozenset(
    {
        "s3:ls",
        "sts:get-caller-identity",
        "logs:filter-log-events",
        "logs:tail",
        "logs:get-log-events",
        "cloudformation:detect-stack-drift",
        "ec2:describe-instances",
    }
)
_AWS_READ_PREFIXES = ("describe-", "get-", "list-", "head-")
_AWS_UNSAFE_SERVICES = frozenset({"configure", "sso", "login", "logout"})
_AWS_UNSAFE_ACTIONS = frozenset(
    {
        "rm",
        "rb",
        "mv",
        "cp",
        "sync",
        "presign",
        "invoke",
        "start-session",
        "send-command",
        "execute-command",
        "start-automation-execution",
    }
)
_AWS_UNSAFE_PREFIXES = (
    "delete-",
    "terminate-",
    "remove-",
    "purge-",
    "deregister-",
    "revoke-",
    "disable-",
    "reset-",
    "cancel-",
    "batch-delete",
    "put-",
    "create-",
    "update-",
    "modify-",
    "attach-",
    "detach-",
    "associate-",
    "disassociate-",
    "run-",
    "start-",
    "stop-",
    "reboot-",
)


class ScopeError(ValueError):
    """Invalid scope configuration file."""


def governance_scope_file() -> Path:
    """Optional organization/IT governance scope file (hard ceiling)."""
    override = os.environ.get("AGENT_HARNESS_GOVERNANCE_SCOPE")
    if override:
        return Path(override).expanduser()
    return Path("/etc/agent-harness/scope.yaml")


def user_scope_file() -> Path:
    """User's default scope file next to `permissions.yaml`."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "agent-harness" / "scope.yaml"


def project_scope_file(workspace: str | Path) -> Path:
    """Optional workspace-local narrowing scope file."""
    return Path(workspace) / ".agent-harness" / "scope.yaml"


@dataclass(frozen=True)
class FilesystemScope:
    read_roots: tuple[str, ...] = ()
    write_roots: tuple[str, ...] = ()
    cache_mode: str = "session"
    # Parts of the workspace, or of the roots above, with less access. See `permissions.paths`.
    read_only_roots: tuple[str, ...] = ()
    deny_roots: tuple[str, ...] = ()

    def rules(self, workspace: str | Path) -> PathRules:
        return PathRules.build(
            str(workspace),
            read_roots=self.read_roots,
            write_roots=self.write_roots,
            read_only_roots=self.read_only_roots,
            deny_roots=self.deny_roots,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            key: value
            for key, value in asdict(self).items()
            if value or key not in ("read_only_roots", "deny_roots")
        }


@dataclass(frozen=True)
class NetworkHostRule:
    """Optional restrictions for an already allowed host."""

    methods: tuple[str, ...] | None = None
    paths: tuple[str, ...] | None = None

    def permits(self, method: str, path: str) -> bool:
        """Check an HTTP method and an already-decoded origin path."""
        return (self.methods is None or method in self.methods) and (
            self.paths is None or any(_within_path_prefix(path, prefix) for prefix in self.paths)
        )


@dataclass(frozen=True)
class NetworkScope:
    mode: str = "closed"
    hosts: tuple[str, ...] = ()
    deny_hosts: tuple[str, ...] = ()
    governance_deny_hosts: tuple[str, ...] = ()
    rules: Mapping[str, NetworkHostRule] = field(default_factory=dict, hash=False)


@dataclass(frozen=True)
class ContainerLimits:
    memory: str = "4g"
    cpus: float = 2.0
    pids: int = 512
    wall_seconds: int = 3600


# `~` for whoever runs commands in the container.
CONTAINER_HOME = "/tmp/harness-home"


@dataclass(frozen=True)
class ContainerScope:
    runtime: str = "auto"
    image: str | None = None
    compose_file: str | None = None
    devcontainer: str | None = None
    service: str | None = None
    workdir: str = "/workspace"
    limits: ContainerLimits = field(default_factory=ContainerLimits)


@dataclass(frozen=True)
class RepoServiceScope:
    configured: bool = False
    repos: tuple[str, ...] = ()
    allow_read: bool = False
    allow_write: bool = False
    allow_public: bool = False
    governance_forbid_public: bool = False
    governance_repos: tuple[str, ...] = ()


@dataclass(frozen=True)
class KubernetesScope:
    configured: bool = False
    contexts: tuple[str, ...] = ()
    namespaces: tuple[str, ...] = ()
    verbs: tuple[str, ...] = ()
    governance_contexts: tuple[str, ...] = ()
    governance_namespaces: tuple[str, ...] = ()
    governance_verbs: tuple[str, ...] = ()


@dataclass(frozen=True)
class AwsScope:
    configured: bool = False
    profiles: tuple[str, ...] = ()
    regions: tuple[str, ...] = ()
    role_arn: str | None = None
    verbs: tuple[str, ...] = ()
    governance_profiles: tuple[str, ...] = ()
    governance_regions: tuple[str, ...] = ()
    governance_verbs: tuple[str, ...] = ()


SSH_ACCESS = ("deny", "read", "write")


@dataclass(frozen=True)
class SshScope:
    """Access by host, under the name that stands in the `ssh` command."""

    hosts: Mapping[str, str] = field(default_factory=dict, hash=False)


@dataclass(frozen=True)
class ServicesScope:
    github: RepoServiceScope = field(default_factory=RepoServiceScope)
    huggingface: RepoServiceScope = field(default_factory=RepoServiceScope)
    kubernetes: KubernetesScope = field(default_factory=KubernetesScope)
    aws: AwsScope = field(default_factory=AwsScope)
    ssh: SshScope = field(default_factory=SshScope)


@dataclass(frozen=True)
class Scope:
    """Effective permission scope for one workspace."""

    configured: bool = False
    environment: str = "local"
    filesystem: FilesystemScope = field(default_factory=FilesystemScope)
    network: NetworkScope = field(default_factory=NetworkScope)
    services: ServicesScope = field(default_factory=ServicesScope)
    repositories: dict[str, Any] | None = None
    repository_ceilings: tuple[dict[str, Any], ...] = ()
    sources: tuple[str, ...] = ()
    hash: str = ""
    governance_enforced: bool = False
    container: ContainerScope = field(default_factory=ContainerScope)

    def checkout_path(self, path: str) -> str:
        """A path below the workspace's directory in the container, relative to the workspace.
        Any other path, and every path of a local session, stays as it is."""
        if self.environment != "container":
            return path
        workdir = os.path.normpath(self.container.workdir)
        if path != workdir and not path.startswith(workdir + "/"):
            return path
        # With the dot, what follows is not taken for a home directory or an absolute path.
        return "." + path[len(workdir) :]

    def shown_path(self, path: str | Path, workspace: str | Path) -> str:
        """How the agent is told a path on this machine: in a container session, one in the
        workspace is named by where the container has it."""
        if self.environment != "container" or not Path(path).is_relative_to(workspace):
            return str(path)
        return str(PurePosixPath(self.container.workdir, Path(path).relative_to(workspace)))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "configured": self.configured,
            "hash": self.hash,
            "sources": list(self.sources),
            "governance_enforced": self.governance_enforced,
            "environment": self.environment,
            **({"repositories": self.repositories} if self.repositories is not None else {}),
            **(
                {"repository_ceilings": self.repository_ceilings}
                if self.repository_ceilings
                else {}
            ),
            **(
                {"container": asdict(self.container)}
                if self.environment == "container" or self.container != ContainerScope()
                else {}
            ),
            "filesystem": self.filesystem.to_dict(),
            "network": {
                "mode": self.network.mode,
                "hosts": list(self.network.hosts),
                "deny_hosts": list(self.network.deny_hosts),
                **(
                    {
                        "rules": {
                            host: {
                                field: list(values)
                                for field, values in asdict(rule).items()
                                if values is not None
                            }
                            for host, rule in self.network.rules.items()
                        }
                    }
                    if self.network.rules
                    else {}
                ),
            },
            "services": {
                "github": {
                    "configured": self.services.github.configured,
                    "repos": list(self.services.github.repos),
                    "allow_read": self.services.github.allow_read,
                    "allow_write": self.services.github.allow_write,
                    "allow_public": self.services.github.allow_public,
                },
                "huggingface": {
                    "configured": self.services.huggingface.configured,
                    "repos": list(self.services.huggingface.repos),
                    "allow_read": self.services.huggingface.allow_read,
                    "allow_write": self.services.huggingface.allow_write,
                    "allow_public": self.services.huggingface.allow_public,
                },
                "kubernetes": {
                    "configured": self.services.kubernetes.configured,
                    "contexts": list(self.services.kubernetes.contexts),
                    "namespaces": list(self.services.kubernetes.namespaces),
                    "verbs": list(self.services.kubernetes.verbs),
                },
                "aws": {
                    "configured": self.services.aws.configured,
                    "profiles": list(self.services.aws.profiles),
                    "regions": list(self.services.aws.regions),
                    "role_arn": self.services.aws.role_arn,
                    "verbs": list(self.services.aws.verbs),
                },
                **(
                    {"ssh": {"hosts": dict(self.services.ssh.hosts)}}
                    if self.services.ssh.hosts
                    else {}
                ),
            },
        }


EMPTY_SCOPE = Scope()


@dataclass(frozen=True)
class ScopeMatch:
    """Result of evaluating one command part against the active Scope."""

    outcome: Literal["allow", "ask", "refuse"]
    reason: str
    outside: bool = False
    scoped: bool = False
    governance: bool = False


# --- parsing & validation -------------------------------------------------------------------


@dataclass(frozen=True)
class _Layer:
    """Parsed, validated values explicitly present in a single scope section."""

    source: str
    repositories: dict[str, Any] | None = None
    environment: str | None = None
    container: dict[str, Any] | None = None
    read_roots: tuple[str, ...] | None = None
    write_roots: tuple[str, ...] | None = None
    cache_mode: str | None = None
    read_only_roots: tuple[str, ...] = ()
    deny_roots: tuple[str, ...] = ()
    network_mode: str | None = None
    hosts: tuple[str, ...] | None = None
    deny_hosts: tuple[str, ...] = ()
    network_rules: dict[str, NetworkHostRule] = field(default_factory=dict)
    github: dict[str, Any] | None = None
    huggingface: dict[str, Any] | None = None
    kubernetes: dict[str, Any] | None = None
    aws: dict[str, Any] | None = None
    ssh: dict[str, str] | None = None


def _read_yaml(path: Path) -> dict[str, Any]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ScopeError(f"{path}: {exc}") from exc
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ScopeError(f"{path}: scope file must be a YAML mapping")
    return data


def _check_keys(where: str, data: Any, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ScopeError(f"{where}: must be a mapping")
    extra = set(data) - allowed
    if extra:
        raise ScopeError(f"{where}: unknown keys {sorted(extra, key=str)}")
    return data


def _string_list(where: str, value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise ScopeError(f"{where}: must be a list of non-empty strings")
    return tuple(dict.fromkeys(v.strip() for v in value))


def _bool(where: str, value: Any) -> bool:
    if not isinstance(value, bool):
        raise ScopeError(f"{where}: must be true or false")
    return value


def _resolve_roots(where: str, raw: Any, *, base: Path | None = None) -> tuple[str, ...]:
    items = _string_list(where, raw)
    out: list[str] = []
    for item in items:
        path = Path(item).expanduser()
        if not path.is_absolute():
            if base is None:
                raise ScopeError(f"{where}: path {item!r} must be absolute or start with '~'")
            path = base / path
        out.append(os.path.realpath(path))
    return tuple(dict.fromkeys(out))


def _validate_hosts(where: str, raw: Any, *, allow_wildcard: bool) -> tuple[str, ...]:
    pattern = _HOST_DENY if allow_wildcard else _HOST_EXACT
    hosts = tuple(h.lower() for h in _string_list(where, raw))
    for host in hosts:
        if not pattern.fullmatch(host):
            kind = "host or '*.domain'" if allow_wildcard else "exact hostname"
            raise ScopeError(f"{where}: {host!r} is not a valid {kind}")
    return hosts


def _within_path_prefix(path: str, prefix: str) -> bool:
    return path == prefix or path.startswith(prefix.rstrip("/") + "/")


def _parse_network_rules(where: str, raw: Any) -> dict[str, NetworkHostRule]:
    if not isinstance(raw, dict):
        raise ScopeError(f"{where}: must be a mapping of exact hostnames to rules")
    rules: dict[str, NetworkHostRule] = {}
    for key, raw_rule in raw.items():
        if not isinstance(key, str) or not _HOST_EXACT.fullmatch(key.lower()):
            raise ScopeError(f"{where}: {key!r} is not a valid exact hostname")
        host = key.lower()
        label = f"{where}.{host}"
        if host in rules:
            raise ScopeError(f"{label}: duplicate hostname")
        rule = _check_keys(label, raw_rule, {"methods", "paths"})
        methods = paths = None
        if "methods" in rule:
            if rule["methods"] is None:
                raise ScopeError(f"{label}.methods: must be a list of HTTP method names")
            names = _string_list(f"{label}.methods", rule["methods"])
            if any(
                not name.isascii() or not _HTTP_METHOD.fullmatch(name.upper()) for name in names
            ):
                raise ScopeError(f"{label}.methods: must contain only HTTP method names")
            methods = tuple(dict.fromkeys(name.upper() for name in names))
        if "paths" in rule:
            if rule["paths"] is None:
                raise ScopeError(f"{label}.paths: must be a list of absolute path prefixes")
            prefixes = _string_list(f"{label}.paths", rule["paths"])
            for path in prefixes:
                if (
                    not path.startswith("/")
                    or "//" in path
                    or any(char in "?#%\\" or ord(char) < 32 or ord(char) == 127 for char in path)
                    or any(segment in (".", "..") for segment in path.split("/"))
                ):
                    raise ScopeError(
                        f"{label}.paths: {path!r} is not a canonical origin path prefix"
                    )
            paths = tuple(dict.fromkeys(prefix.rstrip("/") or "/" for prefix in prefixes))
        rules[host] = NetworkHostRule(methods=methods, paths=paths)
    return rules


def _validate_repos(where: str, raw: Any) -> tuple[str, ...]:
    repos = tuple(r.lower() for r in _string_list(where, raw))
    for repo in repos:
        if not _REPO_PATTERN.fullmatch(repo):
            raise ScopeError(f"{where}: {repo!r} must have the form 'owner/repo' or 'owner/*'")
    return repos


def _parse_repo_service(where: str, raw: Any) -> dict[str, Any]:
    data = _check_keys(where, raw, {"repos", "allow_read", "allow_write", "allow_public"})
    parsed: dict[str, Any] = {}
    if "repos" in data:
        parsed["repos"] = _validate_repos(f"{where}.repos", data["repos"])
    for flag in ("allow_read", "allow_write", "allow_public"):
        if flag in data:
            parsed[flag] = _bool(f"{where}.{flag}", data[flag])
    return parsed


def _parse_ssh(where: str, raw: Any) -> dict[str, str]:
    hosts = _check_keys(where, raw, {"hosts"}).get("hosts")
    if hosts is None:
        return {}
    if not isinstance(hosts, dict):
        raise ScopeError(f"{where}.hosts: must be a mapping of host names to {SSH_ACCESS}")
    for host, access in hosts.items():
        if not isinstance(host, str) or not _SSH_HOST.fullmatch(host):
            raise ScopeError(f"{where}.hosts: {host!r} must have the form 'host' or 'user@host'")
        if access not in SSH_ACCESS:
            raise ScopeError(f"{where}.hosts.{host}: must be one of {SSH_ACCESS}, got {access!r}")
    return dict(hosts)


def _container_path(where: str, value: Any, *, absolute: bool) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or any(char in ",:" or ord(char) < 32 or ord(char) == 127 for char in value)
    ):
        raise ScopeError(
            f"{where}: must be a non-empty path without commas, colons or control characters"
        )
    path = PurePosixPath("/" + value.lstrip("/") if value.startswith("/") else value)
    if path.is_absolute() != absolute or ".." in path.parts or len(path.parts) <= int(absolute):
        requirement = "an absolute container path" if absolute else "a workspace-relative file path"
        raise ScopeError(f"{where}: must be {requirement}")
    return str(path)


def _parse_container(where: str, raw: Any) -> dict[str, Any]:
    data = _check_keys(
        where,
        raw,
        {"runtime", "image", "compose_file", "devcontainer", "service", "workdir", "limits"},
    )
    if sum(key in data for key in _CONTAINER_SELECTORS) > 1:
        raise ScopeError(f"{where}: specify only one of image, compose_file or devcontainer")
    if "image" in data and "service" in data:
        raise ScopeError(f"{where}.service: cannot be used with an image")

    parsed = dict(data)
    if "runtime" in data and data["runtime"] not in CONTAINER_RUNTIMES:
        raise ScopeError(f"{where}.runtime: must be one of {CONTAINER_RUNTIMES}")
    for key, pattern in (("image", _CONTAINER_IMAGE), ("service", _CONTAINER_NAME)):
        if key in data and (not isinstance(data[key], str) or not pattern.fullmatch(data[key])):
            raise ScopeError(f"{where}.{key}: must be a valid container {key} name")
    for key in ("compose_file", "devcontainer", "workdir"):
        if key in data:
            parsed[key] = _container_path(f"{where}.{key}", data[key], absolute=key == "workdir")

    if "limits" in data:
        label = f"{where}.limits"
        limits = _check_keys(label, data["limits"], {"memory", "cpus", "pids", "wall_seconds"})
        if "memory" in limits:
            memory = limits["memory"]
            if (
                not isinstance(memory, str)
                or not _CONTAINER_MEMORY.fullmatch(memory.lower())
                or _memory_bytes(memory.lower()) > 2**63 - 1
            ):
                raise ScopeError(f"{label}.memory: must be a positive size such as '512m' or '4g'")
            limits = {**limits, "memory": memory.lower()}
        if "cpus" in limits:
            cpus = limits["cpus"]
            if type(cpus) not in (int, float) or not 0 < cpus <= 1_000_000:
                raise ScopeError(f"{label}.cpus: must be a positive finite number")
            limits = {**limits, "cpus": float(cpus)}
        for key in ("pids", "wall_seconds"):
            if key in limits and (type(limits[key]) is not int or not 0 < limits[key] <= 2**31 - 1):
                raise ScopeError(f"{label}.{key}: must be a positive integer")
        parsed["limits"] = limits
    return parsed


def _parse_section(
    where: str, data: dict[str, Any], *, base: Path | None = None, allow_schema: bool = False
) -> _Layer:
    allowed = {"environment", "container", "filesystem", "network", "services", "repositories"}
    if allow_schema:
        allowed |= {"schema", "projects"}
    _check_keys(where, data, allowed)
    if allow_schema and "schema" in data and data["schema"] != SCHEMA_VERSION:
        raise ScopeError(f"{where}: unsupported schema version {data['schema']!r} (expected 1)")

    environment = data.get("environment")
    if environment is not None and environment not in ENVIRONMENTS:
        raise ScopeError(f"{where}.environment: must be one of {ENVIRONMENTS}, got {environment!r}")

    container = (
        _parse_container(f"{where}.container", data["container"]) if "container" in data else None
    )
    read_roots = write_roots = None
    cache_mode = None
    less: dict[str, tuple[str, ...]] = {}
    if "filesystem" in data and data["filesystem"] is not None:
        fs = _check_keys(
            f"{where}.filesystem",
            data["filesystem"],
            {"read_roots", "write_roots", "cache_mode", "read_only_roots", "deny_roots"},
        )
        for key in ("read_only_roots", "deny_roots"):
            less[key] = _resolve_roots(f"{where}.filesystem.{key}", fs.get(key), base=base)
        if "read_roots" in fs:
            read_roots = _resolve_roots(
                f"{where}.filesystem.read_roots", fs["read_roots"], base=base
            )
        if "write_roots" in fs:
            write_roots = _resolve_roots(
                f"{where}.filesystem.write_roots", fs["write_roots"], base=base
            )
        if "cache_mode" in fs:
            cache_mode = fs["cache_mode"]
            if cache_mode not in CACHE_MODES:
                raise ScopeError(
                    f"{where}.filesystem.cache_mode: must be one of {CACHE_MODES}, got {cache_mode!r}"
                )

    network_mode = None
    hosts = None
    deny_hosts: tuple[str, ...] = ()
    network_rules: dict[str, NetworkHostRule] = {}
    if "network" in data and data["network"] is not None:
        net = _check_keys(
            f"{where}.network", data["network"], {"mode", "hosts", "deny_hosts", "rules"}
        )
        if "mode" in net:
            network_mode = net["mode"]
            if network_mode not in NETWORK_MODES:
                raise ScopeError(
                    f"{where}.network.mode: must be one of {NETWORK_MODES}, got {network_mode!r}"
                )
        if "hosts" in net:
            hosts = _validate_hosts(f"{where}.network.hosts", net["hosts"], allow_wildcard=False)
        if "deny_hosts" in net:
            deny_hosts = _validate_hosts(
                f"{where}.network.deny_hosts", net["deny_hosts"], allow_wildcard=True
            )
        if "rules" in net:
            network_rules = _parse_network_rules(f"{where}.network.rules", net["rules"])

    github = huggingface = kubernetes = aws = ssh = None
    if "services" in data and data["services"] is not None:
        services = _check_keys(
            f"{where}.services",
            data["services"],
            {"github", "huggingface", "kubernetes", "aws", "ssh"},
        )
        if "ssh" in services and services["ssh"] is not None:
            ssh = _parse_ssh(f"{where}.services.ssh", services["ssh"])
        if "github" in services and services["github"] is not None:
            github = _parse_repo_service(f"{where}.services.github", services["github"])
        if "huggingface" in services and services["huggingface"] is not None:
            huggingface = _parse_repo_service(
                f"{where}.services.huggingface", services["huggingface"]
            )
        if "kubernetes" in services and services["kubernetes"] is not None:
            k8s = _check_keys(
                f"{where}.services.kubernetes",
                services["kubernetes"],
                {"contexts", "namespaces", "verbs"},
            )
            kubernetes = {}
            for key in ("contexts", "namespaces", "verbs"):
                if key in k8s:
                    kubernetes[key] = _string_list(f"{where}.services.kubernetes.{key}", k8s[key])
        if "aws" in services and services["aws"] is not None:
            aws_raw = _check_keys(
                f"{where}.services.aws",
                services["aws"],
                {"profiles", "regions", "role_arn", "verbs"},
            )
            aws = {}
            for key in ("profiles", "regions", "verbs"):
                if key in aws_raw:
                    aws[key] = _string_list(f"{where}.services.aws.{key}", aws_raw[key])
            if "role_arn" in aws_raw:
                arn = aws_raw["role_arn"]
                if arn is not None and (not isinstance(arn, str) or not arn.startswith("arn:")):
                    raise ScopeError(
                        f"{where}.services.aws.role_arn: must be an ARN string or null"
                    )
                aws["role_arn"] = arn

    repositories = data.get("repositories")
    if repositories is not None:
        try:
            repositories = parse_repository_policy(repositories)
        except ValueError as exc:
            raise ScopeError(f"{where}.repositories: {exc}") from exc

    return _Layer(
        source=where,
        repositories=repositories,
        environment=environment,
        container=container,
        read_roots=read_roots,
        write_roots=write_roots,
        cache_mode=cache_mode,
        **less,
        network_mode=network_mode,
        hosts=hosts,
        deny_hosts=deny_hosts,
        network_rules=network_rules,
        github=github,
        huggingface=huggingface,
        kubernetes=kubernetes,
        aws=aws,
        ssh=ssh,
    )


def _select_project_layer(
    path: Path, data: dict[str, Any], workspace: str
) -> tuple[str, _Layer] | None:
    """Return the deepest matching `projects:` entry for `workspace`, if any."""
    projects = data.get("projects")
    if projects is None:
        return None
    if not isinstance(projects, dict):
        raise ScopeError(f"{path}.projects: must be a mapping of directory paths to scopes")
    real_ws = os.path.realpath(workspace)
    best: tuple[int, str, _Layer] | None = None
    for raw_key, body in projects.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise ScopeError(f"{path}.projects: keys must be non-empty directory paths")
        root = os.path.realpath(Path(raw_key).expanduser())
        if real_ws == root or real_ws.startswith(root.rstrip(os.sep) + os.sep):
            layer = _parse_section(
                f"{path}#projects[{raw_key}]", body or {}, base=Path(root), allow_schema=False
            )
            depth = len(Path(root).parts)
            if best is None or depth > best[0]:
                best = (depth, raw_key, layer)
    return (best[1], best[2]) if best is not None else None


# --- merging & clamping ---------------------------------------------------------------------


def _is_below_any(path: str, roots: tuple[str, ...]) -> bool:
    return any(path == r or path.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


def _intersect_roots(base: tuple[str, ...], narrow: tuple[str, ...]) -> tuple[str, ...]:
    out = [p for p in narrow if _is_below_any(p, base)]
    out += [p for p in base if _is_below_any(p, narrow) and p not in out]
    return tuple(dict.fromkeys(out))


def _intersect_patterns(allowed: tuple[str, ...], requested: tuple[str, ...]) -> tuple[str, ...]:
    out: list[str] = []
    for item in requested:
        if any(fnmatch.fnmatchcase(item, a) for a in allowed):
            out.append(item)
        else:
            for a in allowed:
                if fnmatch.fnmatchcase(a, item):
                    out.append(a)
    return tuple(dict.fromkeys(out))


def _merge_network_rules(
    current: Mapping[str, NetworkHostRule],
    layer: Mapping[str, NetworkHostRule],
    *,
    narrow: bool,
) -> Mapping[str, NetworkHostRule]:
    if not layer:
        return current
    merged = dict(current)
    for host, rule in layer.items():
        existing = current.get(host, NetworkHostRule())
        methods = rule.methods if rule.methods is not None else existing.methods
        paths = rule.paths if rule.paths is not None else existing.paths
        if narrow and existing.methods is not None and rule.methods is not None:
            methods = tuple(method for method in rule.methods if method in existing.methods)
        if narrow and existing.paths is not None and rule.paths is not None:
            paths = tuple(
                dict.fromkeys(
                    prefix
                    for prefix in (*existing.paths, *rule.paths)
                    if any(_within_path_prefix(prefix, old) for old in existing.paths)
                    and any(_within_path_prefix(prefix, new) for new in rule.paths)
                )
            )
        merged[host] = NetworkHostRule(methods=methods, paths=paths)
    return merged


def _override_repo_service(
    current: RepoServiceScope, layer: dict[str, Any] | None
) -> RepoServiceScope:
    if layer is None:
        return current
    repos = layer.get("repos", current.repos)
    allow_read = layer.get("allow_read", current.allow_read if current.configured else bool(repos))
    return RepoServiceScope(
        configured=True,
        repos=repos,
        allow_read=allow_read,
        allow_write=layer.get("allow_write", current.allow_write),
        allow_public=layer.get("allow_public", current.allow_public),
        governance_forbid_public=current.governance_forbid_public,
        governance_repos=current.governance_repos,
    )


def _narrow_repo_service(
    current: RepoServiceScope, layer: dict[str, Any] | None, *, governance: bool
) -> RepoServiceScope:
    if layer is None:
        return current
    repos = current.repos
    gov_repos = current.governance_repos
    if "repos" in layer:
        if governance:
            gov_repos = layer["repos"]
        repos = _intersect_patterns(layer["repos"], repos) if repos else ()
    allow_read = current.allow_read and layer.get("allow_read", True)
    allow_write = current.allow_write and layer.get("allow_write", True)
    allow_public = current.allow_public and layer.get("allow_public", True)
    forbid_pub = current.governance_forbid_public or (
        governance and layer.get("allow_public") is False
    )
    return RepoServiceScope(
        configured=current.configured or governance or (layer.get("allow_public") is False),
        repos=repos,
        allow_read=allow_read,
        allow_write=allow_write,
        allow_public=allow_public,
        governance_forbid_public=forbid_pub,
        governance_repos=gov_repos,
    )


def _override_container(current: ContainerScope, config: dict[str, Any] | None) -> ContainerScope:
    if config is None:
        return current
    settings = {key: value for key, value in config.items() if key != "limits"}
    if any(key in settings for key in _CONTAINER_SELECTORS):
        chosen = next(key for key in _CONTAINER_SELECTORS if key in settings)
        if settings[chosen] != getattr(current, chosen):
            settings.setdefault("service", None)
        for key in _CONTAINER_SELECTORS:
            if key != chosen:
                settings[key] = None
    return replace(current, **settings, limits=replace(current.limits, **config.get("limits", {})))


def _memory_bytes(value: str) -> int:
    if value[-1].isdigit():
        return int(value)
    shifts = {"b": 0, "k": 10, "m": 20, "g": 30}
    return int(value[:-1]) << shifts[value[-1]]


def _narrow_container(
    current: ContainerScope, layer: _Layer, *, governance: bool
) -> ContainerScope:
    if layer.container is None:
        return current
    settings = {key: value for key, value in layer.container.items() if key != "limits"}
    for key, value in settings.items():
        existing = getattr(current, key)
        if value == existing:
            continue
        if not governance:
            raise ScopeError(
                f"{layer.source}.container.{key}: workspace scope cannot select or change this setting"
            )
        if key == "runtime" and value == "auto":
            continue
        if existing is not None and (key, existing) != ("runtime", "auto") and key != "workdir":
            raise ScopeError(
                f"{layer.source}.container.{key}: conflicts with the configured container"
            )
        if key in _CONTAINER_SELECTORS and any(
            getattr(current, other) is not None for other in _CONTAINER_SELECTORS if other != key
        ):
            raise ScopeError(
                f"{layer.source}.container.{key}: conflicts with the configured container source"
            )
        current = replace(current, **{key: value})
    raw_limits = layer.container.get("limits", {})
    limits = {
        key: min(
            getattr(current.limits, key), value, key=_memory_bytes if key == "memory" else None
        )
        for key, value in raw_limits.items()
    }
    return replace(current, limits=replace(current.limits, **limits))


def _override_paths(fs: FilesystemScope, layer: _Layer) -> FilesystemScope:
    """What the defaults close stays closed in a project, unless it names the same path itself."""
    named = {
        *(layer.read_roots or ()),
        *(layer.write_roots or ()),
        *layer.read_only_roots,
        *layer.deny_roots,
    }

    def both(old: tuple[str, ...], new: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(dict.fromkeys((*(p for p in old if p not in named), *new)))

    return replace(
        fs,
        read_only_roots=both(fs.read_only_roots, layer.read_only_roots),
        deny_roots=both(fs.deny_roots, layer.deny_roots),
    )


def _narrow_paths(fs: FilesystemScope, layer: _Layer, workspace: str) -> FilesystemScope:
    """Close what the layer closes, whatever the scope so far opens inside of it."""

    def closed(path: str, *, reading: bool = False) -> bool:
        places = layer.deny_roots if reading else (*layer.deny_roots, *layer.read_only_roots)
        return _is_below_any(path, places)

    old = fs.rules(workspace)
    deny = [*fs.deny_roots, *layer.deny_roots]
    read_only = [p for p in fs.read_only_roots if not closed(p, reading=True)]
    # A place that is closed already does not become readable by being called read-only.
    read_only += [p for p in layer.read_only_roots if not old.closes(p)]
    # What was writable or readable in a place that is closed now would stand out as an exception.
    read_only += [p for p in fs.write_roots if closed(p) and not closed(p, reading=True)]
    if closed(workspace, reading=True):
        deny.append(workspace)
    elif closed(workspace):
        read_only.append(workspace)
    return replace(
        fs,
        read_roots=tuple(p for p in fs.read_roots if not closed(p, reading=True)),
        write_roots=tuple(p for p in fs.write_roots if not closed(p)),
        read_only_roots=tuple(dict.fromkeys(read_only)),
        deny_roots=tuple(dict.fromkeys(deny)),
    )


def _narrow_ssh(current: SshScope, layer: dict[str, str] | None) -> SshScope:
    if layer is None:
        return current
    rank = SSH_ACCESS.index
    hosts = {
        h: "deny" for h, access in (*layer.items(), *current.hosts.items()) if access == "deny"
    }
    for host, access in current.hosts.items():
        if host in layer and host not in hosts:
            hosts[host] = min(access, layer[host], key=rank)
    return SshScope(hosts)


def _validate_effective_scope(scope: Scope) -> None:
    fs = scope.filesystem
    if scope.environment == "container" and (fs.deny_roots or fs.read_only_roots):
        raise ScopeError(
            "filesystem.deny_roots and filesystem.read_only_roots are not enforced in a container "
            "yet, and cannot be used with environment: container"
        )
    if scope.network.rules and scope.environment != "container":
        raise ScopeError("network.rules requires environment: container")
    config = scope.container
    if config.service is not None and config.compose_file is None and config.devcontainer is None:
        raise ScopeError(
            "container.service requires container.compose_file or container.devcontainer"
        )


def _apply_override(scope: Scope, layer: _Layer) -> Scope:
    """Apply a trusted user layer (base or per-project) on top of `scope`."""
    environment = layer.environment if layer.environment is not None else scope.environment
    fs = FilesystemScope(
        read_roots=layer.read_roots
        if layer.read_roots is not None
        else scope.filesystem.read_roots,
        write_roots=layer.write_roots
        if layer.write_roots is not None
        else scope.filesystem.write_roots,
        cache_mode=layer.cache_mode
        if layer.cache_mode is not None
        else scope.filesystem.cache_mode,
        read_only_roots=scope.filesystem.read_only_roots,
        deny_roots=scope.filesystem.deny_roots,
    )
    fs = _override_paths(fs, layer)
    deny_hosts = tuple(dict.fromkeys((*scope.network.deny_hosts, *layer.deny_hosts)))
    hosts = layer.hosts if layer.hosts is not None else scope.network.hosts
    hosts = tuple(h for h in hosts if not match_host(h, deny_hosts))
    net_mode = layer.network_mode if layer.network_mode is not None else scope.network.mode
    if layer.network_mode is None and layer.hosts:
        net_mode = "allowlist"
    net = NetworkScope(
        mode=net_mode,
        hosts=hosts,
        deny_hosts=deny_hosts,
        governance_deny_hosts=scope.network.governance_deny_hosts,
        rules=_merge_network_rules(scope.network.rules, layer.network_rules, narrow=False),
    )

    github = _override_repo_service(scope.services.github, layer.github)
    huggingface = _override_repo_service(scope.services.huggingface, layer.huggingface)

    k8s = scope.services.kubernetes
    if layer.kubernetes is not None:
        k8s = KubernetesScope(
            configured=True,
            contexts=layer.kubernetes.get("contexts", k8s.contexts),
            namespaces=layer.kubernetes.get("namespaces", k8s.namespaces),
            verbs=layer.kubernetes.get("verbs", k8s.verbs),
            governance_contexts=k8s.governance_contexts,
            governance_namespaces=k8s.governance_namespaces,
            governance_verbs=k8s.governance_verbs,
        )

    aws = scope.services.aws
    if layer.aws is not None:
        aws = AwsScope(
            configured=True,
            profiles=layer.aws.get("profiles", aws.profiles),
            regions=layer.aws.get("regions", aws.regions),
            role_arn=layer.aws.get("role_arn", aws.role_arn),
            verbs=layer.aws.get("verbs", aws.verbs),
            governance_profiles=aws.governance_profiles,
            governance_regions=aws.governance_regions,
            governance_verbs=aws.governance_verbs,
        )

    ssh = scope.services.ssh
    if layer.ssh is not None:
        ssh = SshScope({**ssh.hosts, **layer.ssh})

    return Scope(
        configured=True,
        environment=environment,
        filesystem=fs,
        network=net,
        services=ServicesScope(
            github=github, huggingface=huggingface, kubernetes=k8s, aws=aws, ssh=ssh
        ),
        repositories=layer.repositories if layer.repositories is not None else scope.repositories,
        repository_ceilings=scope.repository_ceilings,
        sources=(*scope.sources, layer.source),
        governance_enforced=scope.governance_enforced,
        container=_override_container(scope.container, layer.container),
    )


def _apply_narrow(scope: Scope, layer: _Layer, *, governance: bool, workspace: str) -> Scope:
    """Strictly intersect/clamp `scope` using `layer` (never widens any permission)."""
    environment = "container" if "container" in (scope.environment, layer.environment) else "local"

    read_roots = scope.filesystem.read_roots
    if layer.read_roots is not None:
        old = scope.filesystem.rules(workspace)
        read_roots = (
            _intersect_roots(read_roots, layer.read_roots)
            if read_roots
            else tuple(p for p in layer.read_roots if not old.closes(p))
        )
    write_roots = scope.filesystem.write_roots
    if layer.write_roots is not None:
        write_roots = _intersect_roots(write_roots, layer.write_roots) if write_roots else ()
    cache_mode = scope.filesystem.cache_mode
    if layer.cache_mode is not None and (
        governance or (cache_mode == "session" and layer.cache_mode == "workspace")
    ):
        cache_mode = layer.cache_mode
    fs = replace(
        scope.filesystem, read_roots=read_roots, write_roots=write_roots, cache_mode=cache_mode
    )
    fs = _narrow_paths(fs, layer, workspace)

    deny_hosts = tuple(dict.fromkeys((*scope.network.deny_hosts, *layer.deny_hosts)))
    gov_deny = (
        tuple(dict.fromkeys((*scope.network.governance_deny_hosts, *layer.deny_hosts)))
        if governance
        else scope.network.governance_deny_hosts
    )
    net_mode = scope.network.mode
    if layer.network_mode == "closed":
        net_mode = "closed"
    hosts = scope.network.hosts
    if net_mode == "closed":
        hosts = ()
    elif layer.hosts is not None:
        hosts = tuple(h for h in hosts if h in layer.hosts)
    hosts = tuple(h for h in hosts if not match_host(h, deny_hosts))
    net = NetworkScope(
        mode=net_mode,
        hosts=hosts,
        deny_hosts=deny_hosts,
        governance_deny_hosts=gov_deny,
        rules=_merge_network_rules(scope.network.rules, layer.network_rules, narrow=True),
    )

    github = _narrow_repo_service(scope.services.github, layer.github, governance=governance)
    huggingface = _narrow_repo_service(
        scope.services.huggingface, layer.huggingface, governance=governance
    )

    k8s = scope.services.kubernetes
    if layer.kubernetes is not None:
        contexts = k8s.contexts
        namespaces = k8s.namespaces
        verbs = k8s.verbs
        gov_ctx = k8s.governance_contexts
        gov_ns = k8s.governance_namespaces
        gov_verbs = k8s.governance_verbs
        if "contexts" in layer.kubernetes:
            if governance:
                gov_ctx = layer.kubernetes["contexts"]
            contexts = (
                _intersect_patterns(layer.kubernetes["contexts"], contexts) if contexts else ()
            )
        if "namespaces" in layer.kubernetes:
            if governance:
                gov_ns = layer.kubernetes["namespaces"]
            namespaces = (
                _intersect_patterns(layer.kubernetes["namespaces"], namespaces)
                if namespaces
                else ()
            )
        if "verbs" in layer.kubernetes:
            if governance:
                gov_verbs = layer.kubernetes["verbs"]
            verbs = tuple(v for v in verbs if v in layer.kubernetes["verbs"]) if verbs else ()
        k8s = KubernetesScope(
            configured=k8s.configured or governance,
            contexts=contexts,
            namespaces=namespaces,
            verbs=verbs,
            governance_contexts=gov_ctx,
            governance_namespaces=gov_ns,
            governance_verbs=gov_verbs,
        )

    aws = scope.services.aws
    if layer.aws is not None:
        profiles = aws.profiles
        regions = aws.regions
        verbs = aws.verbs
        gov_prof = aws.governance_profiles
        gov_reg = aws.governance_regions
        gov_verbs = aws.governance_verbs
        if "profiles" in layer.aws:
            if governance:
                gov_prof = layer.aws["profiles"]
            profiles = _intersect_patterns(layer.aws["profiles"], profiles) if profiles else ()
        if "regions" in layer.aws:
            if governance:
                gov_reg = layer.aws["regions"]
            regions = _intersect_patterns(layer.aws["regions"], regions) if regions else ()
        if "verbs" in layer.aws:
            if governance:
                gov_verbs = layer.aws["verbs"]
            verbs = _intersect_patterns(layer.aws["verbs"], verbs) if verbs else ()
        role_arn = aws.role_arn
        if governance and layer.aws.get("role_arn"):
            role_arn = layer.aws["role_arn"]
        aws = AwsScope(
            configured=aws.configured or governance,
            profiles=profiles,
            regions=regions,
            role_arn=role_arn,
            verbs=verbs,
            governance_profiles=gov_prof,
            governance_regions=gov_reg,
            governance_verbs=gov_verbs,
        )

    return Scope(
        configured=True,
        environment=environment,
        filesystem=fs,
        network=net,
        services=ServicesScope(
            github=github,
            huggingface=huggingface,
            kubernetes=k8s,
            aws=aws,
            ssh=_narrow_ssh(scope.services.ssh, layer.ssh),
        ),
        repositories=scope.repositories,
        repository_ceilings=(
            (*scope.repository_ceilings, layer.repositories)
            if layer.repositories is not None
            else scope.repository_ceilings
        ),
        sources=(*scope.sources, layer.source),
        governance_enforced=scope.governance_enforced or governance,
        container=_narrow_container(scope.container, layer, governance=governance),
    )


def _stamp(scope: Scope) -> Scope:
    if not scope.configured:
        return EMPTY_SCOPE
    payload = json.dumps(scope.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()[:16]
    return replace(scope, hash=digest)


def load_scope(
    workspace: str | Path,
    *,
    user_file: Path | None = None,
    governance_file: Path | None = None,
    include_workspace_file: bool = True,
    container_override: dict[str, Any] | None = None,
) -> Scope:
    """Load the effective scope, applying CLI container settings at the trusted user layer."""
    ws = str(Path(workspace).expanduser())
    real_ws = os.path.realpath(ws)
    scope = EMPTY_SCOPE

    if user_file is not None and user_file.is_file():
        user_data = _read_yaml(user_file)
        if user_data:
            scope = _apply_override(
                scope, _parse_section(f"user:{user_file}", user_data, allow_schema=True)
            )
            matched = _select_project_layer(user_file, user_data, ws)
            if matched is not None:
                _, proj_layer = matched
                scope = _apply_override(scope, proj_layer)

    if container_override is not None:
        cli_layer = _parse_section(
            "command line", {"environment": "container", "container": container_override}
        )
        scope = _apply_override(scope, cli_layer)

    trusted_read_roots = scope.filesystem.read_roots
    trusted_cache_mode = scope.filesystem.cache_mode
    workspace_layer = None
    if include_workspace_file:
        ws_file = project_scope_file(ws)
        if ws_file.is_file():
            ws_data = _read_yaml(ws_file)
            if "projects" in ws_data:
                raise ScopeError(f"{ws_file}: workspace scope files cannot define 'projects'")
            if ws_data:
                workspace_layer = _parse_section(
                    f"workspace:{ws_file}", ws_data, base=Path(ws), allow_schema=True
                )
                scope = _apply_narrow(scope, workspace_layer, governance=False, workspace=real_ws)

    governance_layers = []
    gov_path = governance_file if governance_file is not None else governance_scope_file()
    if gov_path.is_file():
        gov_data = _read_yaml(gov_path)
        if gov_data:
            governance_layers.append(
                _parse_section(f"governance:{gov_path}", gov_data, allow_schema=True)
            )
            matched = _select_project_layer(gov_path, gov_data, ws)
            if matched is not None:
                governance_layers.append(matched[1])

    for layer in governance_layers:
        scope = _apply_narrow(scope, layer, governance=True, workspace=real_ws)
        if layer.read_roots is not None:
            trusted_read_roots = (
                _intersect_roots(trusted_read_roots, layer.read_roots)
                if trusted_read_roots
                else layer.read_roots
            )

    if scope.environment == "container" and workspace_layer is not None:
        # Container roots describe potential bind mounts. A repository file must never
        # introduce a new host mount, including when governance enabled container mode.
        fs = scope.filesystem
        if workspace_layer.read_roots is not None:
            fs = replace(
                fs, read_roots=_intersect_roots(trusted_read_roots, workspace_layer.read_roots)
            )
        if workspace_layer.cache_mode == "workspace" and not any(
            layer.cache_mode is not None for layer in governance_layers
        ):
            fs = replace(fs, cache_mode=trusted_cache_mode)
        scope = replace(scope, filesystem=fs)

    _validate_effective_scope(scope)
    return _stamp(scope)


# --- matching & service evaluators ----------------------------------------------------------


def match_host(host: str, patterns: tuple[str, ...]) -> bool:
    host = host.lower().rstrip(".")
    for pattern in patterns:
        pat = pattern.lower().rstrip(".")
        if pat.startswith("*."):
            suffix = pat[1:]
            if host.endswith(suffix) and len(host) > len(suffix):
                return True
        elif host == pat:
            return True
    return False


def match_repo(repo: str, patterns: tuple[str, ...]) -> bool:
    repo = repo.lower()
    return any(fnmatch.fnmatchcase(repo, p.lower()) for p in patterns)


def git_origin_repo(workspace: str | Path) -> str | None:
    """Return `owner/repo` if `workspace`'s git `origin` remote points to github.com."""
    repo = github_origin(str(workspace))
    return repo.path if repo else None


def _split_words(text: str) -> list[str] | None:
    if shell_expands(text):
        return None
    try:
        return without_timeout(shlex.split(text))
    except ValueError:
        return None


def _public_exposure(service_name: str, part: Part) -> str | None:
    """Describe why a remote command opens a resource to the public, or None."""
    use = part.remote
    if use is None:
        return None
    values = dict(use.values)
    cmd = use.command or ""
    if service_name == "github":
        if cmd == "repo create" and "public" in use.given:
            return "creating a public GitHub repository"
        if cmd == "gist create" and "public" in use.given:
            return "creating a public GitHub gist"
        if cmd == "repo edit" and "public" in values.get("visibility", ()):
            return "making a GitHub repository public"
    elif service_name == "huggingface" and cmd == "upload" and "private" not in use.given:
        return "uploading to Hugging Face without `--private`"
    return None


def _target_repo(service_name: str, part: Part, origin_repo: str | None) -> str | None:
    use = part.remote
    if use is None:
        return None
    if use.repos:
        return use.repos[0]
    if service_name == "github" and use.command:
        top = use.command.split(" ", 1)[0]
        if top in _GITHUB_REPO_IMPLICIT:
            return origin_repo
    return None


def evaluate_remote_service(
    scope: Scope,
    service_name: str,
    part: Part,
    *,
    origin_repo: str | None,
    can_ask: bool,
    mode_allows_write: bool,
    direct_safe: bool,
) -> ScopeMatch | None:
    """Evaluate a plugin remote command part against `scope.services.<service_name>`."""
    use = part.remote
    if use is None or service_name not in ("github", "huggingface"):
        return None
    service = scope.services.github if service_name == "github" else scope.services.huggingface
    label = "GitHub" if service_name == "github" else "Hugging Face"

    if exposure := _public_exposure(service_name, part):
        if service.governance_forbid_public:
            return ScopeMatch(
                "refuse",
                f"`{part.text}` involves {exposure}, which is forbidden by governance scope "
                f"(`services.{service_name}.allow_public: false`)",
                outside=False,
                governance=True,
            )
        if service.configured and not service.allow_public:
            return ScopeMatch(
                "ask" if can_ask else "refuse",
                f"`{part.text}` involves {exposure}, which is outside the allowed scope "
                f"(`services.{service_name}.allow_public: false`)",
                outside=True,
            )

    if not service.configured:
        return None

    target = _target_repo(service_name, part, origin_repo)
    if service.governance_repos and (
        target is None or not match_repo(target, service.governance_repos)
    ):
        desc = f"`{target}`" if target else f"an unspecified {label} repository"
        allowed = ", ".join(service.governance_repos)
        return ScopeMatch(
            "refuse",
            f"`{part.text}` targets {desc}, which is outside governance {label} scope ({allowed})",
            outside=False,
            governance=True,
        )
    if service.repos:
        if target is None or not match_repo(target, service.repos):
            desc = f"`{target}`" if target else f"an unspecified {label} repository"
            allowed = ", ".join(service.repos)
            return ScopeMatch(
                "ask" if can_ask else "refuse",
                f"`{part.text}` targets {desc}, which is outside the allowed {label} scope "
                f"({allowed})",
                outside=True,
            )
    elif service.allow_read or service.allow_write:
        return ScopeMatch(
            "ask" if can_ask else "refuse",
            f"`{part.text}` has no allowed repositories listed in `services.{service_name}.repos`",
            outside=True,
        )

    effect = use.effect
    if (
        direct_safe
        and effect == Effect.READ
        and service.allow_read
        and service.repos
        and (use.here is None or mode_allows_write)
    ):
        return ScopeMatch(
            "allow",
            f"`{part.text}` is within `services.{service_name}` read scope ({target})",
            outside=True,
            scoped=True,
        )
    if (
        direct_safe
        and effect == Effect.WRITE
        and service.allow_write
        and mode_allows_write
        and service.repos
    ):
        return ScopeMatch(
            "allow",
            f"`{part.text}` is within `services.{service_name}` write scope ({target})",
            outside=True,
            scoped=True,
        )
    if effect == Effect.WRITE and not service.allow_write:
        return ScopeMatch(
            "ask" if can_ask else "refuse",
            f"`{part.text}` writes to {label} repository `{target}`, while "
            f"`services.{service_name}.allow_write` is false",
            outside=True,
        )
    return None


def _parse_kubectl(
    words: list[str],
) -> tuple[str | None, str | None, str | None, bool, str | None]:
    context: str | None = None
    namespace: str | None = None
    all_namespaces = False
    verb: str | None = None
    idx = 1
    while idx < len(words):
        word = words[idx]
        if word == "--":
            break
        opt_name, sep, opt_val = word.partition("=")
        if opt_name in _K8S_FORBIDDEN_OPTIONS:
            return None, context, namespace, all_namespaces, f"option `{opt_name}` is not allowed"
        if opt_name == "--context":
            if sep:
                context = opt_val
            elif idx + 1 < len(words):
                idx += 1
                context = words[idx]
            else:
                return None, context, namespace, all_namespaces, "missing value for `--context`"
        elif opt_name in ("-n", "--namespace"):
            if sep:
                namespace = opt_val
            elif idx + 1 < len(words):
                idx += 1
                namespace = words[idx]
            else:
                return None, context, namespace, all_namespaces, "missing value for `--namespace`"
        elif word in ("-A", "--all-namespaces"):
            all_namespaces = True
        elif opt_name in _K8S_VALUE_OPTIONS:
            if not sep:
                if idx + 1 >= len(words):
                    return (
                        None,
                        context,
                        namespace,
                        all_namespaces,
                        f"missing value for `{opt_name}`",
                    )
                idx += 1
        elif word.startswith("-"):
            pass
        elif verb is None:
            verb = word
        idx += 1
    return verb, context, namespace, all_namespaces, None


def evaluate_kubernetes(
    scope: Scope,
    part: Part,
    *,
    can_ask: bool,
    direct_safe: bool,
) -> ScopeMatch | None:
    """Evaluate a `kubectl` command part against `scope.services.kubernetes`."""
    k8s = scope.services.kubernetes
    words = _split_words(part.text)
    if words is None or not words or words[0] != "kubectl":
        return None
    if not k8s.configured:
        return None

    verb, context, namespace, all_namespaces, problem = _parse_kubectl(words)
    if problem is not None or verb is None:
        why = problem or "no subcommand given"
        return ScopeMatch(
            "ask" if can_ask else "refuse",
            f"`{part.text}` cannot be auto-approved under `services.kubernetes` scope ({why})",
            outside=True,
        )

    if k8s.governance_contexts and (
        context is None or not any(fnmatch.fnmatchcase(context, c) for c in k8s.governance_contexts)
    ):
        desc = f"`{context}`" if context else "no `--context`"
        return ScopeMatch(
            "refuse",
            f"`{part.text}` uses Kubernetes context {desc}, outside governance contexts "
            f"({', '.join(k8s.governance_contexts)})",
            outside=False,
            governance=True,
        )
    if k8s.governance_namespaces:
        if all_namespaces and "*" not in k8s.governance_namespaces:
            return ScopeMatch(
                "refuse",
                f"`{part.text}` targets all namespaces, outside governance Kubernetes namespaces "
                f"({', '.join(k8s.governance_namespaces)})",
                outside=False,
                governance=True,
            )
        if not all_namespaces and (
            namespace is None
            or not any(fnmatch.fnmatchcase(namespace, n) for n in k8s.governance_namespaces)
        ):
            desc = f"`{namespace}`" if namespace else "no `-n/--namespace`"
            return ScopeMatch(
                "refuse",
                f"`{part.text}` targets Kubernetes namespace {desc}, outside governance namespaces "
                f"({', '.join(k8s.governance_namespaces)})",
                outside=False,
                governance=True,
            )
    if k8s.governance_verbs and verb not in k8s.governance_verbs:
        return ScopeMatch(
            "refuse",
            f"`{part.text}` runs Kubernetes verb `{verb}`, outside governance verbs "
            f"({', '.join(k8s.governance_verbs)})",
            outside=False,
            governance=True,
        )

    if k8s.contexts and (
        context is None or not any(fnmatch.fnmatchcase(context, c) for c in k8s.contexts)
    ):
        desc = f"`{context}`" if context else "no `--context`"
        return ScopeMatch(
            "ask" if can_ask else "refuse",
            f"`{part.text}` uses Kubernetes context {desc}, which is outside allowed contexts "
            f"({', '.join(k8s.contexts)})",
            outside=True,
        )
    if k8s.namespaces:
        if all_namespaces and "*" not in k8s.namespaces:
            return ScopeMatch(
                "ask" if can_ask else "refuse",
                f"`{part.text}` targets all namespaces, outside allowed namespaces "
                f"({', '.join(k8s.namespaces)})",
                outside=True,
            )
        if not all_namespaces and (
            namespace is None or not any(fnmatch.fnmatchcase(namespace, n) for n in k8s.namespaces)
        ):
            desc = f"`{namespace}`" if namespace else "no `-n/--namespace`"
            return ScopeMatch(
                "ask" if can_ask else "refuse",
                f"`{part.text}` targets Kubernetes namespace {desc}, which is outside allowed "
                f"namespaces ({', '.join(k8s.namespaces)})",
                outside=True,
            )
    if not k8s.verbs or verb not in k8s.verbs:
        allowed = ", ".join(k8s.verbs) or "none"
        return ScopeMatch(
            "ask" if can_ask else "refuse",
            f"`{part.text}` runs Kubernetes verb `{verb}`, which is outside allowed verbs "
            f"({allowed})",
            outside=True,
        )
    if direct_safe and verb in _K8S_READ_VERBS:
        return ScopeMatch(
            "allow",
            f"`{part.text}` is within `services.kubernetes` read scope "
            f"(verb `{verb}`"
            + (f", context `{context}`" if context else "")
            + (f", namespace `{namespace}`" if namespace else "")
            + ")",
            outside=True,
            scoped=True,
        )
    return ScopeMatch(
        "ask" if can_ask else "refuse",
        f"`{part.text}` uses mutating Kubernetes verb `{verb}`, which requires approval",
        outside=True,
    )


def _parse_aws(
    words: list[str],
) -> tuple[str | None, str | None, str | None, str | None, str | None]:
    profile: str | None = None
    region: str | None = None
    service: str | None = None
    action: str | None = None
    idx = 1
    while idx < len(words):
        word = words[idx]
        if word == "--":
            break
        opt_name, sep, opt_val = word.partition("=")
        if opt_name in _AWS_FORBIDDEN_OPTIONS:
            return None, None, profile, region, f"option `{opt_name}` is not allowed"
        if opt_name == "--profile":
            if sep:
                profile = opt_val
            elif idx + 1 < len(words):
                idx += 1
                profile = words[idx]
            else:
                return None, None, profile, region, "missing value for `--profile`"
        elif opt_name == "--region":
            if sep:
                region = opt_val
            elif idx + 1 < len(words):
                idx += 1
                region = words[idx]
            else:
                return None, None, profile, region, "missing value for `--region`"
        elif opt_name in _AWS_VALUE_OPTIONS:
            if not sep:
                if idx + 1 >= len(words):
                    return None, None, profile, region, f"missing value for `{opt_name}`"
                idx += 1
        elif word.startswith("-"):
            pass
        elif service is None:
            service = word
        elif action is None:
            action = word
        idx += 1
    return service, action, profile, region, None


def _aws_is_read(service: str, action: str) -> bool:
    if service in _AWS_UNSAFE_SERVICES or action in _AWS_UNSAFE_ACTIONS:
        return False
    if action.startswith(_AWS_UNSAFE_PREFIXES):
        return False
    op = f"{service}:{action}"
    return op in _AWS_READ_EXACT or action.startswith(_AWS_READ_PREFIXES)


def _aws_verb_matches(service: str, action: str, verbs: tuple[str, ...]) -> bool:
    op = f"{service}:{action}"
    for verb in verbs:
        if verb == "read" and _aws_is_read(service, action):
            return True
        if fnmatch.fnmatchcase(op, verb):
            return True
    return False


def evaluate_aws(
    scope: Scope,
    part: Part,
    *,
    can_ask: bool,
    direct_safe: bool,
) -> ScopeMatch | None:
    """Evaluate an `aws` command part against `scope.services.aws`."""
    aws = scope.services.aws
    words = _split_words(part.text)
    if words is None or not words or words[0] != "aws":
        return None
    if not aws.configured:
        return None

    service, action, profile, region, problem = _parse_aws(words)
    if problem is not None or service is None or action is None:
        why = problem or "missing service or action"
        return ScopeMatch(
            "ask" if can_ask else "refuse",
            f"`{part.text}` cannot be auto-approved under `services.aws` scope ({why})",
            outside=True,
        )

    op = f"{service}:{action}"
    if aws.governance_profiles and (
        profile is None or not any(fnmatch.fnmatchcase(profile, p) for p in aws.governance_profiles)
    ):
        desc = f"`{profile}`" if profile else "no `--profile`"
        return ScopeMatch(
            "refuse",
            f"`{part.text}` uses AWS profile {desc}, outside governance profiles "
            f"({', '.join(aws.governance_profiles)})",
            outside=False,
            governance=True,
        )
    if aws.governance_regions and (
        region is None or not any(fnmatch.fnmatchcase(region, r) for r in aws.governance_regions)
    ):
        desc = f"`{region}`" if region else "no `--region`"
        return ScopeMatch(
            "refuse",
            f"`{part.text}` uses AWS region {desc}, outside governance regions "
            f"({', '.join(aws.governance_regions)})",
            outside=False,
            governance=True,
        )
    if aws.governance_verbs and not _aws_verb_matches(service, action, aws.governance_verbs):
        return ScopeMatch(
            "refuse",
            f"`{part.text}` runs AWS operation `{op}`, outside governance verbs "
            f"({', '.join(aws.governance_verbs)})",
            outside=False,
            governance=True,
        )

    if aws.profiles and (
        profile is None or not any(fnmatch.fnmatchcase(profile, p) for p in aws.profiles)
    ):
        desc = f"`{profile}`" if profile else "no `--profile`"
        return ScopeMatch(
            "ask" if can_ask else "refuse",
            f"`{part.text}` uses AWS profile {desc}, which is outside allowed profiles "
            f"({', '.join(aws.profiles)})",
            outside=True,
        )
    if aws.regions and (
        region is None or not any(fnmatch.fnmatchcase(region, r) for r in aws.regions)
    ):
        desc = f"`{region}`" if region else "no `--region`"
        return ScopeMatch(
            "ask" if can_ask else "refuse",
            f"`{part.text}` uses AWS region {desc}, which is outside allowed regions "
            f"({', '.join(aws.regions)})",
            outside=True,
        )
    if not aws.verbs or not _aws_verb_matches(service, action, aws.verbs):
        allowed = ", ".join(aws.verbs) or "none"
        return ScopeMatch(
            "ask" if can_ask else "refuse",
            f"`{part.text}` runs AWS operation `{op}`, which is outside allowed verbs ({allowed})",
            outside=True,
        )
    if direct_safe and _aws_is_read(service, action):
        return ScopeMatch(
            "allow",
            f"`{part.text}` is within `services.aws` read scope (`{op}`"
            + (f", profile `{profile}`" if profile else "")
            + (f", region `{region}`" if region else "")
            + ")",
            outside=True,
            scoped=True,
        )
    return ScopeMatch(
        "ask" if can_ask else "refuse",
        f"`{part.text}` runs mutating AWS operation `{op}`, which requires approval",
        outside=True,
    )


def evaluate_curl_hosts(
    scope: Scope,
    part_text: str,
    hosts: tuple[str, ...],
    *,
    in_gateway_read: bool,
    can_ask: bool,
) -> ScopeMatch | None:
    """Evaluate external `curl` target hosts against `scope.network`."""
    if not scope.configured or not hosts:
        return None
    net = scope.network
    for host in hosts:
        if match_host(host, net.governance_deny_hosts):
            return ScopeMatch(
                "refuse",
                f"`{part_text}` targets host `{host}`, which is forbidden by governance "
                "`network.deny_hosts`",
                governance=True,
            )
        if match_host(host, net.deny_hosts):
            return ScopeMatch(
                "refuse",
                f"`{part_text}` targets host `{host}`, which is forbidden by `network.deny_hosts`",
            )
    if net.mode == "allowlist" and net.hosts:
        outside = [h for h in hosts if not match_host(h, net.hosts)]
        if not outside and in_gateway_read:
            return ScopeMatch(
                "allow",
                f"`{part_text}` targets allowlisted host(s) {', '.join(f'`{h}`' for h in hosts)}",
                outside=False,
                scoped=True,
            )
        if outside:
            allowed = ", ".join(net.hosts)
            bad = ", ".join(f"`{h}`" for h in outside)
            return ScopeMatch(
                "ask" if can_ask else "refuse",
                f"`{part_text}` targets host {bad}, which is outside the allowed network scope "
                f"({allowed})",
            )
    return None


# Options of `ssh` that only say how the connection looks. Any other can start programs here,
# open ports or take another way to another machine (`-o ProxyCommand`, `-F`, `-L`, `-J`, `-p`).
_SSH_FLAGS = frozenset({"-T", "-n", "-q", "-C", "-4", "-6", "-x", "-a"})
_SSH_SETTINGS = re.compile(r"(BatchMode=yes|ConnectTimeout=\d+)", re.IGNORECASE)
_SSH_COPIES = frozenset({"scp", "sftp", "rsync"})


# What one logs in to a server for, and what no local command needs: not in `commands.yaml`.
_STATUS_READ = re.compile(
    r"uptime|nproc|hostname|lscpu|lsblk|free(?: -[bkmgh]+)?"
    r"|systemctl(?: --no-pager)? (?:status|show|is-active|is-enabled|is-failed|list-units|list-timers)"
    r"(?: +--(?:no-pager|all|failed|full)| +(?!-)[\w@.:-]+)*"
    r"|journalctl(?: +--no-pager| +-[bkxe]+| +-[up] +[\w@.:-]+| +-n +\d+"
    r"| +--(?:since|until|unit|lines)[= ](?:[\w@.:-]+|'[\w :.-]+'|\"[\w :.-]+\"))*",
    re.ASCII,
)


def is_status_read(command: str) -> bool:
    return _STATUS_READ.fullmatch(command.strip()) is not None


def _ssh_name(word: str) -> str:
    """The host in `user@host`, `host:path` or `ssh://user@host:22/`."""
    word = re.sub(r"^(ssh|scp|sftp|rsync)://", "", word, flags=re.IGNORECASE)
    return re.split(r"[:/]", word.rpartition("@")[2], maxsplit=1)[0].lower()


_GIT_SSH_URL = re.compile(r"^(?:ssh://|[\w.-]+@[\w.-]+:)", re.IGNORECASE)


def _unwrap_ssh_words(words: list[str]) -> list[str]:
    """Strip `command` / `env` wrappers and resolve a full path on the program name."""
    index = 0
    while index < len(words):
        base = os.path.basename(words[index])
        if base == "command":
            index += 1
            while index < len(words) and words[index] in ("-p", "--"):
                end = words[index] == "--"
                index += 1
                if end:
                    break
            continue
        if base == "env":
            index += 1
            while index < len(words):
                w = words[index]
                if w == "--":
                    index += 1
                    break
                if w.startswith("-") or ("=" in w and not w.startswith("=")):
                    index += 1
                    continue
                break
            continue
        return [base, *words[index + 1 :]]
    return []


def _ssh_jump_hosts(words: list[str]) -> list[str]:
    """Extract jump hosts from `-J host[,host]`, `-Jhost`, and `-o ProxyJump=host[,host]`."""
    found: list[str] = []
    index = 1
    while index < len(words):
        word = words[index]
        if word == "--":
            break
        if word == "-J" and index + 1 < len(words):
            found.extend(words[index + 1].split(","))
            index += 2
            continue
        if word.startswith("-J") and len(word) > 2:
            found.extend(word[2:].split(","))
            index += 1
            continue
        opt_val: str | None = None
        if word == "-o" and index + 1 < len(words):
            opt_val = words[index + 1]
            index += 2
        elif word.startswith("-o") and len(word) > 2:
            opt_val = word[2:]
            index += 1
        else:
            index += 1
            continue
        key, sep, val = opt_val.partition("=")
        if sep and key.lower() == "proxyjump":
            found.extend(val.split(","))
    return [h.strip() for h in found if h.strip()]


def _copy_destination(words: list[str]) -> str | None:
    """Return the destination operand of `scp`/`rsync`, or None if unclear."""
    operands = [w for w in words[1:] if not w.startswith("-")]
    return operands[-1] if len(operands) >= 2 else None


def _parse_ssh_call(words: list[str]) -> tuple[str | None, str, str | None]:
    """Host, remote command, and why the call cannot be judged, if so."""
    index = 1
    while index < len(words) and words[index].startswith("-"):
        word = words[index]
        if word == "-o" and index + 1 < len(words) and _SSH_SETTINGS.fullmatch(words[index + 1]):
            index += 2
        elif word in _SSH_FLAGS:
            index += 1
        else:
            return None, "", f"the option `{word}` is not covered by the scope"
    if index >= len(words):
        return None, "", "no host is given"
    # `ssh` joins the words with spaces, and the shell over there reads the result.
    return words[index], " ".join(words[index + 1 :]), None


def evaluate_ssh(
    scope: Scope,
    part: Part,
    *,
    judge: Callable[[str], Effect | None],
    can_ask: bool,
    mode_allows_write: bool,
    direct_safe: bool,
) -> ScopeMatch | None:
    """Evaluate `ssh HOST COMMAND` against `scope.services.ssh`. `judge` gives the effect of the
    remote command, or None if it is more than a plain read or write."""
    hosts = scope.services.ssh.hosts
    raw_words = _split_words(part.text)
    if not hosts or not raw_words:
        return None
    words = _unwrap_ssh_words(raw_words)
    if not words:
        return None
    program = words[0]
    denied = {_ssh_name(h) for h, access in hosts.items() if access == "deny"}
    if program == "git":
        for word in words[1:]:
            if _GIT_SSH_URL.match(word) and _ssh_name(word) in denied:
                return ScopeMatch(
                    "refuse",
                    f"`{part.text}` names the host `{_ssh_name(word)}`, which `services.ssh` in "
                    "scope.yaml puts off limits",
                )
        return None
    if program not in ("ssh", *_SSH_COPIES):
        return None
    ask: Literal["ask", "refuse"] = "ask" if can_ask else "refuse"
    read_only_names = {_ssh_name(h) for h, access in hosts.items() if access == "read"}
    exact_access = {h.lower(): access for h, access in hosts.items()}
    host, command, problem = _parse_ssh_call(words) if program == "ssh" else (None, "", None)
    named = [host] if host is not None else words[1:]
    if program != "ssh":
        named = [w for w in named if ":" in w or program == "sftp"]
    named = [*named, *_ssh_jump_hosts(words)]
    for word in named:
        if _ssh_name(word) in denied:
            return ScopeMatch(
                "refuse",
                f"`{part.text}` names the host `{_ssh_name(word)}`, which `services.ssh` in "
                "scope.yaml puts off limits",
            )
    if program != "ssh":
        if program == "sftp":
            for word in words[1:]:
                if not word.startswith("-") and _ssh_name(word) in read_only_names:
                    return ScopeMatch(
                        "refuse",
                        f"`{part.text}` opens an interactive transfer session to `{_ssh_name(word)}`, "
                        "which `services.ssh` in scope.yaml lists as read-only",
                    )
        else:
            dest = _copy_destination(words)
            if dest is not None and ":" in dest and _ssh_name(dest) in read_only_names:
                return ScopeMatch(
                    "refuse",
                    f"`{part.text}` writes to `{_ssh_name(dest)}`, which `services.ssh` in "
                    "scope.yaml lists as read-only",
                )
        return None
    if problem is not None or host is None:
        why = problem or "no host is given"
        return ScopeMatch(ask, f"`{part.text}` needs approval: {why}", outside=True)
    exact = exact_access.get(host.lower())
    is_read_host = exact == "read" or (exact is None and _ssh_name(host) in read_only_names)
    if exact is None:
        if is_read_host:
            effect = judge(command) if command else None
            if effect != Effect.READ:
                return ScopeMatch(
                    "refuse",
                    f"`{part.text}` is not provably read-only on `{host}`, which `services.ssh` "
                    "in scope.yaml lists as read-only",
                )
        return ScopeMatch(
            ask,
            f"`{part.text}` needs approval: `{host}` is not listed in `services.ssh.hosts`",
            outside=True,
        )
    effect = judge(command) if command else None
    if exact == "read":
        if effect != Effect.READ:
            return ScopeMatch(
                "refuse",
                f"`{part.text}` is not provably read-only on `{host}`, which `services.ssh` in "
                "scope.yaml lists as read-only",
            )
        if direct_safe:
            return ScopeMatch(
                "allow",
                f"`{part.text}` is within the `read` access to `{host}` in `services.ssh`",
                outside=True,
                scoped=True,
            )
        return ScopeMatch(
            ask,
            f"`{part.text}` runs a command on `{host}` that `services.ssh` does not settle",
            outside=True,
        )
    allowed = effect == Effect.READ or (
        effect == Effect.WRITE and exact == "write" and mode_allows_write
    )
    if allowed and direct_safe:
        return ScopeMatch(
            "allow",
            f"`{part.text}` is within the `{exact}` access to `{host}` in `services.ssh`",
            outside=True,
            scoped=True,
        )
    return ScopeMatch(
        ask,
        f"`{part.text}` runs a command on `{host}` that `services.ssh` does not settle",
        outside=True,
    )
