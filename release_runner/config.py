"""Settings loader and validation for release-runner."""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

CONFIG_ENV_VAR = "RELEASE_RUNNER_CONFIG"


DEFAULT_TEST_QUEUE_PATH = "~/.release-runner"
DEFAULT_TEST_PYTHON_IMAGE = "mayos-api"
DEFAULT_STAGE_WEB_SHELL = ("bash",)
DEFAULT_SHIP_WEB_SHELL = ("bash",)
DEFAULT_PROD_CONTAINER = "mayos-api-1"
DEFAULT_STAGING_CONTAINER = "mayos-staging-api-staging-1"
DEFAULT_GH_COMMAND = "gh"
DEFAULT_STAGE_WEB_BRANCH = "staging"
DEFAULT_CHECK_IMAGE = "Production Image Smoke Test"
DEFAULT_CHECK_APP = "Mobile Tests"
DEFAULT_CHECK_LINT = "Lint"
DEFAULT_CHECK_FULL_PYTHON = "Unit, Concurrency & Telemetry Tests"
DEFAULT_LOGIC_CHECK_TEST = "tests/test_player_check.py"
LOGIC_CHECK_TEST_RE = re.compile(r"^tests/(?:[A-Za-z0-9_]+/)*test_[A-Za-z0-9_]+\.py$")

STAGE_WEB_BRANCH_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")
CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")
FORBIDDEN_STAGE_WEB_BRANCHES = frozenset({"main", "production"})


class ConfigError(ValueError):
    """Raised when settings cannot be loaded or fail validation."""


def default_stage_state_dir() -> Path:
    """Return the default local directory for staging state, log, and lock files."""
    return Path.home() / ".local" / "state" / "release-runner"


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
    test_queue_path: str = DEFAULT_TEST_QUEUE_PATH
    test_python_image: str = DEFAULT_TEST_PYTHON_IMAGE
    test_python_image_tag_file: str | None = None
    test_app_image: str | None = None
    test_food_inputs_path: str | None = None
    test_data_path: Path | None = None
    test_extra_files: tuple[str, ...] = ()
    stage_server_path: Path | None = None
    stage_web_path: Path | None = None
    stage_web_shell: tuple[str, ...] = DEFAULT_STAGE_WEB_SHELL
    ship_web_path: Path | None = None
    ship_web_shell: tuple[str, ...] = DEFAULT_SHIP_WEB_SHELL
    prod_container: str = DEFAULT_PROD_CONTAINER
    staging_container: str = DEFAULT_STAGING_CONTAINER
    gh_command: str = DEFAULT_GH_COMMAND
    checklist_dir: Path | None = None
    stage_state_dir: Path = field(default_factory=default_stage_state_dir)
    stage_web_branch: str = DEFAULT_STAGE_WEB_BRANCH
    check_image: str = DEFAULT_CHECK_IMAGE
    check_app: str = DEFAULT_CHECK_APP
    check_lint: str = DEFAULT_CHECK_LINT
    check_full_python: str = DEFAULT_CHECK_FULL_PYTHON
    logic_check_test: str = DEFAULT_LOGIC_CHECK_TEST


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
    if ".." in Path(value).parts:
        raise ConfigError(f"Invalid setting '{key}' in {source}: must not contain '..'")
    return value


def _validate_absolute_remote_path(value: str, key: str, source: Path) -> str:
    _validate_no_whitespace(value, key, source)
    if not value.startswith("/"):
        raise ConfigError(f"Invalid setting '{key}' in {source}: must be an absolute path")
    if ".." in Path(value).parts:
        raise ConfigError(f"Invalid setting '{key}' in {source}: must not contain '..'")
    return value


def _validate_docker_image(value: str, key: str, source: Path) -> str:
    _validate_no_whitespace(value, key, source)
    if value.startswith("-") or ".." in value:
        raise ConfigError(f"Invalid setting '{key}' in {source}: not a valid Docker image name")
    return value


def _validate_shell_command(raw: object, key: str, source: Path) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ConfigError(
            f"Invalid setting '{key}' in {source}: "
            "must be a non-empty list of non-empty strings"
        )
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(
                f"Invalid setting '{key}' in {source}: "
                "entries must be non-empty strings"
            )
        cleaned.append(item.strip())
    return tuple(cleaned)


def _validate_container_name(
    value: str,
    key: str,
    source: Path,
    *,
    must_contain_staging: bool,
) -> str:
    if not CONTAINER_NAME_RE.fullmatch(value):
        raise ConfigError(
            f"Invalid setting '{key}' in {source}: not a valid container name"
        )
    has_staging = "staging" in value.lower()
    if must_contain_staging and not has_staging:
        raise ConfigError(
            f"Invalid setting '{key}' in {source}: must contain 'staging'"
        )
    if not must_contain_staging and has_staging:
        raise ConfigError(
            f"Invalid setting '{key}' in {source}: must not contain 'staging'"
        )
    return value


def _validate_stage_web_branch(value: str, source: Path) -> str:
    if value in FORBIDDEN_STAGE_WEB_BRANCHES:
        raise ConfigError(
            f"Invalid setting 'stage_web_branch' in {source}: "
            f"{value!r} is not allowed because staging must never publish production web"
        )
    if not STAGE_WEB_BRANCH_RE.fullmatch(value):
        raise ConfigError(
            f"Invalid setting 'stage_web_branch' in {source}: "
            "must match ^[a-z0-9][a-z0-9-]{0,40}$"
        )
    return value


def _validate_extra_files(raw: object, source: Path) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise ConfigError(
            f"Invalid setting 'test_extra_files' in {source}: must be a list of relative paths"
        )
    cleaned: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(
                f"Invalid setting 'test_extra_files' in {source}: entries must be non-empty strings"
            )
        rel = item.strip()
        if (
            rel.startswith("/")
            or rel.startswith("\\")
            or "\\" in rel
            or Path(rel).is_absolute()
            or ".." in Path(rel).parts
        ):
            raise ConfigError(
                f"Invalid setting 'test_extra_files' in {source}: "
                f"{rel!r} must be a relative path without '..'"
            )
        cleaned.append(rel)
    return tuple(cleaned)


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

    if "test_queue_path" in data:
        raw_queue = _validate_remote_path(
            _require_string(data, "test_queue_path", config_path),
            "test_queue_path",
            config_path,
        )
        test_queue_path = raw_queue.rstrip("/") or "/"
    else:
        test_queue_path = DEFAULT_TEST_QUEUE_PATH

    if "test_python_image" in data:
        test_python_image = _validate_docker_image(
            _require_string(data, "test_python_image", config_path),
            "test_python_image",
            config_path,
        )
    else:
        test_python_image = DEFAULT_TEST_PYTHON_IMAGE

    test_python_image_tag_file: str | None = None
    if "test_python_image_tag_file" in data:
        test_python_image_tag_file = _validate_absolute_remote_path(
            _require_string(data, "test_python_image_tag_file", config_path),
            "test_python_image_tag_file",
            config_path,
        )

    test_food_inputs_path: str | None = None
    if "test_food_inputs_path" in data:
        test_food_inputs_path = _validate_absolute_remote_path(
            _require_string(data, "test_food_inputs_path", config_path),
            "test_food_inputs_path",
            config_path,
        )

    test_app_image: str | None = None
    if "test_app_image" in data:
        test_app_image = _validate_docker_image(
            _require_string(data, "test_app_image", config_path),
            "test_app_image",
            config_path,
        )

    test_data_path: Path | None = None
    if "test_data_path" in data:
        data_path_str = _require_string(data, "test_data_path", config_path)
        test_data_path = Path(data_path_str).expanduser()

    test_extra_files: tuple[str, ...] = ()
    if "test_extra_files" in data:
        test_extra_files = _validate_extra_files(data["test_extra_files"], config_path)
        if test_extra_files and test_data_path is None:
            raise ConfigError(
                f"Setting 'test_data_path' is required in {config_path} "
                "when 'test_extra_files' is set"
            )

    stage_server_path: Path | None = None
    if "stage_server_path" in data:
        stage_server_path = Path(
            _require_string(data, "stage_server_path", config_path)
        ).expanduser()

    stage_web_path: Path | None = None
    if "stage_web_path" in data:
        stage_web_path = Path(_require_string(data, "stage_web_path", config_path)).expanduser()

    stage_web_shell = DEFAULT_STAGE_WEB_SHELL
    if "stage_web_shell" in data:
        stage_web_shell = _validate_shell_command(
            data["stage_web_shell"], "stage_web_shell", config_path
        )

    ship_web_path: Path | None = None
    if "ship_web_path" in data:
        ship_web_path = Path(_require_string(data, "ship_web_path", config_path)).expanduser()

    ship_web_shell = DEFAULT_SHIP_WEB_SHELL
    if "ship_web_shell" in data:
        ship_web_shell = _validate_shell_command(
            data["ship_web_shell"], "ship_web_shell", config_path
        )

    prod_container = DEFAULT_PROD_CONTAINER
    if "prod_container" in data:
        prod_container = _validate_container_name(
            _require_string(data, "prod_container", config_path),
            "prod_container",
            config_path,
            must_contain_staging=False,
        )

    staging_container = DEFAULT_STAGING_CONTAINER
    if "staging_container" in data:
        staging_container = _validate_container_name(
            _require_string(data, "staging_container", config_path),
            "staging_container",
            config_path,
            must_contain_staging=True,
        )

    gh_command = DEFAULT_GH_COMMAND
    if "gh_command" in data:
        gh_command = _require_string(data, "gh_command", config_path)

    checklist_dir: Path | None = None
    if "checklist_dir" in data:
        checklist_dir = Path(_require_string(data, "checklist_dir", config_path)).expanduser()

    if "stage_state_dir" in data:
        stage_state_dir = Path(_require_string(data, "stage_state_dir", config_path)).expanduser()
    else:
        stage_state_dir = default_stage_state_dir()

    stage_web_branch = DEFAULT_STAGE_WEB_BRANCH
    if "stage_web_branch" in data:
        stage_web_branch = _validate_stage_web_branch(
            _require_string(data, "stage_web_branch", config_path),
            config_path,
        )

    check_image = (
        _require_string(data, "check_image", config_path)
        if "check_image" in data
        else DEFAULT_CHECK_IMAGE
    )
    check_app = (
        _require_string(data, "check_app", config_path)
        if "check_app" in data
        else DEFAULT_CHECK_APP
    )
    check_lint = (
        _require_string(data, "check_lint", config_path)
        if "check_lint" in data
        else DEFAULT_CHECK_LINT
    )
    check_full_python = (
        _require_string(data, "check_full_python", config_path)
        if "check_full_python" in data
        else DEFAULT_CHECK_FULL_PYTHON
    )

    logic_check_test = DEFAULT_LOGIC_CHECK_TEST
    if "logic_check_test" in data:
        logic_check_test = _require_string(data, "logic_check_test", config_path)
        if not LOGIC_CHECK_TEST_RE.fullmatch(logic_check_test):
            raise ConfigError(
                f"Invalid setting 'logic_check_test' in {config_path}: "
                "must be a Python test file such as tests/test_player_check.py"
            )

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
        test_queue_path=test_queue_path,
        test_python_image=test_python_image,
        test_python_image_tag_file=test_python_image_tag_file,
        test_app_image=test_app_image,
        test_food_inputs_path=test_food_inputs_path,
        test_data_path=test_data_path,
        test_extra_files=test_extra_files,
        stage_server_path=stage_server_path,
        stage_web_path=stage_web_path,
        stage_web_shell=stage_web_shell,
        ship_web_path=ship_web_path,
        ship_web_shell=ship_web_shell,
        prod_container=prod_container,
        staging_container=staging_container,
        gh_command=gh_command,
        checklist_dir=checklist_dir,
        stage_state_dir=stage_state_dir,
        stage_web_branch=stage_web_branch,
        check_image=check_image,
        check_app=check_app,
        check_lint=check_lint,
        check_full_python=check_full_python,
        logic_check_test=logic_check_test,
    )
