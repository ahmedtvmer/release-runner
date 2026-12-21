"""Tests for release_runner.config."""

from __future__ import annotations

from pathlib import Path

import pytest

from release_runner.config import (
    CONFIG_ENV_VAR,
    ConfigError,
    default_config_path,
    default_release_log_path,
    load_settings,
    resolve_config_path,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

VALID_CONFIG_DATA = {
    "mayos_path": "/path/to/MAYOS",
    "ssh_target": "deploy@203.0.113.10",
    "prod_api_url": "https://api.example.invalid/",
    "staging_api_url": "https://staging-api.example.invalid",
    "prod_web_url": "https://app.example.invalid/",
    "staging_web_url": "https://staging-app.example.invalid",
    "github_repo": "owner/repo",
    "test_lock_path": "/tmp/mayos-test.lock",
}


def _write_toml(path: Path, data: dict[str, object]) -> Path:
    lines: list[str] = []
    for key, value in data.items():
        if isinstance(value, str):
            escaped = value.replace("\\", "\\\\").replace('"', '\\"')
            lines.append(f'{key} = "{escaped}"')
        elif isinstance(value, list):
            items = ", ".join(
                f'"{item.replace("\\", "\\\\").replace(chr(34), chr(92) + chr(34))}"'
                if isinstance(item, str)
                else str(item)
                for item in value
            )
            lines.append(f"{key} = [{items}]")
        else:
            lines.append(f"{key} = {value}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_example_config_is_valid() -> None:
    settings = load_settings(path=REPO_ROOT / "config.example.toml")
    assert settings.ssh_target == "deploy@203.0.113.10"
    assert settings.github_repo == "owner/repo"
    assert settings.prod_api_url == "https://api.example.invalid"


def test_resolve_config_path_priority(tmp_path: Path) -> None:
    explicit = tmp_path / "explicit.toml"
    from_env = tmp_path / "env.toml"
    assert resolve_config_path(explicit_path=explicit, env={CONFIG_ENV_VAR: str(from_env)}) == (
        explicit
    )
    assert resolve_config_path(env={CONFIG_ENV_VAR: str(from_env)}) == from_env
    assert resolve_config_path(env={}) == default_config_path()


def test_load_settings_via_env_and_default_release_log(tmp_path: Path) -> None:
    cfg = _write_toml(tmp_path / "config.toml", VALID_CONFIG_DATA)
    settings = load_settings(env={CONFIG_ENV_VAR: str(cfg)})
    assert settings.prod_api_url == "https://api.example.invalid"
    assert settings.prod_web_url == "https://app.example.invalid"
    assert settings.release_log_path == default_release_log_path()


def test_missing_file_raises_clear_error(tmp_path: Path) -> None:
    missing = tmp_path / "does-not-exist.toml"
    with pytest.raises(ConfigError, match="Settings file not found"):
        load_settings(path=missing)


def test_invalid_toml_raises_clear_error(tmp_path: Path) -> None:
    bad = tmp_path / "bad.toml"
    bad.write_text("ssh_target = [unclosed\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="Invalid TOML"):
        load_settings(path=bad)


@pytest.mark.parametrize("missing_key", list(VALID_CONFIG_DATA.keys()))
def test_missing_required_field_names_field(tmp_path: Path, missing_key: str) -> None:
    data = dict(VALID_CONFIG_DATA)
    del data[missing_key]
    cfg = _write_toml(tmp_path / "config.toml", data)
    with pytest.raises(ConfigError, match=missing_key):
        load_settings(path=cfg)


@pytest.mark.parametrize(
    ("key", "bad_value"),
    [
        ("ssh_target", "deploy@203.0.113.10 extra"),
        ("ssh_target", ""),
        ("prod_api_url", "ftp://api.example.invalid"),
        ("staging_api_url", "not-a-url"),
        ("prod_web_url", "https://"),
        ("staging_web_url", "https://staging.example.invalid bad"),
        ("github_repo", "only-one-part"),
        ("github_repo", "a/b/c"),
        ("test_lock_path", "relative/path.lock"),
        ("mayos_path", 123),
        ("release_log_path", ""),
        ("test_queue_path", "relative/queue"),
        ("test_python_image", "-bad-image"),
        ("test_python_image_tag_file", "~/relative/tag.env"),
        ("test_app_image", "bad image"),
        ("test_extra_files", ["/abs/path.txt"]),
        ("test_extra_files", ["../escape.txt"]),
    ],
)
def test_invalid_field_names_field(tmp_path: Path, key: str, bad_value: object) -> None:
    data: dict[str, object] = dict(VALID_CONFIG_DATA)
    data[key] = bad_value
    cfg = _write_toml(tmp_path / "config.toml", data)
    with pytest.raises(ConfigError, match=key):
        load_settings(path=cfg)


def test_test_queue_optional_defaults_and_extra_files_require_data_path(tmp_path: Path) -> None:
    cfg = _write_toml(tmp_path / "config.toml", VALID_CONFIG_DATA)
    settings = load_settings(path=cfg)
    assert settings.test_queue_path == "~/.release-runner"
    assert settings.test_python_image == "mayos-api"
    assert settings.test_python_image_tag_file is None
    assert settings.test_app_image is None
    assert settings.test_data_path is None
    assert settings.test_extra_files == ()

    bad_extra: dict[str, object] = dict(VALID_CONFIG_DATA)
    bad_extra["test_extra_files"] = ["data/private.json"]
    cfg_bad = _write_toml(tmp_path / "bad_extra.toml", bad_extra)
    with pytest.raises(ConfigError, match="test_data_path"):
        load_settings(path=cfg_bad)

    good_extra: dict[str, object] = dict(VALID_CONFIG_DATA)
    good_extra["test_data_path"] = "/home/user/test-data"
    good_extra["test_extra_files"] = ["data/private.json"]
    cfg_good = _write_toml(tmp_path / "good_extra.toml", good_extra)
    loaded = load_settings(path=cfg_good)
    assert loaded.test_data_path == Path("/home/user/test-data")
    assert loaded.test_extra_files == ("data/private.json",)
