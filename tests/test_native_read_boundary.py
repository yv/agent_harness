"""Tests for the default native file/search read boundary (Phase 3)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import yaml

from agent_harness.permissions import (
    CredentialSources,
    Decision,
    default_policy,
    load_scope,
)
from agent_harness.runtime.permissions import PermissionMiddleware, execute_interrupts


def _write_yaml(path: Path, data: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


class _Approver:
    def __init__(self, *, allow: bool = True, on_ask=None) -> None:
        self.allow = allow
        self.on_ask = on_ask
        self.asked: list[tuple[dict, object]] = []

    def granted(self, keys):
        return frozenset()

    async def may_approve_once(self, call, question):
        self.asked.append((call, question))
        if self.on_ask is not None:
            self.on_ask()
        return self.allow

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
    def __init__(self, call_id: str, name: str, args: dict) -> None:
        self.tool_call = {"id": call_id, "name": name, "args": args}

    def override(self, **kw):
        call = kw.get("tool_call", self.tool_call)
        return _Req(call["id"], call["name"], call["args"])


def test_native_read_and_search_inside_workspace_allowed(tmp_path):
    ws = tmp_path / "ws"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "app.py").write_text("VALUE = 1\n", encoding="utf-8")

    policy = default_policy()
    gates = [
        *(policy.orchestrator_gate(m, ws) for m in ("ask", "accept_edits", "auto")),
        *(policy.orchestrator_gate(m, ws) for m in ("strict", "liberal")),
        policy.subagent_gate("worker", ws, writable=(str(ws / "src" / "app.py"),)),
        policy.subagent_gate("explorer", ws),
    ]
    calls = [
        ("read_file", {"file_path": "src/app.py"}),
        ("read_file", {"file_path": str(ws / "src" / "app.py")}),
        ("grep", {"pattern": "VALUE", "path": ".", "output_mode": "content"}),
        ("grep", {"pattern": "VALUE", "path": "src", "output_mode": "files_with_matches"}),
        ("grep", {"pattern": "VALUE", "output_mode": "files_with_matches"}),
        ("ls", {"path": "."}),
        ("ls", {"path": str(ws / "src")}),
        ("ls", {}),
        ("glob", {"pattern": "*.py", "path": "."}),
        ("glob", {"pattern": "**/*.py", "path": str(ws / "src")}),
        ("glob", {"pattern": "*.py"}),
    ]
    for gate in gates:
        for tool, args in calls:
            assert gate.check_call(tool, args) is None, (gate.setting or gate.profile, tool, args)


@pytest.mark.parametrize("mode", ["ask", "accept_edits", "auto"])
@pytest.mark.parametrize(
    ("tool", "arg_key", "extra_args"),
    [
        ("read_file", "file_path", {}),
        ("grep", "path", {"pattern": "x", "output_mode": "content"}),
        ("grep", "path", {"pattern": "x", "output_mode": "files_with_matches"}),
        ("ls", "path", {}),
        ("glob", "path", {"pattern": "*"}),
    ],
)
def test_outside_reads_ask_once_in_interactive_modes(tmp_path, mode, tool, arg_key, extra_args):
    ws = tmp_path / "ws"
    ws.mkdir()
    sibling = tmp_path / "sibling-user" / "notes.txt"
    sibling.parent.mkdir()
    sibling.write_text("hi\n", encoding="utf-8")

    gate = default_policy().orchestrator_gate(mode, ws)
    targets = [
        "/Applications/Example.app/Contents/Home/release",
        "/Users/other/project/README.md",
        str(sibling),
        "/tmp/other-session-file.txt",
    ]
    for target in targets:
        verdict = gate.check_call(tool, {arg_key: target, **extra_args})
        expected_real = os.path.realpath(target)
        assert verdict is not None
        assert verdict.decision == Decision.ASK
        assert verdict.read_target == expected_real
        assert verdict.keys == ()
        assert expected_real in verdict.reason
        assert "outside the workspace" in verdict.reason
        assert verdict.event()["target"] == expected_real


@pytest.mark.parametrize(
    ("tool", "arg_key", "extra_args"),
    [
        ("read_file", "file_path", {}),
        ("grep", "path", {"pattern": "x", "output_mode": "content"}),
        ("grep", "path", {"pattern": "x", "output_mode": "files_with_matches"}),
        ("ls", "path", {}),
        ("glob", "path", {"pattern": "*"}),
    ],
)
def test_outside_reads_refused_in_headless_and_subagent_gates(tmp_path, tool, arg_key, extra_args):
    ws = tmp_path / "ws"
    ws.mkdir()
    other_repo = tmp_path / "unrelated-repo"
    other_repo.mkdir()
    (other_repo / "file.txt").write_text("secret\n", encoding="utf-8")

    policy = default_policy()
    gates = [
        policy.orchestrator_gate("strict", ws),
        policy.orchestrator_gate("liberal", ws),
        policy.subagent_gate("worker", ws, writable=(str(ws / "a.py"),)),
        policy.subagent_gate("explorer", ws),
    ]
    targets = [
        "/Applications/Example.app/Contents/Home/release",
        "/Users/other/.ssh",
        str(other_repo / "file.txt"),
        "/tmp/other-session-file.txt",
    ]
    for gate in gates:
        for target in targets:
            verdict = gate.check_call(tool, {arg_key: target, **extra_args})
            assert verdict is not None
            assert verdict.decision == Decision.REFUSE
            assert verdict.read_target is None
            assert "outside the workspace" in verdict.reason


def test_symlink_inside_workspace_pointing_outside_is_blocked(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "data.txt"
    outside_file.write_text("private\n", encoding="utf-8")

    (ws / "file-link.txt").symlink_to(outside_file)
    (ws / "dir-link").symlink_to(outside_dir)

    interactive = default_policy().orchestrator_gate("auto", ws)
    headless = default_policy().orchestrator_gate("strict", ws)
    explorer = default_policy().subagent_gate("explorer", ws)

    for tool, args, expected in [
        ("read_file", {"file_path": "file-link.txt"}, os.path.realpath(outside_file)),
        (
            "grep",
            {"pattern": "private", "path": "dir-link", "output_mode": "files_with_matches"},
            os.path.realpath(outside_dir),
        ),
        ("ls", {"path": "dir-link"}, os.path.realpath(outside_dir)),
        ("glob", {"pattern": "*.txt", "path": "dir-link"}, os.path.realpath(outside_dir)),
    ]:
        v_ask = interactive.check_call(tool, args)
        assert v_ask is not None and v_ask.decision == Decision.ASK
        assert v_ask.read_target == expected and v_ask.keys == ()
        v_refuse = headless.check_call(tool, args)
        assert v_refuse is not None and v_refuse.decision == Decision.REFUSE

    # Subagent code-search tools also enforce the read boundary on symlinks and `..`.
    for tool, args in [
        ("read_span", {"path": "file-link.txt"}),
        ("search_text", {"path": "dir-link", "regex": "private"}),
        ("read_span", {"path": "../outside/data.txt"}),
    ]:
        verdict = explorer.check_call(tool, args)
        assert verdict is not None and verdict.decision == Decision.REFUSE


def test_allowed_read_roots_private_tmp_handoffs_and_internal_roots(tmp_path):
    ws = tmp_path / "ws"
    extra_read = tmp_path / "docs-lib"
    private_tmp = tmp_path / "session-tmp"
    handoff_dir = tmp_path / "handoffs"
    history_dir = tmp_path / "history"
    host_tmp_other = tmp_path / "other-tmp"
    for d in (ws, extra_read, private_tmp, handoff_dir, history_dir, host_tmp_other):
        d.mkdir()
    (extra_read / "guide.md").write_text("doc\n", encoding="utf-8")
    (private_tmp / "scratch.txt").write_text("tmp\n", encoding="utf-8")
    (history_dir / "turn1.json").write_text("{}\n", encoding="utf-8")
    (host_tmp_other / "other.txt").write_text("nope\n", encoding="utf-8")

    scope_file = _write_yaml(
        tmp_path / "scope.yaml",
        {"schema": 1, "filesystem": {"read_roots": [str(extra_read)]}},
    )
    scope = load_scope(ws, user_file=scope_file, governance_file=tmp_path / "none.yaml")
    gate = default_policy().orchestrator_gate(
        "ask",
        ws,
        scope=scope,
        private_tmp=str(private_tmp),
        internal_read_roots=(str(handoff_dir), str(history_dir)),
    )

    for tool, args in [
        ("read_file", {"file_path": str(extra_read / "guide.md")}),
        ("ls", {"path": str(extra_read)}),
        ("glob", {"pattern": "*.md", "path": str(extra_read)}),
        ("grep", {"pattern": "doc", "path": str(extra_read), "output_mode": "content"}),
        ("read_file", {"file_path": str(private_tmp / "scratch.txt")}),
        ("ls", {"path": str(private_tmp)}),
        ("read_file", {"file_path": "/handoffs/h_12345.json"}),
        ("ls", {"path": "/handoffs"}),
        ("glob", {"pattern": "*.json", "path": "/handoffs"}),
        ("read_file", {"file_path": str(history_dir / "turn1.json")}),
    ]:
        assert gate.check_call(tool, args) is None, (tool, args)

    # Path traversal out of virtual /handoffs/ must NOT bypass the boundary.
    traversal = gate.check_call("read_file", {"file_path": "/handoffs/../etc/passwd"})
    assert traversal is not None and traversal.decision == Decision.ASK

    # Broad host /tmp and unrelated directories remain blocked and name read_roots.
    for blocked in ("/tmp/host-file.txt", str(host_tmp_other / "other.txt")):
        verdict = gate.check_call("read_file", {"file_path": blocked})
        assert verdict is not None and verdict.decision == Decision.ASK
        assert "filesystem.read_roots" in verdict.reason
        assert verdict.read_target == os.path.realpath(blocked)

    # Subagent gate also respects scope.filesystem.read_roots and private_tmp.
    worker = default_policy().subagent_gate(
        "worker",
        ws,
        writable=(str(ws / "a.py"),),
        private_tmp=str(private_tmp),
        scope=scope,
    )
    assert worker.check_call("read_file", {"file_path": str(extra_read / "guide.md")}) is None
    assert worker.check_call("read_file", {"file_path": str(private_tmp / "scratch.txt")}) is None
    assert (
        worker.check_call("read_file", {"file_path": "/tmp/host-file.txt"}).decision
        == Decision.REFUSE
    )


def test_ls_and_glob_inside_workspace_with_dotenv_allowed_without_credential_walk(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    env_file = ws / ".env"
    env_file.write_text("SECRET_KEY=hunter2\n", encoding="utf-8")
    sources = CredentialSources((str(env_file.resolve()),))

    for mode in ("ask", "accept_edits", "auto", "strict", "liberal"):
        gate = default_policy().orchestrator_gate(mode, ws, credentials=sources)
        assert gate.credential_scope("ls", {"path": "."}) == ()
        assert gate.credential_scope("glob", {"path": ".", "pattern": "*"}) == ()
        assert gate.check_call("ls", {"path": "."}) is None
        assert gate.check_call("glob", {"path": ".", "pattern": "*"}) is None
        # Reading `.env` directly or grepping content still flags credential exposure.
        v_read = gate.check_call("read_file", {"file_path": str(env_file)})
        assert v_read is not None and "exposes credentials" in v_read.reason
        v_grep = gate.check_call(
            "grep", {"pattern": "SECRET_KEY", "path": ".", "output_mode": "content"}
        )
        assert v_grep is not None and ".env" in v_grep.reason


def test_execute_interrupts_defers_read_target_to_middleware(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("hi\n", encoding="utf-8")
    gate = default_policy().orchestrator_gate("ask", ws)

    interrupts = execute_interrupts(
        lambda call: gate.check_call(call["name"], call.get("args") or {}),
        ask_for_edits=lambda: True,
    )
    assert {"ls", "glob", "grep", "read_file"} <= set(interrupts)
    for tool, args in [
        ("read_file", {"file_path": str(outside)}),
        ("ls", {"path": str(tmp_path)}),
        ("glob", {"pattern": "*", "path": str(tmp_path)}),
        ("grep", {"pattern": "hi", "path": str(tmp_path), "output_mode": "files_with_matches"}),
    ]:
        assert interrupts[tool]["when"](_Req("c1", tool, args)) is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("read_file", {"file_path": "{file}"}),
        ("ls", {"path": "{dir}"}),
        ("glob", {"pattern": "*.txt", "path": "{dir}"}),
        ("grep", {"pattern": "hi", "path": "{dir}", "output_mode": "files_with_matches"}),
    ],
)
async def test_middleware_one_time_read_approval_and_decline_and_headless(tmp_path, tool, args):
    ws = tmp_path / "ws"
    ws.mkdir()
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "note.txt"
    outside_file.write_text("hi\n", encoding="utf-8")
    call_args = {
        k: v.format(file=str(outside_file), dir=str(outside_dir)) if isinstance(v, str) else v
        for k, v in args.items()
    }

    # 1. Interactive: approved once -> executes and records permission event with target.
    events: list[tuple[str, dict]] = []
    approver = _Approver(allow=True)
    gate = default_policy().orchestrator_gate("auto", ws)
    mw = PermissionMiddleware(
        gate,
        emit=lambda kind, **kw: events.append((kind, kw)),
        asked=True,
        approver=approver,
    )
    ran: list[dict] = []

    async def handler(req):
        ran.append(req.tool_call)
        return "ok"

    result = await mw.awrap_tool_call(_Req("c1", tool, call_args), handler)
    assert result == "ok"
    assert len(ran) == 1
    assert len(approver.asked) == 1
    assert approver.asked[0][1].read_target is not None
    assert approver.asked[0][1].keys == ()
    assert events and events[0][0] == "permission"
    assert events[0][1]["decision"] == "allow"
    assert events[0][1]["decided_by"] == "user"
    assert events[0][1]["target"] == approver.asked[0][1].read_target

    # 2. Interactive: declined -> refuses without executing handler.
    approver_no = _Approver(allow=False)
    mw_no = PermissionMiddleware(gate, asked=True, approver=approver_no)
    ran_no: list[dict] = []

    async def handler_no(req):
        ran_no.append(req.tool_call)
        return "ok"

    declined = await mw_no.awrap_tool_call(_Req("c2", tool, call_args), handler_no)
    assert declined.status == "error"
    assert "declined this out-of-scope read" in declined.text
    assert ran_no == []
    assert len(approver_no.asked) == 1

    # 3. Headless: refuses directly without calling approver or handler.
    headless_approver = _Approver(allow=True)
    headless_gate = default_policy().orchestrator_gate("strict", ws)
    mw_headless = PermissionMiddleware(headless_gate, asked=False, approver=headless_approver)
    ran_headless: list[dict] = []

    async def handler_headless(req):
        ran_headless.append(req.tool_call)
        return "ok"

    refused = await mw_headless.awrap_tool_call(_Req("c3", tool, call_args), handler_headless)
    assert refused.status == "error"
    assert "outside the workspace" in refused.text
    assert ran_headless == []
    assert headless_approver.asked == []


@pytest.mark.asyncio
async def test_middleware_refuses_if_read_symlink_retargeted_during_approval(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    first = tmp_path / "first.txt"
    second = tmp_path / "second.txt"
    first.write_text("first\n", encoding="utf-8")
    second.write_text("second\n", encoding="utf-8")
    link = ws / "alias.txt"
    link.symlink_to(first)

    def retarget():
        link.unlink()
        link.symlink_to(second)

    gate = default_policy().orchestrator_gate("auto", ws)
    mw = PermissionMiddleware(gate, asked=True, approver=_Approver(allow=True, on_ask=retarget))
    ran: list[dict] = []

    async def handler(req):
        ran.append(req.tool_call)
        return "ok"

    res = await mw.awrap_tool_call(_Req("c1", "read_file", {"file_path": "alias.txt"}), handler)
    assert res.status == "error"
    assert "changed during approval" in res.text
    assert ran == []


def test_native_reads_allow_write_roots_and_discovered_toolchain_roots(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    writable_ext = tmp_path / "shared_writable"
    writable_ext.mkdir()
    (writable_ext / "note.txt").write_text("ok\n", encoding="utf-8")
    toolchain = tmp_path / "toolchain"
    toolchain.mkdir()
    (toolchain / "stdlib.py").write_text("x = 1\n", encoding="utf-8")
    user_scope = _write_yaml(
        tmp_path / "scope.yaml",
        {"schema": 1, "filesystem": {"write_roots": [str(writable_ext)]}},
    )
    scope = load_scope(ws, user_file=user_scope, include_workspace_file=False)
    policy = default_policy()
    gates = [
        policy.orchestrator_gate("ask", ws, scope=scope, toolchain_read_roots=(str(toolchain),)),
        policy.orchestrator_gate("strict", ws, scope=scope, toolchain_read_roots=(str(toolchain),)),
        policy.subagent_gate("explorer", ws, scope=scope, toolchain_read_roots=(str(toolchain),)),
    ]
    for gate in gates:
        assert gate.check_call("read_file", {"file_path": str(writable_ext / "note.txt")}) is None
        assert gate.check_call("ls", {"path": str(writable_ext)}) is None
        assert gate.check_call("read_file", {"file_path": str(toolchain / "stdlib.py")}) is None
        assert gate.check_call("ls", {"path": str(toolchain)}) is None
