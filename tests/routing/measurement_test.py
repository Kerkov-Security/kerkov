"""Cumulative accounting, cache pricing, and engagement-tree persistence."""

import json
from collections.abc import Iterator
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest

from kerkov.context.token_tracker import TokenSnapshot, TokenTracker
from kerkov.core.engagement.engagement_store import EngagementStore
from kerkov.models.basic_models import Message, TokenUsage
from kerkov.providers.openai_compatible import OpenAICompatibleProvider
from kerkov.routing.measurement import (
    format_summary,
    last_context_tokens,
    load_prices,
    load_token_snapshot,
    summarize_engagement,
)

PRICES = {
    "ExampleProvider/model": {
        "input": 10,
        "output": 20,
        "cache_read": 1,
        "cache_write": 12.5,
    }
}


def _store(path, parent=None, tier=None):
    store = EngagementStore(path)
    store.start_engagement(
        mode="audit",
        model="model",
        verbosity="standard",
        approval_mode="normal",
        provider="ExampleProvider",
        kind="agent" if parent else "conversation",
        parent_engagement_id=parent,
        routing_tier=tier,
    )
    return store


def _call(store, usage=None, status="completed", purpose="completion"):
    store.record_model_call(
        provider="ExampleProvider",
        model="model",
        usage=usage,
        elapsed_seconds=1.5,
        status=status,
        purpose=purpose,
    )


def _usage(prompt, completion=0):
    return TokenUsage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=prompt + completion,
    )


def test_last_context_is_the_latest_completions_prompt_and_output(tmp_path):
    store = _store(tmp_path)
    _call(store, _usage(100, 20))
    _call(store, _usage(300, 40))
    store.record_run_outcome(status="completed", elapsed_seconds=1, iterations=1)
    assert last_context_tokens(tmp_path, store.engagement_id) == 340
    assert load_token_snapshot(tmp_path, store.engagement_id) == TokenSnapshot(
        340, 460, True
    )


def test_output_alone_cannot_restore_a_context_size(tmp_path):
    store = _store(tmp_path)
    _call(store, _usage(100, 20))
    _call(store, _usage(0, 7))
    assert last_context_tokens(tmp_path, store.engagement_id) is None
    assert load_token_snapshot(tmp_path, store.engagement_id) == TokenSnapshot(
        None, 127, True
    )


@pytest.mark.parametrize("reported_total", [4807, None])
def test_cache_hit_without_prompt_size_keeps_reported_tokens_on_resume(
    tmp_path, reported_total
):
    store = _store(tmp_path)
    provider = OpenAICompatibleProvider("test", "https://example.invalid", "model")
    tracker = TokenTracker()
    hit = provider._parse_usage(
        {
            "completion_tokens": 7,
            "total_tokens": reported_total,
            "prompt_tokens_details": {"cached_tokens": 4800},
        }
    )
    for usage in (_usage(100, 10), hit):
        tracker.record_call(usage)
        tracker.update_context(usage.prompt_tokens, usage.completion_tokens)
        _call(store, usage)

    expected = 110 + (reported_total or 7)
    assert tracker.snapshot() == TokenSnapshot(None, expected, True)
    assert load_token_snapshot(tmp_path, store.engagement_id) == tracker.snapshot()
    summary = summarize_engagement(tmp_path, store.engagement_id, PRICES)
    for row in (summary["totals"], summary["agents"][0], summary["by_model"][0]):
        assert row["total_tokens"] == expected
        assert row["prompt_tokens"] == 100
        assert row["completion_tokens"] == 17
        assert row["cache_read_tokens"] == 4800
        assert row["unknown_usage_calls"] == 0
        assert row["unpriced_calls"] == 1
        assert row["estimated_cost_usd"] is None
        assert row["known_cost_usd"] == pytest.approx(0.0012)


def test_cache_counts_above_a_positive_prompt_size_are_still_invalid(tmp_path):
    store = _store(tmp_path)
    _call(store, TokenUsage(prompt_tokens=50, cache_read_tokens=51))
    assert load_token_snapshot(tmp_path, store.engagement_id) == TokenSnapshot(
        None, 0, False
    )
    totals = summarize_engagement(tmp_path, store.engagement_id, PRICES)["totals"]
    assert totals["unknown_usage_calls"] == 1
    assert totals["estimated_cost_usd"] is None


def test_resumed_totals_use_only_the_selected_sidecar_and_keep_unknowns(tmp_path):
    root = _store(tmp_path)
    agent = _store(tmp_path, root.engagement_id)
    _call(root, _usage(100, 20))
    _call(root, _usage(50, 10), purpose="compaction")
    _call(agent, _usage(30_000))
    assert load_token_snapshot(tmp_path, root.engagement_id) == TokenSnapshot(
        None, 180, True
    )
    _call(root, None)
    _call(root, TokenUsage(prompt_tokens=100, completion_tokens=20, total_tokens=150))
    assert load_token_snapshot(tmp_path, root.engagement_id) == TokenSnapshot(
        120, 330, False
    )
    text = format_summary(summarize_engagement(tmp_path, root.engagement_id))
    assert "Context: 120 | Session total (main only): 330 (partial)" in text
    assert "Session total (including agents): 30,330 (partial)" in text


def test_local_path_resumes_the_same_usage_without_editing_the_transcript(
    tmp_path: Path,
) -> None:
    original = _store(tmp_path)
    original.append_message(Message(role="user", content="notes"))
    _call(original, _usage(100))
    eid = original.engagement_id
    transcript = tmp_path / f"{eid}.jsonl"
    before = transcript.read_bytes()
    full_name = str(transcript.with_suffix(""))
    resumed = EngagementStore(tmp_path)
    assert resumed.load_engagement(full_name) is not None
    assert resumed.engagement_id == full_name
    assert resumed.recorded_id == eid
    assert load_token_snapshot(tmp_path, full_name) == TokenSnapshot(100, 100, True)

    _call(resumed, _usage(20))
    resumed.record_run_outcome(status="completed", elapsed_seconds=1, iterations=1)
    assert transcript.read_bytes() == before
    for name in (eid, full_name, f"./{eid}"):
        assert last_context_tokens(tmp_path, name) == 20
        assert load_token_snapshot(tmp_path, name) == TokenSnapshot(20, 120, True)
        totals = summarize_engagement(tmp_path, name)["totals"]
        assert totals["total_tokens"] == 120
        assert totals["outcomes"] == {"completed": 1}


@pytest.mark.parametrize("legacy", [False, True])
def test_agents_of_a_path_resumed_conversation_stay_in_its_tree(
    tmp_path: Path, legacy: bool
) -> None:
    root = _store(tmp_path)
    eid = root.engagement_id
    local_path = str(tmp_path / eid)
    assert root.load_engagement(local_path) is not None
    agent = _store(tmp_path, root.engagement_id)
    child = _store(tmp_path, agent.engagement_id)
    transcript = tmp_path / f"{agent.engagement_id}.jsonl"
    header = json.loads(transcript.read_bytes())
    if legacy:
        header["parent_engagement_id"] = local_path
        transcript.write_text(json.dumps(header) + "\n", encoding="utf-8")
    else:
        assert header["parent_engagement_id"] == eid
    before = transcript.read_bytes()
    renamed_agent = tmp_path / "renamed agent.jsonl"
    renamed_agent.write_bytes(before)
    _call(agent, _usage(100))
    _call(child, _usage(20))
    backup = tmp_path / "backup"
    backup.mkdir()
    (backup / f"{eid}.jsonl").write_bytes((tmp_path / f"{eid}.jsonl").read_bytes())
    unrelated = _store(tmp_path, str(backup / eid))
    _call(unrelated, _usage(500))

    for name in (eid, local_path):
        assert summarize_engagement(tmp_path, name)["totals"]["total_tokens"] == 120
    parents = {row.id: row.parent_engagement_id for row in root.list_engagements(None)}
    assert parents[agent.engagement_id] == eid
    assert parents[unrelated.engagement_id] == str(backup / eid)
    assert transcript.read_bytes() == before
    assert root.delete_engagement(eid)
    for run in (agent, child):
        assert not (tmp_path / f"{run.engagement_id}.jsonl").exists()
        assert not (tmp_path / "usage" / f"{run.engagement_id}.jsonl").exists()
    remaining = summarize_engagement(tmp_path, unrelated.engagement_id)
    assert remaining["totals"]["total_tokens"] == 500
    assert (backup / f"{eid}.jsonl").exists()
    assert renamed_agent.read_bytes() == before


def test_renamed_copy_does_not_inherit_or_change_the_original_usage(
    tmp_path: Path,
) -> None:
    original = _store(tmp_path)
    _call(original, _usage(100))
    eid = original.engagement_id
    copied = tmp_path / "other notes.jsonl"
    before = (tmp_path / f"{eid}.jsonl").read_bytes()
    copied.write_bytes(before)
    resumed = EngagementStore(tmp_path)
    assert resumed.load_engagement(str(copied.with_suffix(""))) is not None
    _call(resumed, _usage(20))
    assert copied.read_bytes() == before
    assert load_token_snapshot(tmp_path, copied.stem) == TokenSnapshot(20, 20, False)
    assert load_token_snapshot(tmp_path, eid) == TokenSnapshot(100, 100, True)


def test_matching_filename_in_another_store_cannot_change_local_usage(
    tmp_path: Path,
) -> None:
    original = _store(tmp_path)
    _call(original, _usage(100))
    eid = original.engagement_id
    other = tmp_path / "backup" / f"{eid}.jsonl"
    other.parent.mkdir()
    before = (tmp_path / other.name).read_bytes()
    other.write_bytes(before)
    full_name = str(other.with_suffix(""))
    resumed = EngagementStore(tmp_path)
    assert resumed.load_engagement(full_name) is not None
    _call(resumed, _usage(20))
    assert other.read_bytes() == before
    assert load_token_snapshot(tmp_path, full_name) == TokenSnapshot(None, 0, False)
    assert last_context_tokens(tmp_path, full_name) is None
    with pytest.raises(ValueError, match="Engagement not found"):
        summarize_engagement(tmp_path, full_name)
    assert load_token_snapshot(tmp_path, eid) == TokenSnapshot(100, 100, True)


def test_missing_or_damaged_measurements_do_not_block_resume(tmp_path):
    store = _store(tmp_path)
    path = tmp_path / "usage" / f"{store.engagement_id}.jsonl"
    path.unlink()
    assert load_token_snapshot(tmp_path, store.engagement_id) == TokenSnapshot(
        None, 0, False
    )
    _call(store, _usage(123))
    with path.open("a") as handle:
        handle.write("truncated")
    assert load_token_snapshot(tmp_path, store.engagement_id) == TokenSnapshot(
        None, 123, False
    )
    path.write_bytes(b"\xff")
    assert load_token_snapshot(tmp_path, store.engagement_id) == TokenSnapshot(
        None, 0, False
    )


def test_last_context_is_unknown_after_a_compaction_or_without_usage(tmp_path):
    compacted = _store(tmp_path)
    _call(compacted, _usage(300, 40))
    _call(compacted, _usage(50, 10), purpose="compaction")
    assert last_context_tokens(tmp_path, compacted.engagement_id) is None

    unavailable = _store(tmp_path)
    _call(unavailable, _usage(300, 40))
    _call(unavailable, None)
    assert last_context_tokens(tmp_path, unavailable.engagement_id) is None
    assert last_context_tokens(tmp_path, "never-recorded") is None


def test_last_context_is_unknown_after_a_truncated_record(tmp_path):
    store = _store(tmp_path)
    _call(store, _usage(300, 40))
    sidecar = tmp_path / "usage" / f"{store.engagement_id}.jsonl"
    with sidecar.open("a", encoding="utf-8") as handle:
        handle.write('{"version": 1, "type": "model_call", "usage": {"prompt_\n')
    assert last_context_tokens(tmp_path, store.engagement_id) is None

    _call(store, _usage(500, 60))
    assert last_context_tokens(tmp_path, store.engagement_id) == 560


@pytest.mark.parametrize(
    "damaged",
    [
        {"version": 1},
        {"version": 1, "type": []},
        {"version": 1, "type": "unexpected"},
        {"version": True, "type": "run_outcome"},
        {"version": 1.0, "type": "run_outcome"},
        {"version": 1, "type": "measurement_start", "complete_history": False},
        {"version": 1, "type": "measurement_start", "complete_history": True},
    ],
)
def test_unrecognized_or_misplaced_event_leaves_a_gap_between_valid_calls(
    tmp_path: Path, damaged: dict
) -> None:
    store = _store(tmp_path)
    eid = store.engagement_id
    _call(store, _usage(100, 10))
    with (tmp_path / "usage" / f"{eid}.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(damaged) + "\n")

    assert last_context_tokens(tmp_path, eid) is None
    assert load_token_snapshot(tmp_path, eid) == TokenSnapshot(None, 110, False)
    _call(store, _usage(200, 10))
    assert load_token_snapshot(tmp_path, eid) == TokenSnapshot(210, 320, False)
    summary = summarize_engagement(tmp_path, eid, PRICES)
    for row in (summary["totals"], summary["agents"][0], summary["by_model"][0]):
        assert row["calls"] == 2
        assert row["total_tokens"] == 320
        assert row["measurement_complete"] is False
        assert row["known_cost_usd"] == pytest.approx(0.0034)
        assert row["estimated_cost_usd"] is None


@pytest.mark.parametrize("tier", [[], {"label": "invalid"}, 7])
def test_bad_optional_tier_does_not_hide_measured_calls(
    tmp_path: Path, tier: object
) -> None:
    store = _store(tmp_path, tier="SMALL")
    _call(store, _usage(100))
    path = tmp_path / "usage" / f"{store.engagement_id}.jsonl"
    call = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({**call, "tier": tier}) + "\n")
    _call(store, _usage(200))

    summary = summarize_engagement(tmp_path, store.engagement_id, PRICES)
    assert summary["totals"]["total_tokens"] == 400
    assert {row["tier"]: row["total_tokens"] for row in summary["by_model"]} == {
        None: 100,
        "SMALL": 300,
    }
    assert "unassigned" in format_summary(summary)


@pytest.mark.parametrize(
    "fragment",
    [
        b'{"version": 1, "type": "model_call", "usage": {"prompt_',
        b'{"version": 1, "type": "model_call", "model": "\xe2\x82',
    ],
)
def test_a_write_cut_off_mid_line_does_not_swallow_the_next_record(tmp_path, fragment):
    store = _store(tmp_path)
    _call(store, _usage(100, 10))
    sidecar = tmp_path / "usage" / f"{store.engagement_id}.jsonl"
    with sidecar.open("ab") as handle:
        handle.write(fragment)
    assert last_context_tokens(tmp_path, store.engagement_id) is None
    assert load_token_snapshot(tmp_path, store.engagement_id) == TokenSnapshot(
        None, 110, False
    )

    _call(store, _usage(200, 10))
    assert last_context_tokens(tmp_path, store.engagement_id) == 210
    assert load_token_snapshot(tmp_path, store.engagement_id) == TokenSnapshot(
        210, 320, False
    )
    summary = summarize_engagement(tmp_path, store.engagement_id, PRICES)
    assert summary["totals"]["calls"] == 2
    assert summary["totals"]["total_tokens"] == 320
    assert summary["totals"]["estimated_cost_usd"] is None
    assert summary["agents"][0]["measurement_complete"] is False


def test_usage_finds_root_and_child_despite_torn_utf8_in_transcripts(tmp_path):
    root = _store(tmp_path)
    child = _store(tmp_path, root.engagement_id)
    for store in (root, child):
        _call(store, _usage(100, 20))
        with (tmp_path / f"{store.engagement_id}.jsonl").open("ab") as handle:
            handle.write(b'{"type":"message","content":"\xe2\x82\n')
    (tmp_path / "bad.jsonl").write_bytes(b"[]\n")

    summary = summarize_engagement(tmp_path, root.engagement_id)
    assert summary["totals"]["total_tokens"] == 240
    assert summary["totals"]["measurement_complete"] is True
    assert root.parent_engagement_id_of(child.engagement_id) == root.engagement_id


def test_cumulative_tree_includes_main_and_nested_agents_once(tmp_path):
    root = _store(tmp_path)
    child = _store(tmp_path, root.engagement_id, "SMALL")
    grandchild = _store(tmp_path, child.engagement_id, "LARGE")
    unrelated = _store(tmp_path)
    usage = TokenUsage(prompt_tokens=100, completion_tokens=20, total_tokens=120)
    _call(root, usage)
    _call(root, usage, purpose="compaction")
    _call(child, usage)
    _call(grandchild, usage)
    _call(unrelated, usage)
    for store, status in [
        (root, "completed"),
        (child, "failed"),
        (grandchild, "cancelled"),
    ]:
        store.record_run_outcome(
            status=status,
            elapsed_seconds=5,
            iterations=2,
            report_status="partial" if status == "failed" else None,
        )

    summary = summarize_engagement(tmp_path, root.engagement_id, PRICES)
    totals = summary["totals"]
    assert totals["calls"] == 4
    assert totals["prompt_tokens"] == 400
    assert totals["completion_tokens"] == 80
    assert totals["total_tokens"] == 480
    assert totals["model_seconds"] == 6
    assert totals["run_seconds"] == 15
    assert totals["iterations"] == 6
    assert totals["outcomes"] == {"completed": 1, "failed": 1, "cancelled": 1}
    assert totals["estimated_cost_usd"] == pytest.approx(0.0056)
    assert len(summary["agents"]) == 3
    assert {group["tier"] for group in summary["by_model"]} == {None, "SMALL", "LARGE"}
    assert sum(group["calls"] for group in summary["by_model"]) == 4
    child_summary = summarize_engagement(tmp_path, child.engagement_id, PRICES)
    assert child_summary["totals"]["calls"] == 2
    assert child_summary["agents"][0]["report_status"] == "partial"


def test_cache_counts_are_subtracted_from_input_before_pricing(tmp_path):
    store = _store(tmp_path)
    _call(
        store,
        TokenUsage(
            prompt_tokens=1000,
            completion_tokens=100,
            total_tokens=1100,
            cache_read_tokens=600,
            cache_creation_tokens=200,
        ),
    )
    totals = summarize_engagement(tmp_path, store.engagement_id, PRICES)["totals"]
    # 200 ordinary input + 600 cache reads + 200 cache writes + 100 output.
    assert totals["estimated_cost_usd"] == pytest.approx(0.0071)
    assert totals["prompt_tokens"] == 1000
    assert totals["cache_read_tokens"] == 600
    assert totals["cache_creation_tokens"] == 200


def test_unknown_usage_keeps_known_subtotal_without_claiming_total(tmp_path):
    store = _store(tmp_path)
    _call(store, TokenUsage(prompt_tokens=100, completion_tokens=50))
    _call(store, status="failed")
    _call(store, status="cancelled")
    summary = summarize_engagement(tmp_path, store.engagement_id, PRICES)
    totals = summary["totals"]
    assert totals["calls"] == 3
    assert totals["unknown_usage_calls"] == 2
    assert totals["total_tokens"] == 150
    assert totals["estimated_cost_usd"] is None
    assert totals["known_cost_usd"] == pytest.approx(0.002)
    assert totals["call_outcomes"] == {"completed": 1, "failed": 1, "cancelled": 1}
    assert "known subtotal" in format_summary(summary)


def test_provider_total_with_unclassified_tokens_is_preserved_and_unpriced(tmp_path):
    store = _store(tmp_path)
    _call(
        store,
        TokenUsage(
            prompt_tokens=100,
            completion_tokens=20,
            cache_read_tokens=30,
            total_tokens=150,
        ),
    )
    summary = summarize_engagement(tmp_path, store.engagement_id, PRICES)
    for totals in [summary["totals"], summary["agents"][0], summary["by_model"][0]]:
        assert totals["total_tokens"] == 150
        assert totals["prompt_tokens"] == 100
        assert totals["completion_tokens"] == 20
        assert totals["cache_read_tokens"] == 30
        assert totals["estimated_cost_usd"] is None
        assert totals["unpriced_calls"] == 1
    assert "unmatched token totals" in format_summary(summary)


def test_missing_model_and_cache_prices_stay_unknown(tmp_path):
    store = _store(tmp_path)
    _call(store, TokenUsage(prompt_tokens=100, cache_read_tokens=80))
    for prices in [None, {}, {"ExampleProvider/model": {"input": 10, "output": 20}}]:
        totals = summarize_engagement(tmp_path, store.engagement_id, prices)["totals"]
        assert totals["estimated_cost_usd"] is None
        assert totals["unpriced_calls"] == 1
        assert totals["unknown_usage_calls"] == 0


def test_zero_rates_and_known_zero_usage_are_not_unknown(tmp_path):
    store = _store(tmp_path)
    _call(store, TokenUsage(prompt_tokens=20, completion_tokens=10))
    _call(store, TokenUsage())
    prices = {"ExampleProvider/model": {"input": 0, "output": 0}}
    totals = summarize_engagement(tmp_path, store.engagement_id, prices)["totals"]
    assert totals["estimated_cost_usd"] == 0
    assert totals["unknown_usage_calls"] == 0
    assert totals["unpriced_calls"] == 0
    # Unknown prices remain unknown even when a provider reports zero tokens.
    zero = _store(tmp_path)
    _call(zero, TokenUsage())
    assert (
        summarize_engagement(tmp_path, zero.engagement_id)["totals"][
            "estimated_cost_usd"
        ]
        is None
    )


def test_compaction_and_resume_preserve_measurements_and_tier(tmp_path):
    store = _store(tmp_path, parent="parent", tier="MEDIUM")
    store.append_message(Message(role="user", content="original prompt"))
    _call(store, TokenUsage(prompt_tokens=100), purpose="compaction")
    store.override_engagement_messages([Message(role="assistant", content="summary")])
    resumed = EngagementStore(tmp_path)
    engagement = resumed.load_engagement(store.engagement_id)
    assert [message.content for message in engagement.messages] == ["summary"]
    _call(resumed, TokenUsage(prompt_tokens=50))
    summary = summarize_engagement(tmp_path, store.engagement_id, PRICES)
    assert summary["totals"]["calls"] == 2
    assert summary["totals"]["prompt_tokens"] == 150
    assert summary["totals"]["measurement_complete"] is True
    assert summary["by_model"][0]["tier"] == "MEDIUM"
    text = (tmp_path / "usage" / f"{store.engagement_id}.jsonl").read_text()
    assert "original prompt" not in text
    assert "summary" not in text
    assert '"purpose": "compaction"' in text


def test_legacy_history_is_unknown_before_and_after_recording(tmp_path):
    store = _store(tmp_path)
    (tmp_path / "usage" / f"{store.engagement_id}.jsonl").unlink()
    legacy = summarize_engagement(tmp_path, store.engagement_id, PRICES)
    assert legacy["totals"]["measurement_complete"] is False
    assert legacy["totals"]["estimated_cost_usd"] is None
    assert legacy["totals"]["calls"] == 0
    resumed = EngagementStore(tmp_path)
    assert resumed.load_engagement(store.engagement_id) is not None
    _call(resumed, TokenUsage(prompt_tokens=100))
    totals = summarize_engagement(tmp_path, store.engagement_id, PRICES)["totals"]
    assert totals["measurement_complete"] is False
    assert totals["estimated_cost_usd"] is None
    assert totals["known_cost_usd"] == pytest.approx(0.001)


def test_unmeasured_child_prevents_complete_engagement_estimate(tmp_path):
    root = _store(tmp_path)
    child = _store(tmp_path, root.engagement_id)
    _call(root, TokenUsage(prompt_tokens=100))
    (tmp_path / "usage" / f"{child.engagement_id}.jsonl").unlink()
    totals = summarize_engagement(tmp_path, root.engagement_id, PRICES)["totals"]
    assert totals["estimated_cost_usd"] is None
    assert totals["known_cost_usd"] == pytest.approx(0.001)


def test_unreadable_child_does_not_hide_known_parent_usage(tmp_path: Path) -> None:
    root = _store(tmp_path)
    child = _store(tmp_path, root.engagement_id)
    _call(root, _usage(100))
    unavailable = tmp_path / "usage" / f"{child.engagement_id}.jsonl"
    unavailable.unlink()
    unavailable.mkdir()

    summary = summarize_engagement(tmp_path, root.engagement_id, PRICES)

    assert summary["agents"][0]["context_tokens"] == 100
    assert summary["agents"][0]["measurement_complete"] is True
    assert summary["agents"][1]["measurement_complete"] is False
    assert summary["totals"]["estimated_cost_usd"] is None
    assert summary["totals"]["known_cost_usd"] == pytest.approx(0.001)
    assert "Session total (including agents): 100 (partial)" in format_summary(summary)


def test_interrupted_usage_read_preserves_the_known_subtotal(tmp_path: Path) -> None:
    store = _store(tmp_path)
    _call(store, _usage(100, 20))
    path = tmp_path / "usage" / f"{store.engagement_id}.jsonl"
    records = path.read_bytes().splitlines(keepends=True)

    def interrupted_read() -> Iterator[bytes]:
        yield from records
        raise OSError("read interrupted")

    with patch.object(Path, "open", return_value=nullcontext(interrupted_read())):
        saved = load_token_snapshot(tmp_path, store.engagement_id)
    assert saved == TokenSnapshot(None, 120, False)


def test_truncated_sidecar_keeps_known_measurements_but_marks_incomplete(tmp_path):
    store = _store(tmp_path)
    _call(store, TokenUsage(prompt_tokens=100))
    path = tmp_path / "usage" / f"{store.engagement_id}.jsonl"
    with path.open("a") as handle:
        handle.write('{"type":"model_call"')
    summary = summarize_engagement(tmp_path, store.engagement_id, PRICES)
    assert summary["totals"]["calls"] == 1
    assert summary["totals"]["estimated_cost_usd"] is None
    assert "history is incomplete" in format_summary(summary)


def test_recovered_write_marks_missing_call_instead_of_claiming_full_cost(tmp_path):
    store = _store(tmp_path)
    _call(store, TokenUsage(prompt_tokens=100))
    # Logging may use open elsewhere, so fail only the measurement sidecar.
    usage_path = tmp_path / "usage" / f"{store.engagement_id}.jsonl"
    original_open = Path.open

    def failing_open(path, *args, **kwargs):
        if path == usage_path:
            raise OSError("temporarily unavailable")
        return original_open(path, *args, **kwargs)

    with patch.object(Path, "open", failing_open):
        _call(store, TokenUsage(prompt_tokens=200))
    store.record_run_outcome(status="completed", elapsed_seconds=3, iterations=2)
    _call(store, TokenUsage(prompt_tokens=300))

    summary = summarize_engagement(tmp_path, store.engagement_id, PRICES)
    totals = summary["totals"]
    assert totals["calls"] == 2
    assert totals["prompt_tokens"] == 400
    assert totals["measurement_complete"] is False
    assert totals["estimated_cost_usd"] is None
    assert totals["known_cost_usd"] == pytest.approx(0.004)
    assert summary["by_model"][0]["estimated_cost_usd"] is None
    events = [json.loads(line) for line in usage_path.read_text().splitlines()]
    assert sum(event["type"] == "measurement_gap" for event in events) == 1


def test_delete_removes_sidecar(tmp_path):
    store = _store(tmp_path)
    path = tmp_path / "usage" / f"{store.engagement_id}.jsonl"
    assert path.exists()
    assert store.delete_engagement(store.engagement_id)
    assert not path.exists()


def test_pricing_file_version_and_optional_snapshot_metadata(tmp_path):
    path = tmp_path / "prices.json"
    path.write_text(
        json.dumps(
            {"version": 1, "as_of": "2026-09-20", "label": "test", "models": PRICES}
        )
    )
    assert load_prices(path) == PRICES


@pytest.mark.parametrize("recorded_provider", ["anthropic", "AnthropicProvider"])
@pytest.mark.parametrize("pricing_provider", ["anthropic", "AnthropicProvider"])
def test_canonical_and_legacy_provider_names_share_prices(
    tmp_path, recorded_provider, pricing_provider
):
    store = EngagementStore(tmp_path)
    store.start_engagement(
        mode="audit",
        model="vendor/model",
        provider=recorded_provider,
        verbosity="standard",
        approval_mode="normal",
    )
    for provider in [recorded_provider, "anthropic"]:
        store.record_model_call(
            provider=provider,
            model="vendor/model",
            usage=TokenUsage(prompt_tokens=100, completion_tokens=20),
            elapsed_seconds=1,
            status="completed",
        )
    prices = {f"{pricing_provider}/vendor/model": {"input": 10, "output": 20}}
    summary = summarize_engagement(tmp_path, store.engagement_id, prices)
    assert summary["totals"]["estimated_cost_usd"] == pytest.approx(0.0028)
    assert summary["agents"][0]["provider"] == "anthropic"
    assert len(summary["by_model"]) == 1
    assert summary["by_model"][0]["provider"] == "anthropic"
    assert summary["by_model"][0]["calls"] == 2


def test_price_file_normalizes_legacy_names_and_rejects_conflicting_aliases(tmp_path):
    path = tmp_path / "prices.json"
    rates = {"input": 1, "output": 2}
    models = {"AnthropicProvider/model": rates, "anthropic/model": rates}
    path.write_text(json.dumps({"version": 1, "models": models}))
    assert load_prices(path) == {"anthropic/model": rates}
    models["anthropic/model"] = {"input": 3, "output": 4}
    path.write_text(json.dumps({"version": 1, "models": models}))
    with pytest.raises(
        ValueError, match="Conflicting pricing aliases for anthropic/model"
    ):
        load_prices(path)


@pytest.mark.parametrize(
    "data",
    [
        {"version": 2, "models": PRICES},
        {"version": True, "models": PRICES},
        {"version": 1, "models": []},
        {"version": 1, "models": {"model": {"input": 1, "output": 2}}},
        {"version": 1, "models": {"provider/model": {"input": 1}}},
        {"version": 1, "models": {"provider/model": {"input": -1, "output": 2}}},
        {
            "version": 1,
            "models": {"provider/model": {"input": float("inf"), "output": 2}},
        },
        {"version": 1, "models": {"provider/model": {"input": True, "output": 2}}},
        {
            "version": 1,
            "models": {"provider/model": {"input": 1, "output": 2, "cache_reads": 3}},
        },
    ],
)
def test_invalid_prices_are_rejected(tmp_path, data):
    path = tmp_path / "prices.json"
    path.write_text(json.dumps(data))
    with pytest.raises(ValueError):
        load_prices(path)


def test_missing_engagement_does_not_report_zero_cost(tmp_path):
    with pytest.raises(ValueError, match="Engagement not found"):
        summarize_engagement(tmp_path, "missing")
