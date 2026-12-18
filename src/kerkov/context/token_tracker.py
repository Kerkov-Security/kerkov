"""Provider-reported context size, cumulative usage and prompt cache reads."""

from dataclasses import dataclass
from typing import Optional, Tuple

from kerkov.models.basic_models import TokenUsage

# Automatic prefix caches (OpenAI-compatible APIs) read in coarse blocks, so a
# read can shrink by a block or two without the prefix having changed.
MIN_REPORTED_CACHE_DROP = 2048


@dataclass(frozen=True)
class TokenSnapshot:
    """Display values for one conversation or agent, excluding descendants."""

    context_tokens: Optional[int]
    session_tokens: int
    complete: bool


def format_session_tokens(tokens: int, complete: bool) -> str:
    if complete:
        return f"{tokens:,}"
    return f"{tokens:,} (partial)" if tokens else "unknown"


class TokenTracker:
    """Track one conversation's usage separately from its compaction threshold."""

    def __init__(self) -> None:
        self.total_tokens: int = 0
        self.cumulative_tokens: int = 0
        self.complete = True
        self._display_context: Optional[int] = None
        self._cache_baseline: Optional[Tuple[str, int]] = None

    def snapshot(self) -> TokenSnapshot:
        return TokenSnapshot(
            self._display_context, self.cumulative_tokens, self.complete
        )

    def restore(self, saved: TokenSnapshot) -> None:
        """Show saved context without using an old model's count for compaction."""
        self.reset()
        self.cumulative_tokens = saved.session_tokens
        self.complete = saved.complete
        self._display_context = saved.context_tokens

    def invalidate_context(self) -> None:
        """Hide a stale context size until the next measured completion."""
        self._display_context = None

    def record_call(self, usage: Optional[TokenUsage]) -> None:
        """Count every provider request, including summaries and interrupted calls."""
        if usage is None:
            self.complete = False
            return
        self.record_side_spend(
            usage.total_tokens or usage.prompt_tokens + usage.completion_tokens
        )

    def update_context(self, prompt_tokens: int, completion_tokens: int = 0) -> None:
        """Only accepted conversation completions determine the context size."""
        # A cache hit can report only output. Keep the last compaction baseline.
        if not prompt_tokens:
            self.invalidate_context()
            return
        self.total_tokens = prompt_tokens + completion_tokens
        self._display_context = self.total_tokens

    def record_usage(self, prompt_tokens: int, completion_tokens: int = 0) -> None:
        """Record the spend and context size of a single accepted completion."""
        self.update_context(prompt_tokens, completion_tokens)
        self.record_side_spend(prompt_tokens, completion_tokens)

    def record_side_spend(self, prompt_tokens: int, completion_tokens: int = 0) -> None:
        """Bill tokens for a call that does not change context size.

        A summarizer or rollup request re-sends a slice of history and is paid
        for, but its prompt is not the size of the ongoing conversation — so it
        adds to spend without touching `total_tokens`, which drives compaction.
        """
        self.cumulative_tokens += prompt_tokens + completion_tokens

    def record_cache_read(self, model_key: str, cache_read_tokens: int) -> int:
        """Remember this call's cache read; return how far it fell, or 0.

        Only calls to the same model compare: a switch starts a new cache.
        """
        previous = self._cache_baseline
        self._cache_baseline = (model_key, cache_read_tokens)
        if previous is None or previous[0] != model_key:
            return 0
        drop = previous[1] - cache_read_tokens
        return drop if drop >= MIN_REPORTED_CACHE_DROP else 0

    def forget_cache_read(self) -> None:
        """Drop the baseline after a deliberate history rewrite such as compaction."""
        self._cache_baseline = None

    def reset(self) -> None:
        """Zero both totals for a fresh conversation."""
        self.total_tokens = 0
        self.cumulative_tokens = 0
        self.complete = True
        self._display_context = None
        self._cache_baseline = None
