"""What the shell runs has to be seen, however it is quoted. The shell itself says what it runs."""

import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_harness.permissions import ClassifierConfig, Effect, classify

CONFIG = ClassifierConfig(workspace="/ws", home="/home/u")

# RUN stands for a command.
SUBSTITUTIONS = [
    "$(RUN)", "`RUN`", "$\\\n(RUN)", "<(RUN)", "\\$(RUN)", "\\\\$(RUN)", "\\`RUN\\`",
    "${x:-$(RUN)}", "${x:-`RUN`}", "${x:-$\\\n(RUN)}", "${x:-\\$(RUN)}", "'$(RUN)'",
    "\\'$(RUN)\\'", "\\\\'$(RUN)\\\\'", '\\"$(RUN)\\"', "\"'$(RUN)'\"", "$'\\'$(RUN)'",
    "${x:-'$(RUN)'}", "$((1+$(RUN)))", "a#'$(RUN)'",
]  # fmt: skip
PLACES = [
    "echo X", 'echo "X"', "echo `echo X`", 'echo "`echo X`"', 'echo `echo "X"`',
    'echo "`echo \\"X\\"`"', "echo $(echo X)", "cat <<< X", "x=X; echo a", "for i in X; do echo a; done",
    "bash -c 'echo X'", "echo a # X", "echo a\\\n# X", "cat <<EOF\nX\nEOF", "cat <<-EOF\n\tX\n\tEOF",
    'cat <<"EOF"\nX\nEOF', "cat <<\\EOF\nX\nEOF", "cat <<EOF\n`echo X`\nEOF",
    "cat <<EOF\nEOF\r\ncat <<'EOF'\nX\nEOF", "cat <<EOF\nEOF \ncat <<'EOF'\nX\nEOF",
    "cat <<EOF\n EOF\ncat <<'EOF'\nX\nEOF", "cat <<-EOF\n  EOF\ncat <<'EOF'\nX\nEOF",
    "cat <<EOF\nEOF;\ncat <<'EOF'\nX\nEOF", "cat <<EOF\nEO\\\nF\ncat <<'EOF'\nX\nEOF",
    "cat <<A <<B\nX\nA\nb\nB", "cat <<A <<'B'\na\nA\nX\nB",
]  # fmt: skip


def _runs(line, directory):
    directory.mkdir()
    subprocess.run(
        [shutil.which("bash"), "-c", line.replace("RUN", "touch mark")],
        cwd=directory,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        timeout=20,
        check=False,
        env={"PATH": os.environ["PATH"]},
    )
    return (directory / "mark").exists()


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_what_the_shell_runs_is_never_a_read(tmp_path):
    lines = [place.replace("X", s) for place in PLACES for s in SUBSTITUTIONS]
    with ThreadPoolExecutor(4) as pool:
        runs = list(pool.map(_runs, lines, [tmp_path / str(i) for i in range(len(lines))]))
    assert sum(runs) > 200
    ran = [line for line, run in zip(lines, runs, strict=True) if run]
    missed = [
        line
        for line in ran
        if classify(line.replace("RUN", "rm -rf /x"), "/ws", CONFIG).effect.rank
        < Effect.UNKNOWN.rank
    ]
    assert missed == []


@pytest.mark.parametrize(
    ("line", "effect"),
    [
        ("echo \"$(cat <<'EOF'\nfix `x` and $(y)\nEOF\n)\"", Effect.READ),
        ("cat <<-'EOF'\n\t`x` and $(y)\n\tEOF", Effect.READ),
        ('echo ${x:-$(date)} `date` "`date`"', Effect.READ),
        ("git commit -m 'uses `x` and $(y)'", Effect.WRITE),
        ("mkdir a \\\n  b", Effect.WRITE),
    ],
)
def test_ordinary_lines_keep_their_class(line, effect):
    assert classify(line, "/ws", CONFIG).effect == effect
