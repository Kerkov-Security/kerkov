"""Tests for ContextCompactor."""

import asyncio
import re
import unittest
from copy import deepcopy
from unittest.mock import AsyncMock

from anthropic.types import ToolUseBlock

from kerkov.context.context_compactor import ContextCompactor
from kerkov.context.token_tracker import TokenTracker
from kerkov.core.tool_output import TOOL_OUTPUT_MARKER, deduplicate_history_metadata
from kerkov.models.basic_models import Message


def _run(coro):
    return asyncio.run(coro)


def _tracker_at(total: int) -> TokenTracker:
    tracker = TokenTracker()
    tracker.total_tokens = total
    return tracker


def _create_history(n: int) -> list:
    messages = [Message(role="system", content="system prompt")]
    for i in range(1, n):
        role = "user" if i % 2 == 1 else "assistant"
        messages.append(Message(role=role, content=f"message {i}"))
    return messages


def _summary(text: str = "earlier stuff", level: int = 1) -> Message:
    return Message(role="assistant", content=text, summary_level=level)


def _tool_message(content: str, artifact_ref=None) -> Message:
    return Message(
        role="tool", content=content, call_id="c1", artifact_ref=artifact_ref
    )


def _formatted_tool_message(output: str, artifact_ref=None, header=None) -> Message:
    """A tool message shaped the way `format_tool_result` writes them.

    `format_tool_result` itself is not imported here: it lives in
    `conversation_engine`, which drags the whole tool suite in. The shared
    marker is what the two sides actually agree on, and
    `conversation_engine_test` pins the real formatter to it.
    """
    head = header or "Tool 'nmap' execution result:\nStatus: Success"
    return _tool_message(
        f"{head}\n{TOOL_OUTPUT_MARKER}{output}", artifact_ref=artifact_ref
    )


def _make_compactor(tracker: TokenTracker, max_tokens: int = 1000) -> ContextCompactor:
    return ContextCompactor(
        token_tracker=tracker,
        max_context_tokens=max_tokens,
        threshold_pct=0.65,
        summary_reserve_tokens=200,
    )


class ShouldCompactTest(unittest.TestCase):
    def test_true_when_over_threshold(self):
        self.assertTrue(_make_compactor(_tracker_at(700)).should_compact())

    def test_false_when_under_threshold(self):
        self.assertFalse(_make_compactor(_tracker_at(300)).should_compact())

    def test_false_at_exact_threshold(self):
        # threshold is int(1000 * 0.65) = 650; 650 is NOT over.
        self.assertFalse(_make_compactor(_tracker_at(650)).should_compact())


class SelectMessagesToCompactTest(unittest.TestCase):
    def test_preserves_system_prompt_and_recent_turns(self):
        compactor = _make_compactor(_tracker_at(0))
        history = _create_history(12)

        result = compactor.select_messages_to_compact(history)

        self.assertEqual(result, (1, 6))

    def test_returns_none_when_not_enough_messages(self):
        compactor = _make_compactor(_tracker_at(0))
        for count in range(8):
            with self.subTest(count=count):
                history = _create_history(7)[:count]
                self.assertIsNone(compactor.select_messages_to_compact(history))

    def test_does_not_split_tool_call_group_at_boundary(self):
        compactor = _make_compactor(_tracker_at(0))
        history = [
            Message(role="system", content="sys"),
            Message(role="user", content="u1"),
            Message(role="assistant", content="a1"),
            Message(role="user", content="u2"),
            Message(role="assistant", content="a2-tc"),
            Message(role="tool", content="t1", call_id="c1"),
            Message(role="tool", content="t2", call_id="c2"),
            Message(role="tool", content="t3", call_id="c3"),
            Message(role="assistant", content="a3"),
            Message(role="user", content="u3"),
            Message(role="assistant", content="a4"),
            Message(role="user", content="u4"),
            Message(role="assistant", content="a5"),
        ]

        start, end = compactor.select_messages_to_compact(history)

        self.assertEqual(start, 1)
        self.assertEqual(end, 4)
        self.assertNotEqual(history[end].role, "tool")

    def test_walks_forward_when_walk_back_eliminates_range(self):
        compactor = _make_compactor(_tracker_at(0))
        history = [
            Message(role="system", content="sys"),
            Message(role="assistant", content="a1-tc"),
            Message(role="tool", content="t1", call_id="c1"),
            Message(role="assistant", content="a2"),
            Message(role="user", content="u1"),
            Message(role="assistant", content="a3"),
            Message(role="user", content="u2"),
            Message(role="assistant", content="a4"),
        ]

        start, end = compactor.select_messages_to_compact(history)

        # The group is kept intact from the other side: both halves compacted.
        self.assertEqual((start, end), (1, 3))
        self.assertNotEqual(history[end].role, "tool")

    def test_tool_heavy_recent_window_still_selects_a_range(self):
        compactor = _make_compactor(_tracker_at(0))
        roles = (
            ["system", "assistant", "assistant"]
            + ["tool"] * 7
            + ["assistant", "tool", "assistant", "tool"]
        )
        history = [
            Message(
                role=role,
                content="x" * 10,
                call_id="c" if role == "tool" else None,
                summary_level=1 if i == 1 else None,
            )
            for i, role in enumerate(roles)
        ]

        start, end = compactor.select_messages_to_compact(history)

        self.assertEqual((start, end), (2, 10))
        self.assertNotEqual(history[end].role, "tool")

    def test_returns_none_when_trailing_tool_run_reaches_end(self):
        compactor = _make_compactor(_tracker_at(0))
        # There is no safe boundary at all here: anything preserved after the
        # run would be a tool_result whose tool_use was compacted away.
        history = [Message(role="system", content="sys")] + [
            Message(role="tool", content=f"t{i}", call_id=f"c{i}") for i in range(8)
        ]

        self.assertIsNone(compactor.select_messages_to_compact(history))


class PreserveBoundaryTest(unittest.TestCase):
    def test_preserves_full_window_when_it_fits_the_budget(self):
        compactor = _make_compactor(_tracker_at(0))
        history = _create_history(12)

        self.assertEqual(compactor.preserve_boundary(history), 6)

    def test_oversized_message_shrinks_the_window_to_the_newest(self):
        compactor = _make_compactor(_tracker_at(0))
        history = _create_history(12)
        history[-1] = Message(
            role="tool",
            content="x" * (ContextCompactor.PRESERVE_RECENT_BYTES + 1),
            call_id="big",
        )

        self.assertEqual(compactor.preserve_boundary(history), len(history) - 1)

    def test_a_larger_window_keeps_more_recent_bytes(self):
        kept = {1000: 65_536, 200_000: 200_000, 2_000_000: 262_144}
        compactor = _make_compactor(_tracker_at(0))
        for window, expected in kept.items():
            compactor.update_limits(window)
            self.assertEqual(compactor.recent_bytes, expected)
            built = _make_compactor(_tracker_at(0), max_tokens=window)
            self.assertEqual(built.recent_bytes, expected)

    def test_oversized_message_is_evictable_one_turn_later(self):
        compactor = _make_compactor(_tracker_at(0))
        history = _create_history(12)
        huge = Message(
            role="tool",
            content="x" * (ContextCompactor.PRESERVE_RECENT_BYTES + 1),
            call_id="big",
        )
        history.append(huge)

        pinned = compactor.preserve_boundary(history)
        history.append(Message(role="assistant", content="next turn"))

        self.assertEqual(pinned, history.index(huge))
        self.assertGreater(compactor.preserve_boundary(history), history.index(huge))

    def test_newest_raw_blocks_spend_the_budget_but_stay_preserved(self):
        compactor = _make_compactor(_tracker_at(0))
        history = _create_history(12)
        history[-1] = Message(
            role="assistant",
            content="",
            raw_blocks=[
                ToolUseBlock(
                    type="tool_use",
                    id="write1",
                    name="write",
                    input={"content": "x" * 100_000},
                )
            ],
        )

        self.assertEqual(compactor.preserve_boundary(history), len(history) - 1)


class CompactTest(unittest.TestCase):
    def test_compacts_oversized_result_in_short_history(self):
        compactor = _make_compactor(_tracker_at(900))
        for previous in (Message(role="user", content="Read artifact#42"), _summary()):
            with self.subTest(after_summary=previous.summary_level is not None):
                history = [
                    Message(role="system", content="sys"),
                    previous,
                    Message(
                        role="assistant",
                        content="",
                        raw_blocks=[
                            {
                                "type": "tool_use",
                                "id": "c1",
                                "name": "recall",
                                "input": {"query": "artifact#42", "full": True},
                            }
                        ],
                    ),
                    _formatted_tool_message("x" * 300_000, artifact_ref=42),
                    Message(role="assistant", content="I have read the artifact."),
                ]
                summarize = AsyncMock(return_value="Read the artifact.")

                updated = _run(compactor.compact(history, summarize))

                self.assertIsNotNone(updated)
                self.assertEqual(updated[0], history[0])
                self.assertEqual(updated[-1], history[-1])
                self.assertNotIn(history[2], updated)
                self.assertNotIn(history[3], updated)
                self.assertIn("artifact#42", updated[-2].content)
                self.assertNotIn("x" * 1000, summarize.await_args.args[0])
                if previous.summary_level is not None:
                    self.assertEqual(updated[1], previous)
                    self.assertNotIn(previous.content, summarize.await_args.args[0])

    def test_compacts_large_replay_blocks_with_their_completed_tool_results(self):
        compactor = _make_compactor(_tracker_at(900))
        # UTF-8 bytes exceed the budget even though the character count does not.
        payload = "漢" * 30_000
        tool_use = {
            "type": "tool_use",
            "id": "c1",
            "name": "write",
            "input": {"file_path": "report.txt", "content": payload},
        }
        for provider, raw_blocks in (
            ("anthropic_dict", [tool_use]),
            ("anthropic_sdk", [ToolUseBlock(**tool_use)]),
            (
                "openai",
                [
                    {
                        "role": "assistant",
                        "tool_calls": [
                            {
                                "id": "c1",
                                "type": "function",
                                "function": {
                                    "name": "write",
                                    "arguments": '{"content":"' + payload + '"}',
                                },
                            }
                        ],
                    }
                ],
            ),
        ):
            with self.subTest(provider=provider):
                history = _create_history(7) + [
                    Message(role="assistant", content="", raw_blocks=raw_blocks),
                    _tool_message("Wrote report.txt"),
                    Message(role="assistant", content="Finished writing the file."),
                ]

                updated = _run(compactor.compact(history, AsyncMock(return_value="s")))

                self.assertIsNotNone(updated)
                self.assertEqual(updated[-1], history[-1])
                self.assertEqual(len(updated), 3)
                self.assertFalse(any(message.raw_blocks for message in updated))
                self.assertFalse(any(message.role == "tool" for message in updated))

    def test_keeps_newest_tool_exchange_until_the_model_reads_it(self):
        compactor = _make_compactor(_tracker_at(900))
        for large_input in (False, True):
            with self.subTest(large_input=large_input):
                history = [
                    Message(role="system", content="sys"),
                    _summary(),
                    Message(
                        role="assistant",
                        content="",
                        raw_blocks=[
                            {
                                "type": "tool_use",
                                "id": f"c{i}",
                                "name": "echo",
                                "input": {
                                    "text": "x" * 100_000 if large_input else "hi"
                                },
                            }
                            for i in range(2)
                        ],
                    ),
                    Message(
                        role="tool",
                        content="done" if large_input else "x" * 100_000,
                        call_id="c0",
                    ),
                    Message(role="tool", content="done", call_id="c1"),
                ]
                summarize = AsyncMock(return_value="Earlier tool exchange.")

                self.assertIsNone(_run(compactor.compact(history, summarize)))
                summarize.assert_not_called()

                history.append(Message(role="assistant", content="Read both results."))
                updated = _run(compactor.compact(history, summarize))

                self.assertIsNotNone(updated)
                self.assertEqual(updated[:2], history[:2])
                self.assertEqual(updated[-1], history[-1])
                self.assertEqual(len(updated), 4)

    def test_counts_large_arguments_before_a_long_result_run(self):
        compactor = _make_compactor(_tracker_at(900))
        count = ContextCompactor.PRESERVE_RECENT_TURNS + 1
        history = _create_history(7) + [
            Message(
                role="assistant",
                content="",
                raw_blocks=[
                    ToolUseBlock(
                        type="tool_use",
                        id=f"c{i}",
                        name="echo",
                        input={"text": "x" * 100_000 if i == 0 else "hi"},
                    )
                    for i in range(count)
                ],
            ),
            *[
                Message(role="tool", content="done", call_id=f"c{i}")
                for i in range(count)
            ],
            Message(role="assistant", content="Read all the results."),
        ]

        updated = _run(compactor.compact(history, AsyncMock(return_value="s")))

        self.assertIsNotNone(updated)
        self.assertEqual(len(updated), 3)
        self.assertEqual(updated[-1], history[-1])
        self.assertFalse(any(message.raw_blocks for message in updated))

    def test_summarizes_only_older_turns_without_mutating_history(self) -> None:
        compactor = _make_compactor(_tracker_at(900))
        history = _create_history(10)
        originals = list(history)
        snapshot = deepcopy(history)
        summarize_fn = AsyncMock(return_value="Summary of earlier conversation")

        updated = _run(compactor.compact(history, summarize_fn))

        self.assertIsNotNone(updated)
        self.assertEqual(updated[0], snapshot[0])
        self.assertEqual(updated[1].summary_level, 1)
        self.assertIn("[CONTEXT SUMMARY", updated[1].content)
        self.assertIn("Summary of earlier conversation", updated[1].content)
        self.assertEqual(updated[2:], snapshot[-6:])
        self.assertEqual(history, snapshot)
        for message, original in zip(history, originals, strict=True):
            self.assertIs(message, original)

    def test_returns_none_when_not_enough_messages(self):
        compactor = _make_compactor(_tracker_at(0))
        history = _create_history(5)
        summarize_fn = AsyncMock()

        result = _run(compactor.compact(history, summarize_fn))

        self.assertIsNone(result)
        summarize_fn.assert_not_called()


class ChunkedSummarizationTest(unittest.TestCase):
    """A large range is summarized in budgeted chunks merged into one summary."""

    def _compactor(self, chunk_bytes: int) -> ContextCompactor:
        compactor = _make_compactor(_tracker_at(900))
        compactor.SUMMARIZE_CHUNK_BYTES = chunk_bytes
        return compactor

    def test_split_respects_the_budget_and_keeps_tool_results_with_their_call(self):
        compactor = self._compactor(20)
        messages = [
            Message(role="user", content="u" * 10),
            Message(role="assistant", content="a" * 8),
            _tool_message("t" * 15),
            _tool_message("t" * 15),
            Message(role="assistant", content="b" * 30),
            Message(role="user", content="c" * 5),
        ]

        chunks = compactor.split_into_chunks(messages)

        self.assertEqual([len(chunk) for chunk in chunks], [4, 1, 1])
        self.assertTrue(all(chunk[0].role != "tool" for chunk in chunks))
        self.assertEqual([m for chunk in chunks for m in chunk], messages)

    def test_range_within_budget_is_one_request(self):
        summarize = AsyncMock(return_value="S")

        _run(self._compactor(1 << 20).compact(_create_history(14), summarize))

        self.assertEqual(summarize.await_count, 1)

    def test_chunks_are_summarized_separately_then_merged(self):
        history = _create_history(14)
        for index, message in enumerate(history[1:8], start=1):
            message.content = f"M{index} artifact#{index} " + "x" * 40
        prompts = []

        async def summarize(prompt):
            prompts.append(prompt)
            if prompt.startswith("Merge"):
                return "MERGED"
            return f"PART{len(prompts)}"

        updated = _run(self._compactor(120).compact(history, summarize))

        summaries = [m for m in updated if m.summary_level is not None]
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0].summary_level, 1)
        self.assertIn("MERGED", summaries[0].content)
        for ref in range(1, 8):
            self.assertIn(f"artifact#{ref}", summaries[0].content)
        chunk_prompts = [p for p in prompts if not p.startswith("Merge")]
        self.assertGreater(len(chunk_prompts), 1)
        self.assertTrue(all("M1 " not in p for p in chunk_prompts[1:]))
        merge_prompts = [p for p in prompts if p.startswith("Merge")]
        self.assertEqual(len(merge_prompts), 1)
        for index in range(1, len(chunk_prompts) + 1):
            self.assertIn(f"PART{index}", merge_prompts[0])

    def test_many_chunks_merge_in_bounded_rounds(self):
        history = _create_history(16)
        for message in history[1:10]:
            message.content = "x" * 50
        merge_sizes = []

        async def summarize(prompt):
            if prompt.startswith("Merge"):
                merge_sizes.append(prompt.count("[SUMMARY "))
                return "MERGED"
            return "PART"

        compactor = self._compactor(50)
        compactor.MAX_SUMMARIES_PER_MERGE = 3
        updated = _run(compactor.compact(history, summarize))

        self.assertEqual(merge_sizes, [3, 3, 3, 3])
        self.assertEqual(len([m for m in updated if m.summary_level]), 1)


class SummaryExclusionTest(unittest.TestCase):
    """Summaries are marked and skipped, so they are never re-summarized."""

    def test_workflow_summary_stays_context_only(self):
        history = _create_history(10)
        for message in history[1:4]:
            message.context_only = True
        updated = _run(
            _make_compactor(_tracker_at(900)).compact(
                history, AsyncMock(return_value="workflow evidence")
            )
        )
        self.assertTrue(updated[1].context_only)

    def test_mixed_visibility_is_summarized_separately_with_its_own_artifacts(self):
        history = _create_history(10)
        history[1].content = "HIDDEN-WORKFLOW artifact#11"
        history[1].context_only = True
        history[2].content = "VISIBLE-CHAT artifact#22"
        summarize = AsyncMock(
            side_effect=lambda prompt: (
                "HIDDEN-WORKFLOW" if "HIDDEN-WORKFLOW" in prompt else "VISIBLE-CHAT"
            )
        )
        result = _run(_make_compactor(_tracker_at(900)).compact(history, summarize))
        summaries = [message for message in result if message.summary_level]
        self.assertEqual(len(summaries), 2)
        hidden = next(message for message in summaries if message.context_only)
        visible = next(message for message in summaries if not message.context_only)
        self.assertIn("artifact#11", hidden.content)
        self.assertNotIn("artifact#22", hidden.content)
        self.assertIn("artifact#22", visible.content)
        self.assertNotIn("HIDDEN-WORKFLOW", visible.content)
        self.assertNotIn("artifact#11", visible.content)
        for call in summarize.await_args_list:
            self.assertFalse(
                "HIDDEN-WORKFLOW" in call.args[0] and "VISIBLE-CHAT" in call.args[0]
            )

    def test_range_starts_after_leading_summaries(self):
        compactor = _make_compactor(_tracker_at(0))
        history = [Message(role="system", content="sys"), _summary(), _summary()]
        history += [
            Message(role="user" if i % 2 else "assistant", content=f"m{i}")
            for i in range(10)
        ]

        start, end = compactor.select_messages_to_compact(history)

        self.assertEqual(start, 3)
        self.assertTrue(all(m.summary_level is None for m in history[start:end]))

    def test_returns_none_when_only_summaries_remain(self):
        compactor = _make_compactor(_tracker_at(0))
        history = [Message(role="system", content="sys")] + [
            _summary() for _ in range(3)
        ]
        history += [Message(role="user", content=f"m{i}") for i in range(6)]

        self.assertIsNone(compactor.select_messages_to_compact(history))

    def test_second_compaction_does_not_re_summarize_the_first_summary(self):
        compactor = _make_compactor(_tracker_at(900))
        history = _create_history(14)

        first_fn = AsyncMock(return_value="FIRST-SUMMARY-TEXT")
        history = _run(compactor.compact(history, first_fn))
        history += [Message(role="user", content=f"later {i}") for i in range(8)]

        second_fn = AsyncMock(return_value="SECOND-SUMMARY-TEXT")
        _run(compactor.compact(history, second_fn))

        second_prompt = second_fn.await_args.args[0]
        self.assertNotIn("FIRST-SUMMARY-TEXT", second_prompt)


class EvictToolResultsTest(unittest.TestCase):
    def test_artifact_backed_result_becomes_a_bare_reference(self):
        compactor = _make_compactor(_tracker_at(0))

        evicted, reclaimed = compactor.evict_tool_results(
            [_tool_message("x" * 20_000, artifact_ref=42)]
        )

        self.assertIn("artifact#42", evicted[0].content)
        self.assertNotIn("xxxx", evicted[0].content)
        self.assertGreater(reclaimed, 19_000)

    def test_result_without_an_artifact_becomes_a_head_tail_clip(self):
        compactor = _make_compactor(_tracker_at(0))

        evicted, _ = compactor.evict_tool_results(
            [_tool_message("HEAD" + "x" * 20_000 + "TAIL")]
        )

        content = evicted[0].content
        self.assertNotIn("artifact#", content)
        self.assertIn("HEAD", content)
        self.assertIn("TAIL", content)
        self.assertIn("characters elided", content)

    def test_small_tool_result_is_left_alone(self):
        compactor = _make_compactor(_tracker_at(0))
        message = _tool_message("small output", artifact_ref=7)

        evicted, reclaimed = compactor.evict_tool_results([message])

        self.assertEqual(evicted[0].content, "small output")
        self.assertEqual(reclaimed, 0)

    def test_non_tool_messages_are_untouched(self):
        compactor = _make_compactor(_tracker_at(0))
        reasoning = Message(role="assistant", content="y" * 20_000)

        evicted, reclaimed = compactor.evict_tool_results([reasoning])

        self.assertEqual(evicted[0].content, reasoning.content)
        self.assertEqual(reclaimed, 0)

    def test_does_not_mutate_the_input_messages(self):
        compactor = _make_compactor(_tracker_at(0))
        message = _tool_message("x" * 20_000, artifact_ref=1)

        compactor.evict_tool_results([message])

        self.assertEqual(len(message.content), 20_000)

    def test_keeps_status_error_and_metadata_beside_the_handle(self):
        compactor = _make_compactor(_tracker_at(0))
        header = (
            "Tool 'nmap' execution result:\nStatus: Failed\n"
            "Error: connection refused\nMetadata: {'exit_code': 1}"
        )
        message = _formatted_tool_message("x" * 20_000, artifact_ref=42, header=header)

        evicted, _ = compactor.evict_tool_results([message])

        content = evicted[0].content
        self.assertIn("Tool 'nmap'", content)
        self.assertIn("Status: Failed", content)
        self.assertIn("Error: connection refused", content)
        self.assertIn("'exit_code': 1", content)
        self.assertIn("artifact#42", content)
        self.assertNotIn("xxxx", content)

    def test_floor_is_measured_against_the_output_not_the_whole_message(self):
        # A metadata-heavy result with a short output has nothing worth
        # evicting; replacing its output would only add boilerplate.
        compactor = _make_compactor(_tracker_at(0))
        header = "Tool 'http' execution result:\nStatus: Success\nMetadata: " + (
            "m" * 5_000
        )
        message = _formatted_tool_message("short body", artifact_ref=3, header=header)

        evicted, reclaimed = compactor.evict_tool_results([message])

        self.assertEqual(evicted[0].content, message.content)
        self.assertEqual(reclaimed, 0)

    def test_compact_evicts_the_blob_but_keeps_the_reasoning(self):
        compactor = _make_compactor(_tracker_at(900))
        history = [
            Message(role="system", content="sys"),
            Message(role="user", content="scan it"),
            Message(role="assistant", content="REASONING-ABOUT-THE-SCAN"),
            _tool_message("BLOBBLOB" * 3_000, artifact_ref=9),
            Message(role="assistant", content="a2"),
        ] + [Message(role="user", content=f"m{i}") for i in range(6)]

        summarize_fn = AsyncMock(return_value="summary")
        _run(compactor.compact(history, summarize_fn))

        prompt = summarize_fn.await_args.args[0]
        self.assertIn("REASONING-ABOUT-THE-SCAN", prompt)
        self.assertNotIn("BLOBBLOB", prompt)
        self.assertIn("artifact#9", prompt)


class ArtifactIndexTest(unittest.TestCase):
    """The summary must carry every handle even when the model drops it."""

    def _history_with(self, *messages):
        return (
            [Message(role="system", content="sys"), Message(role="user", content="go")]
            + list(messages)
            + [Message(role="user", content=f"m{i}") for i in range(6)]
        )

    def test_handles_survive_a_summary_that_omits_them(self):
        compactor = _make_compactor(_tracker_at(900))
        history = self._history_with(
            _formatted_tool_message("B" * 4_000, artifact_ref=9),
            _formatted_tool_message("B" * 4_000, artifact_ref=11),
        )

        result = _run(compactor.compact(history, AsyncMock(return_value="summary")))

        self.assertIn("artifact#9", result[1].content)
        self.assertIn("artifact#11", result[1].content)

    def test_report_evidence_survives_body_eviction_and_summary(self):
        compactor = _make_compactor(_tracker_at(900))
        report = {"findings": "See artifact#7", "next_steps": "x" * 1300}
        body = (
            f"### Notes\nFINDINGS:\nSee artifact#7\nNEXT STEPS:\n{report['next_steps']}"
        )
        metadata = deduplicate_history_metadata(
            "agent_wait", {"reports": [report]}, body
        )
        self.assertNotIn("next_steps", metadata["reports"][0])
        message = _formatted_tool_message(
            body, artifact_ref=8, header=f"Metadata: {metadata}"
        )

        result = _run(
            compactor.compact(
                self._history_with(message), AsyncMock(return_value="summary")
            )
        )

        self.assertIn("artifact#7", result[1].content)
        self.assertIn("artifact#8", result[1].content)

    def test_collects_handles_written_inline_as_well_as_stamped(self):
        compactor = _make_compactor(_tracker_at(0))
        messages = [
            _tool_message("clipped output", artifact_ref=17),
            _tool_message("clipped into artifact#7", artifact_ref=7),
            Message(role="assistant", content="compare artifact#7 with artifact#4"),
        ]

        self.assertEqual(compactor.collect_artifact_refs(messages), [4, 7, 17])

    def test_index_is_bounded_and_keeps_the_newest_handles(self):
        compactor = _make_compactor(_tracker_at(0))
        refs = list(range(1, compactor.MAX_INDEXED_ARTIFACTS + 6))

        index = compactor.build_artifact_index(refs)

        kept = [int(ref) for ref in re.findall(r"artifact#(\d+)", index)]
        self.assertEqual(kept, refs[5:])
        self.assertIn("5 older handles omitted", index)

    def test_index_is_empty_without_artifacts(self):
        compactor = _make_compactor(_tracker_at(0))

        self.assertEqual(compactor.build_artifact_index([]), "")

    def test_rollup_carries_the_handles_of_the_summaries_it_merges(self):
        compactor = _make_compactor(_tracker_at(0))
        history = (
            [Message(role="system", content="sys")]
            + [_summary(f"s{i} mentions artifact#{i}") for i in range(5)]
            + [Message(role="user", content=f"m{i}") for i in range(6)]
        )

        result = _run(compactor.roll_up_summaries(history, AsyncMock(return_value="M")))

        for i in range(5):
            self.assertIn(f"artifact#{i}", result[1].content)


class RollUpSummariesTest(unittest.TestCase):
    def _history_with(self, summaries):
        return (
            [Message(role="system", content="sys")]
            + summaries
            + [Message(role="user", content=f"m{i}") for i in range(6)]
        )

    def test_returns_none_below_the_cap(self):
        compactor = _make_compactor(_tracker_at(0))
        history = self._history_with([_summary(f"s{i}") for i in range(4)])

        result = _run(compactor.roll_up_summaries(history, AsyncMock()))

        self.assertIsNone(result)

    def test_workflow_rollup_stays_context_only(self):
        summaries = [_summary(f"workflow {i}") for i in range(5)]
        for summary in summaries:
            summary.context_only = True
        result = _run(
            _make_compactor(_tracker_at(0)).roll_up_summaries(
                self._history_with(summaries),
                AsyncMock(return_value="workflow evidence"),
            )
        )
        self.assertTrue(result[1].context_only)

    def test_mixed_rollup_preserves_both_visibilities_at_each_level(self):
        for level in (1, 2):
            with self.subTest(level=level):
                summaries = [_summary(f"s{i} artifact#{i}", level) for i in range(6)]
                for summary in summaries[::2]:
                    summary.context_only = True
                merge = AsyncMock(side_effect=lambda prompt: prompt)
                result = _run(
                    _make_compactor(_tracker_at(0)).roll_up_summaries(
                        self._history_with(summaries), merge
                    )
                )
                merged = [message for message in result if message.summary_level]
                self.assertEqual(len(merged), 2)
                for message in merged:
                    for i in range(6):
                        self.assertEqual(
                            f"artifact#{i}" in message.content,
                            message.context_only == (i % 2 == 0),
                        )

    def test_merges_level_one_summaries_past_the_cap(self):
        compactor = _make_compactor(_tracker_at(0))
        history = self._history_with([_summary(f"s{i}") for i in range(5)])

        merge_fn = AsyncMock(return_value="MERGED")
        result = _run(compactor.roll_up_summaries(history, merge_fn))

        summaries = [m for m in result if m.summary_level is not None]
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0].summary_level, 2)
        self.assertIn("MERGED", summaries[0].content)
        self.assertEqual(result[0].role, "system")

    def test_rollup_prompt_carries_every_summary(self):
        compactor = _make_compactor(_tracker_at(0))
        history = self._history_with([_summary(f"S{i}-TEXT") for i in range(5)])

        merge_fn = AsyncMock(return_value="MERGED")
        _run(compactor.roll_up_summaries(history, merge_fn))

        prompt = merge_fn.await_args.args[0]
        for i in range(5):
            self.assertIn(f"S{i}-TEXT", prompt)

    def test_level_two_summaries_are_left_alone_below_their_own_cap(self):
        compactor = _make_compactor(_tracker_at(0))
        history = self._history_with([_summary(f"s{i}", level=2) for i in range(4)])

        merge_fn = AsyncMock()
        result = _run(compactor.roll_up_summaries(history, merge_fn))

        self.assertIsNone(result)
        merge_fn.assert_not_called()

    def test_level_two_summaries_merge_once_they_pass_their_own_cap(self):
        compactor = _make_compactor(_tracker_at(0))
        history = self._history_with(
            [_summary(f"S{i}-TEXT", level=2) for i in range(5)]
        )

        merge_fn = AsyncMock(return_value="MERGED")
        result = _run(compactor.roll_up_summaries(history, merge_fn))

        summaries = [m for m in result if m.summary_level is not None]
        self.assertEqual([m.summary_level for m in summaries], [2])
        for i in range(5):
            self.assertIn(f"S{i}-TEXT", merge_fn.await_args.args[0])

    def test_summary_block_stays_bounded_over_many_mixed_compactions(self):
        # Without a cap on the rolled-up run the block grows by a level-2 every
        # couple of compactions, and since it is excluded from every compactable
        # range it eventually fills the context with nothing left to compact.
        compactor = _make_compactor(_tracker_at(900))
        history = [Message(role="system", content="sys")] + [
            Message(role="user", content=f"m{i}") for i in range(10)
        ]
        cap = compactor.MAX_SUMMARIES_BEFORE_ROLLUP + compactor.MAX_ROLLED_UP_SUMMARIES

        for turn in range(40):
            compacted = _run(compactor.compact(history, AsyncMock(return_value="s")))
            self.assertIsNotNone(compacted)
            history = compacted + [
                Message(role="user", content=f"t{turn}", context_only=turn % 2 == 0),
                Message(
                    role="assistant", content=f"r{turn}", context_only=turn % 2 == 0
                ),
            ]
            block = compactor.first_compactable_index(history) - 1
            self.assertGreater(block, 0)
            self.assertLessEqual(block, cap)

    def test_rollup_leaves_existing_level_two_summaries_in_place(self):
        compactor = _make_compactor(_tracker_at(0))
        history = self._history_with(
            [_summary("OLD-ROLLUP", level=2)] + [_summary(f"s{i}") for i in range(4)]
        )

        result = _run(compactor.roll_up_summaries(history, AsyncMock(return_value="M")))

        summaries = [m for m in result if m.summary_level is not None]
        self.assertEqual([m.summary_level for m in summaries], [2, 2])
        self.assertIn("OLD-ROLLUP", summaries[0].content)

    def test_compact_rolls_up_once_the_block_outgrows_the_cap(self):
        compactor = _make_compactor(_tracker_at(900))
        history = (
            [Message(role="system", content="sys")]
            + [_summary(f"s{i}") for i in range(4)]
            + [Message(role="user", content=f"m{i}") for i in range(10)]
        )

        result = _run(compactor.compact(history, AsyncMock(return_value="text")))

        summaries = [m for m in result if m.summary_level is not None]
        self.assertEqual([m.summary_level for m in summaries], [2])


class UsageReactivityTest(unittest.TestCase):
    """Compaction stays keyed to authoritative usage — no byte/char estimator."""

    def test_should_compact_follows_the_tracker(self):
        tracker = TokenTracker()
        compactor = _make_compactor(tracker)

        self.assertFalse(compactor.should_compact())
        tracker.record_usage(prompt_tokens=900)
        self.assertTrue(compactor.should_compact())


class UsagePctTest(unittest.TestCase):
    def test_returns_fraction_of_context_used(self):
        compactor = _make_compactor(_tracker_at(500), max_tokens=1000)
        self.assertAlmostEqual(compactor.usage_pct(), 0.5)

    def test_returns_zero_when_empty(self):
        compactor = _make_compactor(_tracker_at(0))
        self.assertEqual(compactor.usage_pct(), 0.0)

    def test_returns_zero_when_max_tokens_is_zero(self):
        compactor = ContextCompactor(
            token_tracker=_tracker_at(100),
            max_context_tokens=0,
            threshold_pct=0.65,
            summary_reserve_tokens=200,
        )
        self.assertEqual(compactor.usage_pct(), 0.0)


class UpdateLimitsTest(unittest.TestCase):
    def test_updates_max_and_recomputes_threshold(self):
        compactor = _make_compactor(_tracker_at(0))

        compactor.update_limits(2000)

        self.assertEqual(compactor.max_tokens, 2000)
        self.assertEqual(compactor.threshold, 1300)

    def test_should_compact_reflects_new_limits(self):
        compactor = _make_compactor(_tracker_at(700))
        self.assertTrue(compactor.should_compact())

        compactor.update_limits(2000)

        self.assertFalse(compactor.should_compact())


class BuildSummarizationPromptTest(unittest.TestCase):
    def test_includes_message_content(self):
        compactor = _make_compactor(_tracker_at(0))
        messages = [
            Message(role="user", content="scan the target"),
            Message(role="assistant", content="running nmap"),
        ]

        prompt = compactor.build_summarization_prompt(messages)

        self.assertIn("scan the target", prompt)
        self.assertIn("running nmap", prompt)
        self.assertIn("[USER]", prompt)
        self.assertIn("[ASSISTANT]", prompt)
        self.assertIn("STRUCTURED SUMMARY:", prompt)

    def test_default_prompt_keeps_exhaustive_preservation_mandate(self):
        compactor = _make_compactor(_tracker_at(0))
        prompt = compactor.build_summarization_prompt(
            [Message(role="user", content="x")]
        )
        self.assertIn("YOU MUST PRESERVE", prompt)
        self.assertNotIn("findings ledger", prompt)

    def test_ledger_active_softens_prompt_and_mentions_ledger(self):
        compactor = ContextCompactor(
            token_tracker=_tracker_at(0),
            max_context_tokens=1000,
            threshold_pct=0.65,
            summary_reserve_tokens=200,
            ledger_active=True,
        )
        prompt = compactor.build_summarization_prompt(
            [Message(role="user", content="x")]
        )
        self.assertNotIn("YOU MUST PRESERVE", prompt)
        self.assertIn("findings ledger", prompt)


if __name__ == "__main__":
    unittest.main()
