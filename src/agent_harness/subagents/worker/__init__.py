"""The worker: carries out one self-contained portion of a change, in the files it is given.

What it may write is fixed by the task: the permission gate holds the file tools to it, and the
sandbox the shell. The runtime, not the model, says which files changed and runs the check.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import replace
from pathlib import Path

from deepagents.middleware.filesystem import FilesystemMiddleware
from langchain_core.tools import BaseTool
from pydantic import BaseModel

from agent_harness.bundle import SubagentSpec
from agent_harness.contracts import (
    CheckRun,
    SubagentResult,
    WorkerSubmission,
    WorkerTask,
    WorkReport,
)
from agent_harness.permissions import Decision
from agent_harness.runtime.context import HarnessContext
from agent_harness.runtime.guard import RunTracker
from agent_harness.runtime.permissions import confined
from agent_harness.runtime.sandbox import shell_access
from agent_harness.runtime.shell import shell_backend
from agent_harness.runtime.subagent import Prepared, register, subagent_gate
from agent_harness.tools import code_search as cs
from agent_harness.tools.files import FILE_TOOLS

CHECK_SECONDS = 600
# The end of the output of a check that failed, for the orchestrator.
OUTPUT_CHARS = 2000

# Size and time of change of each file.
Snapshot = dict[str, tuple[int, int]]


def scope(workspace: Path, files: list[str]) -> tuple[str, ...]:
    """The real paths a task may write. One outside the workspace, or in `.git`, is an error."""
    root = os.path.realpath(workspace)
    out = []
    for name in files:
        path = os.path.realpath(os.path.join(root, name))
        if path != root and not path.startswith(root + os.sep):
            raise ValueError(f"`{name}` in `files` is outside the workspace")
        if ".git" in Path(os.path.relpath(path, root)).parts:
            raise ValueError(f"`{name}` in `files` belongs to git")
        out.append(path)
    return tuple(dict.fromkeys(out))


def snapshot(workspace: Path, paths: tuple[str, ...]) -> Snapshot:
    """The files at or below `paths`, without those that git ignores unless they are named."""
    root = Path(os.path.realpath(workspace))
    found = {Path(p) for p in paths if os.path.isfile(p)}
    directories = [os.path.relpath(p, root) for p in paths if os.path.isdir(p)]
    if directories:
        listed = cs._rg(root, ["--files", "--hidden", "-g", "!.git", "--", *directories])
        found |= {root / line for line in listed}
    out = {}
    for file in found:
        try:
            status = file.stat()
        except OSError:
            continue
        out[file.relative_to(root).as_posix()] = (status.st_size, status.st_mtime_ns)
    return out


def changes(before: Snapshot, after: Snapshot) -> dict[str, str]:
    """Path -> `new`, `changed` or `deleted`."""
    out = {}
    for path in sorted(before.keys() | after.keys()):
        if path not in before:
            out[path] = "new"
        elif path not in after:
            out[path] = "deleted"
        elif before[path] != after[path]:
            out[path] = "changed"
    return out


class WorkerImpl:
    writes = True
    submission = WorkerSubmission
    submit_description = (
        "Submit your final report and end the task. Call it exactly once, when the goal is "
        "reached and checked, when something outside your files blocks you, or when you are told "
        "to stop."
    )

    def scope(self, ctx: HarnessContext, task: BaseModel) -> tuple[str, ...]:
        assert isinstance(task, WorkerTask)
        return scope(ctx.cwd, [ctx.scope.checkout_path(name) for name in task.files])

    def tools(self, ctx: HarnessContext, spec: SubagentSpec, tracker: RunTracker) -> list[BaseTool]:
        files = [name for name in spec.tools if name in FILE_TOOLS]
        code = [name for name in spec.tools if name not in FILE_TOOLS]
        tools = cs.make_code_tools(ctx.cwd, code, ctx.bundle.tool_descriptions)
        # Only the tools: what else the middleware does to requests is not needed here.
        given = FilesystemMiddleware(backend=shell_backend(ctx), tools=files).tools
        return [*given, *tools]

    def prepare(
        self, ctx: HarnessContext, spec: SubagentSpec, task: BaseModel, tracker: RunTracker
    ) -> Prepared:
        assert isinstance(task, WorkerTask)
        paths = self.scope(ctx, task)
        parts = [f"Goal: {task.goal}"]
        if task.context:
            parts.append(f"Context:\n{task.context}")
        parts.append("Files you may write:\n" + "\n".join(f"- {name}" for name in task.files))
        if task.check:
            parts.append(f"Check that must pass: `{task.check}`")
        if not ctx.sandboxed:
            parts.append(
                "There is no sandbox here, so your shell only runs commands that read. Leave the "
                "check to the caller."
            )
        return Prepared(message="\n\n".join(parts), before=snapshot(ctx.cwd, paths))

    def check(self, submission: BaseModel) -> str | None:
        return None

    async def finish(
        self,
        ctx: HarnessContext,
        spec: SubagentSpec,
        task: BaseModel,
        tracker: RunTracker,
        prepared: Prepared,
    ) -> SubagentResult:
        assert isinstance(task, WorkerTask)
        paths = self.scope(ctx, task)
        submission: WorkerSubmission | None = tracker.submission
        after = await asyncio.to_thread(snapshot, ctx.cwd, paths)
        changed = changes(prepared.before, after)
        check = None
        if task.check and (changed or submission is not None):
            check = await self._run_check(ctx, spec, paths, task.check)

        details = ["Files changed:"] + [f"- {path} ({how})" for path, how in changed.items()]
        if not changed:
            details = ["No file was changed."]
        if check is not None:
            details += ["", _describe(check)]
        reason = tracker.stop_reason
        if submission is None:
            reason = reason or "the model ended without submitting a report"
            summary = f"No report was produced ({reason})."
            summary += " Its edits were kept; read them." if changed else ""
            submission = WorkerSubmission(summary=summary, not_done=["Unknown: read the diff."])
            status = "partial" if changed else "failed"
        elif reason or submission.not_done or (check is not None and check.passed is False):
            status = "partial"
        else:
            status = "ok"
        if submission.interfaces:
            details += ["", "Interfaces:"] + [f"- `{line}`" for line in submission.interfaces]
        if submission.not_done:
            details += ["", "Not done:"] + [f"- {line}" for line in submission.not_done]
        report = WorkReport(
            files_changed=changed,
            check=check,
            interfaces=submission.interfaces,
            not_done=submission.not_done,
        )
        return SubagentResult(
            subagent=spec.name,
            status=status,
            summary=submission.summary,
            details=details,
            open_questions=submission.open_questions,
            payload=report.model_dump(mode="json"),
            stop_reason=reason,
        )

    async def _run_check(
        self, ctx: HarnessContext, spec: SubagentSpec, paths: tuple[str, ...], command: str
    ) -> CheckRun:
        """Run the check as the worker could have: under its permissions, in its sandbox."""
        discovery = await asyncio.to_thread(ctx.discover_credentials)
        if not discovery.complete:
            return CheckRun(
                command=command, output="Workspace credential discovery was incomplete."
            )
        gate = replace(subagent_gate(ctx, spec.name, paths), credentials=discovery.credentials)
        verdict = gate.check(command)
        if verdict.decision != Decision.ALLOW:
            return CheckRun(command=command, output=verdict.reason)
        with shell_access(replace(confined(gate), discovery=discovery)):
            done = await shell_backend(ctx).aexecute(command, timeout=CHECK_SECONDS)
        return CheckRun(
            command=command, passed=done.exit_code == 0, output=done.output[-OUTPUT_CHARS:]
        )


def _describe(check: CheckRun) -> str:
    if check.passed is None:
        return f"Check `{check.command}`: not run. {check.output} Run it yourself."
    if check.passed:
        return f"Check `{check.command}`: passed, run by the harness after the last edit."
    return f"Check `{check.command}`: FAILED. The end of its output:\n{check.output}"


register("worker", WorkerImpl())
