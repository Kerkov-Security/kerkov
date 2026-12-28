"""Right-hand panels: full-height views that take the sidebar's place.

Only one right-hand pane shows at a time. The ledger browser lists every
ledger entry with a filter; the output viewer shows one tool call's complete
output, which the transcript only previews.
"""

from __future__ import annotations

import json
from typing import Optional, Sequence

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalScroll
from textual.fuzzy import Matcher
from textual.widgets import ContentSwitcher, Input, OptionList, Static
from textual.widgets.option_list import Option

from kerkov.core.knowledge_base.models import LedgerEntry
from kerkov.core.session.approval_rules import escape_display_controls
from kerkov.tui.runtime.store import ToolRow
from kerkov.tui.widgets.tools.line import call_summary

PANEL_WIDTH = 64


def entry_title(entry: LedgerEntry) -> str:
    data = entry.entry
    for key in ("title", "name", "address", "host", "value", "url", "summary"):
        value = data.get(key)
        if value:
            title = str(value)
            break
    else:
        title = ", ".join(f"{k}={v}" for k, v in list(data.items())[:3]) or "(empty)"
    port = data.get("port")
    if port and str(port) not in title:
        title += f":{port}"
    severity = data.get("severity")
    if severity:
        title = f"[{severity}] {title}"
    return escape_display_controls(title)


def entry_detail(entry: LedgerEntry) -> str:
    body = json.dumps(entry.entry, indent=2, ensure_ascii=False, default=str)
    lines = [f"#{entry.id} · {entry.section.value} · from {entry.engagement_id}"]
    if entry.artifact_ref is not None:
        lines.append(f"evidence: artifact#{entry.artifact_ref}")
    if entry.updated_at:
        lines.append(f"updated {entry.updated_at[:19].replace('T', ' ')}")
    return escape_display_controls("\n".join(lines)) + "\n\n" + body


def _ledger_title(entries: Sequence[LedgerEntry]) -> str:
    return f"Ledger · {len(entries)} {'entry' if len(entries) == 1 else 'entries'}"


class LedgerBrowser(Vertical):
    DEFAULT_CSS = """
    LedgerBrowser {
        height: 1fr;
    }
    LedgerBrowser OptionList {
        height: 1fr;
        border: none;
        background: $panel;
    }
    LedgerBrowser #ledger-detail {
        height: auto;
        max-height: 50%;
        border-top: solid $panel-lighten-2;
    }
    """

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._entries: list[LedgerEntry] = []
        self._visible: list[LedgerEntry] = []

    def compose(self) -> ComposeResult:
        yield Input(placeholder="filter entries", id="ledger-filter")
        yield OptionList(id="ledger-entries")
        with VerticalScroll(id="ledger-detail"):
            yield Static("", id="ledger-detail-text", markup=False)

    def load(self, entries: Sequence[LedgerEntry]) -> None:
        self._entries = list(entries)
        self.query_one("#ledger-filter", Input).value = ""
        self._fill("")

    def update_entries(self, entries: Sequence[LedgerEntry]) -> None:
        """Show a newer read of the ledger, keeping the filter, selection and scroll.

        An update can move the selected entry; the list follows it only if it
        was in view.
        """
        if list(entries) == self._entries:
            return
        options = self.query_one("#ledger-entries", OptionList)
        index, offset = options.highlighted, options.scroll_y
        selected = self._visible[index].id if index is not None else None
        # Scrolls only when the selection is out of view; the refill resets it.
        options.scroll_to_highlight()
        follow = options.scroll_y == offset
        self._entries = list(entries)
        self._fill(self.query_one("#ledger-filter", Input).value.strip(), selected)
        options.call_after_refresh(self._restore_scroll, offset, follow)

    def _restore_scroll(self, offset: float, follow: bool) -> None:
        options = self.query_one("#ledger-entries", OptionList)
        options.scroll_to(y=offset, animate=False, immediate=True)
        if follow:
            options.scroll_to_highlight()

    def _fill(self, query: str, selected: Optional[int] = None) -> None:
        matcher = Matcher(query) if query else None
        self._visible = [
            entry
            for entry in self._entries
            if matcher is None
            or matcher.match(f"{entry.section.value} {entry_title(entry)}") > 0
        ]
        options = self.query_one("#ledger-entries", OptionList)
        options.clear_options()
        options.add_options(
            [
                Option(
                    Text.assemble(
                        (f"{entry.section.value:<12}", "dim"), entry_title(entry)
                    )
                )
                for entry in self._visible
            ]
        )
        index = next((i for i, e in enumerate(self._visible) if e.id == selected), 0)
        if self._visible:
            options.highlighted = index
        self._show_detail(index if self._visible else None)

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self._fill(event.value.strip())

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self.query_one("#ledger-entries", OptionList).focus()

    def on_option_list_option_highlighted(
        self, event: OptionList.OptionHighlighted
    ) -> None:
        event.stop()
        self._show_detail(event.option_index)

    def _show_detail(self, index: Optional[int]) -> None:
        text = (
            entry_detail(self._visible[index])
            if index is not None and 0 <= index < len(self._visible)
            else "No ledger entries."
        )
        self.query_one("#ledger-detail-text", Static).update(text)

    def focus_list(self) -> None:
        self.query_one("#ledger-filter", Input).focus()


class OutputViewer(VerticalScroll):
    DEFAULT_CSS = """
    OutputViewer {
        height: 1fr;
    }
    """

    def compose(self) -> ComposeResult:
        yield Static("", id="output-text", markup=False)

    def load(self, row: ToolRow) -> None:
        text = row.output or row.error or "(no output)"
        self.query_one("#output-text", Static).update(escape_display_controls(text))
        self.scroll_home(animate=False)

    def clear(self) -> None:
        self.query_one("#output-text", Static).update("")


class RightPanel(Vertical):
    """`esc` closes; the sidebar comes back if it was showing."""

    BINDINGS = [Binding("escape", "close", "Close", show=False)]

    DEFAULT_CSS = f"""
    RightPanel {{
        width: {PANEL_WIDTH};
        max-width: 50%;
        height: 1fr;
        background: $panel;
        padding: 0 1;
        display: none;
    }}
    RightPanel.open {{
        display: block;
    }}
    RightPanel .panel-title {{
        text-style: bold;
        padding-bottom: 1;
    }}
    RightPanel ContentSwitcher {{
        height: 1fr;
    }}
    """

    def compose(self) -> ComposeResult:
        yield Static("", classes="panel-title", markup=False)
        with ContentSwitcher(initial="panel-ledger"):
            yield LedgerBrowser(id="panel-ledger")
            yield OutputViewer(id="panel-output")

    @property
    def is_open(self) -> bool:
        return self.has_class("open")

    @property
    def current(self) -> Optional[str]:
        if not self.is_open:
            return None
        return self.query_one(ContentSwitcher).current

    def _open(self, name: str, title: str) -> None:
        self.query_one(".panel-title", Static).update(title)
        self.query_one(ContentSwitcher).current = name
        self.add_class("open")
        self.app.refresh_panes()  # type: ignore[attr-defined]

    def show_ledger(self, entries: Sequence[LedgerEntry]) -> None:
        browser = self.query_one(LedgerBrowser)
        browser.load(entries)
        self._open("panel-ledger", _ledger_title(entries))
        browser.focus_list()

    def update_ledger(self, entries: Sequence[LedgerEntry]) -> None:
        """Bring the ledger browser up to date if it is open."""
        if self.current != "panel-ledger":
            return
        self.query_one(LedgerBrowser).update_entries(entries)
        self.query_one(".panel-title", Static).update(_ledger_title(entries))

    def show_output(self, row: ToolRow) -> None:
        viewer = self.query_one(OutputViewer)
        viewer.load(row)
        title = f"{row.name}  {call_summary(row, 48)}".strip()
        self._open("panel-output", escape_display_controls(title))
        viewer.focus()

    def action_close(self) -> None:
        self.remove_class("open")
        self.app.refresh_panes()  # type: ignore[attr-defined]
        self.app.call_after_refresh(self.app.focus_input_area)  # type: ignore[attr-defined]

    def reset(self) -> None:
        """Close, and forget the entries and output of the engagement shown."""
        if self.is_open:
            self.action_close()
        self.query_one(".panel-title", Static).update("")
        self.query_one(LedgerBrowser).load([])
        self.query_one(OutputViewer).clear()
