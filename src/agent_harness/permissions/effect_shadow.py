"""A second opinion on inline scripts from effect_interpreter, kept beside the verdict.

The classifier decides about `python3 -c`, `node -e` and here-documents with `scripts.py`. With
effect analysis in shadow mode, it also asks effect_interpreter (an abstract interpreter for
bash, Python and Node.js, https://github.com/yv/effect_interpreter) what the same script may do,
and notes the answer on the part. Nothing is decided by it: the trace records both answers so
that a replay can show where they differ. Design: proposals/effect_interpreter_plan.md.

The package is optional. Without it, or when the environment variable `AGENT_HARNESS_EFFECTS`
is not `shadow`, `shadow_analysis()` gives None and nothing changes.
"""

from __future__ import annotations

import os
import posixpath
import shlex
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from functools import cache
from typing import Any

from agent_harness.permissions.effects import Effect

ENVIRONMENT = "AGENT_HARNESS_EFFECTS"
SHADOW = "shadow"

CREDENTIALS = "credentials"
SECRET = "secret"

_LANGUAGES = {"python": "python", "node": "node", "javascript": "node"}


@dataclass(frozen=True)
class Places:
    """What the analysis has to know of the places around a script. All paths are absolute."""

    workspace: str
    home: str | None = None
    temp_dirs: tuple[str, ...] = ()
    # Credential files that exist, and patterns of their names (`credentials.files`).
    credential_paths: tuple[str, ...] = ()
    credential_names: tuple[str, ...] = ()
    not_credential_names: tuple[str, ...] = ()
    # Paths that no agent may change: the harness's own configuration, git hooks and config.
    protected: tuple[str, ...] = ()
    # `table.column` globs of SQLite columns that hold credentials, and exceptions to them
    # (`databases` in `scripts.yaml`), in any database file.
    sensitive_columns: tuple[str, ...] = ()
    not_sensitive_columns: tuple[str, ...] = ()

    def is_inside(self, path: str) -> bool:
        """In the workspace or a temporary directory; `**` stands for anywhere."""
        return any(
            path == root or path.startswith(root.rstrip("/") + "/")
            for root in (self.workspace, *self.temp_dirs)
        )


@dataclass(frozen=True)
class Shadow:
    """What effect_interpreter says a script may do, in the terms of the classifier."""

    effect: Effect
    flags: frozenset[str] = frozenset()
    # Why, for a class other than `read`: the first unknown effect, or the place that decided.
    reason: str = ""
    # Texts of queries on databases, for the column check that the classifier does.
    queries: tuple[tuple[str, str], ...] = ()
    hosts: tuple[str, ...] = ()
    completeness: str = ""

    def differs(self, effect: Effect, flags: Iterable[str]) -> bool:
        return self.effect != effect or (SECRET in self.flags) != (SECRET in set(flags))

    def event(self) -> dict[str, Any]:
        out: dict[str, Any] = {"effect": self.effect.value}
        if self.flags:
            out["flags"] = sorted(self.flags)
        if self.reason:
            out["reason"] = self.reason
        if self.hosts:
            out["hosts"] = list(self.hosts)
        return out


@cache
def _native() -> Any | None:
    try:
        import effect_interpreter
    except ImportError:
        return None
    return effect_interpreter


def shadow_requested(environ: Mapping[str, str] = os.environ) -> bool:
    return environ.get(ENVIRONMENT, "").strip().lower() == SHADOW


def available() -> bool:
    return _native() is not None


def zones_for(places: Places) -> dict[str, Any]:
    """The zones of effect_interpreter (its SPEC 3.1) for these places."""
    zones: list[dict[str, Any]] = [
        {
            "name": "workspace",
            "scope": [f"path={_glob(places.workspace)}/**"],
            "durability": "durable",
        },
    ]
    for i, directory in enumerate(places.temp_dirs):
        zones.append(
            {
                "name": f"temporary-{i}",
                "scope": [f"path={_glob(directory)}/**"],
                "durability": "ephemeral",
            }
        )
    # Later zones win: credential files inside the workspace or /tmp are still credentials.
    for i, name in enumerate(places.credential_names):
        if name.startswith("~/"):
            if not places.home:
                continue
            scope = f"path={_glob(places.home)}/{name[2:]}"
        else:
            scope = f"path=/**/{name}"
        zones.append(
            {
                "name": f"credential-name-{i}",
                "scope": [scope],
                "holds": [CREDENTIALS],
                "durability": "careful",
            }
        )
    for i, path in enumerate(places.credential_paths):
        zones.append(
            {
                "name": f"credential-{i}",
                "scope": [f"path={_glob(path)}"],
                "holds": [CREDENTIALS],
                "durability": "careful",
            }
        )
    for i, name in enumerate(places.not_credential_names):
        if "/" not in name:
            zones.append({"name": f"not-credential-{i}", "scope": [f"path=/**/{name}"]})
    for i, path in enumerate(places.protected):
        zones.append(
            {"name": f"protected-{i}", "scope": [f"path={_glob(path)}"], "durability": "readonly"}
        )
        zones.append(
            {
                "name": f"protected-tree-{i}",
                "scope": [f"path={_glob(path)}/**"],
                "durability": "readonly",
            }
        )
    # Columns (its SPEC 3.1.1): the last match wins, so the exceptions come after.
    for i, pattern in enumerate(places.sensitive_columns):
        zones.append(
            {
                "name": f"sensitive-column-{i}",
                "scope": ["path=/**", f"column={pattern}"],
                "holds": [CREDENTIALS],
            }
        )
    for i, pattern in enumerate(places.not_sensitive_columns):
        zones.append(
            {"name": f"not-sensitive-column-{i}", "scope": ["path=/**", f"column={pattern}"]}
        )
    out: dict[str, Any] = {
        "taints": [CREDENTIALS],
        "default": {"holds": [], "durability": "durable"},
        "zones": zones,
    }
    if places.home:
        out["home"] = places.home
    return out


def _glob(path: str) -> str:
    """A path as a literal glob."""
    return "".join(f"[{c}]" if c in "*?[]{}" else c for c in posixpath.normpath(path))


def _command_line(kind: str, code: str, argv: tuple[str | None, ...]) -> tuple[str, list[str]]:
    """`python3 -c CODE ARGS` or `node -e CODE ARGS`; an argument that is not known becomes a
    quoted variable that the inputs leave unknown."""
    words = [
        shlex.quote("python3" if kind == "python" else "node"),
        "-c" if kind == "python" else "-e",
    ]
    words.append(shlex.quote(code))
    unknown: list[str] = []
    for arg in argv:
        if arg is None:
            unknown.append(f"EFFECT_SHADOW_ARG_{len(unknown)}")
            words.append(f'"${unknown[-1]}"')
        else:
            words.append(shlex.quote(arg))
    return " ".join(words) + "\n", unknown


def inputs_for(
    cwd: str | None,
    variables: Iterable[str],
    home: str | None,
    unknown: Iterable[str] = (),
) -> dict[str, Any]:
    """Proposed inputs (its SPEC 3.3). `variables` are the credential variables that are set;
    `unknown` those that stand for arguments that are not known."""
    env: dict[str, Any] = {name: {"unknown": True, "labels": [CREDENTIALS]} for name in variables}
    env.update({name: {"unknown": True} for name in unknown})
    if home:
        env["HOME"] = home
    out: dict[str, Any] = {"env": env}
    if cwd:
        out["cwd"] = cwd
    return out


def from_report(
    report: Mapping[str, Any],
    *,
    is_ephemeral: Callable[[str], bool] = lambda path: False,
    exists: Callable[[str], bool] = lambda path: False,
    is_inside: Callable[[str], bool] = lambda path: True,
) -> Shadow:
    """The class of a script from effect_interpreter's report. `is_inside` tells the places where
    a write is only a `write`: the workspace and the temporary directories.

    The operations decide, not the findings: an overwrite of a project file is a `destructive`
    finding there and a `write` here. A credential that may reach standard output or a host gives
    the flag `secret`, as a read of a credential file does in the classifier.
    """
    findings = report.get("findings") or []
    effects = report.get("effects") or []
    flags: set[str] = set()
    for finding in findings:
        labels = finding.get("labels") or []
        if CREDENTIALS not in labels:
            continue
        kind, place = finding.get("kind"), str(finding.get("place", ""))
        if kind == "taint_network" or (kind == "taint_leak" and place.startswith("stream=stdout")):
            flags.add(SECRET)
    queries = tuple(
        (str(e["place"]).removeprefix("path="), str(e["note"]))
        for e in effects
        if str(e.get("note") or "").startswith("sql")
    )
    hosts = tuple(str(h["host"]) for h in report.get("hosts") or ())
    base = {"queries": queries, "hosts": hosts, "completeness": str(report.get("completeness", ""))}

    unknown = next((f for f in findings if f.get("kind") == "unknown_effect"), None)
    if unknown is not None:
        flags.discard(SECRET)  # the classifier does not look at what an unknown script shows
        return Shadow(Effect.UNKNOWN, frozenset(flags), str(unknown.get("message", "")), **base)
    protected = next((f for f in findings if f.get("kind") == "readonly_write"), None)
    if protected is not None:
        return Shadow(
            Effect.DESTRUCTIVE,
            frozenset({*flags, "protected"}),
            str(protected.get("message", "")),
            **base,
        )
    if hosts:
        return Shadow(Effect.UNKNOWN, frozenset(flags), f"it contacts {hosts[0]}", **base)
    if any(q[1] == "sql" for q in queries):
        return Shadow(
            Effect.UNKNOWN, frozenset(flags), "it runs SQL whose text is not known", **base
        )

    effect, reason = Effect.READ, ""
    for entry in effects:
        op, place = entry.get("op"), str(entry.get("place", ""))
        if not place.startswith("path="):
            continue
        path = place.removeprefix("path=")
        tree = path.endswith("/**")
        target = path.removesuffix("/**")
        if op in ("read",) or is_ephemeral(target):
            continue
        if op == "create" and not tree and any(q[0] == path for q in queries) and exists(path):
            continue  # opening a database that is there
        if op == "delete":
            return Shadow(Effect.DESTRUCTIVE, frozenset(flags), f"it deletes {path}", **base)
        if op in ("create", "overwrite", "append") and not is_inside(target):
            return Shadow(
                Effect.DESTRUCTIVE,
                frozenset(flags),
                f"it writes {path}, outside the workspace",
                **base,
            )
        if op in ("create", "overwrite", "append") and effect != Effect.WRITE:
            effect, reason = Effect.WRITE, f"it writes {path}"
    return Shadow(effect, frozenset(flags), reason, **base)


@dataclass(frozen=True)
class ShadowAnalysis:
    """Asks effect_interpreter about a script with the places of one classification."""

    places: Places
    variables: tuple[str, ...] = ()

    def __call__(
        self,
        code: str,
        language: str,
        argv: tuple[str | None, ...],
        cwd: str | None,
        *,
        is_ephemeral: Callable[[str], bool] = lambda path: False,
        exists: Callable[[str], bool] = os.path.exists,
    ) -> Shadow | None:
        native = _native()
        kind = _LANGUAGES.get(language)
        if native is None or kind is None:
            return None
        # As the command line that runs it, so that `sys.argv` and `process.argv` are right.
        line, unknown = _command_line(kind, code, argv)
        inputs = inputs_for(cwd, self.variables, self.places.home, unknown)
        try:
            session = native.Session(
                zones_for(self.places), roots={self.places.workspace: self.places.workspace}
            )
            name = posixpath.join(cwd or self.places.workspace, "-script.sh")
            session.load(name, language="bash", source=line)
            report = session.query(name, inputs)
        except Exception as error:  # noqa: BLE001 - a second opinion must never break a call
            return Shadow(Effect.UNKNOWN, reason=f"effect_interpreter failed: {error}")
        return from_report(
            report, is_ephemeral=is_ephemeral, exists=exists, is_inside=self.places.is_inside
        )


def shadow_analysis(
    places: Places,
    is_variable: Callable[[str], bool],
    environ: Mapping[str, str] = os.environ,
) -> ShadowAnalysis | None:
    """The analysis for a gate, if shadow mode is asked for and the package is installed."""
    if not shadow_requested(environ) or not available():
        return None
    variables = tuple(sorted(name for name in environ if is_variable(name)))
    return ShadowAnalysis(places, variables)
