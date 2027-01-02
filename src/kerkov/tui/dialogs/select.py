"""A fuzzy-filtered picker."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical, VerticalGroup
from textual.content import Content
from textual.fuzzy import Matcher
from textual.widgets import Input, OptionList, Static
from textual.widgets.option_list import Option

from kerkov.core.choice_filter import filter_words
from kerkov.tui.dialogs.stack import Dialog


@dataclass(frozen=True)
class SelectOption:
    value: str
    label: str
    description: str = ""
    description_preview: str = ""


class SelectDialog(Dialog[str]):
    """Type to filter, arrows to move, `enter` to choose, `esc` to cancel."""

    VERTICAL_BREAKPOINTS = [(0, "-short"), (18, "-regular")]

    BINDINGS = [
        Binding("down", "move(1)", show=False),
        Binding("up", "move(-1)", show=False),
        Binding("pagedown", "move(8)", show=False),
        Binding("pageup", "move(-8)", show=False),
    ]

    DEFAULT_CSS = """
    SelectDialog OptionList {
        border: none;
        background: $surface;
    }
    SelectDialog .dialog-header {
        margin-bottom: 1;
    }
    SelectDialog.-short .dialog-frame {
        max-height: 100%;
        padding: 0 1;
    }
    SelectDialog.-short .dialog-header, SelectDialog.-short .dialog-title,
    SelectDialog.-short .dialog-hint {
        margin: 0;
    }
    """

    def __init__(
        self,
        title: str,
        options: Sequence[SelectOption],
        *,
        placeholder: str = "Type to filter",
        default: Optional[str] = None,
        match_words: bool = False,
        initial_count: Optional[int] = None,
    ) -> None:
        super().__init__()
        self._title = title
        self._options = list(options)
        self._placeholder = placeholder
        self._default = default
        self._match_words = match_words
        self._initial_count = initial_count
        self._visible: list[SelectOption] = list(options)

    def compose(self) -> ComposeResult:
        with Vertical(classes="dialog-frame scrollable"):
            with VerticalGroup(classes="dialog-header"):
                yield Static(self._title, classes="dialog-title", markup=False)
                yield Input(placeholder=self._placeholder, id="select-filter")
            yield OptionList(id="select-options")
            yield Static("↑/↓ move · enter choose · esc cancel", classes="dialog-hint")

    def on_mount(self) -> None:
        self._refill("")
        if self._default is not None:
            for index, option in enumerate(self._visible):
                if option.value == self._default:
                    self.query_one(OptionList).highlighted = index
                    break
        self.query_one(Input).focus()

    def on_resize(self) -> None:
        if (rows := self.query_one_optional(OptionList)) is not None:
            self.call_after_refresh(rows.scroll_to_highlight)

    def _refill(self, query: str) -> None:
        if self._match_words:
            words = filter_words(query)
            matches = []
            options = self._options if words else self._options[: self._initial_count]
            for option in options:
                label = option.label.casefold()
                if all(word in label for word in words):
                    matches.append(option)
            self._show_options(matches)
            self.query_one(".dialog-hint", Static).update(
                f"{len(matches)}/{len(options)} · ↑/↓ move · enter choose · esc cancel"
                if matches
                else "No matches. Edit the filter or press Esc."
            )
            return
        matcher = Matcher(query) if query else None
        scored: list[tuple[float, int, SelectOption]] = []
        for index, option in enumerate(self._options):
            haystack = f"{option.label} {option.description}"
            score = matcher.match(haystack) if matcher else 1.0
            if score > 0:
                scored.append((score, index, option))
        if matcher:
            scored.sort(key=lambda item: (-item[0], item[1]))
        self._show_options([option for _, _, option in scored], matcher)

    def _show_options(
        self,
        options: list[SelectOption],
        matcher: Optional[Matcher] = None,
        *,
        highlighted: int = 0,
    ) -> None:
        self._visible = options
        option_list = self.query_one(OptionList)
        option_list.clear_options()
        option_list.add_options(
            [Option(_option_content(option, matcher)) for option in self._visible]
        )
        if self._visible:
            option_list.highlighted = highlighted

    def on_input_changed(self, event: Input.Changed) -> None:
        event.stop()
        self._refill(event.value.strip())

    def on_input_submitted(self, event: Input.Submitted) -> None:
        event.stop()
        self._choose(self.query_one(OptionList).highlighted)

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self._choose(event.option_index)

    def action_move(self, delta: int) -> None:
        option_list = self.query_one(OptionList)
        if not self._visible:
            return
        current = option_list.highlighted or 0
        option_list.highlighted = max(0, min(len(self._visible) - 1, current + delta))

    def _choose(self, index: Optional[int]) -> None:
        if index is None or not 0 <= index < len(self._visible):
            return
        self._select(self._visible[index])

    def _select(self, option: SelectOption) -> None:
        self.dismiss(option.value)


def _option_content(option: SelectOption, matcher: Optional[Matcher]) -> Content:
    label = matcher.highlight(option.label) if matcher else Content(option.label)
    description = option.description_preview or option.description
    if description:
        label = label + Content.styled(f"  {description}", "dim")
    return label
