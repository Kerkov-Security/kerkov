"""The windowed transcript.

Textual has no virtualised list of mixed widgets, so the transcript mounts the
newest `WINDOW_ROWS` rows, mounts older ones in batches when the reader
scrolls to the top, and drops the oldest while it is following the bottom.

Finished tool calls fold into groups here (see `runtime/grouping.py`). A group
counts as one row of the window and is never cut by it.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from itertools import accumulate
from typing import AbstractSet, Callable, Iterable, Mapping, Optional, Sequence

from rich.text import Text
from textual import events
from textual.containers import VerticalScroll
from textual.dom import DOMNode
from textual.widget import Widget
from textual.widgets import Static

from kerkov.tui.runtime.grouping import Block, is_blank_reply, plan_blocks
from kerkov.tui.runtime.store import (
    AssistantRow,
    NoticeRow,
    ReportRow,
    Row,
    StoreEvent,
    ToolRow,
    TranscriptStore,
    TurnFooterRow,
    UserRow,
)
from kerkov.tui.widgets.rows import (
    AgentReportRow,
    AssistantMessageRow,
    NoticeRowWidget,
    TurnFooterWidget,
    UserMessageRow,
)
from kerkov.tui.widgets.tools.group import ToolGroup, arrange_children
from kerkov.tui.widgets.tools.registry import (
    ToolRendererRegistry,
    ToolWidget,
    default_tool_renderers,
)

# Every layout measures all mounted rows, on screen or not, and blocks the event
# loop meanwhile: at 300 rows each streamed update held up input and dialogs.
WINDOW_ROWS = 100
# A rebuild (resume) mounts only this many newest rows: mounting a whole
# window of Markdown takes seconds. Scrolling up loads the rest in batches small
# enough not to stall the scroll, as many as the distance scrolled needs.
REBUILD_ROWS = 40
LOAD_BATCH = 30
SPINNER_INTERVAL = 0.1
TOP_THRESHOLD = 1


def build_row_widget(row: Row, renderers: ToolRendererRegistry) -> Widget:
    if isinstance(row, UserRow):
        return UserMessageRow(row)
    if isinstance(row, AssistantRow):
        return AssistantMessageRow(row)
    if isinstance(row, ToolRow):
        return renderers.create(row)
    if isinstance(row, TurnFooterRow):
        return TurnFooterWidget(row)
    if isinstance(row, NoticeRow):
        return NoticeRowWidget(row)
    if isinstance(row, ReportRow):
        return AgentReportRow(row)
    raise TypeError(f"No widget for transcript row {type(row).__name__}")


@dataclass(frozen=True)
class _Place:
    """A widget and how far below the top of the view it is.

    A row shown inside a group also has its id, which finds the row again when a
    merge builds it a new widget.
    """

    widget: Widget
    offset: float
    row_id: Optional[int] = None


@dataclass(frozen=True)
class _Section:
    """One mounted widget and the rows it stands for."""

    rows: tuple[Row, ...]
    widget: Widget


def _pinnable(sections: Sequence[_Section]) -> dict[Widget, Optional[int]]:
    """What can hold a reader's place: a group's shown calls before its header.

    Calls can join a group above the ones being read, which moves them away from
    the header. Those calls map to their row ids.
    """
    widgets: dict[Widget, Optional[int]] = {}
    for section in sections:
        if isinstance(section.widget, ToolGroup):
            for row_id, widget in section.widget.shown_rows.items():
                widgets[widget] = row_id
        widgets[section.widget] = None
    return widgets


class Transcript(VerticalScroll):
    DEFAULT_CSS = """
    Transcript {
        height: 1fr;
        scrollbar-size-vertical: 1;
    }
    Transcript .waiting-messages {
        height: auto;
        margin-top: 1;
        padding: 0 1;
        background: $surface;
        border-left: thick $mode-accent;
    }
    """

    def __init__(
        self,
        store: TranscriptStore,
        *,
        renderers: Optional[ToolRendererRegistry] = None,
        window: int = WINDOW_ROWS,
        id: Optional[str] = None,
    ) -> None:
        super().__init__(id=id)
        self.store = store
        self.renderers = renderers or default_tool_renderers()
        self.window = window
        self._sections: list[_Section] = []
        # The rows with a widget of their own, outside any group.
        self._widgets: dict[int, Widget] = {}
        self._blank_replies: set[int] = set()
        self._waiting: Optional[Static] = None
        self._first_index = 0
        self._pending_restore: Optional[_Place] = None
        self._unsubscribe: Optional[Callable[[], None]] = None

    # Lifecycle ------------------------------------------------------------

    def on_mount(self) -> None:
        self._unsubscribe = self.store.subscribe(self._on_store_event)
        self._rebuild()
        self.set_interval(SPINNER_INTERVAL, self._tick)

    def on_unmount(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None

    def _rebuild(self) -> None:
        self._pending_restore = None
        self.remove_children([section.widget for section in self._sections])
        self._sections = []
        self._widgets.clear()
        self._blank_replies.clear()
        self._first_index = self._index_of_last(
            min(self.window, REBUILD_ROWS), before=len(self.store.rows)
        )
        self._sync()
        self.anchor()

    def _build_widget(self, row: Row) -> Widget:
        return build_row_widget(row, self.renderers)

    # Folding --------------------------------------------------------------

    def on_show(self) -> None:
        # Nothing folds while hidden, so a reader's place can be measured.
        self.call_after_refresh(self._sync)

    def _plan(self, rows: Sequence[Row]) -> list[Block]:
        folded = {
            row.id
            for section in self._sections
            if isinstance(section.widget, ToolGroup)
            for row in section.rows
        }
        return plan_blocks(
            rows, live=self.store.busy, held=self._held_calls(), folded=folded
        )

    def _held_calls(self) -> AbstractSet[int]:
        """Calls that stay open: the operator's, or all of them while hidden."""
        focused = self.screen.focused
        return {
            row_id
            for row_id, widget in self._widgets.items()
            if isinstance(widget, ToolWidget)
            and (widget.expanded or widget is focused or not self.size)
        }

    def _index_of_last(self, count: int, *, before: int) -> int:
        """The row where the last `count` blocks starting before `before` begin."""
        lengths = (len(block.rows) for block in self._plan(self.store.rows))
        starts = [start for start in accumulate(lengths, initial=0) if start < before]
        return starts[-count] if len(starts) > count else 0

    def _sync(self) -> None:
        """Fold and mount until the widgets match the rows in the window."""
        previous = self._sections
        # Read first: once rows are added, Textual measures the new layout.
        in_view = [] if self.is_following else self._in_view(_pinnable(previous))
        owners = {row.id: section for section in previous for row in section.rows}
        taken: set[Widget] = set()
        sections = []
        for block in self._plan(self.store.rows[self._first_index :]):
            section = (
                self._group_section(block, owners, taken, in_view)
                if block.folded
                else self._row_section(block, owners)
            )
            taken.add(section.widget)
            sections.append(section)
        staying = [section for section in previous if section.widget in taken]
        if len(staying) < len(previous):
            self._keep_place(in_view, staying)
        self._sections = sections
        self._widgets = {
            section.rows[0].id: section.widget
            for section in sections
            if not isinstance(section.widget, ToolGroup)
        }
        arrange_children(
            self,
            [section.widget for section in sections],
            [section.widget for section in previous],
            before=self._waiting,
        )
        if self._pending_restore is not None:
            # Scheduled last, so the new layout is in place when it runs.
            self._when_laid_out(self._restore_position)

    def _row_section(self, block: Block, owners: dict[int, _Section]) -> _Section:
        (row,) = block.rows
        owner = owners.get(row.id)
        if owner is not None and not isinstance(owner.widget, ToolGroup):
            return owner
        return _Section(block.rows, self._build_widget(row))

    def _group_section(
        self,
        block: Block,
        owners: dict[int, _Section],
        taken: set[Widget],
        in_view: Sequence[_Place],
    ) -> _Section:
        """The group for `block`, reusing one of any it now covers."""
        groups: list[ToolGroup] = []
        for row in block.rows:
            owner = owners.get(row.id)
            widget = owner.widget if owner is not None else None
            if (
                isinstance(widget, ToolGroup)
                and widget not in taken
                and widget not in groups
            ):
                groups.append(widget)
        if not groups:
            group = ToolGroup(block.rows, self._build_widget, self._on_group_toggle)
            return _Section(block.rows, group)
        kept = self._group_in_use(groups, in_view)
        if kept.rows != block.rows:
            kept.merge(block.rows, [group for group in groups if group is not kept])
        return _Section(block.rows, kept)

    @staticmethod
    def _group_in_use(
        groups: Sequence[ToolGroup], in_view: Sequence[_Place]
    ) -> ToolGroup:
        """The group to keep in a merge, so the call being used keeps its widget."""
        for group in groups:
            if group.has_focus_within:
                return group
        seen = {place.row_id for place in in_view} - {None}
        return next(
            (group for group in groups if seen.intersection(group.shown_rows)),
            groups[0],
        )

    def _on_group_toggle(self, group: ToolGroup) -> None:
        """Open a group below its header, even while following the end."""
        self.release_anchor()
        self._when_laid_out(lambda: self._show_toggled_group(group))

    def _when_laid_out(self, callback: Callable[[], object]) -> None:
        """Run `callback` once the calls just added to open groups have a size."""
        groups = [
            section.widget
            for section in self._sections
            if isinstance(section.widget, ToolGroup) and section.widget.expanded
        ]

        def wait_for_next() -> None:
            if groups:
                groups.pop().call_when_mounted(wait_for_next)
            else:
                self.call_after_refresh(callback)

        wait_for_next()

    def _show_toggled_group(self, group: ToolGroup) -> None:
        if group.expanded and group.is_attached:
            region = group.virtual_region
            below = (
                region.bottom - self.scroll_y - self.scrollable_content_region.height
            )
            above = region.y - self.scroll_y
            if (distance := min(below, above)) > 0:
                self.scroll_to(
                    y=self.scroll_y + distance, animate=False, immediate=True
                )
        if self.is_following:
            self.follow()

    def _keep_place(
        self, in_view: Sequence[_Place], staying: Sequence[_Section]
    ) -> None:
        """Pin a reader who scrolled up to a row that outlives the fold."""
        kept = _pinnable(staying)
        rebuilt: dict[Optional[int], Widget] = {
            row_id: widget for widget, row_id in kept.items() if row_id is not None
        }

        def surviving(places: Iterable[_Place]) -> list[_Place]:
            return [
                (
                    place
                    if place.widget in kept
                    else replace(place, widget=rebuilt[place.row_id])
                )
                for place in places
                if place.widget in kept or place.row_id in rebuilt
            ]

        pending = surviving([self._pending_restore] if self._pending_restore else [])
        if pending:
            self._pending_restore = pending[0]
        else:
            self._pin(surviving(in_view))

    def _pin(self, places: Sequence[_Place]) -> None:
        """Hold the focused row where it is, or else the first of `places`."""
        if places:
            focused = self.screen.focused
            self._pending_restore = next(
                (place for place in places if place.widget is focused), places[0]
            )

    def _view_top(self) -> float:
        """The line at the top of the view, once a pending restore is done."""
        place = self._pending_restore
        if place is None:
            return self.scroll_y
        return self._line_of(place.widget) - place.offset

    def _in_view(self, widgets: Mapping[Widget, Optional[int]]) -> list[_Place]:
        """The widgets on screen, with their distance from the top of the view."""
        top = self._view_top()
        bottom = top + self.scrollable_content_region.height
        return [
            _Place(widget, line - top, row_id)
            for widget, row_id in widgets.items()
            if (height := widget.virtual_region.height)
            and (line := self._line_of(widget)) + height > top
            and line < bottom
        ]

    def _line_of(self, widget: Widget) -> int:
        """The widget's first line in the transcript, wherever it is nested."""
        line = 0
        node: Optional[DOMNode] = widget
        while isinstance(node, Widget) and node is not self:
            line += node.virtual_region.y
            node = node.parent
        return line

    def show_waiting(self, text: Text) -> None:
        """Keep pending input at the tail, outside the delivered history window."""
        if not text:
            if self._waiting is not None:
                self._waiting.remove()
                self._waiting = None
        elif self._waiting is not None:
            self._waiting.update(text)
        else:
            self._waiting = Static(text, classes="waiting-messages", markup=False)
            self.mount(self._waiting)

    @property
    def mounted_rows(self) -> int:
        """Rows in the window, counting each one a group stands for."""
        return sum(len(section.rows) for section in self._sections)

    @property
    def first_index(self) -> int:
        return self._first_index

    def widget_for_row(self, row_id: int) -> Optional[Widget]:
        """The row's own widget; None while it is folded away or not mounted."""
        group = self.group_for_row(row_id)
        return group.widget_for_row(row_id) if group else self._widgets.get(row_id)

    def group_for_row(self, row_id: int) -> Optional[ToolGroup]:
        for section in self._sections:
            if isinstance(section.widget, ToolGroup) and any(
                row.id == row_id for row in section.rows
            ):
                return section.widget
        return None

    # Store events ---------------------------------------------------------

    def _on_store_event(self, event: StoreEvent) -> None:
        if not self.is_attached:
            # Teardown: a late write must not fail the turn that made it.
            return
        if event.name == "transcript.cleared":
            self._rebuild()
            return
        if event.name == "turn.end":
            self._sync()
            return
        row = event.row
        if row is None:
            return
        if event.name == "row.added":
            self._append(row)
            return
        widget = self._widgets.get(row.id)
        if event.name == "assistant.stream.delta":
            if isinstance(widget, AssistantMessageRow):
                widget.append_delta(event.text)
            if row.id in self._blank_replies and not is_blank_reply(row):
                # Its first words are narration, which the calls above fold under.
                self._blank_replies.discard(row.id)
                self._sync()
        elif event.name == "assistant.stream.end":
            if isinstance(widget, AssistantMessageRow):
                widget.end_stream()
        elif event.name == "row.updated":
            update = getattr(widget, "update_row", None)
            if update is not None:
                update(row)
            if not isinstance(row, ToolRow) or row.state.finished:
                self._sync()

    def _append(self, row: Row) -> None:
        if is_blank_reply(row):
            self._blank_replies.add(row.id)
        self._sync()
        if self.is_following and len(self._sections) > self.window:
            self._drop_oldest(len(self._sections) - self.window)

    def _drop_oldest(self, count: int) -> None:
        dropped, self._sections = self._sections[:count], self._sections[count:]
        for section in dropped:
            self._widgets.pop(section.rows[0].id, None)
            self._first_index += len(section.rows)
        self.remove_children([section.widget for section in dropped])

    # Scrolling ------------------------------------------------------------

    @property
    def is_following(self) -> bool:
        return self.is_vertical_scroll_end or self.max_scroll_y == 0

    # Older rows load on the reader's own upward scrolls only: layout changes
    # also move `scroll_y` to 0, and must not pull in the whole history.

    def _adjust_pending_scroll(self, lines_up: float) -> bool:
        # Until layout finishes, relative movements belong to the original row.
        if self._pending_restore is None:
            return False
        place = self._pending_restore
        self._pending_restore = replace(place, offset=place.offset + lines_up)
        return True

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        if event.ctrl or event.shift:
            return
        if self._adjust_pending_scroll(self.app.scroll_sensitivity_y):
            event.prevent_default()
            event.stop()
        else:
            self.call_after_refresh(self._load_older_at_top)

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        if event.ctrl or event.shift:
            return
        if self._adjust_pending_scroll(-self.app.scroll_sensitivity_y):
            event.prevent_default()
            event.stop()

    def action_scroll_up(self) -> None:
        if self._adjust_pending_scroll(1):
            return
        super().action_scroll_up()
        self._load_older_at_top()

    def action_scroll_down(self) -> None:
        if not self._adjust_pending_scroll(-1):
            super().action_scroll_down()

    def action_page_up(self) -> None:
        self.page_up()

    def action_page_down(self) -> None:
        if not self._adjust_pending_scroll(-self.scrollable_content_region.height):
            self.scroll_page_down()

    def action_scroll_home(self) -> None:
        super().action_scroll_home()
        self._load_older_at_top()
        # Home targets the new top, even if a Page Up is still being laid out.
        self._pending_restore = None

    def page_up(self) -> None:
        """Move one page, including across a batch of older messages."""
        height = self.scrollable_content_region.height
        if self._pending_restore or (self._first_index and self.scroll_y < height):
            self.load_older(scroll_up=height)
        else:
            self.scroll_page_up(animate=False)

    def _load_older_at_top(self) -> None:
        if self.scroll_y <= TOP_THRESHOLD and self._first_index > 0:
            self.load_older()

    def load_older(self, *, scroll_up: int = 0) -> int:
        """Mount the batch of rows before the first mounted one."""
        if self._adjust_pending_scroll(scroll_up) or self._first_index == 0:
            return 0
        if self._sections:
            # Rows have variable heights. Measure the old first row after layout
            # so prepending a batch doesn't scroll the reader by the whole batch.
            first = self._sections[0].widget
            offset = first.virtual_region.y - self.scroll_y + scroll_up
            self._pending_restore = _Place(first, offset)
        return self._load_older_batch()

    def _load_older_batch(self) -> int:
        loaded_from = self._first_index
        self._first_index = self._index_of_last(LOAD_BATCH, before=loaded_from)
        # Schedules `_restore_position`, which loads more if this was not enough.
        self._sync()
        return loaded_from - self._first_index

    def _restore_position(self) -> None:
        if self._pending_restore is None:
            return
        place = self._pending_restore
        if place.widget.is_attached:
            target = self._line_of(place.widget) - place.offset
            visible = bool(self.scrollable_content_region)
            if target < 0 and self._first_index > 0 and visible:
                # One-line rows and folded calls can leave a batch shorter than the
                # scroll. Hidden rows all measure zero, which would load the whole
                # history.
                self._load_older_batch()
                return
            self._pending_restore = None
            self.scroll_to(y=target, animate=False, immediate=True)
        self._pending_restore = None
        if self.is_following:
            # A fold can bring the end into view without moving `scroll_y`.
            self.follow()

    def follow(self) -> None:
        """Keep the end in view, starting now."""
        self.anchor()
        # A transcript shorter than the view can't scroll. Only a layout moves it.
        self.refresh(layout=True)

    def jump_to_latest(self) -> None:
        self._pending_restore = None
        self.scroll_end(animate=False)
        self.anchor()

    def _tick(self) -> None:
        for widget in self._widgets.values():
            if isinstance(widget, ToolWidget) and not widget.row.state.finished:
                widget.tick()
