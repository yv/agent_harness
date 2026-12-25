"""The `PATH` that the user has in a terminal.

A client started from the Dock or a menu has the system's short `PATH`, without what the
user's shell adds: the Node version that fnm, nvm or Volta selects, pyenv, Cargo. So the
login shell is asked, as editors do. That covers every version manager, and the version
is the one the user gets when they open a terminal in the directory.
"""

from __future__ import annotations

import os
import pwd
import signal
import subprocess
from pathlib import Path

_MARK = "@agent-harness-path@"
# Shells whose options are `-i -l -c`.
_SHELLS = ("bash", "fish", "zsh")
SECONDS = 5


def _login_shell() -> str:
    try:
        return os.environ.get("SHELL") or pwd.getpwuid(os.getuid()).pw_shell
    except KeyError:
        return ""


def terminal_path(cwd: str | Path, env: dict[str, str]) -> str | None:
    """`PATH` of an interactive login shell in `cwd`, followed by the directories that only
    `env` has. None if the shell does not say within a few seconds."""
    shell = _login_shell()
    if os.path.basename(shell) not in _SHELLS or not os.access(shell, os.X_OK):
        return None
    command = f"echo {_MARK}; /usr/bin/printenv PATH; echo {_MARK}"
    try:
        # A session of its own: the start files must not read from or stop the client's
        # terminal, and what they start can be ended with the shell.
        process = subprocess.Popen(
            [shell, "-i", "-l", "-c", command],
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            errors="replace",
            start_new_session=True,
        )
    except OSError:
        return None
    try:
        output, _ = process.communicate(timeout=SECONDS)
    except subprocess.TimeoutExpired:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        return None
    pieces = output.split(_MARK)
    if len(pieces) != 3 or not pieces[1].strip():
        return None
    entries = [*pieces[1].strip().split(os.pathsep), *env.get("PATH", "").split(os.pathsep)]
    # Only absolute ones: a relative entry would name programs of the workspace. fnm makes a
    # link per shell, so the directory behind it is the one that stays.
    found = [os.path.realpath(e) if "fnm_multishells" in e else e for e in entries if e[:1] == "/"]
    return os.pathsep.join(dict.fromkeys(found))
