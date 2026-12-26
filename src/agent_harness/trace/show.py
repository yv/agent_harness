"""Read recorded sessions back: `harness trace list` and `harness trace show`."""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from agent_harness.contracts import Usage
from agent_harness.trace.recorder import BILLED, state_dir


def sessions_root() -> Path:
    return state_dir() / "sessions"


def read_events(directory: Path) -> list[dict[str, Any]]:
    file = directory / "events.jsonl"
    if not file.is_file():
        return []
    events = []
    with file.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if line:
                events.append(json.loads(line))
    return events


def read_meta(directory: Path) -> dict[str, Any]:
    file = directory / "meta.json"
    return json.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}


def find_session(reference: str) -> Path | None:
    """A session directory from a path, an id or a unique prefix of an id."""
    as_path = Path(reference).expanduser()
    if (as_path / "events.jsonl").is_file():
        return as_path
    root = sessions_root()
    if not root.is_dir():
        return None
    matches = [d for d in root.iterdir() if d.is_dir() and d.name.startswith(reference)]
    return matches[0] if len(matches) == 1 else None


def usage_by_run(events: list[dict[str, Any]]) -> dict[tuple[str, str | None], dict[str, Any]]:
    """Per agent run: model usage, tool calls, model name and wall time."""
    runs: dict[tuple[str, str | None], dict[str, Any]] = {}
    for event in events:
        key = (event.get("agent") or "unknown", event.get("handoff_id"))
        run = runs.setdefault(key, {"usage": Usage(), "model": None, "first": event["ts"]})
        run["last"] = event["ts"]
        if event["type"] == "llm_call":
            run["model"] = event.get("model") or run["model"]
        elif event["type"] == "tool_call":
            run["usage"].tool_calls += 1
        if event["type"] in BILLED and event.get("usage"):
            run["usage"].add(Usage.model_validate(event["usage"]))
    return runs


def total_usage(events: list[dict[str, Any]]) -> Usage:
    total = Usage()
    for run in usage_by_run(events).values():
        total.add(run["usage"])
    return total


def _money(usage: Usage) -> str:
    text = f"${usage.cost_usd:.4f}"
    return text + (f" (+{usage.unpriced_calls} unpriced)" if usage.unpriced_calls else "")


def _when(ts: float) -> str:
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def list_sessions() -> int:
    root = sessions_root()
    directories = (
        sorted((d for d in root.iterdir() if d.is_dir()), key=lambda d: -d.stat().st_mtime)
        if root.is_dir()
        else []
    )
    if not directories:
        print(f"No sessions recorded under {root}")
        return 0
    print(f"{'session':34} {'last event':19} {'calls':>5} {'cost':>9}  workspace")
    for directory in directories:
        events = read_events(directory)
        if not events:
            continue
        meta = read_meta(directory)
        usage = total_usage(events)
        print(
            f"{directory.name[:34]:34} {_when(events[-1]['ts']):19} {usage.llm_calls:>5} "
            f"{usage.cost_usd:>9.4f}  {meta.get('cwd', '')}"
        )
    return 0


def show_session(reference: str, *, events: bool = False) -> int:
    directory = find_session(reference)
    if directory is None:
        print(f"harness: no single session matches '{reference}'", file=sys.stderr)
        return 1
    meta = read_meta(directory)
    log = read_events(directory)
    print(f"Session   {meta.get('session_id', directory.name)}")
    print(f"Directory {directory}")
    for label, key in (
        ("Workspace", "cwd"),
        ("Commit", "workspace_commit"),
        ("Bundle", "bundle_hash"),
        ("Harness", "harness_commit"),
        ("Profile", "profile"),
    ):
        if meta.get(key):
            print(f"{label:9} {meta[key]}")
    if not log:
        print("No events.")
        return 0

    runs = usage_by_run(log)
    results = {e["handoff_id"]: e["result"] for e in log if e["type"] == "handoff_out"}
    print(
        f"\n{'agent run':28} {'model':40} {'llm':>4} {'tools':>5} {'in':>9} {'out':>7} {'cost':>9} {'secs':>6}"
    )
    total = Usage()
    for (agent, handoff), run in runs.items():
        usage: Usage = run["usage"]
        total.add(usage)
        name = agent if handoff is None else f"  {agent}/{handoff}"
        print(
            f"{name:28} {(run['model'] or '-')[:40]:40} {usage.llm_calls:>4} {usage.tool_calls:>5} "
            f"{usage.input:>9} {usage.output:>7} {usage.cost_usd:>9.4f} {run['last'] - run['first']:>6.1f}"
        )
    print(
        f"{'total':28} {'':40} {total.llm_calls:>4} {total.tool_calls:>5} {total.input:>9} "
        f"{total.output:>7} {_money(total)}"
    )

    if results:
        print("\nHandoffs")
        for handoff, result in results.items():
            reason = f" ({result['stop_reason']})" if result.get("stop_reason") else ""
            first_line = (result.get("summary") or "").splitlines()[0][:100]
            print(
                f"  {handoff}  {result['status']}{reason}  {len(result.get('evidence') or [])} loc  {first_line}"
            )

    decisions = [e for e in log if e["type"] == "permission"]
    if decisions:
        counts: dict[str, int] = {}
        for event in decisions:
            key = f"{event.get('decision')} by {event.get('decided_by')}"
            if event.get("marker"):
                key += f" ({event['marker']})"
            counts[key] = counts.get(key, 0) + 1
        shown = ", ".join(f"{count} {key}" for key, count in sorted(counts.items()))
        print(f"\nPermission decisions: {shown}")

    notable = [
        e
        for e in log
        if e["type"]
        in (
            "budget",
            "check_in",
            "loop_guard",
            "contract_repair",
            "error",
            "cancel",
            "report_reminder",
            "compaction_reminder",
            "compaction",
            "compaction_failed",
        )
        # A command the policy allowed without a marker is the ordinary case.
        or (
            e["type"] == "permission"
            and (e.get("decision") != "allow" or e.get("decided_by") == "user" or e.get("marker"))
        )
    ]
    if notable:
        print("\nGuard and control events")
        for event in notable:
            detail = {
                k: v
                for k, v in event.items()
                if k
                not in ("seq", "ts", "type", "agent", "handoff_id", "usage", "parts", "message")
            }
            print(
                f"  #{event['seq']:<4} {event['type']:16} {event.get('agent') or '':12} {json.dumps(detail)[:140]}"
            )

    if events:
        print("\nTimeline")
        start = log[0]["ts"]
        for event in log:
            who = event.get("agent") or ""
            if event.get("handoff_id"):
                who += "/" + event["handoff_id"]
            kind = event["type"]
            if kind == "llm_call":
                response = event.get("response") or {}
                calls = [c["name"] for c in (response.get("data") or {}).get("tool_calls") or []]
                detail = "-> " + (", ".join(calls) if calls else "text")
            elif kind == "tool_call":
                detail = f"{event.get('tool')} {json.dumps(event.get('input'))[:90]}"
            elif kind == "user_message":
                detail = (event.get("text") or "")[:100].replace("\n", " ")
            elif kind == "handoff_out":
                detail = event["result"]["status"]
            else:
                detail = ""
            print(f"  {event['ts'] - start:7.1f}s #{event['seq']:<4} {who:26} {kind:16} {detail}")
    return 0
