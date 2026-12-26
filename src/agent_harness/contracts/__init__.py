"""Typed tasks and results exchanged between the orchestrator and subagents.

These are the stable interface of the harness. Bundles refer to them by name; changing a
contract is a code change.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Evidence(Contract):
    """A span of code backing a claim."""

    path: str = Field(description="File path relative to the workspace root")
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    symbol: str | None = Field(default=None, description="Enclosing function or class, if known")
    snippet: str | None = None
    why: str = Field(description="What this span shows")


class Usage(Contract):
    """Tokens, cost and effort of one agent run, including everything it delegated."""

    input: int = 0
    output: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cost_usd: float = 0.0
    unpriced_calls: int = Field(
        default=0, description="Paid calls whose cost is unknown and not in cost_usd"
    )
    llm_calls: int = 0
    tool_calls: int = 0
    wall_ms: int = 0

    def add(self, other: Usage) -> None:
        for name in ("input", "output", "cache_read", "cache_write", "unpriced_calls"):
            setattr(self, name, getattr(self, name) + getattr(other, name))
        self.cost_usd += other.cost_usd
        self.llm_calls += other.llm_calls
        self.tool_calls += other.tool_calls

    @property
    def tokens(self) -> int:
        return self.input + self.output

    @property
    def uncached_tokens(self) -> int:
        """Without the input that the provider read from its cache."""
        return max(self.input - self.cache_read, 0) + self.output


class SubagentResult(Contract):
    """What every subagent returns. `usage` and `handoff_id` are filled by the runtime."""

    subagent: str
    status: Literal["ok", "partial", "failed"]
    summary: str
    # Lines that the orchestrator reads after the summary, written by the runtime.
    details: list[str] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    open_questions: list[str] = Field(default_factory=list)
    payload: dict[str, Any] | None = None
    stop_reason: str | None = Field(
        default=None, description="Why the run ended early, when status is not ok"
    )
    usage: Usage = Field(default_factory=Usage)
    handoff_id: str = ""


# Explorer ---------------------------------------------------------------------------------

ExplorerKind = Literal["locate", "explain", "impact", "edit_localization"]
LocationRole = Literal["definition", "usage", "edit_site", "test", "config", "other"]


class ExplorerTask(Contract):
    """One self-contained question about the repository."""

    question: str = Field(
        min_length=8,
        description=(
            "The question, self-contained: the explorer sees nothing else, so include every "
            "name, path and error message that could help."
        ),
    )
    kind: ExplorerKind = Field(
        default="locate",
        description=(
            "locate: where something is. explain: how something works. impact: what a change "
            "would affect. edit_localization: where to edit to fix an issue or add a feature."
        ),
    )
    paths: list[str] = Field(default_factory=list, description="Files or directories to start from")
    symbols: list[str] = Field(
        default_factory=list, description="Known class, function or variable names"
    )
    stacktrace: str | None = Field(default=None, description="Stack trace or failing test output")
    max_locations: int = Field(default=8, ge=1, le=20)


class Location(Evidence):
    role: LocationRole = "other"
    rank: int = Field(default=0, description="1 is the most relevant; assigned by the runtime")


class ExplorationReport(Contract):
    answer: str
    locations: list[Location] = Field(default_factory=list)
    confidence: Literal["low", "medium", "high"] = "medium"
    strategies_used: list[str] = Field(default_factory=list)
    not_found: list[str] = Field(default_factory=list)
    dropped_locations: list[str] = Field(
        default_factory=list,
        description="Locations the model cited that failed the evidence check, with the reason",
    )


class SubmittedLocation(Contract):
    """A location as the model writes it, before the runtime checks and ranks it."""

    path: str = Field(description="File path relative to the workspace root")
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    role: LocationRole = Field(
        default="other",
        description="definition, usage, edit_site (code that must change), test, config or other",
    )
    symbol: str | None = Field(default=None, description="Enclosing function or class name")
    why: str = Field(description="One sentence: what this span shows")


class ExplorerSubmission(Contract):
    """Arguments of the explorer's `submit_report` tool."""

    answer: str = Field(description="Two to six sentences answering the question")
    locations: list[SubmittedLocation] = Field(
        default_factory=list,
        description="Spans you read that support the answer, most relevant first",
    )
    confidence: Literal["low", "medium", "high"] = "medium"
    not_found: list[str] = Field(
        default_factory=list, description="Things you looked for and could not find"
    )
    open_questions: list[str] = Field(
        default_factory=list, description="What remains uncertain and would need checking"
    )
    nothing_found: bool = Field(
        default=False,
        description="Set to true only if no code relevant to the question exists in the repository",
    )


# Worker -----------------------------------------------------------------------------------


class WorkerTask(Contract):
    """One self-contained portion of a change."""

    goal: str = Field(
        min_length=8,
        description=(
            "What to achieve, self-contained: the worker sees nothing of this conversation. Any "
            "kind of change."
        ),
    )
    context: str = Field(
        default="",
        description=(
            "What the worker has to know: decisions already made, names and signatures that "
            "other code relies on, spans to start from as path:start-end."
        ),
    )
    files: list[str] = Field(
        min_length=1,
        description=(
            "The files it may write, new ones included, relative to the workspace. A directory "
            "stands for everything in it. All else is read-only to it, also for the check: add "
            "the directory that a build writes to."
        ),
    )
    check: str | None = Field(
        default=None,
        description=(
            "A shell command that passes when the portion is done, such as the tests for it. "
            "It runs without a network."
        ),
    )


class CheckRun(Contract):
    command: str
    passed: bool | None = Field(default=None, description="None if the check could not be run")
    output: str = Field(default="", description="The end of its output, or why it was not run")


class WorkReport(Contract):
    files_changed: dict[str, Literal["new", "changed", "deleted"]] = Field(default_factory=dict)
    check: CheckRun | None = None
    interfaces: list[str] = Field(default_factory=list)
    not_done: list[str] = Field(default_factory=list)


class WorkerSubmission(Contract):
    """Arguments of the worker's `submit_report` tool."""

    summary: str = Field(description="What was done and what the caller has to know to go on")
    interfaces: list[str] = Field(
        default_factory=list,
        description="Signatures added or changed that code elsewhere will use, with their module",
    )
    not_done: list[str] = Field(
        default_factory=list, description="Parts of the goal that are not done"
    )
    open_questions: list[str] = Field(
        default_factory=list, description="What the caller has to decide or change elsewhere"
    )


CONTRACTS: dict[str, type[Contract]] = {
    cls.__name__: cls
    for cls in (
        ExplorerTask,
        ExplorationReport,
        ExplorerSubmission,
        WorkerTask,
        WorkReport,
        WorkerSubmission,
    )
}
