"""What one run of the harness needs: the bundle, its models, a workspace and a trace."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from langgraph.config import get_config

from agent_harness.bundle import Bundle
from agent_harness.models import ModelSet
from agent_harness.trace import TraceRecorder, state_dir


def current_thread_id() -> str | None:
    """The session id of the graph run this code executes in, if any."""
    try:
        return get_config().get("configurable", {}).get("thread_id")
    except RuntimeError:
        return None


@dataclass
class HarnessContext:
    bundle: Bundle
    models: ModelSet
    cwd: Path
    recorder: TraceRecorder | None = None
    handoff_dir: Path = field(default_factory=lambda: state_dir() / "handoffs")

    def emit(
        self,
        kind: str,
        *,
        agent: str | None = None,
        handoff_id: str | None = None,
        thread_id: str | None = None,
        **payload: Any,
    ) -> None:
        if self.recorder is not None:
            self.recorder.emit(
                thread_id or current_thread_id(),
                kind,
                agent=agent,
                handoff_id=handoff_id,
                **payload,
            )
