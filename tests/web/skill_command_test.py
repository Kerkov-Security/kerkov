"""`/skill` in the web console: listing, search and reload."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from kerkov.core.config_manager import ConfigManager
from kerkov.models.basic_models import Message
from kerkov.tools.skill_tool import SkillTool, SkillToolParams
from kerkov.web.runtime.events import WebEventBus
from kerkov.web.runtime.session import WebKerkovSession


def _write_skill(root: Path, name: str) -> None:
    (root / name).mkdir(parents=True)
    (root / name / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: About {name}\n---\n\nBody.\n",
        encoding="utf-8",
    )


def _create_session(tmp_path: Path) -> WebKerkovSession:
    (tmp_path / "extra").mkdir()
    config = ConfigManager(
        GOOGLE_API_KEY="test",
        EXECUTION_ENABLED=False,
        SKILLS_EXTRA_DIRS=str(tmp_path / "extra"),
        WORKSPACE_DIR=str(tmp_path / "workspaces"),
        USER_APPROVALS_PATH=str(tmp_path / "approvals.yaml"),
        HTTP_PROFILES_PATH=str(tmp_path / "missing-http-profiles.yaml"),
    )
    return WebKerkovSession(WebEventBus(), config=config)


async def _run(session: WebKerkovSession, command: str) -> dict[str, Any]:
    await session.handle_user_message(command, message_id="m1")
    (event,) = session.bus.drain_nowait()
    assert event["type"] == "skill.result"
    assert event["payload"]["reply_to"] == "m1"
    return event["payload"]


def _tool(tools: list) -> SkillTool:
    (tool,) = [tool for tool in tools if isinstance(tool, SkillTool)]
    return tool


@pytest.mark.asyncio
async def test_reload_updates_every_view_and_keeps_the_conversation(
    tmp_path: Path,
) -> None:
    session = _create_session(tmp_path)
    question = Message(role="user", content="Earlier question")
    with patch.object(session.engagements, "claim"):
        session._apply_system_prompt_if_needed()
    session.conversation_history.append(question)
    session.bus.drain_nowait()
    prompt = session.conversation_history[0].content
    pool = session._master_tools_snapshot
    order = [tool.name for tool in session.tools]
    running_agent_tool = _tool(list(pool))

    unchanged = await _run(session, "/skill reload")
    assert unchanged["detail"] == "No skills changed."
    assert session.conversation_history[0].content == prompt

    _write_skill(tmp_path / "extra", "fresh-skill")
    reloaded = await _run(session, "/skill reload")

    assert "Added: fresh-skill" in reloaded["detail"]
    assert "prompt cache" in reloaded["detail"]
    assert "- fresh-skill: About fresh-skill" in (
        session.conversation_history[0].content or ""
    )
    assert session.conversation_history[1] is question
    assert session._master_tools_snapshot is pool
    assert [tool.name for tool in session.tools] == order
    assert _tool(pool) is not running_agent_tool

    load = SkillToolParams(action="load", skill_id="fresh-skill")
    assert (await _tool(session.tools).run(load)).success
    assert (await _tool(pool).run(load)).success
    assert not (await running_agent_tool.run(load)).success

    assert "fresh-skill" in (await _run(session, "/skill"))["detail"]
    assert "fresh-skill" in (await _run(session, "/skill search fresh"))["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("verb", ["install example/skills", "update pdf", "remove pdf"])
async def test_changing_installed_skills_stays_in_the_cli(
    tmp_path: Path, verb: str
) -> None:
    session = _create_session(tmp_path)
    with patch("httpx.AsyncClient") as client:
        payload = await _run(session, f"/skill {verb}")
    client.assert_not_called()
    assert payload["failed"] is True
    assert "then `/skill reload` here" in payload["detail"]


@pytest.mark.asyncio
async def test_loading_by_name_points_to_a_message(tmp_path: Path) -> None:
    session = _create_session(tmp_path)
    payload = await _run(session, "/skill localhost-scan")
    assert payload["failed"] is True
    assert "ask for it by name" in payload["detail"]
    assert session.conversation_history == []
