"""Load the harness bundle: the directory of prompts and settings that defines agent behaviour.

Loading is strict. A missing file, an unknown key or an unknown contract, tool, strategy or
role name is an error that names the file, so a bad edit fails here and not mid-run.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from agent_harness.contracts import CONTRACTS
from agent_harness.tools.web import WEB_TOOLS

DEFAULT_BUNDLE = Path(__file__).resolve().parents[3] / "harness"

# The set of models under the plain key `models`; `models_NAME` is called NAME.
DEFAULT_PROFILE = "default"

STRATEGY_CONDITIONS = (
    "has_stacktrace",
    "has_symbols",
    "has_quoted_text",
    "kind_locate",
    "kind_explain",
    "kind_impact",
    "kind_edit_localization",
)


class BundleError(ValueError):
    """The bundle directory is missing a file or holds an invalid value."""


@dataclass(frozen=True)
class Budget:
    max_steps: int
    max_tokens: int | None = None
    max_cost_usd: float | None = None


@dataclass(frozen=True)
class Price:
    """USD per million tokens."""

    input: float
    output: float
    cache_read: float | None = None
    cache_write: float | None = None


@dataclass(frozen=True)
class Profile:
    """One set of models from models.yaml, and what each agent gets from it."""

    name: str
    # The filled tags of the set.
    tags: dict[str, str]
    # Agent name -> model, resolved from the tags the agent asks for.
    roles: dict[str, str]

    def model_for(self, role: str) -> str:
        try:
            return self.roles[role]
        except KeyError:
            raise BundleError(f"models.yaml: no agent '{role}' in this bundle") from None

    @property
    def label(self) -> str:
        """The name with the models in use, for a selector: `openai: gpt-6.2-sol + gpt-6-luna`."""
        models = dict.fromkeys(model.split(":", 1)[1] for model in self.roles.values())
        return f"{self.name}: {' + '.join(model.rsplit('/', 1)[-1] for model in models)}"

    @property
    def description(self) -> str:
        return ", ".join(f"{role}: {model}" for role, model in self.roles.items())


@dataclass(frozen=True)
class Uses:
    """Whether an agent gets the skills and the MCP servers that the user has installed."""

    skills: bool = True
    mcp: bool = True


@dataclass(frozen=True)
class StrategyRule:
    use: tuple[str, ...]
    when: str | None = None


@dataclass(frozen=True)
class SubagentSpec:
    name: str
    description: str
    model: tuple[str, ...]
    input: str
    output: str
    tools: tuple[str, ...]
    budget: Budget
    repeat_limit: int
    summary_max_chars: int
    evidence_check: bool
    strategy_rules: tuple[StrategyRule, ...]
    strategies: dict[str, str]
    prompt: str
    uses: Uses = Uses()


@dataclass(frozen=True)
class Bundle:
    path: Path
    hash: str
    profiles: dict[str, Profile]
    prices: dict[str, Price]
    orchestrator_prompt: str
    # Around the project's `AGENTS.md`, where there is one.
    project_instructions: str
    orchestrator_budget: Budget
    orchestrator_repeat_limit: int
    tool_result_max_chars: int
    subagents: dict[str, SubagentSpec]
    tool_descriptions: dict[str, str]
    orchestrator_uses: Uses = Uses()

    def profile(self, name: str | None) -> Profile:
        key = name or DEFAULT_PROFILE
        if key not in self.profiles:
            known = ", ".join(sorted(self.profiles))
            raise BundleError(f"models.yaml: unknown profile '{key}' (known: {known})")
        return self.profiles[key]


def render(template: str, **slots: str) -> str:
    """Fill `{{name}}` slots. Prompts carry named slots only, no logic."""
    for key, value in slots.items():
        template = template.replace("{{" + key + "}}", value)
    return template


def bundle_hash(path: Path) -> str:
    """First 16 hex characters of a SHA-256 over every file's relative path and bytes."""
    digest = hashlib.sha256()
    for file in sorted(p for p in path.rglob("*") if p.is_file()):
        digest.update(file.relative_to(path).as_posix().encode())
        digest.update(b"\0")
        digest.update(file.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()[:16]


def _read(path: Path) -> str:
    if not path.is_file():
        raise BundleError(f"bundle file missing: {path}")
    return path.read_text(encoding="utf-8")


class _Section:
    """A YAML mapping that must be consumed completely: leftover keys are errors."""

    def __init__(self, data: Any, where: str) -> None:
        if not isinstance(data, dict):
            raise BundleError(f"{where}: expected a mapping")
        self._data = dict(data)
        self.where = where

    def take(self, key: str, kind: type | tuple[type, ...], default: Any = ...) -> Any:
        if key not in self._data:
            if default is ...:
                raise BundleError(f"{self.where}: missing '{key}'")
            return default
        value = self._data.pop(key)
        # bool is an int in Python; do not let `true` pass as a number.
        if isinstance(value, bool) and bool not in (kind if isinstance(kind, tuple) else (kind,)):
            raise BundleError(f"{self.where}: '{key}' has the wrong type")
        if not isinstance(value, kind):
            raise BundleError(f"{self.where}: '{key}' has the wrong type")
        return value

    def remaining(self) -> list[str]:
        """The keys not taken yet."""
        return [str(key) for key in self._data]

    def section(self, key: str) -> _Section:
        return _Section(self.take(key, dict), f"{self.where}: {key}")

    def done(self) -> None:
        if self._data:
            raise BundleError(f"{self.where}: unknown key(s) {', '.join(sorted(self._data))}")


def _load_yaml(path: Path) -> _Section:
    return _Section(yaml.safe_load(_read(path)), path.name)


def _budget(section: _Section) -> Budget:
    budget = Budget(
        max_steps=section.take("max_steps", int),
        max_tokens=section.take("max_tokens", int, None),
        max_cost_usd=section.take("max_cost_usd", (int, float), None),
    )
    section.done()
    if budget.max_steps < 1:
        raise BundleError(f"{section.where}: max_steps must be at least 1")
    return budget


def _repeat_limit(section: _Section) -> int:
    limit = section.take("repeat_limit", int)
    section.done()
    if limit < 2:
        raise BundleError(f"{section.where}: repeat_limit must be at least 2")
    return limit


def _uses(section: _Section, default: Uses) -> Uses:
    """The opt-outs `skills: false` and `mcp: false`; what is not set is as in `default`."""
    return Uses(
        skills=section.take("skills", bool, default.skills),
        mcp=section.take("mcp", bool, default.mcp),
    )


def _load_models(root: Path) -> tuple[dict[str, dict[str, str | None]], dict[str, Price]]:
    """The model sets by name, with None for a tag that is declared but not filled; prices."""
    models = _load_yaml(root / "models.yaml")
    sets = {DEFAULT_PROFILE: _model_set(models, "models")}
    for key in models.remaining():
        if not key.startswith("models_"):
            continue
        name = key.removeprefix("models_")
        if not name or name in sets:
            raise BundleError(f"models.yaml: '{key}' is not a usable name for a set of models")
        sets[name] = _model_set(models, key)
        unknown = sorted(set(sets[name]) - set(sets[DEFAULT_PROFILE]))
        if unknown:
            raise BundleError(
                f"models.yaml: {key}: unknown tag(s) {', '.join(unknown)}; a tag must be "
                "listed under 'models' too, if only with an empty value"
            )

    prices: dict[str, Price] = {}
    for model, entry in models.take("prices", dict, {}).items():
        section = _Section(entry, f"models.yaml: prices.{model}")
        number = (int, float)
        prices[model] = Price(
            input=section.take("input", number),
            output=section.take("output", number),
            cache_read=section.take("cache_read", number, None),
            cache_write=section.take("cache_write", number, None),
        )
        section.done()
    models.done()
    return sets, prices


def _model_set(models: _Section, key: str) -> dict[str, str | None]:
    tags = models.take(key, dict)
    for tag, model in tags.items():
        if not isinstance(tag, str):
            raise BundleError(f"models.yaml: {key}: tag {tag!r} is not a string")
        if model is None:
            continue
        provider, _, name = model.partition(":") if isinstance(model, str) else ("", "", "")
        if not provider or not name:
            raise BundleError(f"models.yaml: {key}.{tag} must be 'provider:model', got {model!r}")
    return dict(tags)


def _model_tags(section: _Section) -> tuple[str, ...]:
    """The tags an agent asks for, in order of preference."""
    tags = section.take("model", list)
    if not tags or not all(isinstance(tag, str) for tag in tags):
        raise BundleError(f"{section.where}: 'model' must be a list of tags from models.yaml")
    return tuple(tags)


def _profile(
    name: str, models: dict[str, str | None], agents: dict[str, tuple[str, ...]]
) -> Profile:
    """Give each agent the model of the first of its tags that the set fills."""
    roles = {}
    for agent, tags in agents.items():
        model = next((models[tag] for tag in tags if models.get(tag)), None)
        if model is None:
            key = "models" if name == DEFAULT_PROFILE else f"models_{name}"
            raise BundleError(
                f"models.yaml: {key} has no model for {agent}, which asks for [{', '.join(tags)}]"
            )
        roles[agent] = model
    return Profile(name=name, tags={t: m for t, m in models.items() if m}, roles=roles)


def _load_subagent(
    root: Path, name: str, tool_descriptions: dict[str, str], defaults: Uses
) -> SubagentSpec:
    directory = root / "subagents" / name
    spec = _load_yaml(directory / "subagent.yaml")
    where = f"subagents/{name}/subagent.yaml"
    spec.where = where
    if spec.take("name", str) != name:
        raise BundleError(f"{where}: 'name' must equal the directory name '{name}'")

    contracts = {key: spec.take(key, str) for key in ("input", "output")}
    for key, contract in contracts.items():
        if contract not in CONTRACTS:
            raise BundleError(f"{where}: unknown {key} contract '{contract}'")

    tools = tuple(spec.take("tools", list))
    for tool in tools:
        if tool not in tool_descriptions:
            raise BundleError(f"{where}: tool '{tool}' has no description file tools/{tool}.md")

    strategies = {
        file.stem: file.read_text(encoding="utf-8")
        for file in sorted((directory / "strategies").glob("*.md"))
    }
    rules = []
    for index, entry in enumerate(spec.take("strategy_rules", list, [])):
        rule = _Section(entry, f"{where}: strategy_rules[{index}]")
        use = rule.take("use", (str, list))
        when = rule.take("when", str, None)
        rule.done()
        use = (use,) if isinstance(use, str) else tuple(use)
        for strategy in use:
            if strategy not in strategies:
                raise BundleError(f"{rule.where}: no strategy file strategies/{strategy}.md")
        if when is not None and when not in STRATEGY_CONDITIONS:
            raise BundleError(
                f"{rule.where}: unknown condition '{when}' (known: {', '.join(STRATEGY_CONDITIONS)})"
            )
        rules.append(StrategyRule(use=use, when=when))

    result = SubagentSpec(
        name=name,
        description=spec.take("description", str).strip(),
        model=_model_tags(spec),
        input=contracts["input"],
        output=contracts["output"],
        tools=tools,
        budget=_budget(spec.section("budget")),
        repeat_limit=_repeat_limit(spec.section("loop_guard")),
        summary_max_chars=spec.take("summary_max_chars", int, 1200),
        evidence_check=spec.take("evidence_check", bool, True),
        strategy_rules=tuple(rules),
        strategies=strategies,
        prompt=_read(directory / "prompt.md"),
        uses=_uses(spec, defaults),
    )
    spec.done()
    return result


def load_bundle(path: str | Path | None = None) -> Bundle:
    root = Path(path).expanduser().resolve() if path else DEFAULT_BUNDLE
    if not root.is_dir():
        raise BundleError(f"bundle directory not found: {root}")

    # First, so that a bundle in an older format is reported as that.
    manifest = _load_yaml(root / "harness.yaml")
    if manifest.take("schema", int) != 2:
        raise BundleError("harness.yaml: this version reads only schema 2")

    model_sets, prices = _load_models(root)
    tool_descriptions = {
        file.stem: file.read_text(encoding="utf-8").strip()
        for file in sorted((root / "tools").glob("*.md"))
    }
    for name in WEB_TOOLS:
        if name not in tool_descriptions:
            raise BundleError(f"bundle file missing: {root / 'tools' / name}.md")

    orchestrator = manifest.section("orchestrator")
    agents = {"orchestrator": _model_tags(orchestrator)}
    orchestrator_budget = _budget(orchestrator.section("budget"))
    orchestrator_repeat_limit = _repeat_limit(orchestrator.section("loop_guard"))
    orchestrator_uses = _uses(orchestrator, Uses())
    orchestrator.done()
    tool_results = manifest.section("tool_results")
    tool_result_max_chars = tool_results.take("max_chars", int)
    tool_results.done()
    defaults = _Section(
        manifest.take("subagent_defaults", dict, {}), "harness.yaml: subagent_defaults"
    )
    subagent_uses = _uses(defaults, Uses())
    defaults.done()
    subagents = {
        name: _load_subagent(root, name, tool_descriptions, subagent_uses)
        for name in manifest.take("subagents", list)
    }
    manifest.done()

    every_use = [orchestrator_uses, *(spec.uses for spec in subagents.values())]
    if any(uses.skills for uses in every_use) and "read_skill" not in tool_descriptions:
        raise BundleError(f"bundle file missing: {root / 'tools' / 'read_skill.md'}")

    agents |= {name: spec.model for name, spec in subagents.items()}
    for agent, tags in agents.items():
        for tag in tags:
            if tag not in model_sets[DEFAULT_PROFILE]:
                raise BundleError(f"{agent} asks for model tag '{tag}', not listed in models.yaml")
    profiles = {name: _profile(name, models, agents) for name, models in model_sets.items()}

    return Bundle(
        path=root,
        hash=bundle_hash(root),
        profiles=profiles,
        prices=prices,
        orchestrator_prompt=_read(root / "orchestrator" / "prompt.md"),
        project_instructions=_read(root / "orchestrator" / "project_instructions.md"),
        orchestrator_budget=orchestrator_budget,
        orchestrator_repeat_limit=orchestrator_repeat_limit,
        tool_result_max_chars=tool_result_max_chars,
        subagents=subagents,
        tool_descriptions=tool_descriptions,
        orchestrator_uses=orchestrator_uses,
    )
