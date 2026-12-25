"""Which running programs the agent started, for `kill` and `pkill`.

Every shell command gets a variable with a random value, and what it starts inherits it, also
in the background and in a session of its own. macOS does not show the environment of its own
programs (`/bin/sleep`); for these, being in one process session with a marked program counts,
since every command runs in a new session.
"""

from __future__ import annotations

import ctypes
import os
import re
import shlex
import subprocess
import sys
import uuid

from agent_harness.permissions import Targets

MARK = "AGENT_HARNESS_COMMAND"
_SIGNAL = re.compile(r"-(?:\d+|(?:SIG)?(?:TERM|KILL|INT|HUP|QUIT))")


def _environment(pid: int) -> bytes:
    """What the system shows of the environment, with the arguments on macOS."""
    if sys.platform != "darwin":
        try:
            with open(f"/proc/{pid}/environ", "rb") as file:
                return file.read()
        except OSError:
            return b""
    size = ctypes.c_size_t(1 << 20)
    buffer = ctypes.create_string_buffer(size.value)
    name = (ctypes.c_int * 3)(1, 49, pid)  # CTL_KERN, KERN_PROCARGS2
    failed = ctypes.CDLL(None).sysctl(name, 3, buffer, ctypes.byref(size), None, 0)
    return b"" if failed else buffer.raw[: size.value]


def _session(pid: int) -> int | None:
    try:
        return os.getsid(pid)
    except OSError:
        return None


def _output(*command: str) -> str | None:
    """Standard output; None if the program is missing or reports an error, not "no match"."""
    try:
        done = subprocess.run(
            command,
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            errors="replace",
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode in (0, 1) else None


def _pids(text: str) -> list[int]:
    return [int(word) for word in text.split() if word.isdigit()]


class OwnProcesses:
    """The programs started by the shell commands that got `environment`."""

    def __init__(self) -> None:
        self._value = uuid.uuid4().hex

    @property
    def environment(self) -> dict[str, str]:
        return {MARK: self._value}

    def _marked(self, pid: int) -> bool:
        return f"{MARK}={self._value}".encode() in _environment(pid)

    def _split(self, pids: list[int]) -> tuple[list[int], list[int]]:
        own = [pid for pid in pids if self._marked(pid)]
        rest = [pid for pid in pids if pid not in own]
        if rest:
            everything = _pids(_output("ps", "-A", "-o", "pid=") or "")
            sessions = {_session(pid) for pid in everything if self._marked(pid)}
            sessions -= {None, 0, os.getsid(0)}
            own += [pid for pid in rest if _session(pid) in sessions]
        return own, [pid for pid in pids if pid not in own]

    def targets(self, command: str) -> Targets | None:
        """What `kill PID` or `pkill PATTERN` would stop now. None for any other form."""
        try:
            name, *words = shlex.split(command)
        except ValueError:
            return None
        name = os.path.basename(name)
        if words and _SIGNAL.fullmatch(words[0]):
            words.pop(0)
        if name == "kill":
            if not words or not all(re.fullmatch(r"[1-9]\d*", word) for word in words):
                return None
            # One that is gone cannot be stopped.
            pids = [pid for pid in map(int, words) if _session(pid) is not None]
        elif name == "pkill":
            options = [word for word in words if word.startswith("-")]
            patterns = [word for word in words if not word.startswith("-")]
            if len(patterns) != 1 or not all(re.fullmatch(r"-[fix]+", o) for o in options):
                return None
            found = _output("pgrep", *options, patterns[0])
            if found is None:
                return None
            pids = _pids(found)
        else:
            return None
        own, foreign = self._split(pids)
        return Targets(tuple(own), tuple(self._describe(pid) for pid in foreign))

    @staticmethod
    def _describe(pid: int) -> str:
        text = " ".join((_output("ps", "-o", "command=", "-p", str(pid)) or "").split())
        return f"`{text[:80] or '?'}` (process {pid})"
