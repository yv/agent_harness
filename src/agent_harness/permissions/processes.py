"""Whether a `pkill` in a container session leaves the harness's own processes there alone.

A container has its own processes, so `pkill` reaches nothing of this machine or of the companions.
But it also holds the shell that keeps it running and the relay to the egress broker. Without one of
them the container is made anew, and everything that the agent started in it is gone.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Protocol

# What keeps the container running (`runtime/container.py`).
KEEPALIVE = "while :; do sleep 3600; done"
# Name and command line, which `runtime/container.py` and `runtime/container_egress.py` determine.
_HARNESS = (
    ("docker-init", f"/sbin/docker-init -- /bin/sh -c {KEEPALIVE}"),
    ("podman-init", f"/run/podman-init -- /bin/sh -c {KEEPALIVE}"),
    ("catatonit", f"/run/podman-init -- /bin/sh -c {KEEPALIVE}"),
    ("sh", f"/bin/sh -c {KEEPALIVE}"),
    ("sleep", "sleep 3600"),
    ("python3", "python3 -I -u /mnt/harness-egress/relay.py"),
)
_SIGNAL = re.compile(r"-(?:\d{1,2}|(?:SIG)?[A-Z]+\d?)")


class Word(Protocol):
    """An argument (`classifier.Arg`)."""

    value: str | None
    glob: bool


def spares_harness(args: Sequence[Word]) -> bool:
    full = exact = ignore = False
    pattern = None
    for arg in args:
        value = arg.value
        if value is None or arg.glob:
            return False
        if value.startswith("-") and pattern is None:
            if value in ("--full", "--exact", "--ignore-case"):
                full, exact = full or value == "--full", exact or value == "--exact"
                ignore |= value == "--ignore-case"
            elif re.fullmatch(r"-[fxieno]+", value):
                full, exact, ignore = (
                    full or "f" in value,
                    exact or "x" in value,
                    ignore or "i" in value,
                )
            elif not _SIGNAL.fullmatch(value) and not re.fullmatch(r"--signal=\w+", value):
                return False  # `-v` turns the pattern around, `-u` and `-P` need none
        elif pattern is None and not value.startswith("-"):
            pattern = value
        else:
            return False
    # An empty one matches everything. Classes such as `[[:alpha:]]` mean something else to `re`.
    if not pattern or "[:" in pattern or "\\" in pattern:
        return False
    try:
        expression = re.compile(pattern, re.IGNORECASE if ignore else 0)
    except re.error:
        return False
    matches = expression.fullmatch if exact else expression.search
    return not any(matches(line if full else name) for name, line in _HARNESS)
