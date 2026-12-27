"""The bundled `kerkov-help` skill must point at docs that ship with Kerkov."""

import asyncio
import re
from pathlib import Path

from kerkov.context.skills.skill_manager import MAX_CATALOG_DESC_CHARS, SkillManager
from kerkov.core.tool_output import TOOL_OUTPUT_MAX_CHARS
from kerkov.tools.read_tool import ReadTool, ReadToolParams
from kerkov.tools.skill_tool import SkillTool, SkillToolParams

ROOT = Path(__file__).parents[3]
PAGE = re.compile(r"`((?:get-started|guides|reference|security)/[^`]+\.md)`")


def _create_manager() -> SkillManager:
    return SkillManager(skills_dir=str(ROOT / "skills"))


def test_every_page_the_skill_names_exists() -> None:
    entry = _create_manager().get_skill("kerkov-help")
    assert entry is not None
    pages = PAGE.findall(entry.content)
    assert len(pages) > 30
    assert [page for page in pages if not (ROOT / "docs" / page).is_file()] == []


def test_the_skill_loads_whole_and_its_paths_can_be_read() -> None:
    tool = SkillTool(_create_manager())
    result = asyncio.run(
        tool.run(SkillToolParams(action="load", skill_id="kerkov-help"))
    )
    assert result.success
    # A longer skill would lose its middle before the model sees it.
    assert len(result.output) + len(repr(result.metadata)) < TOOL_OUTPUT_MAX_CHARS
    assert "<kerkov_docs>" not in result.output
    match = re.search(r"example `([^`]+/guides/approvals\.md)`", result.output)
    assert match is not None
    read = asyncio.run(
        ReadTool().run(ReadToolParams(file_path=match.group(1), offset=0))
    )
    assert read.success and read.output.startswith("# ")


def test_the_catalog_offers_it_for_questions_about_kerkov() -> None:
    manager = _create_manager()
    entry = manager.get_skill("kerkov-help")
    assert entry is not None and len(entry.description) <= MAX_CATALOG_DESC_CHARS
    summary = manager.get_catalog_summary()
    assert f"- kerkov-help: {entry.description}\n" in summary
    assert "a question about Kerkov itself" in summary
    assert str(ROOT) not in summary and ROOT.as_posix() not in summary
    for query in ("kerkov settings", "how do approvals work", "kerkov commands"):
        assert manager.search(query)[0].name == "kerkov-help"


def test_docs_come_from_the_package_not_the_user_directory(monkeypatch) -> None:
    monkeypatch.setattr(
        "kerkov.context.skills.skill_manager.bundled_asset_path",
        lambda name: Path("/site-packages/kerkov/bundled") / name,
    )
    rendered = _create_manager().load_skill("kerkov-help")
    assert rendered is not None
    assert "/site-packages/kerkov/bundled/docs/guides/approvals.md" in rendered
