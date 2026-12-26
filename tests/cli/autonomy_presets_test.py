"""Retired autonomy levels keep the meaning older settings gave them."""

import pytest

from kerkov.core.session.approval_mode_manager import ApprovalMode
from kerkov.core.session.autonomy_presets import (
    AutonomyLevel,
    parse_autonomy_level,
    preset_for,
)
from kerkov.core.session.verbosity_manager import Verbosity


@pytest.mark.parametrize(
    ("level", "verbosity", "approval"),
    [
        (1, Verbosity.DETAILED, ApprovalMode.STRICT),
        (2, Verbosity.NORMAL, ApprovalMode.NORMAL),
        (3, Verbosity.QUIET, ApprovalMode.PERMISSIVE),
        (4, Verbosity.QUIET, ApprovalMode.YOLO),
    ],
)
def test_a_level_maps_to_verbosity_and_approval(level, verbosity, approval):
    assert preset_for(AutonomyLevel(level)) == (verbosity, approval)


@pytest.mark.parametrize("value", ["3", "aggressive", " Aggressive "])
def test_levels_parse_by_number_or_name(value):
    assert parse_autonomy_level(value) is AutonomyLevel.AGGRESSIVE


@pytest.mark.parametrize("value", ["", "0", "5", "quiet"])
def test_unknown_levels_are_refused(value):
    assert parse_autonomy_level(value) is None
