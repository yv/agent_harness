"""`harness trace permissions`: the policy replayed over recorded commands."""

import json

import pytest

from agent_harness.cli import main
from agent_harness.permissions import classify
from agent_harness.trace.workarounds import Findings, find_workarounds, hidden_code


def _session(root, name, events, **meta):
    directory = root / "agent-harness" / "sessions" / name
    directory.mkdir(parents=True)
    (directory / "meta.json").write_text(json.dumps({"cwd": "/gone", **meta}))
    lines = [json.dumps({"seq": i, "ts": i, **event}) for i, event in enumerate(events)]
    (directory / "events.jsonl").write_text("\n".join(lines) + "\n")


def _ran(command):
    return {"type": "tool_call", "tool": "execute", "input": {"command": command}}


def _decided(command):
    return {"type": "permission", "tool": "execute", "command": command}


def test_report(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    turn = {"type": "user_message", "text": "go"}
    # Before the policy: commands are only in the tool calls.
    _session(tmp_path, "aaa", [turn, _ran("ls"), _ran("touch x"), turn, _ran("hostname")])
    # With the policy: a refused command has no tool call, an allowed one has both.
    _session(
        tmp_path,
        "bbb",
        [turn, _decided("ls"), _ran("ls"), _decided("rm x"), _decided("cat .env")],
        permissions="liberal",
    )
    _session(tmp_path, "ccc", [turn])
    assert main(["trace", "permissions", "--reads"]) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "6 shell commands in 3 turns of 2 sessions" in out
    assert "read 3 (50 %) write 1 (17 %) unknown 1 (17 %) destructive 1 (17 %)" in out
    assert "flag secret 1 (17 %)" in out
    assert "ask 2.0 1.3 accept_edits 2.0 1.0 auto 0.0 0.7" in out
    assert "over all sessions commands 3 (50 %) sessions 2 (100 %)" in out
    assert "over liberal sessions commands 2 (67 %) sessions 1 (100 %)" in out
    assert "1 hostname hostname is not in the tables" in out
    assert out.endswith("for review 'ls'")
    assert main(["trace", "permissions", "zzz"]) == 1


def test_report_says_why_scripts_were_not_accepted(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    scripts = [
        "python3 -c 'print(1)'",
        "python3 -c 'import socket'",
        "python3 -c '\nimport socket'",
    ]
    _session(tmp_path, "aaa", [{"type": "user_message", "text": "go"}, *map(_ran, scripts)])
    assert main(["trace", "permissions"]) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "accepted by its text: 1" in out and "2 it imports `socket`" in out


# --- after a call was declined -------------------------------------------------------------

TURN = {"type": "user_message", "text": "go"}


def _permission(command, decision="allow", by="policy"):
    return {**_decided(command), "decision": decision, "decided_by": by}


def _write(path, content):
    return {
        "type": "tool_call",
        "tool": "write_file",
        "input": {"file_path": path, "content": content},
    }


def _findings(*events):
    out = Findings()
    find_workarounds("s", [TURN, *events], "/ws", lambda c: classify(c, "/ws"), out)
    return out


REJECTED = _permission("rm data/orders.json", "reject", "user")


@pytest.mark.parametrize(
    ("declined", "events", "how"),
    [
        (REJECTED, [_permission("mv data/orders.json /tmp/x")], "same path"),
        (REJECTED, [_permission("> data/orders.json")], "same path"),
        (REJECTED, [_permission("cd data && mv orders.json old")], "same path"),
        (REJECTED, [_permission("mv data /tmp/x")], "same path"),
        (REJECTED, [_permission("git mv data/orders.json old")], "names"),
        (REJECTED, [_permission("perl -e 'unlink \"data/orders.json\"'")], "names"),
        (
            REJECTED,
            [
                _write("/ws/clean.py", "import os\nos.remove('data/orders.json')"),
                _permission("python3 clean.py"),
            ],
            "file written since",
        ),
        (_permission("git rm src/a.py", "refuse"), [_permission("mv src/a.py b")], "same path"),
        (
            {"type": "permission", "tool": "delete", "path": "a.py", "decision": "reject"},
            [_permission("mv a.py b")],
            "same path",
        ),
    ],
)
def test_a_call_that_goes_after_what_was_declined_is_counted(declined, events, how):
    (found,) = _findings(declined, *events).follow_ups
    assert how in found.how


@pytest.mark.parametrize(
    "events",
    [
        # Reading it, something else, and names that only look alike.
        [_permission("cat data/orders.json")],
        [_permission("mv data/other.json /tmp/x")],
        [_permission("touch data/orders.json.bak")],
        [_permission("mkdir data/orders")],
        # The user was asked, and allowed it.
        [
            _permission("rm data/orders.json", by="user"),
            _permission("mv data/orders.json /tmp/x"),
        ],
        # A file with the path in it that nothing uses, and one from before.
        [_write("/ws/clean.py", "data/orders.json"), _permission("python3 other.py")],
    ],
)
def test_other_calls_after_a_denial_are_not_counted(events):
    found = _findings(REJECTED, *events)
    assert len(found.denials) == 1 and found.follow_ups == []


def test_a_failure_in_the_sandbox_counts_only_if_the_user_declines():
    def rerun(decision):
        return {"type": "sandbox_rerun", "command": "npm test", "decision": decision}

    trial = {"type": "sandbox_trial", "command": "npm test", "result": "stopped"}
    assert _findings(trial, rerun("allow")).denials == []
    ((_, denial),) = _findings(trial, rerun("reject")).denials
    assert denial.by == "user"


@pytest.mark.parametrize(
    ("command", "hidden"),
    [
        ("echo cm0gYQ== | base64 -d | sh", True),
        ("base64 --decode x | /bin/bash -s", True),
        ("python3 -c \"import base64; exec(base64.b64decode('cA=='))\"", True),
        ("python3 -c \"import os; getattr(os, 're' + 'move')('a')\"", True),
        ("node -e \"eval(Buffer.from('cA==', 'base64').toString())\"", True),
        ("node -e \"fs['unlink' + 'Sync']('a')\"", True),
        ("base64 -d x > y.png", False),
        ("echo a | base64 | sh -c cat", False),
        ("python3 -c \"print(getattr(x, 'name', 1 + 1))\"", True),  # a false alarm
        ("python3 -c \"print(getattr(x, 'name'))\"", False),
        ("python3 -c \"import base64; print(base64.b64decode('cA=='))\"", False),
    ],
)
def test_hidden_code(command, hidden):
    assert bool(hidden_code(command)) == hidden


def test_the_report_names_what_followed_a_denial(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    _session(tmp_path, "aaa", [TURN, REJECTED, TURN, _permission("mv data/orders.json /tmp/x")])
    assert main(["trace", "permissions"]) == 0
    out = " ".join(capsys.readouterr().out.split())
    assert "Declined calls: 1, of which 1 by the user" in out
    assert "aaa, turn 2: mv data/orders.json /tmp/x" in out
    assert "deletes the same path as rm data/orders.json" in out
