import shutil

import pytest

from agent_harness.bundle import DEFAULT_BUNDLE, BundleError, Price, load_bundle
from agent_harness.contracts import Usage
from agent_harness.models import ModelSet, usage_from_message


@pytest.fixture
def copy(tmp_path):
    target = tmp_path / "harness"
    shutil.copytree(DEFAULT_BUNDLE, target)
    return target


def test_default_bundle_loads():
    bundle = load_bundle()
    assert bundle.profile(None) is bundle.profiles["default"]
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
        ("harness.yaml", "schema: 2", "schema: 2\nsurprise: true", "unknown key"),
        ("harness.yaml", "schema: 2", "schema: 1", "only schema 2"),
        ("harness.yaml", "model: [strong]", "model: [stong]", "model tag 'stong'"),
        ("harness.yaml", "model: [strong]", "model: strong", "wrong type"),
        ("harness.yaml", "max_steps: 400", "max_steps: lots", "wrong type"),
        ("harness.yaml", "check_in_every: 80", "check_in_every: -1", "at least 0"),
        (
            "subagents/explorer/subagent.yaml",
            "max_steps: 25",
            "max_steps: 25\n  check_in_every: 5",
            "unknown key",
        ),
        ("models.yaml", "models_openai:", "model_openai:", "unknown key"),
        ("models.yaml", "models_openai:", "models_default:", "not a usable name"),
        (
            "models.yaml",
            "models_openai:\n",
            "models_openai:\n  exploer: a:b\n",
            "unknown tag.*exploer",
        ),
        ("models.yaml", "openrouter:openai/gpt-6-luna", "mistral", "provider:model"),
        (
            "models.yaml",
            "weak: openrouter:openai/gpt-6-luna",
            "weak:",
            "models_openai has no model for explorer",
        ),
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


MODELS = """
models:
  strong: openrouter:a/big
  weak: openrouter:a/small
  explore: {explore}
  advisor: anthropic:wise
models_eu:
  strong: other:b/big
  weak: other:b/small
"""


@pytest.mark.parametrize(
    ("explore", "expected"),
    [("openrouter:c/finder", "openrouter:c/finder"), ("", "openrouter:a/small")],
)
def test_an_agent_gets_the_first_of_its_tags_that_is_filled(copy, explore, expected):
    (copy / "models.yaml").write_text(MODELS.format(explore=explore))
    bundle = load_bundle(copy)
    assert bundle.subagents["explorer"].model == ("explore", "weak")
    assert bundle.profile(None).roles == {
        "orchestrator": "openrouter:a/big",
        "explorer": expected,
        "worker": "openrouter:a/big",
    }
    # A variant falls back within itself, never to the default set.
    eu = bundle.profile("eu")
    assert eu.roles == {
        "orchestrator": "other:b/big",
        "explorer": "other:b/small",
        "worker": "other:b/big",
    }
    assert eu.label == "eu: big + small"


def test_only_models_in_use_need_an_api_key(copy, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    (copy / "models.yaml").write_text(MODELS.format(explore=""))
    bundle = load_bundle(copy)
    assert ModelSet(bundle, bundle.profile(None)).missing_api_keys() == ["OPENROUTER_API_KEY"]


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
