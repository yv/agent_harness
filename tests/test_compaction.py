"""Compaction of long conversations, with scripted models and very low limits."""

import dataclasses
import json
import shutil
from pathlib import Path

import pytest
from acp.schema import TextContentBlock
from fakes import FIXTURE_REPO, FakeClient, ScriptedModel, call
from langchain_core.language_models.fake_chat_models import FakeListChatModel
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from test_subagent import GOOD, TASK

from agent_harness.acp.server import HarnessServer
from agent_harness.bundle import DEFAULT_BUNDLE, Budget, BundleError, ContextRule, load_bundle
from agent_harness.contracts import Usage
from agent_harness.models import ModelSet
from agent_harness.runtime import HarnessContext
from agent_harness.runtime.compaction import count_tokens, log_text, recorded_state, user_turns
from agent_harness.runtime.subagent import run_subagent
from agent_harness.trace import TraceRecorder

BASE = 100_000  # what the scripted provider reports for the prompt and the tools
AT = 200_000


def reply(message: AIMessage, context: int) -> AIMessage:
    """A reply whose provider reports `context` tokens for the whole request."""
    message.usage_metadata = {
        "input_tokens": context,
        "output_tokens": 0,
        "total_tokens": context,
        "input_token_details": {"cache_read": context},
    }
    return message


def small_bundle(**changes):
    bundle = load_bundle()
    settings = {"remind_before": 50_000, "keep_recent": 1_000} | changes
    return dataclasses.replace(
        bundle,
        context={"default": ContextRule(compact_at=AT, max_fill=1.0, window=1_000_000)},
        orchestrator_compaction=dataclasses.replace(bundle.orchestrator_compaction, **settings),
    )


class Session:
    """A session of the ACP server on a workspace with one file."""

    def __init__(self, tmp_path, replies, bundle=None, checkpointer=None):
        self.tmp_path = tmp_path
        self.workspace = tmp_path / "ws"
        self.workspace.mkdir(exist_ok=True)
        self.file = self.workspace / "big.txt"
        self.file.write_text("if a < b && c: MARK\n" + "lorem ipsum dolor sit amet\n" * 400)
        self.model = ScriptedModel(replies=replies)
        self.bundle = bundle or small_bundle()
        self.checkpointer = checkpointer
        self.id = None
        self.server = None

    async def connect(self):
        self.client = FakeClient()
        self.server = HarnessServer(
            self.bundle,
            recorder=TraceRecorder(self.tmp_path / "sessions"),
            models={"orchestrator": self.model, "explorer": ScriptedModel(replies=[])},
            handoff_dir=self.tmp_path / "handoffs",
            history_dir=self.tmp_path / "history",
            checkpointer=self.checkpointer,
        )
        self.server.on_connect(self.client)
        await self.server.initialize(protocol_version=1)
        if self.id is None:
            self.id = (await self.server.new_session(cwd=str(self.workspace))).session_id
        else:
            await self.server.load_session(cwd=str(self.workspace), session_id=self.id)

    async def say(self, text):
        if self.server is None:
            await self.connect()
        return await self.server.prompt([TextContentBlock(type="text", text=text)], self.id)

    def read(self, number, context):
        args = {"file_path": str(self.file), "offset": number, "limit": 300}
        return reply(call("read_file", call_id=f"r{number}", **args), context)

    def events(self, kind):
        lines = (self.tmp_path / "sessions" / self.id / "events.jsonl").read_text().splitlines()
        return [event for event in map(json.loads, lines) if event["type"] == kind]

    def logs(self):
        return sorted((self.tmp_path / "history").glob("*.md"))


def notes(messages):
    """Where the reminder is in a request."""
    return [i for i, m in enumerate(messages) if "will soon be replaced" in m.text]


def summaries(messages):
    return [m.text for m in messages if "was replaced by this message" in m.text]


async def test_reminder_then_compaction_with_user_turns_and_a_searchable_log(tmp_path):
    s = Session(tmp_path, [])
    s.model.replies += [
        s.read(0, BASE),
        s.read(1, AT - 40_000),  # past the reminder: the next request has it
        s.read(2, AT - 30_000),
        s.read(3, AT + 1),  # past the limit
        AIMessage(content="SUMMARY ONE"),
        reply(AIMessage(content="done"), BASE),
    ]
    await s.say("FIRST: never touch tests/ {{summary}}")
    seen = s.model.seen
    assert not s.model.replies

    # Told once, at a place that stays the same, so that the cache holds.
    assert [len(notes(m)) for m in seen] == [0, 0, 1, 1, 1, 0]
    assert notes(seen[2]) == notes(seen[3]) == notes(seen[4]) == [len(seen[2]) - 1]
    assert [m.text for m in seen[3][: len(seen[2])]] == [m.text for m in seen[2]]
    # The summary is asked for as a continuation of the agent's own prompt.
    assert [m.text for m in seen[4][: len(seen[3])]] == [m.text for m in seen[3]]
    assert "Failed attempts" in seen[4][-1].text
    # The log is mentioned only now.
    assert not any(str(tmp_path / "history") in m.text for m in seen[4])

    (log,) = s.logs()
    after = seen[5]
    (note,) = summaries(after)
    assert '<user_message n="0">\nFIRST: never touch tests/ {{summary}}\n</user_message>' in note
    assert "SUMMARY ONE" in note and f"`{log}`" in note
    assert "SUMMARY" not in s.client.text() and "was summarized: 20" in s.client.text()
    # The latest messages stay, calls and results together.
    assert after[2].type == "ai" and after[3].type == "tool"

    text = log.read_text()
    assert text.startswith("### 0 user\nFIRST")
    assert f"### 2 tool read_file {s.file}" in text and "if a < b && c: MARK" in text
    assert log.stat().st_mode & 0o077 == 0
    (event,) = s.events("compaction")
    assert event["tokens_before"] > AT > event["tokens_after"]
    assert len(s.events("compaction_reminder")) == 1
    assert s.client.requests == []


async def test_second_compaction_after_a_restart_still_has_every_user_turn(tmp_path):
    async with AsyncSqliteSaver.from_conn_string(str(tmp_path / "s.db")) as checkpointer:
        s = Session(tmp_path, [], checkpointer=checkpointer)
        s.model.replies += [
            s.read(0, AT + 1),  # past both limits at once: the reminder still comes first
            s.read(1, AT + 2),
            AIMessage(content="SUMMARY ONE"),
            reply(AIMessage(content="turn one"), BASE),
        ]
        await s.say("FIRST")
        assert [len(notes(m)) for m in s.model.seen] == [0, 1, 1, 0]

        (log,) = s.logs()
        await s.connect()
        s.model.seen.clear()
        s.model.replies += [
            reply(
                call("grep", pattern="a < b && c", path=str(log), call_id="g",
                     output_mode="content"),
                BASE,
            ),
            s.read(2, AT - 10_000),
            s.read(3, AT + 1),
            AIMessage(content="SUMMARY TWO"),
            reply(AIMessage(content="turn two"), BASE),
        ]  # fmt: skip
        await s.say("SECOND")
        seen = s.model.seen
        assert not s.model.replies
        assert "SUMMARY ONE" in summaries(seen[0])[0]
        assert "MARK" in seen[1][-1].text
        assert [len(notes(m)) for m in seen] == [0, 0, 1, 1, 0]
        (note,) = summaries(seen[-1])
        assert "SUMMARY TWO" in note and "SUMMARY ONE" not in note
        assert '<user_message n="0">\nFIRST' in note and "SECOND\n</user_message>" in note

        # One log, with every message once and none of the summaries.
        assert s.logs() == [log]
        numbers = [
            int(line.split()[1])
            for line in log.read_text().splitlines()
            if line.startswith("### ") and line.split()[1].isdigit()
        ]
        assert numbers == list(range(len(numbers)))
        assert "SUMMARY" not in log.read_text() and s.client.requests == []


async def test_a_failed_summary_changes_nothing_and_is_not_retried_at_once(tmp_path):
    s = Session(tmp_path, [], small_bundle(remind_before=0))
    s.model.replies += [
        s.read(0, AT + 1),
        AIMessage(content=""),  # the summary on the agent's prompt
        AIMessage(content=" "),  # and the one on its own
        s.read(1, AT + 2),
        reply(AIMessage(content="done"), AT + 3),
    ]
    response = await s.say("FIRST")
    assert response.stop_reason == "end_turn" and not s.model.replies
    assert not summaries(s.model.seen[-1]) and len(s.events("compaction_failed")) == 1
    assert s.logs() == []


async def test_the_notice_of_the_guard_does_not_become_a_summary(tmp_path):
    bundle = small_bundle(remind_before=0)
    bundle = dataclasses.replace(bundle, orchestrator_budget=Budget(max_steps=1))
    s = Session(tmp_path, [], bundle)
    s.model.replies += [s.read(0, AT + 1)]
    await s.say("FIRST")
    assert "Stopped before finishing" in s.client.text()
    assert s.events("compaction") == [] and s.logs() == []


async def test_off_and_without_history(tmp_path):
    s = Session(tmp_path, [], small_bundle(strategy="off"))
    s.model.replies += [s.read(0, AT + 1), reply(AIMessage(content="done"), AT + 2)]
    await s.say("FIRST")
    assert not notes(s.model.seen[-1]) and not summaries(s.model.seen[-1])
    assert "## Long conversations" not in s.model.seen[0][0].text

    (tmp_path / "b").mkdir()
    s = Session(tmp_path / "b", [], small_bundle(history=False, remind_before=0))
    s.model.replies += [
        s.read(0, AT + 1),
        AIMessage(content="SUMMARY"),
        reply(AIMessage(content="done"), BASE),
    ]
    await s.say("FIRST")
    (note,) = summaries(s.model.seen[-1])
    assert "history/" not in note and "{{" not in note and s.logs() == []


async def test_reasoning_counts_for_what_is_kept(tmp_path):
    """Replies with little content and much reasoning, which the provider gets back."""
    s = Session(tmp_path, [], small_bundle(remind_before=0, keep_recent=9_000))
    replies = [s.read(395 + n, BASE if n < 4 else AT + 1) for n in range(5)]
    for number, message in enumerate(replies):
        message.additional_kwargs["reasoning_content"] = f"thought {number} " + "x" * 20_000
    s.model.replies += [*replies, AIMessage(content="SUMMARY"), reply(AIMessage("done"), BASE)]
    await s.say("FIRST")
    kept = [m for m in s.model.seen[-1] if m.type == "ai"]
    # 5K tokens of reasoning each: one fits, and the result before it stays with its call.
    # Without counting it, all five would fit.
    thoughts = [m.additional_kwargs["reasoning_content"][:9] for m in kept]
    assert thoughts == ["thought 3", "thought 4"]
    (event,) = s.events("compaction")
    assert event["tokens_after"] > 10_000


@pytest.mark.parametrize("model", ["anthropic/claude-sonnet-5.6", "deepseek/deepseek-v4.1-flash"])
async def test_signed_reasoning_from_before_a_compaction_is_not_sent_back(tmp_path, model):
    """Claude refuses reasoning once the conversation before it has changed."""
    s = Session(tmp_path, [], small_bundle(remind_before=0))
    replies = [s.read(0, AT + 1), s.read(1, BASE), reply(AIMessage("done"), BASE)]
    for number, message in enumerate(replies):
        message.response_metadata["model_name"] = model
        message.additional_kwargs |= {
            "reasoning_content": f"thought {number}",
            "reasoning_details": [{"type": "reasoning.text", "text": "t", "signature": "s"}],
        }
    s.model.replies += [replies[0], AIMessage("SUMMARY"), *replies[1:]]
    await s.say("FIRST")

    def thoughts(messages):
        kept = [m.additional_kwargs for m in messages if m.type == "ai"]
        assert all(("reasoning_content" in k) == ("reasoning_details" in k) for k in kept)
        return [k.get("reasoning_content") for k in kept]

    summary, after, later = s.model.seen[1:]
    first = None if "claude" in model else "thought 0"
    assert thoughts(summary) == ["thought 0"]  # nothing has changed yet
    assert thoughts(after) == [first]
    assert thoughts(later) == [first, "thought 1"]


@pytest.mark.parametrize("longest", [1, 3])
async def test_a_long_call_does_not_stay_only_for_its_result(tmp_path, longest):
    """The cut falls on a result; the call before it can hold any amount of reasoning."""
    s = Session(tmp_path, [], small_bundle(remind_before=0, keep_recent=10_000))
    replies = [s.read(n, BASE if n < 3 else AT + 1) for n in range(4)]
    replies[longest].additional_kwargs["reasoning_content"] = "x" * 240_000
    s.model.replies += [*replies, AIMessage("SUMMARY"), reply(AIMessage("done"), BASE)]
    await s.say("FIRST")
    kept = [m.tool_calls[0]["id"] for m in s.model.seen[-1] if m.type == "ai"]
    # The latest call stays with its result, even if it is the long one.
    assert kept == (["r3"] if longest == 3 else ["r2", "r3"])
    assert s.model.seen[-1][-1].type == "tool"
    (event,) = s.events("compaction")
    assert (event["tokens_after"] > 60_000) == (longest == 3)


async def test_reasoning_that_is_left_out_makes_room_for_messages(tmp_path):
    kept = {}
    for model in ("anthropic/claude-sonnet-5.6", "deepseek/deepseek-v4.1-flash"):
        directory = tmp_path / model.split("/")[0]
        directory.mkdir()
        s = Session(directory, [], small_bundle(remind_before=0, keep_recent=9_000))
        replies = [s.read(395 + n, BASE if n < 4 else AT + 1) for n in range(5)]
        for message in replies:
            message.response_metadata["model_name"] = model
            message.additional_kwargs |= {
                "reasoning_content": "x" * 12_000,
                "reasoning_details": [{"type": "reasoning.text", "signature": "s"}],
            }
        s.model.replies += [s.read(0, BASE), *replies, AIMessage("SUMMARY")]
        s.model.replies += [reply(AIMessage("done"), BASE)]
        await s.say("FIRST " + "z" * 40_000)
        kept[model] = sum(m.type == "ai" for m in s.model.seen[-1])
    claude, deepseek = kept.values()
    assert claude > deepseek


def test_count_of_reasoning():
    plain = AIMessage("x" * 400)
    base = count_tokens([plain])
    thought = {"reasoning_content": "y" * 4000, "reasoning_details": [{"text": "y" * 4000}]}
    message = AIMessage("x" * 400, additional_kwargs=thought)
    assert count_tokens([message]) == base + 1000  # once, although it is there twice
    # What the provider counted goes before the estimate.
    message.usage_metadata = {
        "input_tokens": 1, "output_tokens": 1500, "total_tokens": 1501,
        "output_token_details": {"reasoning": 1400},
    }  # fmt: skip
    assert count_tokens([message]) == base + 1400
    # Reasoning that is not sent back does not count.
    plain.usage_metadata = message.usage_metadata
    assert count_tokens([plain]) == base


def test_long_and_many_user_turns_are_shortened():
    long = "A" * 100 + "B" * 100_000 + "C" * 100
    text = user_turns([HumanMessage(long)], limit=100_000, max_turn=100, logged=True)
    assert "A" * 100 in text and "C" * 100 in text and len(text) < 700
    assert "the log has them under `### 0`" in text
    turns = [HumanMessage(f"{i}" * 40) for i in range(5)]
    text = user_turns(turns, limit=30, max_turn=1000, logged=False)
    assert "0" * 40 in text and "4" * 40 in text and "3" * 40 in text
    assert "2" * 40 not in text and "[2 more user message(s) left out here]" in text


def test_recorded_state_and_log():
    messages = [
        HumanMessage([{"type": "text", "text": "look"}, {"type": "image", "url": "x"}]),
        call(
            "edit_file", call_id="1", file_path="a.py", old_string="x\ny", new_string="if a:\n  b"
        ),
        ToolMessage("ok", tool_call_id="1", name="edit_file"),
        call("write_file", call_id="2", file_path="refused.py", content=""),
        ToolMessage("no", tool_call_id="2", name="write_file", status="error"),
        call("explorer", call_id="3", question="Where is\nit?"),
        ToolMessage("x\n\nFull result: /handoffs/h_1.json", tool_call_id="3", name="explorer"),
        call("read_skill", call_id="4", name="deploy"),
        ToolMessage("text", tool_call_id="4", name="read_skill"),
    ]
    state = recorded_state(
        {"todos": [{"status": "pending", "content": "test it"}]}, messages, messages
    )
    assert "- [pending] test it" in state and "- a.py" in state and "refused.py" not in state
    assert "- /handoffs/h_1.json: Where is it?" in state and "need them: deploy" in state
    log = log_text(messages, messages, 7)
    assert log.startswith("### 7 user\nlook\n[image]\n")
    assert "\nnew_string: if a:\n  b\n" in log
    assert "### 13 tool explorer Where is it?" in log


# The explorer -----------------------------------------------------------------------------------


def explorer(tmp_path, replies, *, steps=25, at=400_000):
    bundle = load_bundle()
    spec = dataclasses.replace(bundle.subagents["explorer"], budget=Budget(max_steps=steps))
    bundle = dataclasses.replace(
        bundle, subagents={"explorer": spec}, context={"default": ContextRule(at, 1.0, 1_000_000)}
    )
    model = ScriptedModel(replies=replies)
    ctx = HarnessContext(
        bundle=bundle,
        models=ModelSet(bundle, bundle.profile(None), instances={"explorer": model}),
        cwd=FIXTURE_REPO,
        handoff_dir=tmp_path / "handoffs",
    )
    return model, run_subagent(ctx, "explorer", TASK, config={"configurable": {"thread_id": "t"}})


def span(number, context):
    return reply(call("read_span", call_id=f"c{number}", path="pkg/pricing.py", start=number,
                      end=8), context)  # fmt: skip


async def test_explorer_is_reminded_once_before_its_last_steps(tmp_path):
    replies = [span(i, 1000) for i in range(1, 4)] + [call("submit_report", **GOOD)]
    model, run = explorer(tmp_path, replies, steps=6)
    result = await run
    assert result.status == "ok"
    places = [[i for i, m in enumerate(seen) if "steps left" in m.text] for seen in model.seen]
    assert places == [[], [], [5 + 1], [5 + 1]]
    assert "You have 4 steps left. Finish" in model.seen[-1][6].text


async def test_explorer_reports_when_its_context_is_full(tmp_path):
    replies = [span(1, 85_000), span(2, 100_000), call("submit_report", **GOOD)]
    model, run = explorer(tmp_path, replies, at=100_000)
    result = await run
    assert "context is nearly full" in model.seen[1][-1].text
    assert model.offered[-1] == ["submit_report"]
    assert result.status == "partial"
    assert result.stop_reason == "budget: context limit of 100000 tokens reached"


# Settings ---------------------------------------------------------------------------------------


def test_packaged_settings():
    bundle = load_bundle()
    settings = bundle.orchestrator_compaction
    assert (settings.strategy, settings.remind_before, settings.keep_user_turns) == (
        "summarize", 20_000, None)  # fmt: skip
    assert settings.history
    assert bundle.subagents["explorer"].compaction.strategy == "report"
    limits = {
        "openrouter:anthropic/claude-sonnet-5.6": 400_000,
        "openrouter:openai/gpt-6.2-sol": 250_000,
        "openrouter:anthropic/claude-haiku-5.5": 90_000,
    }
    for model, limit in limits.items():
        assert bundle.context_rule(model).limit(1_000_000) == limit
    default = bundle.context_rule("ollama:some-model")
    assert (default.limit(272_000), default.limit(128_000)) == (217_600, 102_400)
    assert default.limit(None) == 160_000
    # A model with a very small window still has something left to compact.
    small = settings.fitted(default.limit(32_000))
    assert small.remind_before + small.keep_recent < small.compact_at == 25_600


@pytest.mark.parametrize(
    ("limit", "keep", "remind"),
    [
        (400_000, 40_000, 20_000),
        (250_000, 25_000, 20_000),
        (160_000, 20_000, 20_000),  # the least, where a tenth would be less
        (90_000, 18_750, 18_750),
        (60_000, 11_250, 11_250),  # a quarter of what prompt and summary leave
        (30_000, 3_750, 3_750),
        (10_000, 250, 250),
    ],
)
def test_what_is_kept_fits_the_limit(limit, keep, remind):
    settings = load_bundle().orchestrator_compaction
    fitted = settings.fitted(limit)
    assert (fitted.keep_recent, fitted.remind_before) == (keep, remind)
    # A number of tokens is taken as it is, as long as it fits.
    fixed = dataclasses.replace(settings, keep_recent=15_000).fitted(limit)
    assert fixed.keep_recent == min(15_000, max(keep, remind))


def test_window_from_models_yaml_reaches_the_model(monkeypatch):
    bundle = load_bundle()
    models = ModelSet(bundle, bundle.profile("anthropic"))
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    monkeypatch.setattr(
        "agent_harness.models.init_chat_model", lambda spec: FakeListChatModel(responses=[])
    )
    model = models.resolve("orchestrator")
    assert model.profile["max_input_tokens"] == 1_000_000
    fitted = models.compaction("orchestrator", bundle.orchestrator_compaction, model)
    assert fitted.compact_at == 400_000


def test_token_budget_leaves_out_cached_input():
    usage = Usage(input=1000, cache_read=900, output=50)
    assert (usage.tokens, usage.uncached_tokens) == (1050, 150)


@pytest.mark.parametrize(
    ("file", "old", "new", "error"),
    [
        ("harness.yaml", "strategy: summarize", "strategy: forget", "unknown strategy 'forget'"),
        ("harness.yaml", "keep_user_turns: all", "keep_user_turns: some", "keep_user_turns"),
        ("harness.yaml", "history: true", "histroy: true", "missing 'history'"),
        ("harness.yaml", "keep_recent: 0.1", "keep_recent: 390000", "already need 410000"),
        ("harness.yaml", "keep_recent: 0.1", "keep_recent: 1.5", "a share below 1"),
        ("harness.yaml", "keep_recent: 0.1", "keep_recent: 1.0", "a share below 1"),
        ("models.yaml", "max_fill: 0.8", "max_fill: 80", "max_fill"),
        ("models.yaml", "{window: 1000000}", "{windw: 1000000}", "unknown key(s) windw"),
        ("subagents/explorer/subagent.yaml", "strategy: report", "strategy: summarize", "yet"),
    ],
)
def test_wrong_settings_are_refused(tmp_path, file, old, new, error):
    copy = Path(shutil.copytree(DEFAULT_BUNDLE, tmp_path / "bundle"))
    text = (copy / file).read_text()
    assert old in text
    (copy / file).write_text(text.replace(old, new))
    with pytest.raises(BundleError, match="(?s).*") as caught:
        load_bundle(copy)
    assert error in str(caught.value)


def test_a_low_limit_in_models_yaml_loads_and_the_sizes_adapt(tmp_path):
    copy = Path(shutil.copytree(DEFAULT_BUNDLE, tmp_path / "bundle"))
    models = copy / "models.yaml"
    models.write_text(models.read_text().replace("compact_at: 400000", "compact_at: 30000"))
    bundle = load_bundle(copy)
    limit = bundle.context_rule("openrouter:deepseek/deepseek-v4.1-flash-1214").limit(None)
    assert bundle.orchestrator_compaction.fitted(limit).keep_recent == 3_750


def test_a_subagent_can_have_its_own_settings_and_texts(tmp_path):
    copy = Path(shutil.copytree(DEFAULT_BUNDLE, tmp_path / "bundle"))
    own = copy / "subagents" / "explorer"
    spec = own / "subagent.yaml"
    spec.write_text(
        spec.read_text().replace("remind_steps: 4", "remind_steps: 2\n  compact_at: 70000")
    )
    (own / "compaction").mkdir()
    (own / "compaction" / "report.md").write_text("Hurry. {{left}}.")
    loaded = load_bundle(copy).subagents["explorer"]
    assert (loaded.compaction.remind_steps, loaded.compaction.compact_at) == (2, 70_000)
    assert loaded.compaction.remind_before == 20_000
    assert loaded.compaction_texts.report == "Hurry. {{left}}."
    assert loaded.compaction_texts.summary == load_bundle().compaction_texts.summary
