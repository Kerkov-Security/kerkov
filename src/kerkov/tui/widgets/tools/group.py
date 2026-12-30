"""The tool group: one muted row standing for a run of finished calls."""

from __future__ import annotations

from typing import Callable, Collection, Optional, Sequence

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.widget import Widget
from textual.widgets import Static

from kerkov.tui.runtime.grouping import block_label, is_blank_reply
from kerkov.tui.runtime.store import Row, ToolRow
from kerkov.tui.widgets.tools.registry import ToolWidget

RowWidgetBuilder = Callable[[Row], Widget]


def arrange_children(
    parent: Widget,
    wanted: Sequence[Widget],
    mounted: Collection[Widget],
    *,
    before: Optional[Widget] = None,
) -> None:
    """Mount and remove children until `wanted` is what is left, in order.

    `mounted` are the current ones, which must already be in the wanted order.
    `before` is a child that is in neither and stays after them.
    """
    current = set(mounted)
    fresh: list[Widget] = []
    for widget in wanted:
        if widget not in current:
            fresh.append(widget)
        elif fresh:
            parent.mount_all(fresh, before=widget)
            fresh = []
    if fresh:
        parent.mount_all(fresh, before=before)
    stale = current.difference(wanted)
    if stale:
        parent.remove_children(stale)


class ToolGroupHeader(Static, can_focus=True):
    """`enter` or a click opens the group; `o` and `c` act on its latest call."""

    BINDINGS = [
        Binding("enter", "toggle_group", "Expand", show=False),
        Binding("o", "app.open_output", "Full output", show=False),
        Binding("c", "app.copy_tool_output", "Copy output", show=False),
    ]

    DEFAULT_CSS = """
    ToolGroupHeader {
        height: auto;
        color: $text-muted;
    }
    ToolGroupHeader:focus {
        background: $boost;
    }
    """

    def __init__(self, group: "ToolGroup") -> None:
        super().__init__(markup=False)
        self.group = group

    @property
    def row(self) -> ToolRow:
        return self.group.latest_call

    def action_toggle_group(self) -> None:
        self.group.toggle()

    def on_click(self) -> None:
        self.group.toggle()


class ToolGroup(Vertical):
    """Builds its calls' own widgets only while it is open."""

    DEFAULT_CSS = """
    ToolGroup {
        height: auto;
        margin: 0 0 0 1;
    }
    ToolGroup > .tool-group-rows {
        height: auto;
        padding-left: 1;
        display: none;
    }
    ToolGroup.expanded > .tool-group-rows {
        display: block;
    }
    """

    def __init__(
        self,
        rows: Sequence[Row],
        build: RowWidgetBuilder,
        on_toggle: Callable[["ToolGroup"], None],
    ) -> None:
        super().__init__(classes="tool-group")
        self.rows = tuple(rows)
        self.expanded = False
        self.header = ToolGroupHeader(self)
        self._build = build
        self._on_toggle = on_toggle
        self._members = Vertical(classes="tool-group-rows")
        self._widgets: dict[int, Widget] = {}

    def compose(self) -> ComposeResult:
        yield self.header
        yield self._members

    def on_mount(self) -> None:
        self._refresh_group()

    @property
    def latest_call(self) -> ToolRow:
        return next(row for row in reversed(self.rows) if isinstance(row, ToolRow))

    def widget_for_row(self, row_id: int) -> Optional[Widget]:
        return self._widgets.get(row_id)

    @property
    def shown_rows(self) -> dict[int, Widget]:
        """The rows' own widgets by row id, while the group is open."""
        return dict(self._widgets)

    @property
    def open_calls(self) -> set[int]:
        """The calls the operator has expanded inside the group."""
        return {
            row_id
            for row_id, widget in self._widgets.items()
            if isinstance(widget, ToolWidget) and widget.expanded
        }

    def merge(self, rows: Sequence[Row], others: Sequence["ToolGroup"]) -> None:
        """Stand for `rows`, keeping open what is open in `others`."""
        self.rows = tuple(rows)
        self.expanded = self.expanded or any(other.expanded for other in others)
        self._refresh_group()
        for row_id in (row_id for other in others for row_id in other.open_calls):
            widget = self._widgets.get(row_id)
            if isinstance(widget, ToolWidget):
                # Not mounted yet, so it first renders expanded.
                widget.expanded = True

    def toggle(self) -> None:
        self.expanded = not self.expanded
        self._refresh_group()
        self._on_toggle(self)

    def call_when_mounted(self, callback: Callable[[], object]) -> None:
        """Run `callback` once the rows just added have mounted."""
        # Mounting queues its own wait on the parent, ahead of this.
        self._members.call_next(callback)

    def _refresh_group(self) -> None:
        self.set_class(self.expanded, "expanded")
        self.header.update(f"✓ {block_label(self.rows)}")
        if not self._members.is_attached:
            return
        mounted = list(self._widgets.values())
        shown = [row for row in self.rows if self.expanded and not is_blank_reply(row)]
        self._widgets = {
            row.id: self._widgets.get(row.id) or self._build(row) for row in shown
        }
        arrange_children(self._members, list(self._widgets.values()), mounted)
