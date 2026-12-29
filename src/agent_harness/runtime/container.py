"""Closed-world shell execution through a session-owned container."""

from __future__ import annotations

import atexit
import base64
import contextlib
import fcntl
import hashlib
import json
import os
import re
import selectors
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from deepagents.backends.filesystem import MAX_VIDEO_INPUT_BYTES, _get_backend_read_file_type
from deepagents.backends.protocol import (
    DeleteResult,
    EditResult,
    ExecuteResponse,
    FileData,
    GlobResult,
    GrepResult,
    LsResult,
    ReadResult,
    WriteResult,
)
from deepagents.backends.utils import (
    check_empty_content,
    perform_string_replacement,
    slice_read_response,
)

from agent_harness.permissions.processes import KEEPALIVE
from agent_harness.permissions.scope import CONTAINER_HOME, Scope
from agent_harness.runtime import container_files
from agent_harness.runtime.container_compose import ComposeError, Service, read_project
from agent_harness.runtime.native_files import _RECURSIVE, NativeFiles, _parent
from agent_harness.runtime.processes import MARK
from agent_harness.runtime.sandbox import _ACCESS, Limits, _hardened
from agent_harness.trace import state_dir

if TYPE_CHECKING:
    from agent_harness.permissions.credentials import WorkspaceDiscovery
    from agent_harness.runtime.container_egress import ContainerEgress

_HOME = CONTAINER_HOME
_EGRESS = "/mnt/harness-egress"
_SHELL = "/bin/sh"
_LABEL = "com.agent-harness.session"
_STACK = "com.agent-harness.stack"
_PROJECT = "com.docker.compose.project"
_OUTPUT_LIMIT = 128 * 1024
_ENV_KEYS = frozenset({MARK})
_PROXY_KEYS = frozenset(
    key
    for prefix in ("http", "https", "all", "no")
    for key in (f"{prefix}_proxy", f"{prefix.upper()}_PROXY")
)
_RESERVED = tuple(
    PurePosixPath(path)
    for path in (
        "/bin",
        "/dev",
        "/etc",
        "/lib",
        "/lib64",
        "/proc",
        "/run",
        "/sbin",
        "/sys",
        "/tmp",
        "/usr",
        "/var/run",
        _EGRESS,
    )
)
_IMAGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:@-]*\Z")


# The sessions of this process that may have containers, for `abandon_all`.
_ACTIVE: set[ContainerBackend] = set()


class ContainerError(RuntimeError):
    """The container could not enforce the requested session constraints."""


@dataclass(frozen=True)
class _Mount:
    source: Path
    target: PurePosixPath
    readonly: bool = True

    def argument(self, runtime: str) -> str:
        if any(c in str(self.source) + str(self.target) for c in ',"\n\r'):
            raise ContainerError(
                "Container mount paths cannot contain commas, quotes, or newlines."
            )
        flags = ["type=bind", f"source={self.source}", f"target={self.target}"]
        if self.readonly:
            flags.append("readonly")
        if runtime == "docker":
            flags.append("bind-recursive=disabled")
        return ",".join(flags)


def _below(path: Path | PurePosixPath, root: Path | PurePosixPath) -> bool:
    return path != root and path.is_relative_to(root)


def _path_inside(path: str, root: Path) -> Path | None:
    candidate = Path(os.path.abspath(path))
    return candidate if _below(candidate, root) else None


def _stat(path: Path):
    try:
        return path.lstat()
    except FileNotFoundError:
        return None


def _mount_source(path: Path):
    info = _stat(path)
    if info is None:
        return None
    if path.resolve() != path:
        raise ContainerError("A protected or separately writable container path uses a symlink.")
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        raise ContainerError(
            "A protected or separately writable container path has an unsupported type."
        )
    if not stat.S_ISDIR(info.st_mode) and info.st_nlink != 1:
        raise ContainerError(
            "A protected or separately writable container file has multiple hard links."
        )
    return info


def _nested_mounts(workspace: Path) -> bool:
    # Docker disables recursive binds explicitly. Inspect the Linux host's view as well, since
    # Podman cannot be allowed to import an arbitrary socket or host filesystem recursively.
    mountinfo = Path("/proc/self/mountinfo")
    if not mountinfo.is_file():
        return False
    for line in mountinfo.read_text().splitlines():
        encoded = line.split(" ")[4]
        mount = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), encoded)
        if _below(Path(mount), workspace):
            return True
    return False


class ContainerBackend:
    """Own the runtime, mounts, and execution lifecycle for a container session."""

    name = "container"
    unsandboxed: tuple[str, ...] = ()
    own_loopback = False
    tmpdir = "/tmp"

    def __init__(self, scope: Scope, limits: Limits, *, egress: ContainerEgress | None = None):
        self.scope = scope
        self.limits = limits
        self.config = scope.container
        self.egress = egress
        self.routes = egress is not None
        self.workspace = Path(limits.workspace).resolve(strict=True)
        self.workdir = PurePosixPath(self.config.workdir)
        self._lock = threading.RLock()
        self._name = ""
        self._network_id = ""
        self._managed_network = ""
        self._managed_services: set[str] = set()
        self._companion_names: tuple[str, ...] = ()
        self._managed_app: tuple[str, str, dict[str, str]] | None = None
        self._shared_project: tuple[str, str] | None = None
        self._service_names: tuple[str, ...] = ()
        self._closed = False
        self._executable = ""
        self._runtime = ""
        self._mount_state: tuple[tuple[_Mount, tuple[int, int, int] | None], ...] = ()
        self._masks: tempfile.TemporaryDirectory[str] | None = None
        self._uid = os.getuid() or 1000
        self._gid = os.getgid() or self._uid
        self._runtime_env = dict(os.environ)
        self._runtime_env.pop("CONTAINER_HOST", None)
        self._runtime_env.pop("CONTAINER_CONNECTION", None)
        self._containers: set[str] = set()
        # Those whose `run` has not returned yet.
        self._starting: set[str] = set()
        self._atexit = False
        self._validate()

    def _validate(self) -> None:
        if not self.workspace.is_dir() or self.workspace == Path(self.workspace.anchor):
            raise ContainerError(
                "Container execution needs a workspace directory below the host root."
            )
        if Path.home().resolve().is_relative_to(self.workspace):
            raise ContainerError("The container workspace cannot include the host home directory.")
        if (
            not self.workdir.is_absolute()
            or self.workdir == PurePosixPath("/")
            or ".." in self.workdir.parts
        ):
            raise ContainerError(
                "The container working directory must be an absolute non-root path."
            )
        if any(
            self.workdir.is_relative_to(path) or path.is_relative_to(self.workdir)
            for path in _RESERVED
        ):
            raise ContainerError(
                "The container working directory overlaps a reserved container path."
            )
        alias = PurePosixPath(str(self.workspace))
        if alias != self.workdir and (
            alias.is_relative_to(self.workdir) or self.workdir.is_relative_to(alias)
        ):
            raise ContainerError(
                "The container working directory overlaps the workspace's absolute path alias."
            )
        allowlisted = self.scope.network.mode == "allowlist" and bool(self.scope.network.hosts)
        if allowlisted and self.egress is None:
            raise ContainerError("Allowlisted container networking requires an egress broker.")
        if not allowlisted and self.egress is not None:
            raise ContainerError("The egress broker requires allowlisted container networking.")
        if self.config.image is not None:
            if not _IMAGE.fullmatch(self.config.image):
                raise ContainerError("Container execution requires a valid local image reference.")
        elif self.config.compose_file is None and self.config.devcontainer is None:
            raise ContainerError(
                "Select a container image, Compose service, or devcontainer in trusted scope."
            )

    def _control(self, arguments: list[str], *, timeout: int = 30, body: str | None = None) -> str:
        try:
            result = subprocess.run(
                [self._executable, *arguments],
                capture_output=True,
                text=True,
                errors="replace",
                env=self._runtime_env,
                input=body,
                timeout=timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ContainerError(
                f"The container runtime could not complete {arguments[0]}."
            ) from exc
        if result.returncode:
            diagnostic = result.stderr.strip().splitlines()
            detail = f" {diagnostic[0]}" if diagnostic else ""
            raise ContainerError(f"The container runtime rejected {arguments[0]}.{detail}")
        return result.stdout.strip()

    def _select_runtime(self) -> None:
        requested = self.config.runtime
        candidates = (
            ("docker", "podman") if os.uname().sysname == "Darwin" else ("podman", "docker")
        )
        if requested != "auto":
            candidates = (requested,)
        elif self.config.compose_file or self.config.devcontainer:
            candidates = ("docker",)
        failures = []
        for runtime in candidates:
            executable = shutil.which(runtime)
            if executable is None:
                continue
            self._executable = executable
            try:
                if runtime == "docker":
                    # Reject remote control endpoints. A local socket also covers desktop VM runtimes.
                    endpoint = self._runtime_env.get("DOCKER_HOST")
                    if not endpoint or self._runtime_env.get("DOCKER_CONTEXT"):
                        endpoint = self._control(
                            [
                                "context",
                                "inspect",
                                "--format",
                                '{{(index .Endpoints "docker").Host}}',
                            ]
                        )
                    if not endpoint.startswith("unix://"):
                        raise ContainerError("Docker must use a local Unix socket.")
                    self._control(["info", "--format", "{{.ServerVersion}}"])
                else:
                    rootless = self._control(
                        ["--remote=false", "info", "--format", "{{.Host.Security.Rootless}}"]
                    )
                    if rootless != "true":
                        raise ContainerError("Podman must be running rootless on the local host.")
            except ContainerError as exc:
                failures.append(str(exc))
                continue
            self._runtime = runtime
            return
        detail = f" {' '.join(failures)}" if failures else ""
        raise ContainerError(
            f"No usable local Docker or rootless Podman runtime was found.{detail}"
        )

    def _workspace_mounts(
        self,
        credentials: tuple[str, ...],
        *,
        read_only: bool,
        only: tuple[str, ...] | None,
    ) -> tuple[_Mount, ...]:
        if _nested_mounts(self.workspace):
            raise ContainerError("The workspace contains a nested host mount.")

        # A visible host Unix socket can bypass a closed network namespace on Linux.
        def fail_walk(error: OSError) -> None:
            raise error

        for directory, _, filenames in os.walk(self.workspace, onerror=fail_walk):
            for name in filenames:
                info = _stat(Path(directory, name))
                if info and (
                    stat.S_ISSOCK(info.st_mode)
                    or stat.S_ISCHR(info.st_mode)
                    or stat.S_ISBLK(info.st_mode)
                ):
                    raise ContainerError("The workspace contains a host socket or device.")

        roots = [self.workdir]
        alias = PurePosixPath(str(self.workspace))
        if (
            alias != self.workdir
            and alias != PurePosixPath("/tmp")
            and not alias.is_relative_to(PurePosixPath(_HOME))
            and not any(
                alias.is_relative_to(path) for path in _RESERVED if path != PurePosixPath("/tmp")
            )
        ):
            roots.append(alias)
        restrictions: dict[Path, tuple[Path, bool]] = {}
        for name in (".git", ".agent-harness"):
            target = self.workspace / name
            if _mount_source(target):
                restrictions[target] = (target, True)
        git = self.workspace / ".git"
        if git.is_dir():
            for name in ("config", "config.worktree", "commondir"):
                _mount_source(git / name)
            hooks = git / "hooks"
            if _mount_source(hooks) and hooks.is_dir():
                for hook in hooks.iterdir():
                    _mount_source(hook)
        for name in self.limits.read_only:
            target = _path_inside(name, self.workspace)
            if target and _mount_source(target):
                restrictions[target] = (target, True)
        for name in (*self.limits.unreadable, *self.limits.logins, *credentials):
            target = _path_inside(name, self.workspace)
            if target is None:
                if Path(name) == self.workspace:
                    raise ContainerError("The workspace itself is listed as a credential path.")
                continue
            target = target.resolve()
            if not _below(target, self.workspace):
                continue
            info = _mount_source(target)
            if info is None:
                continue
            restrictions[target] = (self._mask(stat.S_ISDIR(info.st_mode)), True)
        if only is not None and not read_only:
            for name in only:
                target = _path_inside(name, self.workspace)
                if target is None or any(
                    target.is_relative_to(protected) for protected in restrictions
                ):
                    continue
                if _mount_source(target) is None:
                    raise ContainerError(
                        "A worker's writable path must exist before container execution."
                    )
                restrictions[target] = (target, False)

        mounts = []
        for root in roots:
            mounts.append(_Mount(self.workspace, root, read_only or only is not None))
            for target, (source, readonly) in sorted(
                restrictions.items(), key=lambda item: len(item[0].parts)
            ):
                mounts.append(_Mount(source, root / target.relative_to(self.workspace), readonly))
        return tuple(mounts)

    def _mask(self, directory: bool) -> Path:
        if self._masks is None:
            self._masks = tempfile.TemporaryDirectory(prefix="harness-container-", dir="/tmp")
            Path(self._masks.name).chmod(0o755)
        root = Path(self._masks.name).resolve()
        path = root / ("hidden-directory" if directory else "hidden-file")
        if directory:
            path.mkdir(mode=0o555, exist_ok=True)
        else:
            if not path.exists():
                path.touch(mode=0o444, exist_ok=False)
        return path

    def _exec_prefix(
        self, environment: Mapping[str, str] | None = None, *, broker: bool = True
    ) -> list[str]:
        env = dict.fromkeys(_PROXY_KEYS, "")
        env.update(
            {
                "HOME": _HOME,
                "TMPDIR": self.tmpdir,
                "XDG_CACHE_HOME": f"{_HOME}/.cache",
                "GRADLE_USER_HOME": f"{_HOME}/.gradle",
                "CARGO_HOME": f"{_HOME}/.cargo",
                "UV_CACHE_DIR": f"{_HOME}/.cache/uv",
                "PIP_CACHE_DIR": f"{_HOME}/.cache/pip",
                "npm_config_cache": f"{_HOME}/.npm",
                "YARN_CACHE_FOLDER": f"{_HOME}/.cache/yarn",
                "HF_HOME": f"{_HOME}/.cache/huggingface",
            }
        )
        if self.egress is not None and broker:
            env.update(self.egress.environment)
            if self._companion_names:
                exempt = ",".join(("localhost", "127.0.0.1", "::1", *self._companion_names))
                env.update(dict.fromkeys(("NO_PROXY", "no_proxy", "npm_config_noproxy"), exempt))
                java_exempt = "|".join(("localhost", "127.*", "[::1]", *self._companion_names))
                env["JAVA_TOOL_OPTIONS"] += f" -Dhttp.nonProxyHosts={java_exempt}"
        if environment:
            env.update(environment)
        prefix = [
            self._executable,
            "exec",
            "--user",
            f"{self._uid}:{self._gid}",
            "--workdir",
            str(self.workdir),
        ]
        for key, value in env.items():
            prefix.extend(("--env", f"{key}={value}"))
        return prefix

    def _new_container(self, mounts: tuple[_Mount, ...], *, broker: bool) -> str:
        if self._closed:
            raise ContainerError("The container session has closed.")
        image, network = self._image_and_network()
        if broker:
            self._network_id = network
        prefix = (
            f"{self._shared_project[0]}-{self._managed_app[1]}-"
            if self._shared_project and self._managed_app
            else "harness-"
        )
        suffix = uuid.uuid4().hex
        name = prefix + (suffix[:12] if self._shared_project else suffix)
        limits = self.config.limits
        args = [
            "run",
            "--detach",
            "--name",
            name,
            "--label",
            f"{_LABEL}={name}",
            "--pull=never",
            "--network",
            network,
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--init",
            "--pids-limit",
            str(limits.pids),
            "--memory",
            limits.memory,
            "--memory-swap",
            limits.memory,
            "--cpus",
            str(limits.cpus),
            "--user",
            f"{self._uid}:{self._gid}",
            "--workdir",
            str(self.workdir),
            "--tmpfs",
            f"/tmp:rw,exec,nosuid,nodev,mode=1777,size={limits.memory}",
        ]
        if self._runtime == "podman":
            args.append("--userns=keep-id")
        if self._managed_app is not None and network == self._managed_network:
            _, service, settings = self._managed_app
            if broker and not self._shared_project:
                args.extend(("--network-alias", service))
            if self._shared_project:
                project, key = self._shared_project
                args.extend(
                    (
                        "--label",
                        f"{_PROJECT}={project}",
                        "--label",
                        f"com.docker.compose.service={service}",
                        "--label",
                        "com.docker.compose.oneoff=True",
                        "--label",
                        f"{_STACK}={key}",
                    )
                )
            for key, value in settings.items():
                args.extend(("--env", f"{key}={value}"))
        if broker and self.egress is not None:
            mounts = (*mounts, _Mount(self.egress.directory.resolve(), PurePosixPath(_EGRESS)))
        for mount in mounts:
            args.extend(("--mount", mount.argument(self._runtime)))
        args.extend(
            (
                "--entrypoint",
                _SHELL,
                image,
                "-c",
                KEEPALIVE,
            )
        )
        try:
            self._launch(name, args)
            self._control(
                [
                    *self._exec_prefix()[1:],
                    name,
                    _SHELL,
                    "-c",
                    f"umask 077; mkdir -p {_HOME}/.cache && test -w {_HOME}",
                ]
            )
        except BaseException:
            self._remove(name)
            raise
        return name

    def _launch(self, name: str, args: list[str]) -> None:
        # Retain the name before submitting `run`: a timed-out client may have created it.
        self._containers.add(name)
        self._starting.add(name)
        try:
            self._control(args)
        finally:
            self._starting.discard(name)

    def _image_and_network(self) -> tuple[str, str]:
        if self.config.image:
            return self.config.image, "none"
        if self._runtime != "docker":
            raise ContainerError("Compose and devcontainer reuse currently require Docker.")
        if self._managed_app is not None:
            return self._managed_app[0], self._managed_network
        if self.config.compose_file and self.config.service:
            try:
                return self._existing_image()
            except ContainerError as existing_error:
                try:
                    return self._managed_compose(self.config.compose_file, self.config.service)
                except (ComposeError, ValueError) as exc:
                    raise ContainerError(
                        f"{existing_error} Managed Compose startup was unavailable: {exc}"
                    ) from exc
        try:
            return self._existing_image()
        except ContainerError as existing_error:
            if self.config.devcontainer:
                return self._devcontainer_image(existing_error)
            raise

    def _devcontainer_image(self, existing_error: ContainerError) -> tuple[str, str]:
        assert self.config.devcontainer is not None
        path = self._config_path(self.config.devcontainer)
        executable = shutil.which("devcontainer")
        if executable is None:
            raise ContainerError(
                f"{existing_error} Install the devcontainer CLI to read a local configuration."
            ) from existing_error
        try:
            checked = subprocess.run(
                [
                    executable,
                    "read-configuration",
                    "--workspace-folder",
                    str(self.workspace),
                    "--config",
                    str(path),
                ],
                env=self._runtime_env,
                capture_output=True,
                check=True,
                text=True,
                timeout=30,
            )
            configured = json.loads(checked.stdout)["configuration"]
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
            raise ContainerError(
                "The devcontainer CLI could not read the selected configuration."
            ) from exc
        if not isinstance(configured, dict):
            raise ContainerError("The devcontainer CLI did not return a usable configuration.")
        if set(configured) & {
            "build",
            "dockerFile",
            "features",
            "mounts",
            "runArgs",
            "workspaceMount",
        }:
            raise ContainerError(
                "Reuse a prebuilt running devcontainer for builds, features or custom mounts."
            )
        if configured.get("workspaceFolder", str(self.workdir)) != str(self.workdir):
            raise ContainerError(
                "The devcontainer workspace folder must match the configured working directory."
            )
        image = configured.get("image")
        if isinstance(image, str) and _IMAGE.fullmatch(image):
            return image, "none"
        compose = configured.get("dockerComposeFile")
        if isinstance(compose, list) and len(compose) == 1:
            (compose,) = compose
        service = self.config.service or configured.get("service")
        if not isinstance(compose, str) or not isinstance(service, str):
            raise ContainerError(
                "The devcontainer needs a local image or a single declarative Compose file."
            )
        compose_path = Path(os.path.abspath(path.parent / compose))
        if not _below(compose_path, self.workspace):
            raise ContainerError("The devcontainer Compose file must be inside the workspace.")
        try:
            return self._managed_compose(str(compose_path.relative_to(self.workspace)), service)
        except (ComposeError, ValueError) as exc:
            raise ContainerError(f"Managed devcontainer startup was unavailable: {exc}") from exc

    def _existing_image(self) -> tuple[str, str]:
        if self.config.compose_file:
            selector = self._config_path(self.config.compose_file)
            if not self.config.service:
                raise ContainerError("Select a Compose service in trusted scope.")
            labels = {"com.docker.compose.service": self.config.service}
        else:
            assert self.config.devcontainer is not None
            selector = self._config_path(self.config.devcontainer)
            labels = {"devcontainer.local_folder": str(self.workspace)}
            if self.config.service:
                labels["com.docker.compose.service"] = self.config.service
        filters = [
            item for key, value in labels.items() for item in ("--filter", f"label={key}={value}")
        ]
        running = self._control(["ps", "--quiet", *filters]).splitlines()
        selected = []
        for candidate in running:
            data = self._inspect("container", candidate)
            config_labels = data.get("Config", {}).get("Labels") or {}
            if self.config.compose_file:
                label = config_labels.get("com.docker.compose.project.config_files", "")
                matches = Path(label).resolve() == selector if label and "," not in label else False
            else:
                label = config_labels.get("devcontainer.config_file", "")
                matches = Path(label).resolve() == selector if label else False
            if matches:
                selected.append(data)
        if len(selected) != 1:
            raise ContainerError(
                "Reuse requires exactly one running service matching the selected container configuration."
            )
        data = selected[0]
        image = data.get("Image", "")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image):
            raise ContainerError("The selected service does not identify a local immutable image.")
        networks = data.get("NetworkSettings", {}).get("Networks") or {}
        if len(networks) != 1:
            raise ContainerError("The selected service requires exactly one closed network.")
        name, attachment = next(iter(networks.items()))
        if name == "none" or (self.config.devcontainer and name in {"bridge", "default"}):
            # Standalone devcontainers often start on Docker's default bridge. Reuse their
            # image in a fresh, session-owned network namespace with no external interfaces.
            return image, "none"
        network_id = attachment.get("NetworkID", "")
        if not re.fullmatch(r"[0-9a-f]{64}", network_id):
            raise ContainerError("The selected service does not identify a local network.")
        self._validate_network(network_id)
        return image, network_id

    def _managed_compose(self, compose_file: str, app: str) -> tuple[str, str]:
        selector = self._config_path(compose_file)
        project, definitions = read_project(selector, app, self.workspace, str(self.workdir))
        self._service_names = tuple(item.name for item in definitions if item.name != app)
        if project is not None:
            return self._start_shared_project(project, selector, definitions, app)
        for definition in definitions:
            self._control(["image", "inspect", definition.image])
        network_name = f"harness-{uuid.uuid4().hex}"
        network_id = self._control(
            [
                "network",
                "create",
                "--internal",
                "--driver",
                "bridge",
                "--opt",
                "com.docker.network.bridge.gateway_mode_ipv4=isolated",
                network_name,
            ]
        )
        self._managed_network = network_id
        limits = self.config.limits
        try:
            for definition in definitions:
                if definition.name == app:
                    self._managed_app = definition.image, definition.name, definition.environment
                    continue
                name = f"harness-{uuid.uuid4().hex}"
                self._managed_services.add(name)
                args = [
                    "run",
                    "--detach",
                    "--name",
                    name,
                    "--label",
                    f"{_LABEL}={name}",
                    "--pull=never",
                    "--network",
                    network_id,
                    "--network-alias",
                    definition.name,
                    "--security-opt=no-new-privileges",
                    "--pids-limit",
                    str(limits.pids),
                    "--memory",
                    limits.memory,
                    "--memory-swap",
                    limits.memory,
                    "--cpus",
                    str(limits.cpus),
                ]
                for key, value in definition.environment.items():
                    args.extend(("--env", f"{key}={value}"))
                if definition.entrypoint:
                    args.extend(("--entrypoint", definition.entrypoint[0]))
                args.extend((definition.image, *definition.entrypoint[1:], *definition.command))
                self._launch(name, args)
            self._validate_network(network_id)
        except BaseException:
            self._close_compose()
            raise
        assert self._managed_app is not None
        return self._managed_app[0], network_id

    def _close_compose(self) -> None:
        if self._shared_project:
            self._managed_network = ""
            self._managed_app = None
            self._shared_project = None
            return
        for name in tuple(self._managed_services):
            self._remove(name)
            self._managed_services.discard(name)
        if self._managed_network:
            self._control(["network", "rm", self._managed_network])
            self._managed_network = ""
        self._managed_app = None

    def _start_shared_project(
        self, project: str, selector: Path, definitions: tuple[Service, ...], app: str
    ) -> tuple[str, str]:
        """Converge one project-owned stack without restarting it on session changes."""
        selected = next(item for item in definitions if item.name == app)
        limits = self.config.limits
        companions = {}
        for item in definitions:
            if item.name == app:
                continue
            entry = {
                "image": item.image,
                "environment": {k: v.replace("$", "$$") for k, v in item.environment.items()},
                "security_opt": ["no-new-privileges"],
                "pids_limit": limits.pids,
                "mem_limit": limits.memory,
                "memswap_limit": limits.memory,
                "cpus": limits.cpus,
            }
            if item.command:
                entry["command"] = [part.replace("$", "$$") for part in item.command]
            if item.entrypoint:
                entry["entrypoint"] = [part.replace("$", "$$") for part in item.entrypoint]
            companions[item.name] = entry
        if not companions:
            raise ContainerError("A named isolated Compose project needs at least one companion.")
        fingerprint = json.dumps([str(selector), companions], sort_keys=True).encode()
        key = hashlib.sha256(fingerprint).hexdigest()
        network_name = f"{project}_default"
        document = {
            "services": {
                name: {**entry, "labels": {_STACK: key}} for name, entry in companions.items()
            },
            "networks": {
                "default": {
                    "internal": True,
                    "driver": "bridge",
                    "driver_opts": {"com.docker.network.bridge.gateway_mode_ipv4": "isolated"},
                    "labels": {_STACK: key},
                },
            },
        }
        locks = state_dir() / "compose-locks"
        locks.mkdir(parents=True, exist_ok=True)
        with (locks / project).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            running = set()
            for existing in self._control(
                ["ps", "-aq", "--filter", f"label={_PROJECT}={project}"]
            ).splitlines():
                info = self._inspect("container", existing)
                labels = info.get("Config", {}).get("Labels") or {}
                if labels.get(_STACK) != key:
                    raise ContainerError(
                        f"Compose project {project} already exists with different settings."
                    )
                if (
                    info.get("State", {}).get("Running")
                    and labels.get("com.docker.compose.oneoff", "").lower() != "true"
                    and network_name in (info.get("NetworkSettings", {}).get("Networks") or {})
                ):
                    running.add(labels.get("com.docker.compose.service"))
            networks = self._control(["network", "ls", "--format", "{{.Name}}"]).splitlines()
            if network_name in networks:
                network = self._inspect("network", network_name)
                if (network.get("Labels") or {}).get(_STACK) != key:
                    raise ContainerError(
                        f"Compose network {network_name} already exists with different settings."
                    )
                self._shared_project = project, key
                self._validate_network(network_name)
                if companions.keys() <= running:
                    self._managed_network = network["Id"]
                    self._managed_app = selected.image, selected.name, selected.environment
                    return selected.image, self._managed_network
            self._control(
                [
                    "compose",
                    "--env-file",
                    "/dev/null",
                    "-p",
                    project,
                    "-f",
                    "-",
                    "up",
                    "-d",
                    "--no-build",
                    "--pull",
                    "never",
                    "--no-recreate",
                ],
                body=json.dumps(document),
                timeout=60,
            )
            network = self._inspect("network", network_name)
            self._shared_project = project, key
            self._validate_network(network["Id"])
        self._managed_network = network["Id"]
        self._managed_app = selected.image, selected.name, selected.environment
        return selected.image, self._managed_network

    @property
    def services(self) -> tuple[str, ...]:
        """The names of the other containers, as found when the network was last validated."""
        return self._companion_names

    def describe_environment(self) -> str:
        source = self.config.devcontainer or self.config.compose_file
        if not source:
            return ""
        names = ", ".join(f"`{service}`" for service in self._service_names)
        text = f"The container setup is described by `{source}`. You are in the app container."
        if names:
            text += (
                f" Companion services already running on its internal network: {names}. "
                "Use these service names as hostnames. Localhost refers to the app container."
            )
        return text + " Docker is managed by the host. Connect to the services directly from here."

    def _config_path(self, name: str) -> Path:
        requested = self.workspace / name
        resolved = requested.resolve(strict=True)
        if requested != resolved or not _below(resolved, self.workspace) or not resolved.is_file():
            raise ContainerError(
                "The selected configuration must be a regular file within the workspace."
            )
        return resolved

    def _inspect(self, kind: str, identifier: str) -> dict[str, Any]:
        try:
            result = json.loads(self._control([kind, "inspect", identifier]))
            (data,) = result
            if not isinstance(data, dict):
                raise TypeError("unexpected inspect object")
            return data
        except (ValueError, TypeError) as exc:
            raise ContainerError(f"Could not validate the runtime's {kind} configuration.") from exc

    def _validate_network(self, network_id: str) -> None:
        network = self._inspect("network", network_id)
        options = network.get("Options") or {}
        gateway = "com.docker.network.bridge.gateway_mode_"
        if (
            network.get("Internal") is not True
            or network.get("Driver") != "bridge"
            or options.get(gateway + "ipv4") != "isolated"
            or (network.get("EnableIPv6") and options.get(gateway + "ipv6") != "isolated")
        ):
            raise ContainerError(
                "The service network must be an internal bridge with isolated gateways."
            )
        companions: set[str] = set()
        attached = self._control(
            ["ps", "-q", "--no-trunc", "--filter", f"network={network['Id']}"]
        ).splitlines()
        for container_id in attached:
            try:
                data = self._inspect("container", container_id)
            except ContainerError as exc:
                if "No such container" in str(exc):
                    continue
                raise
            name = data.get("Name", "").lstrip("/")
            if name == self._name:
                continue
            names = data.get("NetworkSettings", {}).get("Networks") or {}
            if len(names) != 1:
                raise ContainerError("A companion container is connected to multiple networks.")
            (attachment,) = names.values()
            if attachment.get("NetworkID") != network["Id"]:
                continue
            companions.update(
                name
                for name in (name, *(attachment.get("Aliases") or ()))
                if isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name)
            )
            if name in self._containers:
                continue
            host = data.get("HostConfig") or {}
            if (
                host.get("Privileged")
                or host.get("CapAdd")
                or host.get("Devices")
                or host.get("DeviceRequests")
                or host.get("PortBindings")
                or host.get("PidMode") == "host"
                or host.get("IpcMode") == "host"
                or host.get("CgroupnsMode") == "host"
            ):
                raise ContainerError("A companion container exposes host privileges or ports.")
            labels = data.get("Config", {}).get("Labels") or {}
            if self._shared_project and (
                labels.get(_STACK) == self._shared_project[1]
                and labels.get(_LABEL) == name
                and labels.get("com.docker.compose.oneoff") == "True"
                and host.get("ReadonlyRootfs") is True
            ):
                continue
            for mount in data.get("Mounts") or ():
                if mount.get("Type") == "volume" and mount.get("Driver") == "local":
                    volume = self._inspect("volume", mount["Name"])
                    if not volume.get("Options"):
                        continue
                if mount.get("Type") != "tmpfs":
                    raise ContainerError(
                        "A companion container exposes a host bind mount or external volume."
                    )
        self._companion_names = tuple(sorted(companions))

    def _remove(self, name: str) -> None:
        try:
            self._control(["rm", "--force", "--volumes", name], timeout=15)
        except ContainerError as exc:
            if "No such container" not in str(exc) and "no container with name or ID" not in str(
                exc
            ):
                raise
        self._containers.discard(name)

    def _running(self, name: str) -> bool:
        try:
            return (
                self._control(["container", "inspect", "--format", "{{.State.Running}}", name])
                == "true"
            )
        except ContainerError as exc:
            # Only a missing container is replaced. Another problem of the runtime is reported.
            if "no such" in str(exc).lower():
                return False
            raise

    def _mount_snapshot(
        self, mounts: tuple[_Mount, ...]
    ) -> tuple[tuple[_Mount, tuple[int, int, int] | None], ...]:
        def identity(path: Path) -> tuple[int, int, int] | None:
            info = _stat(path)
            if info is None:
                return None
            return info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)

        snapshot = []
        for mount in mounts:
            if mount.target.is_relative_to(self.workdir):
                original = self.workspace / mount.target.relative_to(self.workdir)
            else:
                original = Path(mount.target)
            snapshot.append((mount, identity(original)))
        return tuple(snapshot)

    def _prepare(self, credentials: tuple[str, ...]) -> None:
        if self._closed:
            raise ContainerError("The container session has closed.")
        if not self._runtime:
            self._select_runtime()
        if not self._atexit:
            atexit.register(self.close)
            self._atexit = True
            _ACTIVE.add(self)
        try:
            mounts = self._workspace_mounts(
                credentials,
                read_only=self.limits.read_only_workspace,
                only=self.limits.only,
            )
            snapshot = self._mount_snapshot(mounts)
            if self._name and snapshot == self._mount_state and self._running(self._name):
                if self._network_id not in {"", "none"}:
                    self._validate_network(self._network_id)
                if self.egress is not None:
                    self.egress.ensure_running()
                return
            if self._name:
                self._reset()
            self._name = self._new_container(mounts, broker=True)
            if snapshot != self._mount_snapshot(mounts):
                raise ContainerError("A protected workspace path changed during container startup.")
            self._mount_state = snapshot
            if self.egress is not None:
                self.egress.attach(self._exec_prefix(), self._name, runtime_env=self._runtime_env)
        except BaseException:
            try:
                self._reset()
            finally:
                self._close_compose()
            raise

    def start(self) -> None:
        with self._lock:
            try:
                self._prepare(())
            except BaseException:
                self.close()
                raise

    def _reset(self) -> None:
        if self.egress is not None:
            self.egress.detach()
        if self._name:
            self._remove(self._name)
            self._name = ""

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._reset()
            self._close_compose()
            for name in tuple(self._containers):
                self._remove(name)
            if self.egress is not None:
                self.egress.close()
            if self._masks is not None:
                self._masks.cleanup()
            if self._atexit:
                atexit.unregister(self.close)
                self._atexit = False
            _ACTIVE.discard(self)

    def abandon(self) -> None:
        """Remove what the session left on the machine, before a signal ends the process.

        A running command holds the lock, so this works without it. It goes on after an error:
        nothing can be done about one any more.
        """
        self._closed = True
        end = time.monotonic() + 10
        for name in tuple(self._containers):
            with contextlib.suppress(Exception):
                # The client of a `run` goes on without us and may still make the container.
                while name in self._starting and time.monotonic() < end:
                    if self._control(["ps", "--all", "--quiet", "--filter", f"name={name}"]):
                        break
                    time.sleep(0.1)
                self._remove(name)
        for step in (
            self._close_compose,
            self.egress.close if self.egress is not None else None,
            self._masks.cleanup if self._masks is not None else None,
        ):
            if step is not None:
                with contextlib.suppress(Exception):
                    step()

    def wrap(self, command: str, *args: Any, **kwargs: Any) -> str:
        raise ContainerError("Use the container executor for commands in a container session.")

    def execute(
        self,
        command: str,
        *,
        timeout: int | None = None,
        cancellation_event: threading.Event | None = None,
        environment: Mapping[str, str] | None = None,
        credentials: tuple[str, ...] = (),
        read_only: bool = False,
        only: tuple[str, ...] | None = None,
    ) -> ExecuteResponse:
        if not isinstance(command, str) or not command:
            return _error("Command must be a non-empty string.")
        if timeout is not None and timeout <= 0:
            raise ValueError("timeout must be positive")
        while not self._lock.acquire(timeout=0.1):
            if cancellation_event is not None and cancellation_event.is_set():
                return _error("Container command cancelled.", 130)
        try:
            if cancellation_event is not None and cancellation_event.is_set():
                return _error("Container command cancelled.", 130)
            try:
                self._prepare(credentials)
                constrained = read_only or only is not None
                if constrained:
                    if only is not None and self.limits.only is not None:
                        only = tuple(
                            {
                                str(candidate)
                                for requested in map(Path, only)
                                for permitted in map(Path, self.limits.only)
                                for candidate, parent in (
                                    (requested, permitted),
                                    (permitted, requested),
                                )
                                if candidate.is_relative_to(parent)
                            }
                        )
                    mounts = self._workspace_mounts(
                        credentials,
                        read_only=read_only or self.limits.read_only_workspace,
                        only=only,
                    )
                    name = self._new_container(mounts, broker=False)
                else:
                    name = self._name
                try:
                    return self._run(
                        name,
                        command,
                        timeout,
                        cancellation_event,
                        environment,
                        broker=not constrained,
                    )
                finally:
                    if constrained:
                        self._remove(name)
            except (OSError, ContainerError) as exc:
                return _error(str(exc))
        finally:
            self._lock.release()

    def capture(
        self, script: str, *args: str, credentials: tuple[str, ...] = (), body: bytes = b""
    ) -> container_files.Captured:
        """Run a script of the harness's own in the session's container, for the file tools.

        `credentials` are those that a command would get, so that the container stays the same.
        The scripts limit their output themselves.
        """
        with self._lock:
            self._prepare(credentials)
            prefix = self._exec_prefix(broker=False)
            try:
                done = subprocess.run(
                    [*prefix, "-i", self._name, _SHELL, "-c", script, _SHELL, *args],
                    input=body,
                    capture_output=True,
                    env=self._runtime_env,
                    timeout=60,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise ContainerError("The container did not answer in time.") from exc
        errors = done.stderr.decode("utf-8", errors="replace")
        return container_files.Captured(done.returncode, done.stdout, errors)

    def _run(
        self,
        name: str,
        command: str,
        timeout: int | None,
        cancellation_event: threading.Event | None,
        environment: Mapping[str, str] | None,
        *,
        broker: bool,
    ) -> ExecuteResponse:
        maximum = self.config.limits.wall_seconds
        duration = min(timeout, maximum) if timeout is not None else maximum
        prefix = self._exec_prefix(environment, broker=broker)
        args = [*prefix, name, _SHELL, "-c", command]
        with subprocess.Popen(
            args,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self._runtime_env,
        ) as process:
            try:
                output, truncated, interrupted = _collect(process, duration, cancellation_event)
                if not interrupted:
                    code = process.wait()
                    output = output or "<no output>"
                    if truncated:
                        output = f"{output.rstrip()}\n\n... Container output truncated."
                    if code:
                        output = f"{output.rstrip()}\n\nExit code: {code}"
                    return ExecuteResponse(output=output, exit_code=code, truncated=truncated)
            except BaseException:
                if name == self._name:
                    self._reset()
                process.kill()
                raise
            try:
                if name == self._name:
                    self._reset()
            finally:
                process.kill()
            reason = (
                "Container command cancelled."
                if interrupted == 130
                else f"Container command timed out after {duration} seconds."
            )
            return ExecuteResponse(
                output=f"{output}\n{reason}".lstrip(), exit_code=interrupted, truncated=truncated
            )


def abandon_all() -> None:
    """Remove the containers of all sessions of this process (`ContainerBackend.abandon`)."""
    threads = [threading.Thread(target=session.abandon) for session in tuple(_ACTIVE)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def _collect(
    process: subprocess.Popen[bytes],
    duration: int,
    cancel: threading.Event | None,
) -> tuple[str, bool, int]:
    end = time.monotonic() + duration
    assert process.stdout is not None and process.stderr is not None
    buffers = [bytearray(), bytearray()]
    truncated = False
    interrupted = 0
    with selectors.DefaultSelector() as streams:
        streams.register(process.stdout, selectors.EVENT_READ, buffers[0])
        streams.register(process.stderr, selectors.EVENT_READ, buffers[1])
        while streams.get_map() or process.poll() is None:
            if cancel is not None and cancel.is_set():
                interrupted = 130
                break
            remaining = end - time.monotonic()
            if remaining <= 0:
                interrupted = 124
                break
            for key, _ in streams.select(min(remaining, 0.1)):
                chunk = os.read(key.fd, 8192)
                if not chunk:
                    streams.unregister(key.fileobj)
                    continue
                available = _OUTPUT_LIMIT // 2 - len(key.data)
                key.data.extend(chunk[:available])
                truncated |= len(chunk) > available
    stdout, stderr = (buffer.decode("utf-8", errors="replace") for buffer in buffers)
    if stderr:
        errors = "\n".join(f"[stderr] {line}" for line in stderr.strip().splitlines())
        stdout = f"{stdout.rstrip()}\n{errors}".lstrip()
    return stdout, truncated, interrupted


def _error(output: str, exit_code: int = 1) -> ExecuteResponse:
    return ExecuteResponse(output=output, exit_code=exit_code, truncated=False)


class ContainerShellBackend(NativeFiles):
    """The files and the shell of a container session, by the paths of the container.

    The tools use the checkout, a live mount, on this machine. The rest is in the container."""

    def __init__(
        self,
        *args: Any,
        sandbox: ContainerBackend,
        discover: Callable[[], WorkspaceDiscovery] | None = None,
        **kwargs: Any,
    ) -> None:
        env = kwargs.get("env") or {}
        self._command_env = {key: value for key, value in env.items() if key in _ENV_KEYS}
        super().__init__(*args, **kwargs)
        self.sandbox = sandbox
        self.discover = discover

    @property
    def sandboxed(self) -> bool:
        return True

    # Every path that a tool gets or returns is one of the container. ---------------------

    def _named(self, name: str) -> str:
        """The absolute path in the container; one of the checkout below the working directory."""
        path = os.path.normpath(os.path.join(self.sandbox.workdir, name))
        path = "/" + path.lstrip("/")
        return self._shown(path)

    def _shown(self, path: str) -> str:
        """The checkout has the path it has on this machine in the container too."""
        found = PurePosixPath(path)
        if not found.is_relative_to(self.sandbox.workspace):
            return path
        return str(self.sandbox.workdir / found.relative_to(self.sandbox.workspace))

    def _local(self, path: str) -> Path | None:
        """Where a path of the container is on this machine, or None if only the container can
        tell: outside the checkout, or behind a link that leads out of it."""
        found = PurePosixPath(path)
        if not found.is_relative_to(self.sandbox.workdir):
            return None
        local = (self.sandbox.workspace / found.relative_to(self.sandbox.workdir)).resolve()
        return local if local.is_relative_to(self.sandbox.workspace) else None

    def _resolve_path(self, key: str) -> Path:
        path = self._local(self._named(key))
        if path is None:
            raise PermissionError("Container native file access is limited to the workspace.")
        limits = self.sandbox.limits
        if any(path.is_relative_to(Path(name)) for name in (*limits.unreadable, *limits.logins)):
            raise PermissionError("A protected workspace file cannot be read.")
        return path

    def _capture(self, script: str, *args: str, body: bytes = b"") -> container_files.Captured:
        # What a command gets, not the few names that were looked at for this call: with other
        # credentials the container would be replaced.
        discovery = self.discover() if self.discover is not None else None
        if discovery is not None and not discovery.complete:
            raise ContainerError("Workspace credential discovery was incomplete.")
        credentials = discovery.credentials.paths if discovery is not None else ()
        return self.sandbox.capture(script, *args, credentials=credentials, body=body)

    def _translated(self, result: Any, items: str) -> Any:
        """A result of the tools on this machine, with the paths that the container has."""
        host, here = str(self.sandbox.workspace), str(self.sandbox.workdir)
        listed = getattr(result, items)
        if listed is not None:
            listed = [{**item, "path": self._shown_entry(item["path"])} for item in listed]
        error = result.error.replace(host, here) if result.error else result.error
        return replace(result, **{items: listed, "error": error})

    def _shown_entry(self, path: str) -> str:
        return self._shown(path) + ("/" if path.endswith("/") else "")

    def ls(self, path: str) -> LsResult:
        path = self._named(path)
        local = self._local(path)
        if local is not None and not self._leads_out(local):
            return self._translated(super().ls(path), "entries")
        try:
            return container_files.ls(self._capture, path)
        except (OSError, ContainerError) as exc:
            return LsResult(error=f"Cannot list '{path}': {exc}")

    def _leads_out(self, directory: Path) -> bool:
        """Whether a link in the directory can only be followed in the container."""
        try:
            links = [entry.name for entry in os.scandir(directory) if entry.is_symlink()]
        except OSError:
            return False
        return any(self._local(self._shown(str(directory / name))) is None for name in links)

    def glob(self, pattern: str, path: str | None = None) -> GlobResult:
        pattern, path = container_files.split_pattern(pattern, path)
        path = self._named(path or ".")
        if self._local(path) is not None:
            return self._translated(super().glob(pattern, path), "matches")
        try:
            other = str(self.sandbox.workspace)
            return container_files.glob(self._capture, pattern, path, other=other)
        except (OSError, ContainerError) as exc:
            return GlobResult(error=f"Error globbing path '{path}': {exc}", matches=[])

    def grep(
        self,
        pattern: str,
        path: str | None = None,
        glob: str | None = None,
        *,
        max_count: int | None = None,
        context_lines: int = 0,
        ignore_case: bool = False,
    ) -> GrepResult:
        path = self._named(path or ".")
        if self._local(path) is not None:
            found = super().grep(
                pattern,
                path,
                glob,
                max_count=max_count,
                context_lines=context_lines,
                ignore_case=ignore_case,
            )
            return self._translated(found, "matches")
        try:
            return container_files.grep(
                self._capture,
                pattern,
                path,
                glob,
                other=str(self.sandbox.workspace),
                max_count=max_count,
                ignore_case=ignore_case,
            )
        except (OSError, ContainerError) as exc:
            return GrepResult(error=f"Error searching path '{path}': {exc}", matches=[])

    def read(self, file_path: str, offset: int = 0, limit: int = 2000) -> ReadResult:
        file_path = self._named(file_path)
        kind = _get_backend_read_file_type(file_path)
        try:
            if self._local(file_path) is None:
                raw = container_files.read(self._capture, file_path)
            else:
                raw = self._read_workspace(file_path, kind)
        except (OSError, RuntimeError) as exc:
            return ReadResult(error=f"Error reading file '{file_path}': {self._said(exc)}")
        if kind == "video" and len(raw) > MAX_VIDEO_INPUT_BYTES:
            return ReadResult(
                error=f"Video file exceeds maximum input size of {MAX_VIDEO_INPUT_BYTES} bytes"
            )
        if kind != "text":
            return ReadResult(
                file_data=FileData(content=base64.b64encode(raw).decode("ascii"), encoding="base64")
            )
        try:
            content = raw.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError as exc:
            return ReadResult(error=f"Error reading file '{file_path}': {exc}")
        empty = check_empty_content(content)
        if empty:
            return ReadResult(file_data=FileData(content=empty, encoding="utf-8"))
        return slice_read_response(FileData(content=content, encoding="utf-8"), offset, limit)

    def _read_workspace(self, file_path: str, kind: str) -> bytes:
        # A check followed by reopening a pathname would let a background container process
        # replace a host-side path ancestor. Open each parent without following symlinks.
        path = self._resolve_path(file_path)
        with _parent(str(path)) as (parent, name):
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise OSError("Native reads require a regular workspace file.")
            # One byte more than allowed is enough to refuse it.
            return file.read(MAX_VIDEO_INPUT_BYTES + 1 if kind == "video" else -1)

    def _said(self, error: Exception | str) -> str:
        return str(error).replace(str(self.sandbox.workspace), str(self.sandbox.workdir))

    def write(self, file_path: str, content: str) -> WriteResult:
        file_path = self._named(file_path)
        if self._local(file_path) is not None:
            done = super().write(file_path, content)
            return replace(done, error=self._said(done.error)) if done.error else done
        try:
            self._changes_container()
            container_files.write(self._capture, file_path, content)
        except (OSError, RuntimeError, UnicodeError) as exc:
            return WriteResult(error=f"Error writing file '{file_path}': {exc}")
        return WriteResult(path=file_path)

    def edit(
        self, file_path: str, old_string: str, new_string: str, replace_all: bool = False
    ) -> EditResult:
        file_path = self._named(file_path)
        if self._local(file_path) is not None:
            done = super().edit(file_path, old_string, new_string, replace_all)
            return replace(done, error=self._said(done.error)) if done.error else done
        try:
            self._changes_container()
            content = container_files.read(self._capture, file_path).decode("utf-8")
            result = perform_string_replacement(content, old_string, new_string, replace_all)
            if isinstance(result, str):
                return EditResult(error=result)
            content, occurrences = result
            container_files.write(self._capture, file_path, content)
        except (OSError, RuntimeError, UnicodeError) as exc:
            return EditResult(error=f"Error editing file '{file_path}': {exc}")
        return EditResult(path=file_path, occurrences=int(occurrences))

    def delete(self, file_path: str) -> DeleteResult:
        file_path = self._named(file_path)
        # A link is deleted where it is, wherever it leads.
        if PurePosixPath(file_path).is_relative_to(self.sandbox.workdir):
            done = super().delete(file_path)
            return replace(done, error=self._said(done.error)) if done.error else done
        try:
            self._changes_container()
            container_files.delete(self._capture, file_path, recursive=_RECURSIVE.get())
        except (OSError, RuntimeError) as exc:
            return DeleteResult(error=f"Error deleting '{file_path}': {exc}")
        return DeleteResult(path=file_path)

    def _changes_container(self) -> None:
        # The commands of such a session run in containers of their own, which do not see it.
        if self.sandbox.limits.read_only_workspace or self.sandbox.limits.only is not None:
            raise PermissionError("Only the files of this task can be changed.")

    def _mutation_path(self, file_path: str) -> str:
        found = PurePosixPath(self._named(file_path))
        if not found.is_relative_to(self.sandbox.workdir):
            raise PermissionError("Container native file access is limited to the workspace.")
        path = self.sandbox.workspace / found.relative_to(self.sandbox.workdir)
        limits = self.sandbox.limits
        if limits.read_only_workspace:
            raise PermissionError("The container workspace is read-only.")
        reserved = (self.sandbox.workspace / ".git", self.sandbox.workspace / ".agent-harness")
        if any(
            path.is_relative_to(protected) or protected.is_relative_to(path)
            for protected in (*reserved, *(Path(name) for name in limits.read_only))
        ):
            raise PermissionError("A protected workspace path cannot be changed.")
        protected = (*limits.unreadable, *limits.logins)
        if any(path.is_relative_to(Path(name)) for name in protected):
            raise PermissionError("A protected workspace file cannot be changed.")
        return str(path)

    def _execute(self, command: str, **kwargs: Any) -> ExecuteResponse:
        access = _ACCESS.get()
        if access.outside or access.trial:
            return _error(
                "Container sessions cannot run commands outside the container or in a host trial."
            )
        if access.credentials or access.readable:
            return _error("Container shell commands cannot unmask credential files.")
        if access.network and not self.sandbox.routes:
            return _error("This container session has no authorized egress route.")
        discovery = access.discovery or (self.discover() if self.discover is not None else None)
        if discovery is not None and not discovery.complete:
            return _error("Not run: workspace credential discovery was incomplete.")
        # Preserve the normal short shell timeout, with the session's wall limit as a hard cap.
        if kwargs.get("timeout") is None:
            kwargs["timeout"] = self._default_timeout
        return self.sandbox.execute(
            _hardened(command),
            credentials=discovery.credentials.paths if discovery is not None else (),
            read_only=access.read_only,
            only=access.only,
            environment=self._command_env,
            **kwargs,
        )
