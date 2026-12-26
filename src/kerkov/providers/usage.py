"""Normalize optional token counters reported by completion APIs."""

from typing import Optional

from kerkov.models.basic_models import TokenUsage


def _token_count(value: object) -> Optional[int]:
    """Accept whole, non-negative counts without guessing or rounding."""
    if isinstance(value, str) and value.strip().isdecimal():
        try:
            return int(value)
        except ValueError:
            return None
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return value if type(value) is int and value >= 0 else None


def parse_token_usage(
    *,
    prompt: object,
    completion: object,
    total: object = None,
    cache_read: object = None,
    cache_creation: object = None,
) -> Optional[TokenUsage]:
    """Keep usable counters without billing a partial sum as a total."""
    inputs = _token_count(prompt)
    outputs = _token_count(completion)
    reported_total = _token_count(total)
    if inputs is None and outputs is None and reported_total is None:
        return None
    if reported_total is None and (
        (inputs is None and prompt is not None)
        or (outputs is None and completion is not None)
    ):
        return None
    cached = _token_count(cache_read)
    return TokenUsage(
        prompt_tokens=inputs or 0,
        completion_tokens=outputs or 0,
        total_tokens=reported_total or (inputs or 0) + (outputs or 0),
        cache_read_tokens=cached or 0,
        cache_creation_tokens=_token_count(cache_creation) or 0,
        cache_reported=cached is not None,
    )
