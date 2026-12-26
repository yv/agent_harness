"""Load the harness bundle: the directory of prompts and settings that defines agent behaviour.

Loading is strict. A missing file, an unknown key or an unknown contract, tool, strategy or
role name is an error that names the file, so a bad edit fails here and not mid-run.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from agent_harness.contracts import CONTRACTS
from agent_harness.tools.files import FILE_TOOLS
from agent_harness.tools.web import WEB_TOOLS

DEFAULT_BUNDLE = Path(__file__).resolve().parents[3] / "harness"

# The set of models under the plain key `models`; `models_NAME` is called NAME.
DEFAULT_PROFILE = "default"

# The window that is assumed where neither models.yaml nor the provider package knows it.
UNKNOWN_WINDOW = 200_000

# Roughly what a request holds right after a compaction besides the latest messages: prompt,
# tools, user turns and summary.
PROMPT_AND_SUMMARY = 15_000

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
    """Limits of one run. `max_tokens` leaves out input that was read from the cache."""

    max_steps: int
    max_tokens: int | None = None
    max_cost_usd: float | None = None
    # The orchestrator is told to review its plan each time it has made this many calls; 0 for never.
    check_in_every: int = 0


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
class ContextRule:
    """When a conversation with a model is compacted, from `context` in models.yaml."""

    compact_at: int
    # The largest share of the window that may be filled before.
    max_fill: float
    # The size of the window, where models.yaml states it.
    window: int | None = None

    def limit(self, window: int | None) -> int:
        """The size, in tokens of a whole request, at which to compact."""
        return min(self.compact_at, int(self.max_fill * (window or UNKNOWN_WINDOW)))


CONTEXT_DEFAULT = ContextRule(compact_at=400_000, max_fill=0.8)
COMPACTION_STRATEGIES = ("summarize", "report", "off")


@dataclass(frozen=True)
class Compaction:
    """What an agent does when its context gets long. Sizes are in tokens."""

    # `summarize`: replace older messages. `report`: hand in the result. `off`: go on; the
    # orchestrator is then compacted only when a request no longer fits the window.
    strategy: str
    # Earlier than the model's own limit; None to use that.
    compact_at: int | None
    remind_before: int
    # Also remind this many steps before the step limit (`report`).
    remind_steps: int
    # The latest user turns that stay word for word; None for all.
    keep_user_turns: int | None
    # A longer user turn is cut to its start and end.
    max_user_turn: int
    # The latest messages that stay: a number, or a share of `compact_at` below 1, but at
    # least `keep_recent_min`.
    keep_recent: int | float
    keep_recent_min: int
    history: bool

    def recent(self, compact_at: int) -> int:
        if self.keep_recent >= 1:
            return int(self.keep_recent)
        return max(int(self.keep_recent * compact_at), self.keep_recent_min)

    def fitted(self, limit: int) -> Compaction:
        """These settings for a model that is to be compacted at `limit`."""
        at = min(self.compact_at or limit, limit)
        # With a small limit the prompt and the summary take up much of it. More than a quarter
        # of the rest, and the next compaction follows within a few calls.
        most = max(at - PROMPT_AND_SUMMARY, at // 10) // 4
        remind = min(self.remind_before, most)
        recent = min(self.recent(at), most)
        return replace(self, compact_at=at, remind_before=remind, keep_recent=recent)


@dataclass(frozen=True)
class CompactionTexts:
    """The files under `compaction/`; a subagent can have its own version of each."""

    policy: str
    reminder: str
    summary: str
    resume: str
    history: str
    report: str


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
    compaction: Compaction
    compaction_texts: CompactionTexts
    uses: Uses = Uses()
    # Around the project's `AGENTS.md`; empty for a subagent that does not get it.
    project_instructions: str = ""


@dataclass(frozen=True)
class Bundle:
    path: Path
    hash: str
    profiles: dict[str, Profile]
    prices: dict[str, Price]
    orchestrator_prompt: str
    # Around the project's `AGENTS.md`, where there is one.
    project_instructions: str
    # What it is told every `check_in_every` calls.
    orchestrator_check_in: str
    orchestrator_budget: Budget
    orchestrator_repeat_limit: int
    tool_result_max_chars: int
    subagents: dict[str, SubagentSpec]
    tool_descriptions: dict[str, str]
    # By `provider:model`; `default` holds for the others.
    context: dict[str, ContextRule]
    orchestrator_compaction: Compaction
    compaction_texts: CompactionTexts
    orchestrator_uses: Uses = Uses()

    def context_rule(self, model: str) -> ContextRule:
        return self.context.get(model, self.context["default"])

    def profile(self, name: str | None) -> Profile:
        key = name or DEFAULT_PROFILE
        if key not in self.profiles:
            known = ", ".join(sorted(self.profiles))
            raise BundleError(f"models.yaml: unknown profile '{key}' (known: {known})")
        return self.profiles[key]


def render(template: str, **slots: str) -> str:
    """Fill `{{name}}` slots. Prompts carry named slots only, no logic."""
    # In one pass, so that a value which itself holds `{{name}}` stays as it is.
    return re.sub(r"\{\{(\w+)\}\}", lambda m: slots.get(m[1], m[0]), template)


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


def _budget(section: _Section, *, check_in: bool = False) -> Budget:
    budget = Budget(
        max_steps=section.take("max_steps", int),
        max_tokens=section.take("max_tokens", int, None),
        max_cost_usd=section.take("max_cost_usd", (int, float), None),
        check_in_every=_positive(section, "check_in_every", 0, least=0) if check_in else 0,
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


def _positive(section: _Section, key: str, default: Any = ..., *, least: int = 1) -> int | None:
    value = section.take(key, int, default)
    if value is not None and value is not default and value < least:
        raise BundleError(f"{section.where}: '{key}' must be at least {least}")
    return value


def _compaction(section: _Section, default: Compaction | None) -> Compaction:
    """A `compaction` block. What it does not set is as in `default`, if there is one."""

    def known(key: str) -> Any:
        return getattr(default, key) if default else ...

    strategy = section.take("strategy", str, known("strategy"))
    if strategy not in COMPACTION_STRATEGIES:
        raise BundleError(
            f"{section.where}: unknown strategy '{strategy}' "
            f"(known: {', '.join(COMPACTION_STRATEGIES)})"
        )
    unset = object()
    turns = section.take("keep_user_turns", (int, str), unset)
    if turns is unset:
        turns = default.keep_user_turns if default else None
    elif turns == "all":
        turns = None
    elif not isinstance(turns, int) or turns < 1:
        raise BundleError(f"{section.where}: 'keep_user_turns' must be 'all' or a number of tokens")
    recent = section.take("keep_recent", (int, float), known("keep_recent"))
    if recent <= 0 or (recent >= 1 and not isinstance(recent, int)):
        raise BundleError(
            f"{section.where}: 'keep_recent' must be a number of tokens, or a share below 1"
        )
    result = Compaction(
        strategy=strategy,
        compact_at=_positive(section, "compact_at", default.compact_at if default else None),
        remind_before=_positive(section, "remind_before", known("remind_before"), least=0),
        remind_steps=_positive(
            section, "remind_steps", default.remind_steps if default else 0, least=0
        ),
        keep_user_turns=turns,
        max_user_turn=_positive(section, "max_user_turn", known("max_user_turn")),
        keep_recent=recent,
        keep_recent_min=_positive(section, "keep_recent_min", known("keep_recent_min"), least=0),
        history=section.take("history", bool, known("history")),
    )
    section.done()
    return result


def _compaction_texts(*directories: Path) -> CompactionTexts:
    """Each text from the first of the directories that has it."""
    texts = {}
    for name in CompactionTexts.__dataclass_fields__:
        files = [directory / f"{name}.md" for directory in directories]
        texts[name] = _read(next((f for f in files if f.is_file()), files[-1])).strip()
    return CompactionTexts(**texts)


def _context_rules(section: _Section) -> dict[str, ContextRule]:
    default = CONTEXT_DEFAULT
    if "default" in section.remaining():
        default = _context_rule(section.section("default"), default, window=False)
    rules = {"default": default}
    for model in section.remaining():
        if ":" not in model:
            raise BundleError(f"{section.where}: '{model}' is not a 'provider:model'")
        rules[model] = _context_rule(section.section(model), default)
    section.done()
    return rules


def _context_rule(section: _Section, default: ContextRule, *, window: bool = True) -> ContextRule:
    rule = ContextRule(
        compact_at=_positive(section, "compact_at", default.compact_at),
        max_fill=section.take("max_fill", (int, float), default.max_fill),
        window=_positive(section, "window", None) if window else None,
    )
    section.done()
    if not 0 < rule.max_fill <= 1:
        raise BundleError(f"{section.where}: 'max_fill' must be above 0 and at most 1")
    return rule


def _check_compaction(agent: str, compaction: Compaction, model: str, rule: ContextRule) -> None:
    """Refuse a number of tokens to keep that leaves nothing to compact, as far as models.yaml
    tells. The other sizes adapt to the limit (`Compaction.fitted`)."""
    if compaction.strategy != "summarize" or compaction.keep_recent < 1:
        return
    at = rule.limit(rule.window) if rule.window else rule.compact_at
    at = min(at, compaction.compact_at or at)
    needed = compaction.remind_before + int(compaction.keep_recent)
    if needed >= at:
        raise BundleError(
            f"{agent}: compaction with {model} starts at {at} tokens, but remind_before and "
            f"keep_recent already need {needed}"
        )


def _load_models(
    root: Path,
) -> tuple[dict[str, dict[str, str | None]], dict[str, Price], dict[str, ContextRule]]:
    """The model sets by name, with None for a tag that is declared but not filled; prices;
    when to compact."""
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
    context = _context_rules(_Section(models.take("context", dict, {}), "models.yaml: context"))
    models.done()
    return sets, prices, context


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
    root: Path, name: str, tool_descriptions: dict[str, str], defaults: Uses, compaction: Compaction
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
        if tool not in tool_descriptions and tool not in FILE_TOOLS:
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

    block = _Section(spec.take("compaction", dict, {}), f"{where}: compaction")
    compaction = _compaction(block, compaction)
    if compaction.strategy == "summarize":
        raise BundleError(
            f"{where}: compaction: a subagent cannot use the strategy 'summarize' yet; "
            "set 'report' or 'off'"
        )

    rules_file = directory / "project_instructions.md"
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
        compaction=compaction,
        compaction_texts=_compaction_texts(directory / "compaction", root / "compaction"),
        uses=_uses(spec, defaults),
        project_instructions=_read(rules_file) if rules_file.is_file() else "",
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

    model_sets, prices, context = _load_models(root)
    tool_descriptions = {
        file.stem: file.read_text(encoding="utf-8").strip()
        for file in sorted((root / "tools").glob("*.md"))
    }
    for name in WEB_TOOLS:
        if name not in tool_descriptions:
            raise BundleError(f"bundle file missing: {root / 'tools' / name}.md")

    compaction = _compaction(manifest.section("compaction"), None)
    orchestrator = manifest.section("orchestrator")
    agents = {"orchestrator": _model_tags(orchestrator)}
    orchestrator_budget = _budget(orchestrator.section("budget"), check_in=True)
    orchestrator_repeat_limit = _repeat_limit(orchestrator.section("loop_guard"))
    orchestrator_uses = _uses(orchestrator, Uses())
    block = _Section(
        orchestrator.take("compaction", dict, {}), "harness.yaml: orchestrator: compaction"
    )
    orchestrator_compaction = _compaction(block, compaction)
    if orchestrator_compaction.strategy == "report":
        raise BundleError(f"{block.where}: the strategy 'report' is for subagents")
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
        name: _load_subagent(root, name, tool_descriptions, subagent_uses, compaction)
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
    compactions = {"orchestrator": orchestrator_compaction} | {
        name: spec.compaction for name, spec in subagents.items()
    }
    for profile in profiles.values():
        for agent, model in profile.roles.items():
            rule = context.get(model, context["default"])
            _check_compaction(agent, compactions[agent], model, rule)

    return Bundle(
        path=root,
        hash=bundle_hash(root),
        profiles=profiles,
        prices=prices,
        orchestrator_prompt=_read(root / "orchestrator" / "prompt.md"),
        project_instructions=_read(root / "orchestrator" / "project_instructions.md"),
        orchestrator_check_in=_read(root / "orchestrator" / "check_in.md").strip(),
        orchestrator_budget=orchestrator_budget,
        orchestrator_repeat_limit=orchestrator_repeat_limit,
        tool_result_max_chars=tool_result_max_chars,
        subagents=subagents,
        tool_descriptions=tool_descriptions,
        context=context,
        orchestrator_compaction=orchestrator_compaction,
        compaction_texts=_compaction_texts(root / "compaction"),
        orchestrator_uses=orchestrator_uses,
    )
