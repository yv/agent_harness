"""Show subagents, usage and cost in the client while a turn runs.

A client that understands child sessions (`clientCapabilities.subagents`) gets one per subagent
run, linked from the tool call that started it. For any other client the tool call itself shows
the subagent's recent steps. In both, the orchestrator's session reports how full its context is
and what the session has cost, everything it delegated included.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from acp.schema import (
    AgentMessageChunk,
    ContentToolCallContent,
    Cost,
    SessionUpdateSessionMessage,
    SessionUpdateSubagentUpdate,
    TextContentBlock,
    ToolCallContentSession,
    ToolCallProgress,
    ToolCallStart,
    UsageUpdate,
)
from deepagents_acp.server import _content_updates
from langchain_core.messages import AIMessage

from agent_harness.contracts import SubagentResult, Usage
from agent_harness.runtime.observer import AgentRun
from agent_harness.runtime.subagent import SUBMIT_TOOL
from agent_harness.trace import TraceRecorder

_STEPS_SHOWN = 8
_TITLE_CHARS = 100
_SOURCE = "DeepAgent"


def _short(text: str, length: int = _TITLE_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= length else text[: length - 1].rstrip() + "…"


_KINDS = {
    "web_search": "fetch",
    "web_fetch": "fetch",
    "read_file": "read",
    "write_file": "edit",
    "edit_file": "edit",
    "execute": "execute",
}


def call_title(name: str, args: dict[str, Any]) -> str:
    """A tool call in one line: its name and the argument that says most, which comes first."""
    if name == "write_todos":
        return "Update the todo list"
    if name == "web_search":
        return _short(f"Search the web: {args.get('query', '')}")
    if name == "web_fetch":
        return _short(f"Read {args.get('url', '')}")
    if name == "read_span":
        return _short(f"Read `{args.get('path')}:{args.get('start', 1)}-{args.get('end') or ''}`")
    if args.get("goal"):
        return f"{name} `{_short(str(args['goal']))}`"
    first = next((v for v in args.values() if isinstance(v, (str, int)) and v != ""), None)
    return name if first is None else f"{name} `{_short(str(first))}`"


def cost_text(usage: Usage) -> str:
    text = f"${usage.cost_usd:.4f}"
    return text + (f" (+{usage.unpriced_calls} calls of unknown cost)" * bool(usage.unpriced_calls))


def _text(text: str) -> ContentToolCallContent:
    return ContentToolCallContent(type="content", content=TextContentBlock(type="text", text=text))


@dataclass
class _Shown:
    """What the client has been shown of one subagent run."""

    steps: deque[str] = field(default_factory=lambda: deque(maxlen=_STEPS_SHOWN))
    count: int = 0
    summary: str = ""


class SessionDisplay:
    """The `Observer` of the ACP server. One serves all sessions of a connection."""

    def __init__(
        self,
        recorder: TraceRecorder | None,
        local_path: Callable[[str, str], str] = lambda session_id, path: path,
    ) -> None:
        self._recorder = recorder
        # Where a file that a tool call names is on this machine, by session and path.
        self._local_path = local_path
        self._conn: Any = None
        self.child_sessions = False
        # By handoff id, while the subagent runs.
        self._running: dict[str, _Shown] = {}
        # By session and tool call: what stays on the call when its result arrives.
        self._kept: dict[tuple[str, str], list[Any]] = {}
        # The last known state of each session's context: tokens in it, and its size.
        self._context: dict[str, tuple[int, int]] = {}

    def connect(self, conn: Any) -> _Client:
        self._conn = conn
        return _Client(conn, self._edit)

    async def _send(self, session_id: str, update: Any) -> None:
        await self._conn.session_update(session_id=session_id, update=update, source=_SOURCE)

    def _edit(self, session_id: str, update: Any) -> Any:
        if isinstance(update, ToolCallStart):
            return self._localize(session_id, update)
        return self._finish_call(session_id, update)

    def _localize(self, session_id: str, update: ToolCallStart) -> ToolCallStart:
        """The client opens files by the paths in tool calls, and it is not in the container."""

        def local(item: Any) -> Any:
            path = getattr(item, "path", None)
            if not isinstance(path, str):
                return item
            return item.model_copy(update={"path": self._local_path(session_id, path)})

        changed: dict[str, Any] = {}
        if update.content:
            changed["content"] = [local(item) for item in update.content]
        if update.locations:
            changed["locations"] = [local(item) for item in update.locations]
        if isinstance(update.raw_input, dict):
            # A copy: these are the arguments that the tool gets.
            changed["raw_input"] = {
                key: self._local_path(session_id, value)
                if key in ("file_path", "path") and isinstance(value, str)
                else local(value)
                for key, value in update.raw_input.items()
            }
        return update.model_copy(update=changed)

    def _finish_call(self, session_id: str, update: Any) -> Any:
        """The stock server replaces a call's content by its result: put back what was shown."""
        if not isinstance(update, ToolCallProgress) or update.status not in ("completed", "failed"):
            return update
        kept = self._kept.pop((session_id, update.tool_call_id), None)
        if kept is None:
            return update
        return update.model_copy(update={"content": [*(update.content or []), *kept]})

    # Usage ------------------------------------------------------------------------------

    def _spent(self, session_id: str, agent_run: str | None = None) -> Usage | None:
        if self._recorder is None:
            return None
        usage = self._recorder.usage(session_id)
        if agent_run is not None:
            return usage.get(agent_run, Usage())
        total = Usage()
        for part in usage.values():
            total.add(part)
        return total

    async def show_usage(self, session_id: str) -> None:
        """Send the session's context and cost. Without a known context size the protocol has
        no way to say either."""
        if session_id not in self._context:
            return
        used, size = self._context[session_id]
        await self._send(session_id, _usage_update(used, size, self._spent(session_id)))

    async def restore_usage(
        self, session_id: str, messages: list[Any], context_size: int | None
    ) -> None:
        """Show the usage of a reopened session, from its last model call."""
        for message in reversed(messages):
            used = _context_tokens(message)
            if used and context_size:
                self._context[session_id] = (used, context_size)
                await self.show_usage(session_id)
                return

    # The observer -----------------------------------------------------------------------

    async def subagent_started(self, run: AgentRun) -> None:
        assert run.handoff_id is not None
        self._running[run.handoff_id] = _Shown()
        if self.child_sessions:
            if self._recorder is not None:
                self._recorder.adopt(run.handoff_id, run.session_id)
            await self._send(
                run.session_id,
                _child_update(
                    run,
                    {"state": "running"},
                    title=_short(f"{run.agent}: {run.task}"),
                    description=run.description,
                ),
            )
        await self._show_progress(run)

    async def subagent_prompted(self, run: AgentRun, text: str) -> None:
        if self.child_sessions:
            await self._send(
                run.handoff_id,
                SessionUpdateSessionMessage(
                    message_id=f"{run.handoff_id}-task",
                    sender_session_id=run.session_id,
                    recipient_session_id=run.handoff_id,
                    content=[TextContentBlock(type="text", text=text)],
                ),
            )

    async def model_replied(self, run: AgentRun, message: AIMessage) -> None:
        if self.child_sessions and run.handoff_id is not None:
            for update in _content_updates(message, message.id):
                await self._send(run.handoff_id, update)
        used = _context_tokens(message)
        if not used:
            return  # the guard ended the run in place of the model
        if run.context_size and run.handoff_id is None:
            self._context[run.session_id] = (used, run.context_size)
        elif run.context_size and self.child_sessions:
            spent = self._spent(run.session_id, f"{run.agent}/{run.handoff_id}")
            await self._send(run.handoff_id, _usage_update(used, run.context_size, spent))
        await self.show_usage(run.session_id)

    async def compacted(self, run: AgentRun, before: int, after: int) -> None:
        text = (
            f"\n\n_The older part of the conversation was summarized: "
            f"{before / 1000:.0f}K to {after / 1000:.0f}K tokens._\n\n"
        )
        await self._send(
            run.handoff_id or run.session_id,
            AgentMessageChunk(
                session_update="agent_message_chunk",
                content=TextContentBlock(type="text", text=text),
            ),
        )

    async def tool_started(self, run: AgentRun, call: dict[str, Any]) -> None:
        # The orchestrator's own calls are shown by the server's stream; a report is shown
        # as the subagent's answer.
        if run.handoff_id is None or call["name"] == SUBMIT_TOOL:
            return
        args = call.get("args") or {}
        title = call_title(call["name"], args)
        shown = self._running[run.handoff_id]
        shown.steps.append(title)
        shown.count += 1
        if self.child_sessions:
            await self._send(
                run.handoff_id,
                ToolCallStart(
                    session_update="tool_call",
                    tool_call_id=call["id"],
                    title=title,
                    kind=_KINDS.get(call["name"], "search"),
                    status="in_progress",
                    raw_input=args,
                ),
            )
        else:
            await self._show_progress(run)

    async def tool_ended(self, run: AgentRun, call: dict[str, Any], result: Any) -> None:
        if run.handoff_id is None or call["name"] == SUBMIT_TOOL or not self.child_sessions:
            return
        await self._send(
            run.handoff_id,
            ToolCallProgress(
                session_update="tool_call_update",
                tool_call_id=call["id"],
                status="failed" if getattr(result, "status", None) == "error" else "completed",
                content=[_text(str(getattr(result, "content", "")))],
            ),
        )

    async def subagent_ended(self, run: AgentRun, result: SubagentResult | None) -> None:
        shown = self._running.pop(run.handoff_id)
        if result is not None and run.tool_call_id is not None:
            usage = result.usage
            line = (
                f"{run.agent}: {result.status}, {usage.llm_calls} model calls, "
                f"{shown.count} tool calls, {usage.wall_ms / 1000:.0f} s, {cost_text(usage)}"
            )
            kept = [_text(line)]
            if self.child_sessions:
                kept.insert(0, _link(run))
            self._kept[(run.session_id, run.tool_call_id)] = kept
        if not self.child_sessions:
            return
        if result is None:
            reason = "cancelled"
        else:
            reason = "error" if result.stop_reason == "error" else "end_turn"
        if result is not None:
            await self._send(
                run.handoff_id,
                AgentMessageChunk(
                    session_update="agent_message_chunk",
                    content=TextContentBlock(type="text", text=result.summary),
                    message_id=f"{run.handoff_id}-result",
                ),
            )
        await self._send(
            run.session_id, _child_update(run, {"state": "idle", "stopReason": reason})
        )

    async def _show_progress(self, run: AgentRun) -> None:
        """Update the orchestrator's tool call: a link to the child session, or the last steps."""
        if run.tool_call_id is None:
            return
        if self.child_sessions:
            content = [_link(run)]
        else:
            shown = self._running[run.handoff_id]
            hidden = shown.count - len(shown.steps)
            lines = [f"… {hidden} earlier steps"] if hidden else []
            lines += [f"- {step}" for step in shown.steps]
            content = [_text("\n".join(lines) or "Starting")]
        await self._send(
            run.session_id,
            ToolCallProgress(
                session_update="tool_call_update",
                tool_call_id=run.tool_call_id,
                status="in_progress",
                content=content,
            ),
        )


class _Client:
    """The client connection, with a look at every update that the stock server sends."""

    def __init__(self, conn: Any, edit: Callable[[str, Any], Any]) -> None:
        self._conn = conn
        self._edit = edit

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
        await self._conn.session_update(
            session_id=session_id, update=self._edit(session_id, update), **kwargs
        )


def _child_update(run: AgentRun, state: dict[str, str], **fields: str) -> Any:
    # From a dict: the SDK's classes for the states have generated names that may change.
    return SessionUpdateSubagentUpdate.model_validate(
        {"sessionId": run.handoff_id, "state": state, **fields}
    )


def _link(run: AgentRun) -> ToolCallContentSession:
    return ToolCallContentSession(type="session", session_id=run.handoff_id)


def _context_tokens(message: Any) -> int:
    usage = getattr(message, "usage_metadata", None) or {}
    return int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)


def _usage_update(used: int, size: int, spent: Usage | None) -> UsageUpdate:
    cost = Cost(amount=round(spent.cost_usd, 6), currency="USD") if spent is not None else None
    return UsageUpdate(used=used, size=size, cost=cost)
