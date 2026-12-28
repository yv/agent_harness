"""Watch what the macOS sandbox denies while a command is tried read-only.

An error that the sandbox returns can be hidden (`2>/dev/null | wc -l`) or tried again for
minutes. The kernel logs every denial, with a message that the profile sets. `DenialLog`
follows that log, so a trial is stopped at the first denial, and one without any had the
same result as a run without the sandbox. Design: proposals/shell_permissions_concept.md,
phase 8.
"""

from __future__ import annotations

import json
import re
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Self

LOG = "/usr/bin/log"
_SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_DENIAL = re.compile(r"Sandbox: (?P<program>.+?)\(\d+\) deny\(\d+\) (?P<what>[^\n]+)")


# A program with special rights (`ps`, `crontab`, `sudo`) cannot start in a sandbox. The
# profile names those of the system, so that their denials carry the tag. For any other the log
# has no tag, and one that another application causes counts as well: the cost is a question.
_SPECIAL = "forbidden-exec-sugid"


@dataclass
class Trial:
    """The outcome of one read-only attempt, filled in by the shell backend."""

    # Caches and build output can be written, and /tmp (`runtime.checks`).
    check: bool = False

    # What was denied, for the user: "`touch` tried to write /x".
    denied: list[str] = field(default_factory=list)
    # The command ended by itself, and the log shows that nothing was denied.
    clean: bool = False
    # Why there is no result, if it is not a denial.
    problem: str = ""

    @property
    def reason(self) -> str:
        return self.denied[0] if self.denied else self.problem or "it did not finish"


# Internal macOS system services / sysctl probes that should never be blamed on user commands.
_INTERNAL_DENIAL_TARGETS = (
    "com.apple.CoreServices.coreservicesd",
    "com.apple.coreservices.launchservicesd",
    "com.apple.DiskArbitration.diskarbitrationd",
)


def describe_denial(message: str) -> str:
    match = _DENIAL.search(message)
    if match is None:
        return "it tried something that only a normal run may do"
    operation, _, target = match["what"].partition(" ")
    if operation.startswith("file-write"):
        action = f"write {target}"
    elif operation.startswith("file-read"):
        action = f"read {target}"
    elif operation.startswith("network"):
        action = "use the network"
    elif operation == "mach-lookup":
        if target in _INTERNAL_DENIAL_TARGETS:
            return (
                f"`{match['program']}` could not locate a required runtime or tool inside the "
                "allowed sandbox roots"
            )
        action = f"use the system service {target}"
    elif operation == "sysctl-write":
        return f"`{match['program']}` failed while probing host system settings inside the sandbox"
    elif operation == _SPECIAL or operation.startswith("process-exec"):
        action = "start a program that has special rights"
    else:
        action = match["what"]
    return f"`{match['program']}` tried to {action}"


class DenialLog:
    """The denials of sandbox profiles whose message is `tag`, as they happen."""

    def __init__(self, directory: str, seconds: float = 0) -> None:
        self._minutes = max(5, int(seconds / 60) + 2)
        self.tag = f"harness-{uuid.uuid4().hex}"
        # A directory the user can write, so that it is the sandbox that denies the probe.
        self._directory = directory
        self._changed = threading.Condition()
        self._denied: list[str] = []
        self._probes: set[str] = set()
        self._process: subprocess.Popen[str] | None = None

    def __enter__(self) -> Self:
        logged = (
            f'sender == "Sandbox" AND (eventMessage CONTAINS "{self.tag}" '
            f'OR eventMessage CONTAINS "{_SPECIAL}")'
        )
        self._process = subprocess.Popen(
            # The time limit is for a harness that is killed and cannot stop this.
            [
                LOG,
                "stream",
                "--style",
                "ndjson",
                "--timeout",
                f"{self._minutes}m",
                "--predicate",
                logged,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
        )
        threading.Thread(target=self._read, args=(self._process,), daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        if self._process is not None:
            self._process.kill()
            self._process.wait()

    def _read(self, process: subprocess.Popen[str]) -> None:
        assert process.stdout is not None
        with process.stdout:
            for line in process.stdout:
                try:
                    message = json.loads(line).get("eventMessage", "")
                except (ValueError, AttributeError):
                    continue  # the line that names the filter
                probe = re.search(rf"{self.tag}-probe-(\w+)", message)
                with self._changed:
                    if probe:
                        self._probes.add(probe[1])
                    elif self.tag in message or _SPECIAL in message:
                        self._denied.append(message)
                    self._changed.notify_all()

    @property
    def denied(self) -> list[str]:
        with self._changed:
            return list(self._denied)

    def reaches(self, seconds: float) -> bool:
        """Whether the log is followed up to now: cause a denial and wait until it shows."""
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            name = uuid.uuid4().hex
            profile = (
                "(version 1)(allow default)"
                f'(deny file-write* (with message "{self.tag}-probe-{name}"))'
            )
            subprocess.run(
                [_SANDBOX_EXEC, "-p", profile, "/usr/bin/touch", f"{self._directory}/{name}"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=10,
                check=False,
            )
            with self._changed:
                # A probe from before the stream started never shows: try another.
                if self._changed.wait_for(lambda n=name: n in self._probes, timeout=0.25):
                    return True
        return False


class StopSignal:
    """Stands in for the cancellation event of the shell: set by the caller, or by a denial."""

    def __init__(self, outer: threading.Event | None, log: DenialLog) -> None:
        self._outer = outer
        self._log = log

    @property
    def cancelled(self) -> bool:
        return self._outer is not None and self._outer.is_set()

    def is_set(self) -> bool:
        return self.cancelled or bool(self._log.denied)
