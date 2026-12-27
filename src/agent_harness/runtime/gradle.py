"""A home directory for Gradle that a sandboxed command can write.

Gradle and its wrapper keep locks, caches and downloads in `~/.gradle`, which stays closed: what is
put there runs in later builds, outside the sandbox. So a session has a home of its own. It shows
the installed distributions and JDKs through links, and the downloaded dependencies as a read-only
cache. `gradle.properties` and `init.d` of the user are not in it, since they often hold logins.

Gradle does not read `HTTPS_PROXY`. It takes the way to the gateway, and the certificate to trust, from
`gradle.properties`, and so does its wrapper. A route belongs to one command, so such a command has
a home of its own, whose directories are those of the session.
Design: proposals/java_projects_concept.md, phases 2 and 4.
"""

from __future__ import annotations

import hashlib
import os
import shlex
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.serialization import PrivateFormat, pkcs12

HOME = "gradle"
_CACHES = "gradle-dependencies"
# A daemon would go on after the command, and hold the limits of the sandbox it was started in.
_PROPERTIES = "org.gradle.daemon=false\n"
# What Gradle makes in its home. Linked from the home of a command with a route.
_SHARED = (".tmp", "caches", "daemon", "jdks", "native", "notifications", "workers", "wrapper")
PROPERTIES = "gradle.properties"
_TRUSTED = "gateway.p12"
# Java wants one. The file only has a certificate, which is no secret.
_PASSWORD = "changeit"
_NOT_COPIED = shutil.ignore_patterns("*.lock", "gc.properties")


def uses_gradle(command: str, workspace: str) -> bool:
    """Whether the command may start Gradle, maybe through another tool (`make test`)."""
    return "gradle" in command or os.path.exists(os.path.join(workspace, "gradlew"))


def gradle_settings(tmp: str, shown_as: str) -> str:
    """Bring the home below `tmp` up to date and give the shell text that selects it. `shown_as` is
    the name of `tmp` inside the sandbox. Without an installed Gradle the home is just empty."""
    source = Path(os.environ.get("GRADLE_USER_HOME") or os.path.expanduser("~/.gradle"))
    home = Path(tmp, HOME)
    variables = {"GRADLE_USER_HOME": f"{shown_as}/{HOME}"}
    try:
        home.mkdir(exist_ok=True)
        properties = home / PROPERTIES
        if not properties.exists():
            properties.write_text(_PROPERTIES)
        _offer_distributions(source, home)
        _link_each(source / "jdks", home / "jdks")
        cache = _dependencies(source / "caches" / "modules-2", Path(tmp, _CACHES))
        if cache:
            variables["GRADLE_RO_DEP_CACHE"] = f"{shown_as}/{_CACHES}/{cache}"
    except OSError:
        pass  # then Gradle has to download, and the user is asked for the network
    return "".join(f"export {k}={shlex.quote(v)}\n" for k, v in variables.items())


def write_route(directory: str, address: str, certificate: bytes) -> None:
    """The settings for Gradle to use the gateway at `address`, for one command. In a file, since
    the address has the password of the route and the command line can be seen by others."""
    # Old algorithms, which Java 8 reads too.
    encryption = (
        PrivateFormat.PKCS12.encryption_builder()
        .kdf_rounds(10_000)
        .key_cert_algorithm(pkcs12.PBES.PBESv1SHA1And3KeyTripleDESCBC)
        .hmac_hash(hashes.SHA1())
        .build(_PASSWORD.encode())
    )
    trusted = pkcs12.PKCS12Certificate(x509.load_pem_x509_certificate(certificate), b"gateway")
    store = Path(directory, _TRUSTED)
    store.write_bytes(pkcs12.serialize_java_truststore([trusted], encryption))
    proxy = urlsplit(address)
    settings = {
        "javax.net.ssl.trustStore": str(store),
        "javax.net.ssl.trustStorePassword": _PASSWORD,
        "javax.net.ssl.trustStoreType": "PKCS12",
        # Java does not send a password to a proxy for HTTPS unless this is empty.
        "jdk.http.auth.tunneling.disabledSchemes": "",
    }
    for scheme in ("http", "https"):
        settings[f"{scheme}.proxyHost"] = proxy.hostname or ""
        settings[f"{scheme}.proxyPort"] = str(proxy.port)
        if proxy.username:
            settings[f"{scheme}.proxyUser"] = unquote(proxy.username)
            settings[f"{scheme}.proxyPassword"] = unquote(proxy.password or "")
    lines = [f"systemProp.{name}={value}\n" for name, value in settings.items()]
    Path(directory, PROPERTIES).write_text(_PROPERTIES + "".join(lines), encoding="utf-8")


@contextmanager
def routed_home(tmp: str, shown_as: str, directory: str) -> Iterator[str]:
    """The shell text that selects a home with the settings of `write_route` in `directory`. The
    home itself cannot be there: Java looks at every directory above it, and those are closed."""
    homes = Path(tmp, "gradle-homes")
    homes.mkdir(exist_ok=True)
    home = Path(tempfile.mkdtemp(dir=homes))
    try:
        for name in _SHARED:
            Path(tmp, HOME, name).mkdir(parents=True, exist_ok=True)
            # Relative, so that it holds under the other name as well.
            (home / name).symlink_to(f"../../{HOME}/{name}")
        (home / PROPERTIES).symlink_to(f"{directory}/{PROPERTIES}")
        yield f"export GRADLE_USER_HOME={shlex.quote(f'{shown_as}/{homes.name}/{home.name}')}\n"
    finally:
        shutil.rmtree(home, ignore_errors=True)


def _link(source: Path, link: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if not os.path.lexists(link):
        link.symlink_to(source.resolve())


def _link_each(source: Path, target: Path) -> None:
    for entry in source.glob("*"):
        if entry.is_dir():
            _link(entry, target / entry.name)


def _offer_distributions(source: Path, home: Path) -> None:
    """The wrapper locks a file next to a distribution, so that directory is a real one."""
    for done in source.glob("wrapper/dists/*/*/*.ok"):
        target = home / done.parent.relative_to(source)
        if (target / done.name).exists():
            continue
        _link_each(done.parent, target)
        target.mkdir(parents=True, exist_ok=True)
        (target / done.name).touch()


def _dependencies(source: Path, target: Path) -> str:
    """Make a read-only cache as Gradle wants it: without locks, and not changed while a build
    reads it. The files are linked, since each is written once. The index is copied, and a changed
    one goes to a new directory. Returns the name of the directory."""
    indexes = sorted(p for p in source.glob("metadata-*") if p.is_dir())
    if not indexes or not (source / "files-2.1").is_dir():
        return ""
    stamp = hashlib.sha256()
    for index in indexes:
        for file in sorted(index.glob("*.bin")):
            status = file.stat()
            stamp.update(f"{file}|{status.st_mtime_ns}|{status.st_size}\n".encode())
    name = stamp.hexdigest()[:16]
    if (target / name).is_dir():
        return name
    target.mkdir(exist_ok=True)
    # Another command may do the same at this moment.
    making = Path(tempfile.mkdtemp(prefix="new-", dir=target))
    try:
        for index in indexes:
            shutil.copytree(index, making / "modules-2" / index.name, ignore=_NOT_COPIED)
        _link(source / "files-2.1", making / "modules-2" / "files-2.1")
        making.rename(target / name)
    except OSError:
        shutil.rmtree(making, ignore_errors=True)
        if not (target / name).is_dir():
            return ""
    return name
