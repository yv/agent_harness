"""Localization suite: does the explorer find the code a reference patch changes?

Each task is a SWE-bench Verified issue. The explorer gets the issue text and the repository
at the base commit and is asked where an edit should go. Its cited locations are compared
with the files, functions and lines the reference patch touches. A container is optional.
"""

from __future__ import annotations

import asyncio
import re
import statistics
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import AbstractAsyncContextManager, contextmanager
from pathlib import Path
from typing import Any

from agent_harness.contracts import ExplorerTask, SubagentResult
from agent_harness.eval import swebench
from agent_harness.eval.swebench import Gold, Instance
from agent_harness.eval.workspace import task_resource
from agent_harness.headless import run_explorer
from agent_harness.runtime import HarnessContext
from agent_harness.trace.show import read_events

SPLITS = Path(__file__).resolve().parents[1] / "splits"
MAX_ISSUE_CHARS = 12000
_TRACEBACK = re.compile(r"Traceback \(most recent call last\):\n(?:.*\n?){1,60}")

HEADLINE = (
    "file_recall@1",
    "file_recall@3",
    "file_recall@5",
    "file_all",
    "func_recall",
    "line_recall",
)
CATEGORIES = {
    "ok": "every changed file and function was cited",
    "wrong_function": "right files, but a changed function was not cited",
    "missed_file": "some changed files cited, others missed",
    "wrong_file": "no changed file was cited",
    "no_report": "the explorer returned no locations",
    "no_gold": "the patch only adds new files; not scored",
    "infrastructure": "the task could not be run",
}


def score(gold: Gold, locations: list[dict[str, Any]]) -> dict[str, float | None]:
    """Compare cited locations with the reference patch. `None` means not applicable."""
    if not gold.files:
        return dict.fromkeys((*HEADLINE, "cited_lines"), None)
    files: list[str] = []
    for location in locations:
        if location["path"] not in files:
            files.append(location["path"])
    wanted = set(gold.files)
    metrics: dict[str, float | None] = {
        f"file_recall@{k}": len(wanted & set(files[:k])) / len(wanted) for k in (1, 3, 5)
    }
    metrics["file_all"] = float(wanted <= set(files))

    def covered(file: str, start: int, end: int) -> bool:
        return any(
            loc["path"] == file and loc["start_line"] <= end and start <= loc["end_line"]
            for loc in locations
        )

    metrics["func_recall"] = (
        sum(covered(f, s, e) for f, _, s, e in gold.functions) / len(gold.functions)
        if gold.functions
        else None
    )
    total = sum(len(lines) for lines in gold.lines.values())
    hit = sum(covered(f, n, n) for f, lines in gold.lines.items() for n in lines)
    metrics["line_recall"] = hit / total if total else None
    metrics["cited_lines"] = float(
        sum(loc["end_line"] - loc["start_line"] + 1 for loc in locations)
    )
    return metrics


def categorize(result: SubagentResult | None, metrics: dict[str, float | None]) -> str:
    if result is None:
        return "infrastructure"
    if metrics["file_all"] is None:
        return "no_gold"
    if not result.evidence:
        return "no_report"
    if metrics["file_recall@5"] == 0 and metrics["file_all"] == 0:
        return "wrong_file"
    if metrics["file_all"] < 1:
        return "missed_file"
    if metrics["func_recall"] is not None and metrics["func_recall"] < 1:
        return "wrong_function"
    return "ok"


def issue_task(instance: Instance) -> ExplorerTask:
    issue = instance.problem_statement.strip()[:MAX_ISSUE_CHARS]
    trace = _TRACEBACK.search(issue)
    return ExplorerTask(
        question=(
            "Find the code that has to change to resolve the issue below. Cite the functions "
            "or blocks that need editing as `edit_site`.\n\n--- ISSUE ---\n" + issue
        ),
        kind="edit_localization",
        stacktrace=trace.group(0) if trace else None,
        max_locations=8,
    )


def _mean(values: list[float | None]) -> float | None:
    present = [v for v in values if v is not None]
    return round(statistics.fmean(present), 4) if present else None


class LocSuite:
    name = "loc"

    def __init__(
        self,
        instances: dict[str, Instance] | None = None,
        checkout: Callable[[Instance], Path] = swebench.checkout,
        release: Callable[[Instance], None] | None = None,
    ) -> None:
        self._instances = instances
        self._checkout = checkout
        self._release = release

    @property
    def instances(self) -> dict[str, Instance]:
        if self._instances is None:
            self._instances = swebench.load_instances()
        return self._instances

    def task_ids(self, split: str) -> list[str]:
        file = SPLITS / f"loc-{split}.txt"
        return [
            line.strip()
            for line in file.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ]

    @contextmanager
    def checkout(self, instance: Instance) -> Iterator[Path]:
        tree = self._checkout(instance)
        try:
            yield tree
        finally:
            if self._release is not None:
                self._release(instance)
            elif self._checkout is swebench.checkout:
                swebench.release(instance, tree)

    async def run_task(
        self,
        task_id: str,
        repeat: int,
        make_ctx: Callable[[Path], AbstractAsyncContextManager[HarnessContext]],
        directory: Path,
    ) -> dict[str, Any]:
        instance = self.instances[task_id]
        base: dict[str, Any] = {"task_id": task_id, "repeat": repeat, "repo": instance.repo}
        try:
            async with task_resource(self.checkout(instance)) as tree, make_ctx(tree) as ctx:
                gold = await asyncio.to_thread(swebench.gold_locations, instance.patch, ctx.cwd)
                ctx.handoff_dir = directory
                result, _ = await run_explorer(
                    ctx, issue_task(instance), directory=directory, task_id=task_id, repeat=repeat
                )
        except Exception as exc:  # noqa: BLE001 - one bad task must not stop the run
            return {**base, "category": "infrastructure", "error": repr(exc), "metrics": {}}

        locations = (result.payload or {}).get("locations", [])
        metrics = score(gold, locations)
        events = read_events(directory)
        return {
            **base,
            "category": categorize(result, metrics),
            "status": result.status,
            "stop_reason": result.stop_reason,
            "metrics": metrics,
            "gold": {
                "files": list(gold.files),
                "functions": [f"{f}::{q}" for f, q, _, _ in gold.functions],
            },
            "predicted": [
                f"{loc['path']}:{loc['start_line']}-{loc['end_line']}"
                + (f" ({loc['symbol']})" if loc.get("symbol") else "")
                for loc in locations
            ],
            "strategies": (result.payload or {}).get("strategies_used", []),
            "dropped_locations": len((result.payload or {}).get("dropped_locations", [])),
            "repairs": sum(e["type"] == "contract_repair" for e in events),
            "loop_guard": sum(e["type"] == "loop_guard" for e in events),
            "usage": result.usage.model_dump(),
            "summary": result.summary,
        }

    def aggregate(self, results: list[dict[str, Any]]) -> dict[str, Any]:
        scored = [r for r in results if r["category"] not in ("infrastructure", "no_gold")]

        def block(rows: list[dict[str, Any]]) -> dict[str, Any]:
            out: dict[str, Any] = {"tasks": len(rows)}
            for metric in (*HEADLINE, "cited_lines"):
                out[metric] = _mean([r["metrics"].get(metric) for r in rows])
            for key in ("llm_calls", "tool_calls", "input", "output", "cost_usd", "wall_ms"):
                out[f"mean_{key}"] = _mean([float(r["usage"][key]) for r in rows])
            return out

        overall = block(scored)
        overall["total_cost_usd"] = round(sum(r["usage"]["cost_usd"] for r in scored), 4)
        overall["unpriced_calls"] = sum(r["usage"]["unpriced_calls"] for r in scored)
        overall["categories"] = dict(Counter(r["category"] for r in results).most_common())
        overall["status"] = dict(Counter(r.get("status", "error") for r in results).most_common())
        overall["repairs"] = sum(r.get("repairs", 0) for r in scored)
        overall["loop_guard"] = sum(r.get("loop_guard", 0) for r in scored)
        overall["dropped_locations"] = sum(r.get("dropped_locations", 0) for r in scored)

        repeats = sorted({r["repeat"] for r in scored})
        spread = {}
        if len(repeats) > 1:
            for metric in HEADLINE:
                per_repeat = [
                    _mean([r["metrics"].get(metric) for r in scored if r["repeat"] == n])
                    for n in repeats
                ]
                values = [v for v in per_repeat if v is not None]
                if len(values) > 1:
                    spread[metric] = {
                        "per_repeat": values,
                        "min": min(values),
                        "max": max(values),
                        "stdev": round(statistics.stdev(values), 4),
                    }
        by_repo = {
            repo: block([r for r in scored if r["repo"] == repo])
            for repo in sorted({r["repo"] for r in scored})
        }
        return {"overall": overall, "spread": spread, "by_repo": by_repo}

    def summary(self, results: list[dict[str, Any]], scores: dict[str, Any]) -> str:
        overall = scores["overall"]
        lines = ["# Localization results", ""]
        lines.append(f"Scored tasks: {overall['tasks']} of {len(results)} run.")
        lines += ["", "| Metric | Mean |", "|---|---|"]
        for metric in HEADLINE:
            value = overall[metric]
            extra = ""
            if metric in scores["spread"]:
                s = scores["spread"][metric]
                extra = f" (per repeat {s['min']:.3f}–{s['max']:.3f}, sd {s['stdev']:.3f})"
            lines.append(f"| {metric} | {'-' if value is None else f'{value:.3f}'}{extra} |")
        lines += [
            "",
            f"Cost: ${overall['total_cost_usd']:.4f} total, "
            f"${(overall['mean_cost_usd'] or 0):.4f} per task"
            + (
                f" ({overall['unpriced_calls']} calls unpriced)"
                if overall["unpriced_calls"]
                else ""
            )
            + f". Mean model calls {overall['mean_llm_calls']}, tool calls "
            f"{overall['mean_tool_calls']}, wall {(overall['mean_wall_ms'] or 0) / 1000:.1f}s.",
            (
                f"Guard events: {overall['repairs']} report repairs, {overall['loop_guard']} loop "
                f"guard, {overall['dropped_locations']} cited locations dropped as unread."
            ),
            "",
            "## Outcomes",
            "",
            "| Category | Tasks | Meaning |",
            "|---|---|---|",
        ]
        for category, count in overall["categories"].items():
            lines.append(f"| {category} | {count} | {CATEGORIES[category]} |")

        lines += [
            "",
            "## By repository",
            "",
            "| Repository | Tasks | file@1 | file@5 | func | $/task |",
            "|---|---|---|---|---|---|",
        ]
        for repo, block in scores["by_repo"].items():
            cells = [block["file_recall@1"], block["file_recall@5"], block["func_recall"]]
            shown = " | ".join("-" if c is None else f"{c:.2f}" for c in cells)
            lines.append(
                f"| {repo} | {block['tasks']} | {shown} | {(block['mean_cost_usd'] or 0):.4f} |"
            )

        for category in (
            "no_report",
            "wrong_file",
            "missed_file",
            "wrong_function",
            "infrastructure",
        ):
            rows = [r for r in results if r["category"] == category]
            if not rows:
                continue
            lines += ["", f"## {category}: {CATEGORIES[category]}", ""]
            for r in rows:
                name = r["task_id"] + (f" (repeat {r['repeat']})" if r["repeat"] else "")
                if category == "infrastructure":
                    lines.append(f"- **{name}**: {r.get('error', '')[:200]}")
                    continue
                reason = f"; stopped: {r['stop_reason']}" if r.get("stop_reason") else ""
                lines.append(f"- **{name}** ({r['status']}{reason})")
                lines.append(f"  - gold: {', '.join(r['gold']['functions'] or r['gold']['files'])}")
                lines.append(f"  - cited: {', '.join(r['predicted'][:6]) or 'nothing'}")
        return "\n".join(lines) + "\n"
