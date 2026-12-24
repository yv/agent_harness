"""Load the harness bundle: the directory of prompts and settings that defines agent behaviour."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import yaml

DEFAULT_BUNDLE = Path(__file__).resolve().parents[2] / "harness"


class BundleError(ValueError):
    """The bundle directory is missing a file or holds an invalid value."""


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
class SubagentSpec:
    name: str
    description: str
    model_role: str
    file_tools: tuple[str, ...]
    prompt: str


@dataclass(frozen=True)
class Bundle:
    path: Path
    hash: str
    default_profile: str
    profiles: dict[str, Profile]
    orchestrator_prompt: str
    explorer: SubagentSpec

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


def _yaml(path: Path) -> dict:
    data = yaml.safe_load(_read(path))
    if not isinstance(data, dict):
        raise BundleError(f"{path}: expected a mapping")
    return data


def load_bundle(path: str | Path | None = None) -> Bundle:
    root = Path(path).expanduser().resolve() if path else DEFAULT_BUNDLE
    if not root.is_dir():
        raise BundleError(f"bundle directory not found: {root}")

    models = _yaml(root / "models.yaml")
    profiles: dict[str, Profile] = {}
    for name, entry in (models.get("profiles") or {}).items():
        roles = {k: v for k, v in entry.items() if k != "label"}
        for role, model in roles.items():
            if not isinstance(model, str) or ":" not in model:
                raise BundleError(
                    f"models.yaml: {name}.{role} must be 'provider:model', got {model!r}"
                )
        profiles[name] = Profile(name=name, label=entry.get("label", name), roles=roles)
    if not profiles:
        raise BundleError("models.yaml: no profiles defined")
    default_profile = models.get("default_profile") or next(iter(profiles))
    if default_profile not in profiles:
        raise BundleError(f"models.yaml: default_profile '{default_profile}' is not defined")

    explorer_dir = root / "subagents" / "explorer"
    spec = _yaml(explorer_dir / "subagent.yaml")
    for key in ("name", "description", "model_role"):
        if not spec.get(key):
            raise BundleError(f"{explorer_dir / 'subagent.yaml'}: missing '{key}'")
    explorer = SubagentSpec(
        name=spec["name"],
        description=spec["description"].strip(),
        model_role=spec["model_role"],
        file_tools=tuple(spec.get("file_tools") or ("ls", "read_file", "glob", "grep")),
        prompt=_read(explorer_dir / "prompt.md"),
    )
    for profile in profiles.values():
        profile.model_for("orchestrator")
        profile.model_for(explorer.model_role)

    return Bundle(
        path=root,
        hash=bundle_hash(root),
        default_profile=default_profile,
        profiles=profiles,
        orchestrator_prompt=_read(root / "orchestrator" / "prompt.md"),
        explorer=explorer,
    )
