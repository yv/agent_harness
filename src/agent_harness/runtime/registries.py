"""What one command in the sandbox gets to work with package registries.

Two things, both made anew for each command and gone after it: copies of settings files without
the logins in them, and a route through the gateway. They are in a directory that only this command
can read. The real files are never changed. Design: proposals/registry_logins_concept.md.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import tempfile
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

import certifi

from agent_harness.permissions.access import AccessRules
from agent_harness.permissions.credentials import (
    CredentialRules,
    discover_workspace,
    read_credential_file,
)
from agent_harness.permissions.registries import (
    ADDRESS_VARIABLES,
    BUN,
    HOME_FILES,
    NPMRC,
    PIP,
    UV,
    YARN,
    Reach,
    Settings,
    SettingsError,
    bun_file,
    bun_settings,
    cleaned,
    expand,
    has_secret,
    kind_of,
    merged_npmrc,
    merged_pip,
    merged_uv,
    parse_toml,
    read_general,
    read_pyproject,
    read_settings,
    read_variables,
    uv_settings,
    without_logins,
)
from agent_harness.permissions.scope import EMPTY_SCOPE, Scope, match_host
from agent_harness.runtime.gateway import Gateway, Route
from agent_harness.runtime.gradle import write_route

logger = logging.getLogger(__name__)

# Which variable names the copy for the tool.
_COPIES = {
    NPMRC: ("npm_config_userconfig", "npmrc"),
    PIP: ("PIP_CONFIG_FILE", "pip.conf"),
    UV: ("UV_CONFIG_FILE", "uv.toml"),
}
_BUN_CAFILE = re.compile(r"\bca(?:file)?(?:\[\])?[\"']?\s*=")
_CAFILE = re.compile(r"^\s*cafile\s*=\s*[\"']?(.+?)[\"']?\s*$", re.MULTILINE)
# In place of a login that the gateway holds, so that `${NPM_TOKEN}` still has a value.
HELD = "held-by-the-harness"


@dataclass
class Prepared:
    """For one command: the directory with its files, and its route if it has one."""

    # Sourced by the shell before the command. Not on the command line, which others can see.
    directory: str = ""
    route: Route | None = None
    unreadable: frozenset[str] = frozenset()

    @property
    def prefix(self) -> str:
        return f". {shlex.quote(f'{self.directory}/env')}\n" if self.directory else ""


@dataclass
class _Found:
    settings: Settings = field(default_factory=Settings)
    # The copies, by the kind of file.
    copies: dict[str, str] = field(default_factory=dict)
    unreadable: set[str] = field(default_factory=set)
    authorities: list[str] = field(default_factory=list)
    # The settings of bun for a command with a route, if it cannot use the files themselves, or
    # what is wrong with them.
    bun: dict | str | None = None


class LoginStore:
    """Which login of the user a project may use, as the user answered. Not in the workspace."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def _read(self) -> dict[str, list[list[str]]]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as error:
            logger.warning("cannot read %s: %s", self.path, error)
            return {}
        return data if isinstance(data, dict) else {}

    def allowed(self, project: str) -> frozenset[Reach]:
        entries = self._read().get(project)
        return frozenset(
            Reach(e[0], e[1])
            for e in (entries if isinstance(entries, list) else [])
            if isinstance(e, list) and len(e) == 2 and all(isinstance(x, str) and x for x in e)
        )

    def allow(self, project: str, reaches: Iterable[Reach]) -> None:
        data = self._read()
        both = self.allowed(project) | {r for r in reaches if r.variable}
        data[project] = sorted([r.host, r.variable] for r in both)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(self.path)


def _unusable(problem: str) -> str:
    """A copy that uv or bun refuses to read, and shows. Other package managers are not affected."""
    return f"Not usable in the sandbox: {' '.join(problem.split())}\n"


class Registries:
    """The registries of a session: one workspace, one home directory, one gateway."""

    def __init__(
        self,
        workspace: str | Path,
        rules: AccessRules,
        *,
        env: Mapping[str, str],
        store: LoginStore,
        home: Path | None = None,
        skip_dirs: frozenset[str] = frozenset(),
        gateway: Gateway | None = None,
        scope: Scope = EMPTY_SCOPE,
    ) -> None:
        self.workspace = os.path.realpath(workspace)
        self.rules = rules
        self.env = dict(env)
        self.store = store
        self.home = home or Path.home()
        self.gateway = gateway or Gateway(self.env)
        self.scope = scope
        self.skip_dirs = skip_dirs

    def _find(self, project_files: tuple[str, ...] | None = None) -> _Found:
        """Read the files as they are now. Raises SettingsError with the name of the file."""
        if project_files is None:
            found = discover_workspace(self.workspace, CredentialRules(skip_dirs=self.skip_dirs))
            if not found.complete:
                raise SettingsError("workspace registry discovery was incomplete")
            project_files = found.registry_projects
        out = _Found()
        texts: dict[str, list[tuple[str, str]]] = {NPMRC: [], PIP: [], UV: []}
        hidden: set[str] = set()
        # What bun reads: name, text and whether it is in the home directory.
        for_bun: dict[str, list[tuple[str, str, bool]]] = {NPMRC: [], BUN: []}

        def read(path: str, kind: str, home: bool) -> tuple[str, str] | None:
            shown = path.replace(str(self.home), "~", 1) if home else path
            try:
                text = read_credential_file(path)
                secret = has_secret(kind, text)
                if secret:
                    hidden.add(kind)
                    out.unreadable.add(os.path.realpath(path))
                # Those of pnpm are not for bun.
                if kind in for_bun and kind_of(path) == kind and "/pnpm/" not in path:
                    for_bun[kind].append((shown, text, home))
                read_settings(out.settings, kind, text, self.env, home=home)
                copy = cleaned(kind, text)
            except FileNotFoundError:
                return None
            except (OSError, UnicodeDecodeError, SettingsError) as error:
                raise SettingsError(f"{shown} cannot be used: {error}") from None
            if home and kind == BUN:
                file = (parse_toml(text).get("install") or {}).get("cafile")
                if isinstance(file, str):
                    out.authorities.append(os.path.join(os.path.dirname(path), file))
            if home and kind == NPMRC:
                out.authorities += [expand(p, self.env) for p in _CAFILE.findall(text)]
            return (shown, copy) if home or secret else None

        for kind, paths in HOME_FILES.items():
            for name in paths:
                try:
                    found = read(str(self.home / name[2:]), kind, True)
                except SettingsError as error:
                    if kind != BUN:
                        raise
                    out.bun = str(error)
                    continue
                if found and kind in texts:
                    texts[kind].append(found)
        projects: list[tuple[str, str]] = []
        for path in project_files:
            if path.endswith("/pyproject.toml"):
                try:
                    read_pyproject(out.settings, read_credential_file(path), self.env)
                except (OSError, UnicodeDecodeError, SettingsError):
                    pass  # uv says what is wrong with it
                continue
            kind = kind_of(path)
            if kind in (None, YARN):
                continue
            try:
                found = read(path, kind, False)
            except SettingsError as error:
                if kind != BUN:
                    raise
                out.bun = str(error)
                continue
            # Those of uv are put together in `_uv_copy`.
            if found and kind == NPMRC:
                projects.append(found)
        read_variables(out.settings, self.env)
        read_general(out.settings, self.home)
        for kind in hidden:
            if kind == NPMRC:
                try:
                    merged = merged_npmrc(projects)
                except SettingsError as error:
                    names = ", ".join(name for name, _ in projects)
                    raise SettingsError(f"{names} cannot be used together: {error}") from None
                out.copies[kind] = "\n".join([*(t for _, t in texts[kind]), merged])
            elif kind == UV:
                out.copies[kind] = self._uv_copy(project_files)
            elif texts.get(kind):
                out.copies[kind] = merged_pip(t for _, t in texts[kind])
        # A `cafile` in the settings would replace the certificate of the gateway.
        own = any(_BUN_CAFILE.search(text) for files in for_bun.values() for _, text, _ in files)
        if out.bun is None and (own or hidden & for_bun.keys()):
            try:
                out.bun = bun_settings(for_bun[NPMRC], for_bun[BUN], self.env)
            except SettingsError as error:
                out.bun = f"{error}, and a login or a certificate is involved"
        return out

    def _uv_copy(self, project_files: tuple[str, ...]) -> str:
        """uv's settings of the project and of the user in one file. Which directory's settings uv
        would take is not known here, so those of the project have to be the same."""
        found: dict[str, dict] = {}
        for path in project_files:
            directory, name = os.path.split(path)
            # `uv.toml` comes first, and replaces what `pyproject.toml` next to it says.
            if name in (".npmrc", "bunfig.toml") or directory in found:
                continue
            try:
                text = read_credential_file(path)
                settings = uv_settings(text, pyproject=name == "pyproject.toml")
            except FileNotFoundError:
                continue
            except (OSError, UnicodeDecodeError, SettingsError) as error:
                return _unusable(f"{path} cannot be used: {error}")
            if settings or name == "uv.toml":
                found[directory] = settings
        kinds = [s for i, s in enumerate(found.values()) if s not in list(found.values())[:i]]
        if len(kinds) > 1:
            names = ", ".join(sorted(found))
            return _unusable(f"the settings of uv in {names} differ, and a login is involved")
        try:
            user = parse_toml(read_credential_file(self.home / HOME_FILES[UV][0][2:]))
        except FileNotFoundError:
            user = {}
        return merged_uv(kinds[0] if kinds else {}, user)

    def _route(self, settings: Settings, reach: frozenset[Reach]) -> Route:
        approved = reach | self.store.allowed(self.workspace)
        deny = self.scope.network.deny_hosts
        scoped_hosts = (
            frozenset(self.scope.network.hosts)
            if self.scope.network.mode == "allowlist"
            else frozenset()
        )
        # `network.hosts` says what may be reached. A registry of the user that is listed there is
        # still a registry: it gets its login, and commands can only read from it.
        fixed = frozenset(self.rules.downloads)
        named = settings.home_hosts | {r.host for r in approved}
        registries = frozenset(
            h for h in frozenset(self.rules.registries) | (named - fixed) if not match_host(h, deny)
        )
        downloads = frozenset(
            h for h in fixed | (scoped_hosts - registries) if not match_host(h, deny)
        )
        logins, pending = [], {}
        for login in settings.logins:
            if match_host(login.host, deny):
                continue
            wanted = Reach(login.host, login.variable)
            if login.home or not login.variable or wanted in approved:
                logins.append(login)
            elif login.host not in downloads:
                pending.setdefault(login.host, wanted)
        return Route(
            registries=registries,
            downloads=downloads,
            logins=tuple(logins),
            pending=pending,
            posts=tuple(re.compile(p) for p in self.rules.posts),
            blocked_hosts=deny,
        )

    def _proxy_variables(
        self, address: str, directory: str, settings: Settings, own_loopback: bool
    ) -> dict[str, str]:
        bundle, own = f"{directory}/authorities.pem", f"{directory}/gateway.pem"
        # A registry on this machine is asked directly, unless it needs a login or the command, with
        # a loopback of its own, does not reach it.
        hosts = {entry.host for entry in settings.logins}
        if own_loopback:
            hosts |= settings.home_hosts
        local = any(host.split(":")[0] in ("localhost", "127.0.0.1") for host in hosts)
        direct = "" if local else "localhost,127.0.0.1,::1"
        out = {
            **dict.fromkeys(("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"), address),
            **dict.fromkeys(("NO_PROXY", "no_proxy", "npm_config_noproxy"), direct),
            # What a file says about a proxy or certificates is for the gateway.
            "npm_config_proxy": address,
            "npm_config_https_proxy": address,
            "npm_config_cafile": bundle,
            "NODE_EXTRA_CA_CERTS": own,
            # For install scripts that call `fetch`. Node 22 warns about it in every program.
            "NODE_USE_ENV_PROXY": "1",
            "NODE_NO_WARNINGS": "1",
            **dict.fromkeys(
                ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", "PIP_CERT"), bundle
            ),
            "GIT_SSL_CAINFO": bundle,
            # Before what the settings of Cargo say.
            "CARGO_HTTP_PROXY": address,
            "CARGO_HTTP_CAINFO": bundle,
            # The certificates of the system do not include this one. The other name is that of
            # older versions of uv; newer ones print a warning about it.
            "UV_SYSTEM_CERTS": "false",
            **({"UV_NATIVE_TLS": "false"} if "UV_NATIVE_TLS" in self.env else {}),
            # `sharp` calls `brew` while it installs, and nobody should be asked about this host.
            "HOMEBREW_NO_ANALYTICS": "1",
            # These are off in a sandbox without any network, where waiting has no use.
            "npm_config_fetch_retries": "2",
            "CARGO_NET_RETRY": "3",
            "UV_HTTP_RETRIES": "3",
        }
        for login in settings.logins:
            out |= dict.fromkeys(login.variable.split(), HELD)
        for name in ADDRESS_VARIABLES:
            if name in self.env:
                out[name] = without_logins(expand(self.env[name], self.env))
        return out

    def _bun_options(self, directory: str, settings: dict | str) -> str:
        """Only for a command with a route: `--config` replaces a project's `bunfig.toml` for
        `bun test` too. It is the one way to name a file that every version of bun takes."""
        if isinstance(settings, str):
            text = _unusable(settings)
        else:
            text = bun_file(settings, f"{directory}/authorities.pem")
        file = Path(directory, "bunfig.toml")
        file.write_text(text, encoding="utf-8")
        return f"{self.env.get('BUN_OPTIONS', '')} --config={file}".strip()

    def container_route(
        self, directory: Path, shown_as: str, address: str
    ) -> tuple[Route, dict[str, str]]:
        """Prepare registry settings and restrict them to the session's explicit hosts."""
        found = self._find()
        route = self._route(found.settings, frozenset())
        hosts = frozenset(self.scope.network.hosts)
        # Known package hosts retain the registry method restrictions. User-approved
        # login destinations do too. Only other explicitly named hosts are general.
        registry_hosts = route.registries & hosts
        download_hosts = (frozenset(self.rules.downloads) - registry_hosts) & hosts
        route.registries = registry_hosts
        route.downloads = download_hosts
        route.general = hosts - registry_hosts - download_hosts
        route.container = True
        route.rules = self.scope.network.rules
        route.logins = tuple(login for login in route.logins if login.host in registry_hosts)
        route.pending = {}

        variables = self._proxy_variables(address, shown_as, found.settings, True)
        for kind, content in found.copies.items():
            variable, filename = _COPIES[kind]
            (directory / filename).write_text(content, encoding="utf-8")
            variables[variable] = f"{shown_as}/{filename}"
        for cafile in found.authorities:
            self.gateway.trust(os.path.expanduser(cafile))
        return route, variables

    @contextmanager
    def prepare(
        self,
        parent: str,
        *,
        routed: bool = False,
        reach: frozenset[Reach] = frozenset(),
        own_loopback: bool = False,
        project_files: tuple[str, ...] | None = None,
    ) -> Iterator[Prepared]:
        """The files and the route for one command, in a new directory below `parent`. With
        `own_loopback` the command reaches the gateway through a socket in there. Raises
        SettingsError if a command with a route would work with other settings than the user's."""
        try:
            found = self._find(project_files)
        except SettingsError:
            if routed:
                raise
            found = _Found()
        if not routed and not found.copies:
            yield Prepared(unreadable=frozenset(found.unreadable))
            return
        directory = tempfile.mkdtemp(dir=parent)
        try:
            variables: dict[str, str] = {}
            for kind, text in found.copies.items():
                variable, name = _COPIES[kind]
                Path(directory, name).write_text(text, encoding="utf-8")
                variables[variable] = f"{directory}/{name}"
            if not routed:
                self._write(directory, variables)
                yield Prepared(directory, unreadable=frozenset(found.unreadable))
                return
            for file in found.authorities:
                try:
                    self.gateway.trust(os.path.expanduser(file))
                except OSError as error:
                    raise SettingsError(f"the cafile {file} cannot be used: {error}") from None
            certificate = self.gateway.certificate
            Path(directory, "gateway.pem").write_bytes(certificate)
            Path(directory, "authorities.pem").write_bytes(
                Path(certifi.where()).read_bytes() + b"\n" + certificate
            )
            route = self._route(found.settings, reach)
            with self.gateway.open(route, directory if own_loopback else "") as address:
                variables |= self._proxy_variables(address, directory, found.settings, own_loopback)
                write_route(directory, address, certificate)
                if found.bun is not None:
                    variables["BUN_OPTIONS"] = self._bun_options(directory, found.bun)
                self._write(directory, variables)
                yield Prepared(directory, route, frozenset(found.unreadable))
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    @staticmethod
    def _write(directory: str, variables: Mapping[str, str]) -> None:
        lines = [f"export {name}={shlex.quote(value)}\n" for name, value in variables.items()]
        Path(directory, "env").write_text("".join(lines), encoding="utf-8")
