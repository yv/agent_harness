"""Local trace recorder: every model call and tool call as one JSON line.

One directory per agent process holds `meta.json` and `events.jsonl`. Events carry `run_id`
and `parent_run_id`, so the orchestrator/subagent tree can be rebuilt, and `thread_id`, so
several ACP sessions served by one process can be told apart.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import BaseMessage, messages_to_dict
from langchain_core.outputs import LLMResult


def state_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(base) / "agent-harness" / "sessions"


def _plain(value: Any) -> Any:
    """Best-effort conversion to something json can write."""
    if isinstance(value, BaseMessage):
        return messages_to_dict([value])[0]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    content = getattr(value, "content", None)
    if content is not None:
        return {"type": type(value).__name__, "content": _plain(content)}
    return repr(value)


class TraceRecorder(BaseCallbackHandler):
    """Appends events to `events.jsonl`. Safe to share between sessions and threads."""

    raise_error = False

    def __init__(self, directory: Path, meta: dict[str, Any]) -> None:
        self.directory = directory
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
        self._file = (directory / "events.jsonl").open("a", encoding="utf-8")
        self._lock = threading.Lock()
        self._seq = 0
        self._started: dict[UUID, float] = {}

    @classmethod
    def create(cls, meta: dict[str, Any], root: Path | None = None) -> TraceRecorder:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        directory = (root or state_dir()) / f"{stamp}-{os.getpid()}"
        return cls(directory, {"started": stamp, **meta})

    def _emit(
        self,
        kind: str,
        run_id: UUID,
        parent_run_id: UUID | None,
        metadata: dict[str, Any] | None,
        payload: dict[str, Any],
    ) -> None:
        metadata = metadata or {}
        with self._lock:
            self._seq += 1
            event = {
                "seq": self._seq,
                "ts": time.time(),
                "type": kind,
                "run_id": str(run_id),
                "parent_run_id": str(parent_run_id) if parent_run_id else None,
                "thread_id": metadata.get("thread_id"),
                # LangGraph namespace: empty for the orchestrator, "tools:<id>|..." inside a
                # subagent. It identifies which agent in the tree produced the event.
                "namespace": metadata.get("checkpoint_ns")
                or metadata.get("langgraph_checkpoint_ns"),
                "agent": metadata.get("lc_agent_name"),
                **payload,
            }
            self._file.write(json.dumps(_plain(event), ensure_ascii=False) + "\n")
            self._file.flush()

    def _latency(self, run_id: UUID) -> int | None:
        started = self._started.pop(run_id, None)
        return None if started is None else int((time.monotonic() - started) * 1000)

    # Model calls -----------------------------------------------------------------------

    def on_chat_model_start(
        self, serialized, messages, *, run_id, parent_run_id=None, metadata=None, **kwargs
    ) -> None:
        self._started[run_id] = time.monotonic()
        params = kwargs.get("invocation_params") or {}
        self._emit(
            "llm_start",
            run_id,
            parent_run_id,
            metadata,
            {
                "model": (metadata or {}).get("ls_model_name") or params.get("model"),
                "messages": [messages_to_dict(batch) for batch in messages],
                "tools": [
                    t.get("function", t).get("name")
                    for t in params.get("tools") or []
                    if isinstance(t, dict)
                ],
            },
        )

    def on_llm_end(self, response: LLMResult, *, run_id, parent_run_id=None, **kwargs) -> None:
        message = None
        if response.generations and response.generations[0]:
            message = getattr(response.generations[0][0], "message", None)
        self._emit(
            "llm_end",
            run_id,
            parent_run_id,
            None,
            {
                "latency_ms": self._latency(run_id),
                "message": message,
                "usage": getattr(message, "usage_metadata", None),
                "response_metadata": getattr(message, "response_metadata", None),
            },
        )

    def on_llm_error(self, error, *, run_id, parent_run_id=None, **kwargs) -> None:
        self._emit(
            "llm_error",
            run_id,
            parent_run_id,
            None,
            {"latency_ms": self._latency(run_id), "error": repr(error)},
        )

    # Tool calls ------------------------------------------------------------------------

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
        self._started[run_id] = time.monotonic()
        self._emit(
            "tool_start",
            run_id,
            parent_run_id,
            metadata,
            {
                "tool": (serialized or {}).get("name") or kwargs.get("name"),
                "input": inputs or input_str,
            },
        )

    def on_tool_end(self, output, *, run_id, parent_run_id=None, **kwargs) -> None:
        self._emit(
            "tool_end",
            run_id,
            parent_run_id,
            None,
            {"latency_ms": self._latency(run_id), "output": output},
        )

    def on_tool_error(self, error, *, run_id, parent_run_id=None, **kwargs) -> None:
        self._emit(
            "tool_error",
            run_id,
            parent_run_id,
            None,
            {"latency_ms": self._latency(run_id), "error": repr(error)},
        )
