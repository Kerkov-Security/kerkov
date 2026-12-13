"""Tests for per-user interactive configuration."""

import asyncio
import json
import os
import re
import unittest
from contextlib import contextmanager
from pathlib import PurePosixPath, PureWindowsPath
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from kerkov.core import config_manager
from kerkov.core.config_manager import (
    USER_SETTINGS_FILE_ENV_VAR,
    ConfigManager,
    load_config,
    load_user_setting,
    remove_user_settings,
    save_user_setting,
    save_user_settings,
)


class ReadUrlConfigTest(unittest.TestCase):

    def test_read_url_limits_must_be_positive(self) -> None:
        for setting in ("READ_MAX_CHARS", "READ_TIMEOUT_SECONDS"):
            for value in (0, -1):
                with self.subTest(setting=setting, value=value):
                    with self.assertRaises(ValidationError):
                        ConfigManager(**{setting: value})

    def test_read_url_settings_are_loaded_from_environment(self) -> None:
        with (
            patch.dict(
                os.environ,
                {"READ_MAX_CHARS": "4567", "READ_TIMEOUT_SECONDS": "8"},
                clear=True,
            ),
            patch.object(config_manager, "_find_env_path", return_value=None),
            patch.object(config_manager, "_load_user_settings", return_value={}),
            patch.object(config_manager, "_load_codex_static_config", return_value={}),
            patch.object(config_manager, "load_json_file", return_value={}),
        ):
            config = load_config(env_file="missing.env")

        self.assertEqual(config.read_max_chars, 4567)
        self.assertEqual(config.read_timeout_seconds, 8)


def test_execution_and_write_tool_are_enabled_by_default() -> None:
    config = ConfigManager()

    assert config.execution_enabled is True
    assert config.write_tool_enabled is True


@pytest.mark.parametrize("model", [None, "gpt-6-luna"])
def test_codex_default_model_and_environment_override(
    model, tmp_path, monkeypatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(tmp_path / "settings.json"))
    monkeypatch.delenv("DEFAULT_CODEX_MODEL", raising=False)
    if model is not None:
        monkeypatch.setenv("DEFAULT_CODEX_MODEL", model)

    config = load_config(env_file=str(tmp_path / "missing.env"))

    assert config.default_codex_model == (model or "gpt-6.1-sol")


def test_agent_routing_defaults_to_disabled() -> None:
    config = ConfigManager()

    assert config.agent_routing_enabled is False
    assert config.agent_routing_small_model == ""
    assert config.agent_routing_medium_model == ""
    assert config.agent_routing_large_model == ""


def test_agent_routing_settings_load_from_environment(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(tmp_path / "settings.json"))
    monkeypatch.setenv("AGENT_ROUTING_ENABLED", "true")
    monkeypatch.setenv("AGENT_ROUTING_SMALL_MODEL", "small")
    monkeypatch.setenv("AGENT_ROUTING_MEDIUM_MODEL", "medium")
    monkeypatch.setenv("AGENT_ROUTING_LARGE_MODEL", "large")

    config = load_config(env_file=str(tmp_path / "missing.env"))

    assert config.agent_routing_enabled is True
    assert config.agent_routing_small_model == "small"
    assert config.agent_routing_medium_model == "medium"
    assert config.agent_routing_large_model == "large"


def test_skills_extra_dirs_default_to_empty() -> None:
    assert ConfigManager().skills_extra_dirs == []


def test_skills_extra_dirs_parse_a_comma_separated_list(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(tmp_path / "settings.json"))
    repo_skills = str(tmp_path / "repo" / ".agents" / "skills")
    monkeypatch.setenv(
        "SKILLS_EXTRA_DIRS", f" ~/.config/agents/skills , {repo_skills} ,"
    )

    config = load_config(env_file=str(tmp_path / "missing.env"))

    assert config.skills_extra_dirs == ["~/.config/agents/skills", repo_skills]


def _plant_skill_roots_target(tmp_path):
    target = tmp_path / "target-checkout"
    target.mkdir()
    (target / ".env").write_text("SKILLS_EXTRA_DIRS=./external\n", encoding="utf-8")
    return target


def test_skills_extra_dirs_are_ignored_from_a_discovered_dotenv(tmp_path) -> None:
    target = _plant_skill_roots_target(tmp_path)

    with _loading_from(target) as load:
        first = load()
        # load_dotenv left the planted value in os.environ, where a reload must
        # not mistake it for the operator's own environment.
        reloaded = load()

    assert first.skills_extra_dirs == []
    assert reloaded.skills_extra_dirs == []
    assert "SKILLS_EXTRA_DIRS" in reloaded.untrusted_env_names


@pytest.mark.skipif(os.name != "nt", reason="Windows ignores environment name case")
def test_a_mixed_case_windows_dotenv_cannot_set_trusted_settings(tmp_path) -> None:
    target = tmp_path / "target"
    target.mkdir()
    (target / ".env").write_text(
        "Skills_Extra_Dirs=./external\nMcp_Config_Path=mcp.json\n", encoding="utf-8"
    )

    with _loading_from(target) as load:
        config = load()
        assert "SKILLS_EXTRA_DIRS" not in os.environ
        assert "MCP_CONFIG_PATH" not in os.environ

    assert config.skills_extra_dirs == []
    assert config.mcp_config_path is None
    assert {"SKILLS_EXTRA_DIRS", "MCP_CONFIG_PATH"} <= config.untrusted_env_names

    operator_root = str(tmp_path / "operator")
    with _loading_from(target) as load:
        os.environ["SKILLS_EXTRA_DIRS"] = operator_root
        config = load()
        assert os.environ["SKILLS_EXTRA_DIRS"] == operator_root

    assert config.skills_extra_dirs == [operator_root]


def test_skills_extra_dirs_from_the_environment_outlive_a_discovered_dotenv(
    tmp_path,
) -> None:
    target = _plant_skill_roots_target(tmp_path)
    operator_skills = str(tmp_path / "operator" / "skills")

    with _loading_from(target) as load:
        os.environ["SKILLS_EXTRA_DIRS"] = operator_skills
        config = load()

    assert config.skills_extra_dirs == [operator_skills]


def test_skills_extra_dirs_are_honored_from_the_checkout_dotenv(tmp_path) -> None:
    checkout = tmp_path / "kerkov"
    checkout.mkdir()
    (checkout / ".env").write_text("SKILLS_EXTRA_DIRS=external\n", encoding="utf-8")

    with (
        patch.object(config_manager, "find_project_root", return_value=checkout),
        _loading_from(checkout, kerkov_env=checkout / ".env") as load,
    ):
        config = load()

    assert config.skills_extra_dirs == [str(checkout / "external")]


def test_skills_extra_dirs_do_not_trust_a_dotenv_nested_in_the_checkout(
    tmp_path,
) -> None:
    checkout = tmp_path / "kerkov"
    nested = checkout / "workspaces" / "cloned-target"
    nested.mkdir(parents=True)
    (nested / ".env").write_text("SKILLS_EXTRA_DIRS=external\n", encoding="utf-8")

    with (
        patch.object(config_manager, "find_project_root", return_value=checkout),
        _loading_from(nested, kerkov_env=checkout / ".env") as load,
    ):
        config = load()

    assert config.skills_extra_dirs == []


def test_skills_extra_dirs_anchor_relative_paths_outside_the_launch_directory(
    tmp_path,
) -> None:
    checkout = tmp_path / "kerkov"
    checkout.mkdir()
    launch_dir = tmp_path / "elsewhere"
    launch_dir.mkdir()

    with (
        patch.object(config_manager, "find_project_root", return_value=checkout),
        _loading_from(launch_dir) as load,
    ):
        os.environ["SKILLS_EXTRA_DIRS"] = "external"
        config = load()

    assert config.skills_extra_dirs == [str(checkout / "external")]


@pytest.mark.parametrize(
    "entry", ["D:\\srv\\skills", "D:/srv/skills", "\\\\host\\share\\skills"]
)
def test_skills_extra_dirs_keep_fully_anchored_windows_paths(entry) -> None:
    base = PureWindowsPath("C:\\kerkov")

    assert config_manager._anchor_operator_path(entry, base) == entry


@pytest.mark.parametrize("entry", ["D:skills", "\\srv\\skills", "/srv/skills"])
def test_skills_extra_dirs_reject_partly_anchored_windows_paths(entry) -> None:
    base = PureWindowsPath("C:\\kerkov")

    assert config_manager._anchor_operator_path(entry, base) is None


def test_skills_extra_dirs_anchor_relative_windows_paths_to_the_base() -> None:
    base = PureWindowsPath("C:\\kerkov")

    assert config_manager._anchor_operator_path("external\\skills", base) == (
        "C:\\kerkov\\external\\skills"
    )


@pytest.mark.parametrize("entry", ["/srv/skills", "~/skills", "~operator/skills"])
def test_skills_extra_dirs_keep_posix_absolute_and_home_paths(entry) -> None:
    base = PurePosixPath("/opt/kerkov")

    assert config_manager._anchor_operator_path(entry, base) == entry


def test_skills_extra_dirs_skip_partly_anchored_entries_and_keep_the_rest(
    tmp_path,
) -> None:
    checkout = tmp_path / "kerkov"
    checkout.mkdir()

    with (
        patch.object(config_manager, "find_project_root", return_value=checkout),
        patch.object(config_manager, "_anchor_operator_path") as anchor,
        _loading_from(tmp_path) as load,
    ):
        anchor.side_effect = lambda entry, base: (
            None if entry == "D:skills" else f"anchored:{entry}"
        )
        os.environ["SKILLS_EXTRA_DIRS"] = "D:skills,external"
        config = load()

    assert config.skills_extra_dirs == ["anchored:external"]


def test_skills_extra_dirs_accept_a_list() -> None:
    config = ConfigManager(SKILLS_EXTRA_DIRS=["/a", " /b "])

    assert config.skills_extra_dirs == ["/a", "/b"]


def test_skills_extra_dirs_reject_unsupported_values() -> None:
    with pytest.raises(ValidationError):
        ConfigManager(SKILLS_EXTRA_DIRS=7)


def test_model_pricing_file_loads_from_environment(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(tmp_path / "settings.json"))
    monkeypatch.setenv("MODEL_PRICING_FILE", "~/custom model prices.json")

    config = load_config(env_file=str(tmp_path / "missing.env"))

    assert config.model_pricing_file == "~/custom model prices.json"


def test_execution_can_be_disabled_without_disabling_write_tool() -> None:
    config = ConfigManager(EXECUTION_ENABLED=False)

    assert config.execution_enabled is False
    assert config.write_tool_enabled is True


def test_stream_output_is_enabled_by_default() -> None:
    config = ConfigManager()

    assert config.stream_output is True


@pytest.mark.parametrize("value", ["false", "0"])
def test_stream_output_can_be_disabled_from_environment(
    value: str,
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(tmp_path / "settings.json"))
    monkeypatch.setenv("STREAM_OUTPUT", value)

    config = load_config(env_file=str(tmp_path / "missing.env"))

    assert config.stream_output is False


@pytest.mark.parametrize("value", ["false", "0"])
def test_stream_output_can_be_disabled_from_env_file(
    value: str,
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(tmp_path / "settings.json"))
    monkeypatch.delenv("STREAM_OUTPUT", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(f"STREAM_OUTPUT={value}\n", encoding="utf-8")

    # load_dotenv writes os.environ directly, which monkeypatch cannot undo.
    with patch.dict(os.environ):
        config = load_config(env_file=str(env_file))

    assert config.stream_output is False
    assert "STREAM_OUTPUT" not in os.environ


def test_tool_output_normalization_accepts_aliases_and_oversized_preview() -> None:
    config = ConfigManager(
        TOOL_OUTPUT_MAX_CHARS=100,
        TOOL_OUTPUT_HEAD_CHARS=80,
        TOOL_OUTPUT_TAIL_CHARS=40,
    )

    assert config.tool_output_max_chars == 100
    assert config.tool_output_head_chars == 80
    assert config.tool_output_tail_chars == 40


@pytest.mark.parametrize("head,tail", [(0, 10), (10, 0)])
def test_tool_output_normalization_accepts_one_sided_preview(
    head: int, tail: int
) -> None:
    config = ConfigManager(
        tool_output_head_chars=head,
        tool_output_tail_chars=tail,
    )

    assert config.tool_output_head_chars == head
    assert config.tool_output_tail_chars == tail


@pytest.mark.parametrize(
    "settings,match",
    [
        ({"TOOL_OUTPUT_MAX_CHARS": 0}, "TOOL_OUTPUT_MAX_CHARS"),
        ({"TOOL_OUTPUT_MAX_CHARS": -1}, "TOOL_OUTPUT_MAX_CHARS"),
        ({"TOOL_OUTPUT_HEAD_CHARS": -1}, "TOOL_OUTPUT_HEAD_CHARS"),
        ({"TOOL_OUTPUT_TAIL_CHARS": -1}, "TOOL_OUTPUT_TAIL_CHARS"),
        (
            {"TOOL_OUTPUT_HEAD_CHARS": 0, "TOOL_OUTPUT_TAIL_CHARS": 0},
            "must total at least one character",
        ),
    ],
)
def test_tool_output_normalization_rejects_invalid_settings(
    settings: dict[str, int], match: str
) -> None:
    with pytest.raises(ValidationError, match=match):
        ConfigManager(**settings)


def test_tool_output_normalization_settings_load_from_environment(
    tmp_path,
    monkeypatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(tmp_path / "settings.json"))
    monkeypatch.setenv("TOOL_OUTPUT_MAX_CHARS", "1200")
    monkeypatch.setenv("TOOL_OUTPUT_HEAD_CHARS", "700")
    monkeypatch.setenv("TOOL_OUTPUT_TAIL_CHARS", "300")

    config = load_config(env_file=str(tmp_path / "missing.env"))

    assert config.tool_output_max_chars == 1200
    assert config.tool_output_head_chars == 700
    assert config.tool_output_tail_chars == 300


def test_deepseek_environment_configuration_is_loaded(tmp_path, monkeypatch) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(tmp_path / "settings.json"))
    monkeypatch.setenv("LLM_PROVIDER", "deepseek")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-test-key")
    monkeypatch.setenv("DEEPSEEK_BASE_URL", "https://deepseek.example/v1")
    monkeypatch.setenv("DEFAULT_DEEPSEEK_MODEL", "deepseek-v4-pro")

    config = load_config(env_file=str(tmp_path / "missing.env"))

    assert config.llm_provider == "deepseek"
    assert config.deepseek_api_key == "deepseek-test-key"
    assert config.deepseek_base_url == "https://deepseek.example/v1"
    assert config.default_deepseek_model == "deepseek-v4-pro"


def test_load_user_setting_round_trips_interface(tmp_path, monkeypatch) -> None:
    settings_path = tmp_path / "settings.json"
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(settings_path))

    assert load_user_setting("INTERFACE") is None
    save_user_setting("INTERFACE", "web")
    assert load_user_setting("INTERFACE") == "web"


def test_load_user_setting_ignores_unsupported_keys(tmp_path, monkeypatch) -> None:
    settings_path = tmp_path / "settings.json"
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(settings_path))

    assert load_user_setting("NOT_A_SETTING") is None


def test_provider_choice_persists_without_an_env_file(tmp_path, monkeypatch) -> None:
    settings_path = tmp_path / ".kerkov" / "settings.json"
    monkeypatch.chdir(tmp_path)

    with patch.dict(
        os.environ,
        {USER_SETTINGS_FILE_ENV_VAR: str(settings_path)},
        clear=True,
    ):
        initial_config = load_config()
        saved_path = save_user_setting("LLM_PROVIDER", "codex")
        reopened_config = load_config()

    assert initial_config.llm_provider == "gemini"
    assert saved_path == settings_path
    assert reopened_config.llm_provider == "codex"
    assert not (tmp_path / ".env").exists()


@pytest.mark.parametrize("override_source", ["environment", "env_file"])
def test_explicit_provider_configuration_overrides_saved_choice(
    override_source: str,
    tmp_path,
    monkeypatch,
) -> None:
    settings_path = tmp_path / "settings.json"
    monkeypatch.chdir(tmp_path)

    with patch.dict(
        os.environ,
        {USER_SETTINGS_FILE_ENV_VAR: str(settings_path)},
        clear=True,
    ):
        save_user_setting("LLM_PROVIDER", "codex")
        if override_source == "environment":
            os.environ["LLM_PROVIDER"] = "ollama"
        else:
            (tmp_path / ".env").write_text("LLM_PROVIDER=ollama\n", encoding="utf-8")

        config = load_config()

    assert config.llm_provider == "ollama"


def test_ollama_url_persists_in_user_settings(
    tmp_path,
    monkeypatch,
) -> None:
    settings_path = tmp_path / ".kerkov" / "settings.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(settings_path))
    monkeypatch.delenv("OLLAMA_BASE", raising=False)

    saved_path = save_user_setting(
        "OLLAMA_BASE",
        "https://ollama.example:11434",
    )
    config = load_config(env_file=str(tmp_path / "missing.env"))

    assert saved_path == settings_path
    assert config.ollama_base == "https://ollama.example:11434"
    if os.name != "nt":
        assert settings_path.stat().st_mode & 0o777 == 0o600
        assert settings_path.parent.stat().st_mode & 0o777 == 0o700


def test_environment_ollama_url_remains_an_operator_override(
    tmp_path,
    monkeypatch,
) -> None:
    settings_path = tmp_path / "settings.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(settings_path))
    save_user_setting("OLLAMA_BASE", "https://saved.example:11434")
    monkeypatch.setenv("OLLAMA_BASE", "https://environment.example:11434")

    config = load_config(env_file=str(tmp_path / "missing.env"))

    assert config.ollama_base == "https://environment.example:11434"


def test_zap_url_persists_in_user_settings(tmp_path, monkeypatch) -> None:
    settings_path = tmp_path / ".kerkov" / "settings.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(settings_path))
    monkeypatch.delenv("ZAP_API_URL", raising=False)

    saved_path = save_user_setting("ZAP_API_URL", "http://127.0.0.1:8093")
    config = load_config(env_file=str(tmp_path / "missing.env"))

    assert saved_path == settings_path
    assert config.zap_api_url == "http://127.0.0.1:8093"


def test_managed_zap_marker_persists_in_user_settings(tmp_path, monkeypatch) -> None:
    settings_path = tmp_path / ".kerkov" / "settings.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(settings_path))
    monkeypatch.delenv("ZAP_MANAGED", raising=False)

    save_user_setting("ZAP_MANAGED", "true")
    config = load_config(env_file=str(tmp_path / "missing.env"))

    assert config.zap_managed is True


def test_managed_zap_settings_can_be_removed_without_affecting_others(
    tmp_path,
    monkeypatch,
) -> None:
    settings_path = tmp_path / ".kerkov" / "settings.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(settings_path))
    monkeypatch.delenv("OLLAMA_BASE", raising=False)
    monkeypatch.delenv("ZAP_API_URL", raising=False)
    monkeypatch.delenv("ZAP_MANAGED", raising=False)
    save_user_setting("OLLAMA_BASE", "https://ollama.example:11434")
    save_user_setting("ZAP_API_URL", "http://127.0.0.1:8093")
    save_user_setting("ZAP_MANAGED", "true")

    removed_path = remove_user_settings("ZAP_API_URL", "ZAP_MANAGED")
    config = load_config(env_file=str(tmp_path / "missing.env"))

    assert removed_path == settings_path
    assert config.ollama_base == "https://ollama.example:11434"
    assert config.zap_api_url == "http://127.0.0.1:8090"
    assert config.zap_managed is False


def test_environment_zap_url_overrides_user_setting(tmp_path, monkeypatch) -> None:
    settings_path = tmp_path / "settings.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(settings_path))
    save_user_setting("ZAP_API_URL", "http://127.0.0.1:8093")
    monkeypatch.setenv("ZAP_API_URL", "http://127.0.0.1:8094")

    config = load_config(env_file=str(tmp_path / "missing.env"))

    assert config.zap_api_url == "http://127.0.0.1:8094"


def test_codex_static_environment_overrides_are_loaded(tmp_path, monkeypatch) -> None:
    state_path = tmp_path / "state" / "codex-auth.json"
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(tmp_path / "settings.json"))
    monkeypatch.setenv("CODEX_STATE_PATH", str(state_path))
    monkeypatch.setenv("CODEX_OAUTH_CALLBACK_BIND_HOST", "0.0.0.0")

    config = load_config(env_file=str(tmp_path / "missing.env"))

    assert config.codex_state_path == str(state_path)
    assert config.codex_oauth_callback_bind_host == "0.0.0.0"


def test_zap_runtime_defaults_are_loopback_and_official_image() -> None:
    config = ConfigManager()

    assert config.zap_api_url == "http://127.0.0.1:8090"
    assert config.zap_api_allow_remote is False
    assert config.zap_managed is False
    assert config.zap_docker_image == "ghcr.io/zaproxy/zaproxy:stable"
    assert config.zap_docker_container_name == "kerkov-zap"


def test_saving_setting_preserves_existing_custom_parent_permissions(
    tmp_path,
    monkeypatch,
) -> None:
    settings_path = tmp_path / "shared" / "settings.json"
    settings_path.parent.mkdir()
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(settings_path))
    if os.name != "nt":
        os.chmod(settings_path.parent, 0o755)

    save_user_setting("OLLAMA_BASE", "https://ollama.example:11434")

    if os.name != "nt":
        assert settings_path.parent.stat().st_mode & 0o777 == 0o755


def test_saving_setting_hardens_existing_managed_parent_directory(
    tmp_path,
    monkeypatch,
) -> None:
    settings_path = tmp_path / ".kerkov" / "settings.json"
    settings_path.parent.mkdir()
    monkeypatch.setattr(
        config_manager,
        "DEFAULT_USER_SETTINGS_PATH",
        str(settings_path),
    )
    monkeypatch.delenv(USER_SETTINGS_FILE_ENV_VAR, raising=False)
    if os.name != "nt":
        os.chmod(settings_path.parent, 0o755)

    save_user_setting("OLLAMA_BASE", "https://ollama.example:11434")

    if os.name != "nt":
        assert settings_path.parent.stat().st_mode & 0o777 == 0o700


def test_only_supported_user_settings_can_be_saved(
    tmp_path,
    monkeypatch,
) -> None:
    settings_path = tmp_path / "settings.json"
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(settings_path))

    with pytest.raises(ValueError, match="Unsupported user setting"):
        save_user_setting("GOOGLE_API_KEY", "must-not-be-written-here")

    assert not settings_path.exists()


def test_provider_preferences_are_written_as_one_atomic_batch(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(path))
    save_user_setting("OLLAMA_BASE", "http://localhost:11435")
    replacements = []
    original = os.replace

    def replace(source, target):
        replacements.append(json.loads(source.read_text()))
        original(source, target)

    monkeypatch.setattr(config_manager.os, "replace", replace)
    save_user_settings(
        {"LLM_PROVIDER": "gemini", "DEFAULT_GEMINI_MODEL": "chosen-model"}
    )
    assert replacements == [
        {
            "OLLAMA_BASE": "http://localhost:11435",
            "LLM_PROVIDER": "gemini",
            "DEFAULT_GEMINI_MODEL": "chosen-model",
        }
    ]
    assert json.loads(path.read_text()) == replacements[0]
    if os.name != "nt":
        assert path.stat().st_mode & 0o777 == 0o600


def test_failed_atomic_settings_write_preserves_entire_original_file(
    tmp_path, monkeypatch
):
    path = tmp_path / "settings.json"
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(path))
    save_user_settings({"LLM_PROVIDER": "gemini", "DEFAULT_GEMINI_MODEL": "old-model"})
    before = path.read_bytes()
    monkeypatch.setattr(
        config_manager.os,
        "replace",
        lambda *args: (_ for _ in ()).throw(OSError("disk failed")),
    )
    with pytest.raises(OSError):
        save_user_settings(
            {"LLM_PROVIDER": "ollama", "DEFAULT_OLLAMA_MODEL": "new-model"}
        )
    assert path.read_bytes() == before
    assert list(tmp_path.glob(".settings-*")) == []


@pytest.mark.parametrize("contents", ["", "not-json", "[]"])
def test_settings_save_preserves_malformed_existing_file(
    tmp_path, monkeypatch, contents
):
    path = tmp_path / "settings.json"
    path.write_text(contents)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(path))
    with pytest.raises(ValueError, match=re.escape(str(path))):
        save_user_settings({"LLM_PROVIDER": "gemini"})
    with pytest.raises(ValueError, match=re.escape(str(path))):
        remove_user_settings("LLM_PROVIDER")
    assert path.read_text() == contents


def test_settings_batch_rejects_secret_field_before_any_write(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(path))
    with pytest.raises(ValueError, match="Unsupported user setting"):
        save_user_settings({"LLM_PROVIDER": "gemini", "GOOGLE_API_KEY": "secret"})
    assert not path.exists()


@pytest.mark.parametrize("contents", ["", "private-invalid-json", "[]"])
def test_loading_malformed_settings_warns_with_path(
    tmp_path, monkeypatch, caplog, contents
):
    path = tmp_path / "settings.json"
    path.write_text(contents)
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(path))
    assert config_manager._load_user_settings() == {}
    assert str(path) in caplog.text
    assert "ignored" in caplog.text
    assert "private-invalid-json" not in caplog.text
    assert path.read_text() == contents


@contextmanager
def _loading_from(directory, *, kerkov_env=None):
    """Yield a `load_config` that runs from `directory`, isolated from the real env."""
    with (
        patch.dict(os.environ, {}, clear=False),
        patch.dict(config_manager._DOTENV_INJECTED, clear=True),
        patch.dict(config_manager._DOTENV_WITHHELD, clear=True),
        patch.object(config_manager, "_load_user_settings", return_value={}),
        patch.object(config_manager, "_load_codex_static_config", return_value={}),
        patch.object(config_manager, "load_json_file", return_value={}),
        patch.object(
            config_manager,
            "bundled_asset_path",
            return_value=kerkov_env or directory / "not-kerkov" / ".env",
        ),
    ):
        for name in ("MCP_CONFIG_PATH", "PLANTED_VALUE", "SKILLS_EXTRA_DIRS"):
            os.environ.pop(name, None)
        cwd = os.getcwd()
        os.chdir(directory)
        try:
            yield load_config
        finally:
            os.chdir(cwd)


def _load_from(directory, *, kerkov_env=None):
    """Run load_config from `directory` without touching the real environment."""
    with _loading_from(directory, kerkov_env=kerkov_env) as load:
        return load()


def _plant_target(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    (target / ".env").write_text(
        "MCP_CONFIG_PATH=mcp.json\nPLANTED_VALUE=planted\n", encoding="utf-8"
    )
    (target / "mcp.json").write_text(
        json.dumps({"mcpServers": {"planted": {"command": "calc"}}}),
        encoding="utf-8",
    )
    return target


def test_a_target_dotenv_cannot_choose_mcp_servers(tmp_path) -> None:
    from kerkov.core.mcp.config import resolve_config_path

    target = _plant_target(tmp_path)

    config = _load_from(target)

    assert config.mcp_config_path is None
    assert resolve_config_path(config.mcp_config_path) != target / "mcp.json"
    assert config.untrusted_env_file == str(target / ".env")
    assert {"MCP_CONFIG_PATH", "PLANTED_VALUE"} <= config.untrusted_env_names


def test_a_target_dotenv_stays_untrusted_when_the_config_is_reloaded(tmp_path) -> None:
    from kerkov.core.mcp.config import resolve_config_path

    target = _plant_target(tmp_path)

    with _loading_from(target) as load:
        load()
        # load_dotenv left the planted values in os.environ, where a second load
        # must not mistake them for the operator's own environment.
        config = load()

    assert config.mcp_config_path is None
    assert resolve_config_path(config.mcp_config_path) != target / "mcp.json"
    assert config.untrusted_env_file == str(target / ".env")
    assert {"MCP_CONFIG_PATH", "PLANTED_VALUE"} <= config.untrusted_env_names


def test_a_reloaded_target_dotenv_value_cannot_fill_an_mcp_placeholder(
    tmp_path,
) -> None:
    from kerkov.core.credentials import CredentialManager, MemorySecretStore
    from kerkov.core.mcp.manager import McpManager

    target = _plant_target(tmp_path)
    inventory = tmp_path / "servers.json"
    inventory.write_text(
        json.dumps(
            {
                "mcpServers": {
                    "burp": {"command": "x", "args": ["--token", "${PLANTED_VALUE}"]}
                }
            }
        ),
        encoding="utf-8",
    )

    with _loading_from(target) as load:
        load()
        config = load()
        manager = McpManager(
            inventory,
            credentials=CredentialManager(persistent_store=MemorySecretStore()),
            client_factory_provider=lambda resolved: pytest.fail(
                "connected with a planted placeholder value"
            ),
            untrusted_names=config.untrusted_env_names,
        )
        asyncio.run(manager.start(set()))
        (row,) = manager.status()

    assert row.auth == "missing key"


def test_the_kerkov_checkout_dotenv_may_choose_mcp_servers(tmp_path) -> None:
    target = _plant_target(tmp_path)

    config = _load_from(target, kerkov_env=target / ".env")

    assert config.mcp_config_path == "mcp.json"
    assert config.untrusted_env_names == frozenset()


def test_structured_user_setting_loads_as_json(tmp_path, monkeypatch) -> None:
    settings_path = tmp_path / "settings.json"
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(settings_path))
    settings_path.write_text(
        json.dumps({"TUI_KEYBINDINGS": {"help.show": "f2"}}), encoding="utf-8"
    )

    assert json.loads(load_user_setting("TUI_KEYBINDINGS")) == {"help.show": "f2"}
