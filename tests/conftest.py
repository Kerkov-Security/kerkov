"""Isolation shared by every test."""

import pytest


@pytest.fixture(autouse=True)
def isolated_global_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep the developer's own global skills out of every session under test."""
    monkeypatch.setattr(
        "kerkov.context.skills.skill_manager.global_skill_dirs", lambda: []
    )
