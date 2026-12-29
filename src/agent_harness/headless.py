"""Run the harness without a client: one task, result on stdout, trace on disk."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import uuid
from contextlib import ExitStack
from pathlib import Path
from typing import Any

from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import MemorySaver

from agent_harness.acp.server import base_meta
from agent_harness.bundle import Bundle
from agent_harness.capabilities import McpConnections, load_capabilities
from agent_harness.contracts import CONTRACTS, ExplorerTask, SubagentResult
from agent_harness.models import ModelSet, exa_key
from agent_harness.permissions import (
    CredentialSources,
    PolicyError,
    Scope,
    ScopeError,
    default_policy,
    load_scope,
    user_scope_file,
)
from agent_harness.permissions.secrets import CredentialFilter
from agent_harness.runtime import (
    HarnessContext,
    build_orchestrator,
    render_handoff,
    run_subagent,
    session_registries,
    session_sandbox,
    workspace_credentials,
)
from agent_harness.runtime.container import ContainerBackend
from agent_harness.runtime.context import session_toolchains
from agent_harness.runtime.secrets import learn_credentials
from agent_harness.runtime.subagent import IMPLS
from agent_harness.trace import TraceRecorder, git_commit, state_dir
from agent_harness.trace.show import read_events, total_usage


def new_session(
    ctx: HarnessContext, kind: str, *, directory: Path | None = None, **meta: Any
) -> tuple[str, dict[str, Any]]:
    """Open a trace for a headless run; returns the session id and the run config."""
    session_id = uuid.uuid4().hex
    assert ctx.recorder is not None
    ctx.recorder.open_session(
        session_id,
        {
            "kind": kind,
            "cwd": str(ctx.cwd),
            "workspace_commit": git_commit(ctx.cwd),
            "profile": ctx.models.profile.name,
            "models": ctx.models.describe(),
            "policy_hash": ctx.policy.hash,
            **({"scope_hash": ctx.scope.hash} if ctx.scope.configured else {}),
            **({"scope_sources": list(ctx.scope.sources)} if ctx.scope.sources else {}),
            "web": ctx.exa_key is not None,
            "capabilities": ctx.capabilities.describe(),
            **meta,
        },
        directory=directory,
    )
    return session_id, {"configurable": {"thread_id": session_id}, "callbacks": [ctx.recorder]}


async def run_explorer(
    ctx: HarnessContext, task: ExplorerTask, **session: Any
) -> tuple[SubagentResult, str]:
    """Run the explorer alone on one task, with its own trace session."""
    session_id, config = new_session(ctx, "subagent:explorer", **session)
    result = await run_subagent(ctx, "explorer", task, config=config)
    return result, session_id


def headless_permissions(
    requested: str | None, *, sandboxed: bool, no_sandbox: bool
) -> tuple[str | None, str | None]:
    """The permissions setting of a run without a user, or the reason it cannot start.

    `liberal` lets commands run that the policy cannot classify, so it is only offered
    inside a sandbox. Without one the run stops unless `--no-sandbox` says to go on, and
    then it is `strict`.
    """
    if sandboxed and not no_sandbox:
        return requested or "liberal", None
    if not no_sandbox:
        return None, (
            "no sandbox works on this machine (macOS: sandbox-exec; Linux: bwrap with user "
            "namespaces), and a run without one is not started by default. Pass --no-sandbox "
            "to run on your own files under `strict` permissions: commands the policy cannot "
            "classify and destructive commands are refused."
        )
    if requested == "liberal":
        return None, "`--permissions liberal` is not offered without a sandbox"
    return "strict", None


async def run_orchestrator(ctx: HarnessContext, text: str) -> tuple[str, str]:
    """One user turn through the orchestrator. Returns its final text and the session id.

    Nothing is asked: `ctx.permissions` decides what runs.
    """
    assert ctx.permissions is not None
    sandbox = ctx.sandbox
    stamp = {"sandbox": sandbox.name, "network": sandbox.limits.network} if sandbox else {}
    session_id, config = new_session(
        ctx, "headless", permissions=ctx.permissions, **{"sandbox": False, **stamp}
    )
    if ctx.secrets is not None and (kinds := ctx.secrets.kinds(text)):
        print(f"harness: replaced a credential in the task ({', '.join(kinds)})", file=sys.stderr)
        text = ctx.secrets.clean(text)
    graph = build_orchestrator(ctx, checkpointer=MemorySaver())
    ctx.emit("user_message", agent="orchestrator", thread_id=session_id, text=text)
    state = await graph.ainvoke({"messages": [HumanMessage(content=text)]}, config)
    snapshot = await graph.aget_state(config)
    final = state["messages"][-1].text if state.get("messages") else ""
    if snapshot.next:
        final += "\n\n[Stopped: the next step needs approval, which a headless run cannot give.]"
    ctx.emit("turn_end", agent="orchestrator", thread_id=session_id)
    return final, session_id


def find_handoff(reference: str) -> Path | None:
    """A stored handoff from a path or an id, looked up in the default handoff directory."""
    as_path = Path(reference).expanduser()
    if as_path.is_file():
        return as_path
    candidate = state_dir() / "handoffs" / f"{reference.removesuffix('.json')}.json"
    return candidate if candidate.is_file() else None


def _filter(recorder: TraceRecorder, credentials: CredentialSources) -> CredentialFilter:
    """The filter for one run, also in use for its trace."""
    secrets = CredentialFilter(default_policy().tables.credentials)
    learn_credentials(secrets, default_policy(), credentials)
    recorder.clean = secrets.clean_tree
    return secrets


async def _add_capabilities(ctx: HarnessContext, connections: McpConnections) -> None:
    ctx.capabilities = await load_capabilities(ctx.bundle, connections, ctx.cwd)
    for problem in ctx.capabilities.problems:
        print(f"harness: {problem}", file=sys.stderr)


async def replay_command(bundle: Bundle, args: Any, role_models: dict[str, str]) -> int:
    """Run a subagent again, live, on a recorded task: the way to try a changed bundle or
    model on a real past input."""
    file = find_handoff(args.handoff)
    if file is None:
        print(f"harness: no handoff '{args.handoff}'", file=sys.stderr)
        return 1
    recorded = json.loads(file.read_text(encoding="utf-8"))
    name = recorded.get("subagent", "explorer")
    if name not in bundle.subagents:
        print(f"harness: this bundle has no subagent '{name}'", file=sys.stderr)
        return 2
    if IMPLS[name].writes:
        print(f"harness: '{name}' edits files, so its runs cannot be replayed", file=sys.stderr)
        return 2
    cwd = Path(args.cwd or recorded.get("cwd") or ".").expanduser().resolve()
    if not cwd.is_dir():
        print(f"harness: workspace {cwd} no longer exists; pass --cwd", file=sys.stderr)
        return 2
    models = ModelSet(bundle, bundle.profile(args.profile), role_models=role_models)
    missing = models.missing_api_keys()
    if missing:
        print(f"harness: {' and '.join(missing)} not set", file=sys.stderr)
        return 2
    task = CONTRACTS[bundle.subagents[name].input].model_validate(recorded["task"])
    recorder = TraceRecorder(prices=bundle.prices, base_meta=base_meta(bundle))
    ctx = HarnessContext(
        bundle=bundle,
        models=models,
        cwd=cwd,
        recorder=recorder,
        secrets=_filter(recorder, workspace_credentials(default_policy(), cwd)),
        exa_key=exa_key(),
    )
    connections = McpConnections()
    try:
        await _add_capabilities(ctx, connections)
        session_id, config = new_session(ctx, f"replay:{name}", replay_of=file.stem)
        result = await run_subagent(ctx, name, task, config=config)
        directory = recorder.directory(session_id)
    finally:
        await connections.close()
        recorder.close()
    print(result.model_dump_json(indent=2) if args.json else render_handoff(result))
    before = recorded["result"]
    print(
        f"\n[was: {before['status']}, {len(before.get('evidence') or [])} locations, "
        f"${before['usage']['cost_usd']:.4f} | now: {result.status}, {len(result.evidence)} "
        f"locations, ${result.usage.cost_usd:.4f}; trace: {directory}]",
        file=sys.stderr,
    )
    return 0


async def run_command(bundle: Bundle, args: Any, role_models: dict[str, str]) -> int:
    text = args.task
    if text.startswith("@"):
        text = Path(text[1:]).expanduser().read_text(encoding="utf-8")
    models = ModelSet(bundle, bundle.profile(args.profile), role_models=role_models)
    missing = models.missing_api_keys()
    if missing:
        print(f"harness: {' and '.join(missing)} not set", file=sys.stderr)
        return 2
    cwd = Path(args.cwd).expanduser().resolve()
    if not cwd.is_dir():
        print(f"harness: not a directory: {cwd}", file=sys.stderr)
        return 2

    scope_arg = getattr(args, "scope", None)
    try:
        scope = load_scope(
            cwd,
            user_file=Path(scope_arg).expanduser() if scope_arg else user_scope_file(),
            container_override=getattr(args, "container_override", None),
        )
    except ScopeError as exc:
        raise PolicyError(str(exc)) from exc

    if scope.environment == "container" and args.no_sandbox:
        raise PolicyError("container scope requires a sandbox")
    with ExitStack() as resources:
        if getattr(args, "copy_workspace", False):
            if scope.environment != "container" or not scope.container.image:
                raise PolicyError("--copy-workspace requires an explicit container image")
            from agent_harness.eval.workspace import copy_workspace

            temporary = Path(
                resources.enter_context(tempfile.TemporaryDirectory(prefix="harness-workspace-"))
            )
            copied = temporary / "workspace"
            copy_workspace(cwd, copied)
            cwd = copied
        return await _run_workspace(bundle, args, text, models, cwd, scope, resources)


async def _run_workspace(
    bundle: Bundle,
    args: Any,
    text: str,
    models: ModelSet,
    cwd: Path,
    scope: Scope,
    resources: ExitStack,
) -> int:
    permissions = None
    credentials = workspace_credentials(default_policy(), cwd)
    sandbox = None
    registries = None
    filtered_path = ""
    if not args.subagent or scope.environment == "container":
        if scope.environment != "container":
            toolchains = session_toolchains(
                default_policy(), cwd, path=os.environ.get("PATH", ""), scope=scope
            )
            filtered_path = toolchains.filtered_path_str
        else:
            toolchains = None
        if not args.no_sandbox:
            sandbox = session_sandbox(
                default_policy(),
                cwd,
                credentials,
                interactive=False,
                network=args.network,
                path=filtered_path,
                scope=scope,
                toolchains=toolchains,
            )
            if isinstance(sandbox, ContainerBackend):
                resources.callback(sandbox.close)
                workspace_view = (
                    "a disposable checkout copy"
                    if getattr(args, "copy_workspace", False)
                    else "the live checkout"
                )
                print(f"harness: running in a container with {workspace_view}", file=sys.stderr)
            elif sandbox is not None and scope.network.mode == "allowlist" and scope.network.hosts:
                registries = session_registries(default_policy(), cwd, os.environ, scope=scope)
                resources.callback(registries.gateway.close)
    if not args.subagent:
        permissions, problem = headless_permissions(
            args.permissions, sandboxed=sandbox is not None, no_sandbox=args.no_sandbox
        )
        if problem:
            print(f"harness: {problem}", file=sys.stderr)
            return 2

    recorder = TraceRecorder(prices=bundle.prices, base_meta=base_meta(bundle))
    ctx = HarnessContext(
        bundle=bundle,
        models=models,
        cwd=cwd,
        recorder=recorder,
        scope=scope,
        secrets=_filter(recorder, credentials),
        permissions=permissions,
        credentials=credentials,
        sandbox=sandbox,
        registries=registries,
        exa_key=exa_key(),
        path=filtered_path,
    )
    connections = McpConnections()
    try:
        await _add_capabilities(ctx, connections)
        if args.subagent:
            if args.subagent != "explorer":
                print(f"harness: unknown subagent '{args.subagent}'", file=sys.stderr)
                return 2
            result, session_id = await run_explorer(
                ctx, ExplorerTask(question=text, kind=args.kind)
            )
            print(result.model_dump_json(indent=2) if args.json else render_handoff(result))
        else:
            final, session_id = await run_orchestrator(ctx, text)
            print(json.dumps({"final": final}) if args.json else final)
        directory = recorder.directory(session_id)
    finally:
        await connections.close()
        recorder.close()
    usage = total_usage(read_events(directory))
    print(
        f"\n[{usage.llm_calls} model calls, {usage.input + usage.output} tokens, "
        f"${usage.cost_usd:.4f}; trace: {directory}]",
        file=sys.stderr,
    )
    return 0
