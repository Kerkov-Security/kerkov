"""Isolation shared by every test."""

import pytest

from kerkov.core.config_manager import USER_SETTINGS_FILE_ENV_VAR


@pytest.fixture(autouse=True)
def isolated_user_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Keep every test away from the developer's saved settings and sign-ins."""
    directory = tmp_path_factory.mktemp("user-settings")
    monkeypatch.setenv(USER_SETTINGS_FILE_ENV_VAR, str(directory / "settings.json"))
    monkeypatch.setenv("CODEX_STATE_PATH", str(directory / "auth.json"))


@pytest.fixture(autouse=True)
def isolated_global_skills(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Keep the developer's own skills out of every session under test."""
    installed = tmp_path_factory.getbasetemp() / "no-installed-skills"
    monkeypatch.setattr(
        "kerkov.context.skills.skill_manager.installed_skills_dir", lambda: installed
    )
    monkeypatch.setattr(
        "kerkov.context.skills.skill_manager.global_skill_dirs", lambda: []
    )
