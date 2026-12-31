"""Parts of a project that `scope.yaml` closes: the rules, the file tools and the sandbox."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from agent_harness.permissions import (
    Decision,
    Gate,
    ScopeError,
    default_policy,
    load_scope,
    project_scope_file,
)
from agent_harness.permissions.credentials import NO_CREDENTIALS
from agent_harness.permissions.paths import PathAccess, PathRules
from agent_harness.runtime.context import session_sandbox
from agent_harness.runtime.sandbox import (
    Limits,
    PlainShellBackend,
    SandboxedShellBackend,
    Seatbelt,
    ShellAccess,
    available_sandbox,
    shell_access,
)
from agent_harness.tools import code_search

NONE, READ, WRITE = PathAccess.NONE, PathAccess.READ, PathAccess.WRITE
needs_sandbox = pytest.mark.skipif(available_sandbox() is None, reason="no sandbox works here")


def _load(tmp_path: Path, ws: Path, user: dict, governance: dict | None = None):
    files = []
    for name, data in (("user.yaml", user), ("governance.yaml", governance)):
        files.append(tmp_path / name)
        if data is not None:
            files[-1].write_text(yaml.safe_dump({"schema": 1, **data}), encoding="utf-8")
    return load_scope(ws, user_file=files[0], governance_file=files[1])


@pytest.fixture
def ws(tmp_path) -> Path:
    root = tmp_path.resolve() / "src" / "app"
    for name in ("private/notes/n.txt", "private/plan.txt", "vendor/lib.py", "code/main.py"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("marker = 1\n", encoding="utf-8")
    return root


@pytest.fixture
def scope(tmp_path, ws):
    filesystem = {
        "deny_roots": [str(ws / "private")],
        "read_only_roots": [str(ws / "vendor")],
        "write_roots": [str(ws / "private/notes")],
    }
    return _load(tmp_path, ws, {"projects": {str(ws): {"filesystem": filesystem}}})


# --- the rules ------------------------------------------------------------------------------


def test_the_closest_rule_decides(ws, scope):
    rules = scope.filesystem.rules(ws)
    assert rules.at(str(ws)) == WRITE
    assert rules.at(str(ws / "private/plan.txt")) == NONE
    assert rules.at(str(ws / "private/notes/new.txt")) == WRITE
    assert rules.at(str(ws / "vendor/deep/er")) == READ
    assert rules.at(str(ws / "privateer")) == WRITE
    assert rules.at("/elsewhere") is None


def test_a_link_leads_to_the_rule_of_its_target(ws, scope):
    (ws / "code/way").symlink_to(ws / "private")
    assert scope.filesystem.rules(ws).closes(str(ws / "code/way/plan.txt"))


def test_without_a_closed_place_nothing_changes(tmp_path, ws):
    scope = _load(tmp_path, ws, {"filesystem": {"read_roots": [str(tmp_path)]}})
    assert not scope.filesystem.rules(ws)
    assert "deny_roots" not in scope.to_dict()["filesystem"]


def test_a_closed_directory_around_the_workspace_leaves_it_open(ws):
    around = str(ws.parent)
    rules = PathRules.build(str(ws), deny_roots=(around,), read_roots=(str(ws.parent.parent),))
    assert rules.at(str(ws / "code")) == WRITE
    assert rules.at(f"{around}/other") == NONE


def test_read_only_gives_no_access_of_its_own(ws):
    rules = PathRules.build(str(ws), read_only_roots=("/elsewhere", str(ws / "vendor")))
    assert rules.at("/elsewhere/x") is None


def test_a_project_changes_a_default_only_by_naming_it(tmp_path, ws):
    data = {
        "filesystem": {"deny_roots": [str(ws / "private"), str(ws / "vendor")]},
        "projects": {str(ws): {"filesystem": {"read_only_roots": [str(ws / "vendor")]}}},
    }
    rules = _load(tmp_path, ws, data).filesystem.rules(ws)
    assert rules.at(str(ws / "private")) == NONE
    assert rules.at(str(ws / "vendor")) == READ


def test_a_workspace_file_and_governance_only_close(tmp_path, ws):
    user = {"filesystem": {"deny_roots": [str(ws / "private")], "write_roots": [str(ws / "code")]}}
    project_scope_file(ws).parent.mkdir()
    project_scope_file(ws).write_text(
        yaml.safe_dump(
            {
                "filesystem": {
                    "read_only_roots": ["private/notes", "vendor"],
                    "read_roots": ["private"],
                }
            }
        ),
        encoding="utf-8",
    )
    rules = _load(tmp_path, ws, user).filesystem.rules(ws)
    assert rules.at(str(ws / "private/notes")) == NONE
    assert rules.at(str(ws / "vendor")) == READ
    governance = {"filesystem": {"deny_roots": [str(ws / "code")]}}
    assert _load(tmp_path, ws, user, governance).filesystem.rules(ws).closes(str(ws / "code/a"))
    governance = {"filesystem": {"read_only_roots": [str(ws.parent)]}}
    rules = _load(tmp_path, ws, user, governance).filesystem.rules(ws)
    assert (rules.at(str(ws)), rules.at(str(ws / "code"))) == (READ, READ)


def test_a_container_session_refuses_what_it_does_not_enforce(tmp_path, ws):
    data = {
        "environment": "container",
        "container": {"image": "example/dev:1"},
        "filesystem": {"deny_roots": [str(ws / "private")]},
    }
    with pytest.raises(ScopeError, match="not enforced in a container"):
        _load(tmp_path, ws, data)


# --- the file tools -------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["ask", "accept_edits", "auto"])
def test_file_tools_keep_out_without_a_question(ws, scope, mode):
    gate = default_policy().orchestrator_gate(mode, ws, scope=scope, sandboxed=True)

    def decision(tool, **args):
        verdict = gate.check_call(tool, args)
        return Decision.ALLOW if verdict is None else verdict.decision

    private = str(ws / "private/plan.txt")
    assert decision("read_file", file_path=private) == Decision.REFUSE
    assert decision("ls", path=str(ws / "private")) == Decision.REFUSE
    assert decision("grep", pattern="x", path="private", output_mode="content") == Decision.REFUSE
    assert decision("write_file", file_path=private) == Decision.REFUSE
    assert decision("write_file", file_path=str(ws / "vendor/new.py")) == Decision.REFUSE
    assert decision("delete", file_path=str(ws / "private")) == Decision.REFUSE
    assert decision("read_file", file_path=str(ws / "vendor/lib.py")) == Decision.ALLOW
    assert decision("read_file", file_path=str(ws / "private/notes/n.txt")) == Decision.ALLOW
    assert decision("write_file", file_path=str(ws / "private/notes/n.txt")) != Decision.REFUSE


def test_a_directory_with_a_closed_part_is_not_deleted(ws):
    from agent_harness.permissions import Scope
    from agent_harness.permissions.scope import FilesystemScope

    filesystem = FilesystemScope(deny_roots=(str(ws / "private/notes"),))
    scope = Scope(configured=True, filesystem=filesystem)
    gate = default_policy().orchestrator_gate("auto", ws, scope=scope, sandboxed=True)
    assert gate.check_mutation("delete", str(ws / "private")).decision == Decision.REFUSE


def test_searches_go_past_closed_places(ws, scope):
    shell = PlainShellBackend(
        root_dir=str(ws), virtual_mode=False, path_rules=scope.filesystem.rules(ws)
    )
    found = {os.path.relpath(m["path"], ws) for m in shell.grep("marker").matches}
    assert found == {"private/notes/n.txt", "vendor/lib.py", "code/main.py"}
    globbed = {os.path.relpath(m["path"], ws) for m in shell.glob("*.txt").matches}
    assert globbed == {"private/notes/n.txt"}
    names = {os.path.basename(e["path"].rstrip("/")) for e in shell.ls(str(ws)).entries}
    assert names == {"private", "vendor", "code"}
    assert shell.read(str(ws / "private/plan.txt")).error
    assert shell.ls(str(ws / "private")).error


def test_code_search_goes_past_closed_places(ws, scope):
    (ws / "private/secret.py").write_text("def marker_fn(): pass\n", encoding="utf-8")
    names = code_search.CODE_TOOL_NAMES
    with code_search.path_rules(scope.filesystem.rules(ws)):
        tools = {
            t.name: t for t in code_search.make_code_tools(ws, names, dict.fromkeys(names, "x"))
        }
    text = tools["search_text"].invoke({"regex": "marker"})
    assert "private/notes/n.txt" in text and "plan.txt" not in text and "secret" not in text
    assert "secret" not in tools["find_symbol"].invoke({"name": "marker_fn"})
    assert "plan.txt" not in tools["list_dir"].invoke({"depth": 4})
    assert "off limits" in tools["read_span"].invoke({"path": "private/plan.txt"})
    pattern = {"pattern": "def $F(): pass", "lang": "python"}
    assert "No matches" in tools["search_pattern"].invoke(pattern)


# --- the shell ------------------------------------------------------------------------------


def test_without_a_sandbox_the_shell_is_refused(ws, scope):
    gate = default_policy().orchestrator_gate("accept_edits", ws, scope=scope)
    assert gate.check("ls").decision == Decision.REFUSE


def _shell(ws, scope) -> SandboxedShellBackend:
    sandbox = session_sandbox(default_policy(), ws, NO_CREDENTIALS, interactive=True, scope=scope)
    return SandboxedShellBackend(
        root_dir=str(ws), virtual_mode=False, sandbox=sandbox, inherit_env=True
    )


@needs_sandbox
def test_the_sandbox_keeps_commands_out(ws, scope):
    shell = _shell(ws, scope)

    def works(command):
        return shell.execute(command).exit_code == 0

    assert works("cat code/main.py vendor/lib.py private/notes/n.txt")
    assert works("echo x > code/new && echo x > private/notes/new")
    assert not works("cat private/plan.txt")
    assert not works("echo x > private/plan.txt")
    assert not works("echo x > private/other")
    assert not works("echo x > vendor/lib.py")
    assert not works("ln vendor/lib.py code/link")
    assert not works("mv private moved")
    assert not works("mv vendor moved")
    assert (ws / "private/plan.txt").read_text() == "marker = 1\n"
    assert not (ws / "private/other").exists()


@needs_sandbox
def test_what_holds_a_closed_place_cannot_be_moved(tmp_path, ws):
    data = {"filesystem": {"deny_roots": [str(ws / "private/notes")]}}
    shell = _shell(ws, _load(tmp_path, ws, data))
    assert shell.execute("mv private moved && cat moved/notes/n.txt").exit_code
    assert shell.execute("echo x > private/plan.txt").exit_code == 0


@needs_sandbox
@pytest.mark.parametrize(
    "access", [ShellAccess(read_only=True), ShellAccess(only=("code/main.py",))]
)
def test_an_open_part_is_not_more_open_than_the_run(ws, scope, access):
    if access.only:
        access = ShellAccess(only=(str(ws / "code/main.py"),))
    shell = _shell(ws, scope)
    with shell_access(access):
        assert shell.execute("cat private/notes/n.txt").exit_code == 0
        assert shell.execute("echo x > private/notes/n.txt").exit_code
        assert shell.execute("cat private/plan.txt").exit_code


@needs_sandbox
def test_files_the_worker_was_given_stay_closed(ws, scope):
    shell = _shell(ws, scope)
    with shell_access(ShellAccess(only=(str(ws / "vendor/lib.py"), str(ws / "private/plan.txt")))):
        assert shell.execute("echo x > vendor/lib.py").exit_code
        assert shell.execute("cat private/plan.txt").exit_code


@needs_sandbox
def test_a_read_only_workspace_and_its_repository(tmp_path, ws):
    (ws / ".git").mkdir()
    (ws / ".git/config").write_text("", encoding="utf-8")
    data = {"filesystem": {"read_only_roots": [str(ws)], "write_roots": [str(ws / "code")]}}
    shell = _shell(ws, _load(tmp_path, ws, data))
    assert shell.execute("cat vendor/lib.py && echo x > code/new").exit_code == 0
    assert shell.execute("echo x > vendor/lib.py").exit_code
    assert shell.execute("echo x > .git/HEAD").exit_code


@needs_sandbox
def test_credentials_and_a_single_file_in_a_closed_place(tmp_path, ws):
    (ws / "private/.env").write_text("KEY=abc\n", encoding="utf-8")
    data = {"filesystem": {"deny_roots": [str(ws / "private"), str(ws / "vendor/lib.py")]}}
    scope = _load(tmp_path, ws, data)
    sandbox = session_sandbox(default_policy(), ws, NO_CREDENTIALS, interactive=True, scope=scope)
    from dataclasses import replace

    sandbox.limits = replace(sandbox.limits, unreadable=(str(ws / "private/.env"),))
    shell = SandboxedShellBackend(root_dir=str(ws), virtual_mode=False, sandbox=sandbox)
    assert shell.execute("cat code/main.py").exit_code == 0
    assert shell.execute("cat vendor/lib.py").exit_code
    assert shell.execute("cat private/.env").exit_code


def test_the_seatbelt_profile_goes_from_the_outside_in(ws, scope):
    limits = Limits(workspace=str(ws), tmp="/private/tmp/x", path_rules=scope.filesystem.rules(ws))
    profile = Seatbelt(limits).profile()
    closed = profile.index(f'(deny file-read-data file-read-xattr (subpath "{ws}/private")')
    opened = profile.index(f'(allow file-write* file-link (subpath "{ws}/private/notes")')
    readable = f'(allow file-read* file-read-data file-read-xattr (subpath "{ws}/private/notes")'
    assert profile.index(f'(allow file-write* (subpath "{ws}")') < closed < opened
    assert closed < profile.index(readable)
    assert f'(deny file-write* file-link (subpath "{ws}/vendor")' in profile
    trial = Seatbelt(limits).trial_profile("tag")
    assert f'(allow file-write* file-link (subpath "{ws}/private/notes")' not in trial
    assert f'(deny file-read-data file-read-xattr (subpath "{ws}/private") (with' in trial


# --- ssh ------------------------------------------------------------------------------------


@pytest.fixture
def ssh_gate(tmp_path, ws, monkeypatch):
    # `ssh` need not be there, and a stand-in below /tmp would not count as installed.
    monkeypatch.setattr(Gate, "_is_installed", lambda self, program: program == "ssh")
    hosts = {"builder": "read", "deploy@web": "write", "prod": "deny"}
    filesystem = {"deny_roots": [str(ws / "private")]}
    scope = _load(tmp_path, ws, {"services": {"ssh": {"hosts": hosts}}, "filesystem": filesystem})

    def gate(mode="accept_edits"):
        return default_policy().orchestrator_gate(
            mode, ws, scope=scope, sandboxed=True, contained=True
        )

    return gate


@pytest.mark.parametrize(
    "command,expected",
    [
        ("ssh builder uptime", "allow"),
        ("ssh -o BatchMode=yes builder 'cat /var/log/app.log | grep -c error'", "allow"),
        ("ssh builder tail -n 5 /var/log/app.log | head -n 2", "allow"),
        ("ssh builder 'journalctl -u app --no-pager -n 50 --since \"1 hour ago\"'", "allow"),
        ("ssh builder systemctl status app", "allow"),
        ("ssh builder systemctl restart app", "refuse"),
        ("ssh builder journalctl --vacuum-size=1", "refuse"),
        ("ssh deploy@web 'mkdir -p /srv/app/new'", "allow"),
        ("ssh builder 'mkdir /srv/x'", "refuse"),
        ("ssh builder 'rm -rf /srv/x'", "refuse"),
        ("ssh builder 'ls; rm -rf /srv/x'", "refuse"),
        ("ssh root@builder 'rm -rf /srv/x'", "refuse"),
        ("ssh BUILDER 'rm -rf /srv/x'", "refuse"),
        ("ssh prod uptime", "refuse"),
        ("ssh root@prod uptime", "refuse"),
        ("/usr/bin/ssh prod uptime", "refuse"),
        ("command ssh prod uptime", "refuse"),
        ("env ssh prod uptime", "refuse"),
        ("ssh -Jprod builder uptime", "refuse"),
        ("ssh -J prod builder uptime", "refuse"),
        ("ssh -o ProxyJump=prod builder uptime", "refuse"),
        ("git clone ssh://prod/repo.git", "refuse"),
        ("scp a.txt prod:/tmp/", "refuse"),
        ("scp a.txt builder:/tmp/", "refuse"),
        ("rsync -a . builder:/app/", "refuse"),
        ("sftp builder", "refuse"),
        ("scp builder:/var/log/a.log .", "ask"),
        # Not settled: the user is asked, as for every host before.
        ("ssh other uptime", "ask"),
        ("ssh root@builder uptime", "ask"),
        ("ssh web uptime", "ask"),
        ("ssh builder", "refuse"),
        ("ssh deploy@web 'rm -rf /srv/app'", "ask"),
        ("ssh deploy@web ./deploy.sh", "ask"),
        ("ssh deploy@web 'cd /srv/app && make'", "ask"),
        ("ssh builder 'curl http://example.com'", "refuse"),
        ("ssh builder 'python3 -c \"print(1)\"'", "refuse"),
        ("ssh builder 'cat ~/.ssh/id_rsa'", "refuse"),
        ("ssh builder 'cat $(which x)'", "ask"),
        ("ssh -o ProxyCommand=evil builder uptime", "ask"),
        ("ssh -L 80:x:80 builder uptime", "ask"),
        ("ssh -p 2222 builder uptime", "ask"),
        ("ssh -F other builder uptime", "ask"),
        ("ssh builder uptime &", "ask"),
        # Reading a closed path is statically refused even in a pipeline with an allowed SSH host.
        ("cat private/plan.txt | ssh builder cat", "refuse"),
        ("ssh builder uptime; cat private/plan.txt", "refuse"),
    ],
)
def test_ssh_hosts(ssh_gate, command, expected):
    verdict = ssh_gate().check(command)
    assert verdict.decision == Decision(expected), verdict.reason
    if expected == "allow":
        assert verdict.outside and verdict.scoped


def test_a_write_over_ssh_follows_the_mode(ssh_gate):
    assert ssh_gate("ask").check("ssh deploy@web 'mkdir /srv/x'").decision == Decision.ASK


@pytest.mark.parametrize("hosts", [["a"], {"a": "yes"}, {"-oProxyCommand=x": "read"}, {1: "read"}])
def test_bad_ssh_hosts(tmp_path, ws, hosts):
    with pytest.raises(ScopeError):
        _load(tmp_path, ws, {"services": {"ssh": {"hosts": hosts}}})


def test_ssh_layers(tmp_path, ws):
    user = {
        "services": {"ssh": {"hosts": {"a": "write", "b": "read", "c": "deny"}}},
        "projects": {str(ws): {"services": {"ssh": {"hosts": {"b": "write"}}}}},
    }
    assert _load(tmp_path, ws, user).services.ssh.hosts == {"a": "write", "b": "write", "c": "deny"}
    governance = {"services": {"ssh": {"hosts": {"a": "read", "c": "write", "d": "write"}}}}
    found = _load(tmp_path, ws, user, governance).services.ssh.hosts
    assert found == {"a": "read", "c": "deny"}


def test_remote_plugin_reads_and_writes_respect_path_rules(tmp_path, ws, monkeypatch):
    monkeypatch.setattr(Gate, "_is_installed", lambda self, program: program in ("gh", "hf"))
    outside = tmp_path / "outside.txt"
    outside.write_text("external\n")
    (ws / "body.md").write_text("ok\n")
    scope = _load(
        tmp_path,
        ws,
        {
            "filesystem": {
                "deny_roots": [str(ws / "private")],
                "read_only_roots": [str(ws / "vendor")],
            },
            "services": {
                "github": {"repos": ["org/repo"], "allow_read": True, "allow_write": True},
                "huggingface": {"repos": ["org/model"], "allow_read": True, "allow_write": True},
            },
        },
    )
    gate = default_policy().orchestrator_gate(
        "accept_edits", ws, scope=scope, sandboxed=True, contained=True
    )
    # Sending a closed file via --body-file, --input, -F @FILE, or hf upload is refused.
    assert (
        gate.check("gh issue create -R org/repo --title x --body-file private/secret.txt").decision
        == Decision.REFUSE
    )
    assert (
        gate.check("gh api repos/org/repo/issues --input private/secret.txt").decision
        == Decision.REFUSE
    )
    assert (
        gate.check("gh api repos/org/repo/issues -F body=@private/secret.txt").decision
        == Decision.REFUSE
    )
    assert (
        gate.check("hf upload org/model private/secret.txt --private").decision == Decision.REFUSE
    )
    # Sending an outside file is never auto-allowed outside the sandbox.
    assert (
        gate.check(f"gh issue create -R org/repo --title x --body-file {outside}").decision
        == Decision.ASK
    )
    # Sending a normal in-workspace file stays allowed.
    assert (
        gate.check("gh issue create -R org/repo --title x --body-file body.md").decision
        == Decision.ALLOW
    )

    # `writes_here: true` into a read-only workspace is refused.
    ro_scope = _load(
        tmp_path,
        ws,
        {
            "filesystem": {"read_only_roots": [str(ws)]},
            "services": {"huggingface": {"repos": ["org/model"], "allow_read": True}},
        },
    )
    ro_gate = default_policy().orchestrator_gate(
        "accept_edits", ws, scope=ro_scope, sandboxed=True, contained=True
    )
    assert ro_gate.check("hf download org/model").decision == Decision.REFUSE


def test_shell_writes_to_missing_closed_or_readonly_paths_are_refused(tmp_path, ws):
    scope = _load(
        tmp_path,
        ws,
        {
            "filesystem": {
                "deny_roots": [str(ws / "missing_denied")],
                "read_only_roots": [str(ws / "missing_ro")],
            }
        },
    )
    gate = default_policy().orchestrator_gate(
        "accept_edits", ws, scope=scope, sandboxed=True, contained=True
    )
    assert gate.check("echo hi > missing_denied").decision == Decision.REFUSE
    assert gate.check("touch missing_denied/a").decision == Decision.REFUSE
    assert gate.check("mkdir -p missing_ro/sub").decision == Decision.REFUSE
    assert gate.check("echo hi > missing_ro/file.txt").decision == Decision.REFUSE


def test_shell_reads_of_closed_paths_and_writes_to_write_roots(tmp_path, ws):
    extra = tmp_path / "shared_writable"
    extra.mkdir()
    scope = _load(
        tmp_path,
        ws,
        {
            "filesystem": {
                "deny_roots": [str(ws / "private")],
                "write_roots": [str(ws / "private/notes"), str(extra)],
            }
        },
    )
    gate = default_policy().orchestrator_gate(
        "accept_edits", ws, scope=scope, sandboxed=True, contained=True
    )
    # Direct shell reads of closed paths are refused statically.
    assert gate.check("cat private/plan.txt").decision == Decision.REFUSE
    assert gate.check("cat < private/plan.txt").decision == Decision.REFUSE
    assert gate.check("grep secret private/plan.txt").decision == Decision.REFUSE
    # Re-opened subpath inside a closed directory is still readable.
    assert gate.check("cat private/notes/n.txt").decision == Decision.ALLOW
    # Shell writes to an outside `write_roots` directory are recognized as in-scope.
    assert gate.check(f"echo hi > {extra}/out.txt").decision == Decision.ALLOW
    assert gate.check(f"cp code/main.py {extra}/main.py").decision == Decision.ALLOW
    # Native reads on `write_roots` are also allowed without asking.
    assert gate.check_call("read_file", {"file_path": str(extra / "out.txt")}) is None
    assert gate.check_call("ls", {"path": str(extra)}) is None


def test_repositories_scope_covers_hf_and_curl_apis(tmp_path, ws, monkeypatch):
    monkeypatch.setattr(Gate, "_is_installed", lambda self, program: program in ("gh", "hf"))
    scope = _load(
        tmp_path,
        ws,
        {
            "repositories": {
                "default": "closed",
                "hosts": {
                    "github.com": {
                        "accounts": {
                            "org": {"repos": {"ro": "readonly", "rw": "durable"}},
                        }
                    },
                    "huggingface.co": {
                        "accounts": {
                            "org": {"repos": {"ro": "readonly", "rw": "durable"}},
                        }
                    },
                    "forge.example": {
                        "accounts": {
                            "team": {"repos": {"ro": "readonly"}},
                        }
                    },
                },
            }
        },
    )
    gate = default_policy().orchestrator_gate(
        "accept_edits", ws, scope=scope, sandboxed=True, contained=True
    )
    # Hugging Face CLI respects repositories scope.
    assert gate.check("hf download org/other").decision == Decision.REFUSE
    assert gate.check("hf upload org/ro file.bin --private").decision == Decision.REFUSE
    assert gate.check("hf download org/ro").decision != Decision.REFUSE
    assert gate.check("hf upload org/rw file.bin --private").decision != Decision.REFUSE
    assert gate.check("hf auth whoami").decision != Decision.REFUSE
    # curl to GitHub, Hugging Face, and Forgejo APIs respects repositories scope.
    assert (
        gate.check("curl https://api.github.com/repos/org/other/issues").decision == Decision.REFUSE
    )
    assert (
        gate.check("curl -X POST https://api.github.com/repos/org/ro/issues").decision
        == Decision.REFUSE
    )
    assert gate.check("curl https://api.github.com/repos/org/ro/issues").decision != Decision.REFUSE
    assert gate.check("curl https://api.github.com/graphql").decision == Decision.REFUSE
    assert (
        gate.check("curl https://huggingface.co/api/models/org/other").decision == Decision.REFUSE
    )
    assert (
        gate.check("curl -X POST https://huggingface.co/api/models/org/ro").decision
        == Decision.REFUSE
    )
    assert gate.check("curl https://huggingface.co/api/models/org/ro").decision != Decision.REFUSE
    assert (
        gate.check("curl https://forge.example/api/v1/repos/team/other/issues").decision
        == Decision.REFUSE
    )
    assert (
        gate.check("curl -X POST https://forge.example/api/v1/repos/team/ro/issues").decision
        == Decision.REFUSE
    )
    assert (
        gate.check("curl https://forge.example/api/v1/repos/team/ro/issues").decision
        != Decision.REFUSE
    )
