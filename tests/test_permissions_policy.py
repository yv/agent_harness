"""The permission policy: decisions per mode, subagent profiles, the user's file."""

import dataclasses

import pytest

from agent_harness.headless import headless_permissions
from agent_harness.permissions import (
    Decision,
    PolicyError,
    default_policy,
    load_policy,
    user_policy_file,
)
from agent_harness.permissions.policy import POLICY_PATH, TABLES_PATH

COMMANDS = {
    "read": "grep -rn foo src | head",
    "write": "mkdir -p build && touch build/x",
    "unknown": "python -c 'print(1)'",
    "destructive": "rm -rf build",
}
# The table of the proposal, section "Policy".
EXPECTED = {
    "ask": ("allow", "ask", "ask", "ask"),
    "accept_edits": ("allow", "allow", "ask", "ask"),
    "auto": ("allow", "allow", "allow", "ask"),
    "strict": ("allow", "allow", "refuse", "refuse"),
    "liberal": ("allow", "allow", "allow", "allow"),
}


@pytest.mark.parametrize("setting", EXPECTED)
def test_orchestrator_table(setting):
    gate = default_policy().orchestrator_gate(setting, "/ws")
    decisions = tuple(gate.check(command).decision.value for command in COMMANDS.values())
    assert decisions == EXPECTED[setting]


def test_verdict_names_the_deciding_part():
    verdict = (
        default_policy().orchestrator_gate("auto", "/ws").check("cd /ws && ls && rm -rf build")
    )
    assert verdict.decision == Decision.ASK
    assert verdict.part.text == "rm -rf build"
    assert verdict.request_text() == "`rm -rf build` is destructive"
    event = verdict.event()
    assert event["effect"] == "destructive" and event["deciding"] == "rm -rf build"
    assert [p["effect"] for p in event["parts"]] == ["read", "read", "destructive"]


def test_question_names_the_worst_part_not_the_first():
    gate = default_policy().orchestrator_gate("accept_edits", "/ws")
    verdict = gate.check('export PATH="/x:$PATH" && hostname && rm old.txt && pkill node')
    assert verdict.decision == Decision.ASK
    assert verdict.request_text() == "`rm old.txt` is destructive"
    # Without a worse part, the first one that needs the question.
    assert gate.check("hostname && pkill node").part.text == "hostname"
    subagent = dataclasses.replace(default_policy(), subagents={"helper": "read"})
    verdict = subagent.subagent_gate("helper", "/ws").check("touch a && rm b")
    assert verdict.part.text == "rm b"


def test_temporary_files_do_not_need_a_question_where_writes_do_not():
    policy = default_policy()
    for setting, decision in {
        "ask": "ask",
        "accept_edits": "allow",
        "auto": "allow",
        "strict": "allow",
    }.items():
        gate = policy.orchestrator_gate(setting, "/ws")
        assert gate.check("cat > /tmp/verify.ts <<'EOF'\nx\nEOF").decision == decision
        assert gate.check("rm /tmp/verify.ts").decision == decision
        assert gate.check("rm notes.md /tmp/verify.ts").decision != "allow"


def test_refusal_says_what_would_be_accepted():
    gate = default_policy().orchestrator_gate("strict", "/ws")
    text = gate.check("python -c 'print(1)'").refusal_text()
    assert text.startswith("Not run: `python -c 'print(1)'` cannot be classified")
    assert "refused in a `strict` run" in text
    assert "Put the code in a file in the workspace" in text
    assert "Only paths inside the workspace" in gate.check("touch /etc/x").refusal_text()
    assert "command the policy knows" in gate.check("pkill node").refusal_text()


def test_liberal_marks_what_strict_would_refuse():
    gate = default_policy().orchestrator_gate("liberal", "/ws")
    unknown = gate.check("pkill node")
    assert (unknown.decision, unknown.marker) == (Decision.ALLOW, "unclassified")
    assert unknown.event()["deciding"] == "pkill node"
    assert gate.check("rm -rf build").marker == "destructive"
    assert gate.check("ls").marker is None


@pytest.mark.parametrize(
    ("profile", "command", "allowed"),
    [
        ("none", "ls", False),
        ("read", "ls", True),
        ("read", "grep -rn foo src | head", True),
        ("read", "touch x", False),
        ("read", "pytest -q", False),
        ("read", "python -c 1", False),
        ("scratch", "ls", True),
        ("scratch", "touch x && pytest -q", True),
        ("scratch", "rm -rf build", True),
        ("scratch", "rm -rf ../build", False),
        ("scratch", 'rm -rf "$DIR"', False),
        ("scratch", "touch /tmp/x", False),
        ("scratch", "touch /etc/x", False),
        ("scratch", "rm /tmp/x", False),
        ("scratch", "echo x > ../x", False),
        ("scratch", "python -c 1", False),
        ("scratch", "git push", False),
        ("scratch", "git push --force", False),
        ("scratch", "git reset --hard", False),
        ("scratch", "git commit -m x", True),
    ],
)
def test_subagent_profiles_allow_or_refuse(profile, command, allowed):
    policy = dataclasses.replace(default_policy(), subagents={"helper": profile})
    gate = policy.subagent_gate("helper", "/ws", scratch_workspace=True)
    verdict = gate.check(command)
    assert verdict.decision == (Decision.ALLOW if allowed else Decision.REFUSE)
    if not allowed:
        assert f"shell profile `{profile}`" in verdict.refusal_text()


def test_subagent_profile_defaults():
    policy = dataclasses.replace(default_policy(), subagents={"helper": "scratch"})
    assert default_policy().profile("explorer") == "none"
    assert policy.profile("unlisted") == "none"
    # `scratch` needs a scratch copy; in the user's workspace it is `read`.
    assert policy.profile("helper") == "read"
    assert policy.profile("helper", scratch_workspace=True) == "scratch"
    assert not policy.subagent_gate("helper", "/ws").can_ask


def test_scratch_runs_unknown_commands_only_under_liberal():
    policy = dataclasses.replace(default_policy(), subagents={"helper": "scratch"})
    strict = policy.subagent_gate("helper", "/ws", scratch_workspace=True)
    liberal = policy.subagent_gate("helper", "/ws", scratch_workspace=True, liberal=True)
    assert strict.check("pkill node").decision == Decision.REFUSE
    verdict = liberal.check("pkill node")
    assert (verdict.decision, verdict.marker) == (Decision.ALLOW, "unclassified")
    # Liberal does not widen what a scratch profile may delete.
    assert liberal.check("rm -rf /tmp/x").decision == Decision.REFUSE


def test_policy_files_are_protected_in_every_mode(tmp_path):
    guarded = tmp_path / "policy.yaml"
    guarded.write_text("x: 1\n")
    policy = dataclasses.replace(default_policy(), protected=(str(guarded.resolve()),))
    workspace = str(tmp_path.resolve())
    expected = {"ask": "ask", "accept_edits": "ask", "auto": "ask", "strict": "refuse"}
    for setting, decision in {**expected, "liberal": "refuse"}.items():
        gate = policy.orchestrator_gate(setting, workspace)
        for command in (
            "echo x >> policy.yaml",
            "sed -i 's/1/2/' policy.yaml",
            "rm policy.yaml",
            "mv other.yaml policy.yaml",
            f"rm -rf {workspace}",
            "bash -c 'echo x > policy.yaml'",
            "rm *.yaml",
        ):
            assert gate.check(command).decision.value == decision, (setting, command)
        assert gate.check("cat policy.yaml").decision == Decision.ALLOW
        assert gate.check_file("policy.yaml").decision.value == decision
        assert gate.check_file(str(guarded)).decision.value == decision
        assert gate.check_file("other.yaml") is None
    subagent = dataclasses.replace(policy, subagents={"helper": "scratch"}).subagent_gate(
        "helper", workspace, scratch_workspace=True
    )
    assert subagent.check("echo x >> policy.yaml").decision == Decision.REFUSE
    assert subagent.check("echo x >> other.yaml").decision == Decision.ALLOW
    assert subagent.check_file("policy.yaml").decision == Decision.REFUSE


def test_packaged_policy_protects_its_own_files():
    protected = default_policy().protected
    assert str(TABLES_PATH.resolve()) in protected and str(POLICY_PATH.resolve()) in protected
    assert str(user_policy_file().resolve()) in protected or str(user_policy_file()) in protected


def test_user_file_adds_entries_and_changes_interactive_columns(tmp_path):
    file = tmp_path / "permissions.yaml"
    file.write_text(
        "commands:\n  terraform: {effect: unknown, subcommands: {plan: {effect: read}}}\n"
        "runners:\n  just: {runner: true}\n"
        "orchestrator:\n  auto: {unknown: ask}\n"
    )
    policy = load_policy(file)
    gate = policy.orchestrator_gate("auto", "/ws")
    assert gate.check("terraform plan").decision == Decision.ALLOW
    assert gate.check("just test").decision == Decision.ALLOW
    assert gate.check("pkill node").decision == Decision.ASK
    assert gate.check("rm -rf build").decision == Decision.ASK
    assert policy.hash != default_policy().hash
    assert str(file.resolve()) in policy.protected
    # The packaged policy, which headless runs and eval use, is unchanged.
    assert default_policy().orchestrator_gate("auto", "/ws").check("pkill node").decision == "allow"
    assert load_policy(tmp_path / "missing.yaml").hash == default_policy().hash


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("subagents:\n  explorer: scratch\n", "only commands, runners and orchestrator"),
        ("orchestrator:\n  strict: {unknown: allow}\n", "column 'strict'"),
        ("orchestrator:\n  auto: {unknown: maybe}\n", "not allow, ask or refuse"),
        ("orchestrator:\n  auto: {unknwon: ask}\n", "unknown class"),
        ("commands:\n  x: {effect: safe}\n", "safe"),
        ("commands: [a]\n", "must map"),
        ("- a\n", "must be a mapping"),
    ],
)
def test_user_file_cannot_change_what_it_must_not(tmp_path, content, message):
    file = tmp_path / "permissions.yaml"
    file.write_text(content)
    with pytest.raises(PolicyError, match=message):
        load_policy(file)


def test_headless_setting():
    assert headless_permissions(None, sandboxed=True, no_sandbox=False) == ("liberal", None)
    assert headless_permissions("strict", sandboxed=True, no_sandbox=False) == ("strict", None)
    assert headless_permissions(None, sandboxed=True, no_sandbox=True) == ("strict", None)
    assert headless_permissions(None, sandboxed=False, no_sandbox=True) == ("strict", None)
    setting, problem = headless_permissions(None, sandboxed=False, no_sandbox=False)
    assert setting is None and "--no-sandbox" in problem
    setting, problem = headless_permissions("liberal", sandboxed=False, no_sandbox=True)
    assert setting is None and "not offered without a sandbox" in problem
