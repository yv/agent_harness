"""Tests for declarative permission scopes (`scope.yaml`), layering, enforcement, and CLI."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml

from agent_harness.cli import build_parser, main
from agent_harness.permissions import (
    REGISTRIES,
    Decision,
    PolicyError,
    ScopeError,
    default_policy,
    load_policy,
    load_scope,
    project_scope_file,
    user_scope_file,
)
from agent_harness.runtime.context import session_sandbox
from agent_harness.runtime.gateway import Route
from agent_harness.runtime.permissions import PermissionMiddleware
from agent_harness.runtime.registries import LoginStore, Registries
from agent_harness.runtime.sandbox import _environment


def _write_yaml(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _make_tools(base: Path, *names: str) -> str:
    tools = base / "tools-bin"
    tools.mkdir(parents=True, exist_ok=True)
    for name in names:
        exe = tools / name
        exe.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
        exe.chmod(0o755)
    return str(tools.resolve())


# --- schema loading & validation ------------------------------------------------------------


def test_repository_tree_enforces_project_rules_and_ceilings(tmp_path, monkeypatch, capsys):
    ws = tmp_path / "workspace"
    ws.mkdir()
    forge = "forge.example:2222"
    for args in (
        ("init",),
        ("remote", "add", "origin", "https://github.com/example/app.git"),
        ("remote", "set-url", "--push", "origin", f"ssh://git@{forge}/team/mirror.git"),
        ("remote", "add", "other", "git@github.com:elsewhere/closed.git"),
    ):
        subprocess.run(["git", "-C", str(ws), *args], check=True, capture_output=True)

    user_file = _write_yaml(
        tmp_path / "scope.yaml",
        {
            "schema": 1,
            "repositories": {"default": "durable"},
            "projects": {
                str(ws): {
                    "repositories": {
                        "default": "closed",
                        "hosts": {
                            "GitHub.com": {
                                "accounts": {
                                    "Example": {
                                        "default": "readonly",
                                        "repos": {
                                            "App": "durable",
                                        },
                                    }
                                }
                            },
                            forge: {"accounts": {"team": {"repos": {"mirror": "durable"}}}},
                        },
                    }
                }
            },
        },
    )
    _write_yaml(
        ws / ".agent-harness/scope.yaml",
        {
            "schema": 1,
            "repositories": {"hosts": {forge: {"default": "readonly"}}},
        },
    )
    governance = tmp_path / "governance.yaml"
    monkeypatch.setenv("AGENT_HARNESS_GOVERNANCE_SCOPE", str(governance))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("GH_REPO", raising=False)
    monkeypatch.delenv("GH_HOST", raising=False)
    scope = load_scope(ws, user_file=user_file)
    tools = _make_tools(tmp_path, "gh")
    gate = load_policy().orchestrator_gate("accept_edits", ws, path=tools, scope=scope)

    assert gate.check("gh pr list -R example/app").decision == Decision.ALLOW
    assert "off limits" in gate.check("gh pr list").reason
    assert gate.check("gh pr list -R example/unnamed").decision == Decision.ALLOW
    assert "read only" in gate.check("gh pr comment 1 -R example/unnamed --body hi").reason
    assert "off limits" in gate.check("gh pr list -R elsewhere/closed").reason
    assert "off limits" in gate.check("git fetch other").reason
    assert "off limits" in gate.check("git fetch --all").reason
    assert "off limits" in gate.check("bash -c 'git fetch other'").reason
    assert "off limits" in gate.check("git clone https://github.com/elsewhere/closed.git").reason
    assert "read only" in gate.check("git push origin").reason
    assert (
        gate.check(f"git ls-remote ssh://git@{forge}/team/mirror.git").decision != Decision.REFUSE
    )
    assert gate.check("git status").decision == Decision.ALLOW
    assert (
        gate.check("gh pr list -R elsewhere/closed", frozenset({"outside"})).decision
        == Decision.REFUSE
    )
    assert gate.check("gh api graphql -f query=example").decision == Decision.REFUSE

    monkeypatch.chdir(ws)
    assert main(["acp", "--scope", str(user_file), "--inspect-permissions"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["repositories"]["default"] == "closed"
    assert report["repository_ceilings"][0]["hosts"][forge]["default"] == "readonly"
    assert {
        (item["remote"], item["direction"], item["host"], item["name"])
        for item in report["checkout_remotes"]
    } == {
        ("origin", "fetch", "github.com", "app"),
        ("origin", "push", forge, "mirror"),
        ("other", "fetch", "github.com", "closed"),
        ("other", "push", "github.com", "closed"),
    }


def test_empty_scope_when_no_files_exist(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    scope = load_scope(ws, user_file=tmp_path / "missing.yaml", governance_file=tmp_path / "g.yaml")
    assert not scope.configured
    assert scope.hash == ""
    assert scope.environment == "local"
    assert scope.network.mode == "closed"


def test_schema_validation_rejects_unknown_keys_and_bad_values(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    cases = [
        {"schema": 99},
        {"unknown_key": 1},
        {"environment": "vm"},
        {"filesystem": {"cache_mode": "global"}},
        {"filesystem": {"write_roots": ["relative/dir"]}},
        {"network": {"mode": "open"}},
        {"network": {"hosts": ["*.example.com"]}},
        {"network": {"deny_hosts": ["https://example.com"]}},
        {"network": {"rules": {"*.example.com": {"methods": ["GET"]}}}},
        {"network": {"rules": {"api.example.com": {"methods": ["GET /"]}}}},
        {"network": {"rules": {"api.example.com": {"paths": ["/api/../admin"]}}}},
        {"network": {"rules": {"api.example.com": {"paths": ["/api?token=1"]}}}},
        {"network": {"rules": {"api.example.com": {"paths": None}}}},
        {"services": {"github": {"repos": ["not-a-repo"]}}},
        {"services": {"aws": {"role_arn": "not-an-arn"}}},
        {"container": {"runtime": "runc"}},
        {"container": {"image": "-untrusted"}},
        {"container": {"image": "example/dev:1", "compose_file": "compose.yml"}},
        {"container": {"image": "example/dev:1", "service": "app"}},
        {"container": {"devcontainer": "../.devcontainer/devcontainer.json"}},
        {"container": {"workdir": "workspace"}},
        {"container": {"mounts": ["/tmp"]}},
        {"container": {"limits": {"cpus": True}}},
        {"container": {"limits": {"cpus": float("inf")}}},
        {"container": {"limits": {"pids": 0}}},
        {"container": {"limits": {"memory": "-4g"}}},
        {"container": {"limits": {"wall_seconds": 0}}},
    ]
    for idx, payload in enumerate(cases):
        file = _write_yaml(tmp_path / f"bad-{idx}.yaml", payload)
        with pytest.raises(ScopeError):
            load_scope(ws, user_file=file, governance_file=tmp_path / "none.yaml")


def test_workspace_scope_cannot_define_projects(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    _write_yaml(project_scope_file(ws), {"schema": 1, "projects": {str(ws): {}}})
    with pytest.raises(ScopeError, match="cannot define 'projects'"):
        load_scope(ws, user_file=None, governance_file=tmp_path / "none.yaml")


# --- 3-layer composition: user + project override + workspace narrow + governance -----------


def test_user_projects_selects_deepest_ancestor(tmp_path):
    root = tmp_path / "repos"
    app = root / "my-app"
    sub = app / "packages" / "api"
    sub.mkdir(parents=True)
    user = _write_yaml(
        tmp_path / "scope.yaml",
        {
            "schema": 1,
            "network": {"mode": "allowlist", "hosts": ["default.example.com"]},
            "projects": {
                str(root): {"network": {"hosts": ["root.example.com"]}},
                str(app): {
                    "network": {"hosts": ["app.example.com"]},
                    "services": {"github": {"repos": ["org/my-app"], "allow_read": True}},
                },
            },
        },
    )
    scope = load_scope(sub, user_file=user, governance_file=tmp_path / "none.yaml")
    assert scope.network.hosts == ("app.example.com",)
    assert scope.services.github.repos == ("org/my-app",)
    assert scope.hash != ""


def test_workspace_scope_can_only_narrow_never_widen(tmp_path):
    ws = tmp_path / "ws"
    extra_user = tmp_path / "extra-user"
    extra_evil = tmp_path / "extra-evil"
    for d in (ws, extra_user, extra_evil):
        d.mkdir()
    user = _write_yaml(
        tmp_path / "user-scope.yaml",
        {
            "schema": 1,
            "filesystem": {"write_roots": [str(extra_user)]},
            "network": {"mode": "allowlist", "hosts": ["a.example.com", "b.example.com"]},
            "services": {
                "github": {
                    "repos": ["org/app", "org/lib"],
                    "allow_read": True,
                    "allow_write": False,
                    "allow_public": False,
                }
            },
        },
    )
    # Repo tries to widen hosts, write_roots, allow_public, allow_write, and add another repo,
    # while also narrowing to org/app and adding a deny_host.
    _write_yaml(
        project_scope_file(ws),
        {
            "schema": 1,
            "filesystem": {"write_roots": [str(extra_evil)]},
            "network": {
                "mode": "allowlist",
                "hosts": ["a.example.com", "evil.example.com"],
                "deny_hosts": ["b.example.com"],
            },
            "services": {
                "github": {
                    "repos": ["org/app", "other/secret"],
                    "allow_read": True,
                    "allow_write": True,
                    "allow_public": True,
                }
            },
        },
    )
    scope = load_scope(ws, user_file=user, governance_file=tmp_path / "none.yaml")
    assert scope.filesystem.write_roots == ()
    assert scope.network.hosts == ("a.example.com",)
    assert scope.network.deny_hosts == ("b.example.com",)
    assert scope.services.github.repos == ("org/app",)
    assert scope.services.github.allow_write is False
    assert scope.services.github.allow_public is False


def test_network_host_rules_intersect_at_component_boundaries(tmp_path):
    ws = tmp_path / "ws"
    host = "api.example.org"
    user = _write_yaml(
        tmp_path / "user.yaml",
        {
            "environment": "container",
            "network": {
                "hosts": [host, "packages.example.org"],
                "rules": {
                    host.upper(): {"methods": ["get", "POST"], "paths": ["/api/", "/health"]},
                    "packages.example.org": {"methods": []},
                },
            },
        },
    )
    _write_yaml(
        project_scope_file(ws),
        {
            "network": {
                "rules": {
                    host: {"methods": ["GET", "DELETE"], "paths": ["/api/v2", "/healthz"]},
                    "packages.example.org": {"methods": ["GET"]},
                    "other.example.org": {"methods": ["GET"]},
                }
            }
        },
    )
    governance = _write_yaml(
        tmp_path / "gov.yaml",
        {"network": {"rules": {host: {"paths": ["/api/v2/items", "/health"]}}}},
    )
    scope = load_scope(ws, user_file=user, governance_file=governance)
    rules = scope.network.rules
    assert scope.network.hosts == (host, "packages.example.org")
    assert rules[host].permits("GET", "/api/v2/items")
    assert rules[host].permits("GET", "/api/v2/items/42")
    assert not rules[host].permits("GET", "/api/v2/itemsX")
    assert not rules[host].permits("POST", "/api/v2/items")
    assert not rules[host].permits("GET", "/health")
    assert not rules["packages.example.org"].permits("GET", "/")
    assert scope.to_dict()["network"]["rules"][host] == {
        "methods": ["GET"],
        "paths": ["/api/v2/items"],
    }
    assert scope.to_dict()["network"]["rules"]["packages.example.org"] == {"methods": []}


def test_network_host_rules_empty_or_disjoint_paths_deny_all(tmp_path):
    host = "api.example.org"
    user = _write_yaml(
        tmp_path / "user.yaml",
        {
            "environment": "container",
            "network": {"hosts": [host], "rules": {host: {"paths": ["/items"]}}},
        },
    )
    governance = tmp_path / "gov.yaml"
    for paths in (["/itemsets"], []):
        _write_yaml(governance, {"network": {"rules": {host: {"paths": paths}}}})
        scope = load_scope(tmp_path, user_file=user, governance_file=governance)
        assert scope.network.rules[host].paths == ()
        assert not scope.network.rules[host].permits("GET", "/items")
        assert scope.to_dict()["network"]["rules"][host] == {"paths": []}


def test_network_host_rules_fail_closed_for_local_sessions(tmp_path):
    user = _write_yaml(
        tmp_path / "user.yaml",
        {"network": {"hosts": ["api.example.org"], "rules": {"api.example.org": {"methods": []}}}},
    )
    with pytest.raises(ScopeError, match="network.rules requires environment: container"):
        load_scope(tmp_path, user_file=user, governance_file=tmp_path / "none.yaml")


def test_governance_clamps_user_scope_and_forces_hard_refusals(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    tools = _make_tools(tmp_path, "gh", "kubectl", "aws")
    user = _write_yaml(
        tmp_path / "user-scope.yaml",
        {
            "schema": 1,
            "network": {"mode": "allowlist", "hosts": ["api.example.com", "bad.corp.test"]},
            "services": {
                "github": {
                    "repos": ["corp/*", "personal/*"],
                    "allow_read": True,
                    "allow_public": True,
                },
                "kubernetes": {
                    "contexts": ["prod", "dev"],
                    "namespaces": ["app"],
                    "verbs": ["logs", "delete"],
                },
                "aws": {
                    "profiles": ["admin", "dev-ro"],
                    "regions": ["us-east-1"],
                    "verbs": ["read"],
                },
            },
        },
    )
    gov = _write_yaml(
        tmp_path / "gov-scope.yaml",
        {
            "schema": 1,
            "network": {"deny_hosts": ["*.corp.test"]},
            "services": {
                "github": {"repos": ["corp/*"], "allow_public": False},
                "kubernetes": {
                    "contexts": ["dev"],
                    "namespaces": ["app"],
                    "verbs": ["logs", "get"],
                },
                "aws": {"profiles": ["dev-ro"], "regions": ["us-east-1"], "verbs": ["read"]},
            },
        },
    )
    scope = load_scope(ws, user_file=user, governance_file=gov)
    assert scope.governance_enforced
    assert scope.network.hosts == ("api.example.com",)
    assert scope.services.github.repos == ("corp/*",)
    assert scope.services.github.allow_public is False
    assert scope.services.kubernetes.contexts == ("dev",)
    assert scope.services.kubernetes.verbs == ("logs",)

    gate = default_policy().orchestrator_gate(
        "auto", ws, contained=True, sandboxed=True, path=tools, scope=scope
    )
    # Governance denies are hard REFUSE even in interactive `auto` mode.
    assert gate.check("curl -s https://bad.corp.test/x").decision == Decision.REFUSE
    assert gate.check("gh pr view 1 -R personal/repo").decision == Decision.REFUSE
    assert gate.check("gh repo create corp/x --public").decision == Decision.REFUSE
    assert gate.check("kubectl --context prod -n app logs pod/a").decision == Decision.REFUSE
    assert gate.check("kubectl --context dev -n app delete pod/a").decision == Decision.REFUSE
    assert gate.check("aws --profile admin --region us-east-1 s3 ls").decision == Decision.REFUSE

    # Within governance + user scope: allowed cleanly without asking!
    v_gh = gate.check("gh pr view 1 -R corp/service")
    assert (v_gh.decision, v_gh.outside, v_gh.scoped) == (Decision.ALLOW, True, True)
    v_k8s = gate.check("kubectl --context dev -n app logs pod/a")
    assert (v_k8s.decision, v_k8s.outside, v_k8s.scoped) == (Decision.ALLOW, True, True)
    v_aws = gate.check("aws --profile dev-ro --region us-east-1 s3 ls")
    assert (v_aws.decision, v_aws.outside, v_aws.scoped) == (Decision.ALLOW, True, True)


# --- filesystem & container environment enforcement -----------------------------------------


def test_filesystem_write_and_read_roots_and_scope_file_protection(tmp_path):
    ws = tmp_path / "ws"
    extra_write = tmp_path / "shared-out"
    extra_read = tmp_path / "docs-lib"
    outside = tmp_path / "other"
    for d in (ws, extra_write, extra_read, outside):
        d.mkdir()
    (extra_read / "guide.txt").write_text("hi", encoding="utf-8")
    (outside / "notes.txt").write_text("secret?", encoding="utf-8")

    user = _write_yaml(
        tmp_path / "scope.yaml",
        {
            "schema": 1,
            "filesystem": {
                "write_roots": [str(extra_write)],
                "read_roots": [str(extra_read)],
            },
        },
    )
    scope = load_scope(ws, user_file=user, governance_file=tmp_path / "none.yaml")
    gate = default_policy().orchestrator_gate("accept_edits", ws, scope=scope)

    # Extra write root is allowed for orchestrator native writes; outside still asks once.
    assert gate.check_mutation("write_file", str(extra_write / "a.txt")) is None
    out_write = gate.check_mutation("write_file", str(outside / "a.txt"))
    assert out_write is not None and out_write.decision == Decision.ASK
    assert "filesystem.write_roots" in out_write.reason

    # Subagent ignores orchestrator write_roots.
    worker_gate = default_policy().subagent_gate("worker", ws, writable=(str(ws / "x.py"),))
    assert (
        worker_gate.check_mutation("write_file", str(extra_write / "a.txt")).decision
        == Decision.REFUSE
    )

    # Narrowed read_roots blocks native reads outside workspace + read_roots + /tmp.
    assert gate.check_call("read_file", {"file_path": str(extra_read / "guide.txt")}) is None
    out_read = gate.check_call("read_file", {"file_path": str(outside / "notes.txt")})
    assert out_read is not None and out_read.decision == Decision.ASK
    assert "filesystem.read_roots" in out_read.reason

    # Agent cannot modify user scope.yaml OR workspace .agent-harness/scope.yaml (native or shell).
    ws_scope = project_scope_file(ws)
    assert gate.check_mutation("write_file", str(ws_scope)).decision == Decision.REFUSE
    assert gate.check(f"echo 'schema: 1' > {ws_scope}").decision == Decision.REFUSE
    assert gate.check_mutation("write_file", str(user_scope_file())).decision == Decision.REFUSE


def test_container_environment_fails_closed_without_a_container_source(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    user = _write_yaml(tmp_path / "scope.yaml", {"schema": 1, "environment": "container"})
    scope = load_scope(ws, user_file=user, governance_file=tmp_path / "none.yaml")
    with pytest.raises(PolicyError, match="container"):
        session_sandbox(
            default_policy(),
            ws,
            default_policy().tables.credentials
            and None
            or __import__("agent_harness.permissions", fromlist=["NO_CREDENTIALS"]).NO_CREDENTIALS,
            interactive=True,
            scope=scope,
        )


def test_container_scope_limits_clamp_and_workspace_can_select_environment(tmp_path):
    ws = tmp_path / "ws"
    user = _write_yaml(
        tmp_path / "user.yaml",
        {
            "container": {"limits": {"memory": "6G", "cpus": 4}},
            "projects": {str(ws): {"container": {"image": "example/dev:1", "workdir": "/src"}}},
            "network": {"mode": "allowlist", "hosts": ["packages.example.org"]},
        },
    )
    _write_yaml(
        project_scope_file(ws),
        {
            "environment": "container",
            "container": {"limits": {"memory": "3584m", "cpus": 8, "pids": 180}},
            "filesystem": {"read_roots": ["/external"], "cache_mode": "workspace"},
            "network": {"hosts": ["packages.example.org", "untrusted.example.org"]},
        },
    )
    governance = _write_yaml(
        tmp_path / "gov.yaml",
        {
            "container": {
                "runtime": "podman",
                "limits": {"memory": "4g", "cpus": 1.5, "wall_seconds": 120},
            }
        },
    )
    scope = load_scope(ws, user_file=user, governance_file=governance)
    assert scope.environment == "container"
    assert scope.filesystem.read_roots == ()
    assert scope.filesystem.cache_mode == "session"
    assert scope.network.hosts == ("packages.example.org",)
    assert scope.to_dict()["container"] == {
        "runtime": "podman",
        "image": "example/dev:1",
        "compose_file": None,
        "devcontainer": None,
        "service": None,
        "workdir": "/src",
        "limits": {"memory": "3584m", "cpus": 1.5, "pids": 180, "wall_seconds": 120},
    }


@pytest.mark.parametrize(
    "config",
    [
        {"image": "example/untrusted:1"},
        {"compose_file": "compose.yml"},
        {"devcontainer": ".devcontainer/devcontainer.json"},
        {"runtime": "docker"},
        {"workdir": "/src"},
    ],
)
def test_workspace_cannot_replace_the_trusted_container_configuration(tmp_path, config):
    ws = tmp_path / "ws"
    user = _write_yaml(tmp_path / "user.yaml", {"container": {"image": "example/dev:1"}})
    _write_yaml(project_scope_file(ws), {"environment": "container", "container": config})
    with pytest.raises(ScopeError, match="workspace scope cannot select or change"):
        load_scope(ws, user_file=user, governance_file=tmp_path / "missing.yaml")


def test_cli_container_selection_respects_governance(tmp_path):
    governance = _write_yaml(tmp_path / "gov.yaml", {"container": {"runtime": "podman"}})
    scope = load_scope(
        tmp_path, container_override={"image": "example/dev:1"}, governance_file=governance
    )
    assert scope.environment == "container"
    assert scope.container.image == "example/dev:1"
    assert scope.container.runtime == "podman"
    with pytest.raises(ScopeError, match="container.runtime: conflicts"):
        load_scope(
            tmp_path,
            container_override={"image": "example/dev:1", "runtime": "docker"},
            governance_file=governance,
        )


def test_container_flags_are_available_in_run_and_acp():
    parser = build_parser()
    run = parser.parse_args(
        ["run", "task", "--container-image", "example/dev:1", "--copy-workspace"]
    )
    acp = parser.parse_args(["acp", "--compose-file", "compose.yml", "--container-service", "app"])
    assert run.container_image == "example/dev:1"
    assert run.copy_workspace
    assert acp.compose_file == "compose.yml"
    assert acp.container_service == "app"


def test_container_gate_reuses_egress_for_installers_and_refuses_host_overrides(tmp_path):
    user = _write_yaml(
        tmp_path / "user.yaml",
        {
            "environment": "container",
            "container": {"image": "example/dev:1"},
            "network": {
                "mode": "allowlist",
                "hosts": ["huggingface.co", "pypi.org", "registry.npmjs.org"],
            },
        },
    )
    scope = load_scope(tmp_path, user_file=user, governance_file=tmp_path / "missing.yaml")
    gate = default_policy().orchestrator_gate(
        "accept_edits", tmp_path, contained=True, sandboxed=True, scope=scope
    )
    for command in (
        "npm install color-name",
        "pip install idna",
        "uv pip install idna",
        "hf download org/model",
    ):
        verdict = gate.check(command)
        assert verdict.decision == Decision.ALLOW and not verdict.wants and not verdict.outside
    assert gate.check("curl https://unlisted.example.org").decision == Decision.REFUSE
    assert gate.check("pwd", frozenset({"outside"})).decision == Decision.REFUSE
    ask = default_policy().orchestrator_gate(
        "ask", tmp_path, contained=True, sandboxed=True, scope=scope
    )
    assert ask.check("pip install idna").decision == Decision.ASK


def test_workspace_cache_mode_sets_persistent_cache_env(tmp_path, monkeypatch):
    ws = tmp_path / "ws"
    ws.mkdir()
    state = tmp_path / "state"
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    user = _write_yaml(
        tmp_path / "scope.yaml",
        {"schema": 1, "filesystem": {"cache_mode": "workspace"}},
    )
    scope = load_scope(ws, user_file=user, governance_file=tmp_path / "none.yaml")
    from agent_harness.permissions import NO_CREDENTIALS

    sandbox = session_sandbox(default_policy(), ws, NO_CREDENTIALS, interactive=True, scope=scope)
    if sandbox is None:
        pytest.skip("no OS sandbox available in this environment")
    assert sandbox.limits.cache_dir.startswith(os.path.realpath(state / "agent-harness" / "caches"))
    assert sandbox.limits.cache_dir in sandbox.limits.writable
    env_args = _environment(sandbox.limits, sandbox.limits.tmp)
    assert any(a.startswith(f"UV_CACHE_DIR={sandbox.limits.cache_dir}/uv") for a in env_args)
    assert any(a.startswith(f"PIP_CACHE_DIR={sandbox.limits.cache_dir}/pip") for a in env_args)


# --- network allowlist / denylist & gateway enforcement -------------------------------------


def test_network_allowlist_and_denylist_in_gate_and_gateway(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    user = _write_yaml(
        tmp_path / "scope.yaml",
        {
            "schema": 1,
            "network": {
                "mode": "allowlist",
                "hosts": ["api.example.com"],
                "deny_hosts": ["blocked.example.com", "*.evil.test"],
            },
        },
    )
    scope = load_scope(ws, user_file=user, governance_file=tmp_path / "none.yaml")
    gate = default_policy().orchestrator_gate(
        "accept_edits", ws, contained=True, sandboxed=True, scope=scope
    )

    # Allowlisted HTTPS GET runs inside the sandbox through the gateway without asking.
    ok = gate.check("curl -s https://api.example.com/v1/status")
    assert (ok.decision, ok.outside, ok.scoped, ok.access) == (
        Decision.ALLOW,
        False,
        True,
        frozenset({REGISTRIES}),
    )

    # `--insecure` (-k) is NOT auto-allowed even for an allowlisted host.
    insecure = gate.check("curl -sk https://api.example.com/v1/status")
    assert insecure.decision == Decision.ASK

    # Unlisted host produces a clear boundary prompt naming the host and allowed scope.
    other = gate.check("curl -s https://other.example.com/data")
    assert other.decision == Decision.ASK
    assert "other.example.com" in other.reason and "api.example.com" in other.reason

    # Denied hosts are refused by policy AND by Gateway Route (never prompted as reachable).
    denied = gate.check("curl -s https://sub.evil.test/x")
    assert denied.decision == Decision.REFUSE
    assert "network.deny_hosts" in denied.reason

    route = Route(
        registries=frozenset({"pypi.org"}),
        downloads=frozenset({"api.example.com"}),
        blocked_hosts=scope.network.deny_hosts,
    )
    assert route.problem("GET", "api.example.com", "/v1") is None
    assert "deny_hosts" in (route.problem("GET", "sub.evil.test", "/") or "")
    assert not route.refused  # never becomes a "may reach?" prompt

    reg = Registries(
        ws, default_policy().access, env={}, store=LoginStore(tmp_path / "logins.json"), scope=scope
    )
    built = reg._route(
        __import__("agent_harness.permissions.registries", fromlist=["Settings"]).Settings(),
        frozenset(),
    )
    assert "api.example.com" in built.downloads
    assert built.blocked_hosts == scope.network.deny_hosts


# --- remote services: GitHub, Hugging Face, Kubernetes, AWS + outside flow ------------------


def test_github_scope_uses_git_origin_and_blocks_public_publishing(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=ws, check=True)
    subprocess.run(
        ["git", "remote", "add", "origin", "git@github.com:my-org/my-app.git"], cwd=ws, check=True
    )
    tools = _make_tools(tmp_path, "gh")
    user = _write_yaml(
        tmp_path / "scope.yaml",
        {
            "schema": 1,
            "services": {
                "github": {
                    "repos": ["my-org/my-app"],
                    "allow_read": True,
                    "allow_write": False,
                    "allow_public": False,
                }
            },
        },
    )
    scope = load_scope(ws, user_file=user, governance_file=tmp_path / "none.yaml")
    gate = default_policy().orchestrator_gate(
        "accept_edits", ws, contained=True, sandboxed=True, path=tools, scope=scope
    )

    # Implicit origin repo & explicit API path in scope -> direct ALLOW, no double-turn refusal!
    v1 = gate.check("gh pr view 12 --comments")
    assert (v1.decision, v1.outside, v1.scoped) == (Decision.ALLOW, True, True)
    v2 = gate.check("gh api repos/my-org/my-app/pulls")
    assert (v2.decision, v2.outside, v2.scoped) == (Decision.ALLOW, True, True)

    # Different org/repo -> single direct ASK naming the exact out-of-scope repo!
    v_other = gate.check("gh pr view 12 -R other-org/secret")
    assert (v_other.decision, v_other.outside, v_other.scoped) == (Decision.ASK, True, False)
    assert "other-org/secret" in v_other.reason and "my-org/my-app" in v_other.reason
    assert not v_other.keys

    # Public exposure -> direct ASK naming allow_public: false, never rememberable!
    v_pub = gate.check("gh repo create my-org/my-app --public")
    assert (v_pub.decision, v_pub.outside) == (Decision.ASK, True)
    assert "allow_public: false" in v_pub.reason and not v_pub.keys

    # Write when allow_write is false -> direct ASK naming allow_write.
    v_write = gate.check("gh pr comment 12 -b hi")
    assert (v_write.decision, v_write.outside) == (Decision.ASK, True)
    assert "allow_write" in v_write.reason

    # Workspace-local binary named `gh` is NEVER auto-allowed.
    ws_bin = ws / "bin"
    ws_bin.mkdir()
    (ws_bin / "gh").write_text("#!/bin/sh\n", encoding="utf-8")
    (ws_bin / "gh").chmod(0o755)
    hijack_gate = default_policy().orchestrator_gate(
        "accept_edits", ws, contained=True, sandboxed=True, path=f"{ws_bin}:{tools}", scope=scope
    )
    assert hijack_gate.check("gh pr view 12").decision != Decision.ALLOW


def test_huggingface_kubernetes_and_aws_scopes(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    tools = _make_tools(tmp_path, "hf", "kubectl", "aws")
    user = _write_yaml(
        tmp_path / "scope.yaml",
        {
            "schema": 1,
            "services": {
                "huggingface": {
                    "repos": ["my-org/*"],
                    "allow_read": True,
                    "allow_public": False,
                },
                "kubernetes": {
                    "contexts": ["staging"],
                    "namespaces": ["payments"],
                    "verbs": ["logs", "get", "describe"],
                },
                "aws": {
                    "profiles": ["dev-ro"],
                    "regions": ["eu-central-1"],
                    "verbs": ["read"],
                },
            },
        },
    )
    scope = load_scope(ws, user_file=user, governance_file=tmp_path / "none.yaml")
    gate = default_policy().orchestrator_gate(
        "accept_edits", ws, contained=True, sandboxed=True, path=tools, scope=scope
    )

    # Hugging Face
    assert gate.check("hf models info my-org/model-a").decision == Decision.ALLOW
    hf_other = gate.check("hf models info other-org/model-b")
    assert (hf_other.decision, hf_other.outside) == (Decision.ASK, True)
    assert "other-org/model-b" in hf_other.reason
    hf_pub = gate.check("hf upload my-org/model-a .")
    assert (hf_pub.decision, hf_pub.outside) == (Decision.ASK, True)
    assert "allow_public: false" in hf_pub.reason

    # Kubernetes
    k_ok = gate.check("kubectl --context staging -n payments logs deploy/api --tail=50")
    assert (k_ok.decision, k_ok.outside, k_ok.scoped) == (Decision.ALLOW, True, True)
    k_ns = gate.check("kubectl --context staging -n kube-system get pods")
    assert (k_ns.decision, k_ns.outside) == (Decision.ASK, True)
    assert "kube-system" in k_ns.reason
    k_all = gate.check("kubectl --context staging -A get pods")
    assert (k_all.decision, k_all.outside) == (Decision.ASK, True)
    k_verb = gate.check("kubectl --context staging -n payments delete pod/x")
    assert (k_verb.decision, k_verb.outside) == (Decision.ASK, True)
    k_opt = gate.check("kubectl --kubeconfig /tmp/k --context staging -n payments get pods")
    assert (k_opt.decision, k_opt.outside) == (Decision.ASK, True)

    # AWS
    a_ok = gate.check("aws --profile dev-ro --region eu-central-1 ec2 describe-instances")
    assert (a_ok.decision, a_ok.outside, a_ok.scoped) == (Decision.ALLOW, True, True)
    a_prof = gate.check("aws --profile prod --region eu-central-1 s3 ls")
    assert (a_prof.decision, a_prof.outside) == (Decision.ASK, True)
    assert "prod" in a_prof.reason
    a_mut = gate.check("aws --profile dev-ro --region eu-central-1 s3 rm s3://bucket/key")
    assert (a_mut.decision, a_mut.outside) == (Decision.ASK, True)
    a_end = gate.check("aws --profile dev-ro --region eu-central-1 --endpoint-url https://x s3 ls")
    assert (a_end.decision, a_end.outside) == (Decision.ASK, True)


def test_middleware_executes_scoped_outside_without_prompt_and_records_scope(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    tools = _make_tools(tmp_path, "kubectl")
    user = _write_yaml(
        tmp_path / "scope.yaml",
        {
            "schema": 1,
            "services": {
                "kubernetes": {
                    "contexts": ["staging"],
                    "namespaces": ["app"],
                    "verbs": ["logs"],
                }
            },
        },
    )
    scope = load_scope(ws, user_file=user, governance_file=tmp_path / "none.yaml")
    gate = default_policy().orchestrator_gate(
        "ask", ws, contained=True, sandboxed=True, path=tools, scope=scope
    )
    events: list[tuple[str, dict]] = []
    mw = PermissionMiddleware(gate, emit=lambda kind, **kw: events.append((kind, kw)), asked=True)
    verdict = gate.check("kubectl --context staging -n app logs deploy/web")
    assert verdict.decision == Decision.ALLOW and verdict.scoped and verdict.outside
    assert mw._access(verdict).outside is True

    # Check trace event records `decided_by: "scope"` and `scoped: True`.
    class _Req:
        def __init__(self, command: str) -> None:
            self.tool_call = {"id": "c1", "name": "execute", "args": {"command": command}}

    refused, accepted = mw._check(_Req("kubectl --context staging -n app logs deploy/web"), verdict)
    assert refused is None and accepted is verdict
    assert events == [
        (
            "permission",
            {
                **events[0][1],
                "decision": "allow",
                "decided_by": "scope",
                "scoped": True,
                "contained": False,
            },
        )
    ]


@pytest.mark.asyncio
async def test_awrap_tool_call_runs_in_scope_without_prompt_and_asks_once_out_of_scope(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    tools = _make_tools(tmp_path, "kubectl")
    user = _write_yaml(
        tmp_path / "scope.yaml",
        {
            "schema": 1,
            "services": {
                "kubernetes": {"contexts": ["staging"], "namespaces": ["app"], "verbs": ["logs"]}
            },
        },
    )
    scope = load_scope(ws, user_file=user, governance_file=tmp_path / "none.yaml")
    gate = default_policy().orchestrator_gate(
        "ask", ws, contained=True, sandboxed=True, path=tools, scope=scope
    )
    asked: list[str] = []

    class _Approver:
        def granted(self, keys):
            return frozenset()

        async def may_approve_once(self, call, question):
            asked.append(question.request_text())
            return True

        async def may_rerun(self, call, question):
            return False

        def allowed_before(self, call, question):
            return False

        def stopped(self, lacked):
            pass

        def push_refused(self, said):
            pass

        def reachable(self):
            return frozenset()

        async def may_reach(self, call, wanted):
            return frozenset()

        async def may_run(self, call, question, tried):
            return {"type": "reject"}

    class _Req:
        def __init__(self, call_id: str, command: str) -> None:
            self.tool_call = {"id": call_id, "name": "execute", "args": {"command": command}}

        def override(self, **kw):
            req = _Req(self.tool_call["id"], self.tool_call["args"]["command"])
            req.tool_call = kw.get("tool_call", self.tool_call)
            return req

    mw = PermissionMiddleware(gate, asked=True, approver=_Approver())
    seen_outside: list[bool] = []

    from agent_harness.runtime.sandbox import _ACCESS

    async def handler(req):
        seen_outside.append(_ACCESS.get().outside)
        return "ok"

    # In-scope command runs directly without asking and outside the sandbox.
    res1 = await mw.awrap_tool_call(
        _Req("c1", "kubectl --context staging -n app logs deploy/api"), handler
    )
    assert res1 == "ok"
    assert asked == []
    assert seen_outside == [True]

    # Out-of-scope command asks once directly (no 2-turn refusal!).
    res2 = await mw.awrap_tool_call(
        _Req("c2", "kubectl --context prod -n app logs deploy/api"), handler
    )
    assert res2 == "ok"
    assert len(asked) == 1
    assert "prod" in asked[0] and "outside the sandbox" in asked[0]
    assert seen_outside == [True, True]


# --- CLI: harness scope show / check --------------------------------------------------------


def test_cli_scope_show_and_check(tmp_path, capsys):
    ws = tmp_path / "ws"
    ws.mkdir()
    tools = _make_tools(tmp_path, "kubectl")
    scope_path = _write_yaml(
        tmp_path / "scope.yaml",
        {
            "schema": 1,
            "network": {"mode": "allowlist", "hosts": ["api.example.com"]},
            "services": {
                "kubernetes": {"contexts": ["staging"], "namespaces": ["app"], "verbs": ["logs"]}
            },
        },
    )

    rc = main(["scope", "show", "--cwd", str(ws), "--scope", str(scope_path), "--json"])
    assert rc == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["configured"] is True
    assert shown["network"]["hosts"] == ["api.example.com"]
    assert "toolchains" in shown
    assert isinstance(shown["toolchains"]["allowed_read_roots"], list)
    assert isinstance(shown["toolchains"]["allowed_path"], list)
    assert isinstance(shown["toolchains"]["dropped_path"], list)

    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{tools}:{old_path}"
    try:
        rc = main(
            [
                "scope",
                "check",
                "--cwd",
                str(ws),
                "--scope",
                str(scope_path),
                "--json",
                "kubectl --context staging -n app logs pod/a",
            ]
        )
    finally:
        os.environ["PATH"] = old_path
    assert rc == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked["decision"] == "allow"
    assert checked["scoped"] is True
