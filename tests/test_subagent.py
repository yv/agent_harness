"""The subagent runner and its guard rails, with a scripted model."""

import dataclasses
import json

import pytest
from fakes import FIXTURE_REPO, ScriptedModel, call
from langchain_core.messages import AIMessage

from agent_harness.bundle import Budget, load_bundle
from agent_harness.contracts import ExplorerTask
from agent_harness.models import ModelSet
from agent_harness.runtime import HarnessContext, render_handoff, run_subagent
from agent_harness.trace import TraceRecorder

TASK = ExplorerTask(
    question="Why does the discount code SAVE10 increase the total? See apply_discount.",
    kind="edit_localization",
)
GOOD = {
    "answer": "apply_discount adds the rate instead of subtracting it.",
    "locations": [
        {
            "path": "pkg/pricing.py",
            "start_line": 4,
            "end_line": 8,
            "role": "edit_site",
            "why": "multiplies by 1 + rate",
        }
    ],
}


def run(tmp_path, replies, *, budget=None, repeat_limit=None):
    bundle = load_bundle()
    spec = bundle.subagents["explorer"]
    spec = dataclasses.replace(
        spec,
        budget=budget or spec.budget,
        repeat_limit=repeat_limit or spec.repeat_limit,
    )
    bundle = dataclasses.replace(bundle, subagents={"explorer": spec})
    model = ScriptedModel(replies=list(replies))
    recorder = TraceRecorder(tmp_path / "sessions")
    ctx = HarnessContext(
        bundle=bundle,
        models=ModelSet(bundle, bundle.profile(None), instances={"explorer": model}),
        cwd=FIXTURE_REPO,
        recorder=recorder,
        handoff_dir=tmp_path / "handoffs",
    )

    async def go():
        result = await run_subagent(
            ctx,
            "explorer",
            TASK,
            config={"configurable": {"thread_id": "t1"}, "callbacks": [recorder]},
        )
        events = [
            json.loads(line)
            for line in (tmp_path / "sessions" / "t1" / "events.jsonl").read_text().splitlines()
        ]
        return result, model, events

    return go()


async def test_report_is_validated_checked_and_stored(tmp_path):
    cited_unread = {**GOOD["locations"][0], "path": "pkg/cart.py", "start_line": 18, "end_line": 22}
    result, model, events = await run(
        tmp_path,
        [
            call("read_span", path="pkg/pricing.py", start=1, end=8),
            call("submit_report", **{**GOOD, "locations": [*GOOD["locations"], cited_unread]}),
        ],
    )
    assert result.status == "ok"
    assert [(e.path, e.start_line, e.symbol) for e in result.evidence] == [
        ("pkg/pricing.py", 4, "apply_discount")
    ]
    assert result.payload["dropped_locations"] == ["pkg/cart.py:18-22: never shown by a tool"]
    assert result.payload["strategies_used"] == ["hierarchical"]
    assert result.usage.llm_calls == 2 and result.usage.tool_calls == 1

    # The task message carries the strategy and the pre-pass results.
    first_message = model.seen[0][1].text
    assert "## Strategy: hierarchical" in first_message
    assert "pkg/pricing.py  (mentions: apply_discount" in first_message

    stored = json.loads((tmp_path / "handoffs" / f"{result.handoff_id}.json").read_text())
    assert stored["task"]["kind"] == "edit_localization"
    assert stored["result"]["evidence"][0]["path"] == "pkg/pricing.py"

    kinds = [e["type"] for e in events]
    assert kinds[0] == "handoff_in" and kinds[-1] == "handoff_out"
    assert kinds.count("llm_call") == 2 and kinds.count("tool_call") == 2
    assert all(e["handoff_id"] == result.handoff_id and e["agent"] == "explorer" for e in events)
    # The second model call logs only what was added to the conversation.
    second = [e for e in events if e["type"] == "llm_call"][1]
    assert second["prefix_len"] == 2 and len(second["new_messages"]) == 2

    text = render_handoff(result)
    assert "[explorer] status: ok" in text
    assert "- pkg/pricing.py:4-8 (apply_discount) — multiplies by 1 + rate" in text
    assert f"/handoffs/{result.handoff_id}.json" in text


async def test_pre_pass_results_count_as_seen(tmp_path):
    # find_symbol in the pre-pass is not run for `hierarchical`, but the candidate list is
    # not a span either: citing without reading is dropped.
    result, _, _ = await run(tmp_path, [call("submit_report", **GOOD)])
    assert result.status == "ok"
    assert result.evidence == []
    assert "discarded" in result.open_questions[-1]


async def test_invalid_report_gets_one_repair(tmp_path):
    result, _, events = await run(
        tmp_path,
        [
            call("read_span", path="pkg/pricing.py", start=1, end=8),
            call("submit_report", locations=GOOD["locations"]),  # no answer
            call("submit_report", **GOOD),
        ],
    )
    assert result.status == "ok"
    repairs = [e for e in events if e["type"] == "contract_repair"]
    assert len(repairs) == 1 and "answer" in repairs[0]["error"]


async def test_report_without_locations_is_sent_back(tmp_path):
    result, model, _ = await run(
        tmp_path,
        [
            call("read_span", path="pkg/pricing.py", start=1, end=8),
            call("submit_report", answer="It is in pkg/pricing.py lines 4 to 8."),
            call("submit_report", **GOOD),
        ],
    )
    assert "`locations` is empty" in model.seen[2][-1].text
    assert result.status == "ok" and len(result.evidence) == 1


async def test_report_invalid_twice_fails_with_what_was_read(tmp_path):
    result, _, _ = await run(
        tmp_path,
        [
            call("read_span", path="pkg/pricing.py", start=1, end=8),
            call("submit_report", locations=[]),
            call("submit_report", locations=[]),
        ],
    )
    assert result.status == "partial"
    assert result.stop_reason.startswith("contract")
    assert [(e.path, e.start_line, e.end_line) for e in result.evidence] == [
        ("pkg/pricing.py", 1, 8)
    ]


async def test_step_budget_forces_a_final_report(tmp_path):
    result, model, events = await run(
        tmp_path,
        [
            call("read_span", path="pkg/pricing.py", start=1, end=4),
            call("read_span", path="pkg/pricing.py", start=5, end=8),
            call("submit_report", **GOOD),
        ],
        budget=Budget(max_steps=2),
    )
    assert result.status == "partial"
    assert result.stop_reason == "budget: step limit of 2 reached"
    assert result.evidence[0].path == "pkg/pricing.py"
    # The last call offered only the submit tool and said why.
    assert model.offered[-1] == ["submit_report"]
    assert "You must stop now" in model.seen[-1][-1].text
    assert [e["type"] for e in events].count("budget") == 1


async def test_budget_without_report_returns_spans_read(tmp_path):
    result, _, _ = await run(
        tmp_path,
        [
            call("read_span", path="pkg/cart.py", start=13, end=15),
            AIMessage(content="I think it is in pricing."),
        ],
        budget=Budget(max_steps=1),
    )
    assert result.status == "partial"
    assert "No report was produced" in result.summary
    assert [(e.path, e.symbol) for e in result.evidence] == [("pkg/cart.py", "Cart.total")]


async def test_cost_budget_uses_reported_usage(tmp_path):
    expensive = call("read_span", path="pkg/pricing.py", start=1, end=4)
    expensive.usage_metadata = {"input_tokens": 900, "output_tokens": 100, "total_tokens": 1000}
    result, _, _ = await run(
        tmp_path,
        [expensive, call("submit_report", **GOOD)],
        budget=Budget(max_steps=10, max_tokens=500),
    )
    assert result.stop_reason == "budget: token limit of 500 reached"
    assert (result.usage.input, result.usage.output) == (900, 100)
    assert result.usage.unpriced_calls == 2


async def test_loop_guard_warns_then_stops(tmp_path):
    same = lambda i: call("search_text", call_id=f"c{i}", regex="rate")
    result, model, events = await run(
        tmp_path,
        [
            same(1),
            same(2),
            same(3),
            same(4),
            call("submit_report", **{**GOOD, "locations": [], "nothing_found": True}),
        ],
    )
    guard = [(e["action"]) for e in events if e["type"] == "loop_guard"]
    assert guard == ["warn", "stop"]
    # The third identical call was refused, not run.
    refused = model.seen[3][-1]
    assert refused.type == "tool" and "the same call again" in refused.text
    assert result.status == "partial"
    assert result.stop_reason.startswith("loop guard")
    assert result.usage.tool_calls == 2


async def test_model_failure_becomes_a_failed_result(tmp_path):
    result, _, events = await run(tmp_path, [])
    assert result.status == "failed" and result.stop_reason == "error"
    assert "ran out of replies" in result.summary
    assert events[-1]["type"] == "handoff_out"


async def test_wrong_task_type_is_a_programming_error(tmp_path):
    bundle = load_bundle()
    ctx = HarnessContext(
        bundle=bundle, models=ModelSet(bundle, bundle.profile(None)), cwd=FIXTURE_REPO
    )
    with pytest.raises(TypeError, match="takes ExplorerTask"):
        await run_subagent(ctx, "explorer", TASK.model_copy().model_dump())  # type: ignore[arg-type]
