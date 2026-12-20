"""Settings loader and validation for release-runner."""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

CONFIG_ENV_VAR = "RELEASE_RUNNER_CONFIG"


class ConfigError(ValueError):
    """Raised when settings cannot be loaded or fail validation."""


@dataclass(frozen=True)
class Settings:
    """Validated local configuration for release-runner."""

    mayos_path: Path
    ssh_target: str
    prod_api_url: str
    staging_api_url: str
    prod_web_url: str
    staging_web_url: str
    github_repo: str
    test_lock_path: str
    release_log_path: Path


def default_config_path() -> Path:
    """Return the default settings file path."""
    return Path.home() / ".config" / "release-runner" / "config.toml"


def default_release_log_path() -> Path:
    """Return the default local release log path."""
    return Path.home() / ".local" / "state" / "release-runner" / "releases.jsonl"


def resolve_config_path(
    explicit_path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Determine which settings file to load."""
    if explicit_path is not None:
        return explicit_path.expanduser()
    environ = os.environ if env is None else env
    from_env = environ.get(CONFIG_ENV_VAR, "").strip()
    if from_env:
        return Path(from_env).expanduser()
    return default_config_path()


def _require_string(data: Mapping[str, object], key: str, source: Path) -> str:
    if key not in data:
        raise ConfigError(f"Missing required setting '{key}' in {source}")
    value = data[key]
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"Invalid setting '{key}' in {source}: must be a non-empty string")
    return value.strip()


def _validate_no_whitespace(value: str, key: str, source: Path) -> str:
    if any(ch.isspace() for ch in value):
        raise ConfigError(f"Invalid setting '{key}' in {source}: must not contain whitespace")
    return value


def _validate_url(value: str, key: str, source: Path) -> str:
    _validate_no_whitespace(value, key, source)
    parsed = urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConfigError(
            f"Invalid setting '{key}' in {source}: must be an http:// or https:// URL"
        )
    return value.rstrip("/")


def _validate_github_repo(value: str, key: str, source: Path) -> str:
    _validate_no_whitespace(value, key, source)
    parts = value.split("/")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ConfigError(f"Invalid setting '{key}' in {source}: must be in 'owner/repo' format")
    return value


def _validate_remote_path(value: str, key: str, source: Path) -> str:
    _validate_no_whitespace(value, key, source)
    if not (value.startswith("/") or value.startswith("~")):
        raise ConfigError(f"Invalid setting '{key}' in {source}: must start with '/' or '~'")
    return value


def load_settings(
    path: Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Settings:
    """Load and validate settings from TOML."""
    config_path = resolve_config_path(explicit_path=path, env=env)
    try:
        raw_text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ConfigError(f"Settings file not found: {config_path}") from exc
    except OSError as exc:
        raise ConfigError(f"Could not read settings file {config_path}: {exc}") from exc

    try:
        data = tomllib.loads(raw_text)
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"Invalid TOML in {config_path}: {exc}") from exc

    mayos_path_str = _require_string(data, "mayos_path", config_path)
    ssh_target = _validate_no_whitespace(
        _require_string(data, "ssh_target", config_path), "ssh_target", config_path
    )
    prod_api_url = _validate_url(
        _require_string(data, "prod_api_url", config_path), "prod_api_url", config_path
    )
    staging_api_url = _validate_url(
        _require_string(data, "staging_api_url", config_path), "staging_api_url", config_path
    )
    prod_web_url = _validate_url(
        _require_string(data, "prod_web_url", config_path), "prod_web_url", config_path
    )
    staging_web_url = _validate_url(
        _require_string(data, "staging_web_url", config_path), "staging_web_url", config_path
    )
    github_repo = _validate_github_repo(
        _require_string(data, "github_repo", config_path), "github_repo", config_path
    )
    test_lock_path = _validate_remote_path(
        _require_string(data, "test_lock_path", config_path), "test_lock_path", config_path
    )

    if "release_log_path" in data:
        log_path_str = _require_string(data, "release_log_path", config_path)
        release_log_path = Path(log_path_str).expanduser()
    else:
        release_log_path = default_release_log_path()

    return Settings(
        mayos_path=Path(mayos_path_str).expanduser(),
        ssh_target=ssh_target,
        prod_api_url=prod_api_url,
        staging_api_url=staging_api_url,
        prod_web_url=prod_web_url,
        staging_web_url=staging_web_url,
        github_repo=github_repo,
        test_lock_path=test_lock_path,
        release_log_path=release_log_path,
    )
