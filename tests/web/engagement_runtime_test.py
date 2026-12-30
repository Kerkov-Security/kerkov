"""Saved engagements restore state without corrupting the current session."""

import asyncio
import json
import threading
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from kerkov.context import history_fit
from kerkov.context.context_compactor import ContextCompactor
from kerkov.context.token_tracker import TokenTracker
from kerkov.core.conversation_engine import format_tool_result
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.knowledge_base.models import LedgerSection
from kerkov.core.session.continuation import CONTINUATION_PROMPTS, Continuation
from kerkov.models.basic_models import LLMResponse, Message, TokenUsage, ToolCall
from kerkov.tools.base_tool import ToolResult
from kerkov.tools.http_tool import _CookieSession
from kerkov.web.runtime import engagements as engagement_runtime
from kerkov.web.runtime.events import WebEventBus
from kerkov.web.runtime.session import WebKerkovSession
from tests.web.web_runtime_test import _config, _FakeProvider


@pytest.fixture
def session(tmp_path):
    instance = WebKerkovSession(
        WebEventBus(), config=_config(tmp_path), provider=_FakeProvider([])
    )
    yield instance
    instance.close()


def saved(session, *, kind="conversation", approval="normal", messages=None):
    store = EngagementStore(session.engagement_store.store_dir)
    ident = store.start_engagement(
        mode="Purple",
        model="old-model",
        verbosity="guided",
        approval_mode=approval,
        kind=kind,
    )
    for message in messages or [
        Message(role="system", content="saved context"),
        Message(role="user", content="Inspect localhost"),
        Message(role="assistant", content="Saved finding"),
    ]:
        store.append_message(message)
    return store, ident


def open_cookie_session(session):
    """Leave one login in the http tool; returns the names it still holds."""
    tool = next(t for t in session.tools if t.name == "http")
    tool._sessions["login"] = _CookieSession()
    return tool._sessions


async def request(session, operation, **fields):
    await session.handle_engagement_message(
        {
            "type": f"engagement.{operation}",
            "request_id": "test",
            "context_id": session.engagements.context_id,
            **fields,
        }
    )
    events = []
    while not session.bus._queue.empty():
        events.append(await session.bus.next_event())
    return next(
        e["payload"] for e in reversed(events) if e["type"].startswith("engagement.")
    )


@pytest.mark.asyncio
async def test_direct_answer_feedback_persists_across_resume(session):
    await session.initialize()
    session.provider.responses = [LLMResponse(content="Four", model="fake-model")]
    await session.handle_user_message("What is three plus two?")
    [answer] = [
        event["payload"]
        for event in session.bus.drain_nowait()
        if event["type"] == "assistant.message"
    ]
    tid = answer["turn_id"]
    assert tid == session.conversation_history[-1].turn_id
    path = session.engagement_store.store_dir
    eid = session.engagement_store.engagement_id
    transcript = path / f"{eid}.jsonl"
    original = transcript.read_bytes()
    assert b"metadata_update" in original
    result = await request(
        session, "training", action="correct", turn_id=tid, value="Five"
    )
    assert "review" in result["message"]
    await request(session, "new")
    restored = await request(session, "resume", engagement_id=eid)
    assert restored["messages"][-1]["turn_id"] == tid
    [row] = (await request(session, "training", action="review"))["previews"]
    assert row["corrected"] and not row["approved"] and row["answer"] == "Five"
    await request(session, "training", action="approve", value=row["code"])
    await request(session, "training", action="export")
    export = path / "training" / "exports" / f"{eid}.jsonl"
    assert json.loads(export.read_text())["messages"] == [
        {"role": "user", "content": "What is three plus two?"},
        {"role": "assistant", "content": "Five"},
    ]
    assert original == transcript.read_bytes()
    assert len(session.provider.requests) == 1


@pytest.mark.asyncio
async def test_unreadable_usage_restores_messages_without_ratings(session, monkeypatch):
    await session.initialize()
    session.provider.responses = [LLMResponse(content="Four", model="fake-model")]
    await session.handle_user_message("What is two plus two?")
    eid = session.engagement_store.engagement_id
    usage = session.engagement_store.store_dir / "usage" / f"{eid}.jsonl"
    assert usage.is_file()
    await request(session, "new")
    original_open = Path.open

    def open_without_usage(path, *args, **kwargs):
        if path == usage:
            raise PermissionError("Usage unavailable")
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_without_usage)
    restored = await request(session, "resume", engagement_id=eid)
    assert session.engagement_store.engagement_id == eid
    rows = restored["messages"]
    assert [row["content"] for row in rows[-2:]] == ["What is two plus two?", "Four"]
    assert all("turn_id" not in row for row in rows)


@pytest.mark.asyncio
async def test_output_limit_preserves_usage_and_excludes_partial_reply_on_resume(
    session,
):
    await session.initialize()
    text = "The first two months are January and"
    session.provider.responses = [
        LLMResponse(
            content=text,
            model="fake-model",
            output_limit_reached=True,
            usage=TokenUsage(prompt_tokens=10, completion_tokens=7, total_tokens=17),
        )
    ]
    await session.handle_user_message("Name the first two months of the year.")
    events = session.bus.drain_nowait()
    [answer] = [e["payload"] for e in events if e["type"] == "assistant.message"]
    assert answer["message"] == text
    assert not answer["final"] and answer["partial"]
    assert "turn_id" not in answer
    assert "[Incomplete response]" in answer["html"]
    assert answer["html"].count("output token limit") == 1
    assert not any(
        e["type"] == "log.warning" and "output token limit" in e["payload"]["message"]
        for e in events
    )
    partial = session.conversation_history[-1]
    assert partial.partial and partial.turn_id
    eid = session.engagement_store.engagement_id
    usage = session.engagement_store.store_dir / "usage" / f"{eid}.jsonl"
    records = [json.loads(line) for line in usage.read_text().splitlines()]
    [call] = [r for r in records if r["type"] == "model_call"]
    assert call["usage"]["total_tokens"] == 17
    assert records[-1]["type"] == "run_outcome"
    assert records[-1]["status"] == "stuck"
    await request(session, "new")
    restored = await request(session, "resume", engagement_id=eid)
    last = restored["messages"][-1]
    assert last["content"] == text and last["partial"]
    assert "turn_id" not in last
    result = await request(session, "training", action="good", turn_id=partial.turn_id)
    assert "completed direct reply" in result["detail"]
    assert not (await request(session, "training", action="review"))["previews"]


def _end_turn(text=""):
    call = ToolCall(
        tool_name="end_turn", parameters={"status": "done"}, call_id="call-end"
    )
    return LLMResponse(content=text, model="fake-model", tool_calls=[call])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "after_reply",
    [
        [_end_turn()],
        [_end_turn("Port 80 is open.")],
        [RuntimeError("503")],
    ],
    ids=["confirmed", "continued", "failed"],
)
async def test_every_rating_offered_after_a_completion_check_can_be_saved(
    session, after_reply
):
    await session.initialize()
    session.provider.responses = [
        LLMResponse(content="I'll look at it now.", model="fake-model"),
        *after_reply,
        LLMResponse(content="Four", model="fake-model"),
    ]
    await session.handle_user_message("Is the port open?")
    assert len(session.provider.requests) == 2
    # An unchecked reply in the same conversation keeps its control.
    await session.handle_user_message("What is two plus two?")
    live = [
        event["payload"]["turn_id"]
        for event in session.bus.drain_nowait()
        if event["type"] == "assistant.message" and "turn_id" in event["payload"]
    ]
    eid = session.engagement_store.engagement_id

    for turn_id in live:
        saved_rating = await request(
            session, "training", action="good", turn_id=turn_id
        )
        assert "Saved for local review" in saved_rating["message"]
    await request(session, "new")
    restored = await request(session, "resume", engagement_id=eid)
    offered = [row["turn_id"] for row in restored["messages"] if "turn_id" in row]
    assert offered == live and len(live) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("continuation", list(Continuation))
async def test_resume_counts_what_continuation_adds_to_a_request(
    session, monkeypatch, continuation
):
    await session.initialize()
    await session.handle_user_message("hello")
    session.continuation_manager.set(continuation)
    session.tools = []
    current_id = session.engagement_store.engagement_id
    current_history = session.conversation_history
    _, ident = saved(session)
    measured = []
    original = engagement_runtime.saved_history_fits

    async def record(engagement, **kwargs):
        measured.append((engagement.messages, kwargs))
        return False

    monkeypatch.setattr(engagement_runtime, "saved_history_fits", record)
    assert (
        "too large" in (await request(session, "resume", engagement_id=ident))["detail"]
    )
    monkeypatch.setattr(engagement_runtime, "saved_history_fits", original)
    [(messages, kwargs)] = measured
    fit = await history_fit.measure_history_fit(
        messages,
        [],
        None,
        TokenTracker(),
        session.config,
        100_000,
        1000,
        continuation=continuation,
        ledger_active=session.config.kb_enabled,
    )
    policy = CONTINUATION_PROMPTS[continuation]
    needed = fit.estimate(messages)
    without_policy = needed - len(policy.encode()) // 3
    for window, fits in ((without_policy, False), (needed, True)):
        monkeypatch.setattr(
            session.provider,
            "get_max_output_tokens",
            AsyncMock(return_value=1000),
        )
        monkeypatch.setattr(
            session.provider,
            "get_max_context_tokens",
            AsyncMock(return_value=1000 + window),
        )
        result = await request(session, "resume", engagement_id=ident)
        assert ("messages" in result) is fits
        if not fits:
            assert "too large" in result["detail"]
            assert session.engagement_store.engagement_id == current_id
            assert session.conversation_history is current_history


@pytest.mark.asyncio
async def test_stale_busy_or_malformed_requests_do_not_rate_a_different_answer(session):
    await session.initialize()
    session.provider.responses = [LLMResponse(content="A", model="fake-model")]
    await session.handle_user_message("Which letter comes first?")
    tid = session.conversation_history[-1].turn_id
    async with session._lock:
        result = await request(session, "training", action="good", turn_id=tid)
        assert "Wait" in result["detail"]
    for fields in [
        {"context_id": "stale", "action": "good", "turn_id": tid},
        {"action": "good"},
        {"action": []},
        {"action": "good", "turn_id": "f" * 32},
        {"action": "correct", "turn_id": tid, "value": {}},
        {"action": "correct", "turn_id": tid, "value": "token: do-not-display"},
        {"action": "export", "value": "../elsewhere"},
    ]:
        result = await request(session, "training", **fields)
        assert result["detail"] and "do-not-display" not in str(result)
    assert not (await request(session, "training", action="review"))["previews"]


@pytest.mark.asyncio
async def test_resume_keeps_provider_raw_history_workspace_and_ledger(session):
    await session.initialize()
    provider = session.provider
    store, ident = saved(
        session,
        messages=[
            Message(role="system", content="context"),
            Message(
                role="assistant",
                content="tool call",
                raw_blocks=[
                    {"type": "tool_use", "id": "call-1", "name": "http", "input": {}}
                ],
            ),
            Message(role="tool", content="result", call_id="call-1"),
            Message(role="assistant", content="interrupted", partial=True),
        ],
    )
    original = (store.store_dir / f"{ident}.jsonl").read_bytes()
    result = await request(session, "resume", engagement_id=ident)
    assert result["engagement_id"] == ident
    assert result["mode"] == "purple"
    assert session.provider is provider
    assert session.conversation_history[1].raw_blocks[0]["id"] == "call-1"
    assert session.conversation_history[2].call_id == "call-1"
    assert session.conversation_history[-1].partial
    assert session.workspace_path.name == ident
    assert session.inventory.engagement_id == ident
    assert session.findings_ledger is not None
    await session.findings_ledger.save_resource(
        LedgerSection.ASSETS, {"kind": "domain", "value": "example.com"}
    )
    await request(session, "new")
    assert session.engagement_store.engagement_id is None
    assert session.inventory.engagement_id is None
    assert not session.conversation_history
    await request(session, "resume", engagement_id=ident)
    rows = await session.findings_ledger.list(sections=(LedgerSection.ASSETS,))
    assert rows[0].entry["value"] == "example.com"
    assert (store.store_dir / f"{ident}.jsonl").read_bytes() == original


@pytest.mark.asyncio
async def test_resume_restores_session_usage_and_continues_counting(session):
    await session.initialize()
    session.provider.responses = [
        LLMResponse(
            content="reply",
            model="fake-model",
            usage=TokenUsage(
                prompt_tokens=prompt, completion_tokens=5, total_tokens=prompt + 5
            ),
        )
        for prompt in (100, 200, 300)
    ]
    await session.handle_user_message("first")
    await session.handle_user_message("second")
    ident = session.engagement_store.engagement_id
    await request(session, "new")
    assert session.token_tracker.cumulative_tokens == 0
    result = await request(session, "resume", engagement_id=ident)
    assert result["token_usage"] == {
        "context_tokens": 205,
        "session_tokens": 310,
        "complete": True,
    }
    await session.handle_user_message("continue")
    [usage] = [
        event["payload"]
        for event in session.bus.drain_nowait()
        if event["type"] == "token.usage"
    ]
    assert usage["context_tokens"] == 305
    assert usage["session_tokens"] == 615
    assert usage["complete"] is True


@pytest.mark.asyncio
async def test_switching_engagements_forgets_http_logins(session):
    await session.initialize()
    _, ident = saved(session)

    sessions = open_cookie_session(session)
    await request(session, "resume", engagement_id="missing")
    assert list(sessions) == ["login"]
    await request(session, "resume", engagement_id=ident)
    assert not sessions

    sessions = open_cookie_session(session)
    await session.handle_user_message("/clear")
    assert not sessions


@pytest.mark.asyncio
async def test_next_turn_appends_to_resumed_root_and_agents_use_loaded_store(session):
    await session.initialize()
    store, ident = saved(session)
    await request(session, "resume", engagement_id=ident)
    session.provider.responses = [LLMResponse(content="continued", model="fake-model")]
    await session.handle_user_message("continue here")
    loaded = store.load_engagement(ident)
    assert loaded.messages[-2].content == "continue here"
    assert loaded.messages[-1].content == "continued"
    assert session.agent_supervisor._engagement_store is session.engagement_store


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "invalid", ["../outside", "/absolute", "missing", "", "a/b", "x\\y"]
)
async def test_invalid_id_preserves_current_state(session, invalid):
    await session.initialize()
    session._apply_system_prompt_if_needed()
    original_id = session.engagement_store.engagement_id
    original_history = session.conversation_history
    result = await request(session, "resume", engagement_id=invalid)
    assert "detail" in result
    assert session.engagement_store.engagement_id == original_id
    assert session.conversation_history is original_history


@pytest.mark.asyncio
async def test_resume_restores_the_engagement_workflow(session):
    await session.initialize()
    store, ident = saved(session)
    store.update_workflow("ctf")
    result = await request(session, "resume", engagement_id=ident)
    assert result["workflow"] == "ctf"
    assert session.engagement_store.workflow == "ctf"
    await request(session, "new")
    assert session.engagement_store.workflow is None


@pytest.mark.asyncio
async def test_resume_restores_yolo_by_default(session):
    await session.initialize()
    _, ident = saved(session, approval="yolo")
    result = await request(session, "resume", engagement_id=ident)
    assert result["engagement_id"] == ident
    assert result["approval_mode"] == "yolo"
    assert session.approval_mode_manager.current.value == "yolo"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["agent", "corrupt", "mode", "workflow", "mismatch", "symlink"]
)
async def test_unrestorable_engagement_does_not_retire_current(session, case):
    await session.initialize()
    session._apply_system_prompt_if_needed()
    current = session.engagement_store.engagement_id
    store, ident = saved(
        session,
        kind="agent" if case == "agent" else "conversation",
    )
    path = store.store_dir / f"{ident}.jsonl"
    if case == "corrupt":
        path.write_text("{broken")
    elif case in {"mode", "workflow", "mismatch"}:
        lines = path.read_text().splitlines()
        meta = json.loads(lines[0])
        meta["id" if case == "mismatch" else case] = "unknown"
        lines[0] = json.dumps(meta)
        path.write_text("\n".join(lines))
    elif case == "symlink":
        original = path.with_suffix(".original")
        path.rename(original)
        path.symlink_to(original)
    result = await request(session, "resume", engagement_id=ident)
    assert "detail" in result
    assert session.engagement_store.engagement_id == current
    assert session.inventory.engagement_id == current


@pytest.mark.asyncio
async def test_list_searches_all_conversations_before_paging_and_skips_bad_files(
    session,
):
    for i in range(23):
        store, _ = saved(session)
        store.update_summary(f"Assessment {i}")
    saved(session, kind="agent")
    (session.engagement_store.store_dir / "bad.jsonl").write_text("{broken")
    page = await request(session, "list")
    assert len(page["engagements"]) == 20
    assert page["next_offset"] == 20
    page2 = await request(session, "list", offset=20)
    assert page2["previous_id"] == page["engagements"][-1]["id"]
    assert len(page2["engagements"]) == 3
    assert page2["next_offset"] is None
    result = await request(session, "list", query="ASSESSMENT 22")
    assert len(result["engagements"]) == 1
    assert result["engagements"][0]["summary"] == "Assessment 22"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stamp", "expected"),
    [
        ("2026-05-01T19:30:00-05:00", "2026-05-02T00:30:00+00:00"),
        ("2026-05-02T00:30:00", "2026-05-02T00:30:00+00:00"),
        ("2026-05-02T00:30:00Z", "2026-05-02T00:30:00+00:00"),
        ("bad date", ""),
    ],
)
async def test_list_sends_an_explicit_zone_or_an_unknown_date(
    session: WebKerkovSession, stamp: str, expected: str
) -> None:
    store = EngagementStore(session.engagement_store.store_dir)
    ident = store.start_engagement("Purple", "m", "standard", "normal")
    path = store.store_dir / f"{ident}.jsonl"
    header = json.loads(path.read_bytes())
    header["updated_at"] = stamp
    path.write_text(json.dumps(header) + "\n", encoding="utf-8")

    [listing] = (await request(session, "list"))["engagements"]
    assert listing["updated_at"] == expected


@pytest.mark.asyncio
async def test_list_reports_the_current_page_boundary_after_an_update(session):
    oldest, oldest_id = saved(session)
    for _ in range(21):
        saved(session)
    page = await request(session, "list")
    oldest.append_message(Message.user_turn("A later question"))
    more = await request(session, "list", offset=page["next_offset"])
    assert more["previous_id"] != page["engagements"][-1]["id"]
    refreshed = await request(session, "list")
    assert refreshed["engagements"][0]["id"] == oldest_id
    assert more["previous_id"] == refreshed["engagements"][-1]["id"]
    assert (
        len({row["id"] for row in refreshed["engagements"] + more["engagements"]}) == 22
    )


@pytest.mark.asyncio
async def test_list_uses_first_user_message_as_title_without_creating_engagement(
    session,
):
    saved(session)
    result = await request(session, "list", query="localhost")
    assert result["engagements"][0]["summary"] == "Inspect localhost"
    assert session.engagement_store.engagement_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [2, 4, 5])
async def test_history_only_offers_pages_with_visible_messages(
    session: WebKerkovSession, monkeypatch: pytest.MonkeyPatch, count: int
) -> None:
    monkeypatch.setattr(engagement_runtime, "HISTORY_PAGE_SIZE", 2)
    messages = [Message(role="system", content="saved context")]
    for index in range(count):
        messages.extend(
            [
                Message(role="assistant", content="hidden", context_only=True),
                Message(role="assistant", content=""),
                Message(role="assistant", content=" \t\n"),
                Message(role="user", content="  "),
                Message(role="user", content=str(index)),
            ]
        )
    _, ident = saved(session, messages=messages)
    page = await request(session, "resume", engagement_id=ident)
    for end in range(count, 0, -2):
        assert [row["content"] for row in page["messages"]] == [
            str(i) for i in range(max(0, end - 2), end)
        ]
        if end > 2:
            assert page["before"] is not None
            page = await request(session, "history", before=page["before"])
    assert page["before"] is None


@pytest.mark.asyncio
async def test_blank_history_filter_preserves_text_and_status_rows(session):
    messages = [
        Message(role="system", content="saved context"),
        Message(role="user", content=" question "),
        Message(role="assistant", content="\n\t"),
        Message(role="assistant", content="    indented\n"),
        Message(role="tool", content=" \n", call_id="example"),
        Message(role="assistant", content="  ", partial=True),
    ]
    store, ident = saved(session, messages=messages)
    transcript = store.store_dir / f"{ident}.jsonl"
    original = transcript.read_bytes()
    page = await request(session, "resume", engagement_id=ident)
    user, answer, activity, partial = page["messages"]
    assert user["content"] == " question "
    assert answer["content"] == "    indented\n"
    assert activity["status"] == "failed"
    assert partial["partial"]
    assert page["before"] is None
    assert [m.content for m in session.conversation_history[1:]] == [
        m.content for m in messages[1:]
    ]
    assert transcript.read_bytes() == original


@pytest.mark.asyncio
async def test_history_is_bounded_paginated_and_excludes_system_and_raw_blocks(session):
    _, ident = saved(
        session,
        messages=[
            Message(role="system", content="private system"),
            *[Message(role="user", content=str(i) + "x" * 9000) for i in range(75)],
        ],
    )
    result = await request(session, "resume", engagement_id=ident)
    seen = []
    while True:
        assert sum(len(m["content"]) for m in result["messages"]) <= 64000
        assert all(m["truncated"] and "raw_blocks" not in m for m in result["messages"])
        seen = [m["content"].split("x")[0] for m in result["messages"]] + seen
        if result["before"] is None:
            break
        result = await request(session, "history", before=result["before"])
    assert seen == list(map(str, range(75)))


@pytest.mark.asyncio
async def test_history_renders_assistant_markdown_within_the_page_budget(session):
    _, ident = saved(
        session,
        messages=[
            Message(role="system", content="context"),
            Message(role="user", content="**not rendered**"),
            Message(
                role="assistant",
                content="Checking",
                raw_blocks=[
                    {"type": "tool_use", "id": "call-1", "name": "http", "input": {}}
                ],
            ),
            Message(role="tool", content="<b>raw</b>", call_id="call-1"),
            *[Message(role="assistant", content="<x>" * 2000) for _ in range(20)],
            Message(role="assistant", content="## Finding\n\n<script>x</script>"),
        ],
    )
    result = await request(session, "resume", engagement_id=ident)
    newest = result["messages"][-1]
    assert newest["html"] == "<h2>Finding</h2>\n<p>&lt;script&gt;x&lt;/script&gt;</p>\n"
    assert result["before"] is not None
    assert sum(len(m["content"]) + len(m["html"]) for m in result["messages"]) <= (
        engagement_runtime.HISTORY_PAGE_CHARS
    )
    while result["before"] is not None:
        result = await request(session, "history", before=result["before"])
    user, narration, tool = result["messages"][:3]
    assert "html" not in user and "html" not in tool
    assert narration["html"] == "<p>Checking</p>\n"


@pytest.mark.asyncio
async def test_history_tool_rows_carry_name_and_status_without_html(session):
    def call(call_id, name):
        return {"type": "function_call", "call_id": call_id, "name": name}

    _, ident = saved(
        session,
        messages=[
            Message(role="system", content="context"),
            Message(role="user", content="Check host"),
            Message(
                role="assistant",
                content="",
                raw_blocks=[
                    {"type": "tool_use", "id": "ok", "name": "exec", "input": {}},
                    call("bad", "http"),
                    call("denied", "write"),
                ],
            ),
            Message(
                role="tool",
                content=format_tool_result(
                    "exec", ToolResult(success=True, output="<b>id</b>")
                ),
                call_id="ok",
            ),
            Message(
                role="tool",
                content=format_tool_result(
                    "http", ToolResult(success=False, output="", error="refused")
                ),
                call_id="bad",
            ),
            Message(
                role="tool", content="User denied the tool call.", call_id="denied"
            ),
            Message(role="tool", content="orphan", call_id="elsewhere"),
            Message(
                role="assistant", content="Retrying", raw_blocks=[call("x", "ansible")]
            ),
        ],
    )
    result = await request(session, "resume", engagement_id=ident)
    rows = [
        (m["role"], m.get("tool_name"), m.get("status")) for m in result["messages"]
    ]
    assert rows == [
        ("user", None, None),
        ("tool", "exec", "succeeded"),
        ("tool", "http", "failed"),
        ("tool", "write", "denied"),
        ("tool", None, "failed"),
        ("assistant", None, None),
        ("tool", "ansible", "unknown"),
    ]
    tools = [m for m in result["messages"] if m["role"] == "tool"]
    assert all("html" not in m for m in tools)
    assert tools[0]["content"].endswith("Output:\n<b>id</b>")
    assert "Execution outcome is unknown" in tools[-1]["content"]


@pytest.mark.asyncio
async def test_resume_shows_a_result_whose_saved_metadata_is_unreadable(session):
    content = format_tool_result(
        "read", ToolResult(success=True, output="contents", metadata={"offset": 1})
    )
    _, ident = saved(
        session,
        messages=[
            Message(role="system", content="context"),
            Message(role="user", content="Read it"),
            Message(
                role="tool",
                content=content.replace("{'offset': 1}", "{[]: 1}"),
                call_id="c1",
            ),
        ],
    )
    result = await request(session, "resume", engagement_id=ident)
    assert result["engagement_id"] == ident
    tool = result["messages"][-1]
    assert (tool["tool_name"], tool["status"]) == ("read", "succeeded")
    assert "{[]: 1}" in tool["content"]
    assert tool["content"].endswith("Output:\ncontents")


@pytest.mark.asyncio
async def test_saved_calls_show_their_command_and_large_ones_still_page(session):
    count = 20
    messages = [Message(role="system", content="context")]
    for index in range(count):
        call = {
            "type": "function_call",
            "call_id": f"c{index}",
            "name": "exec",
            "arguments": json.dumps({"command": f"step-{index} " + "x" * 90_000}),
        }
        result = ToolResult(success=True, output="y" * 90_000)
        messages += [
            Message(role="assistant", content="", raw_blocks=[call]),
            Message(
                role="tool",
                content=format_tool_result("exec", result),
                call_id=f"c{index}",
            ),
        ]
    _, ident = saved(session, messages=messages)
    page = await request(session, "resume", engagement_id=ident)
    seen = []
    while True:
        rows = page["messages"]
        assert rows
        assert sum(len(row["content"]) + len(row["params"]) for row in rows) <= (
            engagement_runtime.HISTORY_PAGE_CHARS
        )
        assert all(row["params_truncated"] and row["truncated"] for row in rows)
        seen = [row["display"]["label"].split()[0] for row in rows] + seen
        if page["before"] is None:
            break
        page = await request(session, "history", before=page["before"])
    assert seen == [f"step-{index}" for index in range(count)]


@pytest.mark.asyncio
async def test_history_falls_back_to_text_when_rendered_row_outgrows_a_page(session):
    expanding = "[x](a)" * 1200
    _, ident = saved(
        session,
        messages=[
            Message(role="system", content="context"),
            Message(role="user", content="earlier"),
            Message(role="assistant", content="**ok**"),
            Message(role="assistant", content=expanding),
        ],
    )
    result = await request(session, "resume", engagement_id=ident)
    assert [m["content"] for m in result["messages"]] == [
        "earlier",
        "**ok**",
        expanding,
    ]
    assert result["before"] is None
    assert "html" not in result["messages"][-1]
    assert result["messages"][1]["html"] == "<p><strong>ok</strong></p>\n"


@pytest.mark.asyncio
async def test_busy_stale_and_another_tab_are_rejected(session, tmp_path):
    _, ident = saved(session)
    async with session._lock:
        assert (
            "Wait" in (await request(session, "resume", engagement_id=ident))["detail"]
        )
    assert (
        "changed"
        in (await request(session, "resume", engagement_id=ident, context_id="stale"))[
            "detail"
        ]
    )
    session.agent_supervisor.active = lambda: [object()]
    assert "Wait" in (await request(session, "resume", engagement_id=ident))["detail"]
    session.agent_supervisor.active = lambda: []
    await request(session, "resume", engagement_id=ident)
    other = WebKerkovSession(
        WebEventBus(), config=_config(tmp_path), provider=_FakeProvider([])
    )
    try:
        assert (
            "another browser"
            in (await request(other, "resume", engagement_id=ident))["detail"]
        )
        session.close()
        assert (await request(other, "resume", engagement_id=ident))[
            "engagement_id"
        ] == ident
    finally:
        other.close()


@pytest.mark.asyncio
async def test_resume_rechecks_the_saved_file_before_leaving_current_conversation(
    session: WebKerkovSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    await session.initialize()
    session._apply_system_prompt_if_needed()
    current = session.engagement_store
    history = session.conversation_history
    context = session.engagements.context_id
    writer, ident = saved(session)

    async def new_reply(_engagement: object) -> None:
        writer.append_message(Message(role="assistant", content="Later reply"))

    with monkeypatch.context() as patch:
        patch.setattr(session.engagements, "_validate_history", new_reply)
        result = await request(session, "resume", engagement_id=ident)

    assert "changed" in result.get("detail", "")
    assert session.engagement_store is current
    assert session.conversation_history is history
    assert session.engagements.context_id == context
    assert session.engagements._key(ident) not in session.engagements._owners
    retried = await request(session, "resume", engagement_id=ident)
    assert retried["messages"][-1]["content"] == "Later reply"


@pytest.mark.asyncio
async def test_bad_workspace_rules_leave_current_conversation_untouched(session):
    await session.initialize()
    session._apply_system_prompt_if_needed()
    current = session.engagement_store.engagement_id
    _, ident = saved(session)
    workspace = session.workspace_manager.path_for_engagement(ident)
    workspace.mkdir(parents=True)
    (workspace / "approvals.yaml").write_text("rules: [broken")
    result = await request(session, "resume", engagement_id=ident)
    assert "invalid workspace approvals.yaml" in result["detail"]
    assert session.engagement_store.engagement_id == current
    assert session.inventory.engagement_id == current
    assert session.knowledge_base is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("oversized", ["history", "raw_blocks", "output", "ledger"])
async def test_resume_rejects_oversized_candidate_before_retiring_current(
    session, monkeypatch, oversized
):
    await session.initialize()
    session._apply_system_prompt_if_needed()
    current_id = session.engagement_store.engagement_id
    current_history = session.conversation_history
    current_kb = session.knowledge_base
    current_context = session.engagements.context_id
    session.token_tracker.record_usage(1234, 56)
    session.tools = []
    monkeypatch.setattr(
        session.provider, "get_max_context_tokens", AsyncMock(return_value=16_000)
    )
    monkeypatch.setattr(
        session.provider,
        "get_max_output_tokens",
        AsyncMock(return_value=15_000 if oversized == "output" else 1000),
    )
    content = "x" * (60_000 if oversized == "history" else 4000)
    store, ident = saved(
        session,
        messages=[
            Message(role="system", content="context"),
            Message(
                role="assistant",
                content=content,
                raw_blocks=(
                    [{"type": "text", "text": "x" * 60_000}]
                    if oversized == "raw_blocks"
                    else None
                ),
            ),
        ],
    )
    path = store.store_dir / f"{ident}.jsonl"
    original = path.read_bytes()
    history_fit.kb_path_for(store.store_dir, ident).touch()
    candidate_kb = Mock()
    opened = Mock(return_value=candidate_kb)
    monkeypatch.setattr(history_fit, "open_knowledge_base", opened)
    monkeypatch.setattr(
        history_fit,
        "FindingsLedger",
        Mock(
            return_value=Mock(
                serialize=AsyncMock(
                    return_value="x" * 60_000 if oversized == "ledger" else ""
                )
            )
        ),
    )

    result = await request(session, "resume", engagement_id=ident)

    assert "too large" in result["detail"]
    assert "larger-context model" in result["detail"]
    assert session.engagement_store.engagement_id == current_id
    assert session.inventory.engagement_id == current_id
    assert session.conversation_history is current_history
    assert session.knowledge_base is current_kb
    assert session.engagements.context_id == current_context
    assert session.token_tracker.total_tokens == 1290
    assert session.token_tracker.cumulative_tokens == 1290
    assert session.provider.requests == []
    assert path.read_bytes() == original
    assert session.engagements._key(ident) not in session.engagements._owners
    opened.assert_called_once_with(ident, store.store_dir)
    candidate_kb.close.assert_called_once_with()


@pytest.mark.asyncio
async def test_resume_fit_ignores_current_conversation_ledger_and_token_calibration(
    session, monkeypatch
):
    await session.initialize()
    session._apply_system_prompt_if_needed()
    session.tools = []
    session.token_tracker.record_usage(200_000)
    old_ledger = Mock(serialize=AsyncMock(return_value="x" * 200_000))
    session.findings_ledger = old_ledger
    monkeypatch.setattr(
        session.provider, "get_max_context_tokens", AsyncMock(return_value=16_000)
    )
    store, ident = saved(session)
    original = (store.store_dir / f"{ident}.jsonl").read_bytes()

    result = await request(session, "resume", engagement_id=ident)

    assert result["engagement_id"] == ident
    old_ledger.serialize.assert_not_awaited()
    assert session.token_tracker.total_tokens == 0
    assert session.token_tracker.cumulative_tokens == 0
    assert session.provider.requests == []
    assert (store.store_dir / f"{ident}.jsonl").read_bytes() == original


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["cancel", "timeout", "disconnect"])
async def test_abandoned_resume_preflight_closes_candidate_and_preserves_history(
    session, monkeypatch, finish
):
    await session.initialize()
    session._apply_system_prompt_if_needed()
    current_id = session.engagement_store.engagement_id
    history = session.conversation_history
    store, ident = saved(session)
    path = store.store_dir / f"{ident}.jsonl"
    original = path.read_bytes()
    history_fit.kb_path_for(store.store_dir, ident).touch()
    started, release = asyncio.Event(), asyncio.Event()

    async def serialize():
        started.set()
        await release.wait()
        return ""

    close_started, release_close = threading.Event(), threading.Event()

    def close():
        close_started.set()
        if finish == "cancel":
            # Model a cancelled SQLite worker still owning the KB lock. The
            # event loop must remain free to release it while close waits.
            assert release_close.wait(2), "KB close blocked the event loop"

    candidate_kb = Mock(close=Mock(side_effect=close))
    monkeypatch.setattr(
        history_fit, "open_knowledge_base", Mock(return_value=candidate_kb)
    )
    monkeypatch.setattr(
        history_fit,
        "FindingsLedger",
        Mock(return_value=Mock(serialize=serialize)),
    )
    if finish == "timeout":
        monkeypatch.setattr(
            engagement_runtime, "PROVIDER_REQUEST_TIMEOUT_SECONDS", 0.05
        )
    task = asyncio.create_task(
        session.handle_engagement_message(
            {
                "type": "engagement.resume",
                "request_id": "preflight",
                "context_id": session.engagements.context_id,
                "engagement_id": ident,
            }
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 1)
        if finish == "cancel":
            task.cancel()
            assert await asyncio.wait_for(asyncio.to_thread(close_started.wait, 1), 1.5)
            release_close.set()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif finish == "disconnect":
            session.close()
            release.set()
            await asyncio.wait_for(task, 1)
        else:
            await asyncio.wait_for(task, 1)
            events = []
            while not session.bus._queue.empty():
                events.append(await session.bus.next_event())
            assert "timed out" in events[-1]["payload"]["detail"]
    finally:
        release.set()
        release_close.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    assert session.engagement_store.engagement_id == current_id
    assert session.conversation_history is history
    assert session.provider.requests == []
    assert path.read_bytes() == original
    assert session.engagements._key(ident) not in session.engagements._owners
    candidate_kb.close.assert_called_once_with()


@pytest.mark.asyncio
async def test_resume_accepts_history_above_compaction_threshold(session, monkeypatch):
    await session.initialize()
    session.tools = []
    monkeypatch.setattr(
        session.provider, "get_max_context_tokens", AsyncMock(return_value=200_000)
    )
    monkeypatch.setattr(
        session.provider, "get_max_output_tokens", AsyncMock(return_value=8000)
    )
    text = "a" * 2720
    store, ident = saved(
        session,
        messages=[Message(role="system", content="context")]
        + [
            Message(
                role="assistant",
                content=text,
                raw_blocks=[{"type": "text", "text": text}],
            )
            for _ in range(100)
        ],
    )
    original = (store.store_dir / f"{ident}.jsonl").read_bytes()
    result = await request(session, "resume", engagement_id=ident)
    assert result["engagement_id"] == ident
    assert session.provider.requests == []
    assert (store.store_dir / f"{ident}.jsonl").read_bytes() == original


@pytest.mark.asyncio
async def test_rejected_resume_does_not_create_missing_kb(session, monkeypatch):
    await session.initialize()
    session.tools = []
    monkeypatch.setattr(
        session.provider, "get_max_context_tokens", AsyncMock(return_value=1000)
    )
    store, ident = saved(session, messages=[Message(role="system", content="x" * 6000)])
    path = history_fit.kb_path_for(store.store_dir, ident)
    result = await request(session, "resume", engagement_id=ident)
    assert "too large" in result["detail"]
    assert not path.exists()
    assert not list(path.parent.glob(path.name + "*"))


@pytest.mark.asyncio
async def test_resume_retains_workflow_context_and_excludes_it_from_chat(session):
    _, ident = saved(
        session,
        messages=[
            Message(role="system", content="system"),
            Message(role="user", content="Visible question"),
            Message(role="user", content="Hidden workflow request", context_only=True),
            Message(role="assistant", content="Saved scan evidence", context_only=True),
            Message(role="assistant", content="Visible answer"),
        ],
    )
    result = await request(session, "resume", engagement_id=ident)
    assert [row["content"] for row in result["messages"]] == [
        "Visible question",
        "Visible answer",
    ]
    assert any(
        message.context_only and message.content == "Saved scan evidence"
        for message in session.conversation_history
    )


@pytest.mark.asyncio
async def test_resume_after_mixed_compaction_keeps_visible_chat_and_hidden_evidence(
    session,
):
    compactor = ContextCompactor(TokenTracker(), 1000, 0.65, 200)
    messages = [
        Message(role="system", content="system"),
        Message(role="user", content="VISIBLE-QUESTION artifact#22"),
        Message(role="user", content="HIDDEN-EVIDENCE artifact#11", context_only=True),
        Message(role="assistant", content="Visible answer"),
        *[Message(role="user", content=f"recent {i}") for i in range(6)],
    ]
    summarize = AsyncMock(
        side_effect=lambda prompt: (
            "HIDDEN-EVIDENCE" if "HIDDEN-EVIDENCE" in prompt else "VISIBLE-QUESTION"
        )
    )
    compacted = await compactor.compact(messages, summarize)
    store, ident = saved(session, messages=messages)
    store.override_engagement_messages(compacted)
    result = await request(session, "resume", engagement_id=ident)
    visible = "\n".join(row["content"] for row in result["messages"])
    assert "VISIBLE-QUESTION" in visible and "artifact#22" in visible
    assert "HIDDEN-EVIDENCE" not in visible and "artifact#11" not in visible
    assert any(
        message.context_only
        and "HIDDEN-EVIDENCE" in message.content
        and "artifact#11" in message.content
        for message in session.conversation_history
    )


@pytest.mark.asyncio
async def test_resumed_interrupted_tool_call_can_answer_without_rerunning(session):
    await session.initialize()
    _, ident = saved(
        session,
        messages=[
            Message(role="system", content="context"),
            Message(role="user", content="Check host"),
            Message(
                role="assistant",
                content="",
                raw_blocks=[
                    {
                        "type": "function_call",
                        "call_id": "interrupted",
                        "name": "ansible",
                        "arguments": "{}",
                    }
                ],
            ),
        ],
    )
    await request(session, "resume", engagement_id=ident)
    session.provider.responses = [
        LLMResponse(content="The previous result is unknown.", model="fake-model")
    ]
    await session.handle_user_message("How did it go?")
    history = session.provider.requests[-1]
    result = next(message for message in history if message.call_id == "interrupted")
    assert result.role == "tool"
    assert "Execution outcome is unknown" in result.content
    assert session.conversation_history[-1].content == "The previous result is unknown."
