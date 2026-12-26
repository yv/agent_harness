"""Resolve roles to chat models, and turn provider usage reports into tokens and cost."""

from __future__ import annotations

import logging
import os
from functools import cache
from pathlib import Path
from typing import Any

from dotenv import dotenv_values
from langchain.chat_models import init_chat_model as init_any_model
from langchain_core.language_models import BaseChatModel

from agent_harness.bundle import Bundle, Compaction, Price, Profile
from agent_harness.bundle.loader import UNKNOWN_WINDOW
from agent_harness.contracts import Usage
from agent_harness.permissions import default_tables
from agent_harness.tools.web import EXA_KEY_ENV

logger = logging.getLogger(__name__)

API_KEY_ENV = {"openrouter": "OPENROUTER_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}


def env_file() -> Path:
    """The user's file of API keys for the harness."""
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "agent-harness" / "env"


def shell_env() -> dict[str, str]:
    """The environment for the agent's shell: this process's own, without the keys that the
    harness needs for itself (the providers' and Exa's keys, and any credential from `env_file`)."""
    names = {*API_KEY_ENV.values(), EXA_KEY_ENV}
    if env_file().is_file():
        rules = default_tables().credentials
        names |= {name for name in dotenv_values(env_file()) if rules.is_variable(name)}
    return {name: value for name, value in os.environ.items() if name not in names}


def exa_key() -> str | None:
    """The key for web search and page reading; None if none is configured."""
    return os.environ.get(EXA_KEY_ENV, "").strip() or None


def context_size(model: BaseChatModel) -> int | None:
    """The size of a model's context window in tokens, where the provider package knows it."""
    size = (getattr(model, "profile", None) or {}).get("max_input_tokens")
    return size if isinstance(size, int) and size > 0 else None


def missing_api_keys(profile: Profile) -> list[str]:
    """Environment variables the profile's providers need and that are not set."""
    names = [API_KEY_ENV[p] for p in sorted(profile.providers) if p in API_KEY_ENV]
    return [name for name in names if not os.environ.get(name)]


@cache
def _warn_unknown_window(spec: str) -> None:
    logger.warning(
        "The context window of %s is not known, so %d tokens are assumed. Set `window` for it "
        "under `context` in models.yaml.",
        spec,
        UNKNOWN_WINDOW,
    )


class UnavailableModel(BaseChatModel):
    """Stands in for a model that cannot be created, so an agent can still be assembled.

    A session is set up, and stored, before its first prompt. That must not fail just because
    an API key is missing; the failure belongs to the moment a model is actually called.
    """

    reason: str

    @property
    def _llm_type(self) -> str:
        return "unavailable"

    def bind_tools(self, tools: Any, **kwargs: Any) -> UnavailableModel:
        return self

    def _generate(self, messages: Any, stop: Any = None, run_manager: Any = None, **kwargs: Any):
        raise RuntimeError(self.reason)


def init_chat_model(spec: str) -> BaseChatModel:
    """The chat model for `provider:model`: langchain's, or our own class for OpenRouter."""
    provider, _, name = spec.partition(":")
    if provider != "openrouter":
        return init_any_model(spec)
    # Imported only here, as langchain does: the provider packages take a while to load.
    from agent_harness.models.openrouter import OpenRouter

    return OpenRouter(model=name)


class ModelSet:
    """The models of one run: a profile, optional per-role overrides, optional test doubles."""

    def __init__(
        self,
        bundle: Bundle,
        profile: Profile,
        *,
        role_models: dict[str, str] | None = None,
        instances: dict[str, BaseChatModel] | None = None,
    ) -> None:
        self.bundle = bundle
        self.profile = profile
        self.role_models = dict(role_models or {})
        self.instances = dict(instances or {})

    def spec(self, role: str) -> str:
        """The `provider:model` string for a role."""
        if role in self.instances:
            return f"instance:{role}"
        return self.role_models.get(role) or self.profile.model_for(role)

    def resolve(self, role: str, *, lenient: bool = False) -> BaseChatModel:
        """The chat model for a role. With `lenient`, a model whose API key is missing comes
        back as a placeholder that raises when called, not as an error now."""
        if role in self.instances:
            return self.instances[role]
        spec = self.spec(role)
        key = API_KEY_ENV.get(spec.split(":", 1)[0])
        if lenient and key and not os.environ.get(key):
            return UnavailableModel(reason=f"{key} is not set, so {spec} cannot be called")
        model = init_chat_model(spec)
        window = self.bundle.context_rule(spec).window
        if window:
            # What models.yaml says goes before what the provider package knows, if anything.
            model.profile = {**(model.profile or {}), "max_input_tokens": window}
        return model

    def compaction(self, role: str, settings: Compaction, model: BaseChatModel) -> Compaction:
        """An agent's compaction settings, fitted to the model it uses."""
        spec = self.spec(role)
        rule = self.bundle.context_rule(spec)
        window = rule.window or context_size(model)
        if window is None and not isinstance(model, UnavailableModel):
            _warn_unknown_window(spec)
        return settings.fitted(rule.limit(window))

    def describe(self) -> dict[str, str]:
        roles = set(self.profile.roles) | set(self.role_models) | set(self.instances)
        return {role: self.spec(role) for role in sorted(roles)}

    def missing_api_keys(self) -> list[str]:
        providers = {
            self.spec(role).split(":", 1)[0]
            for role in self.profile.roles
            if role not in self.instances
        }
        names = [API_KEY_ENV[p] for p in sorted(providers) if p in API_KEY_ENV]
        return [name for name in names if not os.environ.get(name)]


def usage_from_message(message: Any, price: Price | None) -> Usage:
    """Normalize one model response's usage. Cost prefers what the provider reported."""
    meta = getattr(message, "usage_metadata", None) or {}
    details = meta.get("input_token_details") or {}
    usage = Usage(
        input=int(meta.get("input_tokens") or 0),
        output=int(meta.get("output_tokens") or 0),
        cache_read=int(details.get("cache_read") or 0),
        cache_write=int(details.get("cache_creation") or 0),
        llm_calls=1,
    )
    reported = (getattr(message, "response_metadata", None) or {}).get("cost")
    if isinstance(reported, (int, float)) and not isinstance(reported, bool):
        usage.cost_usd = float(reported)
    elif price is not None:
        # `input` counts cached tokens too, so price the uncached remainder at the full rate.
        fresh = max(usage.input - usage.cache_read - usage.cache_write, 0)
        cache_read = price.cache_read if price.cache_read is not None else price.input
        cache_write = price.cache_write if price.cache_write is not None else price.input
        usage.cost_usd = (
            fresh * price.input
            + usage.cache_read * cache_read
            + usage.cache_write * cache_write
            + usage.output * price.output
        ) / 1_000_000
    else:
        usage.unpriced_calls = 1
    return usage
