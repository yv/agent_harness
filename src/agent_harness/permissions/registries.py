"""The settings of package managers: which registries they name, and which logins.

A file of settings (`.npmrc`, `pip.conf`, `uv.toml`) can hold a login next to settings that a
command needs. A file without a literal secret stays readable. For one with a secret there is a
copy without it (`cleaned`), and the login goes to the gateway (`runtime.gateway`), which adds it to
requests to its host. Only text is judged here. Design: proposals/registry_logins_concept.md.
"""

from __future__ import annotations

import base64
import binascii
import configparser
import io
import json
import netrc
import re
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlsplit

NPMRC, PIP, UV, YARN = "npmrc", "pip", "uv", "yarn"
_HOME_NPMRC = (
    "~/.npmrc",
    "~/.config/pnpm/rc",
    "~/.config/pnpm/auth.ini",
    "~/Library/Preferences/pnpm/rc",
    "~/Library/Preferences/pnpm/auth.ini",
)
_HOME_PIP = (
    "~/.pip/pip.conf",
    "~/.config/pip/pip.conf",
    "~/Library/Application Support/pip/pip.conf",
)
# In the order in which they are read: a later one wins.
HOME_FILES = {NPMRC: tuple(reversed(_HOME_NPMRC)), PIP: _HOME_PIP, UV: ("~/.config/uv/uv.toml",)}
UV_STORE = "~/.local/share/uv/credentials/credentials.toml"
_KINDS = {".npmrc": NPMRC, "pip.conf": PIP, "uv.toml": UV, ".yarnrc.yml": YARN}

# Variables with addresses of indexes, maybe with a login in them.
ADDRESS_VARIABLES = (
    "UV_DEFAULT_INDEX",
    "UV_INDEX",
    "UV_INDEX_URL",
    "UV_EXTRA_INDEX_URL",
    "PIP_INDEX_URL",
    "PIP_EXTRA_INDEX_URL",
    "npm_config_registry",
    "NPM_CONFIG_REGISTRY",
)

_URL = re.compile(r"https?://[^\s\"'<>,;]+")
_USER = re.compile(r"(?P<scheme>https?://)(?P<user>[^\s\"'/@]+)@")
_VARIABLE = re.compile(r"\$\{(\w+)\??\}")
_YARN_SECRET = re.compile(r"^\s*npmAuth(?:Token|Ident):\s*(?![\"']?\$\{\w+\})\S", re.MULTILINE)
_SCOPED = re.compile(r"//(?P<where>[^:]+(?::\d+)?[^:]*):(?P<name>[\w-]+)")
# Settings of npm and pnpm that hold a login, or name a program that prints one.
_NPM_SECRETS = {"_auth", "_authtoken", "_password", "key", "tokenhelper"}


class SettingsError(ValueError):
    """A file that cannot be understood, so that going on could mean another registry."""


@dataclass(frozen=True, order=True)
class Reach:
    """What the user is asked about: a host, and the variable whose value it would get."""

    host: str
    variable: str = ""


@dataclass(frozen=True)
class Login:
    host: str
    header: str = field(repr=False)
    path: str = "/"
    # Where it comes from. What a file of the workspace says could have been written by the agent.
    home: bool = False
    # The variable of the user that it is made from, if a file only names one.
    variable: str = ""
    # For a whole host and any program (netrc): only used if a setting names the host as registry.
    general: bool = False


@dataclass
class Settings:
    """What some files say together."""

    logins: list[Login] = field(default_factory=list)
    # Hosts that are named as registries, by files of the home directory and by others.
    home_hosts: set[str] = field(default_factory=set)
    # Names of uv's indexes, with their address and whether the home directory says so.
    indexes: dict[str, tuple[str, bool]] = field(default_factory=dict)
    # Whether a file has a secret written out in it.
    secret: bool = False


def kind_of(path: str) -> str | None:
    """Which settings a file holds, if its content decides whether it is a credential."""
    parts = path.split("/")
    if parts[-2:-1] == ["pnpm"] and parts[-1] in ("rc", "auth.ini"):
        return NPMRC
    return _KINDS.get(parts[-1])


def host_of(url: str) -> str:
    """`HOST`, or `HOST:PORT` for a port that is not the one of https."""
    split = urlsplit(url)
    host = (split.hostname or "").lower()
    port = split.port or (80 if split.scheme == "http" else 443)
    return host if port == 443 else f"{host}:{port}"


def basic(user: str, password: str) -> str:
    return "Basic " + base64.b64encode(f"{user}:{password}".encode()).decode()


def expand(text: str, env: Mapping[str, str]) -> str:
    return _VARIABLE.sub(lambda m: env.get(m[1], m[0]), text)


def _is_literal(value: str) -> bool:
    return bool(_VARIABLE.sub("", value).strip())


def without_logins(text: str) -> str:
    """The text without a user or password in any of its addresses."""
    return _USER.sub(r"\g<scheme>", text)


def _npm_lines(text: str) -> Iterable[tuple[str, str, str]]:
    """Each line, with the name and value of its setting (both empty if it has none)."""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped[0] in "#;":
            yield line, "", ""
            continue
        if stripped.startswith("["):
            raise SettingsError("a section in it")
        name, _, value = stripped.partition("=")
        yield line, name.strip().strip("\"'"), value.strip().strip("\"'")


def _is_npm_secret(name: str) -> bool:
    return name.rsplit(":", 1)[-1].lower() in _NPM_SECRETS


def has_secret(kind: str, text: str) -> bool:
    """Whether a login is written out in the file, and not only the name of a variable."""
    if any(_is_literal(m["user"].replace(":", "")) for m in _USER.finditer(text)):
        return True
    if kind == NPMRC:
        return any(_is_npm_secret(n) and _is_literal(v) for _, n, v in _npm_lines(text) if n)
    return kind == YARN and bool(_YARN_SECRET.search(text))


def cleaned(kind: str, text: str) -> str:
    """The settings without the logins."""
    if kind == NPMRC:
        lines = [line for line, name, _ in _npm_lines(text) if not (name and _is_npm_secret(name))]
        text = "\n".join(lines) + "\n"
    return without_logins(text)


def merged_npmrc(texts: list[tuple[str, str]]) -> str:
    """One file for several of the same project, `(name, cleaned text)`. Which of them npm would
    read depends on the directory, so they may not say different things."""
    seen: dict[str, tuple[str, str]] = {}
    for where, text in texts:
        for _, name, value in _npm_lines(text):
            if name and not name.endswith("[]"):
                if name in seen and seen[name][1] != value:
                    raise SettingsError(f"it sets {name} differently from {seen[name][0]}")
                seen[name] = (where, value)
    return "\n".join(text for _, text in texts)


def _of_address(url: str, env: Mapping[str, str], home: bool) -> Login | None:
    match = _USER.match(url)
    if match is None:
        return None
    variables = _VARIABLE.findall(match["user"])
    user, _, password = expand(match["user"], env).partition(":")
    return Login(
        host_of(without_logins(url)),
        basic(unquote(user), unquote(password)),
        home=home,
        variable=" ".join(variables),
    )


def _add_addresses(out: Settings, text: str, env: Mapping[str, str], home: bool) -> None:
    for url in _URL.findall(text):
        url = expand(url, env) if "${" in url.split("@")[-1] else url
        try:
            login = _of_address(url, env, home)
            host = host_of(without_logins(url))
        except ValueError:
            continue
        if login is not None:
            out.logins.append(login)
        if home and host:
            out.home_hosts.add(host)


def _add_npmrc(out: Settings, text: str, env: Mapping[str, str], home: bool) -> None:
    default = "registry.npmjs.org/"
    found: dict[str, dict[str, str]] = {}
    for _, name, value in _npm_lines(text):
        name = expand(name, env)
        if name == "registry" or name.endswith(":registry"):
            _add_addresses(out, value, env, home)
            if name == "registry":
                default = without_logins(expand(value, env)).partition("//")[2]
        match = _SCOPED.fullmatch(name)
        if match is not None:
            found.setdefault(match["where"], {})[match["name"].lower()] = value
        elif name.lower() in ("_auth", "_authtoken", "_password", "username"):
            found.setdefault("", {})[name.lower()] = value
    for where, values in found.items():
        host, _, path = (where or default).partition("/")
        token, auth = values.get("_authtoken"), values.get("_auth")
        password = values.get("_password")
        used = [v for v in (token, auth, password) if v]
        if not used:
            continue
        variables = _VARIABLE.findall(used[0])
        if any(v not in env for v in variables):
            continue
        if token:
            header = f"Bearer {expand(token, env)}"
        elif auth:
            header = f"Basic {expand(auth, env)}"
        else:
            try:
                plain = base64.b64decode(expand(password or "", env)).decode()
            except (binascii.Error, UnicodeDecodeError):
                raise SettingsError("a _password in it that is not base64") from None
            header = basic(expand(values.get("username", ""), env), plain)
        if "\n" in header or "\r" in header:
            raise SettingsError("a login in it with a line break")
        path = "/" + path.strip("/")
        host = host.lower().removesuffix(":443")
        out.logins.append(Login(host, header, path, home, " ".join(variables)))
        if home:
            out.home_hosts.add(host)


def _add_indexes(out: Settings, data: Mapping, home: bool) -> None:
    for index in data.get("index") or ():
        if isinstance(index, dict) and index.get("name") and index.get("url"):
            out.indexes.setdefault(str(index["name"]), (str(index["url"]), home))


def read_settings(
    out: Settings, kind: str, text: str, env: Mapping[str, str], *, home: bool
) -> None:
    """Add what a file says. Raises SettingsError if it cannot be understood."""
    out.secret |= has_secret(kind, text)
    if kind == NPMRC:
        _add_npmrc(out, text, env, home)
    elif kind in (PIP, UV):
        _add_addresses(out, text, env, home)
    if kind == UV:
        _add_indexes(out, parse_toml(text), home)


def parse_toml(text: str) -> dict:
    try:
        return tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise SettingsError(f"it is not TOML: {exc}") from None


# What uv only takes from `pyproject.toml`, where it also finds it if another file has the settings.
_UV_PROJECT_ONLY = frozenset(
    ["sources", "workspace", "managed", "package", "default-groups", "dependency-groups"]
    + ["dev-dependencies", "build-backend", "conflicts", "environments", "required-environments"]
    + ["override-dependencies", "constraint-dependencies", "build-constraint-dependencies"]
    + ["exclude-dependencies"]
)


def uv_settings(text: str, *, pyproject: bool) -> dict:
    data = parse_toml(text)
    if pyproject:
        data = (data.get("tool") or {}).get("uv") or {}
        data = {k: v for k, v in data.items() if k not in _UV_PROJECT_ONLY}
    return data


def _toml(value: object) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, str):
        # What JSON escapes, TOML reads in the same way.
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")
    if isinstance(value, dict):
        return "{" + ", ".join(f"{_toml(k)} = {_toml(v)}" for k, v in value.items()) + "}"
    if isinstance(value, list):
        return "[" + ", ".join(map(_toml, value)) + "]"
    return value.isoformat() if hasattr(value, "isoformat") else str(value)


def merged_uv(project: dict, user: dict) -> str:
    """One file with what uv makes of both: the project wins, and its lists come first. uv reads
    only the one file that it is given by name, and neither of these."""

    def merge(first: dict, second: dict) -> dict:
        out = dict(first)
        for key, value in second.items():
            mine = out.get(key)
            if isinstance(mine, dict) and isinstance(value, dict):
                out[key] = merge(mine, value)
            elif isinstance(mine, list) and isinstance(value, list):
                out[key] = [*mine, *value]
            elif key not in out:
                out[key] = value
        return out

    merged = merge(project, user)
    return without_logins("".join(f"{_toml(k)} = {_toml(v)}\n" for k, v in merged.items()))


def merged_pip(texts: Iterable[str]) -> str:
    """One pip.conf with what pip makes of several: the later one wins, setting by setting."""
    merged: dict[str, dict[str, str]] = {}
    for text in texts:
        parser = configparser.RawConfigParser()
        try:
            parser.read_string(text)
        except configparser.Error as exc:
            raise SettingsError(f"it is not a pip.conf: {exc}") from None
        for section in parser.sections():
            merged.setdefault(section, {}).update(parser.items(section))
    out = configparser.RawConfigParser()
    out.read_dict(merged)
    buffer = io.StringIO()
    out.write(buffer)
    return buffer.getvalue()


def read_pyproject(out: Settings, text: str, env: Mapping[str, str]) -> None:
    uv = (parse_toml(text).get("tool") or {}).get("uv") or {}
    _add_indexes(out, uv, False)
    for index in uv.get("index") or ():
        if isinstance(index, dict) and isinstance(index.get("url"), str):
            _add_addresses(out, index["url"], env, False)


def read_variables(out: Settings, env: Mapping[str, str]) -> None:
    """Addresses and logins that the user's environment holds."""
    for name in ADDRESS_VARIABLES:
        if name in env:
            _add_addresses(out, env[name], env, True)
    for name, (url, home) in out.indexes.items():
        upper = re.sub(r"[^A-Z0-9]", "_", name.upper())
        user, password = f"UV_INDEX_{upper}_USERNAME", f"UV_INDEX_{upper}_PASSWORD"
        if password in env or user in env:
            header = basic(env.get(user, ""), env.get(password, ""))
            variable = password if password in env else user
            out.logins.append(Login(host_of(url), header, home=home, variable=variable))


def read_general(out: Settings, home: Path) -> None:
    """Logins for hosts that are not tied to a registry: netrc, and uv's own store."""
    try:
        for host, (user, _, password) in netrc.netrc(home / ".netrc").hosts.items():
            if host != "default":
                out.logins.append(
                    Login(host.lower(), basic(user, password or ""), home=True, general=True)
                )
    except (OSError, netrc.NetrcParseError):
        pass
    try:
        store = tomllib.loads((home / UV_STORE[2:]).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    for entry in store.get("credential") or ():
        if entry.get("scheme") == "basic" and entry.get("service"):
            header = basic(entry.get("username") or "", entry.get("password") or "")
            out.logins.append(Login(host_of(entry["service"]), header, home=True, general=True))
