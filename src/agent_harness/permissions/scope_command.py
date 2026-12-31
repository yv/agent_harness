"""CLI commands for inspecting and testing the effective permission scope (`harness scope`)."""

from __future__ import annotations

import json
import os
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Any

import yaml

from agent_harness.permissions.policy import (
    HEADLESS,
    INTERACTIVE,
    PolicyError,
    load_policy,
    user_policy_file,
)
from agent_harness.permissions.repositories import checkout_remotes
from agent_harness.permissions.scope import ScopeError, load_scope, user_scope_file
from agent_harness.runtime.toolchain import discover_toolchains


def inspect_permissions(scope_file: Path | None, container_override: dict[str, Any] | None) -> int:
    """Report the saved settings a new ACP session would load in this directory."""
    cwd = Path.cwd()
    policy = load_policy(user_policy_file())
    scope_file = scope_file if scope_file is not None else user_scope_file()
    try:
        scope = load_scope(
            cwd,
            user_file=scope_file,
            container_override=container_override,
        )
    except ScopeError as exc:
        raise PolicyError(str(exc)) from exc

    access_names = {0: "deny", 1: "read", 2: "write"}
    path_rules = scope.filesystem.rules(cwd)
    toolchain_roots: list[str] = []
    if scope.environment != "container":
        inventory = discover_toolchains(
            workspace=cwd,
            path=os.environ.get("PATH", ""),
            scope_read_roots=scope.filesystem.read_roots,
            logins=policy.tables.credentials.logins,
        )
        toolchain_roots = list(inventory.read_roots)

    print(
        json.dumps(
            {
                "environment": scope.environment,
                "scope_file": str(scope_file.absolute()),
                "governance_enforced": scope.governance_enforced,
                "sources": list(scope.sources),
                "filesystem": {
                    "read_roots": list(scope.filesystem.read_roots),
                    "write_roots": list(scope.filesystem.write_roots),
                    "read_only_roots": list(scope.filesystem.read_only_roots),
                    "deny_roots": list(scope.filesystem.deny_roots),
                    "cache_mode": scope.filesystem.cache_mode,
                    "rules": [
                        {"path": path, "access": access_names[int(access)]}
                        for path, access in path_rules.rules
                    ],
                },
                "ssh_hosts": dict(scope.services.ssh.hosts),
                "network": {
                    "mode": scope.network.mode,
                    "hosts": list(scope.network.hosts),
                    "deny_hosts": list(scope.network.deny_hosts),
                    "governance_deny_hosts": list(scope.network.governance_deny_hosts),
                    "rules": {
                        host: {k: list(v) for k, v in asdict(rule).items() if v is not None}
                        for host, rule in scope.network.rules.items()
                    },
                },
                "container": asdict(scope.container),
                "services": {
                    "kubernetes": asdict(scope.services.kubernetes),
                    "aws": asdict(scope.services.aws),
                },
                "toolchain_read_roots": toolchain_roots,
                "protected_login_paths": sorted(
                    {
                        os.path.realpath(os.path.expanduser(p))
                        for p in policy.tables.credentials.logins
                    }
                ),
                "repositories": scope.repositories,
                "repository_ceilings": scope.repository_ceilings,
                "checkout_remotes": checkout_remotes(cwd),
                "repository_services": {
                    "github": asdict(scope.services.github),
                    "huggingface": asdict(scope.services.huggingface),
                },
                "plugins": [
                    {
                        "name": plugin.name,
                        "packaged": plugin.packaged,
                        "enabled": plugin.name not in policy.disabled,
                        "programs": json.loads(plugin.raw)["programs"],
                        "login_paths": sorted({*plugin.login_files, *plugin.login_places}),
                    }
                    for plugin in policy.plugins
                ],
            }
        )
    )
    return 0


def scope_command(args: Any) -> int:
    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        print(f"harness: not a directory: {cwd}", file=sys.stderr)
        return 2

    user_file = Path(args.scope).expanduser() if args.scope else user_scope_file()
    if args.scope and not user_file.is_file():
        print(f"harness: scope file not found: {user_file}", file=sys.stderr)
        return 2

    try:
        scope = load_scope(cwd, user_file=user_file)
    except ScopeError as exc:
        raise PolicyError(str(exc)) from exc

    if args.scope_command == "show":
        policy = load_policy(user_policy_file())
        inventory = discover_toolchains(
            workspace=cwd,
            path=os.environ.get("PATH", ""),
            scope_read_roots=scope.filesystem.read_roots,
            logins=policy.tables.credentials.logins,
        )
        data = scope.to_dict()
        data["toolchains"] = inventory.to_dict()
        if args.json:
            print(json.dumps(data, indent=2))
        else:
            print(yaml.safe_dump(data, sort_keys=False).rstrip())
        return 0

    if args.scope_command == "check":
        mode = args.mode
        if mode not in INTERACTIVE + HEADLESS:
            print(f"harness: unknown mode '{mode}'", file=sys.stderr)
            return 2
        policy = load_policy(user_policy_file()) if mode in INTERACTIVE else load_policy()
        gate = policy.orchestrator_gate(
            mode,
            cwd,
            contained=True,
            sandboxed=True,
            path=os.environ.get("PATH", ""),
            scope=scope,
        )
        verdict = gate.check(args.shell_command)
        out = {
            "command": args.shell_command,
            "mode": mode,
            "decision": verdict.decision.value,
            "contained": not verdict.outside,
            "scoped": verdict.scoped,
            "reason": verdict.request_text(),
        }
        if args.json:
            print(json.dumps(out, indent=2))
        else:
            place = "outside sandbox" if verdict.outside else "sandbox"
            tag = " (scoped)" if verdict.scoped else ""
            print(f"{verdict.decision.value} [{place}{tag}]: {verdict.request_text()}")
        return 0

    return 2
