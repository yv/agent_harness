"""What a `curl` command does, by its arguments: to which hosts, with which method, with which files.

The user decided on 2026-12-28 that the host matters most: a server on this machine is usually fine,
getting something from a package repository is common, and any other host is asked for by name.
Every option is on a list here. With another one (`-K`, `--proxy`, `--resolve`, `--unix-socket`) the
address does not say where the request goes, or `curl` does more than one request.
Design: proposals/shell_permissions_concept.md, "curl by host".
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Protocol

# The name by which a `curl` that only talks to a server on this machine is known.
LOCAL_CURL = "curl localhost"


class Word(Protocol):
    """An argument (`classifier.Arg`)."""

    text: str
    value: str | None
    glob: bool
    quoted: bool


# The address ends at a slash, so that nothing after it can name another machine
# (`http://127.0.0.1:3000$p` with `@example.com` in `p`).
_LOCAL_URL = re.compile(r"(?:(https?)://)?(?:localhost|127\.0\.0\.1|\[::1\])(?::(\d+))?(?:/|$)")
# Another host only as a plain name: no login, and no `{a,b}` or `[1-9]`, which stand for many.
_URL = re.compile(r"(?:(https?)://)?([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*(?::\d+)?)(?:[/?#]|$)")

_FLAGS = {
    "s": "--silent",
    "S": "--show-error",
    "f": "--fail",
    "i": "--include",
    "I": "--head",
    "v": "--verbose",
    "k": "--insecure",
    "g": "--globoff",
    "N": "--no-buffer",
    "4": "--ipv4",
    "6": "--ipv6",
    "L": "--location",
    "G": "--get",
}
_LONG_FLAGS = {*_FLAGS.values(), "--compressed", "--fail-with-body", "--http1.1"} | {
    "--no-progress-meter",
    "--path-as-is",
}
_VALUES = {
    "m": "--max-time",
    "w": "--write-out",
    "H": "--header",
    "A": "--user-agent",
    "e": "--referer",
    "X": "--request",
    "o": "--output",
    "D": "--dump-header",
    "d": "--data",
    "F": "--form",
    "b": "--cookie",
    "c": "--cookie-jar",
    "T": "--upload-file",
}
_DATA = {"--data", "--data-ascii", "--data-binary", "--data-raw", "--data-urlencode", "--json"}
_LONG_VALUES = {*_VALUES.values(), *_DATA, "--connect-timeout", "--form-string"}
_BODY = {*_DATA, "--form", "--form-string"}

# In front of the command, or set before: the request goes elsewhere, or a file has more options.
_REDIRECTS = re.compile(r"\b(?:(?:https?|all|no)_proxy|curl_home|xdg_config_home)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Request:
    # Hosts other than this machine, with a port if there is one.
    hosts: tuple[str, ...] = ()
    local: bool = False
    # The ports of this machine. The address always shows them.
    ports: frozenset[int] = frozenset()
    # Whether every address says `https` and is literal.
    secure: bool = True
    # Whether `--insecure` / `-k` disables TLS verification.
    insecure: bool = False
    # Whether everything in it can be read in the line.
    literal: bool = True
    method: str = "GET"
    # It has a body, or puts data into the address.
    sends: bool = False
    follows: bool = False
    # The files that it writes.
    writes: tuple[Word, ...] = ()

    @property
    def only_gets(self) -> bool:
        return self.method in ("GET", "HEAD") and not self.sends

    @property
    def name(self) -> str | None:
        """What "always allow" remembers for another host: the host, and the method unless it only
        gets something. None if that would not say what is allowed."""
        if self.local or len(self.hosts) != 1:
            return None
        if self.only_gets:
            return f"curl {self.hosts[0]}"
        if self.follows or self.method in ("GET", "HEAD"):
            return None  # the body may go to another host, or a file into the address
        return f"curl {self.method} {self.hosts[0]}"


def is_redirected(line: str) -> bool:
    """Whether a variable that the line mentions may send `curl` elsewhere."""
    return bool(_REDIRECTS.search(line))


def read_request(args: Sequence[Word], services: frozenset[str] = frozenset()) -> Request | None:
    """None if the arguments do not say what the command does. `services` are the names of the
    other containers on the isolated network of a container session. They count as local."""
    rest = list(args)
    flags: set[str] = set()
    hosts: dict[str, None] = {}
    ports: set[int] = set()
    writes: list[Word] = []
    method = None
    local = body = upload = cookies = False
    secure = literal = True
    while rest:
        arg = rest.pop(0)
        shown = _shown(arg)
        if shown is None:
            return None
        if not shown.startswith("-"):
            if here := _LOCAL_URL.match(shown):
                local = True
                ports.add(int(here[2]) if here[2] else 443 if here[1] == "https" else 80)
                continue
            match = _URL.match(shown) if arg.value is not None else None
            if match is None:
                return None
            host = match[2].lower()
            if host.partition(":")[0] in services:
                local = True
                continue
            hosts[host] = None
            secure = secure and match[1] == "https"
            continue
        if arg.value is None:
            return None
        attached = None
        if shown.startswith("--"):
            option = shown
        else:
            letters = shown[1:].lstrip("".join(_FLAGS))
            flags |= {_FLAGS[c] for c in shown[1 : len(shown) - len(letters)]}
            if not letters:
                if shown == "-":
                    return None
                continue
            option, attached = _VALUES.get(letters[0], ""), letters[1:] or None
        if option in _LONG_FLAGS:
            flags.add(option)
            continue
        if option not in _LONG_VALUES:
            return None
        target = None
        if attached is None:
            target = rest.pop(0) if rest else None
            value = _shown(target) if target is not None else None
        else:
            value = attached
        if value is None:
            return None
        known = target is None or target.value is not None
        literal = literal and known
        if option in ("--output", "--dump-header", "--cookie-jar"):
            if value in ("-", "/dev/null"):
                continue
            if target is None:
                return None
            writes.append(target)
        elif option == "--request":
            if not known or not re.fullmatch(r"[A-Z]+", value):
                return None
            method = value
        elif option == "--upload-file":
            # Attached, the rules for credential files do not see its name.
            if target is None or not known:
                return None
            upload = True
        elif option == "--cookie":
            if re.match(r"[\w.-]+=", value):
                continue
            # Without `=` it is the name of a file, which the rules for credential files have to see.
            if target is None or not known or value == "-":
                return None
            cookies = True
        elif option in _BODY:
            if not _is_clear_body(option, value, known):
                return None
            body = True
        elif value[:1] in ("@", "$", "`"):
            return None  # `@` reads a file
        elif option == "--write-out" and (not known or "%output" in value):
            return None
    if not hosts and not local:
        return None
    if method is None:
        method = "PUT" if upload else "POST" if body else "GET"
        if "--head" in flags:
            method = "HEAD"
        elif "--get" in flags:
            method = "GET"
    return Request(
        hosts=tuple(hosts),
        local=local,
        ports=frozenset(ports),
        secure=secure,
        insecure="--insecure" in flags,
        literal=literal,
        method=method,
        # `-G` puts the data into the address. For this machine that is still only a question to it.
        sends=upload
        or (cookies and bool(hosts))
        or (body and not (local and not hosts and "--get" in flags)),
        follows="--location" in flags,
        writes=tuple(writes),
    )


def _shown(arg: Word) -> str | None:
    """Without the quote; what is expanded later shows as `$...`."""
    if arg.glob or (arg.value is None and not arg.quoted):
        return None
    return arg.value if arg.value is not None else arg.text[1:-1]


def _is_clear_body(option: str, value: str, known: bool) -> bool:
    """Whether the line shows if this is text or the name of a file, and of which."""
    if option in ("--data-raw", "--form-string"):
        return True
    if option == "--form" and re.search(r"[=,;]\s*\"?<", value):
        return False  # the rules for credential files do not know this form
    if known:
        return True
    if option == "--form":
        return re.match(r"[\w.-]+=[^@<$`]", value) is not None and "=@" not in value
    if option == "--data-urlencode":
        return re.match(r"[\w.-]*=", value) is not None
    return value[:1] not in ("@", "$", "`")
