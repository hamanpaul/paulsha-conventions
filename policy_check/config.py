# policy_check/config.py
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import warnings

import yaml


REQUIRED_KEYS = {"policy_profile", "policy_version"}
VALID_PROFILES = {"stage-driven", "flat"}
CONFIG_NAMES = (".project-policy.yml", ".paul-project.yml")
CONFIG_NAMES_DISPLAY = " or ".join(CONFIG_NAMES)
DEFAULT_CODE_PATHS = {
    "stage-driven": ["**/*.py", "**/*.sh", "scripts/**"],
    "flat":         ["**/*.py", "**/*.sh", "scripts/**"],
}
DEFAULT_DOC_PATHS = ["README.md", "docs/**"]


class ConfigError(Exception):
    pass


class MissingManifestError(ConfigError):
    """The repository has no manifest at all: it has not adopted conventions."""


class ConfigWarning(UserWarning):
    pass


@dataclass(frozen=True)
class ConfigResolution:
    path: Path
    data: dict
    legacy_only: bool = False
    dual_identical: bool = False

    @property
    def warning(self) -> str | None:
        if self.legacy_only:
            return (
                ".paul-project.yml is a deprecated legacy alias; "
                "migrate to .project-policy.yml."
            )
        if self.dual_identical:
            return (
                ".project-policy.yml and deprecated .paul-project.yml have "
                "identical semantics; remove the legacy alias."
            )
        return None


def config_path(repo_root: Path) -> Path:
    for name in CONFIG_NAMES:
        path = repo_root / name
        if path.exists():
            return path
    return repo_root / CONFIG_NAMES[0]


def _read_mapping(path: Path) -> dict:
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise ConfigError(f"{path.name} is not readable: {exc}") from exc
    try:
        loaded = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ConfigError(f"{path.name} is not valid YAML: {exc}") from exc
    data = loaded or {}
    if not isinstance(data, dict):
        raise ConfigError(f"{path.name} top-level must be a mapping/object.")
    return data


def resolve(repo_root: Path) -> ConfigResolution:
    paths = [repo_root / name for name in CONFIG_NAMES]
    # A dangling symlink is a broken manifest, not a repository without one.
    present = [path for path in paths if os.path.lexists(path)]
    if not present:
        raise MissingManifestError(f"Missing {CONFIG_NAMES_DISPLAY} at repository root.")

    parsed = [(path, _read_mapping(path)) for path in present]
    if len(parsed) == 2 and parsed[0][1] != parsed[1][1]:
        raise ConfigError(
            "config conflict: .project-policy.yml and .paul-project.yml "
            "have different YAML semantics"
        )

    path, data = parsed[0]
    return ConfigResolution(
        path=path,
        data=_with_defaults(path, data),
        legacy_only=path.name == ".paul-project.yml",
        dual_identical=len(parsed) == 2,
    )


def load_external(repo_root: Path, path: Path) -> dict:
    """Read a manifest kept outside a repository that has none of its own."""
    for name in CONFIG_NAMES:
        if os.path.lexists(repo_root / name):
            raise ConfigError(
                "an external project config is only for a repository without a "
                f"manifest; this one has {name}"
            )
    return _with_defaults(path, _read_mapping(path))


def _with_defaults(path: Path, data: dict) -> dict:
    missing = REQUIRED_KEYS - data.keys()
    if missing:
        raise ConfigError(f"{path.name} missing required keys: {sorted(missing)}")
    if data["policy_profile"] not in VALID_PROFILES:
        raise ConfigError(
            f"policy_profile must be one of {VALID_PROFILES}, got {data['policy_profile']}"
        )
    data.setdefault("code_paths", DEFAULT_CODE_PATHS[data["policy_profile"]])
    data.setdefault("doc_paths", list(DEFAULT_DOC_PATHS))
    data.setdefault("cli", [])
    agent_files = data.get("agent_files")
    if agent_files is None:
        agent_files = {}
        agent_files["mode"] = "copy"
        data["agent_files"] = agent_files
    elif isinstance(agent_files, dict):
        agent_files.setdefault("mode", "copy")
    return data


def load(repo_root: Path, *, warn: bool = True) -> dict:
    resolution = resolve(repo_root)
    if warn and resolution.warning:
        warnings.warn(resolution.warning, ConfigWarning, stacklevel=2)
    return resolution.data


def branch_source_prefixes(data: dict) -> tuple[str, ...]:
    """Resolve R-12's bounded, opt-in branch contract without widening defaults."""
    if "branch_source" not in data:
        return ("feature",)
    branch_source = data["branch_source"]
    if not isinstance(branch_source, dict):
        raise ConfigError("branch_source must be a mapping")
    if set(branch_source) != {"allowed_prefixes"}:
        raise ConfigError("branch_source must contain only allowed_prefixes")
    prefixes = branch_source["allowed_prefixes"]
    if (
        not isinstance(prefixes, list)
        or not prefixes
        or not all(isinstance(prefix, str) for prefix in prefixes)
    ):
        raise ConfigError("branch_source.allowed_prefixes must be a non-empty list of strings")
    if len(set(prefixes)) != len(prefixes):
        raise ConfigError("branch_source.allowed_prefixes must not contain duplicates")
    if any(prefix not in {"feature", "fix"} for prefix in prefixes):
        raise ConfigError("branch_source.allowed_prefixes supports only 'feature' and 'fix'")
    if "feature" not in prefixes:
        raise ConfigError("branch_source.allowed_prefixes must include 'feature'")
    return tuple(prefixes)
