"""Local trace recorder: one directory per session, one JSON line per event.

Each session directory holds `meta.json`, `events.jsonl` and, for ACP sessions, `acp.jsonl`
with the raw protocol messages. Events carry the agent's name and, inside a subagent, the
handoff id, so cost and activity can be summed per subagent.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage, messages_to_dict
from langchain_core.outputs import LLMResult

from agent_harness.bundle import Price
from agent_harness.contracts import Usage
from agent_harness.models import usage_from_message

# Config metadata keys the runtime sets so events can be attributed.
AGENT_KEY = "harness_agent"
HANDOFF_KEY = "harness_handoff"
MODEL_KEY = "harness_model"
# The events that carry what a paid call used and cost.
BILLED = ("llm_call", "tool_cost")


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "agent-harness"


def git_commit(directory: Path | str) -> str | None:
    """Short commit hash of a working tree, with `+dirty` if it has changes."""
    try:
        head = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if head.returncode != 0:
            return None
        dirty = subprocess.run(
            ["git", "status", "--porcelain"],
            cwd=directory,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return head.stdout.strip() + ("+dirty" if dirty.stdout.strip() else "")
    except (OSError, subprocess.SubprocessError):
        return None


def plain(value: Any) -> Any:
    """Best-effort conversion to something json can write."""
    if isinstance(value, BaseMessage):
        return messages_to_dict([value])[0]
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [plain(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if hasattr(value, "model_dump"):
        return plain(value.model_dump(mode="json"))
    content = getattr(value, "content", None)
    if content is not None:
        return {"type": type(value).__name__, "content": plain(content)}
    return repr(value)


def _fingerprint(message: dict) -> str:
    return hashlib.sha1(json.dumps(message, sort_keys=True).encode()).hexdigest()


def _billed_before(file: Path) -> dict[tuple[str, str | None], Usage]:
    """The usage per agent run in an existing event log."""
    usage: dict[tuple[str, str | None], Usage] = {}
    if not file.is_file():
        return usage
    with file.open(encoding="utf-8") as handle:
        for line in handle:
            try:
                event = json.loads(line)
            except ValueError:
                continue  # a line that was cut off when the process ended
            if event.get("type") in BILLED and event.get("usage"):
                key = (event.get("agent") or "unknown", event.get("handoff_id"))
                usage.setdefault(key, Usage()).add(Usage.model_validate(event["usage"]))
    return usage


class _Session:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        earlier = _billed_before(directory / "events.jsonl")
        self.events = (directory / "events.jsonl").open("a", encoding="utf-8")
        self.acp = None
        self.seq = 0
        # Per agent run. A session that is reopened goes on from what it had cost.
        self.usage: dict[tuple[str, str | None], Usage] = earlier
        # Per agent run: fingerprints of the last logged conversation and that event's seq,
        # so the next call logs only the messages added since.
        self.conversations: dict[tuple[str, str | None], tuple[int, list[str]]] = {}


class TraceRecorder(BaseCallbackHandler):
    """Writes events for any number of sessions. Safe to share between tasks and threads."""

    raise_error = False

    def __init__(
        self,
        root: Path | None = None,
        *,
        prices: dict[str, Price] | None = None,
        base_meta: dict[str, Any] | None = None,
    ) -> None:
        self.root = root or state_dir() / "sessions"
        self.prices = prices or {}
        self.base_meta = base_meta or {}
        # Applied to everything that is written. A tool's result arrives here before any
        # middleware has seen it, so what keeps credentials from the models does not help here.
        self.clean: Callable[[Any], Any] = lambda value: value
        self._sessions: dict[str, _Session] = {}
        self._lock = threading.RLock()
        self._runs: dict[UUID, dict[str, Any]] = {}
        self._acp_requests: dict[Any, str] = {}
        # Child sessions of the client protocol, and the session each belongs to.
        self._parents: dict[str, str] = {}

    # Sessions --------------------------------------------------------------------------

    def open_session(
        self, thread_id: str, meta: dict[str, Any] | None = None, directory: Path | None = None
    ) -> Path:
        """Start (or continue) a session's trace and write its `meta.json`."""
        with self._lock:
            session = self._sessions.get(thread_id)
            if session is None:
                session = _Session(directory or self.root / thread_id)
                self._sessions[thread_id] = session
            merged = {
                "session_id": thread_id,
                "opened": datetime.now(UTC).isoformat(timespec="seconds"),
                **self.base_meta,
                **(meta or {}),
            }
            (session.directory / "meta.json").write_text(
                json.dumps(plain(merged), indent=2) + "\n", encoding="utf-8"
            )
            return session.directory

    def adopt(self, child_id: str, thread_id: str) -> None:
        """Record what the client is sent about a child session in its parent's trace."""
        with self._lock:
            self._parents[child_id] = thread_id

    def _session(self, thread_id: str | None) -> _Session:
        key = thread_id or "unattributed"
        if key not in self._sessions:
            self.open_session(key)
        return self._sessions[key]

    def directory(self, thread_id: str) -> Path:
        return self._session(thread_id).directory

    def usage(self, thread_id: str) -> dict[str, Usage]:
        """Model usage so far per agent run, keyed `agent` or `agent/handoff_id`."""
        with self._lock:
            session = self._session(thread_id)
            return {
                agent if handoff is None else f"{agent}/{handoff}": usage.model_copy()
                for (agent, handoff), usage in session.usage.items()
            }

    def close(self) -> None:
        with self._lock:
            for session in self._sessions.values():
                session.events.close()
                if session.acp:
                    session.acp.close()
            self._sessions.clear()

    # Events ----------------------------------------------------------------------------

    def emit(
        self,
        thread_id: str | None,
        kind: str,
        *,
        agent: str | None = None,
        handoff_id: str | None = None,
        **payload: Any,
    ) -> int:
        with self._lock:
            session = self._session(thread_id)
            if kind in BILLED and payload.get("usage") is not None:
                key = (agent or "unknown", handoff_id)
                session.usage.setdefault(key, Usage()).add(payload["usage"])
            session.seq += 1
            event = {
                "seq": session.seq,
                "ts": time.time(),
                "type": kind,
                "agent": agent,
                "handoff_id": handoff_id,
                **payload,
            }
            session.events.write(json.dumps(self.clean(plain(event)), ensure_ascii=False) + "\n")
            session.events.flush()
            return session.seq

    def acp_observer(self, event: Any) -> None:
        """Stream observer for the ACP connection: logs every raw message by session."""
        message = getattr(event, "message", None)
        if not isinstance(message, dict):
            return
        direction = getattr(getattr(event, "direction", None), "value", None) or str(
            getattr(event, "direction", "")
        )
        message = self.clean(message)
        params = message.get("params")
        session_id = params.get("sessionId") if isinstance(params, dict) else None
        result = message.get("result")
        if session_id is None and isinstance(result, dict):
            session_id = result.get("sessionId")
        with self._lock:
            if "method" in message and "id" in message and session_id:
                self._acp_requests[(direction, message["id"])] = session_id
            elif "method" not in message and "id" in message and session_id is None:
                # A response: find the request it answers, which travelled the other way.
                for (_, request_id), owner in list(self._acp_requests.items()):
                    if request_id == message["id"]:
                        session_id = owner
                        self._acp_requests.pop((_, request_id), None)
                        break
            if session_id is None:
                # Connection-level messages (initialize) belong to no session.
                self.root.mkdir(parents=True, exist_ok=True)
                with (self.root / f"connection-{os.getpid()}.jsonl").open("a") as file:
                    file.write(
                        json.dumps({"ts": time.time(), "dir": direction, "message": message}) + "\n"
                    )
                return
            session = self._session(self._parents.get(session_id, session_id))
            if session.acp is None:
                session.acp = (session.directory / "acp.jsonl").open("a", encoding="utf-8")
            session.acp.write(
                json.dumps({"ts": time.time(), "dir": direction, "message": message}) + "\n"
            )
            session.acp.flush()

    # LangChain callbacks ---------------------------------------------------------------

    def _start(self, run_id: UUID, metadata: dict[str, Any] | None, **extra: Any) -> None:
        metadata = metadata or {}
        self._runs[run_id] = {
            "t0": time.monotonic(),
            "thread_id": metadata.get("thread_id"),
            "agent": metadata.get(AGENT_KEY),
            "handoff_id": metadata.get(HANDOFF_KEY),
            "model": metadata.get(MODEL_KEY),
            **extra,
        }

    def _finish(self, run_id: UUID) -> dict[str, Any] | None:
        run = self._runs.pop(run_id, None)
        if run is not None:
            run["latency_ms"] = int((time.monotonic() - run.pop("t0")) * 1000)
        return run

    def on_chat_model_start(
        self, serialized, messages, *, run_id, parent_run_id=None, metadata=None, **kwargs
    ) -> None:
        metadata = metadata or {}
        params = kwargs.get("invocation_params") or {}
        provider_model = None
        if metadata.get("ls_provider") and metadata.get("ls_model_name"):
            provider_model = f"{metadata['ls_provider']}:{metadata['ls_model_name']}"
        self._start(
            run_id,
            metadata,
            request=messages_to_dict(messages[0]) if messages else [],
            provider_model=provider_model,
            tools=[
                t.get("function", t).get("name")
                for t in params.get("tools") or []
                if isinstance(t, dict)
            ],
            parent_run_id=parent_run_id,
        )

    def _llm_done(self, run_id: UUID, message: Any, error: str | None) -> None:
        run = self._finish(run_id)
        if run is None:
            return
        model = run["model"] or run["provider_model"]
        usage = None
        if message is not None:
            usage = usage_from_message(message, self.prices.get(model) if model else None)
        key = (run["agent"] or "unknown", run["handoff_id"])
        with self._lock:
            session = self._session(run["thread_id"])
            request = run["request"]
            prints = [_fingerprint(m) for m in request]
            previous_seq, previous = session.conversations.get(key, (0, []))
            shared = 0
            while shared < min(len(previous), len(prints)) and previous[shared] == prints[shared]:
                shared += 1
            body: dict[str, Any] = {"new_messages": request[shared:]}
            if shared:
                # The first `shared` messages equal the conversation logged at `prefix_of`
                # (its request followed by its response).
                body["prefix_of"] = previous_seq
                body["prefix_len"] = shared
            seq = self.emit(
                run["thread_id"],
                "llm_call",
                agent=run["agent"],
                handoff_id=run["handoff_id"],
                run_id=str(run_id),
                parent_run_id=str(run["parent_run_id"]) if run["parent_run_id"] else None,
                model=model,
                tools=run["tools"],
                latency_ms=run["latency_ms"],
                **body,
                response=message,
                usage=usage,
                error=error,
            )
            if message is not None:
                response_print = _fingerprint(messages_to_dict([message])[0])
                session.conversations[key] = (seq, [*prints, response_print])

    def on_llm_end(self, response: LLMResult, *, run_id, **kwargs) -> None:
        message = None
        if response.generations and response.generations[0]:
            message = getattr(response.generations[0][0], "message", None)
        self._llm_done(run_id, message, None)

    def on_llm_error(self, error, *, run_id, **kwargs) -> None:
        self._llm_done(run_id, None, repr(error))

    def on_tool_start(
        self,
        serialized,
        input_str,
        *,
        run_id,
        parent_run_id=None,
        metadata=None,
        inputs=None,
        **kwargs,
    ) -> None:
        self._start(
            run_id,
            metadata,
            tool=(serialized or {}).get("name") or kwargs.get("name"),
            input=inputs or input_str,
            parent_run_id=parent_run_id,
        )

    def _tool_done(self, run_id: UUID, output: Any, error: str | None) -> None:
        run = self._finish(run_id)
        if run is None:
            return
        self.emit(
            run["thread_id"],
            "tool_call",
            agent=run["agent"],
            handoff_id=run["handoff_id"],
            run_id=str(run_id),
            parent_run_id=str(run["parent_run_id"]) if run["parent_run_id"] else None,
            tool=run["tool"],
            input=run["input"],
            latency_ms=run["latency_ms"],
            output=output,
            error=error,
        )

    def on_tool_end(self, output, *, run_id, **kwargs) -> None:
        self._tool_done(run_id, output, None)

    def on_tool_error(self, error, *, run_id, **kwargs) -> None:
        self._tool_done(run_id, None, repr(error))
