"""Search a single listing of saved conversations or agent runs."""

from __future__ import annotations

from textual.widgets import OptionList, Static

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
        count = f"{start + 1}–{end} of {total}" if total else "No matches"
        self.query_one(".dialog-title", Static).update(f"{self._title}  ·  {count}")
        self._show_options(page, highlighted=1 if start else 0)

    def _select(self, option: SelectOption) -> None:
        if option is _PREVIOUS:
            self._show_page(self._start - PAGE_SIZE)
        elif option is _NEXT:
            self._show_page(self._start + PAGE_SIZE)
        else:
            super()._select(option)
