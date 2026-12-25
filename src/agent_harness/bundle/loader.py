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
    name: str
    label: str
    roles: dict[str, str]

    def model_for(self, role: str) -> str:
        try:
            return self.roles[role]
        except KeyError:
            raise BundleError(f"models.yaml: profile '{self.name}' has no role '{role}'") from None

    @property
    def providers(self) -> set[str]:
        return {model.split(":", 1)[0] for model in self.roles.values()}


@dataclass(frozen=True)
class StrategyRule:
    use: tuple[str, ...]
    when: str | None = None


@dataclass(frozen=True)
class SubagentSpec:
    name: str
    description: str
    model_role: str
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


@dataclass(frozen=True)
class Bundle:
    path: Path
    hash: str
    default_profile: str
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

    def profile(self, name: str | None) -> Profile:
        key = name or self.default_profile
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


def _load_models(root: Path) -> tuple[str, dict[str, Profile], dict[str, Price]]:
    models = _load_yaml(root / "models.yaml")
    profiles: dict[str, Profile] = {}
    for name, entry in models.take("profiles", dict).items():
        section = _Section(entry, f"models.yaml: profiles.{name}")
        roles = section.take("roles", dict)
        label = section.take("label", str, name)
        section.done()
        for role, model in roles.items():
            if not isinstance(model, str) or ":" not in model:
                raise BundleError(
                    f"models.yaml: {name}.{role} must be 'provider:model', got {model!r}"
                )
        profiles[name] = Profile(name=name, label=label, roles=dict(roles))
    if not profiles:
        raise BundleError("models.yaml: no profiles defined")
    default_profile = models.take("default_profile", str, next(iter(profiles)))
    if default_profile not in profiles:
        raise BundleError(f"models.yaml: default_profile '{default_profile}' is not defined")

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
    return default_profile, profiles, prices


def _load_subagent(root: Path, name: str, tool_descriptions: dict[str, str]) -> SubagentSpec:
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
        model_role=spec.take("model_role", str),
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
    )
    spec.done()
    return result


def load_bundle(path: str | Path | None = None) -> Bundle:
    root = Path(path).expanduser().resolve() if path else DEFAULT_BUNDLE
    if not root.is_dir():
        raise BundleError(f"bundle directory not found: {root}")

    default_profile, profiles, prices = _load_models(root)
    tool_descriptions = {
        file.stem: file.read_text(encoding="utf-8").strip()
        for file in sorted((root / "tools").glob("*.md"))
    }
    for name in WEB_TOOLS:
        if name not in tool_descriptions:
            raise BundleError(f"bundle file missing: {root / 'tools' / name}.md")

    manifest = _load_yaml(root / "harness.yaml")
    if manifest.take("schema", int) != 1:
        raise BundleError("harness.yaml: this version reads only schema 1")
    orchestrator = manifest.section("orchestrator")
    orchestrator_budget = _budget(orchestrator.section("budget"))
    orchestrator_repeat_limit = _repeat_limit(orchestrator.section("loop_guard"))
    orchestrator.done()
    tool_results = manifest.section("tool_results")
    tool_result_max_chars = tool_results.take("max_chars", int)
    tool_results.done()
    subagents = {
        name: _load_subagent(root, name, tool_descriptions)
        for name in manifest.take("subagents", list)
    }
    manifest.done()

    for profile in profiles.values():
        profile.model_for("orchestrator")
        for spec in subagents.values():
            profile.model_for(spec.model_role)

    return Bundle(
        path=root,
        hash=bundle_hash(root),
        default_profile=default_profile,
        profiles=profiles,
        prices=prices,
        orchestrator_prompt=_read(root / "orchestrator" / "prompt.md"),
        project_instructions=_read(root / "orchestrator" / "project_instructions.md"),
        orchestrator_budget=orchestrator_budget,
        orchestrator_repeat_limit=orchestrator_repeat_limit,
        tool_result_max_chars=tool_result_max_chars,
        subagents=subagents,
        tool_descriptions=tool_descriptions,
    )
