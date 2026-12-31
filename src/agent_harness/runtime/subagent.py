"""Run a subagent on a typed task and return a validated, stored result.

A subagent is described by a `SubagentSpec` from the bundle plus a `SubagentImpl` in code.
The impl supplies the tools, turns the task into the first message, and turns what the
model submitted into the result. Everything else (the model loop, budget, loop guard, repair,
usage, storage, trace events) is the same for every subagent and lives here.
"""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import time
import uuid
from contextlib import nullcontext
from dataclasses import dataclass, field
from typing import Annotated, Any, Protocol

from langchain.agents import create_agent
from langchain_core.messages import HumanMessage
from langchain_core.tools import BaseTool, InjectedToolCallId, StructuredTool
from langgraph.constants import TAG_NOSTREAM
from pydantic import BaseModel

from agent_harness.bundle import SubagentSpec, render
from agent_harness.contracts import CONTRACTS, SubagentResult
from agent_harness.models import context_size
from agent_harness.permissions import EXECUTE, Gate
from agent_harness.runtime.context import HarnessContext, current_thread_id
from agent_harness.runtime.guard import GuardMiddleware, RunTracker
from agent_harness.runtime.instructions import project_instructions
from agent_harness.runtime.observer import AgentRun, ObserverMiddleware
from agent_harness.runtime.permissions import PermissionMiddleware
from agent_harness.runtime.sandbox import companion_services, shell_tmpdir
from agent_harness.runtime.secrets import CredentialMiddleware
from agent_harness.runtime.web import web_tools
from agent_harness.tools import code_search
from agent_harness.trace import AGENT_KEY, HANDOFF_KEY, MODEL_KEY

SUBMIT_TOOL = "submit_report"


@dataclass
class Prepared:
    """The first message for the model, and what was decided while preparing it."""

    message: str
    notes: dict[str, Any] = field(default_factory=dict)
    # What `finish` compares with; not in the trace.
    before: Any = None


class SubagentImpl(Protocol):
    """The code-side half of a subagent."""

    # Whether it changes the workspace. Only one such run goes on at a time.
    writes: bool
    submission: type[BaseModel]
    submit_description: str

    def scope(self, ctx: HarnessContext, task: BaseModel) -> tuple[str, ...] | None:
        """The real paths that a run on this task may write; None if it does not write."""

    def tools(self, ctx: HarnessContext, spec: SubagentSpec, tracker: RunTracker) -> list[BaseTool]:
        """Tools for one run. They report what they showed through the tracker."""

    def prepare(
        self, ctx: HarnessContext, spec: SubagentSpec, task: BaseModel, tracker: RunTracker
    ) -> Prepared:
        """Build the task message. May run deterministic searches first. Runs in a thread."""

    def check(self, submission: BaseModel) -> str | None:
        """A reason to send a well-formed submission back to the model, or None to accept."""

    def finish(
        self,
        ctx: HarnessContext,
        spec: SubagentSpec,
        task: BaseModel,
        tracker: RunTracker,
        prepared: Prepared,
    ) -> SubagentResult:
        """Build the result from `tracker.submission`, or a fallback when there is none. Runs in
        a thread, or is awaited if it is a coroutine function."""


IMPLS: dict[str, SubagentImpl] = {}


def register(name: str, impl: SubagentImpl) -> None:
    IMPLS[name] = impl


def subagent_gate(ctx: HarnessContext, name: str, writable: tuple[str, ...] | None) -> Gate:
    """The permissions of a subagent. It is never asked for: its shell profile allows or refuses."""
    return ctx.policy.subagent_gate(
        name,
        ctx.cwd,
        liberal=ctx.permissions == "liberal",
        credentials=ctx.credentials,
        sandboxed=ctx.sandboxed,
        writable=writable,
        private_tmp=ctx.sandbox.limits.tmp if ctx.sandbox else "",
        shell_tmpdir=shell_tmpdir(ctx.sandbox),
        toolchain_read_roots=ctx.sandbox.limits.read_roots if ctx.sandbox else (),
        services=companion_services(ctx.sandbox),
        scope=ctx.scope,
    )


def _submit_tool(impl: SubagentImpl, tracker: RunTracker) -> BaseTool:
    def submit(**kwargs: Any) -> str:
        submission = impl.submission.model_validate(kwargs)
        problem = impl.check(submission)
        if problem:
            # Not stored, so the guard counts this as a failed attempt and allows one repair.
            return f"Not accepted: {problem}"
        tracker.submission = submission
        return "Report submitted."

    return StructuredTool.from_function(
        submit,
        name=SUBMIT_TOOL,
        description=impl.submit_description,
        args_schema=impl.submission,
    )


async def run_subagent(
    ctx: HarnessContext,
    name: str,
    task: BaseModel,
    *,
    config: dict[str, Any] | None = None,
    tool_call_id: str | None = None,
) -> SubagentResult:
    """Run subagent `name` on `task`. Never raises for model or tool failures.

    Inside a running graph the trace and callbacks are inherited. For a direct call, pass
    `config` with `configurable.thread_id` and the recorder in `callbacks`. `tool_call_id` is
    the call of the orchestrator that this run answers.
    """
    with code_search.path_rules(ctx.scope.filesystem.rules(ctx.cwd)):
        return await _run_subagent(ctx, name, task, config, tool_call_id)


async def _run_subagent(
    ctx: HarnessContext,
    name: str,
    task: BaseModel,
    config: dict[str, Any] | None,
    tool_call_id: str | None,
) -> SubagentResult:
    spec = ctx.bundle.subagents[name]
    impl = IMPLS[name]
    expected = CONTRACTS[spec.input]
    if not isinstance(task, expected):
        raise TypeError(f"subagent '{name}' takes {expected.__name__}, got {type(task).__name__}")

    handoff_id = "h_" + uuid.uuid4().hex[:10]
    thread_id = (config or {}).get("configurable", {}).get("thread_id") or current_thread_id()
    tracker = RunTracker()
    started = time.monotonic()
    model_spec = ctx.models.spec(spec.name)

    def emit(kind: str, **payload: Any) -> None:
        ctx.emit(kind, agent=name, handoff_id=handoff_id, thread_id=thread_id, **payload)

    emit("handoff_in", subagent=name, task=task, model=model_spec, cwd=str(ctx.cwd))
    prepared = Prepared(message="")
    observer = ctx.observer
    run = AgentRun(
        agent=name,
        session_id=thread_id or "",
        handoff_id=handoff_id,
        tool_call_id=tool_call_id,
        description=spec.description,
        task=str(getattr(task, "question", None) or getattr(task, "goal", "")),
    )
    if observer is not None:
        await observer.subagent_started(run)
    try:
        prepared = await asyncio.to_thread(impl.prepare, ctx, spec, task, tracker)
        emit("prepared", notes=prepared.notes, message=prepared.message)
        model = ctx.models.resolve(spec.name)
        run = dataclasses.replace(run, context_size=context_size(model))
        if observer is not None:
            await observer.subagent_prompted(run, prepared.message)
        budget = spec.budget
        if ctx.permissions is not None:
            budget = dataclasses.replace(budget, max_cost_usd=None)  # as for the orchestrator
        guard = GuardMiddleware(
            tracker,
            budget=budget,
            repeat_limit=spec.repeat_limit,
            max_result_chars=ctx.bundle.tool_result_max_chars,
            price=ctx.bundle.prices.get(model_spec),
            final_tool=SUBMIT_TOOL,
            emit=emit,
            compaction=ctx.models.compaction(spec.name, spec.compaction, model),
            reminder=spec.compaction_texts.report,
        )
        # Without a shell profile it has no shell at all.
        gate = subagent_gate(ctx, name, impl.scope(ctx, task))
        tools = impl.tools(ctx, spec, tracker)
        if gate.profile == "none":
            tools = [tool for tool in tools if tool.name != EXECUTE]
        # Nobody is asked about a subagent's calls, so it only gets MCP tools that read.
        tools += ctx.capability_tools(spec.uses, read_only=True)
        middleware = [
            guard,
            PermissionMiddleware(gate, emit=emit, discover=ctx.discover_credentials),
        ]
        if ctx.secrets is not None:
            middleware.insert(1, CredentialMiddleware(ctx.secrets))
        if observer is not None:
            middleware.insert(0, ObserverMiddleware(observer, run))
        prompt = render(spec.prompt, cwd=ctx.scope.shown_path(ctx.cwd, ctx.cwd))
        if spec.project_instructions:
            rules = project_instructions(spec.project_instructions, ctx.cwd, gate)
            prompt = "\n\n".join(part for part in (prompt, rules) if part)
        graph = create_agent(
            model,
            tools=[*tools, *web_tools(ctx, tracker, emit), _submit_tool(impl, tracker)],
            system_prompt=prompt,
            middleware=middleware,
            # A subagent run is one unit; its state is not checkpointed with the session.
            checkpointer=False,
            name=name,
        )
        run_config: dict[str, Any] = {
            **(config or {}),
            "metadata": {
                **(config or {}).get("metadata", {}),
                AGENT_KEY: name,
                HANDOFF_KEY: handoff_id,
                MODEL_KEY: model_spec,
            },
            # What a subagent writes is not part of the reply that the parent graph streams.
            # A front end gets it from the observer, which knows whose it is.
            "tags": [*(config or {}).get("tags", []), TAG_NOSTREAM],
            "recursion_limit": spec.budget.max_steps * 2 + 20,
            "run_name": name,
        }
        if thread_id:
            run_config["metadata"]["thread_id"] = thread_id
        await graph.ainvoke({"messages": [HumanMessage(content=prepared.message)]}, run_config)
        if inspect.iscoroutinefunction(impl.finish):
            result = await impl.finish(ctx, spec, task, tracker, prepared)
        else:
            result = await asyncio.to_thread(impl.finish, ctx, spec, task, tracker, prepared)
    except asyncio.CancelledError:
        if observer is not None:
            await observer.subagent_ended(run, None)
        raise
    except Exception as exc:  # noqa: BLE001 - a failing subagent must not take the parent down
        emit("error", error=repr(exc))
        result = SubagentResult(
            subagent=name,
            status="failed",
            summary=f"The {name} subagent failed: {type(exc).__name__}: {str(exc)[:300]}",
            stop_reason="error",
        )

    result.subagent = name
    result.handoff_id = handoff_id
    result.usage = tracker.usage.model_copy()
    result.usage.wall_ms = int((time.monotonic() - started) * 1000)
    if result.stop_reason is None and result.status != "ok":
        result.stop_reason = tracker.stop_reason
    if len(result.summary) > spec.summary_max_chars:
        result.summary = result.summary[: spec.summary_max_chars - 1].rstrip() + "…"

    ctx.handoff_dir.mkdir(parents=True, exist_ok=True)
    stored: dict[str, Any] = {
        "subagent": name,
        "cwd": str(ctx.cwd),
        "bundle_hash": ctx.bundle.hash,
        "model": model_spec,
        "task": task.model_dump(mode="json"),
        "result": result.model_dump(mode="json"),
    }
    if ctx.secrets is not None:
        # The runtime reads parts of the result from files itself, such as snippets.
        stored = ctx.secrets.clean_tree(stored)
    (ctx.handoff_dir / f"{handoff_id}.json").write_text(
        json.dumps(stored, indent=2), encoding="utf-8"
    )
    emit("handoff_out", subagent=name, result=result)
    if observer is not None:
        await observer.subagent_ended(run, result)
    return result


def render_handoff(result: SubagentResult) -> str:
    """The compact form of a result that the orchestrator reads."""
    lines = [f"[{result.subagent}] status: {result.status}"]
    if result.stop_reason and result.status != "ok":
        lines[0] += f" ({result.stop_reason})"
    lines += ["", result.summary]
    if result.details:
        lines += ["", *result.details]
    if result.evidence:
        lines += ["", "Evidence:"]
        for item in result.evidence:
            symbol = f" ({item.symbol})" if item.symbol else ""
            lines.append(f"- {item.path}:{item.start_line}-{item.end_line}{symbol} — {item.why}")
    if result.open_questions:
        lines += ["", "Open questions:"] + [f"- {q}" for q in result.open_questions]
    lines += ["", f"Full result: /handoffs/{result.handoff_id}.json"]
    return "\n".join(lines)


def delegation_tool(
    ctx: HarnessContext, spec: SubagentSpec, parent: RunTracker | None = None
) -> BaseTool:
    """The orchestrator's tool for one subagent. Its arguments are the subagent's task."""
    contract = CONTRACTS[spec.input]
    # Calls of one step run at the same time; two that write take turns.
    turn = asyncio.Lock() if IMPLS[spec.name].writes else nullcontext()

    async def delegate(tool_call_id: Annotated[str, InjectedToolCallId], **kwargs: Any) -> str:
        task = contract.model_validate(kwargs)
        async with turn:
            result = await run_subagent(ctx, spec.name, task, tool_call_id=tool_call_id)
        if parent is not None:
            # A turn's budget covers what it delegated.
            tool_calls = parent.usage.tool_calls
            llm_calls = parent.usage.llm_calls
            parent.usage.add(result.usage)
            parent.usage.tool_calls, parent.usage.llm_calls = tool_calls, llm_calls
        return render_handoff(result)

    return StructuredTool.from_function(
        coroutine=delegate,
        name=spec.name,
        description=spec.description,
        args_schema=contract,
    )
