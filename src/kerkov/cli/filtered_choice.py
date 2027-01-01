"""A choice prompt with an inline filter for long option lists."""

from typing import Optional

from prompt_toolkit.application import Application
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.filters import to_filter
from prompt_toolkit.formatted_text import (
    AnyFormattedText,
    fragment_list_to_text,
    to_formatted_text,
)
from prompt_toolkit.key_binding import KeyBindings, KeyPressEvent
from prompt_toolkit.layout import DynamicContainer, HSplit, Layout
from prompt_toolkit.widgets import Frame, Label, RadioList, TextArea

from kerkov.cli.choice_styles import CHOICE_INPUT_STYLE
from kerkov.core.choice_filter import filter_words


async def filtered_choice(
    message: str,
    options: list[tuple[str, AnyFormattedText]],
    default: Optional[str],
    hint: str,
    initial_count: Optional[int] = None,
) -> Optional[str]:
    search = TextArea(prompt=f"{hint} › ", multiline=False)
    labels = [
        fragment_list_to_text(to_formatted_text(label)).casefold()
        for _, label in options
    ]
    initial = options[:initial_count]
    matches = initial
    bindings = KeyBindings()

    def choices(focus: Optional[str]) -> RadioList[str] | Label:
        if not matches:
            return Label("No matches. Edit the filter or press Esc.")
        view = RadioList(
            matches,
            default=focus,
            open_character="",
            select_character="›",
            close_character="",
            show_cursor=False,
            show_scrollbar=False,
            select_on_focus=True,
            selected_style="",
            checked_style="class:selected-option",
        )
        view.window.wrap_lines = to_filter(True)
        return view

    rows = choices(default)

    def _filter(buffer: Buffer) -> None:
        nonlocal matches, rows
        words = filter_words(buffer.text)
        matches = (
            [
                option
                for option, label in zip(options, labels)
                if all(word in label for word in words)
            ]
            if words
            else initial
        )
        rows = choices(None if words else default)

    search.buffer.on_text_changed += _filter
    steps = {"up": -1, "down": 1, "pageup": -8, "pagedown": 8}

    @bindings.add("up", eager=True)
    @bindings.add("down", eager=True)
    @bindings.add("pageup", eager=True)
    @bindings.add("pagedown", eager=True)
    def _move(event: KeyPressEvent) -> None:
        nonlocal rows
        if isinstance(rows, RadioList):
            keys = [value for value, _ in matches]
            index = keys.index(rows.current_value) + steps[event.key_sequence[0].key]
            rows = choices(keys[max(0, min(index, len(keys) - 1))])

    @bindings.add("enter", eager=True)
    def _accept(event: KeyPressEvent) -> None:
        if isinstance(rows, RadioList):
            event.app.exit(result=rows.current_value)

    @bindings.add("escape", eager=True)
    @bindings.add("c-c")
    @bindings.add("c-d")
    @bindings.add("<sigint>")
    def _cancel(event: KeyPressEvent) -> None:
        event.app.exit(result=None, style="class:aborting")

    body = HSplit(
        [
            Label(message),
            search,
            DynamicContainer(lambda: rows),
            Label(
                lambda: f"{len(matches)}/{len(options) if search.text.strip() else len(initial)} · ↑/↓ move · Enter select · Esc cancel"
            ),
        ]
    )
    app: Application[Optional[str]] = Application(
        layout=Layout(Frame(body), focused_element=search),
        key_bindings=bindings,
        mouse_support=True,
        style=CHOICE_INPUT_STYLE,
        erase_when_done=True,
    )
    return await app.run_async()
