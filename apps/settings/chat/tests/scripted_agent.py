"""The ACP server of Agent Harness with scripted models: no network, no API keys.

Each prompt is answered by the next script: a file write, which asks in `ask` mode, then a
reply that repeats the prompt. Run from the repository root with `uv run python`.
"""

import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "tests"))

from acp import run_agent
from fakes import ScriptedModel, call
from langchain_core.messages import AIMessage

from agent_harness.acp.server import HarnessServer
from agent_harness.bundle import load_bundle


def said(message) -> str:
    content = message.content
    if isinstance(content, str):
        return content
    return "".join(part.get("text", "") for part in content if isinstance(part, dict))


class Echo(ScriptedModel):
    """Writes `note.txt`, then says what it was asked."""

    def _generate(self, messages, stop=None, run_manager=None, **kwargs):
        last = messages[-1]
        if last.type == "human":
            self.replies[:] = [call("write_file", file_path="note.txt", content=said(last))]
        elif not self.replies:
            asked = next(m for m in reversed(messages) if m.type == "human")
            self.replies[:] = [AIMessage(f"You said: {said(asked)}")]
        return super()._generate(messages, stop, run_manager, **kwargs)


async def main() -> None:
    # The models are scripted, but the server checks that the profile has its key.
    os.environ.setdefault("OPENROUTER_API_KEY", "not-used")
    model = Echo(replies=[])
    server = HarnessServer(
        load_bundle(), models={"orchestrator": model, "explorer": ScriptedModel(replies=[])}
    )
    try:
        await run_agent(server)
    finally:
        await server.close()


asyncio.run(main())
