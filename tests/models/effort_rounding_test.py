"""Parsing and rounding of the provider-neutral reasoning effort."""

import pytest

from kerkov.models.reasoning_effort import (
    ReasoningEffort,
    nearest_effort,
    parse_reasoning_effort,
)

LOW, MEDIUM, HIGH, XHIGH, MAX = ReasoningEffort


def test_parses_any_case_and_surrounding_space() -> None:
    assert parse_reasoning_effort(" XHigh ") is XHIGH


@pytest.mark.parametrize("value", ["", "off", "none", "extreme"])
def test_unknown_levels_are_rejected_with_the_valid_ones(value) -> None:
    with pytest.raises(ValueError, match="low, medium, high, xhigh, max"):
        parse_reasoning_effort(value)


@pytest.mark.parametrize(
    ("requested", "supported", "expected"),
    [
        (HIGH, tuple(ReasoningEffort), HIGH),
        (XHIGH, (LOW, MEDIUM, HIGH), HIGH),
        (MAX, (LOW, MEDIUM, HIGH), HIGH),
        (XHIGH, (LOW, MEDIUM, HIGH, MAX), HIGH),
        (MEDIUM, (MAX, HIGH, LOW), HIGH),
        (LOW, (HIGH,), HIGH),
        (HIGH, (MEDIUM, XHIGH), MEDIUM),
        (MEDIUM, (), None),
    ],
)
def test_rounds_to_the_nearest_supported_level(requested, supported, expected) -> None:
    assert nearest_effort(requested, supported) is expected
