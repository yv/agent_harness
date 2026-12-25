import shutil

import pytest

from agent_harness.bundle import DEFAULT_BUNDLE, BundleError, Price, load_bundle
from agent_harness.contracts import Usage
from agent_harness.models import usage_from_message


@pytest.fixture
def copy(tmp_path):
    target = tmp_path / "harness"
    shutil.copytree(DEFAULT_BUNDLE, target)
    return target


def test_default_bundle_loads():
    bundle = load_bundle()
    assert bundle.default_profile == "default"
    explorer = bundle.subagents["explorer"]
    assert explorer.input == "ExplorerTask"
    assert set(explorer.tools) <= set(bundle.tool_descriptions)
    assert explorer.strategy_rules[-1].when is None
    assert len(bundle.hash) == 16


def test_hash_changes_with_any_file(copy):
    before = load_bundle(copy).hash
    (copy / "orchestrator" / "prompt.md").write_text("changed {{cwd}}")
    assert load_bundle(copy).hash != before


@pytest.mark.parametrize(
    ("file", "old", "new", "message"),
    [
        ("harness.yaml", "schema: 1", "schema: 1\nsurprise: true", "unknown key"),
        ("harness.yaml", "max_steps: 80", "max_steps: lots", "wrong type"),
        ("models.yaml", "default_profile: default", "default_profile: nope", "not defined"),
        ("subagents/explorer/subagent.yaml", "input: ExplorerTask", "input: Nope", "unknown input"),
        (
            "subagents/explorer/subagent.yaml",
            "list_dir, ",
            "list_dir, teleport, ",
            "no description",
        ),
        ("subagents/explorer/subagent.yaml", "use: impact", "use: guess", "no strategy file"),
        (
            "subagents/explorer/subagent.yaml",
            "when: kind_impact",
            "when: sunny",
            "unknown condition",
        ),
    ],
)
def test_bad_edits_fail_on_load(copy, file, old, new, message):
    path = copy / file
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new, 1))
    with pytest.raises(BundleError, match=message):
        load_bundle(copy)


def test_missing_file_is_named(copy):
    (copy / "subagents" / "explorer" / "prompt.md").unlink()
    with pytest.raises(BundleError, match="prompt.md"):
        load_bundle(copy)


class _Message:
    def __init__(self, usage, response=None):
        self.usage_metadata = usage
        self.response_metadata = response or {}


def test_cost_prefers_what_the_provider_reported():
    message = _Message({"input_tokens": 1000, "output_tokens": 100}, {"cost": 0.0042})
    usage = usage_from_message(message, Price(input=1.0, output=2.0))
    assert (usage.input, usage.output, usage.cost_usd) == (1000, 100, 0.0042)


def test_cost_from_price_table_discounts_cached_input():
    message = _Message(
        {
            "input_tokens": 1_000_000,
            "output_tokens": 100_000,
            "input_token_details": {"cache_read": 400_000},
        }
    )
    usage = usage_from_message(message, Price(input=2.0, output=10.0, cache_read=0.1))
    assert usage.cost_usd == pytest.approx(0.6 * 2.0 + 0.4 * 0.1 + 0.1 * 10.0)
    assert usage.cache_read == 400_000


def test_unknown_price_is_counted_not_guessed():
    usage = usage_from_message(_Message({"input_tokens": 10, "output_tokens": 1}), None)
    assert (usage.cost_usd, usage.unpriced_calls) == (0.0, 1)
    total = Usage()
    total.add(usage)
    total.add(usage)
    assert (total.input, total.unpriced_calls, total.llm_calls) == (20, 2, 2)
