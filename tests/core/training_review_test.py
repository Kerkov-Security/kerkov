"""Local feedback is separate from the transcript, usage and training exports."""

import json
import os
import stat

import pytest

from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.core.private_files import FileLease
from kerkov.core.training.review import ReviewError, run_action
from kerkov.models.basic_models import Message


@pytest.fixture
def store(tmp_path):
    current = EngagementStore(tmp_path / "engagements")
    current.start_engagement("Purple", "demo", "standard", "normal")
    return current


def _turn(
    store,
    question="Which label is printed on the box? It says OAK.",
    answer="OAK",
    *,
    status="completed",
    iterations=1,
):
    user = Message.user_turn(question)
    reply = Message(
        role="assistant", content=answer, raw_blocks=[{"thinking": "private notes"}]
    )
    store.append_message(user)
    store.record_model_call(
        provider="demo",
        model="test-model",
        usage=None,
        elapsed_seconds=0.3,
        status=status,
    )
    store.append_message(reply)
    store.update_summary("Private local title")
    store.record_run_outcome(status=status, iterations=iterations, elapsed_seconds=0.4)
    return [user, reply]


def _paths(store):
    root = store.store_dir / "training"
    return (
        root / f"{store.engagement_id}.json",
        root / "exports" / f"{store.engagement_id}.jsonl",
    )


def _approve(store):
    [entry] = run_action(store, [], "review").previews
    run_action(store, [], "approve", entry.code)
    return entry.code


def test_turn_key_connects_transcript_and_usage_but_stays_local(store):
    first = _turn(store)
    second = _turn(store, "What's the color?", "Green")
    assert first[0].turn_id and first[0].turn_id == first[1].turn_id
    assert first[0].turn_id != second[0].turn_id
    assert "turn_id" not in first[1].model_dump()
    path = store.store_dir / "usage" / f"{store.engagement_id}.jsonl"
    events = [json.loads(line) for line in path.read_text().splitlines()]
    assert [e.get("turn_id") for e in events[1:]] == [m.turn_id for m in first + second]
    store.override_engagement_messages(second)
    resumed = store.load_engagement(store.engagement_id)
    assert [m.turn_id for m in resumed.messages] == [m.turn_id for m in second]
    assert run_action(store, resumed.messages, "good").message
    store.detach()
    with pytest.raises(ReviewError):
        run_action(store, resumed.messages, "export")


def test_correction_requires_review_and_exports_only_the_exact_pair(store):
    history = _turn(store, answer="Incorrect original")
    source = store.store_dir / f"{store.engagement_id}.jsonl"
    raw = source.read_bytes()
    state, output = _paths(store)
    run_action(store, history, "correct", "OAK\nChecked twice.")
    assert "Incorrect original" not in state.read_text()
    assert "private notes" not in state.read_text()
    with pytest.raises(ReviewError, match="No approved"):
        run_action(store, history, "export")
    assert not output.exists()
    code = _approve(store)
    run_action(store, [], "export")
    assert json.loads(output.read_text(encoding="utf-8")) == {
        "messages": [
            {"role": "user", "content": history[0].content},
            {"role": "assistant", "content": "OAK\nChecked twice."},
        ]
    }
    assert source.read_bytes() == raw
    if os.name != "nt":
        for path in (state, output):
            assert stat.S_IMODE(path.stat().st_mode) == 0o600
    run_action(store, [], "revoke", code)
    assert not output.exists()
    assert not run_action(store, [], "review").previews
    assert "Checked twice" not in state.read_text()


def test_old_consent_never_applies_after_edits_or_overrides(store):
    history = _turn(store)
    run_action(store, history, "good")
    old = _approve(store)
    run_action(store, [], "export")
    run_action(store, history, "correct", "Revised")
    assert not _paths(store)[1].exists()
    with pytest.raises(ReviewError, match="out of date"):
        run_action(store, history, "approve", old)
    assert "1 pending" in run_action(store, [], "status").message
    _approve(store)
    run_action(store, history, "bad")
    assert "1 incorrect" in run_action(store, [], "status").message
    assert "Revised" not in _paths(store)[0].read_text()
    run_action(store, history, "skip")
    assert "0 incorrect" in run_action(store, [], "status").message


def test_earlier_turn_selected_by_id_and_repeated_pairs_export_once(store):
    first = _turn(store)
    second = _turn(store)
    history = (
        first + second + _turn(store, "Unanswered", "Cancelled", status="cancelled")
    )
    with pytest.raises(ReviewError):
        run_action(store, history, "good")
    for turn in (first, second):
        run_action(store, history, "good", turn_id=turn[0].turn_id)
    preview = run_action(store, [], "review")
    assert len(preview.previews) == 2
    for entry in preview.previews:
        run_action(store, [], "approve", entry.code)
    run_action(store, [], "export")
    state, output = _paths(store)
    assert len(output.read_text().splitlines()) == 1
    assert store.delete_engagement(store.engagement_id)
    assert not state.exists() and not output.exists()


@pytest.mark.parametrize(
    "flag", ["partial", "context_only", "summary_level", "artifact_ref", "call_id"]
)
def test_non_display_messages_do_not_supply_labels(store, flag):
    history = _turn(store)
    setattr(history[1], flag, True)
    with pytest.raises(ReviewError):
        run_action(store, history, "good")


@pytest.mark.parametrize(
    "private",
    [
        "mail alice@example.test",
        r"C:\Users\Example\file.txt",
        "/home/someone/file",
        "192.0.2.12",
        "2001:db8::1",
        "https://private.example.test",
        "password = example",
        "Bearer pretend-value",
        "token: sample",
        "example.internal",
        "<think>hidden</think>",
        "hidden\u202etext",
        "answer\x1b[0m",
        "a" * 8193,
    ],
)
def test_private_prompts_answers_and_corrections_never_enter_feedback(store, private):
    with pytest.raises(ReviewError):
        run_action(store, _turn(store, question=private), "good")
    with pytest.raises(ReviewError):
        run_action(store, _turn(store, answer=private), "good")
    with pytest.raises(ReviewError) as error:
        run_action(store, _turn(store), "correct", private)
    assert private not in str(error.value)
    assert not _paths(store)[0].exists()


@pytest.mark.parametrize("field", ["version", "iterations"])
@pytest.mark.parametrize("value", [True, 1.0])
def test_feedback_requires_an_integer_version_and_iteration_count(
    store: EngagementStore, field: str, value: object
) -> None:
    first = _turn(store)
    second = _turn(store)
    path = store.store_dir / "usage" / f"{store.engagement_id}.jsonl"
    events = [json.loads(line) for line in path.read_bytes().splitlines()]
    for event in events:
        if event["type"] == "run_outcome" and event["turn_id"] == second[0].turn_id:
            event[field] = value
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")

    run_action(store, first, "good")
    feedback, _ = _paths(store)
    before = feedback.read_bytes()
    with pytest.raises(ReviewError, match="completed direct reply"):
        run_action(store, first + second, "good")
    assert feedback.read_bytes() == before


def test_ambiguous_missing_tool_or_incomplete_turn_is_rejected(store):
    tool = _turn(store, iterations=2)
    incomplete = _turn(store, status="failed")
    old = [
        Message(role="user", content="Question"),
        Message(role="assistant", content="Answer"),
    ]
    pair = _turn(store)
    extra = Message(role="tool", content="internal", turn_id=pair[0].turn_id)
    for messages in (old, tool, incomplete, pair[:1], [pair[0], extra, pair[1]]):
        with pytest.raises(ReviewError, match="completed direct reply"):
            run_action(store, messages, "good")
    (store.store_dir / "usage" / f"{store.engagement_id}.jsonl").unlink()
    with pytest.raises(ReviewError):
        run_action(store, pair, "good")


def test_engagement_boundaries_and_bad_requests(store):
    pair = _turn(store)
    run_action(store, pair, "good")
    old = _approve(store)
    store.start_engagement("Purple", "demo", "standard", "normal")
    with pytest.raises(ReviewError):
        run_action(store, pair, "good")
    with pytest.raises(ReviewError):
        run_action(store, [], "approve", old)
    for args in [
        ("approve", ""),
        ("review", "-1"),
        ("export", "../a"),
        ("unknown", ""),
        ("correct", "   "),
    ]:
        with pytest.raises(ReviewError):
            run_action(store, [], *args)
    store.start_engagement("agent", "demo", "standard", "normal", kind="agent")
    with pytest.raises(ReviewError):
        run_action(store, _turn(store), "good")


def test_review_is_paged_and_modified_approval_fails_closed(store):
    for n in range(6):
        saved = run_action(store, _turn(store, answer=f"Reply {n}"), "good")
        assert saved.page == (1 if n < 5 else 2)
    assert run_action(store, [], "review").pages == 2
    [item] = run_action(store, [], "review", "2").previews
    assert item.answer == "Reply 5"
    run_action(store, [], "approve", item.code)
    state, _ = _paths(store)
    state.write_text(state.read_text().replace("Reply 5", "Not approved"))
    with pytest.raises(ReviewError, match="No approved"):
        run_action(store, [], "export")
    state.write_text("not JSON")
    with pytest.raises(ReviewError, match="unreadable"):
        run_action(store, [], "review")
    assert state.read_text() == "not JSON"


def test_feedback_writes_are_exclusive(store):
    run_action(store, [], "status")
    lease = FileLease(store.store_dir / "training" / ".review.lock")
    try:
        with pytest.raises(ReviewError, match="busy"):
            run_action(store, _turn(store), "good")
    finally:
        lease.close()


def test_stale_rating_after_compaction_can_be_revoked_from_review(store):
    pair = _turn(store)
    run_action(store, pair, "good")
    code = _approve(store)
    run_action(store, [], "export")
    _, path = _paths(store)
    run_action(store, _turn(store, answer="Another reply"), "bad")
    assert path.is_file()
    store.override_engagement_messages([])
    assert run_action(store, [], "review").approved_count == 1
    run_action(store, [], "revoke", code)
    assert not path.exists()


def test_raw_provider_calls_are_never_standalone_answers(store):
    history = _turn(store)
    history[-1].raw_blocks = [{"type": "tool_use", "id": "123", "name": "lookup"}]
    with pytest.raises(ReviewError):
        run_action(store, history, "good")


@pytest.mark.skipif(os.name == "nt", reason="Windows symlinks need developer mode")
@pytest.mark.parametrize("child", ["training", "training/exports"])
def test_linked_directories_are_rejected(store, tmp_path, child):
    other = tmp_path / "other"
    other.mkdir()
    link = store.store_dir / child
    link.parent.mkdir(exist_ok=True)
    link.symlink_to(other, target_is_directory=True)
    with pytest.raises(ReviewError):
        run_action(store, _turn(store), "good")
    assert list(other.iterdir()) == []
