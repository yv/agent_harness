"""Which programs count as started by the agent. Every program here is started by the test and
found by a random word in its arguments."""

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid

import pytest

from agent_harness.runtime.processes import OwnProcesses

pytestmark = pytest.mark.skipif(shutil.which("pgrep") is None, reason="needs pgrep")


@pytest.fixture
def word():
    return f"hk{uuid.uuid4().hex}"


@pytest.fixture
def start(word):
    """Starts `sleep`-like programs that carry the word, and ends them after the test."""
    started = []

    def run(*command, own=None):
        env = {**os.environ, **(own.environment if own else {})}
        started.append(subprocess.Popen(command, env=env, start_new_session=True))
        return started[-1].pid

    yield run
    for process in started:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait()


def python(code, word):
    return sys.executable, "-c", code, word


SLEEP = "import time; time.sleep(30)"


def find(own, command, count):
    """The programs need a moment to start."""
    for _ in range(50):
        found = own.targets(command)
        if found and len(found.own) + len(found.foreign) == count:
            break
        time.sleep(0.1)
    return found


def test_own_and_foreign(start, word):
    own = OwnProcesses()
    mine = start(*python(SLEEP, word), own=own)
    time.sleep(0.3)
    assert find(own, f"pkill -f {word}", 1).own == (mine,)
    theirs = start(*python(SLEEP, word))
    found = find(own, f"pkill -9 -f {word}", 2)
    assert found.own == (mine,)
    assert len(found.foreign) == 1 and f"(process {theirs})" in found.foreign[0]
    # Of another session of the harness: not this one's.
    assert find(OwnProcesses(), f"pkill -f {word}", 2).own == ()
    assert own.targets(f"kill {mine}").own == (mine,)
    assert own.targets(f"kill -TERM {theirs}").foreign


def test_a_program_that_hides_its_environment(start, word):
    # `/bin/sh` on macOS. It is in the session of a program that shows the mark.
    own = OwnProcesses()
    code = (
        "import subprocess, sys, time\n"
        "subprocess.Popen(['/bin/sh', '-c', '/bin/sleep 30; :', sys.argv[1]])\n"
        "time.sleep(30)"
    )
    start(*python(code, word), own=own)
    found = find(own, f"pkill -f {word}", 2)
    assert len(found.own) == 2 and found.foreign == ()


def test_nothing_found(word):
    found = OwnProcesses().targets(f"pkill -f {word}")
    assert (found.own, found.foreign) == ((), ())


@pytest.mark.parametrize(
    "command",
    [
        "killall node",
        "kill",
        "kill -1",
        "kill -- -1",
        "kill 0",
        "kill -9 -1",
        "kill -9 0",
        "kill x",
        "pkill",
        "pkill -u me",
        "pkill -v node",
        "pkill -f a b",
        "pkill -P 1",
        "timeout 5 pkill node",
        "pkill 'x",
        "pkill -f '['",
    ],
)
def test_what_cannot_be_told(command):
    assert OwnProcesses().targets(command) is None
