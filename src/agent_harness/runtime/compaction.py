"""Compaction of a long conversation: what stays, what is summarized, where the rest is stored.

Built on deepagents' summarization middleware, which keeps the raw messages in the session and
remembers only where the summary ends. This module decides what goes into the message that takes
the place of the older ones, reminds the agent beforehand, and writes the log of what was
removed. See `proposals/compaction_concept.md`.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Annotated, Any, NotRequired

from deepagents.middleware.summarization import (
    SUMMARIZATION_EVENT_KEY,
    SummarizationMiddleware,
    SummarizationState,
)
from langchain.agents.middleware.types import ExtendedModelResponse, PrivateStateAttr
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, ToolMessage
from langchain_core.messages.utils import count_tokens_approximately
from langgraph.errors import GraphBubbleUp
from langgraph.types import Command

from agent_harness.bundle import Compaction, CompactionTexts, render

# Private state: the message that the reminder follows, and how many messages there were when a
# summary last failed.
REMINDER_KEY = "_compaction_reminder"
FAILED_KEY = "_compaction_failed_at"
# After a failed summary, this many messages go by before the next attempt.
RETRY_AFTER = 10
CHARS_PER_TOKEN = 4
# The user turns take at most this share of the trigger, or compacting would not make room.
USER_TURNS_SHARE = 3
# How far the latest messages may go over `keep_recent`, so that a call stays with its results.
KEEP_TOLERANCE = 1.5


@dataclass
class _Call:
    """One model call that passes through the middleware."""

    request: Any
    # Compaction waits for the next call, so that the agent can act on the reminder.
    wait: bool
    tokens: int
    started: float = field(default_factory=time.monotonic)
    # Set once the summary is there; the log is written only then.
    summarized: asyncio.Event = field(default_factory=asyncio.Event)
    failed: bool = False
    compacted: bool = False
    removed: int = 0
    reported: bool = False


_CALL: ContextVar[_Call] = ContextVar("agent_harness_compaction_call")


class _State(SummarizationState):
    _compaction_reminder: Annotated[NotRequired[str | None], PrivateStateAttr]
    _compaction_failed_at: Annotated[NotRequired[int | None], PrivateStateAttr]


def count_tokens(messages: Sequence[AnyMessage], **options: Any) -> int:
    """As `count_tokens_approximately`, and the reasoning that is sent back with the replies.

    OpenRouter's package keeps reasoning beside the content, where that function does not look.
    """
    return count_tokens_approximately(messages, **options) + sum(map(_reasoning_tokens, messages))


def _reasoning_tokens(message: AnyMessage) -> int:
    kept = message.additional_kwargs
    if not kept.get("reasoning_content") and not kept.get("reasoning_details"):
        return 0  # none, or part of the content and counted there
    usage = getattr(message, "usage_metadata", None) or {}
    reported = (usage.get("output_token_details") or {}).get("reasoning")
    return reported or len(str(kept.get("reasoning_content") or "")) // CHARS_PER_TOKEN


def _unbound(message: AnyMessage) -> AnyMessage:
    """A message kept from before a summary, without Claude's reasoning.

    Claude signs its reasoning together with the conversation before it, and refuses a request
    where that has changed. deepagents removes such reasoning from the content of a message;
    OpenRouter's package keeps it beside the content. Other models get theirs back.
    """
    kept = message.additional_kwargs
    details = kept.get("reasoning_details")
    if not isinstance(message, AIMessage) or not details:
        return message
    model = str(message.response_metadata.get("model_name", "")).lower()
    formats = [str(d.get("format") or "") for d in details if isinstance(d, dict)]
    if "claude" not in model and not any(f.startswith("anthropic") for f in formats):
        return message
    rest = {k: v for k, v in kept.items() if k not in ("reasoning_details", "reasoning_content")}
    return message.model_copy(update={"additional_kwargs": rest})


class SummaryFailed(RuntimeError):
    """No usable summary was written."""


class CompactionMiddleware(SummarizationMiddleware):
    """Compact the conversation of one agent as its `Compaction` settings say.

    Args:
        model: Writes the summary, on the agent's own prompt so that the cache is used.
        backend: Where inline images of removed messages are stored.
        settings: The strategy of the agent, already fitted to its model (`Compaction.fitted`).
        texts: The wording of the reminder, the summary request and the message afterwards.
        history_dir: Where the logs are.
        shown_dir: The same directory as the agent can name it. It gets the path of its own log,
            and only after a compaction.
        stopping: Whether the guard ends the run at the next call. Its notice must not become
            a summary.
        emit: Receives the events `compaction_reminder`, `compaction` and `compaction_failed`.
        compacted: Told the size before and after, for a front end.
    """

    state_schema = _State

    def __init__(
        self,
        model: BaseChatModel,
        *,
        backend: Any,
        settings: Compaction,
        texts: CompactionTexts,
        history_dir: Path,
        shown_dir: str | None = None,
        stopping: Callable[[], bool] = lambda: False,
        emit: Callable[..., None] | None = None,
        compacted: Callable[[int, int], Any] | None = None,
    ) -> None:
        # The slot for the messages is filled with `str.format`, so other braces are escaped.
        prompt = texts.summary.replace("{", "{{").replace("}", "}}")
        super().__init__(
            model,
            backend=backend,
            trigger=("tokens", settings.compact_at),
            keep=("tokens", settings.keep_recent),
            summary_prompt=prompt + "\n\n<messages>\n{messages}\n</messages>",
            trim_tokens_to_summarize=None,
            # A counter of our own turns off the one that langchain fits to the model: 3.3
            # is its number for Claude.
            token_counter=partial(
                count_tokens,
                chars_per_token=3.3 if model._llm_type.startswith("anthropic-chat") else 4.0,
            ),
        )
        self._shown_dir = shown_dir or str(history_dir)
        self._media_prefix = f"{self._shown_dir}/media"
        self.settings = settings
        self.texts = texts
        self.history_dir = history_dir
        self._stopping = stopping
        self._emit = emit or (lambda *args, **kwargs: None)
        self._compacted = compacted

    @property
    def name(self) -> str:
        """The name of deepagents' own, which this one replaces in its place in the stack."""
        return "SummarizationMiddleware"

    def wrap_model_call(self, request, handler):
        raise NotImplementedError("the harness runs its agents asynchronously")

    async def awrap_model_call(self, request, handler):
        if self._stopping():
            return await handler(request.override(messages=self._get_effective_messages(request)))
        messages = self._get_effective_messages(request)
        tokens = self._context_tokens(request, messages)
        update: dict[str, Any] = {}

        anchor = request.state.get(REMINDER_KEY)
        reminded = anchor is not None and any(m.id == anchor for m in messages)
        first = False
        remind_at = self.settings.compact_at - self.settings.remind_before
        if self.settings.strategy == "off" or not self.settings.remind_before:
            anchor = None
        elif not reminded:
            first = tokens >= remind_at and messages[-1].id is not None
            anchor = messages[-1].id if first else None
            if first:
                update[REMINDER_KEY] = anchor
                self._emit(
                    "compaction_reminder", tokens=tokens, compact_at=self.settings.compact_at
                )

        failed_at = request.state.get(FAILED_KEY)
        resting = failed_at is not None and len(request.messages) < failed_at + RETRY_AFTER
        call = _Call(request, wait=first or resting, tokens=tokens)

        event = request.state.get(SUMMARIZATION_EVENT_KEY) or {}
        compacted_at = event.get("created_at_index") or 0

        async def send(prepared):
            before = len(request.messages) if call.compacted else compacted_at
            earlier = {m.id for m in request.messages[:before]}
            prepared = prepared.override(
                messages=[_unbound(m) if m.id in earlier else m for m in prepared.messages]
            )
            if call.compacted:
                # The reminder has served its purpose, and it is no longer true.
                await self._report(call, prepared)
                return await handler(prepared)
            shown = self._with_reminder(prepared.messages, anchor)
            return await handler(prepared.override(messages=shown))

        token = _CALL.set(call)
        try:
            try:
                response = await super().awrap_model_call(request, send)
            except SummaryFailed as exc:
                # Go on with the whole conversation. If that does not fit the window, a
                # summary is tried once more, and its failure then ends the turn.
                self._emit("compaction_failed", tokens=tokens, error=str(exc))
                update[FAILED_KEY] = len(request.messages)
                call = _Call(request, wait=True, tokens=tokens)
                _CALL.set(call)
                response = await super().awrap_model_call(request, send)
        finally:
            _CALL.reset(token)
        if call.compacted:
            update |= {REMINDER_KEY: None, FAILED_KEY: None}
        return _with_update(response, update)

    # When ---------------------------------------------------------------------------------

    def _context_tokens(self, request: Any, messages: list[AnyMessage]) -> int:
        """The size of the request: what the provider counted for the last call, plus an
        estimate for what came after it. Only an estimate where nothing was reported yet."""
        event = request.state.get(SUMMARIZATION_EVENT_KEY) or {}
        # Replies from before the last compaction report the size of the old conversation.
        since = event.get("created_at_index") or 0
        raw = request.messages
        for index in range(len(raw) - 1, since - 1, -1):
            usage = getattr(raw[index], "usage_metadata", None)
            if usage and usage.get("input_tokens"):
                later = count_tokens_approximately(raw[index + 1 :])
                return usage["input_tokens"] + (usage.get("output_tokens") or 0) + later
        return self._count_tokens(messages, request.system_message, request.tools)

    def _should_summarize(self, messages: list[AnyMessage], total_tokens: int) -> bool:
        call = _CALL.get()
        if call.wait or self.settings.strategy == "off":
            return False  # the caller still compacts if the request does not fit the window
        return call.tokens >= self.settings.compact_at

    def _determine_cutoff_index(self, messages: list[AnyMessage]) -> int:
        # What is not sent back takes no room, so more of the latest messages can stay.
        messages = [_unbound(m) for m in messages]
        cut = super()._determine_cutoff_index(messages)
        if cut <= 0:
            return cut
        # A cut between a call and its result is moved back to the call, however long that is.
        # If it holds far more than what is to stay, cut behind its results instead. The latest
        # call and its results always stay.
        starts = [i for i, m in enumerate(messages) if not isinstance(m, ToolMessage)]
        most = self.settings.keep_recent * KEEP_TOLERANCE
        for start in (i for i in starts if i > cut):
            if self.token_counter(messages[cut:]) <= most:
                break
            cut = start
        return cut

    def _with_reminder(self, messages: list[AnyMessage], anchor: str | None) -> list[AnyMessage]:
        """The reminder keeps its place: moving it would invalidate the cache behind it."""
        if anchor is None:
            return messages
        for index, message in enumerate(messages):
            if message.id == anchor:
                note = HumanMessage(self.texts.reminder, additional_kwargs={"lc_source": "harness"})
                return [*messages[: index + 1], note, *messages[index + 1 :]]
        return messages

    # What stays ---------------------------------------------------------------------------

    async def _acreate_summary(self, messages_to_summarize: list[AnyMessage]) -> str:
        call = _CALL.get()
        try:
            summary = await super()._acreate_summary(messages_to_summarize)
            if not summary.strip():
                raise SummaryFailed("the model returned an empty summary")
        except (GraphBubbleUp, SummaryFailed):
            call.failed = True
            raise
        except Exception as exc:
            call.failed = True
            raise SummaryFailed(repr(exc)) from exc
        finally:
            call.summarized.set()
        return summary

    def _build_new_messages_with_path(
        self, summary: str, file_path: str | None
    ) -> list[AnyMessage]:
        call = _CALL.get()
        call.compacted = True
        removed = call.request.messages[: call.removed]
        limit = self.settings.compact_at // USER_TURNS_SHARE
        if self.settings.keep_user_turns is not None:
            limit = min(limit, self.settings.keep_user_turns)
        body = render(
            self.texts.resume,
            user_turns=user_turns(removed, limit, self.settings.max_user_turn, bool(file_path)),
            state=recorded_state(call.request.state, call.request.messages, removed),
            history=render(self.texts.history, path=file_path) if file_path else "",
            summary=summary,
        )
        body = re.sub(r"\n{3,}", "\n\n", body)
        return [HumanMessage(body, additional_kwargs={"lc_source": "summarization"})]

    async def _report(self, call: _Call, prepared: Any) -> None:
        if call.reported:
            return
        call.reported = True
        after = self._count_tokens(prepared.messages, prepared.system_message, prepared.tools)
        self._emit(
            "compaction",
            tokens_before=call.tokens,
            tokens_after=after,
            messages_removed=call.removed,
            seconds=round(time.monotonic() - call.started, 1),
            message=prepared.messages[0].text,
        )
        if self._compacted is not None:
            await self._compacted(call.tokens, after)

    # The log ------------------------------------------------------------------------------

    async def _aoffload_to_backend(
        self,
        backend: Any,
        messages: list[AnyMessage],
        session_id: str,
        *,
        create: bool = False,
    ) -> str | None:
        call = _CALL.get()
        event = call.request.state.get(SUMMARIZATION_EVENT_KEY)
        start = self._compute_state_cutoff(event, 1, call.request.messages) if event else 0
        kept = self._filter_summary_messages(messages)
        call.removed = start + len(kept)
        await call.summarized.wait()
        if call.failed:
            return None
        if not self.settings.history:
            return ""
        text = log_text(kept, call.request.messages, start)
        file = self.history_dir / f"{session_id}.md"
        try:
            await asyncio.to_thread(_append, file, text)
        except OSError as exc:
            self._emit("error", error=f"cannot store the removed messages: {exc}")
            return None
        return f"{self._shown_dir}/{file.name}"


def _with_update(response: Any, update: dict[str, Any]) -> Any:
    if not update:
        return response
    if isinstance(response, ExtendedModelResponse):
        known = (response.command.update if response.command else None) or {}
        return ExtendedModelResponse(
            model_response=response.model_response, command=Command(update={**known, **update})
        )
    return ExtendedModelResponse(model_response=response, command=Command(update=update))


def _append(file: Path, text: str) -> None:
    file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    file.touch(mode=0o600)
    with file.open("a", encoding="utf-8") as handle:
        handle.write(text)


# The parts of the message after a compaction --------------------------------------------------


def _is_user(message: AnyMessage) -> bool:
    return isinstance(message, HumanMessage) and "lc_source" not in message.additional_kwargs


def _text(message: AnyMessage) -> str:
    """The text of a message, with a mark where it holds something else."""
    if isinstance(message.content, str):
        return message.content
    parts = []
    for block in message.content:
        if isinstance(block, str):
            parts.append(block)
        elif block.get("type") == "text":
            parts.append(block.get("text") or "")
        elif block.get("type") not in ("tool_use", "tool_call", "thinking", "reasoning"):
            parts.append(f"[{block.get('type', 'attachment')}]")
    return "\n".join(parts)


def _shortened(text: str, max_tokens: int, where: str) -> str:
    """The start and the end of a text that is longer than `max_tokens`."""
    size = max_tokens * CHARS_PER_TOKEN
    if len(text) <= size:
        return text
    half = size // 2
    return f"{text[:half]}\n[... {len(text) - 2 * half} characters left out{where} ...]\n{text[-half:]}"


def user_turns(removed: Sequence[AnyMessage], limit: int, max_turn: int, logged: bool) -> str:
    """The user's messages among the removed ones, word for word.

    One longer than `max_turn` tokens keeps its start and end. If together they exceed `limit`,
    the first and the latest ones stay.
    """
    turns = []
    for index, message in enumerate(removed):
        if _is_user(message):
            where = f"; the log has them under `### {index}`" if logged else ""
            turns.append((index, _shortened(_text(message), max_turn, where)))
    kept: set[int] = set()
    room = limit * CHARS_PER_TOKEN
    # The first one usually says what all of this is about.
    for index, text in [*turns[:1], *reversed(turns[1:])]:
        room -= len(text)
        if room < 0 and kept:
            break
        kept.add(index)
    lines = []
    left_out = 0
    for index, text in turns:
        if index not in kept:
            left_out += 1
            continue
        if left_out:
            lines.append(_left_out(left_out, logged))
            left_out = 0
        lines.append(f'<user_message n="{index}">\n{text}\n</user_message>')
    if left_out:
        lines.append(_left_out(left_out, logged))
    return "\n".join(lines) or "(none)"


def _left_out(count: int, logged: bool) -> str:
    where = "; they are in the log" if logged else ""
    return f"[{count} more user message(s) left out here{where}]"


def recorded_state(
    state: Any, messages: Sequence[AnyMessage], removed: Sequence[AnyMessage]
) -> str:
    """What the harness knows without a model: todo list, changed files, skills, reports."""
    sections = []
    todos = state.get("todos") or []
    if todos:
        lines = [f"- [{todo.get('status')}] {todo.get('content')}" for todo in todos]
        sections.append("Todo list:\n" + "\n".join(lines))

    done = {m.tool_call_id for m in messages if isinstance(m, ToolMessage) and m.status != "error"}
    changed: dict[str, None] = {}
    for call in _calls(messages):
        if call["name"] in ("write_file", "edit_file", "delete") and call["id"] in done:
            changed[str(call["args"].get("file_path") or call["args"].get("path"))] = None
    for message in messages:
        if isinstance(message, ToolMessage):
            # Those that a subagent changed, as the harness lists them in its result.
            listed = re.search(r"^Files changed:\n((?:- .+\n)+)", _text(message), re.MULTILINE)
            if listed and re.search(r"^Full result: /handoffs/", _text(message), re.MULTILINE):
                for line in listed[1].splitlines():
                    changed[line[2:].rsplit(" (", 1)[0]] = None
    if changed:
        sections.append(
            "Files changed with the file tools or by a subagent (the shell may have changed others):\n"
            + "\n".join(f"- {path}" for path in changed)
        )

    skills = dict.fromkeys(
        str(call["args"].get("name"))
        for call in _calls(removed)
        if call["name"] == "read_skill" and call["id"] in done
    )
    if skills:
        sections.append(
            "Skills whose text was removed; read them again if you still need them: "
            + ", ".join(skills)
        )

    questions = {
        call["id"]: call["args"].get("question") or call["args"].get("goal")
        for call in _calls(removed)
    }
    reports = []
    for message in removed:
        if isinstance(message, ToolMessage):
            found = re.search(r"^Full result: (/handoffs/\S+)$", _text(message), re.MULTILINE)
            if found:
                question = " ".join(str(questions.get(message.tool_call_id) or "").split())
                reports.append(f"- {found[1]}: {question[:160]}")
    if reports:
        sections.append("Reports of subagents:\n" + "\n".join(reports))
    return "\n\n".join(sections)


def _calls(messages: Sequence[AnyMessage]) -> list[dict[str, Any]]:
    return [call for m in messages if isinstance(m, AIMessage) for call in m.tool_calls]


def log_text(messages: Sequence[AnyMessage], known: Sequence[AnyMessage], start: int) -> str:
    """The messages as plain text. Each one starts with a line that says its number, whose it
    is and, for a tool result, what the call was about: a search shows single lines."""
    subjects = {call["id"]: _subject(call) for call in _calls(known)}
    parts = []
    for index, message in enumerate(messages, start=start):
        if isinstance(message, ToolMessage):
            who = f"tool {message.name or ''} {subjects.get(message.tool_call_id, '')}".rstrip()
        else:
            who = "user" if _is_user(message) else "agent"
        lines = [f"### {index} {who}", _text(message)]
        if isinstance(message, AIMessage):
            lines += [
                f"-> {call['name']} {_arguments(call['args'])}" for call in message.tool_calls
            ]
        parts.append("\n".join(line for line in lines if line) + "\n\n")
    return "".join(parts)


def _subject(call: dict[str, Any]) -> str:
    args = call.get("args") or {}
    for key in (
        "file_path",
        "path",
        "command",
        "pattern",
        "question",
        "goal",
        "query",
        "url",
        "name",
    ):
        if args.get(key):
            return " ".join(str(args[key]).split())[:160]
    return ""


def _arguments(args: dict[str, Any]) -> str:
    """One line per argument if any has several, so that code in it can be searched."""
    if not any("\n" in str(value) for value in args.values()):
        return ", ".join(f"{key}={value!r}" for key, value in args.items())
    return "".join(f"\n{key}: {value}" for key, value in args.items())
