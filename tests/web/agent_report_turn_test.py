"""A finished background agent continues the conversation without a message."""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("django")
pytest.importorskip("channels")
pytest.importorskip("daphne")

from kerkov.models.basic_models import LLMResponse
from tests.web.agent_panel_test import _report, _spawn
from tests.web.inventory_transport_test import _communicator, _until, runtime
from tests.web.web_runtime_test import _FakeProvider


class _Provider(_FakeProvider):
    """Answers each turn, holding the first one while `gate` is closed."""

    def __init__(self) -> None:
        super().__init__([])
        self.started = asyncio.Event()
        self.gate = asyncio.Event()
        self.gate.set()

    async def complete(self, messages, *args, **kwargs) -> LLMResponse:
        self.requests.append(list(messages))
        self.started.set()
        await self.gate.wait()
        return LLMResponse(content="Continuing.", model="fake-model")


async def _connect(runtime):
    communicator = _communicator()
    assert (await communicator.connect())[0]
    await _until(communicator, "session.ready")
    provider = _Provider()
    runtime[0].provider_manager.set_provider(provider)
    return communicator, runtime[0], provider


def _agent(web, finish: asyncio.Event):
    async def run(agent):
        await finish.wait()
        return _report(agent)

    return _spawn(web, run)


async def _send(communicator, message_id: str = "m1") -> None:
    await communicator.send_json_to(
        {"type": "user.message", "message_id": message_id, "message": "hello"}
    )


async def _settled(provider, requests: int) -> None:
    """Give a turn that must not start every chance to start."""
    for _ in range(20):
        await asyncio.sleep(0)
    await asyncio.sleep(0.05)
    assert len(provider.requests) == requests


@pytest.mark.asyncio
async def test_a_report_on_an_idle_conversation_starts_one_turn(runtime):
    communicator, web, provider = await _connect(runtime)
    try:
        finish = asyncio.Event()
        agent = _agent(web, finish)
        finish.set()
        started = await _until(communicator, "agent.turn")
        assert started["agents"] == [agent.display_name()]
        done = await _until(communicator, "user.message.complete")
        assert done == {"message_id": started["message_id"], "stopped": False}
        assert agent.report_delivered
        [request] = provider.requests
        assert "Found one issue" in request[-1].content
        # The report is the only thing added: no message is attributed to the user.
        assert [m.role for m in web.conversation_history[-2:]] == ["user", "assistant"]
        await _settled(provider, 1)
    finally:
        await communicator.disconnect()


@pytest.mark.asyncio
async def test_a_report_landing_mid_turn_is_picked_up_when_the_turn_ends(runtime):
    communicator, web, provider = await _connect(runtime)
    try:
        provider.gate.clear()
        await _send(communicator)
        await asyncio.wait_for(provider.started.wait(), 2)
        finish = asyncio.Event()
        agent = _agent(web, finish)
        finish.set()
        await asyncio.wait_for(agent.task_handle, 2)
        await _settled(provider, 1)
        provider.gate.set()
        first = await _until(communicator, "user.message.complete")
        assert first["message_id"] == "m1"
        await _until(communicator, "agent.turn")
        await _until(communicator, "user.message.complete")
        assert len(provider.requests) == 2
        assert "Found one issue" in provider.requests[1][-1].content
    finally:
        provider.gate.set()
        await communicator.disconnect()


@pytest.mark.asyncio
async def test_the_report_turn_can_be_stopped_and_later_reports_then_wait(runtime):
    communicator, web, provider = await _connect(runtime)
    try:
        provider.gate.clear()
        finish = asyncio.Event()
        _agent(web, finish)
        finish.set()
        turn = await _until(communicator, "agent.turn")
        await asyncio.wait_for(provider.started.wait(), 2)
        await communicator.send_json_to(
            {"type": "user.message.stop", "message_id": turn["message_id"]}
        )
        done = await _until(communicator, "user.message.complete")
        assert done["stopped"] is True

        provider.gate.set()
        later = _agent(web, finish)
        await asyncio.wait_for(later.task_handle, 2)
        await _settled(provider, 1)
        assert not later.report_delivered
        await _send(communicator, "m2")
        await _until(communicator, "user.message.complete")
        assert later.report_delivered
    finally:
        provider.gate.set()
        await communicator.disconnect()


@pytest.mark.asyncio
async def test_agents_the_operator_stopped_wait_for_the_next_message(runtime):
    communicator, web, provider = await _connect(runtime)
    try:
        agent = _agent(web, asyncio.Event())
        await asyncio.sleep(0)
        await web.agent_supervisor.stop_all(timeout=0.1)
        await _settled(provider, 0)
        assert agent in web.agent_supervisor.undelivered()
    finally:
        await communicator.disconnect()


@pytest.mark.asyncio
async def test_another_agents_turn_leaves_a_stopped_agents_report_waiting(runtime):
    communicator, web, provider = await _connect(runtime)
    try:
        stopped = _agent(web, asyncio.Event())
        finish = asyncio.Event()
        other = _agent(web, finish)
        await asyncio.sleep(0)
        await web.agent_supervisor.cancel(stopped.id)
        assert stopped.is_finished
        finish.set()
        turn = await _until(communicator, "agent.turn")
        assert turn["agents"] == [other.display_name()]
        await _until(communicator, "user.message.complete")
        assert other.report_delivered
        assert not stopped.report_delivered
        assert f"id: {stopped.id}" not in str(provider.requests)
        await _settled(provider, 1)

        await _send(communicator)
        await _until(communicator, "user.message.complete")
        assert stopped.report_delivered
        assert f"id: {stopped.id}" in str(provider.requests[1])
        assert web.agent_supervisor.drain_finished_reports() == []
    finally:
        await communicator.disconnect()


@pytest.mark.asyncio
async def test_no_turn_starts_without_a_provider_or_after_disconnect(runtime):
    communicator, web, provider = await _connect(runtime)
    finish = asyncio.Event()
    try:
        web.provider_manager.clear_provider()
        agent = _agent(web, finish)
        finish.set()
        await asyncio.wait_for(agent.task_handle, 2)
        assert web.claim_agent_reports() == []
        assert not agent.report_delivered
    finally:
        await communicator.disconnect()
    web.provider_manager.set_provider(provider)
    assert web.claim_agent_reports() == []
    assert not provider.requests


@pytest.mark.asyncio
async def test_report_during_disconnect_does_not_start_a_turn(runtime, monkeypatch):
    communicator, web, provider = await _connect(runtime)
    cleaning, cleaned = asyncio.Event(), asyncio.Event()

    async def close() -> None:
        cleaning.set()
        await cleaned.wait()

    monkeypatch.setattr(web.lab_controls.catalogs, "close", close)
    monkeypatch.setattr(web.lab_controls.catalogs, "request", lambda content: None)
    await communicator.send_json_to({"type": "vulnhub.search"})
    finish = asyncio.Event()
    agent = _agent(web, finish)
    disconnect = asyncio.create_task(communicator.disconnect())
    try:
        await asyncio.wait_for(cleaning.wait(), 2)
        finish.set()
        await asyncio.wait_for(agent.task_handle, 2)
        await _settled(provider, 0)
        assert not agent.report_delivered
    finally:
        cleaned.set()
        await disconnect


@pytest.mark.asyncio
async def test_a_turn_that_fails_before_delivery_is_not_retried(runtime, monkeypatch):
    communicator, web, provider = await _connect(runtime)

    async def broken(_session):
        raise RuntimeError("tool reload failed")

    monkeypatch.setattr("kerkov.web.runtime.session.apply_tool_changes", broken)
    try:
        finish = asyncio.Event()
        _agent(web, finish)
        finish.set()
        await _until(communicator, "agent.turn")
        assert "could not continue" in (await _until(communicator, "error"))["detail"]
        await _until(communicator, "user.message.complete")
        await _settled(provider, 0)
        assert web.claim_agent_reports() == []
        assert web.agent_supervisor.has_undelivered_reports()
    finally:
        await communicator.disconnect()
