"""`harness trace permissions`: the policy replayed over recorded commands."""

import json

from agent_harness.cli import main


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
