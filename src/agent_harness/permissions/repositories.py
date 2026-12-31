"""Repository scope shared by Git commands, service plugins and the settings report."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from agent_harness.permissions.effects import Effect
from agent_harness.permissions.lookups import git_lines

_NAME = re.compile(r"[a-zA-Z0-9_.-]+")
_HOST = re.compile(r"[a-zA-Z0-9.-]+(?::[0-9]+)?")
_SSH = re.compile(r"(?:[\w.-]+@)?([\w.-]+):([^/].*)")
GITHUB = "github.com"
HUGGINGFACE = "huggingface.co"
_GIT_COMMANDS = {"push", "pull", "fetch", "clone", "ls-remote", "submodule"}
# Options which do not consume the next word. An unknown option leaves the target unresolved.
_GIT_FLAGS = frozenset(
    """
    -v --verbose -q --quiet -f --force -d --delete --force-with-lease --force-if-includes
    --mirror --prune --prune-tags --dry-run --tags --no-tags --follow-tags --all --branches
    --atomic --porcelain --progress --no-progress --signed --no-signed --no-verify
    -u --set-upstream --no-recurse-submodules --ff-only --ff --no-ff --rebase --no-rebase
    --no-edit --no-checkout -n --bare --single-branch --no-single-branch
    -h --heads --refs --exit-code --symref --get-url --update-shallow --unshallow
""".split()  # noqa: SIM905
)
_GIT_VALUES = {"-b", "--branch", "--depth", "--filter", "--sort", "-o", "--push-option"}


class RepositoryAccess(StrEnum):
    CLOSED = "closed"
    READONLY = "readonly"
    DURABLE = "durable"

    @property
    def rank(self) -> int:
        return _ACCESS.index(self)


_ACCESS = tuple(RepositoryAccess)


@dataclass(frozen=True)
class Repository:
    host: str
    account: str
    name: str

    @property
    def path(self) -> str:
        return f"{self.account}/{self.name}"

    @classmethod
    def parse(cls, host: str, path: str) -> Repository | None:
        parts = path.strip("/").split("/")
        if _HOST.fullmatch(host) and len(parts) == 2 and all(map(valid_name, parts)):
            return cls(host.lower(), parts[0].lower(), parts[1].lower())
        return None


@dataclass(frozen=True)
class RepositoryUse:
    effect: Effect
    target: Repository | None


def valid_name(value: str) -> bool:
    return bool(_NAME.fullmatch(value)) and value not in (".", "..")


def parse_address(address: str) -> Repository | None:
    """Recognize GitHub and OWNER/REPO remotes on hosted Git servers without contacting them."""
    if "://" not in address:
        match = _SSH.fullmatch(address)
        if match is None:
            return None
        host, path = match.groups()
    else:
        try:
            url = urlsplit(address)
            if url.scheme not in ("http", "https", "ssh", "git") or not url.hostname:
                return None
            default_port = {"http": 80, "https": 443, "ssh": 22, "git": 9418}[url.scheme]
            port = url.port
            host = url.hostname if port in (None, default_port) else f"{url.hostname}:{port}"
            path = url.path
        except ValueError:
            return None
    return Repository.parse(host.rstrip("."), path.rstrip("/").removesuffix(".git"))


def checkout_remotes(workspace: Path) -> list[dict[str, str]]:
    """Report effective fetch and push targets. Use Git's URL rewriting and omit login data."""
    directory = str(workspace)
    found = []
    for remote in git_lines(directory, "remote"):
        if remote.startswith("-"):
            continue
        for direction in ("fetch", "push"):
            options = ["--push"] if direction == "push" else []
            for url in git_lines(directory, "remote", "get-url", "--all", *options, remote):
                repo = parse_address(url)
                found.append(
                    {
                        "remote": remote,
                        "direction": direction,
                        "host": repo.host if repo else "",
                        "account": repo.account if repo else "",
                        "name": repo.name if repo else "",
                    }
                )
    return found


def github_origin(directory: str) -> Repository | None:
    urls = git_lines(directory, "remote", "get-url", "origin")
    repo = parse_address(urls[0]) if urls else None
    return repo if repo and repo.host == GITHUB else None


def github_checkout_repos(directory: str) -> tuple[Repository, ...]:
    """Possible default GitHub targets of a CLI command issued in this checkout."""
    return tuple(
        dict.fromkeys(
            repo
            for remote in git_lines(directory, "remote")
            if not remote.startswith("-")
            for url in git_lines(directory, "remote", "get-url", remote)
            if (repo := parse_address(url)) is not None and repo.host == GITHUB
        )
    )


def parse_repository_policy(value: Any) -> dict[str, Any]:
    """Normalize names and validate each level of the repository permission tree."""

    def access(value: Any) -> str:
        if value not in _ACCESS:
            raise ValueError("repository access must be closed, readonly or durable")
        return str(value)

    def node(value: Any, depth: int) -> dict[str, Any]:
        child = ("hosts", "accounts", "repos")[depth]
        if not isinstance(value, dict) or set(value) - {"default", child}:
            raise ValueError(f"repository scope expects default and {child}")
        out = {}
        if "default" in value:
            out["default"] = access(value["default"])
        if child in value:
            mapping = value[child]
            if not isinstance(mapping, dict):
                raise ValueError(f"{child} must be a mapping")
            named = {}
            for name, entry in mapping.items():
                if not isinstance(name, str) or not (
                    _HOST.fullmatch(name) if depth == 0 else valid_name(name)
                ):
                    raise ValueError(f"{child} contains an invalid name")
                key = name.lower()
                if key in named:
                    raise ValueError(f"{child} contains duplicate names")
                named[key] = access(entry) if depth == 2 else node(entry, depth + 1)
            if named:
                out[child] = named
        return out

    return node(value, 0)


def repository_access(tree: dict[str, Any], repo: Repository | None) -> RepositoryAccess:
    fallback = tree.get("default", RepositoryAccess.DURABLE)
    if repo is None:
        return RepositoryAccess(fallback)
    host = tree.get("hosts", {}).get(repo.host, {})
    account = host.get("accounts", {}).get(repo.account, {})
    return RepositoryAccess(
        account.get("repos", {}).get(
            repo.name, account.get("default", host.get("default", fallback))
        )
    )


def has_repository_limits(tree: dict[str, Any]) -> bool:
    return any(
        has_repository_limits(value)
        if isinstance(value, dict)
        else value != RepositoryAccess.DURABLE
        for value in tree.values()
    )


def git_repository_uses(
    directory: str | None, words: list[str | None], effect: Effect
) -> tuple[RepositoryUse, ...]:
    """Resolve ordinary Git network commands. Keep ambiguous invocations unresolved."""
    if not words:
        return ()
    command, *args = words
    if command not in _GIT_COMMANDS:
        # Some remote management operations contact a server.
        if command == "remote" and args and args[0] in ("show", "update", "prune"):
            return (RepositoryUse(Effect.UNKNOWN, None),)
        if command is None or command.startswith("-"):
            return (RepositoryUse(Effect.UNKNOWN, None),)
        if (
            effect == Effect.UNKNOWN
            and directory
            and valid_name(command)
            and git_lines(directory, "config", "--get", f"alias.{command}")
        ):
            return (RepositoryUse(Effect.UNKNOWN, None),)
        return ()
    push = command == "push"
    remote_effect = (
        (Effect.DESTRUCTIVE if effect == Effect.DESTRUCTIVE else Effect.WRITE)
        if push
        else Effect.READ
    )
    unknown = (RepositoryUse(remote_effect, None),)
    if command == "submodule" and args[:1] == ["status"]:
        return ()
    if directory is None or command == "submodule":
        return unknown
    if any(arg and arg.startswith("--recurse-submodules") for arg in args):
        return unknown
    explicit = _git_repository_argument(args)
    if explicit is None:
        return unknown
    if "--all" in args and command == "fetch":
        urls = [
            url
            for remote in git_lines(directory, "remote")
            for url in git_lines(directory, "remote", "get-url", remote)
        ]
        return tuple(RepositoryUse(Effect.READ, parse_address(url)) for url in urls) or unknown
    name = explicit
    if not name and command not in ("clone", "ls-remote"):
        branch = git_lines(directory, "symbolic-ref", "--short", "HEAD")
        keys = [f"branch.{branch[0]}.remote"] if branch else []
        if push:
            keys = ([f"branch.{branch[0]}.pushRemote"] if branch else []) + [
                "remote.pushDefault",
                *keys,
            ]
        remotes = git_lines(directory, "remote")
        name = next(
            (values[0] for key in keys if (values := git_lines(directory, "config", "--get", key))),
            remotes[0] if len(remotes) == 1 else "origin",
        )
    if not name or name.startswith("-"):
        return unknown
    options = ["--push"] if push else []
    urls = git_lines(directory, "remote", "get-url", "--all", *options, name)
    if not urls and parse_address(name):
        if push and git_lines(directory, "config", "--get-regexp", r"^url\..*\.pushinsteadof$"):
            return unknown
        urls = git_lines(directory, "ls-remote", "--get-url", "--", name)
    return tuple(RepositoryUse(remote_effect, parse_address(url)) for url in urls) or unknown


def _git_repository_argument(args: list[str | None]) -> str | None:
    name = option_name = ""
    words = iter(args)
    for arg in words:
        if arg is None:
            return None
        option, joined, value = arg.partition("=")
        if not arg.startswith("-"):
            name = name or arg
        elif arg == "--":
            name = name or next(words, "")
            break
        elif option == "--repo":
            if option_name:
                return None
            option_name = value if joined else next(words, None)
            if not option_name:
                return None
        elif option in _GIT_VALUES:
            if not joined and next(words, None) is None:
                return None
        elif option not in _GIT_FLAGS:
            return None
    return None if name and option_name else name or option_name


_GH_API_PATH = re.compile(r"^/repos/([^/]+)/([^/]+)(?:/|$)")
_FORGE_API_PATH = re.compile(r"^/api/v1/repos/([^/]+)/([^/]+)(?:/|$)")
_HF_API_PATH = re.compile(r"^/api/(?:models|datasets|spaces)/([^/]+)/([^/]+)(?:/|$)")
_HF_WEB_PATH = re.compile(r"^/(?:(?:datasets|spaces)/)?([^/]+)/([^/]+)(?:/|$)")
_REPO_WEB_PATH = re.compile(r"^/([^/]+)/([^/]+)(?:/|$)")
_GH_NON_REPO_FIRST = frozenset(
    {
        "login",
        "logout",
        "signup",
        "settings",
        "notifications",
        "explore",
        "topics",
        "trending",
        "marketplace",
        "features",
        "pricing",
        "enterprise",
        "orgs",
        "users",
        "search",
        "issues",
        "pulls",
        "new",
        "about",
    }
)
_HF_NON_REPO_FIRST = frozenset(
    {
        "api",
        "login",
        "join",
        "settings",
        "models",
        "datasets",
        "spaces",
        "docs",
        "blog",
        "papers",
        "collections",
        "organizations",
        "pricing",
        "enterprise",
    }
)


def parse_api_url(url: str) -> tuple[bool, Repository | None]:
    """Recognize repository URLs on GitHub, Hugging Face, and Forgejo/Gitea APIs.

    Returns `(recognized, repo)`. `recognized=True, repo=None` means a repository API endpoint
    whose target repository could not be determined (such as GraphQL).
    """
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False, None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False, None
    default_port = 80 if parsed.scheme == "http" else 443
    port = parsed.port
    host = parsed.hostname.lower().rstrip(".")
    host_with_port = host if port in (None, default_port) else f"{host}:{port}"
    path = parsed.path

    if host == "api.github.com":
        if match := _GH_API_PATH.match(path):
            return True, Repository.parse(GITHUB, f"{match.group(1)}/{match.group(2)}")
        if path.rstrip("/") == "/graphql":
            return True, None
        return False, None
    if host in (GITHUB, "raw.githubusercontent.com"):
        if match := _REPO_WEB_PATH.match(path):
            owner, name = match.group(1), match.group(2).removesuffix(".git")
            if host == GITHUB and owner.lower() in _GH_NON_REPO_FIRST:
                return False, None
            return True, Repository.parse(GITHUB, f"{owner}/{name}")
        return False, None
    if host == HUGGINGFACE:
        if match := _HF_API_PATH.match(path):
            return True, Repository.parse(HUGGINGFACE, f"{match.group(1)}/{match.group(2)}")
        if match := _HF_WEB_PATH.match(path):
            owner, name = match.group(1), match.group(2).removesuffix(".git")
            if owner.lower() in _HF_NON_REPO_FIRST:
                return False, None
            return True, Repository.parse(HUGGINGFACE, f"{owner}/{name}")
        return False, None
    if match := _FORGE_API_PATH.match(path):
        return True, Repository.parse(host_with_port, f"{match.group(1)}/{match.group(2)}")
    return False, None


def curl_repository_uses(urls: list[str], *, only_gets: bool) -> tuple[RepositoryUse, ...]:
    effect = Effect.READ if only_gets else Effect.WRITE
    uses: list[RepositoryUse] = []
    for url in urls:
        recognized, repo = parse_api_url(url)
        if recognized:
            uses.append(RepositoryUse(effect, repo))
    return tuple(uses)
