"""Deferred tools across a browser session's engagements, agents and direct actions."""

import pytest

from kerkov.models.basic_models import LLMResponse, ToolCall
from kerkov.web.runtime.events import WebEventBus
from kerkov.web.runtime.session import WebKerkovSession
from tests.web.engagement_runtime_test import request
from tests.web.web_runtime_test import _config, _FakeProvider


class _ObservedProvider(_FakeProvider):
    def __init__(self) -> None:
        super().__init__([])
        self.offered: list[list[str]] = []

    async def complete(self, messages, *args, **kwargs):
        self.offered.append([tool.name for tool in kwargs.get("tools") or []])
        return await super().complete(messages, *args, **kwargs)


def _load(name: str) -> LLMResponse:
    return LLMResponse(
        content="",
        model="fake-model",
        tool_calls=[
            ToolCall(tool_name="load_tools", parameters={"names": [name]}, call_id="c1")
        ],
    )


def _answer(text: str = "done") -> LLMResponse:
    return LLMResponse(content=text, model="fake-model")


@pytest.fixture
def session(tmp_path):
    instance = WebKerkovSession(
        WebEventBus(),
        config=_config(tmp_path, execution_enabled=True),
        provider=_ObservedProvider(),
    )
    yield instance
    instance.close()


async def _turn(session, text, *replies) -> list[list[str]]:
    session.provider.offered.clear()
    session.provider.responses = list(replies)
    await session.handle_user_message(text)
    return list(session.provider.offered)


@pytest.mark.asyncio
async def test_loaded_tools_follow_the_engagement_through_clear_and_resume(session):
    await session.initialize()

    first = await _turn(session, "scan it", _load("sast_scan"), _answer())
    engagement_id = session.engagement_store.engagement_id
    assert "sast_scan" not in first[0]
    assert "sast_scan" in first[1]

    await request(session, "new")
    [offered] = await _turn(session, "hello", _answer())
    assert "sast_scan" not in offered

    restored = await request(session, "resume", engagement_id=engagement_id)
    assert restored["messages"]
    [offered] = await _turn(session, "again", _answer())
    assert offered == first[1]


@pytest.mark.asyncio
async def test_a_resume_does_not_bring_back_a_tool_the_console_no_longer_has(
    session, tmp_path
):
    await session.initialize()
    await _turn(session, "scan it", _load("sast_scan"), _answer())
    engagement_id = session.engagement_store.engagement_id
    session.close()

    locked = WebKerkovSession(
        WebEventBus(),
        config=_config(tmp_path, execution_enabled=False),
        provider=_ObservedProvider(),
    )
    try:
        await locked.initialize()
        await request(locked, "resume", engagement_id=engagement_id)
        [offered] = await _turn(locked, "again", _answer())
        assert "sast_scan" not in offered
    finally:
        locked.close()


@pytest.mark.asyncio
async def test_agents_and_direct_actions_keep_every_registered_tool(session):
    await session.initialize()

    registered = {tool.name for tool in session.tools}
    agent_pool = {tool.name for tool in session._master_tools_snapshot}
    [offered] = await _turn(session, "hello", _answer())

    assert {"compliance_scan", "container_lifecycle", "ansible"} <= registered
    assert {"compliance_scan", "container_lifecycle", "ansible"} <= agent_pool
    assert not {"compliance_scan", "container_lifecycle", "ansible"} & set(offered)
    assert "load_tools" in offered
    assert "load_tools" not in agent_pool
