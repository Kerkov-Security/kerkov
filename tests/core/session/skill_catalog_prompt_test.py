"""The system prompt's skill catalog changes only when the catalog does."""

import pytest

from kerkov.core.session.modes import PURPLE_MODE, Mode
from kerkov.core.session.system_prompt import build_system_prompt, sync_skill_catalog
from kerkov.core.session.verbosity_manager import Verbosity
from kerkov.models.basic_models import Message

ONE = "SKILLS CATALOG:\n\nAvailable skills:\n- one: First"
TWO = ONE + "\n- two: Second"


def _sync(history: list[Message], mode: Mode, catalog: str, agents: str) -> bool:
    return sync_skill_catalog(
        history, mode, {"read"}, catalog, agents, Verbosity.NORMAL
    )


@pytest.mark.parametrize("agents", ["AGENTS:\n- general", ""])
@pytest.mark.parametrize(
    ("before", "after"), [(ONE, TWO), (TWO, ONE), (ONE, ""), ("", ONE)]
)
def test_a_changed_catalog_rebuilds_the_prompt(
    before: str, after: str, agents: str
) -> None:
    mode = PURPLE_MODE
    old = build_system_prompt(mode, {"read"}, before, agents, Verbosity.NORMAL)
    history = [Message(role="system", content=old), Message(role="user", content="hi")]

    assert _sync(history, mode, after, agents)

    expected = build_system_prompt(mode, {"read"}, after, agents, Verbosity.NORMAL)
    assert history[0].content == expected
    assert history[1].content == "hi"
    assert not _sync(history, mode, after, agents)


@pytest.mark.parametrize("catalog", [ONE, ""])
def test_an_unchanged_catalog_keeps_other_differences(catalog: str) -> None:
    mode = PURPLE_MODE
    old = build_system_prompt(mode, {"read"}, catalog, "OLD", Verbosity.NORMAL)
    history = [Message(role="system", content=old)]
    assert not _sync(history, mode, catalog, "NEW")
    assert history[0].content == old


def test_a_conversation_that_has_not_started_is_left_alone() -> None:
    assert not _sync([], PURPLE_MODE, ONE, "")
