"""The framed prompt: input, `/` completions, a metadata line and the mode bar."""

from __future__ import annotations

from rich.text import Text
from textual import events
from textual.actions import SkipAction
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Vertical
from textual.message import Message
from textual.widgets import OptionList, Static, TextArea
from textual.widgets.option_list import Option

from kerkov.tui.clipboard import paste_text
from kerkov.tui.keymap import key_hint
from kerkov.tui.runtime.commands import SlashCommand, find_command, suggest
from kerkov.tui.status import StatusState

PROMPT_PLACEHOLDER = "ask, or / for commands"
# Terminals differ in which of these reach the app; ctrl+j is the portable one.
NEWLINE_KEYS = frozenset({"ctrl+j", "shift+enter", "alt+enter"})
# An alias for the send-now shortcut where the terminal reports it separately.
SEND_NOW_KEY = "ctrl+enter"


class PromptInput(TextArea):
    """The text field: `enter` submits through the enclosing `PromptBox`.

    Multi-line, so a pasted request, log or stack trace arrives whole;
    ctrl+j (or shift+enter where the terminal sends it) starts a new line.
    Keys the field has no use for fall through to the prompt and the app:
    up/down beyond the first and last line, and the page keys.
    """

    BINDINGS = [
        Binding("pageup", "pass_key", show=False),
        Binding("pagedown", "pass_key", show=False),
    ]

    class Submitted(Message):
        """The draft as it was when Enter was pressed."""

        def __init__(self, text: str) -> None:
            super().__init__()
            self.text = text

    def __init__(self, **kwargs: object) -> None:
        super().__init__(
            soft_wrap=True,
            compact=True,
            highlight_cursor_line=False,
            placeholder=PROMPT_PLACEHOLDER,
            **kwargs,  # type: ignore[arg-type]
        )

    async def _on_key(self, event: events.Key) -> None:
        # TextArea's own handler runs after this one unless prevented, and
        # would insert a newline for enter.
        if event.key == "enter":
            event.stop()
            event.prevent_default()
            self.post_message(self.Submitted(self.text))
        elif event.key == SEND_NOW_KEY:
            event.stop()
            event.prevent_default()
            await self.app.run_action("send_now")
        elif event.key in NEWLINE_KEYS:
            event.stop()
            event.prevent_default()
            self._replace_selection("\n")

    async def _on_paste(self, event: events.Paste) -> None:
        event.stop()
        event.prevent_default()
        self._insert_pasted(event.text)

    def action_paste(self) -> None:
        self._insert_pasted(paste_text(self.app))

    def _insert_pasted(self, text: str) -> None:
        self._replace_selection(text.replace("\r\n", "\n").replace("\r", "\n"))

    def _replace_selection(self, text: str) -> None:
        """Put `text` in place of the selection, as typing does."""
        if self.read_only or not text:
            return
        if result := self._replace_via_keyboard(text, *self.selection):
            self.move_cursor(result.end_location)
            self.focus()

    def action_cursor_up(self, select: bool = False) -> None:
        if not select and self._on_first_line():
            raise SkipAction()
        super().action_cursor_up(select)

    def action_cursor_down(self, select: bool = False) -> None:
        if not select and self._on_last_line():
            raise SkipAction()
        super().action_cursor_down(select)

    def action_pass_key(self) -> None:
        raise SkipAction()

    def _on_first_line(self) -> bool:
        location = self.cursor_location
        navigator = self.navigator
        return navigator.is_first_document_line(
            location
        ) and navigator.is_first_wrapped_line(location)

    def _on_last_line(self) -> bool:
        location = self.cursor_location
        navigator = self.navigator
        return navigator.is_last_document_line(
            location
        ) and navigator.is_last_wrapped_line(location)

    def move_to_end(self) -> None:
        self.move_cursor(self.document.end)


class CommandSuggestions(OptionList):
    DEFAULT_CSS = """
    CommandSuggestions {
        height: auto;
        max-height: 8;
        border: none;
        background: $surface;
        padding: 0;
        display: none;
    }
    CommandSuggestions.visible {
        display: block;
    }
    """

    can_focus = False


class PromptBox(Vertical):
    """Posts `PromptBox.Submitted` for the app to accept before clearing.

    `PromptBox.Changed` reports every edit, typed or set.
    """

    BINDINGS = [
        Binding("tab", "complete", "Complete", show=False),
        Binding("down", "suggestion(1)", show=False),
        Binding("up", "suggestion(-1)", show=False),
        Binding("escape", "hide_suggestions", show=False),
    ]

    DEFAULT_CSS = """
    PromptBox {
        height: auto;
        background: $surface;
        border-left: thick $mode-accent;
        padding: 0 1;
    }
    PromptBox PromptInput {
        border: none;
        background: $surface;
        padding: 0;
        height: auto;
        max-height: 8;
    }
    PromptBox PromptInput:focus {
        border: none;
    }
    PromptBox .prompt-meta {
        color: $text-muted;
        height: 1;
    }
    """

    class Submitted(Message):
        def __init__(self, prompt: "PromptBox", text: str) -> None:
            super().__init__()
            self.prompt = prompt
            self.text = text

        @property
        def control(self) -> "PromptBox":
            return self.prompt

    class Changed(Message):
        def __init__(self, prompt: "PromptBox", text: str) -> None:
            super().__init__()
            self.prompt = prompt
            self.text = text

        @property
        def control(self) -> "PromptBox":
            return self.prompt

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self._suggestions: list[SlashCommand] = []
        # The value a completion just wrote; its change event must not reopen
        # the list it closed.
        self._filled: str | None = None

    def compose(self) -> ComposeResult:
        yield CommandSuggestions()
        yield PromptInput()
        yield Static("", classes="prompt-meta", markup=False)

    def on_mount(self) -> None:
        self.watch(self.app, "status", self._show_status, init=True)

    def _show_status(self, status: StatusState) -> None:
        line = meta_line(status)
        if status.busy and status.can_queue and self.text.strip():
            line = queue_line(status, key_hint(self.app, "queue.send_now"))
        self.query_one(".prompt-meta", Static).update(line)

    @property
    def input(self) -> PromptInput:
        return self.query_one(PromptInput)

    @property
    def text(self) -> str:
        return self.input.text

    @text.setter
    def text(self, value: str) -> None:
        self.input.text = value
        self.input.move_to_end()

    def replace_draft(self, value: str) -> None:
        """Replace the entire draft as a single undoable edit."""
        field = self.input
        if field.text == value:
            return
        field.history.checkpoint()
        field.replace(
            value, (0, 0), field.document.end, maintain_selection_offset=False
        )
        field.history.checkpoint()

    def clear(self) -> None:
        self.replace_draft("")

    def focus_input(self) -> None:
        self.input.focus()

    # Suggestions ----------------------------------------------------------

    @property
    def suggestions_visible(self) -> bool:
        return bool(self._suggestions)

    @property
    def suggestion_names(self) -> list[str]:
        return [command.name for command in self._suggestions]

    def on_text_area_changed(self, event: TextArea.Changed) -> None:
        event.stop()
        value = event.text_area.text
        self.post_message(self.Changed(self, value))
        self._show_status(self.app.status)  # type: ignore[attr-defined]
        if self._filled is not None and value == self._filled:
            self._filled = None
            return
        self._filled = None
        self._show_suggestions(suggest(value))

    def _show_suggestions(self, commands: list[SlashCommand]) -> None:
        self._suggestions = commands
        options = self.query_one(CommandSuggestions)
        options.clear_options()
        options.add_options([Option(_suggestion_label(c)) for c in commands])
        options.set_class(bool(commands), "visible")
        if commands:
            options.highlighted = 0

    def _highlighted(self) -> SlashCommand | None:
        index = self.query_one(CommandSuggestions).highlighted
        if index is None or not 0 <= index < len(self._suggestions):
            return None
        return self._suggestions[index]

    def action_suggestion(self, delta: int) -> None:
        if not self._suggestions:
            raise SkipAction()
        options = self.query_one(CommandSuggestions)
        current = options.highlighted or 0
        options.highlighted = (current + delta) % len(self._suggestions)

    def action_complete(self) -> None:
        command = self._highlighted()
        if command is None:
            raise SkipAction()
        self._fill(command)

    def action_hide_suggestions(self) -> None:
        if not self._suggestions:
            raise SkipAction()
        self._show_suggestions([])

    def _fill(self, command: SlashCommand) -> None:
        value = command.name if command.runs_bare else f"{command.name} "
        self._filled = value
        self.replace_draft(value)
        self._show_suggestions([])

    def on_option_list_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        if 0 <= event.option_index < len(self._suggestions):
            self._fill(self._suggestions[event.option_index])
            self.focus_input()

    # Submit ---------------------------------------------------------------

    def on_prompt_input_submitted(self, event: PromptInput.Submitted) -> None:
        event.stop()
        text = event.text
        if self.text != text:
            return
        command = self._highlighted()
        if command is not None and find_command(text.strip()) is None:
            # Only an exact name or alias runs. Anything else, a typo included,
            # completes to the suggestion and waits for another enter.
            self._fill(command)
            return
        if not text.strip():
            return
        self._show_suggestions([])
        self.post_message(self.Submitted(self, text))


def _suggestion_label(command: SlashCommand) -> Text:
    label = Text(command.name, style="bold")
    label.append(f"  {command.summary}", style="dim")
    return label


APPROVAL_CHIP_STYLES = {
    "strict": "bold blue",
    "normal": "green",
    "permissive": "yellow",
    "yolo": "bold red",
}


def queue_line(status: StatusState, send_now_key: str) -> Text:
    """What sending the draft does while a turn runs."""
    line = "enter queue"
    if status.send_now and send_now_key:
        line += f" · {send_now_key} {status.send_now}"
    return Text(line)


def meta_line(status: StatusState) -> Text:
    """mode · approval mode (coloured) · provider and model."""
    line = Text(f"{status.mode_label} · ")
    line.append(
        f"{status.approval_mode} approvals",
        style=APPROVAL_CHIP_STYLES.get(status.approval_mode, ""),
    )
    line.append(f" · {status.model_label}")
    return line
