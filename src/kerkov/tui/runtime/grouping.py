"""Which transcript rows fold together, decided from the flat list of rows.

Only the view folds: `TranscriptStore.rows` keeps every row in order, and a
resumed conversation is grouped by the same rules as a live one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import AbstractSet, Iterable, Sequence

from kerkov.core.tool_call_display import FinishedCall, call_folds, group_label
from kerkov.tui.runtime.store import (
    AssistantRow,
    NoticeRow,
    Row,
    ToolRow,
    ToolState,
)

# With no narration to fold under, a turn still shows its latest finished calls.
KEEP_OPEN_CALLS = 3


@dataclass(frozen=True)
class Block:
    """Consecutive rows shown as one widget: a lone row, or a folded group.

    A group begins and ends with a call. Blank replies and plain notices between
    its calls fold with them.
    """

    rows: tuple[Row, ...]
    folded: bool = False


def plan_blocks(
    rows: Sequence[Row],
    *,
    live: bool = False,
    held: AbstractSet[int] = frozenset(),
    folded: AbstractSet[int] = frozenset(),
) -> list[Block]:
    """Split `rows` into blocks, in order and without leaving any out.

    `held` calls stay open because the operator is using them. While a turn is
    `live`, so do the latest calls that are not already `folded`.
    """
    unfolded = held | (_latest_calls(rows) - folded if live else frozenset())
    blocks: list[Block] = []
    run: list[Row] = []
    # Rows after the run's last call: they fold only if another call follows.
    trailing: list[Row] = []

    def end_run() -> None:
        if run:
            blocks.append(Block(tuple(run), folded=True))
        blocks.extend(Block((row,)) for row in trailing)
        run.clear()
        trailing.clear()

    for row in rows:
        if _can_fold(row) and row.id not in unfolded:
            run.extend(trailing)
            trailing.clear()
            run.append(row)
        elif run and _passes_through(row):
            trailing.append(row)
        else:
            end_run()
            blocks.append(Block((row,)))
    end_run()
    return blocks


def block_label(rows: Iterable[Row]) -> str:
    calls = [
        FinishedCall(row.name, row.params, row.metadata, row.elapsed)
        for row in rows
        if isinstance(row, ToolRow)
    ]
    notices = sum(isinstance(row, NoticeRow) for row in rows)
    return group_label(calls, notices)


def is_blank_reply(row: Row) -> bool:
    """A model call that said nothing: every streamed reply starts as one."""
    return isinstance(row, AssistantRow) and not row.partial and not row.text.strip()


def _can_fold(row: Row) -> bool:
    return (
        isinstance(row, ToolRow)
        and row.state is ToolState.SUCCEEDED
        and call_folds(row.name)
    )


def _passes_through(row: Row) -> bool:
    return is_blank_reply(row) or (isinstance(row, NoticeRow) and row.level == "info")


def _latest_calls(rows: Sequence[Row]) -> frozenset[int]:
    """The last few foldable calls since the model or operator last spoke."""
    latest: set[int] = set()
    for row in reversed(rows):
        if len(latest) == KEEP_OPEN_CALLS:
            break
        if _can_fold(row):
            latest.add(row.id)
        elif not (isinstance(row, (ToolRow, NoticeRow)) or is_blank_reply(row)):
            break
    return frozenset(latest)
