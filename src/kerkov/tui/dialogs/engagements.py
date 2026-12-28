"""Search a single listing of saved conversations or agent runs."""

from __future__ import annotations

from typing import Optional, Sequence

from textual.widgets import Input, OptionList, Static

from kerkov.tui.dialogs.select import SelectDialog, SelectOption

PAGE_SIZE = 50
_PREVIOUS = SelectOption("", "↑ Previous page")
_NEXT = SelectOption("", "↓ Next page")


def _matches(options: list[SelectOption], query: str) -> list[SelectOption]:
    """Prefer literal matches, keeping recency order within each group."""
    if not query:
        return options
    query = query.casefold()
    direct = []
    fuzzy = []
    for option in options:
        text = f"{option.label} {option.description}".casefold()
        if query in text:
            direct.append(option)
        else:
            # Textual's scorer enumerates every arrangement of matching letters.
            # A single pass keeps fuzzy filtering cheap across long histories.
            letters = iter(text)
            if all(char in letters for char in query):
                fuzzy.append(option)
    return direct + fuzzy


class EngagementDialog(SelectDialog):
    """Filter across all saved entries, rendering only the current page."""

    DEFAULT_CSS = """
    EngagementDialog > .dialog-frame {
        height: 80%;
        max-height: 26;
    }
    EngagementDialog OptionList {
        height: 1fr;
    }
    """

    def __init__(
        self,
        title: str,
        options: Optional[Sequence[SelectOption]],
        *,
        placeholder: str = "Type to filter",
    ) -> None:
        """With `options=None` the dialog opens as loading, until `load`."""
        super().__init__(title, options or (), placeholder=placeholder)
        self._loading_listing = options is None

    def load(self, options: Sequence[SelectOption]) -> None:
        """Show a listing that arrived after opening, under the filter typed so far."""
        self._options = list(options)
        self._loading_listing = False
        if (field := self.query_one_optional(Input)) is not None:
            self._refill(field.value.strip())

    def on_mount(self) -> None:
        # Clicking a page control should leave typing in the filter.
        self.query_one(OptionList).can_focus = False

    def _refill(self, query: str) -> None:
        self._results = _matches(self._options, query)
        self._show_page(0)

    def _show_page(self, start: int) -> None:
        self._start = start
        total = len(self._results)
        end = min(start + PAGE_SIZE, total)
        page = self._results[start:end]
        if start:
            page.insert(0, _PREVIOUS)
        if end < total:
            page.append(_NEXT)
        empty = "Loading…" if self._loading_listing else "No matches"
        count = f"{start + 1}–{end} of {total}" if total else empty
        self.query_one(".dialog-title", Static).update(f"{self._title}  ·  {count}")
        self._show_options(page, highlighted=1 if start else 0)

    def _select(self, option: SelectOption) -> None:
        if option is _PREVIOUS:
            self._show_page(self._start - PAGE_SIZE)
        elif option is _NEXT:
            self._show_page(self._start + PAGE_SIZE)
        else:
            super()._select(option)
