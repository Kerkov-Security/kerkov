"""Tests for TokenTracker."""

import unittest

from kerkov.context.token_tracker import TokenTracker


class RecordUsageTest(unittest.TestCase):
    def test_replaces_context_size_and_accumulates_spend(self) -> None:
        tracker = TokenTracker()

        tracker.record_usage(prompt_tokens=1200, completion_tokens=300)
        tracker.record_usage(prompt_tokens=700, completion_tokens=50)

        self.assertEqual(tracker.total_tokens, 750)
        self.assertEqual(tracker.cumulative_tokens, 2250)

    def test_defaults_completion_to_zero(self):
        tracker = TokenTracker()
        tracker.record_usage(prompt_tokens=500)
        self.assertEqual(tracker.total_tokens, 500)


class RecordCacheReadTest(unittest.TestCase):
    def test_first_read_sets_the_baseline(self):
        tracker = TokenTracker()

        self.assertEqual(tracker.record_cache_read("anthropic/m", 50_000), 0)

    def test_growing_reads_are_not_misses(self):
        tracker = TokenTracker()
        tracker.record_cache_read("anthropic/m", 50_000)

        self.assertEqual(tracker.record_cache_read("anthropic/m", 52_000), 0)

    def test_large_drop_on_the_same_model_is_reported(self):
        tracker = TokenTracker()
        tracker.record_cache_read("anthropic/m", 50_000)

        self.assertEqual(tracker.record_cache_read("anthropic/m", 4_000), 46_000)

    def test_drop_within_block_noise_is_ignored(self):
        tracker = TokenTracker()
        tracker.record_cache_read("openrouter/m", 50_000)

        self.assertEqual(tracker.record_cache_read("openrouter/m", 48_000), 0)

    def test_model_switch_starts_a_new_baseline(self):
        tracker = TokenTracker()
        tracker.record_cache_read("anthropic/a", 50_000)

        self.assertEqual(tracker.record_cache_read("anthropic/b", 20_000), 0)
        self.assertEqual(tracker.record_cache_read("anthropic/b", 0), 20_000)

    def test_forget_and_reset_drop_the_baseline(self):
        tracker = TokenTracker()
        tracker.record_cache_read("anthropic/m", 50_000)
        tracker.forget_cache_read()
        self.assertEqual(tracker.record_cache_read("anthropic/m", 0), 0)

        tracker.record_cache_read("anthropic/m", 50_000)
        tracker.reset()
        self.assertEqual(tracker.record_cache_read("anthropic/m", 0), 0)


class RecordSideSpendTest(unittest.TestCase):
    def test_adds_to_cumulative_without_changing_size(self):
        tracker = TokenTracker()
        tracker.record_usage(prompt_tokens=1200, completion_tokens=300)

        tracker.record_side_spend(prompt_tokens=700, completion_tokens=50)

        # Size is still what the last real completion reported.
        self.assertEqual(tracker.total_tokens, 1500)
        # Spend includes the side call.
        self.assertEqual(tracker.cumulative_tokens, 2250)

    def test_defaults_completion_to_zero(self):
        tracker = TokenTracker()
        tracker.record_side_spend(prompt_tokens=400)
        self.assertEqual(tracker.cumulative_tokens, 400)
        self.assertEqual(tracker.total_tokens, 0)


class ResetTest(unittest.TestCase):
    def test_clears_total(self):
        tracker = TokenTracker()
        tracker.record_usage(1000, 1000)

        tracker.reset()

        self.assertEqual(tracker.total_tokens, 0)

    def test_clears_cumulative(self):
        tracker = TokenTracker()
        tracker.record_usage(1000, 1000)
        tracker.record_side_spend(500)

        tracker.reset()

        self.assertEqual(tracker.cumulative_tokens, 0)


if __name__ == "__main__":
    unittest.main()
