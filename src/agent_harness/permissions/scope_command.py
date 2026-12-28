"""CLI commands for inspecting and testing the effective permission scope (`harness scope`)."""

from __future__ import annotations

import json
import os
import sys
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
from agent_harness.permissions.scope import ScopeError, load_scope, user_scope_file
from agent_harness.runtime.toolchain import discover_toolchains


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
