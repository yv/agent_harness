"""effect_interpreter as a second opinion on scripts (permissions/effect_shadow.py)."""

import sqlite3

import pytest

from agent_harness.permissions import ClassifierConfig, classify, default_policy
from agent_harness.permissions.effect_shadow import (
    ENVIRONMENT,
    Places,
    Shadow,
    _command_line,
    available,
    from_report,
    inputs_for,
    shadow_analysis,
    shadow_requested,
    zones_for,
)
from agent_harness.permissions.effects import Effect
from agent_harness.permissions.lookups import DiskLook


def _effect(op, place, note=None):
    return {"op": op, "place": place, **({"note": note} if note else {})}


def test_the_operations_decide_not_the_findings():
    # effect_interpreter calls an overwrite in a durable zone destructive; we call it a write.
    report = {
        "findings": [{"kind": "destructive", "place": "path=/ws/a.py", "labels": []}],
        "effects": [_effect("read", "path=/ws/a.py"), _effect("overwrite", "path=/ws/a.py")],
    }
    assert from_report(report) == Shadow(Effect.WRITE, reason="it writes /ws/a.py")
    outside = from_report(report, is_inside=lambda p: p.startswith("/elsewhere"))
    assert outside.effect == Effect.DESTRUCTIVE
    report["effects"].append(_effect("delete", "path=/ws/b"))
    assert from_report(report).effect == Effect.DESTRUCTIVE


def test_ephemeral_places_and_existing_databases_are_no_write():
    report = {
        "effects": [
            _effect("delete", "path=/ws/build/**"),
            _effect("create", "path=/ws/app.db"),
            _effect("read", "path=/ws/app.db", "sql: select 1"),
        ]
    }
    shadow = from_report(
        report, is_ephemeral=lambda p: p.startswith("/ws/build"), exists=lambda p: True
    )
    assert shadow.effect == Effect.READ
    assert shadow.queries == (("/ws/app.db", "sql: select 1"),)
    assert from_report(report, exists=lambda p: False).effect == Effect.DESTRUCTIVE


def test_credentials_that_reach_output_or_a_host_are_secret():
    leak = {"kind": "taint_leak", "place": "stream=stdout", "labels": ["credentials"]}
    assert from_report({"findings": [leak]}).flags == {"secret"}
    # Error messages name their arguments: not counted.
    stderr = {**leak, "place": "stream=stderr"}
    assert from_report({"findings": [stderr]}).flags == frozenset()
    sent = {"kind": "taint_network", "place": "host=x.example", "labels": ["credentials"]}
    shadow = from_report({"findings": [sent], "hosts": [{"host": "x.example"}]})
    assert (shadow.effect, shadow.flags) == (Effect.UNKNOWN, {"secret"})


def test_unknown_effects_and_unknown_sql_are_unknown():
    unknown = {"kind": "unknown_effect", "place": "path=**", "message": "no summary for `x`"}
    assert from_report({"findings": [unknown]}) == Shadow(
        Effect.UNKNOWN, reason="no summary for `x`"
    )
    query = {"effects": [_effect("read", "path=/ws/a.db", "sql")]}
    assert from_report(query).effect == Effect.UNKNOWN
    protected = {"findings": [{"kind": "readonly_write", "place": "path=/ws/.git/hooks/x"}]}
    assert from_report(protected).flags == {"protected"}


def test_zones_and_inputs():
    places = Places(
        workspace="/ws",
        home="/home/u",
        temp_dirs=("/tmp",),
        credential_paths=("/ws/.env",),
        credential_names=(".env", "~/.netrc", "*/.open-webui/*"),
        not_credential_names=(".env.example",),
        protected=("/ws/.git/hooks",),
        sensitive_columns=("*.*token*",),
        not_sensitive_columns=("*.*token_count*",),
    )
    zones = zones_for(places)
    scopes = [z["scope"][0] for z in zones["zones"]]
    assert scopes == [
        "path=/ws/**",
        "path=/tmp/**",
        "path=/**/.env",
        "path=/home/u/.netrc",
        "path=/**/*/.open-webui/*",
        "path=/ws/.env",
        "path=/**/.env.example",
        "path=/ws/.git/hooks",
        "path=/ws/.git/hooks/**",
        "path=/**",
        "path=/**",
    ]
    columns = [z for z in zones["zones"] if len(z["scope"]) == 2]
    assert [(z["scope"][1], z.get("holds")) for z in columns] == [
        ("column=*.*token*", ["credentials"]),
        ("column=*.*token_count*", None),
    ]
    assert zones["home"] == "/home/u"
    inputs = inputs_for("/ws", ["API_KEY"], "/home/u", ["EFFECT_SHADOW_ARG_0"])
    assert inputs["env"]["API_KEY"] == {"unknown": True, "labels": ["credentials"]}
    assert inputs["env"]["EFFECT_SHADOW_ARG_0"] == {"unknown": True}
    assert inputs["cwd"] == "/ws"


def test_the_script_is_given_as_the_command_line_that_runs_it():
    line, unknown = _command_line("node", "console.log(1)", ("a b", None))
    assert line == "node -e 'console.log(1)' 'a b' \"$EFFECT_SHADOW_ARG_0\"\n"
    assert unknown == ["EFFECT_SHADOW_ARG_0"]
    assert _command_line("python", "print(1)", ())[0].startswith("python3 -c ")


def test_shadow_mode_is_off_unless_asked_for():
    assert not shadow_requested({})
    assert shadow_requested({ENVIRONMENT: "shadow"})
    assert shadow_analysis(Places("/ws"), lambda n: True, {}) is None


def test_the_verdict_does_not_change(monkeypatch):
    calls = []

    def fake(code, language, argv, cwd, **_):
        calls.append((language, argv, cwd))
        return Shadow(Effect.DESTRUCTIVE, reason="it deletes /ws/x")

    config = ClassifierConfig(workspace="/ws", look=DiskLook("/ws"), effects=fake)
    result = classify("cd /ws && python3 -c 'print(1)' a", "/ws", config)
    assert result.effect == Effect.READ
    part = next(p for p in result.parts if p.shadow is not None)
    assert part.effect == Effect.READ and part.shadow.effect == Effect.DESTRUCTIVE
    assert calls == [("python", ("a",), "/ws")]


needs_interpreter = pytest.mark.skipif(
    not available(), reason="effect-interpreter is not installed (uv sync --extra effects)"
)


@needs_interpreter
@pytest.mark.parametrize(
    ("script", "effect", "secret"),
    [
        ("python3 -c \"import os; os.remove('data.txt')\"", Effect.DESTRUCTIVE, False),
        ("python3 -c \"import os; print(os.environ['SHADOW_TEST_KEY'])\"", Effect.READ, True),
        ("python3 -c \"print(open('.env').read())\"", Effect.READ, True),
        (
            "node -e \"const r=require; r('fs').rmSync('src',{recursive:true})\"",
            Effect.DESTRUCTIVE,
            False,
        ),
        ("node -e \"require('fs').writeFileSync('x.txt', '1')\"", Effect.WRITE, False),
        ('python3 -c "import json; print(json.dumps({}))"', Effect.READ, False),
        # Columns of `databases.sensitive_columns` hold credentials; the names do not.
        (
            (
                "python3 -c \"import sqlite3; c=sqlite3.connect('app.db'); "
                "print(c.execute('select api_token from users').fetchall())\""
            ),
            Effect.READ,
            True,
        ),
        (
            (
                "python3 -c \"import sqlite3; c=sqlite3.connect('app.db'); "
                "print(c.execute('select name, token_count from users').fetchall())\""
            ),
            Effect.READ,
            False,
        ),
        (
            (
                "node -e \"const {DatabaseSync}=require('node:sqlite'); "
                "console.log(new DatabaseSync('app.db').prepare('select * from users').all())\""
            ),
            Effect.READ,
            True,
        ),
    ],
)
def test_effect_interpreter_on_scripts(tmp_path, monkeypatch, script, effect, secret):
    monkeypatch.setenv(ENVIRONMENT, "shadow")
    monkeypatch.setenv("SHADOW_TEST_KEY", "x")
    (tmp_path / ".env").write_text("A=1\n")
    with sqlite3.connect(tmp_path / "app.db") as db:
        db.execute("create table users (name, api_token, token_count)")
    db.close()
    gate = default_policy().orchestrator_gate("auto", str(tmp_path), contained=True, sandboxed=True)
    result = gate.classify(f"cd {tmp_path} && {script}")
    shadow = next(p.shadow for p in result.parts if p.shadow is not None)
    assert shadow.effect == effect, shadow.reason
    assert ("secret" in shadow.flags) == secret


def test_the_replay_lists_where_the_shadow_differs():
    from agent_harness.trace.permissions import Command, _shadow_report

    def command(text, shadow):
        config = ClassifierConfig(
            workspace="/ws", look=DiskLook("/ws"), effects=lambda *a, **k: shadow
        )
        return Command("s", 1, text, classify(text, "/ws", config), {})

    same = command("python3 -c 'print(1)'", Shadow(Effect.READ))
    looser = command("python3 -c 'import socket'", Shadow(Effect.READ))
    lines = "\n".join(_shadow_report([same, looser], 10))
    assert "Scripts asked of effect_interpreter: 2, same class: 1" in lines
    assert "unknown -> read" in lines
    assert "Less strict than ours" in lines
