"""Local control and export requests stay bound to their saved engagement."""

import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from kerkov.core.compliance.review import ReviewEvidence, export_report
from kerkov.core.compliance.workflows import WorkflowStore
from kerkov.core.docker_command import CommandResult, SubprocessCommandRunner
from kerkov.web.console.consumers import ConsoleConsumer
from kerkov.web.runtime.compliance import DockerRecheck, read_compliance_details
from kerkov.web.runtime.events import WebEventBus
from tests.core.compliance.openscap_test import DATASTREAM_FIXTURE
from tests.core.compliance.review_test import _create_mock_record


def _create_mock_session(workspace):
    record = _create_mock_record(workspace)
    WorkflowStore(workspace).save(record)
    session = SimpleNamespace(
        workspace_path=workspace,
        inventory=SimpleNamespace(context_id="context"),
        bus=WebEventBus(),
        docker_recheck=None,
        _closed=False,
    )
    request = {
        "type": "compliance.control",
        "context_id": "context",
        "request_id": "review-1",
        "run_id": record["id"],
        "profile": "fixture",
        "control_id": "fail",
    }
    return session, request


@pytest.mark.asyncio
async def test_control_and_export_requests_route_without_a_model_turn(tmp_path):
    session, request = _create_mock_session(tmp_path)
    consumer = ConsoleConsumer()
    consumer.session = session
    consumer.bus = session.bus
    consumer._compliance_review_task = None
    consumer._pending_compliance_reviews = {}
    consumer._review_evidence = ReviewEvidence()
    await consumer.receive_json(request)
    await consumer._compliance_review_task
    event = session.bus.drain_nowait()[0]
    assert event["type"] == "compliance.control"
    assert event["payload"]["request_id"] == "review-1"
    assert (
        event["payload"]["control"]["before"]["tests"][0]["message"]
        == "raw-secret-failure"
    )
    await consumer.receive_json(
        {**request, "type": "compliance.export", "format": "json"}
    )
    await consumer._compliance_review_task
    events = session.bus.drain_nowait()
    assert [event["type"] for event in events] == ["compliance.export"]
    assert events[0]["payload"]["mime"] == "application/json"
    assert '"control_count": 6' in events[0]["payload"]["body"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text,repeats",
    [('"\\\n', 450_000), ("\U0001f680", 100_000), ("a", 16 * 1024 * 1024)],
    ids=["json", "unicode", "size-limit"],
)
async def test_large_exports_fit_the_websocket_after_json_escaping(
    tmp_path, text, repeats
):
    session, request = _create_mock_session(tmp_path)
    body = text * repeats
    report = {"filename": "report.html", "mime": "text/html", "body": body}
    with patch("kerkov.web.runtime.compliance.export_report", return_value=report):
        await read_compliance_details(
            session,
            {**request, "type": "compliance.export", "format": "html", "chunked": True},
        )
    events = session.bus.drain_nowait()
    assert all(len(json.dumps(event).encode()) < 1024 * 1024 for event in events)
    for event in events:
        for key in ("context_id", "run_id", "request_id"):
            assert event["payload"][key] == request[key]
    *chunks, final = events
    assert final["type"] == "compliance.export"
    assert final["payload"]["chunk_count"] == len(chunks) > 1
    assert final["payload"]["mime"] == "text/html"
    assert "body" not in final["payload"]
    for index, chunk in enumerate(chunks):
        assert chunk["type"] == "compliance.export.chunk"
        assert chunk["payload"]["index"] == index
    assert "".join(chunk["payload"]["body"] for chunk in chunks) == body


@pytest.mark.asyncio
async def test_old_console_gets_refresh_hint_instead_of_an_empty_download(tmp_path):
    session, request = _create_mock_session(tmp_path)
    report = {"filename": "report.html", "mime": "text/html", "body": "x" * 100_000}
    with patch("kerkov.web.runtime.compliance.export_report", return_value=report):
        await read_compliance_details(
            session, {**request, "type": "compliance.export", "format": "html"}
        )
    (event,) = session.bus.drain_nowait()
    assert event["type"] == "compliance.export"
    assert "Refresh the console" in event["payload"]["detail"]
    assert "body" not in event["payload"]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["linux", "win32"])
async def test_datastream_inspection_routes_through_local_review(tmp_path, platform):
    session, request = _create_mock_session(tmp_path)
    session.config = SimpleNamespace(execution_enabled=False)
    datastream = tmp_path / "content.xml"
    datastream.write_bytes(DATASTREAM_FIXTURE.read_bytes())
    consumer = ConsoleConsumer()
    consumer.session = session
    consumer.bus = session.bus
    consumer._compliance_review_task = None
    consumer._pending_compliance_reviews = {}
    consumer._review_evidence = ReviewEvidence()
    with (
        patch("kerkov.web.runtime.compliance.ansible_binary", return_value=None),
        patch("kerkov.web.runtime.compliance.sys", SimpleNamespace(platform=platform)),
    ):
        await consumer.receive_json(
            {
                "type": "compliance.datastream.inspect",
                "context_id": request["context_id"],
                "request_id": "inspect-1",
                "path": "content.xml",
            }
        )
        await consumer._compliance_review_task
    event = session.bus.drain_nowait()[0]
    assert event["type"] == "compliance.datastream.inspect"
    assert event["payload"]["request_id"] == "inspect-1"
    assert (
        event["payload"]["sha256"]
        == hashlib.sha256(datastream.read_bytes()).hexdigest()
    )
    assert event["payload"]["profiles"][0] == {
        "id": "xccdf_example_profile_server",
        "title": "Server baseline",
    }
    assert event["payload"]["ansible_available"] is False
    assert event["payload"]["ansible_supported"] is (platform != "win32")


@pytest.mark.asyncio
async def test_datastream_inspection_rejects_relative_workspace_escape(tmp_path):
    session, request = _create_mock_session(tmp_path)
    await read_compliance_details(
        session,
        {**request, "type": "compliance.datastream.inspect", "path": "../content.xml"},
    )
    payload = session.bus.drain_nowait()[0]["payload"]
    assert (
        "relative paths must stay inside the engagement workspace" in payload["detail"]
    )
    assert "sha256" not in payload and "profiles" not in payload


@pytest.mark.asyncio
async def test_ansible_can_be_rechecked_without_reading_a_datastream(tmp_path):
    session, request = _create_mock_session(tmp_path)
    consumer = ConsoleConsumer()
    consumer.session = session
    consumer.bus = session.bus
    consumer._compliance_review_task = None
    consumer._pending_compliance_reviews = {}
    consumer._review_evidence = ReviewEvidence()
    with (
        patch(
            "kerkov.web.runtime.compliance.ansible_binary",
            return_value="/bin/ansible-playbook",
        ),
        patch("kerkov.web.runtime.compliance.local_file") as read_file,
    ):
        await consumer.receive_json({**request, "type": "compliance.ansible.check"})
        await consumer._compliance_review_task
    read_file.assert_not_called()
    event = session.bus.drain_nowait()[0]
    assert event["type"] == "compliance.ansible.check"
    assert event["payload"]["request_id"] == request["request_id"]
    assert event["payload"]["ansible_available"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "detail"),
    [
        (CommandResult(0, stdout="private-version"), None),
        (CommandResult(1, stderr="private-diagnostic"), "still unavailable"),
        (CommandResult(None, timed_out=True), "10 seconds"),
        (CommandResult(None, error="private-diagnostic"), "CLI"),
    ],
)
async def test_docker_recheck_runs_only_the_bounded_controller_check(
    tmp_path, result, detail
):
    session, request = _create_mock_session(tmp_path)
    session.config = SimpleNamespace(execution_enabled=True)
    consumer = ConsoleConsumer()
    consumer.session = session
    consumer.bus = session.bus
    consumer._compliance_review_task = None
    consumer._pending_compliance_reviews = {}
    consumer._review_evidence = ReviewEvidence()
    before = WorkflowStore(tmp_path).list()
    with (
        patch("kerkov.core.workflows.compliance.sys.platform", "linux"),
        patch.object(SubprocessCommandRunner, "run", return_value=result) as run,
    ):
        await consumer.receive_json(
            {**request, "type": "compliance.docker.check", "command": "ignored"}
        )
        await consumer._compliance_review_task
    run.assert_awaited_once_with(
        ["docker", "info", "--format", "{{.ServerVersion}}"], timeout_seconds=10
    )
    (event,) = session.bus.drain_nowait()
    assert event["type"] == "compliance.docker.check"
    payload = event["payload"]
    assert "private-" not in str(payload)
    assert all(
        payload[key] == request[key] for key in ("request_id", "context_id", "run_id")
    )
    if detail:
        assert detail in payload["detail"] and not payload.get("docker_available")
    else:
        assert payload["docker_available"] is True
    assert WorkflowStore(tmp_path).list() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["queued", "in_flight"])
async def test_an_older_docker_reply_cannot_replace_a_later_chat_update(tmp_path, when):
    session, request = _create_mock_session(tmp_path)
    session.config = SimpleNamespace(execution_enabled=True)
    request["type"] = "compliance.docker.check"
    latest = DockerRecheck("newer")
    session.docker_recheck = (
        latest if when == "queued" else DockerRecheck(request["request_id"])
    )

    async def respond():
        session.docker_recheck = latest
        return CommandResult(0)

    with (
        patch("kerkov.core.workflows.compliance.sys.platform", "linux"),
        patch.object(SubprocessCommandRunner, "docker_info", side_effect=respond),
    ):
        await read_compliance_details(session, request)
    assert session.docker_recheck is latest and latest.prompt() is None
    assert session.bus.drain_nowait()[0]["payload"]["docker_available"]


@pytest.mark.asyncio
async def test_docker_recheck_rejects_disabled_execution_and_stale_context(tmp_path):
    session, request = _create_mock_session(tmp_path)
    session.config = SimpleNamespace(execution_enabled=False)
    session.docker_recheck = DockerRecheck(request["request_id"])
    request["type"] = "compliance.docker.check"
    with patch.object(SubprocessCommandRunner, "run") as run:
        await read_compliance_details(session, request)
        (event,) = session.bus.drain_nowait()
        assert "EXECUTION_ENABLED" in event["payload"]["detail"]
        assert session.docker_recheck.prompt() is None
        session.config.execution_enabled = True
        await read_compliance_details(session, {**request, "context_id": "stale"})
        session._closed = True
        await read_compliance_details(session, request)
        run.assert_not_called()
        assert session.bus.drain_nowait() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["context", "workspace", "closed"])
async def test_review_discards_response_when_engagement_retires(tmp_path, change):
    session, request = _create_mock_session(tmp_path)

    def export(workspace, record, format, *, evidence):
        result = export_report(workspace, record, format, evidence=evidence)
        if change == "context":
            session.inventory.context_id = "replacement"
        elif change == "workspace":
            session.workspace_path = tmp_path / "replacement"
        else:
            session._closed = True
        return result

    with patch("kerkov.web.runtime.compliance.export_report", side_effect=export):
        await read_compliance_details(
            session, {**request, "type": "compliance.export", "format": "html"}
        )
    assert session.bus.drain_nowait() == []


@pytest.mark.asyncio
async def test_stale_context_is_rejected_before_reading_evidence(tmp_path):
    session, request = _create_mock_session(tmp_path)
    with patch("kerkov.web.runtime.compliance.WorkflowStore.load") as load:
        await read_compliance_details(session, {**request, "context_id": "old-context"})
    load.assert_not_called()
    assert session.bus.drain_nowait() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "updates",
    [
        {"run_id": "../outside"},
        {"profile": {"bad": "value"}},
        {"type": "compliance.export", "format": "pdf"},
    ],
)
async def test_malformed_review_requests_return_correlated_errors(tmp_path, updates):
    session, request = _create_mock_session(tmp_path)
    await read_compliance_details(session, {**request, **updates})
    payload = session.bus.drain_nowait()[0]["payload"]
    assert payload["request_id"] == request["request_id"]
    assert "Could not load" in payload["detail"]
    assert "body" not in payload


@pytest.mark.asyncio
async def test_interrupted_record_exports_unknown_final_outcome_without_rewriting(
    tmp_path,
):
    session, request = _create_mock_session(tmp_path)
    store = WorkflowStore(tmp_path)
    record = store.load(request["run_id"])
    record.update(status="running", detail="Assessing")
    store.save(record)
    await read_compliance_details(
        session, {**request, "type": "compliance.export", "format": "json"}
    )
    payload = session.bus.drain_nowait()[0]["payload"]
    assert '"status": "incomplete"' in payload["body"]
    assert "No final workflow outcome was recorded" in payload["body"]
    assert store.load(request["run_id"])["status"] == "running"


@pytest.mark.asyncio
async def test_review_requests_keep_latest_of_each_type_and_leave_stop_responsive(
    tmp_path,
):
    session, request = _create_mock_session(tmp_path)
    consumer = ConsoleConsumer()
    consumer.session = session
    consumer.bus = session.bus
    consumer._compliance_review_task = None
    consumer._pending_compliance_reviews = {}
    consumer._review_evidence = ReviewEvidence()
    entered = asyncio.Event()
    release = asyncio.Event()

    reviewed = []

    async def review(session, request, evidence):
        reviewed.append(request["request_id"])
        entered.set()
        await release.wait()

    with (
        patch(
            "kerkov.web.console.consumers.read_compliance_details", side_effect=review
        ),
        patch.object(consumer, "_stop_message") as stop,
    ):
        await consumer.receive_json(request)
        task = consumer._compliance_review_task
        try:
            await asyncio.wait_for(entered.wait(), timeout=1)
            await consumer.receive_json({**request, "request_id": "superseded"})
            await consumer.receive_json(
                {**request, "type": "compliance.controls", "request_id": "page"}
            )
            await consumer.receive_json({**request, "request_id": "latest"})
            await consumer.receive_json(
                {"type": "user.message.stop", "message_id": "turn"}
            )
            stop.assert_called_once()
        finally:
            release.set()
            await task
    assert reviewed == [request["request_id"], "latest", "page"]


@pytest.mark.asyncio
async def test_control_page_routes_through_read_only_review(tmp_path):
    session, request = _create_mock_session(tmp_path)
    consumer = ConsoleConsumer()
    consumer.session = session
    consumer.bus = session.bus
    consumer._compliance_review_task = None
    consumer._pending_compliance_reviews = {}
    consumer._review_evidence = ReviewEvidence()
    await consumer.receive_json(
        {
            **request,
            "type": "compliance.controls",
            "query": {"search": "skip", "page_size": 25},
        }
    )
    await consumer._compliance_review_task
    event = session.bus.drain_nowait()[0]
    assert event["type"] == "compliance.controls"
    assert event["payload"]["request_id"] == request["request_id"]
    assert event["payload"]["total"] == 6
    assert event["payload"]["matched"] == 1
    assert event["payload"]["controls"][0]["control_id"] == "skip"


@pytest.mark.asyncio
async def test_control_page_waits_for_the_displayed_reports(tmp_path):
    session, request = _create_mock_session(tmp_path)
    store = WorkflowStore(tmp_path)
    record = store.load(request["run_id"])
    digest = record["before"]["report_sha256"]
    request.update(type="compliance.controls", report_hashes=[digest, None])
    await read_compliance_details(session, request)
    assert session.bus.drain_nowait()[0]["payload"]["total"] == 6

    request["report_hashes"] = [digest, digest]
    await read_compliance_details(session, request)
    pending = session.bus.drain_nowait()[0]["payload"]
    assert pending["retry_after_ms"] > 0
    assert "controls" not in pending

    record["after"] = record["before"]
    store.save(record)
    await read_compliance_details(session, request)
    page = session.bus.drain_nowait()[0]["payload"]
    assert "retry_after_ms" not in page
    assert len(page["controls"]) == 6
    assert all(row["before"] == row["after"] for row in page["controls"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        {"page": 0},
        {"page": True},
        {"page_size": 10000},
        {"search": "x" * 257},
        {"sort": "unexpected"},
        {"impact": "critical"},
    ],
)
async def test_control_page_rejects_invalid_queries(tmp_path, query):
    session, request = _create_mock_session(tmp_path)
    await read_compliance_details(
        session, {**request, "type": "compliance.controls", "query": query}
    )
    payload = session.bus.drain_nowait()[0]["payload"]
    assert payload["request_id"] == request["request_id"]
    assert "detail" in payload
    assert "controls" not in payload
