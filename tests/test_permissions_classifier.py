import json
from pathlib import Path

import pytest

from agent_harness.permissions import ClassifierConfig, Effect, Tables, classify, default_tables

FIXTURES = Path(__file__).parent / "fixtures"
CONFIG = ClassifierConfig(workspace="/ws", home="/home/u")


def _corpus():
    return list(_corpus_lines())


def _corpus_lines():
    for number, line in enumerate((FIXTURES / "shell_corpus.tsv").read_text().splitlines(), 1):
        if not line.strip() or line.startswith("#"):
            continue
        effect, rule, command = line.split("\t", 2)
        yield pytest.param(effect, rule, command.replace("⏎", "\n"), id=f"{number}:{command}")


@pytest.mark.parametrize(("effect", "rule", "command"), _corpus())
def test_corpus(effect, rule, command):
    result = classify(command, "/ws", CONFIG)
    shown = [(p.text, p.effect.value, p.rule) for p in result.parts]
    assert result.effect == effect, shown
    if rule != "-":
        assert rule in result.deciding.rule, shown


def _trace():
    lines = (FIXTURES / "shell_trace_962d851e.jsonl").read_text().splitlines()
    return [json.loads(line) for line in lines]


def test_recorded_session_has_the_classes_of_the_proposal():
    config = ClassifierConfig(workspace="/home/me/app", home="/home/me")
    counts: dict[str, int] = {}
    for row in _trace():
        result = classify(row["command"], config.workspace, config)
        assert result.effect == row["effect"], (row["call"], result.deciding)
        assert row["rule"] in result.deciding.rule, (row["call"], result.deciding)
        counts[result.effect.value] = counts.get(result.effect.value, 0) + 1
    assert counts == {"read": 22, "write": 1, "unknown": 13}


def test_deciding_part_names_the_command_not_the_line():
    result = classify("cd /ws && ls -la && rm -rf build | head", "/ws", CONFIG)
    assert result.effect == Effect.DESTRUCTIVE
    assert result.deciding.text == "rm -rf build"
    assert [p.text for p in result.parts] == ["cd /ws", "ls -la", "rm -rf build", "head"]


def test_read_line_has_no_part_above_read():
    result = classify("grep -rn foo src | sort | head -3", "/ws", CONFIG)
    assert {p.effect for p in result.parts} == {Effect.READ}
    assert result.flags == frozenset()


def test_empty_line_is_read():
    assert classify("", "/ws", CONFIG).effect == Effect.READ
    assert classify("# only a comment", "/ws", CONFIG).parts == ()


@pytest.mark.parametrize(
    ("command", "confined"),
    [
        ("rm -rf build", True),
        ("rm -rf build/*", True),
        ("rm -rf /ws/build", True),
        ("rm -rf ../build", False),
        ("rm -rf /var/x", False),
        ('rm -rf "$DIR"', False),
        ("rm -rf .*", False),
        ("cd sub && rm -rf ../build", True),
        ("cd sub; rm -rf ../build", False),
        ("cd /tmp || true; rm x", False),
        ("ls | xargs rm", False),
        ("find build -name '*.o' -delete", True),
        ("find /tmp -delete", False),
        ("for d in build dist; do rm -rf $d; done", True),
        ("for d in build ../dist; do rm -rf $d; done", False),
        ("bash -c 'rm -rf build'", True),
    ],
)
def test_destructive_part_says_whether_its_targets_stay_in_the_workspace(command, confined):
    result = classify(command, "/ws", CONFIG)
    assert result.effect == Effect.DESTRUCTIVE
    destructive = [p for p in result.parts if p.effect == Effect.DESTRUCTIVE]
    assert all(p.confined for p in destructive) is confined


def test_parts_after_a_change_of_the_shell_are_unknown():
    result = classify("alias ll=ls; cat a; rm b", "/ws", CONFIG)
    assert [(p.text, p.effect.value) for p in result.parts] == [
        ("alias ll=ls", "unknown"),
        ("cat a", "unknown"),
        ("rm b", "destructive"),
    ]
    assert "after `alias`" in result.parts[1].rule
    result = classify('export PATH="/x:$PATH"; (ls); ls', "/ws", CONFIG)
    assert [p.effect.value for p in result.parts] == ["unknown", "unknown"]


def test_cd_in_a_loop_makes_later_targets_unresolved():
    result = classify("while true; do touch x; cd ..; done", "/ws", CONFIG)
    assert result.effect == Effect.UNKNOWN


def test_cd_in_a_pipeline_keeps_both_directories():
    # `ls | cd /tmp` runs cd in a subshell: `touch x` still runs in the workspace, but the
    # grammar does not say so, so both directories count.
    result = classify("ls | cd /etc && touch x", "/ws", CONFIG)
    assert result.effect == Effect.DESTRUCTIVE


def test_workspace_below_the_directory():
    config = ClassifierConfig(workspace="/ws", home="/home/u")
    assert classify("touch x", "/ws/sub", config).effect == Effect.WRITE
    assert classify("touch ../x", "/ws/sub", config).effect == Effect.WRITE
    assert classify("touch ../../x", "/ws/sub", config).effect == Effect.DESTRUCTIVE
    assert classify("touch /wsx/a", "/ws", config).effect == Effect.DESTRUCTIVE


@pytest.mark.parametrize(
    ("command", "effect", "confined"),
    [
        ("echo x > /tmp/x", "write", False),
        ("touch /tmp/x", "write", False),
        ("touch a /tmp/x", "write", False),
        ("touch a", "write", True),
        ("rm /tmp/x", "write", False),
        ("rm a /tmp/x", "destructive", False),
        ("touch /tmp/x /etc/y", "destructive", False),
    ],
)
def test_temporary_files_are_a_write_but_not_inside_the_workspace(command, effect, confined):
    result = classify(command, "/ws", CONFIG)
    assert result.effect == effect
    assert result.deciding.confined is confined


def test_without_home_a_tilde_is_not_literal():
    assert classify("touch ~/x", "/ws").effect == Effect.UNKNOWN


def test_tables_reject_bad_entries():
    with pytest.raises(ValueError):
        Tables.from_dict({"commands": {"x": {"effect": "safe"}}})
    with pytest.raises(ValueError):
        Tables.from_dict({"commands": {"x": {"efect": "read"}}})
    with pytest.raises(ValueError):
        Tables.from_dict(
            {"commands": {"x": {"effect": "read"}}, "runners": {"x": {"runner": True}}}
        )


def test_every_read_entry_has_a_corpus_line():
    """A `read` entry is a silent allow, so none is added without a tested example."""
    commands = [
        line.split("\t", 2)[2]
        for line in (FIXTURES / "shell_corpus.tsv").read_text().splitlines()
        if line.startswith("read\t")
    ]
    words = {word for command in commands for word in command.replace("/bin/", "").split()}
    missing = [
        name
        for name, entry in default_tables().commands.items()
        if entry.get("effect") == "read" and "subcommands" not in entry and name not in words
    ]
    assert missing == []
