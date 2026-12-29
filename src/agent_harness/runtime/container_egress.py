"""Session egress for a container with no external network interface."""

from __future__ import annotations

import shutil
import socket
import subprocess
import tempfile
import threading
from collections.abc import Mapping
from contextlib import ExitStack
from pathlib import Path

import certifi

from agent_harness.permissions import PolicyError
from agent_harness.runtime import egress_relay
from agent_harness.runtime.gradle import write_route
from agent_harness.runtime.registries import Registries

MOUNT = "/mnt/harness-egress"
_PORT = egress_relay.PORT
_ADDRESS = f"http://127.0.0.1:{_PORT}"
_PROBE = """
import socket, time

for _ in range(40):
    try:
        with socket.create_connection(("127.0.0.1", PORT), timeout=1) as conn:
            conn.sendall(b"CONNECT harness-egress-probe.invalid:443 HTTP/1.1\\r\\n\\r\\n")
            received = conn.makefile("rb").read(4096)
            if b"403" in received.split(b"\\r\\n", 1)[0] and b"not a host" in received:
                raise SystemExit(0)
    except OSError:
        pass
    time.sleep(0.05)
raise SystemExit(1)
""".replace("PORT", str(_PORT))


class ContainerEgress:
    """Own public client settings and a relay to one host-side broker route."""

    def __init__(self, registries: Registries) -> None:
        self._resources = ExitStack()
        self._process: subprocess.Popen[bytes] | None = None
        self._relay: egress_relay.Relay | None = None
        self._thread: threading.Thread | None = None
        try:
            root = Path(
                self._resources.enter_context(
                    tempfile.TemporaryDirectory(prefix="harness-egress-", dir="/tmp")
                )
            ).resolve()
            self.directory = root / "client"
            self.directory.mkdir(mode=0o755)
            shutil.copyfile(egress_relay.__file__, self.directory / "relay.py")
            self._socket = root / "broker.sock"
            gateway = registries.gateway
            self._resources.callback(gateway.close)
            route, env = registries.container_route(self.directory, MOUNT, _ADDRESS)
            certificate = gateway.certificate
            (self.directory / "gateway.pem").write_bytes(certificate)
            (self.directory / "authorities.pem").write_bytes(
                Path(certifi.where()).read_bytes() + b"\n" + certificate
            )
            write_route(str(self.directory), _ADDRESS, certificate)
            # Java and Gradle do not use HTTPS_PROXY. The trust store holds the broker's
            # public certificate; the broker validates upstream certificates itself.
            (self.directory / "gradle.properties").unlink()
            self.environment = {
                **env,
                "YARN_HTTP_PROXY": _ADDRESS,
                "YARN_HTTPS_PROXY": _ADDRESS,
                "YARN_HTTPS_CA_FILE_PATH": f"{MOUNT}/authorities.pem",
                "HF_HUB_DISABLE_XET": "1",
                "JAVA_TOOL_OPTIONS": (
                    f"-Dhttp.proxyHost=127.0.0.1 -Dhttp.proxyPort={_PORT} "
                    f"-Dhttps.proxyHost=127.0.0.1 -Dhttps.proxyPort={_PORT} "
                    f"-Djavax.net.ssl.trustStore={MOUNT}/gateway.p12 "
                    "-Djavax.net.ssl.trustStoreType=PKCS12 -Djavax.net.ssl.trustStorePassword=changeit"
                ),
            }
            for path in self.directory.iterdir():
                path.chmod(0o444)
            self._resources.enter_context(gateway.open_socket(route, str(self._socket)))
        except BaseException:
            self.close()
            raise

    def _dial(self) -> socket.socket:
        stream = socket.socket(socket.AF_UNIX)
        stream.settimeout(90)
        try:
            stream.connect(str(self._socket))
        except BaseException:
            stream.close()
            raise
        return stream

    def attach(
        self, argv: list[str], container_id: str, *, runtime_env: Mapping[str, str] | None = None
    ) -> None:
        """Attach the exec stream and check the whole transport before use."""
        self.detach()
        self._process = subprocess.Popen(
            [*argv, "-i", container_id, "python3", "-I", "-u", f"{MOUNT}/relay.py"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env=runtime_env,
        )
        try:
            assert self._process.stdout is not None and self._process.stdin is not None
            self._relay = egress_relay.Relay(self._process.stdout, self._process.stdin, self._dial)
            self._thread = threading.Thread(target=self._relay.read, daemon=True)
            self._thread.start()
            checked = subprocess.run(
                [*argv, container_id, "python3", "-I", "-c", _PROBE],
                capture_output=True,
                timeout=25,
                check=False,
                env=runtime_env,
            )
            if checked.returncode or self._process.poll() is not None:
                raise PolicyError(
                    "container egress probe failed; check Python 3 and the broker mount"
                )
        except subprocess.TimeoutExpired as exc:
            self.detach()
            raise PolicyError("the container egress probe timed out") from exc
        except BaseException:
            self.detach()
            raise

    def ensure_running(self) -> None:
        if (
            self._process is None
            or self._process.poll() is not None
            or self._relay is None
            or self._relay.closed
        ):
            raise OSError("the container egress relay stopped")

    def detach(self) -> None:
        process, self._process = self._process, None
        relay, self._relay = self._relay, None
        thread, self._thread = self._thread, None
        if relay is not None:
            relay.close()
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
            if thread is not None:
                thread.join(timeout=2)
            for stream in (process.stdin, process.stdout):
                if stream is not None:
                    stream.close()

    def close(self) -> None:
        try:
            self.detach()
        finally:
            self._resources.close()
