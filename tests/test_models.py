"""The chat models that a set resolves to, up to the request they would send."""

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from openrouter.components import ChatRequest
from pydantic import TypeAdapter

from agent_harness.bundle import load_bundle
from agent_harness.models import ModelSet
from agent_harness.models.openrouter import OpenRouter

DEEPSEEK = "openrouter:deepseek/deepseek-v4.1-flash-1214"


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    bundle = load_bundle()

    def resolve(spec: str) -> OpenRouter:
        models = ModelSet(bundle, bundle.profile(None), role_models={"orchestrator": spec})
        return models.resolve("orchestrator")

    return resolve


def request(model: OpenRouter, *results) -> ChatRequest:
    """What goes to the client for a conversation with these tool results, checked by it."""
    calls = [{"name": "read_file", "args": {}, "id": f"c{n}"} for n in range(len(results))]
    messages = [
        HumanMessage("look"),
        AIMessage("", tool_calls=calls),
        *(ToolMessage(content, tool_call_id=f"c{n}") for n, content in enumerate(results)),
    ]
    sent, params = model._create_message_dicts(messages, None)
    return TypeAdapter(ChatRequest).validate_python({**params, "messages": sent})


def file(kind: str, mime: str | None) -> list:
    """As `read_file` returns a file that is not text."""
    return [{"type": kind, "base64": "aGk=", "mime_type": mime}]


def test_an_image_from_a_tool_reaches_the_model(model):
    sent = request(
        model(DEEPSEEK), "text", file("image", "image/png"), ["plain", *file("image", "image/png")]
    )
    text, image, mixed = (m.content for m in sent.messages[2:])
    assert text == "text"
    assert image[0].image_url.url == "data:image/png;base64,aGk="
    assert [part.type for part in mixed] == ["text", "image_url"]


def test_a_file_that_the_model_cannot_read_becomes_a_text(model):
    deepseek = model(DEEPSEEK)
    results = [file("audio", "audio/wav"), file("file", "application/zip"), file("file", None)]
    sent = [m.content[0].text for m in request(deepseek, *results).messages[2:]]
    assert [text.split(" file:")[0] for text in sent] == [
        "[audio/wav",
        "[application/zip",
        "[binary",
    ]
    deepseek.profile = {"image_inputs": False}
    (part,) = request(deepseek, file("image", "image/png")).messages[2].content
    assert part.text == "[image/png file: this model cannot read it]"
    # OpenRouter reads PDFs for the models that do not.
    (part,) = request(deepseek, file("file", "application/pdf")).messages[2].content
    assert part.type == "file"


def test_only_claude_is_asked_to_cache(model):
    claude = request(model("openrouter:anthropic/claude-sonnet-5.6"), "text")
    assert claude.cache_control.type == "ephemeral"
    assert not request(model(DEEPSEEK), "text").cache_control
