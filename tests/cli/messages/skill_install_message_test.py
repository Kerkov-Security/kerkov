"""`/skill install`, `update` and `remove` ask before they change anything."""

import asyncio
import io
from pathlib import Path
from typing import Optional
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from rich.console import Console

from kerkov.cli.input_parser import InputParser
from kerkov.cli.messages.skill_install_message import SkillInstallMessage
from kerkov.context.skills.models import SkillReload
from kerkov.context.skills.skill_installer import SkillInstaller
from kerkov.context.skills.skill_manager import SkillManager
from kerkov.core.cancellable_task import EventInterrupt
from kerkov.core.github_repositories import GitHubRepositories
from tests.context.skills.skill_installer_test import (
    FIRST,
    SECOND,
    _create_archive,
    _FakeGitHub,
    _skill_md,
)


@pytest.fixture
def github() -> _FakeGitHub:
    return _FakeGitHub(
        _create_archive(
            {
                "pdf/SKILL.md": _skill_md("pdf").replace(
                    b"About pdf", b'"[red]Fill\\e[2J forms"'
                ),
                "pdf/scripts/fill.py": b"print('fill')\n",
            }
        )
    )


@pytest.fixture
def cli(tmp_path: Path) -> MagicMock:
    (tmp_path / "skills").mkdir()
    cli = MagicMock()
    cli._non_interactive = False
    cli.tools = []
    cli.skill_manager = SkillManager(skills_dir=str(tmp_path / "skills"))
    cli.console = Console(file=io.StringIO(), width=2000)
    cli.reload_skills = AsyncMock(return_value=SkillReload(added=["pdf"]))
    cli.input_manager = EventInterrupt()
    cli.input_manager.choose = AsyncMock(return_value="yes")
    return cli


def _run(
    cli: MagicMock, github: _FakeGitHub, root: Path, command: str
) -> tuple[str, SkillInstallMessage]:
    message = InputParser.parse_for_message_type(command)
    assert isinstance(message, SkillInstallMessage)
    cli.console.file = io.StringIO()
    with patch(
        "kerkov.cli.messages.skill_install_message.SkillInstaller",
        lambda: SkillInstaller(root, github.client()),
    ):
        asyncio.run(message.execute(cli))
    return cli.console.file.getvalue(), message


def test_the_review_comes_before_the_question(
    cli: MagicMock, github: _FakeGitHub, tmp_path: Path
) -> None:
    root = tmp_path / "installed"
    seen: list[str] = []

    async def choose(question: str, options: list, *, default: str) -> Optional[str]:
        seen.append(cli.console.file.getvalue())
        assert default == "cancel"
        assert "scripts/fill.py" in question and FIRST[:12] in question
        assert not (root / "pdf").exists()
        return "yes"

    cli.input_manager.choose = choose
    printed, _ = _run(cli, github, root, "/skill install example/skills")

    (review,) = seen
    assert "Source: https://github.com/example/skills (default branch)" in review
    assert f"Commit: {FIRST}" in review
    assert "script  scripts/fill.py" in review
    assert "[red]Fill[2J forms" in review and "\x1b" not in review
    assert "✓ Installed pdf" in printed and "Added: pdf" in printed
    assert (root / "pdf" / "SKILL.md").is_file()
    cli.reload_skills.assert_awaited_once()


@pytest.mark.parametrize("answer", ["cancel", None])
def test_declining_changes_nothing(
    cli: MagicMock, github: _FakeGitHub, tmp_path: Path, answer: Optional[str]
) -> None:
    root = tmp_path / "installed"
    _run(cli, github, root, "/skill install example/skills")
    cli.reload_skills.reset_mock()
    cli.input_manager.choose.return_value = answer
    github.push(_create_archive({"pdf/SKILL.md": _skill_md("pdf", "New.")}))

    for command in ("/skill update pdf", "/skill remove pdf"):
        printed, _ = _run(cli, github, root, command)
        assert "Nothing was" in printed
    assert "New." not in (root / "pdf" / "SKILL.md").read_text(encoding="utf-8")
    cli.reload_skills.assert_not_awaited()


def test_update_and_remove_report_what_they_did(
    cli: MagicMock, github: _FakeGitHub, tmp_path: Path
) -> None:
    root = tmp_path / "installed"
    _run(cli, github, root, "/skill install example/skills pdf --ref main")
    printed, _ = _run(cli, github, root, "/skill update pdf")
    assert "already at that commit" in printed

    github.push(_create_archive({"pdf/SKILL.md": _skill_md("pdf", "New.")}))
    (root / "pdf" / "notes.md").write_text("Mine", encoding="utf-8")
    printed, _ = _run(cli, github, root, "/skill update pdf")
    assert f"Installed now: {FIRST}" in printed and f"Commit: {SECOND}" in printed
    assert "+New." in printed and "Local edits will be lost: notes.md" in printed
    assert "✓ Updated pdf" in printed

    cli.input_manager.choose.return_value = "remove"
    printed, _ = _run(cli, github, root, "/skill remove pdf")
    assert "✓ Removed pdf" in printed
    assert not (root / "pdf").exists()


@pytest.mark.parametrize("command", ["update", "remove"])
def test_a_skill_an_interrupted_update_set_aside_can_be_changed(
    cli: MagicMock, github: _FakeGitHub, tmp_path: Path, command: str
) -> None:
    root = tmp_path / "installed"
    _run(cli, github, root, "/skill install example/skills")
    cli.reload_skills.reset_mock()
    (root / ".previous").mkdir()
    (root / "pdf").rename(root / ".previous" / "pdf")

    cli.input_manager.choose.return_value = "cancel"
    printed, _ = _run(cli, github, root, f"/skill {command} pdf")

    assert "Restored a skill" in printed and "did not install" not in printed
    assert (root / "pdf" / "SKILL.md").is_file()
    cli.reload_skills.assert_awaited_once()


@pytest.mark.parametrize("stalled", [True, False])
@pytest.mark.parametrize(
    "command", ["/skill install example/skills other", "/skill update pdf"]
)
def test_stopping_a_download_never_opens_the_review(
    cli: MagicMock, github: _FakeGitHub, tmp_path: Path, command: str, stalled: bool
) -> None:
    root = tmp_path / "installed"
    _run(cli, github, root, "/skill install example/skills pdf")
    files = {"other/SKILL.md": _skill_md("other"), "pdf/SKILL.md": _skill_md("pdf")}
    github.push(_create_archive(files))
    cli.input_manager.choose.reset_mock()
    download = GitHubRepositories.download_commit

    async def stopped_download(*args) -> bytes:
        cli.input_manager.interrupt_requested.set()
        if stalled:
            await asyncio.Event().wait()
        return await download(*args)

    with patch.object(GitHubRepositories, "download_commit", stopped_download):
        printed, _ = _run(cli, github, root, command)

    assert "Stopped. Nothing was changed." in printed
    cli.input_manager.choose.assert_not_awaited()
    assert not cli.input_manager.interrupt_requested.is_set()
    assert [path.name for path in root.iterdir() if path.name[0] != "."] == ["pdf"]
    assert list((root / ".staging").iterdir()) == []


@pytest.mark.parametrize(
    "command",
    [
        "/skill install",
        "/skill install a/b c d",
        "/skill install a/b --ref",
        "/skill install a/b --force",
        "/skill update",
        "/skill remove pdf --ref main",
    ],
)
def test_wrong_usage_is_explained(
    cli: MagicMock, github: _FakeGitHub, tmp_path: Path, command: str
) -> None:
    printed, _ = _run(cli, github, tmp_path / "installed", command)
    assert "Use /skill install" in printed
    assert github.requests == []


def test_a_one_shot_run_is_refused(
    cli: MagicMock, github: _FakeGitHub, tmp_path: Path
) -> None:
    cli._non_interactive = True
    printed, _ = _run(
        cli, github, tmp_path / "installed", "/skill install example/skills"
    )
    assert "needs an interactive session" in printed
    assert github.requests == []
    cli._record_one_shot_failure.assert_called_once()
