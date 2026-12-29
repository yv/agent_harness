"""Read the declarative subset that the container backend can launch itself."""

from __future__ import annotations

import re
import shlex
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

SERVICE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*\Z")
IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:@-]*\Z")
ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


class ComposeError(ValueError):
    """The file requires Compose features outside the safe managed subset."""


@dataclass(frozen=True)
class Service:
    name: str
    image: str
    environment: dict[str, str]
    command: tuple[str, ...]
    entrypoint: tuple[str, ...]


def _mapping(value: Any, keys: set[str], context: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise ComposeError(f"{context} must be a mapping.")
    if unsupported := value.keys() - keys:
        names = ", ".join(sorted(map(str, unsupported)))
        raise ComposeError(f"{context} has unsupported fields: {names}.")
    return value


def _arguments(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        value = shlex.split(value)
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ComposeError("Invalid managed Compose command or entrypoint.")
    return tuple(value)


def _environment(value: Any) -> dict[str, str]:
    if isinstance(value, list):
        if any(not isinstance(item, str) or "=" not in item for item in value):
            raise ComposeError("Managed Compose environment variables need literal values.")
        value = dict(item.split("=", 1) for item in value)
    if not isinstance(value, dict):
        raise ComposeError("Invalid managed Compose environment.")
    if any(not isinstance(key, str) or not ENV.fullmatch(key) for key in value):
        raise ComposeError("Invalid managed Compose environment variable name.")
    if any(type(val) not in (str, bool, int, float) for val in value.values()):
        raise ComposeError("Managed Compose environment variables need literal values.")
    return {key: str(val) for key, val in value.items()}


def read_project(
    path: Path, app: str, workspace: Path, workdir: str
) -> tuple[str | None, tuple[Service, ...]]:
    # Never invoke Compose or a devcontainer lifecycle from mutable workspace content here.
    # In particular, substitution can read host environment and Compose startup can mount the host.
    with path.open(encoding="utf-8") as file:
        text = file.read(256 * 1024 + 1)
    if len(text) > 256 * 1024 or "${" in text:
        raise ComposeError("Managed Compose startup requires a small file with literal values.")
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ComposeError("The Compose configuration could not be parsed.") from exc
    data = _mapping(parsed, {"version", "name", "services", "networks"}, "Compose file")
    project = data.get("name")
    if project is not None and (
        not isinstance(project, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project)
    ):
        raise ComposeError("Invalid managed Compose project name.")
    found = data.get("services")
    if not isinstance(found, dict) or app not in found or len(found) > 16:
        raise ComposeError(
            "Managed Compose startup requires the selected app service and at most 16 services."
        )
    networks = data.get("networks") or {}
    if not isinstance(networks, dict) or len(networks) > 1:
        raise ComposeError("Managed Compose startup needs a single internal network.")
    network = next(iter(networks), "default")
    if networks:
        declared = _mapping(
            networks[network], {"internal", "driver", "driver_opts"}, "Compose network"
        )
        if declared.get("internal") is not True or declared.get("driver", "bridge") != "bridge":
            raise ComposeError("The Compose network must be an internal bridge.")
    result = []
    for name, value in found.items():
        if not isinstance(name, str) or not SERVICE.fullmatch(name):
            raise ComposeError("Invalid managed Compose service name.")
        value = _mapping(
            value,
            {
                "image",
                "environment",
                "command",
                "entrypoint",
                "networks",
                "volumes",
                "working_dir",
                "depends_on",
            },
            f"Compose service {name}",
        )
        image = value.get("image", "")
        if not isinstance(image, str) or not IMAGE.fullmatch(image):
            raise ComposeError("Managed Compose startup requires a local image for each service.")
        configured_networks = value.get("networks", ["default"])
        if configured_networks != [network] and configured_networks != {network: None}:
            raise ComposeError("All managed Compose services must share one internal network.")
        mounts = value.get("volumes") or []
        if mounts:
            # The harness creates its own bind with additional protected mounts.
            if name != app or not isinstance(mounts, list) or len(mounts) != 1:
                raise ComposeError("Only the selected app's workspace bind is permitted.")
            mount = mounts[0]
            parts = mount.split(":") if isinstance(mount, str) else []
            if (
                len(parts) not in (2, 3)
                or (path.parent / parts[0]).resolve() != workspace
                or parts[1] != workdir
                or (len(parts) == 3 and parts[2] not in {"rw", "cached", "delegated"})
            ):
                raise ComposeError(
                    "The app bind must map the workspace to the configured working directory."
                )
        if value.get("working_dir") not in (None, workdir if name == app else None):
            raise ComposeError(
                "A managed Compose working directory must match the configured app working directory."
            )
        result.append(
            Service(
                name=name,
                image=image,
                environment=_environment(value.get("environment", {})),
                command=_arguments(value.get("command")),
                entrypoint=_arguments(value.get("entrypoint")),
            )
        )
    return project, tuple(result)


def services(path: Path, app: str, workspace: Path, workdir: str) -> tuple[Service, ...]:
    return read_project(path, app, workspace, workdir)[1]
