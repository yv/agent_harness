"""OpenRouter's chat model, with files in tool results and with Claude's cache."""

from __future__ import annotations

from typing import Any

from langchain_core.messages import BaseMessage, ToolMessage, is_data_content_block
from langchain_openrouter import ChatOpenRouter
from langchain_openrouter.chat_models import _format_message_content

# The entry of a model's profile that says whether it takes a kind of file. PDFs are not
# here: OpenRouter turns them into text for a model that does not.
ACCEPTS = {"image": "image_inputs", "audio": "audio_inputs", "video": "video_inputs"}


class OpenRouter(ChatOpenRouter):
    """As the package's own, except for the messages that it makes a request from."""

    def _create_message_dicts(
        self, messages: list[BaseMessage], stop: list[str] | None
    ) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        converted, params = super()._create_message_dicts(messages, stop)
        for message, sent in zip(messages, converted, strict=True):
            if isinstance(message, ToolMessage) and isinstance(message.content, list):
                # The package converts files in user messages only, and the client refuses the
                # whole request over one that is not converted.
                sent["content"] = _format_message_content([self._shown(b) for b in message.content])
        if self.model_name.startswith("anthropic/"):
            # Claude caches only on request. The mark moves along with the conversation.
            params.setdefault("cache_control", {"type": "ephemeral"})
        return converted, params

    def _shown(self, block: Any) -> Any:
        """The block, or a text in its place where the model cannot read such a file."""
        if isinstance(block, str):
            return {"type": "text", "text": block}
        if not isinstance(block, dict) or not is_data_content_block(block):
            return block
        kind, mime = block["type"], block.get("mime_type")
        if kind == "file":
            readable = mime == "application/pdf"
        else:
            # A model that nothing is known about gets the file.
            readable = (self.profile or {}).get(ACCEPTS.get(kind, "")) is not False
        if readable:
            return block
        return {"type": "text", "text": f"[{mime or 'binary'} file: this model cannot read it]"}
