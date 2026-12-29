"""The windowed transcript.

Textual has no virtualised list of mixed widgets, so the transcript mounts the
newest `WINDOW_ROWS` rows, mounts older ones in batches when the reader
scrolls to the top, and drops the oldest while it is following the bottom.
"""

from __future__ import annotations

from typing import Callable, Optional

from rich.text import Text
from textual import events
from textual.containers import VerticalScroll
from textual.widget import Widget
from textual.widgets import Static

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
        self._widgets: dict[int, Widget] = {}
        self._waiting: Optional[Static] = None
        self._first_index = 0
        self._pending_restore: Optional[tuple[Widget, float]] = None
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
        self.remove_children(list(self._widgets.values()))
        self._widgets.clear()
        rows = self.store.rows
        self._first_index = max(0, len(rows) - min(self.window, REBUILD_ROWS))
        widgets = [self._widget_for(row) for row in rows[self._first_index :]]
        if widgets:
            self.mount_all(widgets, before=self._waiting)
        self.anchor()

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

    def _widget_for(self, row: Row) -> Widget:
        widget = build_row_widget(row, self.renderers)
        self._widgets[row.id] = widget
        return widget

    @property
    def mounted_rows(self) -> int:
        return len(self._widgets)

    @property
    def first_index(self) -> int:
        return self._first_index

    def widget_for_row(self, row_id: int) -> Optional[Widget]:
        return self._widgets.get(row_id)

    # Store events ---------------------------------------------------------

    def _on_store_event(self, event: StoreEvent) -> None:
        if not self.is_attached:
            # Teardown: a late write must not fail the turn that made it.
            return
        if event.name == "transcript.cleared":
            self._rebuild()
            return
        row = event.row
        if row is None:
            return
        if event.name == "row.added":
            self._append(row)
            return
        widget = self._widgets.get(row.id)
        if widget is None:
            return
        if event.name == "assistant.stream.delta" and isinstance(
            widget, AssistantMessageRow
        ):
            widget.append_delta(event.text)
        elif event.name == "assistant.stream.end" and isinstance(
            widget, AssistantMessageRow
        ):
            widget.end_stream()
        elif event.name == "row.updated":
            update = getattr(widget, "update_row", None)
            if update is not None:
                update(row)

    def _append(self, row: Row) -> None:
        self.mount(self._widget_for(row), before=self._waiting)
        if self.is_following and len(self._widgets) > self.window:
            self._drop_oldest(len(self._widgets) - self.window)

    def _drop_oldest(self, count: int) -> None:
        rows = self.store.rows
        for row in rows[self._first_index : self._first_index + count]:
            widget = self._widgets.pop(row.id, None)
            if widget is not None:
                widget.remove()
        self._first_index += count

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
        first, offset = self._pending_restore
        self._pending_restore = (first, offset + lines_up)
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
        if self.children:
            # Rows have variable heights. Measure the old first row after layout
            # so prepending a batch doesn't scroll the reader by the whole batch.
            first = self.children[0]
            offset = first.virtual_region.y - self.scroll_y + scroll_up
            self._pending_restore = (first, offset)
        return self._mount_older_batch()

    def _mount_older_batch(self) -> int:
        start = max(0, self._first_index - LOAD_BATCH)
        rows = self.store.rows[start : self._first_index]
        before = self.children[0] if self.children else None
        widgets = [self._widget_for(row) for row in rows]
        self.mount_all(widgets, before=before)
        self._first_index = start
        self.call_after_refresh(self._restore_position)
        return len(widgets)

    def _restore_position(self) -> None:
        if self._pending_restore is None:
            return
        first, offset = self._pending_restore
        if not first.is_attached:
            self._pending_restore = None
            return
        target = first.virtual_region.y - offset
        visible = bool(self.scrollable_content_region)
        if target < 0 and self._first_index > 0 and visible:
            # One-line rows can leave a batch shorter than the scroll. Hidden rows
            # all measure zero, which would load the whole history.
            self._mount_older_batch()
            return
        self._pending_restore = None
        self.scroll_to(y=target, animate=False, immediate=True)

    def jump_to_latest(self) -> None:
        self._pending_restore = None
        self.scroll_end(animate=False)
        self.anchor()

    def _tick(self) -> None:
        for widget in self._widgets.values():
            if isinstance(widget, ToolWidget) and not widget.row.state.finished:
                widget.tick()
