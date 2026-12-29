"""The explorer: answers one question about a codebase with search tools and a cheap model."""

from __future__ import annotations

from pathlib import Path

from langchain_core.tools import BaseTool
from pydantic import BaseModel

from agent_harness.bundle import SubagentSpec
from agent_harness.contracts import (
    ExplorationReport,
    ExplorerSubmission,
    ExplorerTask,
    Location,
    SubagentResult,
)
from agent_harness.runtime.context import HarnessContext
from agent_harness.runtime.guard import RunTracker
from agent_harness.runtime.subagent import Prepared, register
from agent_harness.subagents.explorer.prepass import PREPASSES, Collector, conditions
from agent_harness.tools import code_search as cs


def choose_strategies(spec: SubagentSpec, held: set[str]) -> tuple[str, ...]:
    """The first strategy rule whose condition holds."""
    for rule in spec.strategy_rules:
        if rule.when is None or rule.when in held:
            return rule.use
    return ()


class ExplorerImpl:
    writes = False
    submission = ExplorerSubmission
    submit_description = (
        "Submit your final report and end the task. Call it exactly once, when you have read "
        "the code that answers the question or when you are told to stop."
    )

    def scope(self, ctx: HarnessContext, task: BaseModel) -> tuple[str, ...] | None:
        return None

    def tools(self, ctx: HarnessContext, spec: SubagentSpec, tracker: RunTracker) -> list[BaseTool]:
        tools = []
        for name in spec.tools:
            read = name == "read_span"
            tools += cs.make_code_tools(
                ctx.cwd,
                [name],
                ctx.bundle.tool_descriptions,
                on_spans=lambda spans, read=read: tracker.note_spans(spans, read=read),
            )
        return tools

    def prepare(
        self, ctx: HarnessContext, spec: SubagentSpec, task: BaseModel, tracker: RunTracker
    ) -> Prepared:
        assert isinstance(task, ExplorerTask)
        root = Path(ctx.cwd).resolve()
        strategies = choose_strategies(spec, conditions(root, task))
        collector = Collector(root)
        for strategy in strategies:
            PREPASSES.get(strategy, lambda c, t: None)(collector, task)
        tracker.note_spans(collector.spans)

        parts = [f"Question: {task.question}", f"Kind: {task.kind}"]
        if task.symbols:
            parts.append(f"Known symbols: {', '.join(task.symbols)}")
        if task.paths:
            parts.append(f"Start from: {', '.join(task.paths)}")
        if task.stacktrace:
            parts.append(f"Stack trace or test output:\n{task.stacktrace[-4000:]}")
        parts.append(f"Return at most {task.max_locations} locations.")
        for strategy in strategies:
            parts.append(f"## Strategy: {strategy}\n{spec.strategies[strategy].strip()}")
        if collector.sections:
            parts.append("## Results of searches already run\n" + "\n\n".join(collector.sections))
        return Prepared(
            message="\n\n".join(parts),
            notes={"strategies": list(strategies), "prepass_sections": len(collector.sections)},
        )

    def check(self, submission: BaseModel) -> str | None:
        assert isinstance(submission, ExplorerSubmission)
        if not submission.locations and not submission.nothing_found:
            return (
                "`locations` is empty. List the spans you read that support the answer, each "
                "with path, start_line, end_line and why; naming them in `answer` is not "
                "enough. If nothing relevant exists, set `nothing_found` to true."
            )
        return None

    def finish(
        self,
        ctx: HarnessContext,
        spec: SubagentSpec,
        task: BaseModel,
        tracker: RunTracker,
        prepared: Prepared,
    ) -> SubagentResult:
        assert isinstance(task, ExplorerTask)
        root = Path(ctx.cwd).resolve()
        strategies = list(prepared.notes.get("strategies", []))
        submission: ExplorerSubmission | None = tracker.submission

        if submission is None:
            return self._fallback(root, task, tracker, strategies)

        locations: list[Location] = []
        dropped: list[str] = []
        for cited in submission.locations:
            label = f"{cited.path}:{cited.start_line}-{cited.end_line}"
            path = ctx.scope.checkout_path(cited.path).lstrip("./")
            file = root / path
            if not file.is_file():
                dropped.append(f"{label}: no such file")
                continue
            start, end = sorted((cited.start_line, cited.end_line))
            length = _line_count(file)
            if start > length:
                dropped.append(f"{label}: the file has {length} lines")
                continue
            end = min(end, length)
            if spec.evidence_check and not tracker.saw(path, start, end):
                dropped.append(f"{label}: never shown by a tool")
                continue
            locations.append(
                Location(
                    path=path,
                    start_line=start,
                    end_line=end,
                    symbol=cited.symbol or _symbol_at(file, start, end),
                    why=cited.why,
                    role=cited.role,
                )
            )
        locations = locations[: task.max_locations]
        for rank, location in enumerate(locations, start=1):
            location.rank = rank

        report = ExplorationReport(
            answer=submission.answer,
            locations=locations,
            confidence=submission.confidence,
            strategies_used=strategies,
            not_found=submission.not_found,
            dropped_locations=dropped,
        )
        open_questions = list(submission.open_questions)
        if dropped:
            open_questions.append(
                f"{len(dropped)} cited location(s) were discarded because the explorer had not "
                "read them."
            )
        return SubagentResult(
            subagent=spec.name,
            # A report submitted only because the run was being stopped is incomplete.
            status="partial" if tracker.stop_reason else "ok",
            summary=submission.answer,
            evidence=list(locations),
            open_questions=open_questions,
            payload=report.model_dump(mode="json"),
        )

    def _fallback(
        self, root: Path, task: ExplorerTask, tracker: RunTracker, strategies: list[str]
    ) -> SubagentResult:
        """No report was submitted: hand back the spans that were read, most recent first."""
        reason = tracker.stop_reason or "the model ended without submitting a report"
        spans: list[cs.Span] = []
        for span in reversed(tracker.reads):
            if span not in spans:
                spans.append(span)
        locations = [
            Location(
                path=path,
                start_line=start,
                end_line=end,
                symbol=_symbol_at(root / path, start, end),
                why="Read by the explorer before it stopped; relevance not assessed.",
                rank=rank,
            )
            for rank, (path, start, end) in enumerate(spans[: task.max_locations], start=1)
        ]
        answer = f"No report was produced ({reason}). " + (
            "The spans below are what the explorer had read."
            if locations
            else "Nothing had been read."
        )
        report = ExplorationReport(
            answer=answer, locations=locations, confidence="low", strategies_used=strategies
        )
        return SubagentResult(
            subagent="explorer",
            status="partial" if locations else "failed",
            summary=answer,
            evidence=list(locations),
            open_questions=["The question was not answered."],
            payload=report.model_dump(mode="json"),
            stop_reason=reason,
        )


def _line_count(file: Path) -> int:
    with file.open("rb") as handle:
        return sum(1 for _ in handle) or 1


def _symbol_at(file: Path, start: int, end: int) -> str | None:
    lang = cs.language_of(file)
    if lang not in cs.DEFINITION_KINDS:
        return None
    try:
        defs = cs.definitions(cs._source(file), lang)
    except cs.ToolInputError:
        return None
    enclosing = cs.enclosing_definition(defs, start, end)
    return enclosing.qualified if enclosing else None


register("explorer", ExplorerImpl())
