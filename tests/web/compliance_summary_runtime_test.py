"""Blue-mode summaries use only verified counts from a saved report."""

import asyncio
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from kerkov.core.compliance.workflows import WorkflowStore
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.session.modes import ModeType
from kerkov.models.basic_models import LLMResponse, TokenUsage
from kerkov.web.console.consumers import ConsoleConsumer
from kerkov.web.runtime.compliance_summary import ComplianceSummaries
from tests.web.compliance_review_runtime_test import _create_mock_session

pytestmark = pytest.mark.asyncio
PROGRESS = '{"progress":"Reviewing totals."}\n'
SUMMARY = '{"summary":"One control passed."}'


def _create_mock_summary(
    workspace: Path,
) -> tuple[SimpleNamespace, dict[str, str], ComplianceSummaries, AsyncMock]:
    session, review = _create_mock_session(workspace)
    request = {
        "type": "compliance.summary",
        "context_id": review["context_id"],
        "request_id": "summary-1",
        "run_id": review["run_id"],
    }
    session.mode_manager = Mock(current_mode=SimpleNamespace(mode_type=ModeType.BLUE))
    session.engagement_store = Mock(workflow=None)
    session.config = SimpleNamespace(stream_output=True)
    session.token_tracker = Mock()
    session.output = Mock()
    session.provider = Mock()
    provider = session.provider.fork.return_value
    provider.model = "report-model"
    provider.get_model_info.return_value = {"provider": "mock", "model": provider.model}
    provider.complete = AsyncMock(
        return_value=LLMResponse(
            content=PROGRESS + SUMMARY,
            model=provider.model,
            usage=TokenUsage(prompt_tokens=12, completion_tokens=8, total_tokens=20),
        )
    )
    return session, request, ComplianceSummaries(session), provider.complete


def _events(session: SimpleNamespace) -> list[dict]:
    events = session.bus.drain_nowait()
    assert all(event["type"] == "compliance.summary" for event in events)
    return [event["payload"] for event in events]


async def test_transport_cancels_before_start_and_does_not_take_the_chat_slot(
    tmp_path: Path,
) -> None:
    session, request, _, complete = _create_mock_summary(tmp_path)
    session.providers = SimpleNamespace(switching=False)
    consumer = ConsoleConsumer()
    consumer.session = session
    consumer.bus = session.bus
    consumer._message_task = None
    consumer._engagement_mutation_task = None
    consumer._provider_mutation_task = None
    await consumer.receive_json(request)
    summaries = consumer._compliance_summaries
    assert summaries is not None and summaries.task is not None
    await consumer.receive_json({**request, "type": "compliance.summary.cancel"})
    await summaries.close()
    assert [p["phase"] for p in _events(session)] == ["cancelled"]
    complete.assert_not_awaited()
    await consumer.receive_json({**request, "request_id": "retry"})
    await summaries.task
    assert _events(session)[-1]["phase"] == "complete"
    assert consumer._message_task is None


@pytest.mark.parametrize("status", ["running", "interrupted", "incomplete", "failed"])
async def test_only_completed_assessments_send_counts(
    tmp_path: Path, status: str
) -> None:
    session, request, summaries, complete = _create_mock_summary(tmp_path)
    store = WorkflowStore(tmp_path)
    record = store.load(request["run_id"])
    record["status"] = status
    store.save(record)
    summaries.handle(request)
    await summaries.task
    assert [p["phase"] for p in _events(session)] == ["error"]
    complete.assert_not_awaited()


async def test_public_progress_streams_once_before_the_final_summary(
    tmp_path: Path,
) -> None:
    session, request, summaries, complete = _create_mock_summary(tmp_path)
    streamed = []

    async def stream(
        *, on_delta: Callable[[str], None], **kwargs: object
    ) -> LLMResponse:
        private = '{"progress":"private detail","reasoning":"private detail"}\n'
        complete.return_value.content = private + PROGRESS * 2 + SUMMARY
        on_delta(private + PROGRESS[:10])
        on_delta(PROGRESS[10:])
        on_delta(PROGRESS + SUMMARY)
        streamed.extend(_events(session))
        return complete.return_value

    complete.side_effect = stream
    summaries.handle(request)
    await summaries.task
    assert [p["phase"] for p in streamed] == ["task", "task", "progress"]
    assert streamed[-1]["text"] == "Reviewing totals."
    final = _events(session)
    assert [p["phase"] for p in final] == ["complete"]
    assert final[0]["text"] == "One control passed."
    assert "private detail" not in str(streamed + final)
    for payload in streamed + final:
        for key in ("context_id", "request_id", "run_id"):
            assert payload[key] == request[key]
    session.token_tracker.record_call.assert_called_once_with(
        complete.return_value.usage
    )
    session.engagement_store.record_model_call.assert_called_once()


async def test_shared_reasoning_budget_leaves_room_for_a_report(tmp_path: Path) -> None:
    session, request, summaries, complete = _create_mock_summary(tmp_path)

    async def limited(*, max_tokens: int, **kwargs: object) -> LLMResponse:
        return complete.return_value.model_copy(
            update={"output_limit_reached": max_tokens <= 1024}
        )

    complete.side_effect = limited
    summaries.handle(request)
    await summaries.task
    assert _events(session)[-1]["phase"] == "complete"


async def test_cancelled_usage_stays_with_the_original_assessment(
    tmp_path: Path,
) -> None:
    session, request, summaries, complete = _create_mock_summary(tmp_path)
    store = session.engagement_store = EngagementStore(tmp_path / "history")
    original = store.start_engagement("blue", "model", "normal", "normal")
    started = asyncio.Event()

    async def pending(**kwargs: object) -> None:
        started.set()
        await asyncio.Future()

    complete.side_effect = pending
    summaries.handle(request)
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        summaries.cancel()
        session.inventory.context_id = "new"
        store.detach()
        current = store.start_engagement("blue", "model", "normal", "normal")
        await asyncio.gather(summaries.task, return_exceptions=True)
    finally:
        await summaries.close()
    files = store.store_dir / "usage"
    events = (files / f"{original}.jsonl").read_text(encoding="utf-8").splitlines()
    event = json.loads(events[-1])
    assert event["purpose"] == "compliance_summary"
    assert event["status"] == "cancelled" and event["usage"] is None
    assert "compliance_summary" not in (files / f"{current}.jsonl").read_text(
        encoding="utf-8"
    )
    session.token_tracker.record_call.assert_not_called()


async def test_non_streaming_model_gets_only_counts(tmp_path: Path) -> None:
    session, request, summaries, complete = _create_mock_summary(tmp_path)
    session.config.stream_output = False
    summaries.handle(request)
    await summaries.task
    call = complete.await_args.kwargs
    assert call.get("on_delta") is None
    system, data = call["messages"]
    assert system.role == "system" and data.role == "user"
    for private in (
        "raw-secret",
        "Failing control",
        "fixture",
        "192.0.2.1",
        request["run_id"],
    ):
        assert private not in system.content
    outcomes = ("passed", "failed", "error", "skipped", "waived", "no_tests")
    assert json.loads(data.content) == {"before": dict.fromkeys(outcomes, 1)}
    events = _events(session)
    assert [(p["phase"], p["text"]) for p in events[-2:]] == [
        ("progress", "Reviewing totals."),
        ("complete", "One control passed."),
    ]


@pytest.mark.parametrize("case", ["malformed", "provider_error", "truncated"])
async def test_invalid_or_incomplete_output_never_becomes_a_summary(
    tmp_path: Path, case: str
) -> None:
    session, request, summaries, complete = _create_mock_summary(tmp_path)
    if case == "provider_error":
        complete.side_effect = RuntimeError("private detail")
    elif case == "malformed":
        complete.return_value.content = '{"reasoning":"private detail"}'
    else:
        complete.return_value.output_limit_reached = True
    summaries.handle(request)
    await summaries.task
    events = _events(session)
    assert events[-1]["phase"] == "error"
    assert "private detail" not in str(events)
    assert all(p["phase"] != "complete" for p in events)


@pytest.mark.parametrize(
    "case", ["purple", "red", "workflow", "stale", "busy", "damaged", "no_provider"]
)
async def test_unavailable_summary_never_calls_provider(
    tmp_path: Path, case: str
) -> None:
    session, request, summaries, complete = _create_mock_summary(tmp_path)
    if case in ("purple", "red"):
        session.mode_manager.current_mode.mode_type = ModeType(case)
    elif case == "workflow":
        session.engagement_store.workflow = "active"
    elif case == "stale":
        session.inventory.context_id = "other"
    elif case == "damaged":
        source = tmp_path / "artifacts/compliance/scan-fixture/source.json"
        source.write_bytes(source.read_bytes() + b"\n")
    elif case == "no_provider":
        session.provider = None
    summaries.handle(request, busy=case == "busy")
    if summaries.task:
        await summaries.task
    complete.assert_not_awaited()
    events = _events(session)
    if case == "stale":
        assert events == []
    else:
        assert events[-1]["phase"] == "error"


async def test_cancel_matches_active_request_and_suppresses_late_progress(
    tmp_path: Path,
) -> None:
    session, request, summaries, complete = _create_mock_summary(tmp_path)
    started = asyncio.Event()

    async def pending(**kwargs: object) -> None:
        started.set()
        await asyncio.Future()

    complete.side_effect = pending
    summaries.handle(request)
    task = summaries.task
    cancel = {**request, "type": "compliance.summary.cancel"}
    try:
        await asyncio.wait_for(started.wait(), timeout=2)
        assert [p["phase"] for p in _events(session)] == ["task", "task"]
        retry = {**request, "request_id": "different"}
        summaries.handle(request)
        summaries.handle(retry)
        assert [(p["request_id"], p["phase"]) for p in _events(session)] == [
            ("different", "error")
        ]
        summaries.handle({**cancel, "request_id": "different"})
        assert not task.cancelling()
        late_delta = complete.await_args.kwargs["on_delta"]
        summaries.handle(cancel)
        await asyncio.wait({task}, timeout=2)
        assert task.cancelled()
        assert [p["phase"] for p in _events(session)] == ["cancelled"]
        complete.side_effect = None
        summaries.handle(retry)
        late_delta(PROGRESS)
        await summaries.task
        events = _events(session)
        assert events[-1]["phase"] == "complete"
        assert all(p["request_id"] == "different" for p in events)
    finally:
        await summaries.close()
