"""Isolation shared by every test."""

import pytest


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
