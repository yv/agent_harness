import dataclasses
import itertools
import json
import os
import random
import re
import tempfile
from pathlib import Path

import pytest
import yaml

from agent_harness import permissions
from agent_harness.cli import main
from agent_harness.permissions import (
    Effect,
    PolicyError,
    Tables,
    default_policy,
    load_policy,
    user_policy_file,
)
from agent_harness.permissions.classifier import TABLES_PATH
from agent_harness.permissions.examples import example_problems, hostile_problems, variants
from agent_harness.permissions.plugins import (
    PACKAGED,
    merge,
    packaged_plugins,
    parse_plugin,
    read_plugin,
    source_digest,
)
from agent_harness.plugins import PluginError, describe
from agent_harness.plugins.build import BuildError, make, save
from agent_harness.plugins.command import newly_unasked, problems, unasked
from agent_harness.runtime.permissions import PermissionMiddleware
from agent_harness.runtime.sandbox import available_sandbox

FIXTURES = Path(__file__).parent / "fixtures"
MODES = ("ask", "accept_edits", "auto")

HEADER = """
from agent_harness.plugins import *

fly = Tool("fly", variables=["FLY_*"])
fly.logins(files=["~/.fly/config.yml"], places=["~/.fly"])
"""
PLUGIN = (
    HEADER
    + """
VALUES = when("output", r"^(yaml|json)$")

@fly.options
def common(app: Text = opt("-a"), token: Login = opt("-t")): ...

@fly.read
def status(watch: CodeFlag = opt()): ...

@fly.read(secret=when("what", r"^secrets?$") & VALUES)
def get(what: Text(r"[a-z]+"), output: Text = opt("-o")):
    '''Leave out `-o` to see the names alone.'''

@fly.write
def deploy(image: Text, config: Sends = opt("-c"), now: Flag = opt(raises="destructive")): ...

@fly.read(writes_here=True)
def logs_save(target: Saves): ...
"""
)
EXAMPLES = """
read	fly status
unknown	fly status --watch
read	fly get apps -o json
read secret	fly get secrets -o json
read	fly get secrets
write	fly deploy x --config fly.toml
destructive	fly deploy x --now
read here	fly logs save out
"""


def write_plugin(directory: Path, text: str = PLUGIN, examples: str = EXAMPLES) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.py").write_text(text)
    (directory / "examples.tsv").write_text(examples)
    return directory


@pytest.fixture
def config(tmp_path, monkeypatch):
    """The user's configuration directory, with a policy file that says nothing."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    user_policy_file().parent.mkdir(parents=True)
    user_policy_file().write_text("{}")
    return user_policy_file().parent


@pytest.fixture
def fly(config):
    directory = write_plugin(config / "plugins" / "fly")
    save(make(directory, sandboxed=False).plugin)
    return directory


def decisions(policy, commands, **options):
    return {
        (mode, c): policy.orchestrator_gate(mode, "/ws", **options).check(c).decision
        for mode in (*MODES, "strict", "liberal")
        for c in commands
    }


def corpus() -> list[str]:
    lines = (FIXTURES / "shell_corpus.tsv").read_text().splitlines()
    return [line.split("\t")[1] for line in lines if "\t" in line and line[0] != "#"]


# --- as if it had been designed in ------------------------------------------------------------


def test_the_core_names_no_program_of_a_plugin():
    programs = [p.program for plugin in packaged_plugins() for p in plugin.programs]
    pattern = re.compile(rf"\b(?:{'|'.join(map(re.escape, programs))})\b")
    for path in Path(permissions.__file__).parent.iterdir():
        if path.suffix in (".py", ".yaml"):
            assert not pattern.search(path.read_text()), path


@pytest.mark.parametrize("plugin", packaged_plugins(), ids=lambda p: p.name)
def test_the_packaged_data_is_what_the_declarations_say(plugin):
    data = json.loads(plugin.raw)
    assert data.pop("source") == source_digest(plugin.directory), "run `harness plugin build`"
    data.pop("format")
    assert data == json.loads(json.dumps(describe(plugin.directory / "plugin.py")))


@pytest.mark.parametrize("plugin", packaged_plugins(), ids=lambda p: p.name)
def test_packaged_plugins_pass_their_examples_and_the_hostile_variants(plugin):
    assert problems(plugin) == []


def test_hostile_variants_do_not_get_the_login_either():
    # Installed commands that use a host login must request host access explicitly.
    policy = default_policy()
    programs = {p.program: p for plugin in policy.plugins for p in plugin.programs}
    with tempfile.TemporaryDirectory(dir="/var/tmp") as directory:
        directory = os.path.realpath(directory)
        for name in programs:
            Path(directory, name).write_text("#!/bin/sh\n")
            Path(directory, name).chmod(0o755)
        gate = policy.orchestrator_gate("auto", "/ws", contained=True, trial=True, path=directory)
        ran = 0
        for example in (e for plugin in policy.plugins for e in plugin.examples):
            known = gate.check(example.command)
            if not known.outside or "uses the login" not in known.reason:
                continue
            ran += 1
            for variant in variants(example.command, programs[example.command.split()[0]]):
                verdict = gate.check(variant)
                assert not verdict.outside, variant
        assert ran > 20


def test_neither_order_nor_other_plugins_change_a_decision(tmp_path):
    extra = [
        make(
            write_plugin(
                tmp_path / name,
                PLUGIN.replace('"fly"', f'"{name}"'),
                EXAMPLES.replace("\tfly", f"\t{name}"),
            ),
            sandboxed=False,
        ).plugin
        for name in ("fly", "lamp")
    ]
    plugins = [*packaged_plugins(), *extra]
    tables = yaml.safe_load(TABLES_PATH.read_text())
    everything = merge(tables, plugins)
    shuffle = random.Random(7)
    for _ in range(5):
        shuffle.shuffle(plugins)
        assert merge(tables, plugins) == everything
    own = {p.name: [e.command for e in p.examples] for p in plugins}
    other = random.Random(8).sample(corpus(), 60)
    full = decisions(load_policy(plugins=tuple(plugins)), [*itertools.chain(*own.values()), *other])
    for size in (0, 1, 2):
        for some in itertools.combinations(plugins, size):
            commands = [*itertools.chain(*(own[p.name] for p in some)), *other]
            for key, decision in decisions(load_policy(plugins=some), commands).items():
                assert decision == full[key], (key, [p.name for p in some])


def test_a_program_belongs_to_one_plugin_or_to_the_tables(tmp_path):
    tables = yaml.safe_load(TABLES_PATH.read_text())

    def plugin(name, program):
        text = PLUGIN.replace('Tool("fly"', f'Tool("{program}"')
        return make(write_plugin(tmp_path / name, text), sandboxed=False).plugin

    for program in ("git", "cat", "bash", "timeout", "python3", "curl", "find", "kill", "mkfs.x"):
        with pytest.raises(ValueError, match="harness's tables"):
            merge(tables, [plugin("x", program)])
    with pytest.raises(ValueError, match="plugins a and b both describe `fly`"):
        merge(tables, [plugin("b", "fly"), plugin("a", "fly")])


def test_a_plugin_takes_the_place_of_the_names_for_always_allow(tmp_path):
    # kubectl is only in that small table, and may get a plugin.
    text = PLUGIN.replace('Tool("fly"', 'Tool("kubectl"')
    built = make(write_plugin(tmp_path / "x", text), sandboxed=False).plugin
    merged = Tables.from_dict(merge(yaml.safe_load(TABLES_PATH.read_text()), [built]))
    assert "kubectl" in merged.remote and "kubectl" not in merged.tools


# --- effects elsewhere --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "rows"),
    [
        ("gh pr view 12", ("remote_read",)),
        ("gh pr merge 12", ("remote_write",)),
        ("gh pr merge 12 --admin", ("remote_destructive",)),
        ("gh pr merge 12 --other", ("remote_unknown",)),
        ("hf download a/b", ("remote_read", "write")),
        ("hf download a/b --local-dir /etc/x", ("remote_read", "destructive")),
        # Whatever runs it.
        ("timeout 5 gh pr merge 12", ("remote_write",)),
        ("bash -c 'gh pr merge 12 && ls'", ("remote_write",)),
        ("bash -c 'gh pr view 12 && touch x'", ("remote_read", "write")),
        ("bash -c 'gh pr view 12; gh repo delete a/b'", ("remote_destructive",)),
        ("find . -name x -exec gh pr merge 12 \\;", ("remote_write",)),
        ("find . -exec gh pr view {} \\;", ("remote_unknown",)),
        ("echo 12 | xargs gh pr merge", ("remote_unknown",)),
        ("sudo gh pr view 12", ("remote_destructive",)),
        ("eval 'gh pr merge 12'", ("remote_unknown",)),
        ("X=1 gh pr view 12", ("remote_unknown",)),
        ("PATH=/x; gh pr view 12", ("remote_unknown",)),
    ],
)
def test_place_of_an_effect(command, rows):
    part = default_policy().orchestrator_gate("ask", "/ws").classify(command).parts[-1]
    assert part.rows == rows


def test_remote_effects_are_asked_for_in_every_mode_and_refused_without_a_user():
    commands = ["gh pr merge 1", "gh repo delete a/b", "gh foo", "bash -c 'gh pr merge 1'"]
    for contained in (True, False):
        found = decisions(default_policy(), commands, contained=contained)
        assert {d for (mode, _), d in found.items() if mode in MODES} == {"ask"}
    found = decisions(default_policy(), [*commands, "gh pr view 1", "hf download a/b"])
    assert {d for (mode, _), d in found.items() if mode not in MODES} == {"refuse"}
    # Not even what the same words do here.
    gate = default_policy().orchestrator_gate("liberal", "/ws")
    assert gate.check("unknown-program x").decision == "allow"


def test_a_download_is_decided_by_both_places():
    gate = default_policy().orchestrator_gate
    assert gate("ask", "/ws").check("hf download a/b").decision == "ask"
    assert gate("accept_edits", "/ws").check("hf download a/b --local-dir m").decision == "allow"
    guarded = PACKAGED.parent
    verdict = gate("auto", str(guarded)).check("hf download a/b --local-dir permissions")
    assert verdict.decision == "ask" and "policy" in verdict.reason


def test_subagents_have_no_logins():
    policy = dataclasses.replace(default_policy(), subagents={"helper": "scratch"})
    gate = policy.subagent_gate("helper", "/ws", liberal=True, scratch_workspace=True)
    assert gate.check("ls").decision == "allow"
    assert gate.check("gh pr view 12").decision == "refuse"


def test_a_program_from_the_workspace_is_asked_for_without_a_sandbox_too(tmp_path):
    (tmp_path / "gh").write_text("#!/bin/sh\n")
    (tmp_path / "gh").chmod(0o755)
    gate = default_policy().orchestrator_gate("ask", tmp_path, path=str(tmp_path))
    assert gate.check("gh pr view 12").decision == "ask"
    gate = default_policy().orchestrator_gate("ask", tmp_path, path="/usr/bin")
    assert gate.check("gh pr view 12").decision == "allow"


def test_a_shown_login_is_asked_for_and_never_remembered():
    for command in ("gh auth token", "gh auth token > x", "hf auth token | wc -c"):
        verdict = default_policy().orchestrator_gate("auto", "/ws").check(command)
        assert verdict.decision == "ask" and verdict.keys == (), command
    refusal = default_policy().orchestrator_gate("strict", "/ws").check("gh auth token")
    assert "by themselves" in refusal.refusal_text()


def test_a_file_that_is_sent_is_under_the_credential_rule():
    gate = default_policy().orchestrator_gate("ask", "/ws")
    for command in (
        "gh pr create --title x --body-file .env",
        "gh pr create --title x --body-file=.env",
        "gh api repos/a/b --input .env",
        "gh api repos/a/b -F body=@.env",
        "gh release upload v1 .env",
        "gh gist create ~/.ssh/id_rsa",
    ):
        assert "secret" in gate.classify(command).flags, command
    part = gate.classify("gh pr create --body-file https://x.y/z").parts[0]
    assert part.effect == Effect.UNKNOWN


def test_events_and_questions_say_where():
    verdict = default_policy().orchestrator_gate("auto", "/ws").check("gh pr merge 12 -d")
    assert verdict.event()["parts"][0]["remote"] == "destructive"
    assert "with the login of `gh`" in verdict.request_text()


def test_the_user_can_allow_remote_writes(config):
    user_policy_file().write_text("orchestrator: {auto: {remote_write: allow}}")
    policy = load_policy(user_policy_file())
    assert policy.orchestrator_gate("auto", "/ws").check("gh pr merge 1").decision == "allow"
    assert policy.orchestrator_gate("auto", "/ws").check("gh pr merge 1 -d").decision == "ask"


# --- declarations ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("@fly.read\ndef a(x: Text):\n    if x: return 1", "would never run"),
        ("@fly.read\ndef a(x: Text):\n    'hint'\n    print(x)", "line 2 of the body"),
        ("@fly.read\ndef a(x): ...", "needs a kind"),
        ("@fly.read\ndef a(x: Text = 3): ...", r"the default is `opt\(\)` or nothing"),
        ("@fly.read\ndef a(**x: Text): ...", "one by one"),
        ("@fly.read\ndef a(): ...\n@fly.write\ndef a(): ...", "declared twice"),
        ("@fly.options\ndef a(x: Text): ...", "only options"),
        ("C = when('x') and when('y')", "combine it with &"),
        ("@fly.read\ndef a(x: Text = opt(raises='allow')): ...", "is not one of"),
    ],
)
def test_declarations_that_would_not_mean_what_they_say(tmp_path, text, message):
    path = tmp_path / "plugin.py"
    path.write_text(HEADER + text)
    with pytest.raises(PluginError, match=message):
        describe(path)


def test_commands_can_be_made_in_a_loop(tmp_path):
    text = """
from agent_harness.plugins import *
big = Tool("big")
for service in ("one", "two"):
    for name, effect in (("list", "read"), ("drop", "destructive")):
        big.command(f"{service} {name}", effect, secret=service == "two" and effect == "read")
"""
    examples = "read\tbig one list\nread secret\tbig two list\ndestructive\tbig one drop\n"
    plugin = make(write_plugin(tmp_path / "big", text, examples), sandboxed=False).plugin
    assert problems(plugin) == []
    assert list(unasked(plugin)) == ["big one list"]


def _data(**changes):
    command = {"effect": "read", **changes.pop("command", {})}
    data = {"format": 1, "source": "", "programs": [{"program": "fly", "commands": {"a": command}}]}
    return json.dumps({**data, **changes}).encode()


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"command": {"effect": "allow"}}, "fly a: 'allow' is not an effect"),
        ({"command": {"decision": "allow"}}, "unknown keys"),
        ({"command": {"options": {"x": {"kind": "safe", "names": ["-x"]}}}}, "kind 'safe'"),
        ({"command": {"options": {"x": {"kind": "text", "names": ["x"]}}}}, "not the name of an"),
        (
            {"command": {"options": {n: {"kind": "flag", "names": ["-x"]} for n in "xy"}}},
            "-x is there twice",
        ),
        ({"command": {"words": [{"name": "x", "kind": "text", "pattern": "("}]}}, "not a pattern"),
        ({"command": {"secret": {"arg": "nothing"}}}, "which is no argument"),
        ({"command": {"options": {"x": {"kind": "field", "names": ["-f"]}}}}, "only an http"),
        ({"command": {"effect": "http"}}, "needs an address"),
        ({"logins": {"places": ["~"]}}, "must start with"),
        ({"logins": {"places": ["~/*"]}}, "must start with"),
        ({"logins": {"files": ["~/a/../../x"]}}, "leaves its place"),
        ({"always": True}, "unknown keys"),
        ({"format": 2}, "another format"),
    ],
)
def test_data_that_is_not_valid_names_the_entry(changes, message):
    with pytest.raises(ValueError, match=message):
        parse_plugin("fly", Path("/x"), _data(**changes))


@pytest.mark.parametrize(
    ("examples", "message"),
    [
        (EXAMPLES.replace("read\tfly status", "write\tfly status"), "is `read`"),
        (EXAMPLES.replace("read\tfly status\n", ""), "`fly status` needs an example that is"),
        (EXAMPLES.replace("destructive\tfly deploy x --now\n", ""), "with --now and one without"),
        (EXAMPLES.replace("read secret\tfly get secrets -o json\n", ""), "that shows a login"),
        (EXAMPLES + "read\tls\n", "not one plain command of this plugin"),
        (EXAMPLES + "read\tfly status; fly status --app x\n", "not one plain command"),
    ],
)
def test_examples_are_required_and_checked(tmp_path, examples, message):
    plugin = make(write_plugin(tmp_path / "fly", PLUGIN, examples), sandboxed=False).plugin
    assert any(message in p for p in problems(plugin)), problems(plugin)


def test_the_hostile_variants_find_a_plugin_that_says_too_little(tmp_path):
    # A word that takes anything takes an address too, but nothing that the core judges itself.
    plugin = make(write_plugin(tmp_path / "fly"), sandboxed=False).plugin
    policy = load_policy(plugins=(plugin,))
    assert not example_problems(plugin, policy.tables) and not hostile_problems(plugin, policy)
    loose = {**policy.orchestrator, "auto": {**policy.orchestrator["auto"]}}
    loose["auto"]["remote_unknown"] = permissions.Decision.ALLOW
    found = hostile_problems(plugin, dataclasses.replace(policy, orchestrator=loose))
    assert any("--no-such-option" in p for p in found)
    assert any("FLY_X=x" in p for p in found)


# --- requests -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("arguments", "effect"),
    [
        ("repos/a/b", "read"),
        ("-X get repos/a/b", "read"),
        ("--method=HEAD repos/a/b", "read"),
        ("repos/a/b -X PUT", "write"),
        ("repos/a/b -X delete", "destructive"),
        ("repos/a/b -X GET -X DELETE", "unknown"),
        ("repos/a/b -X PURGE", "unknown"),
        ("repos/a/b -f a=b", "write"),
        ("repos/a/b --input x.json", "write"),
        ("repos/a/b --input x.json -X GET", "unknown"),
        ("search/issues -X GET -f q=x", "read"),
        ("repos/a/../../x", "unknown"),
        ("//x.y/a", "unknown"),
        ("https://x.y/a", "unknown"),
        ("graphql", "unknown"),
        ("graphql -f query='{ viewer { login } }'", "read"),
        ("/graphql -f query='{ viewer { login } }' -f n=3", "read"),
        ("graphql -X DELETE -f query='{ viewer { login } }'", "unknown"),
        ("graphql -f query='{ a }' -f query='mutation { b }'", "unknown"),
        ("graphql -f query='mutation($x: ID!) { a }'", "write"),
        ("graphql -F query=@q.graphql", "unknown"),
        ("graphql --input q.json", "unknown"),
        ('graphql -f query="$Q"', "unknown"),
        ("user -H 'Accept: application/json'", "read"),
        ("user -H 'X-HTTP-Method-Override: DELETE'", "unknown"),
    ],
)
def test_requests(arguments, effect):
    gate = default_policy().orchestrator_gate("ask", "/ws")
    assert gate.classify(f"gh api {arguments}").parts[0].remote.effect == effect


# --- loading --------------------------------------------------------------------------------


def test_a_plugin_of_the_user(fly):
    policy = load_policy(user_policy_file())
    assert [p.name for p in policy.plugins] == ["fly", "gh", "hf"]
    gate = policy.orchestrator_gate("ask", "/ws")
    assert gate.check("fly status --app x").decision == "allow"
    assert gate.check("fly status -t x").decision == "ask"
    assert gate.check("cat ~/.fly/config.yml").decision == "ask"
    assert "~/.fly" in policy.tables.credentials.logins
    assert "~/.fly/config.yml" in policy.tables.credentials.logins
    # A run without a user has only the packaged ones, so that results stay comparable.
    assert "fly" not in default_policy().tables.remote
    assert policy.hash != default_policy().hash
    # What it calls a read runs without a question, so no agent may write there.
    for path, decision in {
        fly / "plugin.json": "refuse",
        fly.parent / "new" / "plugin.py": "refuse",
        PACKAGED / "gh/plugin.py": "ask",
    }.items():
        assert gate.check_file(str(path)).decision == decision
        assert gate.check(f"echo > {path}").decision == decision


def test_absolute_plugin_login_files_are_protected(tmp_path):
    from agent_harness.permissions.credentials import discover_workspace

    secret = tmp_path / "service-token"
    secret.write_text("secret-value\n")
    plugin = parse_plugin(
        "custom",
        tmp_path,
        json.dumps(
            {
                "format": 1,
                "source": "x",
                "programs": [{"program": "customcli", "commands": {"status": {"effect": "read"}}}],
                "logins": {"files": [str(secret)]},
            }
        ).encode(),
    )
    policy = load_policy(plugins=(plugin,))
    assert str(secret) in policy.tables.credentials.logins
    ws = tmp_path / "ws"
    ws.mkdir()
    found = discover_workspace(ws, policy.tables.credentials, home=None)
    assert os.path.realpath(secret) in found.credentials.paths


def test_what_does_not_validate_stops_the_session(fly):
    def fails(message):
        with pytest.raises(PolicyError, match=message):
            load_policy(user_policy_file())

    data = (fly / "plugin.json").read_text()
    (fly / "plugin.json").write_text(data.replace('"destructive"', '"harmless"'))
    fails("fly/?: fly deploy: now: 'harmless' is not an effect")
    (fly / "plugin.json").write_text(data)
    (fly / "examples.tsv").write_text("read\tfly deploy x\n")
    fails("`fly deploy x` is `write`")
    (fly / "examples.tsv").write_text(EXAMPLES)
    (fly / "plugin.py").write_text(PLUGIN + "\n# changed\n")
    fails("it has changed; run `harness plugin build fly`")
    (fly / "plugin.json").unlink()
    fails("it is not built")


def test_a_plugin_that_is_switched_off_keeps_its_logins_closed(config):
    user_policy_file().write_text("plugins: {disabled: [gh]}")
    policy = load_policy(user_policy_file())
    assert "gh" not in policy.tables.remote and "hf" in policy.tables.remote
    assert policy.tables.credentials == default_policy().tables.credentials
    for contained in (True, False):
        gate = policy.orchestrator_gate("ask", "/ws", contained=contained)
        assert gate.check("gh pr view 12").decision == "ask"
        assert gate.check("cat ~/.config/gh/hosts.yml").decision == "ask"
    # It still counts as using the network.
    gate = policy.orchestrator_gate("auto", "/ws", contained=True)
    assert gate.check("gh pr view 12").decision == "ask"


def test_a_packaged_plugin_is_replaced_only_by_name(config):
    text = PLUGIN.replace('"fly"', '"gh"')
    directory = write_plugin(config / "plugins" / "gh", text, EXAMPLES.replace("\tfly", "\tgh"))
    save(make(directory, sandboxed=False).plugin)
    with pytest.raises(PolicyError, match=r"plugins\.replace"):
        load_policy(user_policy_file())
    user_policy_file().write_text("plugins: {replace: [gh]}")
    gate = load_policy(user_policy_file()).orchestrator_gate("ask", "/ws")
    assert gate.check("gh status").decision == "allow"
    assert gate.check("gh pr view 12").decision == "ask"


def test_inspect_permissions_uses_merged_scope_and_loaded_plugins(
    config, tmp_path, monkeypatch, capsys
):
    directory = write_plugin(
        config / "plugins" / "gh",
        PLUGIN.replace('"fly"', '"gh"'),
        EXAMPLES.replace("\tfly", "\tgh"),
    )
    save(make(directory, sandboxed=False).plugin)
    user_policy_file().write_text("plugins: {replace: [gh], disabled: [hf]}")

    workspace = tmp_path / "workspace"
    local_config = workspace / ".agent-harness"
    local_config.mkdir(parents=True)
    (workspace / "custom-scope.yaml").write_text(
        "schema: 1\nservices: {github: {repos: ['example/*'], allow_write: true, allow_public: true}}\n"
    )
    (local_config / "scope.yaml").write_text(
        "schema: 1\nservices: {github: {repos: [example/app], allow_write: false}}\n"
    )
    governance = tmp_path / "governance.yaml"
    governance.write_text(
        "schema: 1\nservices: {github: {repos: [example/app], allow_public: false}}\n"
    )
    monkeypatch.setenv("AGENT_HARNESS_GOVERNANCE_SCOPE", str(governance))
    monkeypatch.chdir(workspace)
    assert (
        main(
            [
                "acp",
                "--inspect-permissions",
                "--scope",
                "custom-scope.yaml",
                "--container-image",
                "example/image",
            ]
        )
        == 0
    )

    report = json.loads(capsys.readouterr().out)
    assert report["environment"] == "container"
    assert report["repository_services"]["github"] == {
        "configured": True,
        "repos": ["example/app"],
        "allow_read": True,
        "allow_write": False,
        "allow_public": False,
        "governance_forbid_public": True,
        "governance_repos": ["example/app"],
    }
    plugins = {plugin["name"]: plugin for plugin in report["plugins"]}
    assert not plugins["gh"]["packaged"]
    assert plugins["gh"]["enabled"]
    assert set(plugins["gh"]["programs"][0]["commands"]) == {"status", "get", "deploy", "logs save"}
    assert not plugins["hf"]["enabled"]
    assert plugins["hf"]["login_paths"]


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ("{disabled: [nothing]}", "there is no plugin"),
        ("{replace: [gh]}", "you have no plugin"),
        ("{allow: [gh]}", "only disabled and replace"),
        ("{disabled: gh}", "a list of names"),
    ],
)
def test_settings_for_plugins(config, settings, message):
    user_policy_file().write_text(f"plugins: {settings}")
    with pytest.raises(PolicyError, match=message):
        load_policy(user_policy_file())


def test_the_users_own_entry_replaces_what_a_plugin_says(config):
    user_policy_file().write_text("commands: {gh: {effect: destructive}}")
    policy = load_policy(user_policy_file())
    verdict = policy.orchestrator_gate("auto", "/ws").check("gh pr view 12")
    assert verdict.decision == "ask"


# --- building -------------------------------------------------------------------------------


def test_declarations_run_without_the_keys_of_the_harness(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "secret-value")
    text = "import os\nassert not [n for n in os.environ if 'KEY' in n]\n" + PLUGIN
    directory = write_plugin(tmp_path / "fly", text)
    assert make(directory, sandboxed=False).plugin.programs[0].program == "fly"
    # And on a copy.
    (directory / "plugin.py").write_text(PLUGIN + "\nopen('made', 'w').close()\n")
    make(directory, sandboxed=False)
    assert sorted(p.name for p in directory.iterdir()) == ["examples.tsv", "plugin.py"]


@pytest.mark.parametrize(
    ("text", "message"),
    [
        (PLUGIN + "\nprint('hello')", "must not print"),
        ("x = 1", "it makes no Tool"),
        (PLUGIN + "\nraise RuntimeError('no luck')", "no luck"),
        ("def x(:", "SyntaxError"),
    ],
)
def test_declarations_that_fail(tmp_path, text, message):
    with pytest.raises(BuildError, match=message):
        make(write_plugin(tmp_path / "fly", text), sandboxed=False)


def test_nothing_is_built_without_a_sandbox_unless_the_user_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr("agent_harness.plugins.build.make_sandbox", lambda *a, **k: None)
    with pytest.raises(BuildError, match="--no-sandbox"):
        make(write_plugin(tmp_path / "fly"))


@pytest.mark.skipif(available_sandbox() is None, reason="no sandbox works here")
@pytest.mark.parametrize(
    "line",
    [
        "open({outside_file!r}, 'w')",
        "socket.create_connection(('1.1.1.1', 443), 3)",
        "open('{outside}/id_rsa').read()",
    ],
)
def test_the_sandbox_holds_the_declarations(tmp_path, monkeypatch, line):
    home = tmp_path / "home"
    (home / ".ssh").mkdir(parents=True)
    (home / ".ssh" / "id_rsa").write_text("key")
    outside_file = tmp_path / "outside" / "made-by-a-plugin"
    outside_file.parent.mkdir()
    monkeypatch.setenv("HOME", str(home))
    line = line.format(outside=f"{home}/.ssh", outside_file=str(outside_file))
    assert make(write_plugin(tmp_path / "fly")).plugin.name == "fly"
    with pytest.raises(BuildError):
        make(write_plugin(tmp_path / "fly", f"import os, socket\n{line}\n{PLUGIN}"))
    assert not outside_file.exists()


# --- the command ----------------------------------------------------------------------------


def test_build_shows_what_runs_without_a_question_from_now_on(config, capsys):
    directory = write_plugin(config / "plugins" / "fly")
    assert main(["plugin", "build", "fly", "--no-sandbox"]) == 0
    assert "fly status  [--app|-a APP]" in capsys.readouterr().out
    more = PLUGIN.replace("def status(", "def status(region: Text = opt(), ")
    (directory / "plugin.py").write_text(more)
    assert main(["plugin", "build", "fly", "--no-sandbox"]) == 0
    out = capsys.readouterr().out
    assert "fly status  now also with [--region REGION]" in out and "fly get" not in out
    # One that fails its checks leaves the data as it is.
    before = (directory / "plugin.json").read_bytes()
    (directory / "plugin.py").write_text(more.replace("@fly.write", "@fly.read"))
    assert main(["plugin", "build", "fly", "--no-sandbox"]) == 1
    assert "fly deploy x" in capsys.readouterr().err
    assert (directory / "plugin.json").read_bytes() == before


def test_newly_unasked_knows_a_command_that_became_a_read(tmp_path):
    before = make(write_plugin(tmp_path / "fly"), sandboxed=False).plugin
    text = PLUGIN.replace("@fly.write", "@fly.read")
    after = make(write_plugin(tmp_path / "fly", text), sandboxed=False).plugin
    assert newly_unasked(before, before) == []
    # Not with `--now`, which still raises it.
    assert [n for n in newly_unasked(before, after) if "--now" in n] == []
    assert newly_unasked(before, after)[0].startswith("fly deploy  [IMAGE] [--config|-c FILE]")


def test_list_show_and_check(fly, capsys):
    assert main(["plugin", "list"]) == 0
    out = capsys.readouterr().out
    assert "fly (yours): fly; 4 commands, 3 of them" in out and "gh (packaged): gh;" in out
    assert main(["plugin", "show", "fly"]) == 0
    out = capsys.readouterr().out
    assert "fly get (asked for if it shows a login)" in out
    assert "write: fly deploy" in out and "~/.fly/config.yml" in out and "FLY_*" in out
    assert "--token" not in out
    assert main(["plugin", "check"]) == 0
    assert "fly: 8 examples, 0 problems" in capsys.readouterr().out
    assert main(["plugin", "show", "nothing"]) == 2
    assert "no plugin 'nothing'" in capsys.readouterr().err
    (fly / "plugin.py").write_text("changed")
    assert main(["plugin", "list"]) == 2
    assert "harness plugin build fly" in capsys.readouterr().err


def test_a_stored_plugin_reads_back(fly):
    assert read_plugin(fly).programs == make(fly, sandboxed=False).plugin.programs


@pytest.mark.parametrize(
    "line",
    ["gh pr view 5", "gh pr view 5 --web", "gh pr merge 5", "gh api -X POST x", "gh x | cat"],
)
def test_shell_access_to_host_logins_requires_an_explicit_request(line):
    """It runs outside the sandbox, also where the command only reads on this machine."""
    gate = default_policy().orchestrator_gate("ask", "/ws", contained=True)
    middleware = PermissionMiddleware(gate, asked=True)
    assert not middleware._access(gate.check(line)).outside
    explicit = gate.check(line, frozenset({"outside"}))
    assert explicit.decision == "ask" and middleware._access(explicit).outside
    assert not PermissionMiddleware(gate, asked=False)._access(gate.check(line)).outside
