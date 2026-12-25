"""Automatic permission checks for shell commands (proposals/shell_permissions_concept.md)."""

from agent_harness.permissions.classifier import (
    PROTECTED,
    Classification,
    ClassifierConfig,
    Effect,
    Part,
    Tables,
    classify,
    default_tables,
)
from agent_harness.permissions.policy import (
    FILE_WRITE_TOOLS,
    HEADLESS,
    INTERACTIVE,
    Decision,
    Gate,
    Policy,
    PolicyError,
    Verdict,
    default_policy,
    load_policy,
    user_policy_file,
)

__all__ = [
    "FILE_WRITE_TOOLS",
    "HEADLESS",
    "INTERACTIVE",
    "PROTECTED",
    "Classification",
    "ClassifierConfig",
    "Decision",
    "Effect",
    "Gate",
    "Part",
    "Policy",
    "PolicyError",
    "Tables",
    "Verdict",
    "classify",
    "default_policy",
    "default_tables",
    "load_policy",
    "user_policy_file",
]
