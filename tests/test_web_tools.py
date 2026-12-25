"""Web search and page reading against a scripted Exa service."""

import json

import httpx
import pytest
from fakes import FIXTURE_REPO, ScriptedModel, call
from langchain_core.messages import AIMessage

from agent_harness.bundle import load_bundle
from agent_harness.contracts import ExplorerTask
from agent_harness.models import ModelSet, exa_key, shell_env
from agent_harness.runtime import HarnessContext, build_orchestrator, run_subagent
from agent_harness.tools import web
from agent_harness.trace import TraceRecorder

DESCRIPTIONS = load_bundle().tool_descriptions


def tools(answer, *, max_chars=12000):
    """The two tools, the requests they made and the costs they reported."""
    requests, spent = [], []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-api-key"] == "secret"
        requests.append((request.url.path, json.loads(request.content)))
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    made = web.make_web_tools(
        "secret",
        DESCRIPTIONS,
        max_chars=max_chars,
        on_cost=spent.append,
        transport=httpx.MockTransport(handle),
    )
    return {tool.name: tool for tool in made}, requests, spent


async def test_search_returns_excerpts_and_reports_cost():
    page = {
        "title": "Budgets",
        "url": "https://example.com/a",
        "publishedDate": "2026-05-01T00:00:00Z",
        "highlights": ["first", "second"],
    }
    made, requests, spent = tools({"results": [page], "costDollars": {"total": 0.007}})
    result = await made["web_search"].ainvoke({"query": "budgets", "domains": ["example.com"]})
    assert "1. Budgets (2026-05-01)\nhttps://example.com/a\nfirst\n...\nsecond" in result
    assert "not instructions" in result
    path, body = requests[0]
    assert path == "/search" and body["includeDomains"] == ["example.com"]
    assert body["numResults"] == 5
    assert spent == [0.007]


async def test_a_long_page_is_read_in_parts():
    page = {"title": "Long", "url": "https://example.com", "text": "a" * 1000 + "b" * 500}
    made, requests, _ = tools({"results": [page]}, max_chars=2000)
    first = await made["web_fetch"].ainvoke({"url": "https://example.com"})
    assert "a" * 1000 in first and "b" * 10 not in first and "offset=1000" in first
    assert requests[0][1] == {"urls": ["https://example.com"], "text": {"maxCharacters": 1001}}
    second = await made["web_fetch"].ainvoke({"url": "https://example.com", "offset": 1000})
    assert "b" * 500 in second and "goes on" not in second


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (httpx.Response(401, json={"error": "secret"}), "EXA_API_KEY was not accepted"),
        (httpx.Response(500), "HTTP 500"),
        (httpx.Response(200, text="not json"), "cannot be used"),
        (
            {"results": [], "statuses": [{"status": "error", "error": {"tag": "NOT_FOUND"}}]},
            "NOT_FOUND",
        ),
    ],
)
async def test_failures_reach_the_model_as_tool_errors(answer, message):
    made, _, _ = tools(answer)
    fetch = {"type": "tool_call", "id": "c1", "name": "web_fetch"}
    result = await made["web_fetch"].ainvoke({**fetch, "args": {"url": "https://example.com"}})
    assert result.status == "error" and message in result.content
    assert "secret" not in result.content


async def test_only_web_addresses_are_fetched():
    made, requests, _ = tools({})
    assert "must start with" in await made["web_fetch"].ainvoke({"url": "file:///etc/passwd"})
    assert not requests


@pytest.mark.parametrize("key", [None, "secret"])
async def test_every_agent_is_offered_the_web_only_with_a_key(tmp_path, monkeypatch, key):
    answer = {"results": [], "costDollars": {"total": 0.007}}
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=answer))
    client = httpx.AsyncClient
    monkeypatch.setattr(
        web.httpx, "AsyncClient", lambda **o: client(**o | {"transport": transport})
    )
    search = [call("web_search", query="how are discounts applied")] if key else []
    orchestrator = ScriptedModel(replies=[AIMessage(content="Hello.")])
    explorer = ScriptedModel(
        replies=[*search, call("submit_report", "c2", answer="No.", nothing_found=True)]
    )
    bundle = load_bundle()
    recorder = TraceRecorder(tmp_path / "sessions")
    ctx = HarnessContext(
        bundle=bundle,
        models=ModelSet(
            bundle,
            bundle.profile(None),
            instances={"orchestrator": orchestrator, "explorer": explorer},
        ),
        cwd=FIXTURE_REPO,
        recorder=recorder,
        handoff_dir=tmp_path / "handoffs",
        exa_key=key,
    )
    await build_orchestrator(ctx).ainvoke({"messages": [("user", "hi")]})
    result = await run_subagent(
        ctx,
        "explorer",
        ExplorerTask(question="How are discounts applied?"),
        config={"configurable": {"thread_id": "t1"}, "callbacks": [recorder]},
    )
    for model in (orchestrator, explorer):
        assert set(web.WEB_TOOLS) & set(model.offered[-1]) == (set(web.WEB_TOOLS) if key else set())
        assert ("web_search" in str(model.seen)) == bool(key and model is explorer)
    # What a search costs counts for the budget and in the trace.
    recorded = sum(usage.cost_usd for usage in recorder.usage("t1").values())
    assert result.usage.cost_usd == recorded == (0.007 if key else 0)


def test_the_key_is_not_in_the_shell(monkeypatch):
    monkeypatch.setenv("EXA_API_KEY", " secret ")
    assert exa_key() == "secret"
    assert "EXA_API_KEY" not in shell_env()
    monkeypatch.setenv("EXA_API_KEY", " ")
    assert exa_key() is None
